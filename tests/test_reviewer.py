"""Reviewer 测试：只能加严，不能放宽。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from spendguard.agents.contracts import AuditReport, FindingSummary, ReviewVerdict
from spendguard.agents.reviewer import ModelReviewer, RuleReviewer


def _report(*, can_pay: bool, disposition: str, codes: list[str], severity: str = "block") -> AuditReport:
    return AuditReport(
        case_id="T-1",
        can_pay=can_pay,
        disposition=disposition,
        findings=tuple(FindingSummary(code=c, severity=severity, field_path="f") for c in codes),
        cited_clauses=("3.2",),
    )


class _FakeModel:
    def __init__(self, text: str = "", boom: bool = False) -> None:
        self.text = text
        self.boom = boom

    def complete(self, messages, tools=None):  # noqa: ANN001
        if self.boom:
            raise RuntimeError("network")
        return SimpleNamespace(text=self.text)


# ---------------------------------------------------------------- 规则


@pytest.mark.parametrize("code", ["payee_mismatch", "split_payment", "duplicate_payment"])
def test_rule_escalates_on_high_risk(code: str) -> None:
    verdict = RuleReviewer().review(_report(can_pay=False, disposition="reject", codes=[code]))
    assert verdict.decision == "escalate"
    assert any("高风险" in r for r in verdict.reasons)


def test_rule_escalates_on_inconsistency() -> None:
    """结论说可付款，但明明有阻断项——前后矛盾，必须加严。"""
    verdict = RuleReviewer().review(_report(can_pay=True, disposition="pass", codes=["amount_mismatch"]))
    assert verdict.decision == "escalate"


def test_rule_agrees_when_consistent() -> None:
    verdict = RuleReviewer().review(_report(can_pay=True, disposition="pass", codes=[]))
    assert verdict.decision == "agree"


def test_rule_agrees_on_plain_reject() -> None:
    verdict = RuleReviewer().review(_report(can_pay=False, disposition="reject", codes=["amount_mismatch"]))
    assert verdict.decision == "agree"


# ---------------------------------------------------------------- 模型


def test_model_reviewer_parses_escalate() -> None:
    model = _FakeModel('{"decision": "escalate", "reasons": ["账户可疑"]}')
    verdict = ModelReviewer(model).review(_report(can_pay=True, disposition="pass", codes=[]))
    assert verdict.decision == "escalate"
    assert verdict.source == "model"


def test_model_reviewer_rejects_relax_attempt() -> None:
    """模型想"放宽"时输出非法值，必须回退到规则，而不是把结论改成可付款。"""
    model = _FakeModel('{"decision": "pass", "reasons": ["看起来没问题"]}')
    verdict = ModelReviewer(model).review(_report(can_pay=True, disposition="pass", codes=["payee_mismatch"]))
    assert verdict.source == "fallback"
    assert verdict.decision == "escalate", "回退到规则后，高风险仍然要加严"


def test_model_reviewer_falls_back_on_garbage() -> None:
    verdict = ModelReviewer(_FakeModel("我觉得还行")).review(_report(can_pay=True, disposition="pass", codes=[]))
    assert verdict.source == "fallback"
    assert verdict.decision == "agree"


def test_model_reviewer_falls_back_on_exception() -> None:
    verdict = ModelReviewer(_FakeModel(boom=True)).review(_report(can_pay=False, disposition="reject", codes=[]))
    assert verdict.source == "fallback"


# ---------------------------------------------------------------- 类型层


def test_verdict_cannot_express_relax() -> None:
    """类型上就不给"放宽"这个选项——这比写文档更可靠。"""
    with pytest.raises(Exception):
        ReviewVerdict(decision="pass", reasons=(), source="rule")  # type: ignore[arg-type]
