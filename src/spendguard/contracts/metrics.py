"""只读财务指标目录与受控问答契约（SG-13 · V3.0）。

硬约束：
1. 所有金额严格使用 Decimal，禁止 float。
2. 每次指标查询与财务问答必须显式携带：企业范围、只读权限、截止日期、计量口径、全部底层台账版本戳。
3. 所有财务汇总必须附带明细列表且严格满足 sum(items.amount) == summary_value（可逐项重算）。
4. 受控问答仅限只读分析；付款、过账、发信、修改规则与缺凭证推算利润均明确拒绝。
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .money import q2

STRICT = ConfigDict(frozen=True, extra="forbid")

MetricId = Literal[
    "payable_due_summary",
    "receivable_aging_summary",
    "bank_reconciliation_status",
    "cashflow_7d_gap",
    "budget_utilization_summary",
    "held_requests_summary",
]
QAIntent = Literal[
    "cash_gap_why",
    "payable_due",
    "receivable_overdue",
    "bank_reconciliation",
    "budget_status",
    "held_requests",
    "unsupported_action",
    "unknown",
]


class MetricDefinition(BaseModel):
    model_config = STRICT

    metric_id: MetricId
    name: str
    formula: str
    unit: str = "CNY"
    scope_rules: str
    allowed_params: tuple[str, ...]
    read_only: Literal[True] = True


class LedgerVersionStamp(BaseModel):
    """查询时刻各底层企业台账版本戳，确保口径与结果可回放、可审计。"""

    model_config = STRICT

    company: str
    ledger_version: int = Field(ge=0)
    open_item_version: int = Field(ge=0)
    bank_entry_version: int = Field(ge=0)
    allocation_version: int = Field(ge=0)
    decision_version: int = Field(ge=0)
    receivables_version: int = Field(ge=0)
    cashflow_version: int = Field(ge=0)
    budget_version: int = Field(ge=0)


class MetricLineItem(BaseModel):
    model_config = STRICT

    item_ref: str
    label: str
    counterparty: str
    item_date: date | None = None
    category: str
    amount: Decimal
    evidence_note: str = ""

    @field_validator("amount")
    @classmethod
    def _q_amt(cls, v: Decimal) -> Decimal:
        return q2(v)


class MetricQueryResult(BaseModel):
    """单条只读财务指标结果：汇总值必须等于明细逐项重算之和。"""

    model_config = STRICT

    metric_id: MetricId
    metric_name: str
    as_of: date
    horizon_days: int | None = None
    scope_company: str
    permission_scope: Literal["enterprise_readonly"] = "enterprise_readonly"
    versions: LedgerVersionStamp
    formula: str
    summary_value: Decimal
    recomputed_from_items: Decimal
    breakdown: dict[str, str] = Field(default_factory=dict)
    items: tuple[MetricLineItem, ...] = ()
    notes: tuple[str, ...] = ()

    @field_validator("summary_value", "recomputed_from_items")
    @classmethod
    def _q_val(cls, v: Decimal) -> Decimal:
        return q2(v)

    @model_validator(mode="after")
    def _check_recomputable(self) -> "MetricQueryResult":
        calc = q2(sum((i.amount for i in self.items), Decimal("0.00")))
        if calc != self.recomputed_from_items or calc != self.summary_value:
            raise ValueError(
                f"指标 {self.metric_id} 汇总值（{self.summary_value}）与明细重算之和（{calc}）不一致"
            )
        return self


class ControlledQAResult(BaseModel):
    """受控只读财务问答结果（绝不调用付费模型计算金额，绝不触发写操作）。"""

    model_config = STRICT

    question: str
    routed_intent: QAIntent
    refused: bool = False
    refusal_reason: str = ""
    as_of: date
    scope_company: str
    permission_scope: Literal["enterprise_readonly"] = "enterprise_readonly"
    versions: LedgerVersionStamp
    answer_summary: str
    metrics: tuple[MetricQueryResult, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    read_only: Literal[True] = True


__all__ = [
    "ControlledQAResult",
    "LedgerVersionStamp",
    "MetricDefinition",
    "MetricId",
    "MetricLineItem",
    "MetricQueryResult",
    "QAIntent",
]
