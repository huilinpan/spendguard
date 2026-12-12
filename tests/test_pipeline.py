"""Pipeline 测试：三条不变量。

1. need_docs / manual 路由不再进审核（避免在错的前提下判断）；
2. Reviewer 加严只能让处置更严；
3. 任何角色返回什么，都不能把"不可付"改回"可付"。
"""

from __future__ import annotations

import pytest

from spendguard.agents.contracts import AuditReport, FindingSummary, PlanDecision, ReviewVerdict, Route
from spendguard.agents.pipeline import Pipeline, pipeline_summary, stricter


class _FixedPlanner:
    name = "fixed"

    def __init__(self, route: Route) -> None:
        self.route = route

    def decide(self, meta) -> PlanDecision:  # noqa: ANN001
        return PlanDecision(route=self.route, reason="test", source="rule")


class _CountingAuditor:
    name = "counting"

    def __init__(self, report: AuditReport) -> None:
        self.report = report
        self.calls = 0

    def audit(self, case_id: str) -> AuditReport:
        self.calls += 1
        return self.report


class _FixedReviewer:
    name = "fixed"

    def __init__(self, decision: str) -> None:
        self.decision = decision

    def review(self, report: AuditReport) -> ReviewVerdict:
        return ReviewVerdict(decision=self.decision, reasons=("test",), source="rule")  # type: ignore[arg-type]


def _report(can_pay: bool, disposition: str, codes: list[str] | None = None) -> AuditReport:
    return AuditReport(
        case_id="W3-M002",
        can_pay=can_pay,
        disposition=disposition,
        findings=tuple(FindingSummary(code=c, severity="block", field_path="f") for c in (codes or [])),
    )


# ---------------------------------------------------------------- 路由短路


def test_need_docs_skips_audit() -> None:
    auditor = _CountingAuditor(_report(False, "reject"))
    result = Pipeline(planner=_FixedPlanner(Route.NEED_DOCS), auditor=auditor).run("W3-M002")
    assert auditor.calls == 0
    assert result.report is None


def test_manual_skips_audit() -> None:
    auditor = _CountingAuditor(_report(False, "reject"))
    result = Pipeline(planner=_FixedPlanner(Route.MANUAL), auditor=auditor).run("W3-M002")
    assert auditor.calls == 0
    assert result.final_disposition == "manual"


def test_audit_route_runs_all_three() -> None:
    auditor = _CountingAuditor(_report(True, "pass"))
    result = Pipeline(planner=_FixedPlanner(Route.AUDIT), auditor=auditor, reviewer=_FixedReviewer("agree")).run(
        "W3-M002"
    )
    assert auditor.calls == 1
    assert result.report is not None and result.verdict is not None
    assert result.final_can_pay is True


# ---------------------------------------------------------------- 只能加严


def test_escalate_is_stricter_than_pass() -> None:
    auditor = _CountingAuditor(_report(True, "pass"))
    result = Pipeline(planner=_FixedPlanner(Route.AUDIT), auditor=auditor, reviewer=_FixedReviewer("escalate")).run(
        "W3-M002"
    )
    assert result.final_disposition == "manual"
    assert result.final_can_pay is False


def test_escalate_cannot_relax_reject() -> None:
    auditor = _CountingAuditor(_report(False, "reject"))
    result = Pipeline(planner=_FixedPlanner(Route.AUDIT), auditor=auditor, reviewer=_FixedReviewer("escalate")).run(
        "W3-M002"
    )
    assert result.final_disposition == "reject", "已经是 reject，加严不能变成 manual 或 pass"
    assert result.final_can_pay is False


def test_agree_keeps_audit_result() -> None:
    auditor = _CountingAuditor(_report(False, "manual"))
    result = Pipeline(planner=_FixedPlanner(Route.AUDIT), auditor=auditor, reviewer=_FixedReviewer("agree")).run(
        "W3-M002"
    )
    assert result.final_disposition == "manual"
    assert result.final_can_pay is False


@pytest.mark.parametrize(
    "a,b,expected",
    [("pass", "manual", "manual"), ("manual", "reject", "reject"), ("reject", "manual", "reject"), ("pass", "pass", "pass")],
)
def test_stricter_order(a: str, b: str, expected: str) -> None:
    assert stricter(a, b) == expected
    assert stricter(b, a) == expected


# ---------------------------------------------------------------- 汇总


def test_summary_counts_routes_and_escalations() -> None:
    auditor = _CountingAuditor(_report(True, "pass"))
    results = [
        Pipeline(planner=_FixedPlanner(Route.AUDIT), auditor=auditor, reviewer=_FixedReviewer("escalate")).run("W3-M002"),
        Pipeline(planner=_FixedPlanner(Route.AUDIT), auditor=auditor, reviewer=_FixedReviewer("agree")).run("W3-M002"),
        Pipeline(planner=_FixedPlanner(Route.MANUAL)).run("W3-M002"),
    ]
    summary = pipeline_summary(results)
    assert summary["total"] == 3
    assert summary["by_route"] == {"audit": 2, "manual": 1}
    assert summary["escalated"] == 1


# ---------------------------------------------------------------- 真链路


def test_real_pipeline_on_clean_case() -> None:
    result = Pipeline().run("W3-N001")
    assert result.decision.route is Route.AUDIT
    assert result.final_can_pay is True


def test_real_pipeline_never_relaxes_blocked_case() -> None:
    result = Pipeline().run("W3-M002")
    assert result.final_can_pay is False
    assert result.final_disposition in {"manual", "reject"}
