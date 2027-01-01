"""预算准入核对器（SG-06 · V2.0）。

预算额度（企业/部门/项目）与合同额度（合同总额/分期到期额）完全独立核算，不能相互替代。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..contracts import DocumentSet, Finding
from ..contracts.budgets import BudgetAdmissionResult, BudgetBook, BudgetContext
from .anomaly import AnomalyCode as Code, spec


@dataclass(frozen=True)
class BudgetReview:
    version: int
    admission: BudgetAdmissionResult
    findings: tuple[Finding, ...]

    @property
    def passed(self) -> bool:
        return self.admission.passed

    def to_dict(self) -> dict[str, Any]:
        adm = self.admission
        return {
            "version": self.version,
            "as_of": adm.as_of.isoformat(),
            "request_no": adm.request_no,
            "requested_amount": format(adm.requested_amount.amount, ".2f"),
            "currency": adm.requested_amount.currency,
            "department": adm.department,
            "project": adm.project,
            "passed": adm.passed,
            "independent_note": "预算额度与合同额度独立核算，不能相互替代。",
            "items": [
                {
                    "budget_id": item.budget_id,
                    "scope_kind": item.scope_kind,
                    "label": item.label,
                    "period": item.period,
                    "limit_amount": format(item.limit_amount.amount, ".2f"),
                    "reserved_amount": format(item.reserved_amount.amount, ".2f"),
                    "committed_amount": format(item.committed_amount.amount, ".2f"),
                    "available_amount": format(item.available_amount.amount, ".2f"),
                    "requested_amount": format(item.requested_amount.amount, ".2f"),
                    "existing_state": item.existing_state,
                    "existing_amount": format(item.existing_amount.amount, ".2f") if item.existing_amount else None,
                    "incremental_amount": format(item.incremental_amount.amount, ".2f"),
                    "projected_available": format(item.projected_available.amount, ".2f"),
                    "passed": item.passed,
                    "reason": item.reason,
                }
                for item in adm.items
            ],
            "issues": list(adm.issues),
            "warnings": list(adm.warnings),
        }


def review_budget(
    ds: DocumentSet,
    book: BudgetBook,
    context: BudgetContext | None = None,
) -> BudgetReview:
    ctx = context or BudgetContext(
        department=(ds.payment_request.cost_center or ds.purchase_order.cost_center or None),
    )
    admission = book.check_admission(
        as_of=ds.as_of,
        amount=ds.payment_request.requested_amount,
        request_no=ds.payment_request.request_no,
        contract_no=ds.contract.contract_no,
        department=ctx.department,
        project=ctx.project,
        budget_ids=ctx.budget_ids,
    )
    findings: list[Finding] = []
    if not admission.passed:
        s = spec(Code.DATA_INVALID)
        first_fail = next((item for item in admission.items if not item.passed), None)
        findings.append(
            Finding(
                code=Code.DATA_INVALID.value,
                severity=s.default_severity,
                disposition=s.disposition,
                field_path="budget.admission",
                expected=format(first_fail.available_amount.amount, ".2f") if first_fail else "有效且余额充足的预算",
                actual=format(ds.payment_request.requested_amount.amount, ".2f"),
                delta=format(-first_fail.projected_available.amount, ".2f")
                if first_fail and first_fail.projected_available.amount < 0 else None,
                evidence=(ds.payment_request.doc_id,),
                message="预算准入未通过（预算与合同额度独立核算）：" + "；".join(admission.issues),
            )
        )
    return BudgetReview(version=book.version, admission=admission, findings=tuple(findings))


__all__ = ["BudgetReview", "review_budget"]
