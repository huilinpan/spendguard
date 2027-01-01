"""SG-14（V3.1）角色工具接管、不可回滚费用事件与独立复核编排回归测试。

验证 04-开发工单.csv 验收标准：
1. 越权或伪造令牌调用底层 handler 零执行且不扣费；
2. 补查最多一次（recheck_count <= 1），一次补查仍不足立即转人工；
3. 人工接管立即停止派发，过期代次响应绝不覆盖新快照；
4. 已发生费用通过不可变追加事件持久化，绝不因决策检查点回滚而消失；
5. 独立复核员回查完整原文与补充协议，公开轨迹严格脱敏，兼容现有 ReviewVerdict 两态。
"""
from __future__ import annotations

from decimal import Decimal
import json

import pytest

from spendguard.agent.governance import (
    Capability,
    CapabilityDenied,
    CapabilitySet,
    CapabilityToken,
    Governor,
    ManualTakeover,
    sanitize_public_trace,
)
from spendguard.agent.harness import ToolRegistry, ToolSpec
from spendguard.agents.contracts import AuditReport, FindingSummary
from spendguard.agents.pipeline import (
    AuthorizedSourceBundle,
    CitationProposal,
    GovernedReviewPipeline,
)


def test_gv01_unauthorized_and_forged_calls_invoke_zero_underlying_handlers():
    """GV01: 越权调用与伪造令牌底层 handler 执行次数严格为 0，且不计入费用事件。"""
    calls = {"pay": 0, "read": 0}
    reg = ToolRegistry()
    reg.register(ToolSpec(name="execute_payment", description="禁止工具"), lambda **kw: calls.__setitem__("pay", calls["pay"] + 1))
    reg.register(ToolSpec(name="read_doc", description="只读文档"), lambda **kw: calls.__setitem__("read", calls["read"] + 1))

    caps = CapabilitySet([
        Capability("investigator", frozenset({"read_doc"})),
        Capability("independent_reviewer", frozenset({"read_doc"})),
    ])
    gov = Governor(registry=reg, capabilities=caps)
    inv_tok = gov.issue("investigator")

    with pytest.raises(CapabilityDenied):
        gov.call(inv_tok, "execute_payment", amount="30000.00")

    forged = CapabilityToken(token_id="investigator-forged", role="investigator", issued_at="2026-06-24")
    with pytest.raises(CapabilityDenied):
        gov.call(forged, "read_doc", doc="C-1")

    assert calls["pay"] == 0 and calls["read"] == 0
    assert len(gov.cost_events) == 0
    assert gov.incurred_cost()["calls"] == 0


def test_gv02_incurred_cost_persists_across_checkpoint_rollback():
    """GV02: 回滚决策检查点退回计划预算，但真实已发生的追加费用事件永久留存、绝不清零。"""
    reg = ToolRegistry()
    reg.register(ToolSpec(name="read_doc", description="读文档"), lambda doc_id: {"doc": doc_id})
    gov = Governor(registry=reg, capabilities=CapabilitySet([Capability("auditor", frozenset({"read_doc"}))]))
    tok = gov.issue("auditor")

    gov.call(tok, "read_doc", tokens=100, cost_cny=Decimal("0.01"), doc_id="D1")
    cp = gov.checkpoint("after-d1")
    gov.call(tok, "read_doc", tokens=400, cost_cny=Decimal("0.04"), doc_id="D2")
    assert gov.incurred_cost()["tokens"] == 500
    assert Decimal(gov.incurred_cost()["cost_cny"]) == Decimal("0.05")

    gov.rollback(cp)
    # 逻辑计划预算回退到 1（兼容既有 test_governance.py），但真实费用账本永不减少！
    assert gov.budget.calls == 1
    assert len(gov.cost_events) == 2
    assert gov.incurred_cost()["calls"] == 2
    assert gov.incurred_cost()["tokens"] == 500
    assert Decimal(gov.incurred_cost()["cost_cny"]) == Decimal("0.05")

    # 再次重跑 D2，真实累计费用继续追加到 0.09
    gov.call(tok, "read_doc", tokens=400, cost_cny=Decimal("0.04"), doc_id="D2")
    assert gov.incurred_cost()["calls"] == 3
    assert Decimal(gov.incurred_cost()["cost_cny"]) == Decimal("0.09")


def _sample_bundle(*, can_pay: bool = True, disposition: str = "pass", findings=(), supplements=None) -> AuthorizedSourceBundle:
    return AuthorizedSourceBundle(
        case_id="SG14-C01",
        report=AuditReport(
            case_id="SG14-C01",
            can_pay=can_pay,
            disposition=disposition,
            findings=tuple(findings),
            cited_clauses=("4.2",),
        ),
        main_contract_text="[[PAGE 1]]\n4.2 首期预付款 30%，账号 6222021234567890123，验收合格后付款。\n",
        supplement_texts=supplements or {},
    )


def test_gv03_independent_reviewer_catches_missed_supplement_and_completes_after_one_recheck():
    """GV03: 独立复核员回查完整补充协议，发现调查员遗漏补充协议变更 → 触发 1 次补查后补齐并确认通过。"""
    bundle = _sample_bundle(
        supplements={"SUP-01": "[[PAGE 1]]\n补充协议第 1 条：变更首期预付款比例为 25%。\n"}
    )
    res = GovernedReviewPipeline().run(bundle)
    assert res.recheck_count == 1
    assert res.orchestration_status == "rechecked_then_completed"
    assert res.verdict is not None and res.verdict.decision == "agree"
    assert len(res.review_steps) == 2
    assert res.review_steps[0].action == "request_recheck"
    assert "SUP-01" in res.review_steps[0].missed_supplements
    assert res.review_steps[1].action == "confirm_evidence"
    assert res.snapshot_committed is True


def test_gv04_recheck_capped_at_one_then_escalates_manual():
    """GV04: 调查员持续提供虚假/无法逐字核验引文 → 最多补查 1 次后强制转人工，绝不无限循环。"""
    def bad_investigator(gov, token, bundle, round_no, feedback):
        gov.call(token, "inspect_report", tokens=20, cost_cny=Decimal("0.001"), case_id=bundle.case_id)
        return [CitationProposal(clause_no="4.2", page=1, quote="不存在的杜撰合同条款原文", source_doc_id="main")]

    bundle = _sample_bundle()
    res = GovernedReviewPipeline(investigator_fn=bad_investigator).run(bundle)
    assert res.recheck_count == 1
    assert res.orchestration_status == "escalated_after_recheck"
    assert res.verdict is not None and res.verdict.decision == "escalate"
    assert res.final_can_pay is False and res.final_disposition == "manual"
    assert len(res.review_steps) == 2
    assert res.review_steps[0].action == "request_recheck"
    assert res.review_steps[1].action == "escalate_manual"

    # 编排层硬上限：max_rechecks > 1 直接报错
    with pytest.raises(ValueError, match="不得超过 1 次"):
        GovernedReviewPipeline(max_rechecks=2).run(bundle)


def test_gv05_monotonic_strictness_and_contradiction_direct_escalation():
    """GV05: 报告结论可付但含阻断项 → 零补查直接转人工；原 reject 报告绝不被复核放宽。"""
    contradict = _sample_bundle(
        can_pay=True,
        disposition="pass",
        findings=(FindingSummary(code="amount_mismatch", severity="block", field_path="invoice.amount"),),
    )
    res = GovernedReviewPipeline().run(contradict)
    assert res.orchestration_status == "escalated_direct"
    assert res.recheck_count == 0
    assert res.verdict is not None and res.verdict.decision == "escalate"
    assert res.final_can_pay is False and res.final_disposition == "manual"

    # 原 reject 报告即便引文齐全，也绝不放宽为 pass
    rejected = _sample_bundle(
        can_pay=False,
        disposition="reject",
        findings=(FindingSummary(code="over_contract_amount", severity="block", field_path="payment.amount"),),
    )
    res2 = GovernedReviewPipeline().run(rejected)
    assert res2.final_can_pay is False and res2.final_disposition == "reject"


def test_gv06_manual_takeover_stops_dispatch_and_blocks_stale_snapshot():
    """GV06: 人工接管立即停止后续工具派发，且过期代次响应绝不覆盖新快照。"""
    def trigger_takeover(phase: str, gov: Governor) -> None:
        if phase == "before_review_r1":
            gov.takeover("CFO-WANG")

    bundle = _sample_bundle()
    res = GovernedReviewPipeline(on_phase=trigger_takeover).run(bundle)
    assert res.orchestration_status == "taken_over"
    assert res.verdict is None
    assert res.final_can_pay is False and res.final_disposition == "manual"
    assert res.snapshot_committed is False
    # 独立复核员未获得任何派发
    assert "independent_reviewer" not in res.incurred_cost["by_role"]

    # 直接验证 Governor 代次防覆盖：新快照写入后，旧代次 commit_snapshot 被拒
    reg = ToolRegistry()
    reg.register(ToolSpec(name="ping", description="p"), lambda: "ok")
    gov = Governor(registry=reg, capabilities=CapabilitySet([Capability("auditor", frozenset({"ping"}))]))
    old_epoch = gov.epoch
    gov.takeover("CFO")
    gov.release("CFO")
    assert gov.commit_snapshot(gov.epoch, {"owner": "human_reviewed"}) is True
    assert gov.commit_snapshot(old_epoch, {"owner": "stale_agent"}) is False
    assert gov.latest_snapshot == {"owner": "human_reviewed"}


def test_gv07_public_trace_redacts_tokens_raw_args_source_text_and_accounts():
    """GV07: 公开治理轨迹绝不包含能力令牌、工具原始参数、合同原文或银行账号。"""
    bundle = _sample_bundle()
    res = GovernedReviewPipeline().run(bundle)
    dumped = json.dumps(res.public_trace, ensure_ascii=False)
    assert "investigator-1" not in dumped
    assert "independent_reviewer-2" not in dumped
    assert "6222021234567890123" not in dumped
    assert "首期预付款 30%" not in dumped
    assert "args_hash" in dumped
    assert res.public_trace["incurred_cost"]["calls"] >= 4
