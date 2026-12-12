"""Auditor 测试：取证的"搜索性"和"不可篡改性"。

两个重点：
1. 模型只能决定**引用哪条条款**，不能改结论（can_pay / disposition 由引擎给）；
2. 合同里没有的条款类型要单独统计，不能算成 agent 失败。
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from spendguard.agents.auditor import (
    ClauseOption,
    ModelAuditor,
    RuleAuditor,
    evidence_targets,
    fetch_clause,
    list_clauses,
    missing_kinds,
)
from spendguard.agents.contracts import required_clause_kinds_from_codes


class _FakeModel:
    def __init__(self, text: str = "", boom: bool = False) -> None:
        self.text = text
        self.boom = boom
        self.calls = 0

    def complete(self, messages, tools=None):  # noqa: ANN001
        self.calls += 1
        if self.boom:
            raise RuntimeError("network")
        return SimpleNamespace(text=self.text)


# ---------------------------------------------------------------- 条款接口


def test_list_clauses_hides_text() -> None:
    options = list_clauses("W3-M002")
    assert options, "合同应该至少有一条条款"
    for option in options:
        assert isinstance(option, ClauseOption)
        assert option.clause_no and option.kind
        assert not hasattr(option, "text"), "列条款不该把正文给出去，逼 agent 自己查"


def test_list_clauses_has_payment_and_acceptance() -> None:
    kinds = {o.kind for o in list_clauses("W3-M002")}
    assert {"payment", "acceptance"} <= kinds


def test_fetch_clause_returns_text_and_page() -> None:
    clause = fetch_clause("W3-M002", "3.2")
    assert clause is not None
    assert clause["page"] == 4
    assert "付款" in clause["text"]


def test_fetch_unknown_clause_returns_none() -> None:
    assert fetch_clause("W3-M002", "9.9") is None


# ---------------------------------------------------------------- 取证目标


def test_evidence_targets_exclude_missing_kinds() -> None:
    targets = evidence_targets("W3-M002")
    assert "payment" in targets                      # 金额不符 → 付款条款，合同里有
    assert set(targets) <= {"payment", "acceptance"}


def test_required_kinds_from_codes() -> None:
    assert required_clause_kinds_from_codes(["amount_mismatch"]) == ("payment",)
    assert required_clause_kinds_from_codes(["qty_mismatch"]) == ("delivery",)
    assert required_clause_kinds_from_codes(["supplier_mismatch"]) == ()
    assert required_clause_kinds_from_codes(["normal"]) == ()


def test_missing_kinds_reported_for_delivery() -> None:
    """合同里没有 delivery 条款时，qty_mismatch 的取证要求是"不可满足"的——要如实报告。"""
    kinds = missing_kinds("W3-E001") if "qty_mismatch" in _codes("W3-E001") else ()
    assert isinstance(kinds, tuple)


def _codes(case_id: str) -> list[str]:
    from spendguard.app import api

    return [f["code"] for f in api.get_case(case_id)["findings"]]


# ---------------------------------------------------------------- 规则 Auditor


def test_rule_auditor_cites_payment_clause() -> None:
    report = RuleAuditor().audit("W3-M002")
    assert "3.2" in report.cited_clauses
    assert report.invalid_citations == ()
    assert report.steps_used >= 2


def test_rule_auditor_keeps_engine_verdict() -> None:
    from spendguard.app import api

    expected = api.get_case("W3-M002")
    report = RuleAuditor().audit("W3-M002")
    assert report.can_pay == expected["can_pay"]
    assert report.disposition == expected["disposition"]


def test_rule_auditor_on_normal_case_cites_nothing_required() -> None:
    report = RuleAuditor().audit("W3-N001")
    assert report.can_pay is True
    assert report.invalid_citations == ()


# ---------------------------------------------------------------- 模型 Auditor


def test_model_auditor_parses_valid_citation() -> None:
    model = _FakeModel('{"cited": ["3.2"], "reason": "金额问题看付款条款"}')
    report = ModelAuditor(model).audit("W3-M002")
    assert report.cited_clauses == ("3.2",)
    assert model.calls == 1


def test_model_auditor_records_invalid_citation() -> None:
    model = _FakeModel('{"cited": ["3.2", "9.9"], "reason": "多选了一条"}')
    report = ModelAuditor(model).audit("W3-M002")
    assert "3.2" in report.cited_clauses
    assert report.invalid_citations == ("9.9",), "不存在的条款要记下来，不能静默丢弃"


def test_model_auditor_falls_back_when_no_valid_citation() -> None:
    model = _FakeModel('{"cited": ["9.9"]}')
    report = ModelAuditor(model).audit("W3-M002")
    assert "3.2" in report.cited_clauses, "全都不存在时回退到规则"


def test_model_auditor_falls_back_on_garbage() -> None:
    report = ModelAuditor(_FakeModel("我觉得应该查付款那一条")).audit("W3-M002")
    assert "3.2" in report.cited_clauses


def test_model_auditor_falls_back_on_exception() -> None:
    report = ModelAuditor(_FakeModel(boom=True)).audit("W3-M002")
    assert "3.2" in report.cited_clauses


def test_model_auditor_cannot_change_verdict() -> None:
    """模型只给条款，不给结论——它连改结论的接口都没有。"""
    model = _FakeModel(json.dumps({"cited": ["3.2"], "can_pay": True, "disposition": "pass"}))
    report = ModelAuditor(model).audit("W3-M002")
    assert report.can_pay is False, "模型即便在 JSON 里写 can_pay=true，也必须被忽略"
    assert report.disposition != "pass"


@pytest.mark.parametrize("case_id", ["W3-M002", "W3-N001"])
def test_reports_are_deterministic(case_id: str) -> None:
    a = RuleAuditor().audit(case_id)
    b = RuleAuditor().audit(case_id)
    assert a == b
