"""Planner 与路由 gold 的测试。

重点不是"能不能跑"，而是三件事：
1. **元信息不泄漏答案**（Planner 只能看到该看的字段）；
2. **路由策略与 gold 同源**（gold 由脚本生成，可复核）；
3. **模型不可靠时能回退**（这是生产前提，不是意外处理）。
"""

from __future__ import annotations

import json
from decimal import Decimal
from types import SimpleNamespace

import pytest

from spendguard.agents.contracts import (
    HIGH_RISK_CODES,
    CaseMeta,
    PlanDecision,
    Route,
    amount_band,
    build_case_meta,
    route_for,
)
from spendguard.agents.planner import ModelPlanner, RulePlanner, build_planner_messages
from spendguard.agents.route_gold import (
    GOLD_PATH,
    build_gold,
    case_meta_for,
    load_gold,
    load_manifest,
    sha256_file,
)


class _FakeModel:
    def __init__(self, text: str = "", boom: bool = False) -> None:
        self.text = text
        self.boom = boom

    def complete(self, messages, tools=None):  # noqa: ANN001
        if self.boom:
            raise RuntimeError("network down")
        return SimpleNamespace(text=self.text)


def _meta(**kwargs) -> CaseMeta:
    base = dict(
        case_id="T-1",
        amount_band="small",
        document_count=5,
        has_goods_receipt=True,
        supplier_name="某供应商",
        days_contract_to_invoice=30,
        finding_codes=(),
    )
    base.update(kwargs)
    return CaseMeta(**base)


# ---------------------------------------------------------------- 元信息


def test_amount_band_boundaries() -> None:
    assert amount_band(Decimal("49999.99")) == "small"
    assert amount_band(Decimal("50000")) == "medium"
    assert amount_band(Decimal("199999.99")) == "medium"
    assert amount_band(Decimal("200000")) == "large"


def test_meta_does_not_leak_answer_fields() -> None:
    meta = case_meta_for("W3-E003")
    payload = json.dumps(meta.model_dump(mode="json"), ensure_ascii=False)
    for forbidden in ("clause_no", "expected", "expected_blocking", "group", "label", "disposition"):
        assert forbidden not in payload, f"元信息里不该出现 {forbidden}"


def test_meta_does_not_leak_raw_amount() -> None:
    from spendguard.app import api

    ds, _ = api.load_documents("W3-M002")
    amount = str(ds.contract.total_amount.amount)
    meta = case_meta_for("W3-M002")
    payload = json.dumps(meta.model_dump(mode="json"), ensure_ascii=False)
    assert amount not in payload, "元信息不应暴露原始金额，只给档位"


def test_meta_finding_codes_exclude_normal() -> None:
    meta = case_meta_for("W3-N001")
    assert "normal" not in meta.finding_codes


def test_meta_document_count_reflects_receipt() -> None:
    with_receipt = case_meta_for("W3-M002")
    assert with_receipt.document_count == 5 and with_receipt.has_goods_receipt is True


# ---------------------------------------------------------------- 路由策略


def test_route_need_docs_takes_priority() -> None:
    assert route_for(("data_incomplete", "payee_mismatch")) is Route.NEED_DOCS


@pytest.mark.parametrize("code", sorted(HIGH_RISK_CODES))
def test_route_high_risk_to_manual(code: str) -> None:
    assert route_for((code,)) is Route.MANUAL


def test_route_plain_anomaly_to_audit() -> None:
    assert route_for(("amount_mismatch", "qty_mismatch")) is Route.AUDIT


def test_route_normal_to_audit() -> None:
    assert route_for(()) is Route.AUDIT


# ---------------------------------------------------------------- 规则 Planner


def test_rule_planner_matches_policy() -> None:
    planner = RulePlanner()
    decision = planner.decide(_meta(finding_codes=("payee_mismatch",)))
    assert decision.route is Route.MANUAL
    assert decision.source == "rule"


def test_rule_planner_is_deterministic() -> None:
    planner = RulePlanner()
    meta = _meta(finding_codes=("amount_mismatch",))
    assert planner.decide(meta) == planner.decide(meta)


# ---------------------------------------------------------------- 模型 Planner


def test_model_planner_parses_json() -> None:
    planner = ModelPlanner(_FakeModel('{"route": "manual", "reason": "收款账户不一致"}'))
    decision = planner.decide(_meta())
    assert decision.route is Route.MANUAL
    assert decision.source == "model"


def test_model_planner_tolerates_chatter() -> None:
    text = '我判断如下：\n{"route": "audit", "reason": "材料齐"} \n以上。'
    decision = ModelPlanner(_FakeModel(text)).decide(_meta())
    assert decision.route is Route.AUDIT


def test_model_planner_falls_back_on_garbage() -> None:
    decision = ModelPlanner(_FakeModel("我不知道该怎么选")).decide(_meta(finding_codes=("duplicate_payment",)))
    assert decision.source == "fallback"
    assert decision.route is Route.MANUAL  # 回退到规则，规则判对了


def test_model_planner_falls_back_on_invalid_route() -> None:
    decision = ModelPlanner(_FakeModel('{"route": "reject", "reason": "x"}')).decide(_meta())
    assert decision.source == "fallback"


def test_model_planner_falls_back_on_exception() -> None:
    decision = ModelPlanner(_FakeModel(boom=True)).decide(_meta(finding_codes=("split_payment",)))
    assert decision.source == "fallback"
    assert decision.route is Route.MANUAL


def test_prompt_contains_meta_but_not_clause() -> None:
    meta = _meta(finding_codes=("amount_mismatch",))
    messages = build_planner_messages(meta)
    text = json.dumps(messages, ensure_ascii=False)
    assert "amount_mismatch" in text       # 引擎结论要给它看
    assert meta.case_id in text            # 要能对上号
    assert "clause_no" not in text         # 但不给它答案


def test_plan_decision_rejects_unknown_route() -> None:
    with pytest.raises(Exception):
        PlanDecision(route="approve", reason="x")  # type: ignore[arg-type]


# ---------------------------------------------------------------- gold


def test_gold_is_frozen() -> None:
    manifest = load_manifest()
    assert GOLD_PATH.exists()
    assert manifest["count"] == 150
    assert sha256_file(GOLD_PATH) == manifest["sha256"], "gold 被改过，sha 对不上"


def test_gold_routes_are_consistent_with_policy() -> None:
    gold = load_gold()
    assert len(gold) == 150
    for row in gold.values():
        # 逐条复核：gold 的 route 必须等于"按 finding_codes 重算"的结果
        assert row["route"] == route_for(tuple(row["finding_codes"])).value


def test_gold_distribution_is_known_limitation() -> None:
    """W3 里没有 data_incomplete 样本，need_docs 这一档测不出来——这是事实，不是 bug。"""
    gold = load_gold()
    routes = [row["route"] for row in gold.values()]
    assert routes.count("manual") == 21
    assert routes.count("need_docs") == 0
    assert routes.count("audit") == 129


def test_gold_is_deterministic() -> None:
    first = build_gold()
    second = build_gold()
    assert first == second


def test_gold_case_ids_unique() -> None:
    gold = load_gold()
    assert len(set(gold)) == len(gold)
