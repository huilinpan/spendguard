"""混合多页扫描件自动拆页分类、跨采购归组与错归率评测契约（SG-18 · V4.1）。

硬约束：
1. 全部模型冻结不可变（frozen=True, extra="forbid"），比例与错归率严格使用 Decimal。
2. 识别拆页与付款审批彼此完全独立：auto_approved 恒为 False，自动分类归组绝不自动确认单据或放行付款。
3. 存在双单混扫、跨合同冲突或弱信号时显式标记 ambiguous=True 与 needs_manual_review=True，宁可转人工也不静默错归。
"""
from __future__ import annotations

from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

STRICT = ConfigDict(frozen=True, extra="forbid")

PageDocType = Literal[
    "contract",
    "purchase_order",
    "goods_receipt",
    "invoice",
    "payment_request",
    "blank_or_noise",
    "unknown",
]

FIVE_DOC_TYPES: tuple[str, ...] = (
    "contract",
    "purchase_order",
    "goods_receipt",
    "invoice",
    "payment_request",
)


def _q4(val: Decimal) -> Decimal:
    return val.quantize(Decimal("0.0001"))


class PageInput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    page_no: int = Field(ge=1)
    text: str = Field(default="", max_length=30000)
    filename: str = Field(default="mixed_scan.pdf", min_length=1, max_length=200)
    source_hash: str | None = Field(default=None, max_length=128)


class PageClassification(BaseModel):
    model_config = STRICT

    page_no: int = Field(ge=1)
    predicted_type: PageDocType
    confidence: Decimal = Field(ge=Decimal("0"), le=Decimal("1"))
    is_continuation: bool = False
    extracted_contract_no: str | None = None
    extracted_po_no: str | None = None
    extracted_invoice_no: str | None = None
    extracted_request_no: str | None = None
    extracted_supplier: str | None = None
    matched_signals: tuple[str, ...] = ()
    ambiguous: bool = False
    needs_manual_review: bool = False
    duplicate_of_page: int | None = None
    reason: str = ""

    @field_validator("confidence")
    @classmethod
    def _norm_conf(cls, v: Decimal) -> Decimal:
        return _q4(v)


class DocumentGroup(BaseModel):
    model_config = STRICT

    group_id: str = Field(min_length=1, max_length=64)
    procurement_key: str = Field(min_length=1, max_length=128)
    contract_no: str | None = None
    po_no: str | None = None
    supplier: str | None = None
    pages_by_type: dict[str, tuple[int, ...]] = Field(default_factory=dict)
    all_pages: tuple[int, ...] = ()
    complete_five_docs: bool = False
    missing_doc_types: tuple[str, ...] = ()
    conflict_flags: tuple[str, ...] = ()
    needs_manual_review: bool = False


class PageSplitResult(BaseModel):
    model_config = STRICT

    source_filename: str = Field(min_length=1, max_length=200)
    total_pages: int = Field(ge=0)
    page_classifications: tuple[PageClassification, ...] = ()
    groups: tuple[DocumentGroup, ...] = ()
    unassigned_pages: tuple[int, ...] = ()
    ambiguous_pages: tuple[int, ...] = ()
    blank_or_noise_pages: tuple[int, ...] = ()
    duplicate_pages: tuple[int, ...] = ()
    auto_approved: Literal[False] = False
    audit_independent_note: str = (
        "拆页分类与跨采购归组仅用于只读预分拣，与五单人工确认及付款审批完全独立（auto_approved=false）。"
    )


class PageGoldLabel(BaseModel):
    model_config = STRICT

    page_no: int = Field(ge=1)
    expected_type: PageDocType
    expected_group_key: str | None = None
    expect_ambiguous: bool = False


class MisroutingEvalMetrics(BaseModel):
    model_config = STRICT

    total_pages: int = Field(ge=0)
    evaluable_non_ambiguous_pages: int = Field(ge=0)
    classified_correct: int = Field(ge=0)
    misrouted_pages: int = Field(ge=0)
    misroute_rate: Decimal = Field(ge=Decimal("0"), le=Decimal("1"))
    abstained_ambiguous_pages: int = Field(ge=0)
    expected_ambiguous_pages: int = Field(ge=0)
    cross_procurement_contamination_count: int = Field(ge=0)
    groups_exact_match: int = Field(ge=0)
    total_expected_groups: int = Field(ge=0)
    max_allowed_misroute_rate: Decimal = Decimal("0.0500")
    meets_threshold: bool = False

    @field_validator("misroute_rate", "max_allowed_misroute_rate")
    @classmethod
    def _norm_rate(cls, v: Decimal) -> Decimal:
        return _q4(v)


__all__ = [
    "DocumentGroup",
    "FIVE_DOC_TYPES",
    "MisroutingEvalMetrics",
    "PageClassification",
    "PageDocType",
    "PageGoldLabel",
    "PageInput",
    "PageSplitResult",
]
