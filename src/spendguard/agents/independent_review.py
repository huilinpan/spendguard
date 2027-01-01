"""SG-14（V3.1）受治理的独立复核与最多一次补查编排。

严格落地 03-架构与实验约束.md 与 04-开发工单.csv：
1. 证据调查员（investigator）与独立复核员（independent_reviewer）各自持有独立 Governor 能力令牌，
   越权工具调用被阻断且底层 handler 零执行。
2. 独立复核员通过授权只读工具直接回查完整主合同原文与全部补充协议，不依赖调查员截出的片段。
3. 复核动作严格限定三选一：confirm_evidence（确认依据）、request_recheck（补查，编排层最多允许 1 次）、
   escalate_manual（转人工）；兼容既有 ReviewVerdict 两态（agree / escalate），风险只能保持或加严。
4. 人工接管（takeover）后立即停止后续派发，且过期代次的在途响应绝不覆盖新快照。
5. 公开轨迹严格脱敏，不泄露能力令牌、工具原始参数、客户原文或账户明细。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
import re
from typing import Any, Callable, Literal

from pydantic import BaseModel, ConfigDict, Field

from ..agent.governance import (
    Capability,
    CapabilitySet,
    Governor,
    ManualTakeover,
    PoolBudget,
    sanitize_public_trace,
)
from ..agent.harness import ToolRegistry, ToolSpec
from .contracts import HIGH_RISK_CODES, AuditReport, ReviewVerdict


def _norm_quote(text: str) -> str:
    return re.sub(r"\s+", "", text.strip())

ReviewAction = Literal["confirm_evidence", "request_recheck", "escalate_manual"]
OrchestrationStatus = Literal[
    "completed",
    "rechecked_then_completed",
    "escalated_after_recheck",
    "escalated_direct",
    "taken_over",
]
SEVERITY_ORDER: dict[str, int] = {"pass": 0, "manual": 1, "reject": 2}


def _stricter(a: str, b: str) -> str:
    return a if SEVERITY_ORDER.get(a, 0) >= SEVERITY_ORDER.get(b, 0) else b


class CitationProposal(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    clause_no: str = Field(min_length=1, max_length=64)
    page: int = Field(ge=1)
    quote: str = Field(min_length=1, max_length=1200)
    source_doc_id: str = Field(default="main", min_length=1, max_length=64)


class AuthorizedSourceBundle(BaseModel):
    """当前审核案例授权范围内的完整原文与补充协议（仅供角色通过只读工具访问，不进入公开报告）。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    case_id: str
    report: AuditReport
    main_contract_text: str
    supplement_texts: dict[str, str] = Field(default_factory=dict)
    required_supplement_keywords: tuple[str, ...] = ("补充协议", "变更", "替代", "覆盖", "调整")


class IndependentReviewStep(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    round_no: int = Field(ge=1, le=2)
    action: ReviewAction
    reasons: tuple[str, ...] = ()
    verified_quotes: int = Field(ge=0)
    unverified_quotes: tuple[str, ...] = ()
    missed_supplements: tuple[str, ...] = ()


class GovernedReviewResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    case_id: str
    orchestration_status: OrchestrationStatus
    recheck_count: int = Field(ge=0, le=1)
    verdict: ReviewVerdict | None = None
    final_can_pay: bool
    final_disposition: str
    review_steps: tuple[IndependentReviewStep, ...] = ()
    incurred_cost: dict[str, Any]
    public_trace: dict[str, Any]
    snapshot_committed: bool = False


InvestigatorFn = Callable[[Governor, Any, AuthorizedSourceBundle, int, tuple[str, ...]], list[CitationProposal]]


def _extract_page_text(full_text: str, page: int) -> str:
    """按 [[PAGE N]] 标记提取指定页原文；无分页标记时视为第 1 页全文。"""
    markers = list(re.finditer(r"\[\[PAGE\s+(\d+)\]\]", full_text))
    if not markers:
        return full_text if page == 1 else ""
    for idx, m in enumerate(markers):
        if int(m.group(1)) == page:
            start = m.end()
            end = markers[idx + 1].start() if idx + 1 < len(markers) else len(full_text)
            return full_text[start:end]
    return ""


def _default_investigator(
    gov: Governor,
    token: Any,
    bundle: AuthorizedSourceBundle,
    round_no: int,
    feedback: tuple[str, ...],
) -> list[CitationProposal]:
    """离线确定性默认调查员：第 1 轮从主合同取证，补查轮按反馈回查补充协议。"""
    gov.call(token, "inspect_report", tokens=60, cost_cny=Decimal("0.002"), case_id=bundle.case_id)
    text = gov.call(token, "read_contract_page", tokens=80, cost_cny=Decimal("0.003"), doc_id="main", page=1)["text"]
    proposals: list[CitationProposal] = []
    for clause in bundle.report.cited_clauses:
        for line in text.splitlines():
            clean = line.strip()
            if clean and clause in clean:
                proposals.append(CitationProposal(clause_no=clause, page=1, quote=clean, source_doc_id="main"))
                break
    if round_no > 1 and any("补充协议" in msg for msg in feedback):
        for sup_id in sorted(bundle.supplement_texts):
            sup_page = gov.call(token, "read_contract_page", tokens=80, cost_cny=Decimal("0.003"), doc_id=sup_id, page=1)["text"]
            first_line = next((ln.strip() for ln in sup_page.splitlines() if ln.strip()), "")
            if first_line:
                proposals.append(CitationProposal(clause_no=f"SUP-{sup_id}", page=1, quote=first_line, source_doc_id=sup_id))
    return proposals


def build_review_capabilities() -> CapabilitySet:
    return CapabilitySet([
        Capability("investigator", frozenset({"inspect_report", "read_contract_page", "propose_citations"})),
        Capability(
            "independent_reviewer",
            frozenset({"read_full_authorized_source", "read_supplement_docs", "verify_verbatim_citation"}),
        ),
    ])


@dataclass
class GovernedReviewPipeline:
    """受 Governor 约束的调查员 + 独立复核员编排（最多补查 1 次，接管即停，单向加严）。"""

    investigator_fn: InvestigatorFn = _default_investigator
    budget: PoolBudget = field(default_factory=PoolBudget)
    max_rechecks: int = 1
    on_phase: Callable[[str, Governor], None] | None = None

    def run(self, bundle: AuthorizedSourceBundle, *, governor: Governor | None = None) -> GovernedReviewResult:
        if bundle.case_id != bundle.report.case_id:
            raise ValueError("授权材料与审核报告的案例编号不一致")
        if self.max_rechecks > 1:
            raise ValueError("编排约束：补查次数上限不得超过 1 次")

        reg = ToolRegistry()

        def _inspect_report(case_id: str) -> dict[str, Any]:
            return bundle.report.model_dump(mode="json")

        def _read_contract_page(doc_id: str, page: int) -> dict[str, Any]:
            raw = bundle.main_contract_text if doc_id == "main" else bundle.supplement_texts.get(doc_id, "")
            return {"doc_id": doc_id, "page": page, "text": _extract_page_text(raw, page)}

        def _propose_citations(citations: list[dict[str, Any]]) -> dict[str, Any]:
            return {"count": len(citations)}

        def _read_full_authorized_source(case_id: str) -> dict[str, Any]:
            return {"case_id": case_id, "main_contract_text": bundle.main_contract_text}

        def _read_supplement_docs(case_id: str) -> dict[str, Any]:
            return {"case_id": case_id, "supplements": dict(bundle.supplement_texts)}

        def _verify_verbatim_citation(doc_id: str, page: int, quote: str) -> dict[str, Any]:
            raw = bundle.main_contract_text if doc_id == "main" else bundle.supplement_texts.get(doc_id, "")
            page_text = _extract_page_text(raw, page)
            ok = bool(quote.strip()) and _norm_quote(quote) in _norm_quote(page_text)
            return {"doc_id": doc_id, "page": page, "verified": ok}

        reg.register(ToolSpec(name="inspect_report", description="只读查看审核报告摘要"), _inspect_report)
        reg.register(ToolSpec(name="read_contract_page", description="只读查看授权文档单页"), _read_contract_page)
        reg.register(ToolSpec(name="propose_citations", description="提交条款引用提案"), _propose_citations)
        reg.register(ToolSpec(name="read_full_authorized_source", description="独立复核员直读完整主合同原文"), _read_full_authorized_source)
        reg.register(ToolSpec(name="read_supplement_docs", description="独立复核员直读全部补充协议"), _read_supplement_docs)
        reg.register(ToolSpec(name="verify_verbatim_citation", description="逐字核验引用是否真实存在于对应页码"), _verify_verbatim_citation)

        gov = governor or Governor(registry=reg, capabilities=build_review_capabilities(), budget=self.budget)
        inv_tok = gov.issue("investigator")
        rev_tok = gov.issue("independent_reviewer")
        start_epoch = gov.epoch
        review_steps: list[IndependentReviewStep] = []
        recheck_count = 0
        feedback: tuple[str, ...] = ()

        def _check_taken_over() -> bool:
            return gov.manual_control or gov.epoch != start_epoch

        def _taken_over_result() -> GovernedReviewResult:
            committed = gov.commit_snapshot(start_epoch, {"case_id": bundle.case_id, "status": "taken_over"})
            return GovernedReviewResult(
                case_id=bundle.case_id,
                orchestration_status="taken_over",
                recheck_count=recheck_count,
                verdict=None,
                final_can_pay=False,
                final_disposition=_stricter(bundle.report.disposition, "manual"),
                review_steps=tuple(review_steps),
                incurred_cost=gov.incurred_cost(),
                public_trace=sanitize_public_trace(gov),
                snapshot_committed=committed,
            )

        for round_no in (1, 2):
            if self.on_phase:
                self.on_phase(f"before_investigate_r{round_no}", gov)
            if _check_taken_over():
                return _taken_over_result()
            try:
                proposals = self.investigator_fn(gov, inv_tok, bundle, round_no, feedback)
                gov.call(
                    inv_tok,
                    "propose_citations",
                    tokens=30,
                    cost_cny=Decimal("0.001"),
                    citations=[p.model_dump() for p in proposals],
                )
            except ManualTakeover:
                return _taken_over_result()

            if self.on_phase:
                self.on_phase(f"before_review_r{round_no}", gov)
            if _check_taken_over():
                return _taken_over_result()

            # 独立复核员直接用自身令牌读取完整主合同与全部补充协议，不依赖调查员截出片段
            try:
                gov.call(rev_tok, "read_full_authorized_source", tokens=100, cost_cny=Decimal("0.004"), case_id=bundle.case_id)
                sup_res = gov.call(rev_tok, "read_supplement_docs", tokens=80, cost_cny=Decimal("0.003"), case_id=bundle.case_id)
                supplements: dict[str, str] = sup_res["supplements"]

                verified_cnt = 0
                unverified: list[str] = []
                cited_docs: set[str] = set()
                verified_clauses: set[str] = set()
                for p in proposals:
                    chk = gov.call(
                        rev_tok,
                        "verify_verbatim_citation",
                        tokens=40,
                        cost_cny=Decimal("0.002"),
                        doc_id=p.source_doc_id,
                        page=p.page,
                        quote=p.quote,
                    )
                    if chk["verified"]:
                        verified_cnt += 1
                        cited_docs.add(p.source_doc_id)
                        if p.source_doc_id == "main" and p.clause_no in p.quote:
                            verified_clauses.add(p.clause_no)
                    else:
                        unverified.append(f"{p.source_doc_id}:p{p.page}:{p.clause_no}")
            except ManualTakeover:
                return _taken_over_result()

            # 检查未覆盖的补充协议变更
            missed_sups = [
                sid for sid, stext in sorted(supplements.items())
                if sid not in cited_docs and any(kw in stext for kw in bundle.required_supplement_keywords)
            ]

            codes = {f.code for f in bundle.report.findings}
            blocking = [f for f in bundle.report.findings if f.severity == "block"]
            hard_reasons: list[str] = []
            if codes & HIGH_RISK_CODES:
                hard_reasons.append(f"存在高风险异常：{','.join(sorted(codes & HIGH_RISK_CODES))}")
            if bundle.report.can_pay and blocking:
                hard_reasons.append(f"报告结论可付款但存在 {len(blocking)} 条阻断项，前后矛盾")

            evidence_gaps: list[str] = []
            if unverified:
                evidence_gaps.append(f"引用原文逐字核验失败：{','.join(unverified)}")
            if missed_sups:
                evidence_gaps.append(f"未核对补充协议变更：{','.join(missed_sups)}")
            if set(bundle.report.cited_clauses) - verified_clauses:
                evidence_gaps.append("报告列明的主合同条款缺少逐条核实的引用")
            if bundle.report.findings and verified_cnt == 0:
                evidence_gaps.append("存在异常发现但无任何已核验的合同依据")

            if hard_reasons:
                action: ReviewAction = "escalate_manual"
                step_reasons = tuple(hard_reasons + evidence_gaps)
            elif evidence_gaps:
                if recheck_count < self.max_rechecks:
                    action = "request_recheck"
                    step_reasons = tuple(evidence_gaps)
                else:
                    action = "escalate_manual"
                    step_reasons = tuple(["补查 1 次后证据仍不足，按上限转人工复核"] + evidence_gaps)
            else:
                action = "confirm_evidence"
                step_reasons = ()

            review_steps.append(
                IndependentReviewStep(
                    round_no=round_no,
                    action=action,
                    reasons=step_reasons,
                    verified_quotes=verified_cnt,
                    unverified_quotes=tuple(unverified),
                    missed_supplements=tuple(missed_sups),
                )
            )

            if action == "request_recheck":
                recheck_count += 1
                feedback = step_reasons
                continue

            verdict = ReviewVerdict(
                decision="agree" if action == "confirm_evidence" else "escalate",
                reasons=step_reasons,
                source="rule",
            )
            # 单向加严不变量：绝不放宽原报告结论
            final_disposition = bundle.report.disposition
            final_can_pay = bundle.report.can_pay
            if verdict.decision == "escalate":
                final_disposition = _stricter(bundle.report.disposition, "manual")
                final_can_pay = False

            if self.on_phase:
                self.on_phase("before_commit_snapshot", gov)
            if _check_taken_over():
                return _taken_over_result()

            status: OrchestrationStatus
            if verdict.decision == "agree":
                status = "rechecked_then_completed" if recheck_count else "completed"
            else:
                status = "escalated_after_recheck" if recheck_count else "escalated_direct"

            committed = gov.commit_snapshot(
                start_epoch,
                {"case_id": bundle.case_id, "final_can_pay": final_can_pay, "final_disposition": final_disposition},
            )
            return GovernedReviewResult(
                case_id=bundle.case_id,
                orchestration_status=status,
                recheck_count=recheck_count,
                verdict=verdict,
                final_can_pay=final_can_pay,
                final_disposition=final_disposition,
                review_steps=tuple(review_steps),
                incurred_cost=gov.incurred_cost(),
                public_trace=sanitize_public_trace(gov),
                snapshot_committed=committed,
            )

        # 防御性兜底：理论上循环内必返回
        return _taken_over_result()


__all__ = [
    "AuthorizedSourceBundle",
    "CitationProposal",
    "GovernedReviewPipeline",
    "GovernedReviewResult",
    "IndependentReviewStep",
    "OrchestrationStatus",
    "ReviewAction",
    "build_review_capabilities",
]
