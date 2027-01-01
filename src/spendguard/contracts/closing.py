"""V4 月结检查清单、只读凭证草稿与经营扩展边界契约（SG-17 · V4）。

硬约束：
1. 所有金额严格使用 Decimal / Money。
2. 未达账项与核销差异逐项绑定明确责任角色（owner_role）、依赖项与下一步动作（逐项可追责）。
3. 未收款应收与未付应付支持跨期结转（carry_forward_allowed），不错误阻断月末复核。
4. 凭证草稿强制借贷平衡（SUM(debit) == SUM(credit) > 0），且 status="draft_only", posted=False，绝不自动过账。
5. 未接入会计科目、期间、已过账总账凭证及分摊依据时，利润/毛利/税额/部门分摊显式标记
   uncomputable_missing_accounting_basis，绝不从银行流水强行推算。
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import secrets
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .money import Money, q2

STRICT = ConfigDict(frozen=True, extra="forbid")

CloseItemKind = Literal[
    "unmatched_bank_entry",
    "pending_identity_bank",
    "unconfirmed_candidate",
    "held_payment_request",
    "open_dispute",
    "uncollected_receivable_carryforward",
    "unpaid_payable_carryforward",
]
CloseDisposition = Literal["blocking_close", "carry_forward_allowed", "needs_evidence"]
D0 = Decimal("0.00")


class CloseChecklistItem(BaseModel):
    """月末结账前逐项可追责的未结/差异/结转事项。"""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    item_key: str = Field(min_length=1, max_length=100)
    kind: CloseItemKind
    disposition: CloseDisposition
    source_ref: str = Field(min_length=1, max_length=80)
    counterparty: str = Field(min_length=1, max_length=200)
    amount: Money
    owner_role: str = Field(min_length=1, max_length=80)
    dependency: str = Field(min_length=1, max_length=200)
    next_action: str = Field(min_length=1, max_length=300)
    due_on: date | None = None
    note: str = Field(default="", max_length=300)


class VoucherLine(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    side: Literal["debit", "credit"]
    account_code: str = Field(min_length=1, max_length=32)
    account_name: str = Field(min_length=1, max_length=80)
    counterparty: str = Field(min_length=1, max_length=200)
    amount: Money

    @model_validator(mode="after")
    def _pos(self) -> "VoucherLine":
        if self.amount.amount <= D0:
            raise ValueError("凭证分录金额须为正数")
        return self


class VoucherDraft(BaseModel):
    """基于已确认核销生成的只读记账凭证草稿（借贷必平，恒不自动过账）。"""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    voucher_id: str = Field(default_factory=lambda: "VD-" + secrets.token_hex(6), min_length=1, max_length=64)
    period: str = Field(pattern=r"^\d{4}-\d{2}$")
    booked_on: date
    source_allocation_id: str = Field(min_length=1, max_length=64)
    source_bank_txn_id: str | None = Field(default=None, max_length=64)
    source_open_item_ref: str = Field(min_length=1, max_length=64)
    summary: str = Field(min_length=1, max_length=300)
    lines: tuple[VoucherLine, ...]
    status: Literal["draft_only"] = "draft_only"
    posted: Literal[False] = False
    tax_policy_notice: str = (
        "会计政策、适用税率与总账科目映射须由持证财务人员按企业适用会计准则独立核实，本草稿绝不自动过账。"
    )

    @model_validator(mode="after")
    def _check_balanced(self) -> "VoucherDraft":
        debits = q2(sum((l.amount.amount for l in self.lines if l.side == "debit"), D0))
        credits = q2(sum((l.amount.amount for l in self.lines if l.side == "credit"), D0))
        if debits <= D0 or debits != credits:
            raise ValueError(f"凭证草稿借贷不平：借方 {debits} != 贷方 {credits}")
        return self


class ManagementExtensionMetric(BaseModel):
    """经营扩展指标：缺完整会计依据时显式标记无法计算，绝不臆测。"""

    model_config = STRICT

    metric_id: Literal["monthly_profit", "gross_margin", "tax_payable", "department_cost_allocation"]
    name: str
    status: Literal["uncomputable_missing_accounting_basis"] = "uncomputable_missing_accounting_basis"
    value: Decimal | None = None
    missing_dependencies: tuple[str, ...]
    explanation: str


class MonthEndCloseSnapshot(BaseModel):
    model_config = STRICT

    period: str = Field(pattern=r"^\d{4}-\d{2}$")
    period_start: date
    period_end: date
    as_of: date
    company: str
    formal_close_executed: Literal[False] = False
    ready_for_close_review: bool
    blocking_count: int = Field(ge=0)
    needs_evidence_count: int = Field(ge=0)
    carry_forward_count: int = Field(ge=0)
    total_checklist_count: int = Field(ge=0)
    unmatched_bank_total: Money
    carry_forward_ar_total: Money
    carry_forward_ap_total: Money
    reconciliation_diff_total: Money
    checklist: tuple[CloseChecklistItem, ...] = ()
    voucher_drafts: tuple[VoucherDraft, ...] = ()
    management_metrics: tuple[ManagementExtensionMetric, ...] = ()
    dependency_checklist: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()


__all__ = [
    "CloseChecklistItem",
    "CloseDisposition",
    "CloseItemKind",
    "ManagementExtensionMetric",
    "MonthEndCloseSnapshot",
    "VoucherDraft",
    "VoucherLine",
]
