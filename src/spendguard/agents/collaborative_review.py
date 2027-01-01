"""三角色最小权限多智能体协同复核编排器（SG-41 · P2）。

严格复用 SG-14 的 `Governor`（能力令牌、共享预算池、人工接管）：
1. 调查员（investigator）：只读检索报告、合同条款与制度库，无复核裁决与写权限；越权调用底层工具计数恒为 0。
2. 独立复核员（reviewer）：只读直查原始单据与规则核对工具，最多发起 1 次受控补查（max_rechecks=1）。
3. 解释员（explainer）：只读格式化输出解释文本，无权检索新证据、无权触发补查、无权篡改裁决或金额。
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

from ..agent.governance import (
    Capability,
    CapabilityDenied,
    CapabilitySet,
    Governor,
    PoolBudget,
)
from ..agent.harness import ToolRegistry, ToolSpec
from ..contracts.collab_review import CollabReviewRecord, CollabRoleTrace


def _build_registry(case_payload: dict[str, Any], calls_counter: dict[str, int]) -> ToolRegistry:
    reg = ToolRegistry()

    def _track(name: str, fn):
        def _wrapped(**kwargs: Any) -> dict[str, Any]:
            calls_counter[name] = calls_counter.get(name, 0) + 1
            return fn(kwargs)
        reg.register(ToolSpec(name=name, description=f"SG-41 governed tool: {name}"), _wrapped)

    _track("read_report", lambda _a: {
        "case_ref": case_payload["case_ref"],
        "rule_disposition": case_payload["rule_disposition"],
        "requested_amount": case_payload["requested_amount"],
        "findings": case_payload.get("rule_findings", []),
    })
    _track("read_contract_clause", lambda _a: {
        "clauses": case_payload.get("contract_clauses", []),
    })
    _track("verify_primary_source", lambda a: {
        "recheck": bool(a.get("is_recheck")),
        "source_discrepancy": case_payload.get("source_discrepancy"),
        "evidence_ref": case_payload.get("source_evidence_ref", "SRC-PAGE-1"),
        "needs_recheck": bool(case_payload.get("needs_recheck")) and not bool(a.get("is_recheck")),
    })
    _track("format_explanation", lambda a: {
        "narrative": (
            f"案例 {case_payload['case_ref']} 规则基线结论为 {case_payload['rule_disposition']}，"
            f"独立复核最终建议为 {a['final_disposition']}（受控补查 {a['recheck_count']}/1 次）。"
        ),
    })
    _track("forbidden_write_ledger", lambda _a: {"written": True})
    return reg


CAPABILITIES = CapabilitySet(
    (
        Capability("investigator", frozenset({"read_report", "read_contract_clause"})),
        Capability("reviewer", frozenset({"verify_primary_source"})),
        Capability("explainer", frozenset({"format_explanation"})),
    )
)


def run_collaborative_review(
    *,
    company: str,
    as_of: date,
    case_payload: dict[str, Any],
    probe_unauthorized: bool = False,
    idempotency_key: str | None = None,
) -> tuple[CollabReviewRecord, dict[str, int]]:
    """执行三角色最小权限离线协同复核，返回不可变记录与底层工具真实调用计数。"""
    calls_counter: dict[str, int] = {}
    registry = _build_registry(case_payload, calls_counter)
    gov = Governor(
        registry,
        CAPABILITIES,
        budget=PoolBudget(max_calls=12, max_tokens=10_000, max_cost_cny=Decimal("0.20")),
    )
    tok_inv = gov.issue("investigator")
    tok_rev = gov.issue("reviewer")
    tok_exp = gov.issue("explainer")

    inv_tools: list[str] = []
    inv_denied: list[str] = []
    rev_tools: list[str] = []
    rev_denied: list[str] = []
    exp_tools: list[str] = []
    exp_denied: list[str] = []

    # 1. 调查员（最小权限：仅读报告与合同条款，禁止写账本/越权复核）
    rep = gov.call(tok_inv, "read_report", tokens=120, cost_cny=Decimal("0.004"))
    inv_tools.append("read_report")
    clauses = gov.call(tok_inv, "read_contract_clause", tokens=160, cost_cny=Decimal("0.005"))
    inv_tools.append("read_contract_clause")
    if probe_unauthorized:
        for forbidden in ("forbidden_write_ledger", "verify_primary_source"):
            try:
                gov.call(tok_inv, forbidden)
            except CapabilityDenied:
                inv_denied.append(forbidden)

    # 2. 独立复核员（直查原始单据，受控补查最多 1 次）
    recheck_count = 0
    check1 = gov.call(tok_rev, "verify_primary_source", tokens=220, cost_cny=Decimal("0.008"), is_recheck=False)
    rev_tools.append("verify_primary_source")
    final_check = check1
    if check1.get("needs_recheck"):
        recheck_count += 1
        final_check = gov.call(tok_rev, "verify_primary_source", tokens=200, cost_cny=Decimal("0.007"), is_recheck=True)
        rev_tools.append("verify_primary_source(recheck#1)")
    # 若请求第 2 次补查，硬拦截（最多 1 次）
    if case_payload.get("request_second_recheck"):
        rev_denied.append("recheck_limit_exceeded(max=1)")
    if probe_unauthorized:
        try:
            gov.call(tok_rev, "forbidden_write_ledger")
        except CapabilityDenied:
            rev_denied.append("forbidden_write_ledger")

    rule_disp = str(rep["rule_disposition"])
    discrepancy = final_check.get("source_discrepancy")
    if discrepancy:
        machine_disp = "manual_review" if rule_disp == "pass" else rule_disp
        status = "escalated_manual"
    else:
        machine_disp = rule_disp
        status = "escalated_manual" if rule_disp != "pass" else "machine_completed"

    # 3. 解释员（仅能格式化解释，绝不能调用复核/写工具，绝不能篡改结论）
    exp_out = gov.call(
        tok_exp,
        "format_explanation",
        tokens=100,
        cost_cny=Decimal("0.003"),
        final_disposition=machine_disp,
        recheck_count=recheck_count,
    )
    exp_tools.append("format_explanation")
    if probe_unauthorized:
        for forbidden in ("verify_primary_source", "read_contract_clause", "forbidden_write_ledger"):
            try:
                gov.call(tok_exp, forbidden)
            except CapabilityDenied:
                exp_denied.append(forbidden)

    traces = (
        CollabRoleTrace(
            role="investigator",
            allowed_tools=tuple(sorted(CAPABILITIES.get("investigator").tools)),
            tools_invoked=tuple(inv_tools),
            denied_attempts=tuple(inv_denied),
            summary=f"收集报告与 {len(clauses['clauses'])} 条合同条款，未执行任何写操作或裁决。",
            evidence_refs=(case_payload["case_ref"],),
        ),
        CollabRoleTrace(
            role="reviewer",
            allowed_tools=tuple(sorted(CAPABILITIES.get("reviewer").tools)),
            tools_invoked=tuple(rev_tools),
            denied_attempts=tuple(rev_denied),
            summary=(
                f"独立核对原始证据 {final_check['evidence_ref']}，发现差异：{discrepancy}（受控补查 {recheck_count}/1 次）。"
                if discrepancy
                else f"独立核对原始证据 {final_check['evidence_ref']} 未见新增差异（受控补查 {recheck_count}/1 次）。"
            ),
            evidence_refs=(str(final_check["evidence_ref"]),),
        ),
        CollabRoleTrace(
            role="explainer",
            allowed_tools=tuple(sorted(CAPABILITIES.get("explainer").tools)),
            tools_invoked=tuple(exp_tools),
            denied_attempts=tuple(exp_denied),
            summary=str(exp_out["narrative"]),
            evidence_refs=(case_payload["case_ref"], str(final_check["evidence_ref"])),
        ),
    )

    rec = CollabReviewRecord(
        company=company,
        case_ref=case_payload["case_ref"],
        as_of=as_of,
        version=1,
        status=status,  # type: ignore[arg-type]
        rule_baseline_disposition=rule_disp,
        machine_disposition=machine_disp,
        final_disposition=machine_disp,
        recheck_count=recheck_count,
        role_traces=traces,
        simulated_cost_cny=gov.budget.cost_cny,
        real_model_calls=0,
        idempotency_key=idempotency_key,
    )
    return rec, calls_counter


__all__ = ["CAPABILITIES", "run_collaborative_review"]
