"""资金调度建议与方案比较契约（SG-40 · P2）。

硬约束：
1. 全部模型 frozen=True, extra="forbid"，金额严格使用 Money / Decimal。
2. 严禁移动锁定款项（payroll / tax / negotiable=False），契约层强制 locked_items_moved=0。
3. 无可行解时明确列出全部冲突；人工确认绝不触发自动转账或写银行/调拨流水（auto_transfer_triggered=False）。
"""
from __future__ import annotations

from datetime import date
import secrets
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .money import Money

STRICT = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)


class TransferSuggestion(BaseModel):
    model_config = STRICT

    from_account_label: str = Field(min_length=1, max_length=100)
    to_account_label: str = Field(min_length=1, max_length=100)
    transfer_on: date
    amount: Money
    transfer_fee: Money = Field(default_factory=lambda: Money.of("0.00"))
    reason: str = Field(min_length=1, max_length=300)
    auto_executed: Literal[False] = False

    @model_validator(mode="after")
    def _check_accounts(self) -> "TransferSuggestion":
        if self.from_account_label == self.to_account_label:
            raise ValueError("内部调拨建议的转出与转入账户不得相同")
        if self.amount.amount <= 0:
            raise ValueError("调拨建议金额须为正数")
        return self


class ScheduleMoveSuggestion(BaseModel):
    model_config = STRICT

    obligation_id: str = Field(min_length=1, max_length=64)
    label: str = Field(min_length=1, max_length=120)
    account_label: str = Field(min_length=1, max_length=100)
    from_date: date
    to_date: date
    amount: Money
    cost: Money
    reason: str = Field(min_length=1, max_length=300)


class PlanDailyPoint(BaseModel):
    model_config = STRICT

    day: date
    account_balances: dict[str, str]
    total_balance: Money
    min_account_balance: Money
    daily_gap: Money


class TreasuryPlanCandidate(BaseModel):
    model_config = STRICT

    plan_id: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=120)
    feasible: bool
    daily_series: tuple[PlanDailyPoint, ...] = ()
    ending_balance: Money
    min_consolidated_balance: Money
    min_account_balance: Money
    total_gap: Money
    total_cost: Money
    transfer_suggestions: tuple[TransferSuggestion, ...] = ()
    schedule_moves: tuple[ScheduleMoveSuggestion, ...] = ()
    assumptions: tuple[str, ...] = ()
    conflicts: tuple[str, ...] = ()
    locked_items_moved: Literal[0] = 0


class TreasuryPlanComparison(BaseModel):
    model_config = STRICT

    company: str
    as_of: date
    horizon_end: date
    min_account_buffer: Money
    baseline: TreasuryPlanCandidate
    candidates: tuple[TreasuryPlanCandidate, ...] = ()
    recommended_plan_id: str | None = None
    infeasible_conflicts: tuple[str, ...] = ()
    requires_human_confirmation: Literal[True] = True
    auto_transfer_triggered: Literal[False] = False


class TreasuryPlanConfirmation(BaseModel):
    model_config = STRICT

    confirmation_id: str = Field(default_factory=lambda: "TPC-" + secrets.token_hex(6), min_length=1, max_length=64)
    plan_id: str = Field(min_length=1, max_length=64)
    as_of: date
    horizon_end: date
    reviewer: str = Field(min_length=1, max_length=64)
    reference: str = Field(min_length=1, max_length=64)
    note: str = Field(default="", max_length=400)
    confirmed_plan_summary: dict[str, Any] = Field(default_factory=dict)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)
    auto_transfer_triggered: Literal[False] = False


__all__ = [
    "PlanDailyPoint",
    "ScheduleMoveSuggestion",
    "TransferSuggestion",
    "TreasuryPlanCandidate",
    "TreasuryPlanComparison",
    "TreasuryPlanConfirmation",
]
