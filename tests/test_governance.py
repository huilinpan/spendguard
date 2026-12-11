"""Governor（Harness 2.0）测试：能力令牌 / 共享预算 / 干预 / 回放。

这四条是多 Agent 协作的前提：没有它们，三个角色会互相越权、花超预算、出问题停不下来。
"""

from __future__ import annotations

import json
from decimal import Decimal

import pytest

from spendguard.agent.governance import (
    Capability,
    CapabilityDenied,
    CapabilitySet,
    CapabilityToken,
    Governor,
    ManualTakeover,
    Paused,
    PoolBudget,
    PoolExhausted,
    Recorder,
    StepRecord,
    hash_of,
    replay,
)
from spendguard.agent.harness import ToolRegistry, ToolSpec


def _registry() -> ToolRegistry:
    reg = ToolRegistry()
    reg.register(
        ToolSpec(name="review_document_set", description="审核"),
        lambda case_id: {"case_id": case_id, "can_pay": False, "findings": 2},
    )
    reg.register(
        ToolSpec(name="cite_clause", description="取条款"),
        lambda case_id, clause_no: {"case_id": case_id, "clause_no": clause_no, "page": 4},
    )
    return reg


def _caps() -> CapabilitySet:
    return CapabilitySet(
        [
            Capability("planner", frozenset()),
            Capability("auditor", frozenset({"review_document_set", "cite_clause"})),
            Capability("reviewer", frozenset({"cite_clause"})),
        ]
    )


@pytest.fixture()
def gov() -> Governor:
    return Governor(registry=_registry(), capabilities=_caps())


# ---------------------------------------------------------------- 能力令牌


def test_issue_token_binds_role(gov: Governor) -> None:
    token = gov.issue("auditor")
    assert token.role == "auditor"
    assert gov.call(token, "review_document_set", case_id="W3-M002")["findings"] == 2


def test_forged_token_is_denied(gov: Governor) -> None:
    forged = CapabilityToken(token_id="fake-1", role="auditor", issued_at="now")
    with pytest.raises(CapabilityDenied):
        gov.call(forged, "review_document_set", case_id="W3-M002")


def test_unknown_role_cannot_get_token(gov: Governor) -> None:
    with pytest.raises(CapabilityDenied):
        gov.issue("god")


def test_reviewer_cannot_call_audit_tool(gov: Governor) -> None:
    token = gov.issue("reviewer")
    with pytest.raises(CapabilityDenied):
        gov.call(token, "review_document_set", case_id="W3-M002")


def test_planner_has_no_tools(gov: Governor) -> None:
    token = gov.issue("planner")
    with pytest.raises(CapabilityDenied):
        gov.call(token, "cite_clause", case_id="W3-M002", clause_no="3.2")


def test_denial_is_recorded_and_does_not_charge(gov: Governor) -> None:
    token = gov.issue("reviewer")
    with pytest.raises(CapabilityDenied):
        gov.call(token, "review_document_set", case_id="W3-M002")
    record = gov.recorder.records[-1]
    assert record.ok is False and record.error == "capability"
    assert gov.budget.calls == 0


def test_forged_token_denial_is_recorded(gov: Governor) -> None:
    forged = CapabilityToken(token_id="fake-1", role="auditor", issued_at="now")
    with pytest.raises(CapabilityDenied):
        gov.call(forged, "cite_clause", case_id="W3-M002", clause_no="3.2")
    assert gov.recorder.records[-1].error == "token"


# ---------------------------------------------------------------- 共享预算


def test_budget_is_shared_across_roles(gov: Governor) -> None:
    auditor, reviewer = gov.issue("auditor"), gov.issue("reviewer")
    gov.call(auditor, "review_document_set", case_id="W3-M002")
    before = gov.budget.remaining()["calls"]
    gov.call(reviewer, "cite_clause", case_id="W3-M002", clause_no="3.2")
    assert gov.budget.remaining()["calls"] == before - 1


def test_budget_tracked_per_role(gov: Governor) -> None:
    auditor, reviewer = gov.issue("auditor"), gov.issue("reviewer")
    gov.call(auditor, "review_document_set", case_id="A")
    gov.call(reviewer, "cite_clause", case_id="A", clause_no="3.2")
    assert gov.budget.by_role["auditor"]["calls"] == 1
    assert gov.budget.by_role["reviewer"]["calls"] == 1


def test_calls_exhausted_raises_and_records(gov: Governor) -> None:
    gov.budget.max_calls = 1
    token = gov.issue("auditor")
    gov.call(token, "review_document_set", case_id="A")
    with pytest.raises(PoolExhausted):
        gov.call(token, "cite_clause", case_id="A", clause_no="3.2")
    assert gov.recorder.records[-1].error == "budget"


def test_token_budget(gov: Governor) -> None:
    gov.budget.max_tokens = 100
    token = gov.issue("auditor")
    with pytest.raises(PoolExhausted):
        gov.call(token, "review_document_set", tokens=150, case_id="A")


def test_cost_budget() -> None:
    budget = PoolBudget(max_cost_cny=Decimal("0.10"))
    with pytest.raises(PoolExhausted):
        budget.charge("auditor", cost_cny=Decimal("0.20"))


def test_cached_call_does_not_charge_twice(gov: Governor) -> None:
    token = gov.issue("auditor")
    gov.call(token, "review_document_set", case_id="A")
    used = gov.budget.calls
    gov.call(token, "review_document_set", case_id="A")
    assert gov.budget.calls == used
    assert gov.recorder.records[-1].cached is True


def test_cache_is_per_role(gov: Governor) -> None:
    """同一工具同一参数，不同角色应各自记账——否则审计看不出谁真的查过。"""
    auditor, reviewer = gov.issue("auditor"), gov.issue("reviewer")
    gov.call(auditor, "cite_clause", case_id="A", clause_no="3.2")
    gov.call(reviewer, "cite_clause", case_id="A", clause_no="3.2")
    assert gov.budget.calls == 2


# ---------------------------------------------------------------- 干预


def test_pause_blocks_calls(gov: Governor) -> None:
    token = gov.issue("auditor")
    gov.pause("发现异常，等人看")
    with pytest.raises(Paused):
        gov.call(token, "review_document_set", case_id="A")
    gov.resume()
    assert gov.call(token, "review_document_set", case_id="A")["can_pay"] is False


def test_takeover_blocks_until_released(gov: Governor) -> None:
    token = gov.issue("auditor")
    gov.takeover("张三（财务经理）")
    with pytest.raises(ManualTakeover):
        gov.call(token, "review_document_set", case_id="A")
    gov.release("张三")
    assert gov.call(token, "review_document_set", case_id="A")["case_id"] == "A"


def test_events_record_interventions(gov: Governor) -> None:
    gov.pause("x")
    gov.resume()
    gov.takeover("李四")
    gov.release("李四")
    kinds = [e["event"] for e in gov.events]
    assert kinds == ["pause", "resume", "takeover", "release"]


def test_rollback_restores_budget_records_and_cache(gov: Governor) -> None:
    token = gov.issue("auditor")
    gov.call(token, "review_document_set", case_id="A")
    cp = gov.checkpoint("before-extra")

    gov.call(token, "cite_clause", case_id="A", clause_no="3.2")
    assert gov.budget.calls == 2 and len(gov.recorder.records) == 2

    gov.rollback(cp)
    assert gov.budget.calls == 1
    assert len(gov.recorder.records) == 1
    assert gov.events[-1]["event"] == "rollback"

    # 缓存也回滚了：重放这一步会真的再执行（计入预算）
    gov.call(token, "cite_clause", case_id="A", clause_no="3.2")
    assert gov.budget.calls == 2
    assert gov.recorder.records[-1].cached is False


def test_rollback_resets_state(gov: Governor) -> None:
    gov.takeover("张三")
    gov.rollback(gov.checkpoint("cp"))
    assert gov.usage()["state"] == "running"


# ---------------------------------------------------------------- 回放


def test_recorder_jsonl_roundtrip() -> None:
    """用仓库内路径——沙箱下 pytest 的 tmp_path 在系统临时目录，写不进去。"""
    from pathlib import Path

    rec = Recorder()
    rec.append(
        StepRecord(seq=1, role="auditor", tool="cite_clause", args={"a": 1}, args_hash="01234567", ok=True, result_hash="abcdef12")
    )
    path = Path("build/test-governance-run.jsonl")
    rec.write_jsonl(path)
    back = Recorder.read_jsonl(path)
    assert back[0].tool == "cite_clause"
    assert back[0].args == {"a": 1}
    path.unlink()


def test_replay_is_consistent(gov: Governor) -> None:
    token = gov.issue("auditor")
    gov.call(token, "review_document_set", case_id="A")
    gov.call(token, "cite_clause", case_id="A", clause_no="3.2")

    report = replay(gov.recorder.records, registry=_registry(), capabilities=_caps())
    assert report.total == 2
    assert report.consistent
    assert report.consistency == 1.0


def test_replay_detects_behavior_change(gov: Governor) -> None:
    token = gov.issue("auditor")
    gov.call(token, "review_document_set", case_id="A")

    changed = ToolRegistry()
    changed.register(
        ToolSpec(name="review_document_set", description="改了实现"),
        lambda case_id: {"case_id": case_id, "can_pay": True, "findings": 0},  # 结论反了
    )
    changed.register(ToolSpec(name="cite_clause", description=""), lambda case_id, clause_no: {})

    report = replay(gov.recorder.records, registry=changed, capabilities=_caps())
    assert not report.consistent
    assert report.mismatched == (1,)


def test_replay_skips_failed_steps(gov: Governor) -> None:
    token = gov.issue("reviewer")
    with pytest.raises(CapabilityDenied):
        gov.call(token, "review_document_set", case_id="A")
    report = replay(gov.recorder.records, registry=_registry(), capabilities=_caps())
    assert report.total == 0


def test_hash_is_stable_and_order_insensitive() -> None:
    assert hash_of({"a": 1, "b": 2}) == hash_of({"b": 2, "a": 1})
    assert hash_of({"a": 1}) != hash_of({"a": 2})


def test_usage_reports_per_role_cost() -> None:
    budget = PoolBudget()
    budget.charge("auditor", calls=1, tokens=100, cost_cny=Decimal("0.01"))
    budget.charge("reviewer", calls=1, tokens=20, cost_cny=Decimal("0.002"))
    assert budget.by_role["auditor"]["tokens"] == 100
    assert Decimal(budget.by_role["reviewer"]["cost_cny"]) == Decimal("0.002")
    assert budget.remaining()["calls"] == 22

# ---------------------------------------------------------------- 接真工具


def _real_registry() -> ToolRegistry:
    from spendguard.mcp.tools import tool_cite_clause, tool_review_document_set

    reg = ToolRegistry()
    reg.register(ToolSpec(name="review_document_set", description="真审核"), tool_review_document_set)
    reg.register(ToolSpec(name="cite_clause", description="真条款"), tool_cite_clause)
    return reg


def test_governor_wraps_real_engine() -> None:
    """治理层必须能套在真工具上——否则只是拿假 handler 自娱自乐。"""
    gov = Governor(registry=_real_registry(), capabilities=_caps())
    token = gov.issue("auditor")

    data = gov.call(token, "review_document_set", case_id="W3-M002")
    assert data["can_pay"] is False
    assert {f["code"] for f in data["findings"]} >= {"supplier_mismatch", "amount_mismatch"}

    clause = gov.call(token, "cite_clause", case_id="W3-M002", clause_no="3.2")
    assert clause["page"] == 4
    assert gov.budget.calls == 2


def test_replay_of_real_run_is_consistent() -> None:
    gov = Governor(registry=_real_registry(), capabilities=_caps())
    token = gov.issue("auditor")
    gov.call(token, "review_document_set", case_id="W3-N001")
    gov.call(token, "cite_clause", case_id="W3-N001", clause_no="3.2")

    report = replay(gov.recorder.records, registry=_real_registry(), capabilities=_caps())
    assert report.total == 2
    assert report.consistent