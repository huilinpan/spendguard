"""多资金账户档案与企业内部调拨契约（SG-33 · 多人民币账户与内部调拨；兼容 SG-34 多币种账户）。

硬约束：
1. 全部模型 frozen=True, extra="forbid"，金额严格采用 Decimal / Money，禁止 float。
2. 内部调拨仅记录配对关系与不可变冲销事件，绝不篡改或删除原始银行流水（sg_bank_entries）。
3. 企业内部完整调拨在企业合计层面净额恒为 0.00，且不计入外部收入或支出；单边未达单独展示。
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import secrets
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .money import Currency, Money, exact_amount, q2

STRICT = ConfigDict(frozen=True, extra="forbid")

AccountKind = Literal["basic", "general", "special", "fx"]
AccountStatus = Literal["active", "frozen", "closed"]
TransferEventKind = Literal["pair", "unmatched_leg", "reverse"]
TransferStatus = Literal["paired", "in_transit_out_only", "in_transit_in_only", "reversed"]


class TreasuryAccount(BaseModel):
    """企业资金账户不可变档案（按企业 owner 隔离，账户简称 account_label 企业内唯一）。"""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    account_id: str = Field(default_factory=lambda: "TA-" + secrets.token_hex(8), min_length=1, max_length=64)
    account_label: str = Field(min_length=1, max_length=100)
    bank_name: str = Field(min_length=1, max_length=120)
    masked_no: str = Field(min_length=4, max_length=64)
    currency: Currency = "CNY"
    account_kind: AccountKind = "general"
    status: AccountStatus = "active"
    opened_on: date
    operator: str = Field(min_length=1, max_length=64)
    reference: str = Field(min_length=1, max_length=64)
    note: str = Field(default="", max_length=300)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


class TreasuryAccountBook(BaseModel):
    model_config = STRICT

    version: int = Field(ge=0)
    accounts: tuple[TreasuryAccount, ...] = ()

    def by_label(self) -> dict[str, TreasuryAccount]:
        # 同 label 追加状态更新时取最新版本
        return {a.account_label: a for a in self.accounts}

    def by_id(self) -> dict[str, TreasuryAccount]:
        return {a.account_id: a for a in self.accounts}

    def used_references(self) -> set[str]:
        return {a.reference for a in self.accounts}

    def by_idem(self) -> dict[str, TreasuryAccount]:
        return {a.idempotency_key: a for a in self.accounts if a.idempotency_key}


class InternalTransferEvent(BaseModel):
    """企业内部账户调拨不可变事件（成对配对、单边未达登记或反向冲销）。"""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    event_id: str = Field(default_factory=lambda: "ITE-" + secrets.token_hex(8), min_length=1, max_length=64)
    transfer_id: str = Field(default_factory=lambda: "IT-" + secrets.token_hex(8), min_length=1, max_length=64)
    kind: TransferEventKind
    from_account_label: str = Field(min_length=1, max_length=100)
    to_account_label: str = Field(min_length=1, max_length=100)
    outflow_bank_entry_id: str | None = Field(default=None, min_length=1, max_length=64)
    inflow_bank_entry_id: str | None = Field(default=None, min_length=1, max_length=64)
    amount: Money
    transfer_date: date
    settlement_released_on: date | None = None
    outflow_booked_on: date | None = None
    inflow_booked_on: date | None = None
    status: TransferStatus
    reverses_event_id: str | None = Field(default=None, min_length=1, max_length=64)
    operator: str = Field(min_length=1, max_length=64)
    reference: str = Field(min_length=1, max_length=64)
    note: str = Field(default="", max_length=300)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)

    @model_validator(mode="after")
    def _validate_transfer(self) -> "InternalTransferEvent":
        if self.amount.amount <= 0:
            raise ValueError("调拨金额须为正数")
        exact_amount(self.amount.amount)
        if self.from_account_label == self.to_account_label:
            raise ValueError("内部调拨转出账户与转入账户不能相同")
        if self.kind == "pair":
            if not self.outflow_bank_entry_id or not self.inflow_bank_entry_id:
                raise ValueError("成对内部调拨必须同时关联转出流水与转入流水")
            if self.outflow_bank_entry_id == self.inflow_bank_entry_id:
                raise ValueError("转出与转入不能为同一条银行流水")
            if self.status != "paired":
                raise ValueError("成对调拨事件状态必须为 paired")
        elif self.kind == "unmatched_leg":
            if bool(self.outflow_bank_entry_id) == bool(self.inflow_bank_entry_id):
                raise ValueError("单边未达调拨必须且只能提供转出或转入其中一侧流水")
            expected = "in_transit_out_only" if self.outflow_bank_entry_id else "in_transit_in_only"
            if self.status != expected:
                raise ValueError(f"单边未达调拨状态须为 {expected}")
        else:
            if not self.reverses_event_id or self.status != "reversed":
                raise ValueError("冲销调拨必须提供 reverses_event_id 且状态为 reversed")
        return self


class InternalTransferBook(BaseModel):
    model_config = STRICT

    version: int = Field(ge=0)
    events: tuple[InternalTransferEvent, ...] = ()

    def through(self, day: date) -> "InternalTransferBook":
        # 旧版跨日配对取较晚入账日，回放首笔时仅可见落地的一侧。
        history, released = [], {}
        for event in self.events:
            sides = [(event.outflow_bank_entry_id, event.outflow_booked_on),
                     (event.inflow_bank_entry_id, event.inflow_booked_on)]
            if event.kind == "reverse":
                for entry, _ in sides:
                    if entry:
                        released[entry] = event.transfer_date
                if event.transfer_date <= day:
                    history.append(event)
                continue
            booked = [d for entry, d in sides if entry and d]
            if not booked:
                continue
            effective = max(min(booked), event.settlement_released_on or date.min,
                            *(released.get(entry, date.min) for entry, _ in sides))
            if effective > day:
                continue
            if event.kind == "pair" and max(booked) > day:
                out = event.outflow_booked_on <= day
                absent = "inflow" if out else "outflow"
                event = event.model_copy(update={
                    "kind": "unmatched_leg", "transfer_date": effective,
                    "status": "in_transit_out_only" if out else "in_transit_in_only",
                    absent+"_bank_entry_id": None, absent+"_booked_on": None,
                })
            history.append(event)
        return self.model_copy(update={"events": tuple(history)})

    def latest_by_transfer(self) -> dict[str, InternalTransferEvent]:
        return {e.transfer_id: e for e in self.events}

    def active_transfers(self) -> tuple[InternalTransferEvent, ...]:
        return tuple(e for e in self.latest_by_transfer().values() if e.status != "reversed")

    def external_entries(self, bank_book):
        occupied = self.active_bank_entry_ids()
        return bank_book.model_copy(update={"entries": tuple(
            e for e in bank_book.entries if e.entry_id not in occupied)})

    def active_bank_entry_ids(self) -> set[str]:
        ids: set[str] = set()
        for t in self.active_transfers():
            if t.outflow_bank_entry_id:
                ids.add(t.outflow_bank_entry_id)
            if t.inflow_bank_entry_id:
                ids.add(t.inflow_bank_entry_id)
        return ids

    def used_references(self) -> set[str]:
        return {e.reference for e in self.events}

    def by_idem(self) -> dict[str, InternalTransferEvent]:
        return {e.idempotency_key: e for e in self.events if e.idempotency_key}


class AccountBalanceSummary(BaseModel):
    """单一资金账户截至 as_of 的余额明细与收支拆解（原币口径）。"""

    model_config = STRICT

    account_label: str
    account_id: str | None = None
    bank_name: str = ""
    masked_no: str = ""
    account_kind: AccountKind = "general"
    status: AccountStatus = "active"
    registered: bool = True
    currency: Currency = "CNY"
    opening_as_of: date | None = None
    opening_timing: str = "start_of_day"
    opening_balance: Decimal
    external_inflow: Decimal
    external_outflow: Decimal
    internal_transfer_in: Decimal
    internal_transfer_out: Decimal
    total_inflow: Decimal
    total_outflow: Decimal
    closing_balance: Decimal
    entry_count: int = Field(ge=0)
    pending_identity_count: int = Field(ge=0)
    cny_equivalent: Decimal | None = None
    fx_rate_used: str | None = None
    fx_rate_date: date | None = None
    fx_source: str | None = None
    fx_missing: bool = False

    @field_validator(
        "opening_balance", "external_inflow", "external_outflow",
        "internal_transfer_in", "internal_transfer_out",
        "total_inflow", "total_outflow", "closing_balance",
    )
    @classmethod
    def _q_m(cls, v: Decimal) -> Decimal:
        return q2(v)

    @field_validator("cny_equivalent")
    @classmethod
    def _q_opt(cls, v: Decimal | None) -> Decimal | None:
        return q2(v) if v is not None else None


class InternalTransferStatusRow(BaseModel):
    """截至 as_of 视角下的内部调拨状态（明确区分成对净额零与单边未达）。"""

    model_config = STRICT

    transfer_id: str
    event_id: str
    from_account_label: str
    to_account_label: str
    amount: Money
    transfer_date: date
    outflow_bank_entry_id: str | None = None
    inflow_bank_entry_id: str | None = None
    outflow_booked_on: date | None = None
    inflow_booked_on: date | None = None
    effective_status_as_of: Literal["paired_settled", "in_transit_out_only", "in_transit_in_only"]
    enterprise_net_effect: Decimal
    reference: str
    note: str = ""

    @field_validator("enterprise_net_effect")
    @classmethod
    def _q_net(cls, v: Decimal) -> Decimal:
        return q2(v)


class MultiAccountBalanceSnapshot(BaseModel):
    """企业多账户余额汇总与内部调拨净额核对快照。"""

    model_config = STRICT

    company: str
    as_of: date
    account_version: int = Field(ge=0)
    transfer_version: int = Field(ge=0)
    cashflow_version: int = Field(ge=0)
    bank_version: int = Field(ge=0)
    accounts: tuple[AccountBalanceSummary, ...] = ()
    totals_by_currency: dict[str, str] = Field(default_factory=dict)
    cny_only_total_balance: Decimal
    cny_external_inflow_total: Decimal
    cny_external_outflow_total: Decimal
    cny_paired_transfer_volume: Decimal
    cny_paired_transfer_net: Decimal
    cny_in_transit_net: Decimal
    paired_transfers: tuple[InternalTransferStatusRow, ...] = ()
    in_transit_transfers: tuple[InternalTransferStatusRow, ...] = ()
    has_foreign_currency: bool = False
    consolidated_cny_available: bool = True
    consolidated_cny_total: Decimal | None = None
    fx_rounding_adjustment_cny: Decimal = Decimal("0.00")
    missing_fx_currencies: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()

    @field_validator(
        "cny_only_total_balance", "cny_external_inflow_total", "cny_external_outflow_total",
        "cny_paired_transfer_volume", "cny_paired_transfer_net", "cny_in_transit_net",
        "fx_rounding_adjustment_cny",
    )
    @classmethod
    def _q_cny(cls, v: Decimal) -> Decimal:
        return q2(v)

    @field_validator("consolidated_cny_total")
    @classmethod
    def _q_cons(cls, v: Decimal | None) -> Decimal | None:
        return q2(v) if v is not None else None


class AccountDailyPoint(BaseModel):
    model_config = STRICT

    day: date
    opening_balance: Decimal
    inflow: Decimal
    outflow: Decimal
    closing_balance: Decimal
    event_refs: tuple[str, ...] = ()

    @field_validator("opening_balance", "inflow", "outflow", "closing_balance")
    @classmethod
    def _q_d(cls, v: Decimal) -> Decimal:
        return q2(v)


class AccountForecastRow(BaseModel):
    model_config = STRICT

    account_label: str
    currency: Currency = "CNY"
    start_balance: Decimal
    total_inflow: Decimal
    total_outflow: Decimal
    ending_balance: Decimal
    min_balance: Decimal
    first_gap_day: date | None = None
    daily: tuple[AccountDailyPoint, ...] = ()

    @field_validator("start_balance", "total_inflow", "total_outflow", "ending_balance", "min_balance")
    @classmethod
    def _q_a(cls, v: Decimal) -> Decimal:
        return q2(v)


class MultiAccountForecastSnapshot(BaseModel):
    model_config = STRICT

    company: str
    start_date: date
    end_date: date
    horizon_days: int = Field(ge=1, le=90)
    filter_account_label: str | None = None
    account_forecasts: tuple[AccountForecastRow, ...] = ()
    unassigned_outflow_total: Decimal
    unassigned_inflow_total: Decimal
    in_transit_transfer_total: Decimal
    consolidated_start_balance: Decimal
    consolidated_total_inflow: Decimal
    consolidated_total_outflow: Decimal
    consolidated_ending_balance: Decimal
    consolidated_min_balance: Decimal
    first_gap_day: date | None = None
    excluded_held_total: Decimal
    notes: tuple[str, ...] = ()

    @field_validator(
        "unassigned_outflow_total", "unassigned_inflow_total", "in_transit_transfer_total",
        "consolidated_start_balance", "consolidated_total_inflow", "consolidated_total_outflow",
        "consolidated_ending_balance", "consolidated_min_balance", "excluded_held_total",
    )
    @classmethod
    def _q_f(cls, v: Decimal) -> Decimal:
        return q2(v)


__all__ = [
    "AccountBalanceSummary",
    "AccountDailyPoint",
    "AccountForecastRow",
    "AccountKind",
    "AccountStatus",
    "InternalTransferBook",
    "InternalTransferEvent",
    "InternalTransferStatusRow",
    "MultiAccountBalanceSnapshot",
    "MultiAccountForecastSnapshot",
    "TransferEventKind",
    "TransferStatus",
    "TreasuryAccount",
    "TreasuryAccountBook",
]
