"""月结工作底稿与管理报表契约（SG-36）。

硬约束：
1. 按会计期间（YYYY-MM）不可变追加保存版本，已生成版本绝不被静默覆盖。
2. 整合资金变动、应收余额、应付余额、预算执行、银行流水核对、未结差异、内部调拨、外币折算与 SG-17 月结检查结果。
3. 缺少完整会计科目、复式记账与总账过账依据时，显式标注利润、营业收入、资产负债表指标暂不可计算，绝不伪造三大报表。
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .money import q2

STRICT = ConfigDict(frozen=True, extra="forbid")


class WorkpaperVersionMeta(BaseModel):
    model_config = STRICT

    period: str = Field(pattern=r"^\d{4}-\d{2}$")
    version: int = Field(ge=0)
    as_of: date
    saved: bool = True
    created_at: str
    created_by: str
    reference: str
    note: str = ""
    idempotency_key: str | None = None
    source_versions: dict[str, int] = Field(default_factory=dict)


class CloseWorkpaperSnapshot(BaseModel):
    model_config = STRICT

    company: str
    meta: WorkpaperVersionMeta
    formal_close_executed: Literal[False] = False
    ready_for_close_review: bool

    # 核心管理报表（全部由真实业务模块计算，绝不硬编码）
    cash_movement_report: dict[str, Any]
    receivables_balance_report: dict[str, Any]
    payables_balance_report: dict[str, Any]
    budget_execution_report: dict[str, Any]
    bank_reconciliation_report: dict[str, Any]
    open_variance_report: dict[str, Any]
    internal_transfer_report: dict[str, Any]
    fx_translation_report: dict[str, Any]
    month_end_close_check: dict[str, Any]
    reversal_impacts: tuple[dict[str, Any], ...] = ()
    uncomputable_accounting_metrics: tuple[dict[str, Any], ...] = ()
    notes: tuple[str, ...] = ()


class WorkpaperFieldDiff(BaseModel):
    model_config = STRICT

    section: str
    field: str
    from_value: str
    to_value: str
    delta: str | None = None
    explanation: str


class WorkpaperComparison(BaseModel):
    model_config = STRICT

    company: str
    period: str
    from_version: int = Field(ge=1)
    to_version: int = Field(ge=1)
    from_as_of: date
    to_as_of: date
    diffs: tuple[WorkpaperFieldDiff, ...] = ()
    new_reversals: tuple[dict[str, Any], ...] = ()
    reversal_summary: str
    identical: bool


__all__ = [
    "CloseWorkpaperSnapshot",
    "WorkpaperComparison",
    "WorkpaperFieldDiff",
    "WorkpaperVersionMeta",
]
