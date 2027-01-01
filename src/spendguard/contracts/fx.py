"""多币种业务与合成汇率快照契约（SG-34）。

硬约束：
1. 金额精确到 0.01（ROUND_HALF_UP），汇率精确到 0.000001（6 位小数），全部 Decimal 禁止 float。
2. 保留原币金额与本位币（CNY）折算金额，不同币种绝不直接相加。
3. 缺失有效汇率快照时绝不静默使用默认汇率；历史已确认折算快照永久不可变，不受后续新汇率改写。
4. 仅维护合成汇率，绝不调用真实银行或外部收费接口。
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal, ROUND_HALF_UP
import secrets
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .money import Currency, Money, exact_amount, q2

STRICT = ConfigDict(frozen=True, extra="forbid")
RATE_Q = Decimal("0.000001")
EXACT_Q = Decimal("0.00000001")


def exact_rate(value: Decimal) -> Decimal:
    """外部汇率输入必须为正有限数，小数最多 6 位。"""
    if not value.is_finite() or value <= 0 or value >= Decimal("1e9"):
        raise ValueError("汇率须为正有限数字")
    q = value.quantize(RATE_Q, rounding=ROUND_HALF_UP)
    if value != q:
        raise ValueError("汇率小数位数最多 6 位")
    return q


def q6(value: Decimal) -> Decimal:
    return value.quantize(RATE_Q, rounding=ROUND_HALF_UP)


def q8(value: Decimal) -> Decimal:
    return value.quantize(EXACT_Q, rounding=ROUND_HALF_UP)


class FxRateSnapshot(BaseModel):
    """合成汇率快照（仅追加不可变）。"""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    rate_id: str = Field(default_factory=lambda: "FX-" + secrets.token_hex(8), min_length=1, max_length=64)
    base_currency: Currency
    quote_currency: Literal["CNY"] = "CNY"
    rate: Decimal
    rate_date: date
    source: str = Field(min_length=1, max_length=80)
    source_version: str = Field(min_length=1, max_length=64)
    operator: str = Field(min_length=1, max_length=64)
    reference: str = Field(min_length=1, max_length=64)
    note: str = Field(default="", max_length=300)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)
    synthetic: Literal[True] = True

    @field_validator("rate")
    @classmethod
    def _check_rate(cls, v: Decimal) -> Decimal:
        return exact_rate(v)

    @model_validator(mode="after")
    def _check_pair(self) -> "FxRateSnapshot":
        if self.base_currency == "CNY":
            raise ValueError("人民币本位币恒为 1.000000，无需单独登记 CNY 汇率")
        return self


class FxRateBook(BaseModel):
    model_config = STRICT

    version: int = Field(ge=0)
    rates: tuple[FxRateSnapshot, ...] = ()

    def lookup(self, currency: Currency, as_of: date) -> FxRateSnapshot | None:
        """按截止日选取最新不晚于 as_of 的有效合成汇率快照；绝不返回未来汇率或默认汇率。"""
        eligible = [r for r in self.rates if r.base_currency == currency and r.rate_date <= as_of]
        if not eligible:
            return None
        best_idx = max(range(len(eligible)), key=lambda i: (eligible[i].rate_date, i))
        return eligible[best_idx]

    def lookup_tuple(self, currency: str, as_of: date) -> tuple[Decimal, date, str, str] | None:
        snap = self.lookup(currency, as_of)  # type: ignore[arg-type]
        if snap is None:
            return None
        return (snap.rate, snap.rate_date, snap.source, snap.source_version)

    def used_references(self) -> set[str]:
        return {r.reference for r in self.rates}

    def by_idem(self) -> dict[str, FxRateSnapshot]:
        return {r.idempotency_key: r for r in self.rates if r.idempotency_key}


class ConfirmedFxConversion(BaseModel):
    """已确认的外币折算历史快照（永久不可变，后续新汇率不会静默改写此记录）。"""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    conversion_id: str = Field(default_factory=lambda: "FXC-" + secrets.token_hex(8), min_length=1, max_length=64)
    source_ref: str = Field(min_length=1, max_length=64)
    original_amount: Money
    quote_currency: Literal["CNY"] = "CNY"
    applied_rate_id: str = Field(min_length=1, max_length=64)
    applied_rate: Decimal
    rate_date: date
    rate_source: str = Field(min_length=1, max_length=80)
    rate_source_version: str = Field(min_length=1, max_length=64)
    exact_cny: Decimal
    converted_cny: Money
    rounding_diff_cny: Decimal
    rounding_rule: Literal["ROUND_HALF_UP_0.01"] = "ROUND_HALF_UP_0.01"
    confirmed_on: date
    operator: str = Field(min_length=1, max_length=64)
    reference: str = Field(min_length=1, max_length=64)
    note: str = Field(default="", max_length=300)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)

    @field_validator("applied_rate")
    @classmethod
    def _q_r(cls, v: Decimal) -> Decimal:
        return q6(v)

    @field_validator("exact_cny", "rounding_diff_cny")
    @classmethod
    def _q_e(cls, v: Decimal) -> Decimal:
        return q8(v)

    @model_validator(mode="after")
    def _check_amounts(self) -> "ConfirmedFxConversion":
        exact_amount(self.original_amount.amount)
        if self.converted_cny.currency != "CNY":
            raise ValueError("折算目标币种须为 CNY")
        return self


class ConfirmedFxBook(BaseModel):
    model_config = STRICT

    version: int = Field(ge=0)
    conversions: tuple[ConfirmedFxConversion, ...] = ()

    def used_references(self) -> set[str]:
        return {c.reference for c in self.conversions}

    def by_idem(self) -> dict[str, ConfirmedFxConversion]:
        return {c.idempotency_key: c for c in self.conversions if c.idempotency_key}


class FxTranslationRow(BaseModel):
    model_config = STRICT

    label: str
    original_amount: Money
    applied_rate_id: str | None = None
    applied_rate: str | None = None
    rate_date: date | None = None
    rate_source: str | None = None
    rate_source_version: str | None = None
    exact_cny: str | None = None
    converted_cny: Decimal | None = None
    rounding_diff_cny: str | None = None
    missing_rate: bool = False

    @field_validator("converted_cny")
    @classmethod
    def _q_c(cls, v: Decimal | None) -> Decimal | None:
        return q2(v) if v is not None else None


class FxValuationSnapshot(BaseModel):
    model_config = STRICT

    company: str
    as_of: date
    rate_version: int = Field(ge=0)
    rounding_rule: Literal["ROUND_HALF_UP_0.01"] = "ROUND_HALF_UP_0.01"
    rate_precision: Literal["0.000001"] = "0.000001"
    totals_by_currency: dict[str, str] = Field(default_factory=dict)
    rows: tuple[FxTranslationRow, ...] = ()
    missing_rate_currencies: tuple[str, ...] = ()
    consolidated_cny_available: bool
    sum_of_rounded_lines_cny: Decimal | None = None
    rounded_of_exact_sum_cny: Decimal | None = None
    rounding_adjustment_cny: Decimal = Decimal("0.00")
    confirmed_conversions_count: int = Field(ge=0, default=0)
    notes: tuple[str, ...] = ()

    @field_validator("sum_of_rounded_lines_cny", "rounded_of_exact_sum_cny")
    @classmethod
    def _q_opt(cls, v: Decimal | None) -> Decimal | None:
        return q2(v) if v is not None else None

    @field_validator("rounding_adjustment_cny")
    @classmethod
    def _q_adj(cls, v: Decimal) -> Decimal:
        return q2(v)


__all__ = [
    "ConfirmedFxBook",
    "ConfirmedFxConversion",
    "FxRateBook",
    "FxRateSnapshot",
    "FxTranslationRow",
    "FxValuationSnapshot",
    "exact_rate",
    "q6",
    "q8",
]
