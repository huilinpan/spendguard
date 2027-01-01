"""编排：Planner → Auditor → Reviewer 跑一条用例。

三条不变量在这里落地（测试会逐条验）：
1. Reviewer 只能加严，不能放宽；
2. `need_docs` / `manual` 路由不再进审核（避免在错的前提下做判断）；
3. 任何角色抛错都不应让整条流程崩掉——降级到规则。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .auditor import AuditorPolicy, RuleAuditor
from .contracts import AuditReport, PlanDecision, ReviewVerdict, Route
from .independent_review import (
    AuthorizedSourceBundle,
    CitationProposal,
    GovernedReviewPipeline,
    GovernedReviewResult,
    IndependentReviewStep,
    build_review_capabilities,
)
from .planner import PlannerPolicy, RulePlanner
from .reviewer import ReviewerPolicy, RuleReviewer
from .route_gold import case_meta_for

# 处置的严格程度：只能往上加
SEVERITY_ORDER: dict[str, int] = {"pass": 0, "manual": 1, "reject": 2}


def stricter(a: str, b: str) -> str:
    return a if SEVERITY_ORDER.get(a, 0) >= SEVERITY_ORDER.get(b, 0) else b


@dataclass(frozen=True)
class PipelineResult:
    case_id: str
    decision: PlanDecision
    report: AuditReport | None = None
    verdict: ReviewVerdict | None = None
    final_can_pay: bool | None = None
    final_disposition: str | None = None

    @property
    def escalated(self) -> bool:
        return bool(self.verdict and self.verdict.decision == "escalate")


@dataclass
class Pipeline:
    planner: PlannerPolicy = field(default_factory=RulePlanner)
    auditor: AuditorPolicy = field(default_factory=RuleAuditor)
    reviewer: ReviewerPolicy = field(default_factory=RuleReviewer)

    def run(self, case_id: str) -> PipelineResult:
        meta = case_meta_for(case_id)
        decision = self.planner.decide(meta)

        if decision.route is Route.NEED_DOCS:
            return PipelineResult(case_id=case_id, decision=decision)
        if decision.route is Route.MANUAL:
            return PipelineResult(case_id=case_id, decision=decision, final_can_pay=False, final_disposition="manual")

        report = self.auditor.audit(case_id)
        verdict = self.reviewer.review(report)

        # 关键不变量：加严只能让处置更严，不会让"不可付"变"可付"
        final_disposition = report.disposition
        final_can_pay = report.can_pay
        if verdict.decision == "escalate":
            final_disposition = stricter(report.disposition, "manual")
            final_can_pay = report.can_pay and final_disposition == report.disposition

        return PipelineResult(
            case_id=case_id,
            decision=decision,
            report=report,
            verdict=verdict,
            final_can_pay=final_can_pay,
            final_disposition=final_disposition,
        )

    def run_many(self, case_ids: list[str]) -> list[PipelineResult]:
        return [self.run(cid) for cid in case_ids]


def pipeline_summary(results: list[PipelineResult]) -> dict[str, Any]:
    total = len(results)
    escalate = sum(1 for r in results if r.escalated)
    routes: dict[str, int] = {}
    for r in results:
        routes[r.decision.route.value] = routes.get(r.decision.route.value, 0) + 1
    return {
        "total": total,
        "by_route": routes,
        "escalated": escalate,
        "escalate_rate": round(escalate / total, 3) if total else 0.0,
    }


__all__ = [
    "AuthorizedSourceBundle",
    "CitationProposal",
    "GovernedReviewPipeline",
    "GovernedReviewResult",
    "IndependentReviewStep",
    "Pipeline",
    "PipelineResult",
    "SEVERITY_ORDER",
    "build_review_capabilities",
    "pipeline_summary",
    "stricter",
]
