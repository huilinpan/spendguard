"""H 批（V5.2 · SG-70 至 SG-73）：滚动预算审批版本、外币敞口估值与 13 周滚动现金预测契约。

硬约束：
1. 全部模型 frozen=True, extra="forbid"，金额与汇率全程使用 Decimal，禁止 float。
2. 滚动预算调剂未完成审批绝不生效；父级额度与子级额度禁止相加或跨范围调剂。
3. 外币估值变动绝不改写原币与确认日原值，不自动结售汇或自动过账，显式定义币种最小单位。
4. 13 周预测严格冻结预测时点可知信息，历史快照不可被当前状态覆盖，无后验样本仅报情景差额。
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
import secrets
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .money import Money

STRICT = ConfigDict(frozen=True, extra="forbid")

# 显式定义各支持币种最小单位（后续新增币种必须显式在此声明精度，绝不静默假定 2 位）
CURRENCY_MINOR_UNITS: dict[str, int] = {
    "CNY": 2,
    "USD": 2,
    "EUR": 2,
    "HKD": 2,
    "JPY": 0,
}


def quantize_currency(amount: Decimal, currency: str) -> Decimal:
    places = CURRENCY_MINOR_UNITS.get(currency)
    if places is None:
        raise ValueError(f"未定义币种 {currency} 的最小记账单位精度")
    step = Decimal("1") if places == 0 else Decimal("1").scaleb(-places)
    return amount.quantize(step, rounding=ROUND_HALF_UP)


BudgetRevisionKind = Literal["annual_target", "monthly_rolling", "transfer"]
BudgetRevisionAction = Literal["propose", "approve", "reject"]
BudgetRevisionStatus = Literal["pending", "approved", "rejected"]
FxExposureDirection = Literal["receivable", "payable", "cash_holding"]
FxExposureAction = Literal["recognize", "settle"]


class BudgetRevisionEvent(BaseModel):
    """写入 sg_budget_revisions 的不可变滚动预算提案与审批事件。"""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    version: int = Field(ge=1)
    event_id: str = Field(default_factory=lambda: secrets.token_hex(12), pattern=r"^[0-9a-f]{24}$")
    proposal_id: str = Field(min_length=1, max_length=64)
    kind: BudgetRevisionKind
    action: BudgetRevisionAction
    effective_on: date
    expected_budget_version: int = Field(ge=0)
    from_budget_id: str | None = Field(default=None, min_length=1, max_length=64)
    to_budget_id: str | None = Field(default=None, min_length=1, max_length=64)
    target_budget_id: str | None = Field(default=None, min_length=1, max_length=64)
    amount: Money
    new_limit: Money | None = None
    actor: str = Field(min_length=1, max_length=64)
    reference: str = Field(min_length=1, max_length=80)
    reason: str = Field(default="", max_length=300)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


class FxExposureEvent(BaseModel):
    """写入 sg_fx_exposures 的不可变外币确认与结算事件（原值永不改写）。"""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    version: int = Field(ge=1)
    event_id: str = Field(default_factory=lambda: secrets.token_hex(12), pattern=r"^[0-9a-f]{24}$")
    exposure_id: str = Field(min_length=1, max_length=64)
    action: FxExposureAction
    direction: FxExposureDirection
    source_ref: str = Field(min_length=1, max_length=128)
    counterparty: str = Field(min_length=1, max_length=120)
    currency: str = Field(min_length=3, max_length=8)
    minor_units: int = Field(ge=0, le=4)
    foreign_amount: Decimal  # 允许负余额（如外币透支/红冲敞口）
    event_date: date
    applied_rate_id: str = Field(min_length=1, max_length=64)
    applied_rate: Decimal
    rate_date: date
    rate_source: str = Field(min_length=1, max_length=80)
    rate_source_version: str = Field(min_length=1, max_length=64)
    exact_cny: Decimal
    cny_amount: Decimal
    rounding_diff_cny: Decimal
    realized_fx_diff_cny: Decimal = Decimal("0.00")
    # 旧行无分摊字段时只读重建，不回写。
    allocated_book_cny: Decimal | None = None
    book_rounding_adjustment_cny: Decimal | None = None
    remaining_book_cny: Decimal | None = None
    requested_rate_id: str | None = None
    actor: str = Field(min_length=1, max_length=64)
    reference: str = Field(min_length=1, max_length=80)
    note: str = Field(default="", max_length=300)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


class WeeklyForecastBucket(BaseModel):
    """13 周滚动现金预测单周明细。"""

    model_config = STRICT

    week_index: int = Field(ge=1, le=13)
    week_start: date
    week_end: date
    opening_balance: Decimal
    inflow: Decimal
    outflow: Decimal
    ending_balance: Decimal
    gap_amount: Decimal
    item_refs: tuple[str, ...] = ()


class WeeklyScenarioSeries(BaseModel):
    """单一情景（confirmed / expected / stress）的 13 周预测序列。"""

    model_config = STRICT

    scenario: Literal["confirmed", "expected", "stress"]
    label: str
    opening_balance: Decimal
    total_inflow: Decimal
    total_outflow: Decimal
    ending_balance: Decimal
    min_balance: Decimal
    first_gap_week: int | None = None
    weeks: tuple[WeeklyForecastBucket, ...] = ()
    assumptions: tuple[str, ...] = ()


class FrozenWeeklyForecast(BaseModel):
    """不可变冻结保存的 13 周滚动现金预测快照（写入 sg_rolling_forecasts，永不被重算覆盖）。"""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    version: int = Field(ge=1)
    forecast_id: str = Field(default_factory=lambda: "WF-" + secrets.token_hex(8), min_length=1, max_length=64)
    forecast_as_of: date
    horizon_weeks: int = Field(default=13, ge=1, le=26)
    opening_balance_cny: Decimal
    frozen_disputed_ar_cny: Decimal
    frozen_held_requests_cny: Decimal
    frozen_source_versions: dict[str, int] = Field(default_factory=dict)
    # 旧快照没有获知时点，不能用业务日期补造。短期首版内部保留完整投影供同日重放。
    knowledge_basis: Literal["legacy_unknown", "captured", "simulation", "restated"] = "legacy_unknown"
    knowledge_version: int | None = Field(default=None, ge=1)
    captured_at: datetime | None = None
    held_snapshot_sha256: str | None = None
    frozen_projection: dict[str, WeeklyScenarioSeries] | None = None
    scenarios: dict[str, WeeklyScenarioSeries] = Field(default_factory=dict)
    production_accuracy_promised: Literal[False] = False
    actor: str = Field(min_length=1, max_length=64)
    reference: str = Field(min_length=1, max_length=80)
    note: str = Field(default="", max_length=300)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


__all__ = [
    "BudgetRevisionAction",
    "BudgetRevisionEvent",
    "BudgetRevisionKind",
    "BudgetRevisionStatus",
    "CURRENCY_MINOR_UNITS",
    "FrozenWeeklyForecast",
    "FxExposureAction",
    "FxExposureDirection",
    "FxExposureEvent",
    "WeeklyForecastBucket",
    "WeeklyScenarioSeries",
    "quantize_currency",
]
