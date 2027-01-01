"""付款日历、待补事项、账户风险、预算占用与已承诺支出契约（SG-07 · V2.0）。

硬约束：
1. 全部模型 frozen=True, extra="forbid"，金额严格使用 Money / Decimal。
2. 合同额度、预算占用与已承诺支出分别列示，互不混算。
3. 被暂缓/阻断的付款申请（如超出当期可用到期额度）绝对不得直接计入已承诺支出。
"""
from __future__ import annotations

from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .money import Currency, Money

STRICT = ConfigDict(frozen=True, extra="forbid")

CalendarBucket = Literal["due", "upcoming", "future", "pending_trigger"]
AccountRiskKind = Literal["missing_registration", "pending_approval", "expired", "expiring_soon", "mismatch_blocked"]
TodoCategory = Literal[
    "contract_evidence",
    "supplement_confirm",
    "acceptance_missing",
    "over_due_quota",
    "payee_account",
    "budget",
    "ledger_missing",
    "general_remediation",
]


class CalendarNodeItem(BaseModel):
    model_config = STRICT

    contract_no: str
    supplier: str
    node_id: str
    label: str
    stage: str
    doc_version: str
    amount: Money
    due_on: date | None = None
    bucket: CalendarBucket
    days_until_due: int | None = None
    clause_no: str | None = None
    page: int | None = None
    quote: str | None = None
    trigger_note: str = ""


class HeldRequestItem(BaseModel):
    """被暂缓或阻断的付款申请。included_in_committed 恒为 False，不得计入已承诺支出。"""

    model_config = STRICT

    report_id: str | None = None
    case_id: str
    contract_no: str
    request_no: str
    supplier: str
    as_of: date
    requested_amount: Money
    due_amount: Money | None = None
    in_flight_amount: Money | None = None
    available_due_amount: Money | None = None
    overage_amount: Money | None = None
    disposition: str
    hold_codes: tuple[str, ...] = ()
    hold_reasons: tuple[str, ...] = ()
    included_in_committed: Literal[False] = False


class AccountRiskItem(BaseModel):
    model_config = STRICT

    supplier: str
    contract_no: str | None = None
    risk_kind: AccountRiskKind
    severity: Literal["high", "medium"]
    detail: str
    effective_version: int | None = None
    effective_to: date | None = None


class TodoItem(BaseModel):
    model_config = STRICT

    todo_id: str
    category: TodoCategory
    priority: Literal["high", "medium"]
    contract_no: str | None = None
    request_no: str | None = None
    supplier: str | None = None
    title: str
    action_required: str
    source_ref: str = ""


class BudgetSummaryItem(BaseModel):
    model_config = STRICT

    budget_id: str
    scope_kind: str
    label: str
    period: str
    active_on_day: bool
    limit_amount: Money
    reserved_amount: Money
    committed_amount: Money
    available_amount: Money


class PaymentCalendarSnapshot(BaseModel):
    """按审核日汇总的企业付款日历、暂缓申请、账户风险、预算占用与待补事项快照。"""

    model_config = STRICT

    as_of: date
    upcoming_days: int = Field(ge=1, le=365)
    currency: Currency = "CNY"
    due_total: Money
    upcoming_total: Money
    paid_amount: Money
    in_flight_amount: Money
    committed_outflow: Money
    held_amount: Money
    due_nodes: tuple[CalendarNodeItem, ...] = ()
    upcoming_nodes: tuple[CalendarNodeItem, ...] = ()
    other_nodes: tuple[CalendarNodeItem, ...] = ()
    held_requests: tuple[HeldRequestItem, ...] = ()
    account_risks: tuple[AccountRiskItem, ...] = ()
    todos: tuple[TodoItem, ...] = ()
    budgets: tuple[BudgetSummaryItem, ...] = ()
    notes: tuple[str, ...] = ()


__all__ = [
    "AccountRiskItem",
    "AccountRiskKind",
    "BudgetSummaryItem",
    "CalendarBucket",
    "CalendarNodeItem",
    "HeldRequestItem",
    "PaymentCalendarSnapshot",
    "TodoCategory",
    "TodoItem",
]
