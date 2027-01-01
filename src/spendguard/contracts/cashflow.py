"""资金事件与七日余额预测快照契约（SG-12 · V2.2）。

硬约束：
1. 全部模型 frozen=True, extra="forbid"，金额与结余严格采用 Decimal（允许结余为负如 -5000.00 / -35000.00）。
2. 期初余额已反映的银行扣款绝不二次扣减；未确认匹配并排计算「若为同笔」与「若无关仍需付」双情景。
3. 情景假设（全额/部分/延期回款）只读测算（mutates_real_ledger=False），绝不改写真实应收或企业账本。
4. 被暂缓的超额付款申请（如 20,000 元 R-0624）显式排除出已承诺现金流出，并保留可追溯明细。
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import secrets
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .money import Currency, Money, q2
from .reconciliation import BankDirection

STRICT = ConfigDict(frozen=True, extra="forbid")

BalanceTiming = Literal["start_of_day", "after_booked_entries"]
PlannedEventCategory = Literal["payroll", "rent", "tax", "debt", "other_outflow", "other_inflow"]
DrilldownSourceKind = Literal[
    "opening_balance",
    "bank_actual",
    "payable_open_item",
    "receivable_scenario",
    "planned_event",
    "excluded_held_request",
]
MatchAssumptionMode = Literal["confirmed_only", "assume_matched", "assume_unrelated"]
ARScenarioMode = Literal["full", "partial", "delayed"]


class OpeningBalanceSnapshot(BaseModel):
    """企业银行期初余额登记（不可变追加）。"""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    snapshot_id: str = Field(default_factory=lambda: "OB-" + secrets.token_hex(8), min_length=1, max_length=64)
    account_label: str = Field(min_length=1, max_length=100)
    as_of: date
    balance_amount: Decimal
    currency: Currency = "CNY"
    balance_timing: BalanceTiming = "start_of_day"
    operator: str = Field(min_length=1, max_length=64)
    reference: str = Field(min_length=1, max_length=64)
    note: str = Field(default="", max_length=300)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)

    @field_validator("balance_amount")
    @classmethod
    def _quant(cls, v: Decimal) -> Decimal:
        if not v.is_finite():
            raise ValueError("期初余额必须为有限数字")
        return q2(v)


class PlannedCashEvent(BaseModel):
    """企业非采购类已承诺/计划收支事件（如工资、租金、税款等）。"""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    event_id: str = Field(default_factory=lambda: "CE-" + secrets.token_hex(8), min_length=1, max_length=64)
    category: PlannedEventCategory
    direction: BankDirection
    title: str = Field(min_length=1, max_length=120)
    counterparty: str = Field(min_length=1, max_length=200)
    amount: Money
    scheduled_on: date
    certainty: Literal["committed", "planned"] = "committed"
    account_label: str | None = Field(default=None, min_length=1, max_length=100)
    operator: str = Field(min_length=1, max_length=64)
    reference: str = Field(min_length=1, max_length=64)
    note: str = Field(default="", max_length=300)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)

    @model_validator(mode="after")
    def _check_event(self) -> "PlannedCashEvent":
        if self.amount.amount <= 0:
            raise ValueError("资金事件金额须为正数")
        return self


class CashflowBook(BaseModel):
    """企业资金期初余额与计划事件台账（仅追加）。"""

    model_config = STRICT

    version: int = Field(ge=0)
    opening_balances: tuple[OpeningBalanceSnapshot, ...] = ()
    planned_events: tuple[PlannedCashEvent, ...] = ()

    def latest_opening_on_or_before(self, day: date) -> OpeningBalanceSnapshot | None:
        eligible = [b for b in self.opening_balances if b.as_of <= day]
        if not eligible:
            return None
        # 按 (as_of, 追加顺序) 取最新
        best_idx = max(range(len(eligible)), key=lambda idx: (eligible[idx].as_of, idx))
        return eligible[best_idx]

    def used_references(self) -> set[str]:
        return {b.reference for b in self.opening_balances} | {e.reference for e in self.planned_events}

    def opening_by_idem(self) -> dict[str, OpeningBalanceSnapshot]:
        return {b.idempotency_key: b for b in self.opening_balances if b.idempotency_key}

    def event_by_idem(self) -> dict[str, PlannedCashEvent]:
        return {e.idempotency_key: e for e in self.planned_events if e.idempotency_key}


class DrilldownEvent(BaseModel):
    """可供页面点击下钻追溯至流水、发票、计划或暂缓申请的单条资金明细。"""

    model_config = STRICT

    event_id: str
    event_date: date
    source_kind: DrilldownSourceKind
    source_id: str
    source_ref: str
    label: str
    counterparty: str
    planned_or_actual: Literal["actual", "committed", "scenario_assumption", "excluded"]
    signed_delta: Decimal
    currency: Currency = "CNY"
    already_reflected_in_opening: bool = False
    linked_bank_entry_id: str | None = None
    linked_open_item_id: str | None = None
    linked_candidate_id: str | None = None
    detail: str = ""

    @field_validator("signed_delta")
    @classmethod
    def _q_delta(cls, v: Decimal) -> Decimal:
        return q2(v)


class DailyForecastPoint(BaseModel):
    model_config = STRICT

    day: date
    opening_balance: Decimal
    inflow: Decimal
    outflow: Decimal
    closing_balance: Decimal
    events: tuple[DrilldownEvent, ...] = ()

    @field_validator("opening_balance", "inflow", "outflow", "closing_balance")
    @classmethod
    def _q_money(cls, v: Decimal) -> Decimal:
        return q2(v)


class UnconfirmedMatchPair(BaseModel):
    model_config = STRICT

    candidate_id: str
    bank_entry_id: str
    bank_txn_id: str | None
    open_item_id: str
    source_ref: str
    counterparty: str
    amount: Money
    kind: str
    ambiguity_flag: bool
    detail: str


class ScenarioForecast(BaseModel):
    model_config = STRICT

    scenario_id: str
    label: str
    ar_mode: ARScenarioMode
    ar_assumed_inflow: Decimal
    ar_assumed_on: date | None = None
    match_assumption: MatchAssumptionMode
    opening_balance: Decimal
    total_inflow: Decimal
    total_outflow: Decimal
    ending_balance: Decimal
    min_balance: Decimal
    first_gap_day: date | None = None
    formula: str
    daily: tuple[DailyForecastPoint, ...]

    @field_validator("ar_assumed_inflow", "opening_balance", "total_inflow", "total_outflow", "ending_balance", "min_balance")
    @classmethod
    def _q_vals(cls, v: Decimal) -> Decimal:
        return q2(v)


class CashflowForecastSnapshot(BaseModel):
    model_config = STRICT

    calc_version: str = "SG-12-v1"
    start_date: date
    end_date: date
    horizon_days: int = Field(ge=1, le=90)
    cashflow_version: int = Field(ge=0)
    allocation_version: int = Field(ge=0)
    decision_version: int = Field(ge=0)
    mutates_real_ledger: Literal[False] = False
    opening_balance_before_day_entries: Decimal
    current_bank_balance: Decimal
    actual_booked_debits_reflected: Decimal
    actual_booked_credits_reflected: Decimal
    confirmed_payables_removed: Decimal
    total_ar_remaining: Decimal
    has_unconfirmed_match_ambiguity: bool
    unconfirmed_match_pairs: tuple[UnconfirmedMatchPair, ...] = ()
    excluded_held_requests: tuple[DrilldownEvent, ...] = ()
    scenarios: tuple[ScenarioForecast, ...] = ()
    notes: tuple[str, ...] = ()

    @field_validator(
        "opening_balance_before_day_entries",
        "current_bank_balance",
        "actual_booked_debits_reflected",
        "actual_booked_credits_reflected",
        "confirmed_payables_removed",
        "total_ar_remaining",
    )
    @classmethod
    def _q_summary(cls, v: Decimal) -> Decimal:
        return q2(v)


__all__ = [
    "ARScenarioMode",
    "BalanceTiming",
    "CashflowBook",
    "CashflowForecastSnapshot",
    "DailyForecastPoint",
    "DrilldownEvent",
    "DrilldownSourceKind",
    "MatchAssumptionMode",
    "OpeningBalanceSnapshot",
    "PlannedCashEvent",
    "PlannedEventCategory",
    "ScenarioForecast",
    "UnconfirmedMatchPair",
]
