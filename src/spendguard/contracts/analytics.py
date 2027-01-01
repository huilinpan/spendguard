"""预算执行偏差分析与异常交易线索契约（SG-19 & SG-20 · V4.1）。

硬约束：
1. 全部金额、比率、日均消耗与偏差严格使用 Decimal / Money，禁止 float。
2. 预算执行偏差与合同额度独立核算（independent_of_contract_quota=True），纯只读分析（read_only=True）。
3. 全部模型冻结不可变（frozen=True, extra="forbid"）。
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .budgets import BudgetScopeKind
from .money import Money, q2

STRICT = ConfigDict(frozen=True, extra="forbid")

VarianceAlertLevel = Literal["normal", "watch", "warning", "over_budget"]
ClueKind = Literal[
    "price_spike",
    "price_drop_suspicious",
    "cross_supplier_premium",
    "round_amount_structuring",
    "burst_frequency",
    "dormant_supplier_reactivation",
]
ClueSeverity = Literal["info", "warn", "high"]


def _q4(v: Decimal) -> Decimal:
    return v.quantize(Decimal("0.0001"))


class BudgetVarianceLine(BaseModel):
    model_config = STRICT

    budget_id: str = Field(min_length=1, max_length=64)
    scope_kind: BudgetScopeKind
    department: str | None = None
    project: str | None = None
    period: str = Field(min_length=1, max_length=32)
    period_start: date
    period_end: date
    total_days: int = Field(ge=1)
    elapsed_days: int = Field(ge=0)
    elapsed_ratio: Decimal = Field(ge=Decimal("0"), le=Decimal("1"))
    limit_amount: Money
    reserved_amount: Money
    committed_amount: Money
    total_utilized: Money
    available_amount: Money
    utilization_ratio: Decimal = Field(ge=Decimal("0"))
    expected_linear_amount: Money
    pace_variance_amount: Decimal
    pace_variance_ratio: Decimal
    burn_rate_per_day: Money
    projected_period_end_spend: Money
    projected_overrun_amount: Money
    alert_level: VarianceAlertLevel
    alert_reasons: tuple[str, ...] = ()
    independent_of_contract_quota: Literal[True] = True

    @field_validator("elapsed_ratio", "utilization_ratio", "pace_variance_ratio")
    @classmethod
    def _norm_ratio(cls, v: Decimal) -> Decimal:
        return _q4(v)

    @field_validator("pace_variance_amount")
    @classmethod
    def _norm_money_dec(cls, v: Decimal) -> Decimal:
        return q2(v)


class BudgetVarianceSnapshot(BaseModel):
    model_config = STRICT

    company: str = Field(min_length=1, max_length=120)
    as_of: date
    budget_version: int = Field(ge=0)
    total_limit: Money
    total_reserved: Money
    total_committed: Money
    total_utilized: Money
    total_available: Money
    overall_utilization_ratio: Decimal = Field(ge=Decimal("0"))
    over_budget_count: int = Field(ge=0)
    warning_count: int = Field(ge=0)
    watch_count: int = Field(ge=0)
    normal_count: int = Field(ge=0)
    lines: tuple[BudgetVarianceLine, ...] = ()
    read_only: Literal[True] = True
    independent_note: str = "预算执行偏差与合同额度独立核算，只读分析不改写预算占用台账。"

    @field_validator("overall_utilization_ratio")
    @classmethod
    def _norm_overall(cls, v: Decimal) -> Decimal:
        return _q4(v)


class HistoricalPriceRecord(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    record_id: str = Field(min_length=1, max_length=64)
    supplier: str = Field(min_length=1, max_length=200)
    sku: str = Field(min_length=1, max_length=64)
    item_name: str = Field(default="", max_length=200)
    unit_price: Money
    quantity: Decimal = Field(default=Decimal("1"), gt=Decimal("0"))
    contract_no: str | None = Field(default=None, max_length=64)
    invoice_no: str | None = Field(default=None, max_length=64)
    recorded_on: date


class TransactionClueRecord(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    tx_id: str = Field(min_length=1, max_length=64)
    supplier: str = Field(min_length=1, max_length=200)
    amount: Money
    occurred_on: date
    contract_no: str | None = Field(default=None, max_length=64)
    request_no: str | None = Field(default=None, max_length=64)


class SkuPriceBaseline(BaseModel):
    model_config = STRICT

    sku: str = Field(min_length=1, max_length=64)
    sample_count: int = Field(ge=1)
    median_unit_price: Money
    min_unit_price: Money
    max_unit_price: Money
    suppliers: tuple[str, ...] = ()


class PriceAnomalyFinding(BaseModel):
    model_config = STRICT

    finding_id: str = Field(min_length=1, max_length=64)
    kind: ClueKind
    severity: ClueSeverity
    supplier: str = Field(min_length=1, max_length=200)
    sku: str | None = None
    current_value: str
    baseline_value: str
    deviation_ratio: Decimal
    evidence_refs: tuple[str, ...] = ()
    explanation: str
    requires_human_review: Literal[True] = True
    auto_blocks_payment: Literal[False] = False

    @field_validator("deviation_ratio")
    @classmethod
    def _norm_dev(cls, v: Decimal) -> Decimal:
        return _q4(v)


class TransactionCluesSnapshot(BaseModel):
    model_config = STRICT

    company: str = Field(min_length=1, max_length=120)
    as_of: date
    approval_threshold_cny: Money
    sku_baselines: tuple[SkuPriceBaseline, ...] = ()
    findings: tuple[PriceAnomalyFinding, ...] = ()
    high_count: int = Field(ge=0)
    warn_count: int = Field(ge=0)
    info_count: int = Field(ge=0)
    read_only: Literal[True] = True
    advisory_only: Literal[True] = True
    notes: tuple[str, ...] = (
        "价格波动与异常交易线索仅用于只读调查提醒（advisory_only=true, auto_blocks_payment=false），不替代五单确定性审核规则，亦不改写账本。",
    )


__all__ = [
    "BudgetVarianceLine",
    "BudgetVarianceSnapshot",
    "ClueKind",
    "ClueSeverity",
    "HistoricalPriceRecord",
    "PriceAnomalyFinding",
    "SkuPriceBaseline",
    "TransactionClueRecord",
    "TransactionCluesSnapshot",
    "VarianceAlertLevel",
]
