"""G 批（V5.1 · SG-66 至 SG-69）：业务来源映射、总分对账、合成期间锁定与内部管理样表契约。

硬约束：
1. 全部模型 frozen=True, extra="forbid"，金额全程使用 Money / Decimal，禁止 float。
2. 映射仅为合成示例且仅生成待核对草稿（status='draft'），审批/预算承诺绝不生成已付凭证。
3. 总分核对严格只读，两笔方向相反差异即使合计为零亦分别列出、绝不静默抵消。
4. 管理样表仅供合成核算验证，明确标记 statutory_report=False / audit_opinion=False / tax_filing_material=False，
   缺少期初或科目/现金流分类时显式标记不可计算。
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import secrets
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .money import Money

STRICT = ConfigDict(frozen=True, extra="forbid")

MappingSourceKind = Literal[
    "payable_invoice",
    "receivable_invoice",
    "expense_claim",
    "payment_settlement",
    "receipt_allocation",
    "refund",
    "internal_transfer",
]
MappingStageGroup = Literal["accrual", "settlement", "refund", "transfer"]
CashflowCategory = Literal["cash", "operating", "investing", "financing"]
StatementSection = Literal[
    "current_asset",
    "non_current_asset",
    "current_liability",
    "non_current_liability",
    "equity",
    "revenue",
    "cost_and_expense",
]
ReconDiscrepancyKind = Literal[
    "timing_difference",
    "unmapped_source",
    "partial_allocation",
    "unposted_draft",
    "misattribution",
    "budget_basis_difference",
    "late_post_lock_entry",
]
PeriodCloseAction = Literal["precheck", "submit_close_review", "lock", "reopen", "archive_statements"]
MappingEventAction = Literal["save_rules", "record_mapping", "mark_stale", "clear_stale"]


class GLMappingRule(BaseModel):
    """单类业务来源到凭证草稿的版本化合成映射规则。"""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    source_kind: MappingSourceKind
    stage_group: MappingStageGroup
    debit_account: str = Field(pattern=r"^[0-9]{4,16}(?:\.[0-9]{2,6})*$")
    credit_account: str = Field(pattern=r"^[0-9]{4,16}(?:\.[0-9]{2,6})*$")
    summary_template: str = Field(min_length=1, max_length=120)
    active: bool = True


class GLAccountClassification(BaseModel):
    """科目到内部管理样表与现金流类别的显式版本化分类。"""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    account_code: str = Field(pattern=r"^[0-9]{4,16}(?:\.[0-9]{2,6})*$")
    statement_section: StatementSection
    cashflow_category: CashflowCategory
    line_label: str = Field(min_length=1, max_length=100)


class GLMappingEvent(BaseModel):
    """写入 sg_gl_mappings 的不可变映射规则、生成记录与来源更正待复核事件。"""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    version: int = Field(ge=1)
    event_id: str = Field(default_factory=lambda: secrets.token_hex(12), pattern=r"^[0-9a-f]{24}$")
    ledger_id: str = Field(min_length=1, max_length=64)
    action: MappingEventAction
    rule_version: int = Field(default=0, ge=0)
    rules: tuple[GLMappingRule, ...] = ()
    classifications: tuple[GLAccountClassification, ...] = ()
    economic_event_id: str | None = Field(default=None, min_length=1, max_length=128)
    source_kind: MappingSourceKind | None = None
    stage_group: MappingStageGroup | None = None
    source_event_key: str | None = Field(default=None, min_length=1, max_length=128)
    source_version: str | None = Field(default=None, min_length=1, max_length=128)
    voucher_id: str | None = Field(default=None, min_length=1, max_length=64)
    actor: str = Field(min_length=1, max_length=64)
    reference: str = Field(min_length=1, max_length=80)
    note: str = Field(default="", max_length=400)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


class GLReconDiscrepancy(BaseModel):
    """单条总分核对差异（禁止将正负相反差异静默抵消）。"""

    model_config = STRICT

    discrepancy_id: str = Field(min_length=1, max_length=128)
    domain: Literal["receivables", "payables", "bank", "budget", "late_items"]
    kind: ReconDiscrepancyKind
    blocking: bool
    source_ref: str = Field(min_length=1, max_length=128)
    voucher_id: str | None = None
    voucher_no: str | None = None
    line_no: int | None = None
    account_code: str | None = None
    subledger_amount: Money
    gl_amount: Money
    signed_diff: Decimal  # subledger_amount - gl_amount（带正负号，绝不与其他行静默相抵）
    owner_role: str = Field(min_length=1, max_length=80)
    basis: str = Field(min_length=1, max_length=400)


class GLPeriodLockEvent(BaseModel):
    """写入 sg_gl_period_locks 的不可变关期预检、送审、锁期、授权重开与报表归档事件。"""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    version: int = Field(ge=1)
    event_id: str = Field(default_factory=lambda: secrets.token_hex(12), pattern=r"^[0-9a-f]{24}$")
    ledger_id: str = Field(min_length=1, max_length=64)
    period: str = Field(pattern=r"^\d{4}-\d{2}$")
    action: PeriodCloseAction
    lock_version: int = Field(default=0, ge=0)
    statement_version: int = Field(default=0, ge=0)
    as_of: date
    balanced: bool = False
    blocking_count: int = Field(default=0, ge=0)
    posted_voucher_ids: tuple[str, ...] = ()
    snapshot_digest: str = Field(min_length=16, max_length=64)
    snapshot_payload: dict[str, Any] = Field(default_factory=dict)
    actor: str = Field(min_length=1, max_length=64)
    reference: str = Field(min_length=1, max_length=80)
    reason: str = Field(default="", max_length=400)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


__all__ = [
    "CashflowCategory",
    "GLAccountClassification",
    "GLMappingEvent",
    "GLMappingRule",
    "GLPeriodLockEvent",
    "GLReconDiscrepancy",
    "MappingEventAction",
    "MappingSourceKind",
    "MappingStageGroup",
    "PeriodCloseAction",
    "ReconDiscrepancyKind",
    "StatementSection",
]
