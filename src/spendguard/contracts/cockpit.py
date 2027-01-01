"""财务负责人驾驶舱契约（SG-35）。

硬约束：
1. 全部汇总指标均由真实业务模块（多账户资金、账本、应付、应收、预算、预测、风控、日历、调拨）实时计算，严禁硬编码伪造数字。
2. 每一项核心金额均可按 drilldown_items 逐笔复算，并附 reconciliation_checks 自校验结果。
3. 明确区分资金总余额、可用资金、预算可用余额、已付金额、在途金额与未来付款义务，避免跨模块重复计算。
4. 无法归属指定部门或供应商的数据单独列示于 unattributed_items。
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .money import q2

STRICT = ConfigDict(frozen=True, extra="forbid")


class CockpitDrilldownItem(BaseModel):
    model_config = STRICT

    module: str
    item_ref: str
    label: str
    account_label: str | None = None
    department: str | None = None
    supplier: str | None = None
    item_date: date | None = None
    currency: str = "CNY"
    amount: Decimal
    detail: str = ""

    @field_validator("amount")
    @classmethod
    def _q_amt(cls, v: Decimal) -> Decimal:
        return q2(v)


class CockpitReconciliationCheck(BaseModel):
    model_config = STRICT

    metric: str
    headline_value: str
    recomputed_from_items: str
    matched: bool
    formula: str


class CockpitOverviewSnapshot(BaseModel):
    model_config = STRICT

    company: str
    as_of: date
    horizon_days: int = Field(ge=1, le=90)
    filters: dict[str, str | None] = Field(default_factory=dict)

    # 1-3. 资金总余额、分账户与可用资金
    total_cash_cny: Decimal | None = None
    consolidated_cny_available: bool = True
    missing_fx_currencies: tuple[str, ...] = ()
    cny_only_cash: Decimal
    totals_by_currency: dict[str, str] = Field(default_factory=dict)
    accounts: tuple[dict[str, Any], ...] = ()
    available_cash_cny: Decimal | None = None
    available_cash_formula: str = "可用资金 = 企业折算资金总余额 - 账本在途付款占用（与预算可用余额、未来合同未到期义务严格区分）"

    # 4-5. 已付与在途金额（来自企业付款账本）
    paid_amount: Decimal
    in_flight_amount: Decimal

    # 6-7. 到期应付与逾期应收
    total_open_payables: Decimal
    due_payables: Decimal
    overdue_payables: Decimal
    total_open_receivables: Decimal
    overdue_receivables: Decimal

    # 8-9. 预算执行率与预算偏差
    budget_limit: Decimal
    budget_reserved: Decimal
    budget_committed: Decimal
    budget_utilized: Decimal
    budget_available: Decimal
    budget_utilization_ratio: str
    budget_over_count: int = Field(ge=0)
    budget_warning_count: int = Field(ge=0)
    budget_watch_count: int = Field(ge=0)
    budget_lines: tuple[dict[str, Any], ...] = ()

    # 10-11. 未来现金流预测与预计资金缺口
    forecast_ending_balance: Decimal
    forecast_min_balance: Decimal
    projected_cash_gap: Decimal
    first_gap_day: date | None = None
    excluded_held_total: Decimal

    # 12. 高风险供应商及未处理风险
    high_risk_suppliers: tuple[dict[str, Any], ...] = ()
    open_risk_case_count: int = Field(ge=0)

    # 13. 近期重要付款事项
    upcoming_payments: tuple[dict[str, Any], ...] = ()
    held_requests: tuple[dict[str, Any], ...] = ()

    # 14. 内部调拨与单边未达
    paired_transfer_count: int = Field(ge=0)
    paired_transfer_volume_cny: Decimal
    paired_transfer_net_cny: Decimal
    in_transit_transfer_count: int = Field(ge=0)
    in_transit_transfer_net_cny: Decimal
    in_transit_transfers: tuple[dict[str, Any], ...] = ()

    # 无法归属部门/供应商项单列 + 逐笔下钻 + 复算校验
    unattributed_items: tuple[CockpitDrilldownItem, ...] = ()
    drilldown: dict[str, tuple[CockpitDrilldownItem, ...]] = Field(default_factory=dict)
    reconciliation_checks: tuple[CockpitReconciliationCheck, ...] = ()
    read_only: Literal[True] = True
    notes: tuple[str, ...] = ()

    @field_validator(
        "cny_only_cash", "paid_amount", "in_flight_amount",
        "total_open_payables", "due_payables", "overdue_payables",
        "total_open_receivables", "overdue_receivables",
        "budget_limit", "budget_reserved", "budget_committed", "budget_utilized", "budget_available",
        "forecast_ending_balance", "forecast_min_balance", "projected_cash_gap", "excluded_held_total",
        "paired_transfer_volume_cny", "paired_transfer_net_cny", "in_transit_transfer_net_cny",
    )
    @classmethod
    def _q_m(cls, v: Decimal) -> Decimal:
        return q2(v)

    @field_validator("total_cash_cny", "available_cash_cny")
    @classmethod
    def _q_opt(cls, v: Decimal | None) -> Decimal | None:
        return q2(v) if v is not None else None


__all__ = [
    "CockpitDrilldownItem",
    "CockpitOverviewSnapshot",
    "CockpitReconciliationCheck",
]
