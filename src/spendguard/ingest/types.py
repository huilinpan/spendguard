"""接入层的类型定义。

`FieldCandidate` 是整个接入层的核心：**每个字段都带置信度和出处**。
没有置信度就无法决定"哪些要人确认"，没有出处就无法追溯。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum
from typing import Literal, Mapping


class DocType(str, Enum):
    CONTRACT = "contract"
    PURCHASE_ORDER = "purchase_order"
    GOODS_RECEIPT = "goods_receipt"
    INVOICE = "invoice"
    PAYMENT_REQUEST = "payment_request"


@dataclass(frozen=True)
class PageImage:
    data: bytes
    mime: str
    page_no: int


@dataclass(frozen=True)
class PageText:
    text: str
    page_no: int


@dataclass(frozen=True)
class LoadedDocument:
    """上传文件被拆成"页"之后的样子：要么是图片，要么是文本。"""

    filename: str
    kind: Literal["image", "text"]
    images: tuple[PageImage, ...] = ()
    texts: tuple[PageText, ...] = ()
    page_count: int = 0
    total_pages: int | None = None

    def ok(self) -> bool:
        return bool(self.images or self.texts)


@dataclass(frozen=True)
class FieldCandidate:
    value: str | None
    confidence: float
    page: int | None = None
    raw: str | None = None

    def clamped(self) -> "FieldCandidate":
        return FieldCandidate(
            value=self.value,
            confidence=min(1.0, max(0.0, float(self.confidence))),
            page=self.page,
            raw=self.raw,
        )


@dataclass(frozen=True)
class Extraction:
    doc_type: DocType
    fields: Mapping[str, FieldCandidate]
    provider: str
    page_count: int = 0
    cost_cny: Decimal = Decimal("0")
    notes: tuple[str, ...] = ()
    read_warning: str | None = None

    def get(self, name: str) -> FieldCandidate | None:
        return self.fields.get(name)


# 置信度分级：这是产品规则，不是技术细节（见 v2 规划 §3.2）
AUTO_THRESHOLD = 0.90
CONFIRM_THRESHOLD = 0.70


def tier(confidence: float) -> Literal["auto", "confirm", "missing"]:
    if confidence >= AUTO_THRESHOLD:
        return "auto"
    if confidence >= CONFIRM_THRESHOLD:
        return "confirm"
    return "missing"


@dataclass(frozen=True)
class DraftField:
    name: str
    label: str
    value: str | None
    confidence: float
    tier: Literal["auto", "confirm", "missing"]
    page: int | None = None


@dataclass(frozen=True)
class DocumentDraft:
    """给确认页用的草稿：字段 + 需要人看的提示 + 是否可以提交。"""

    doc_type: DocType
    fields: tuple[DraftField, ...]
    issues: tuple[str, ...] = field(default_factory=tuple)
    provider: str = ""
    required: tuple[str, ...] = field(default_factory=tuple)

    @property
    def needs_confirmation(self) -> bool:
        """有需要核对的字段（confirm 级）或存在问题，才需要人看。

        非必填字段留空（如"到期日期"）不算需要确认——否则每份都弹窗。
        """
        return bool(self.issues) or any(f.tier == "confirm" for f in self.fields)

    @property
    def ready(self) -> bool:
        """必填字段都有值才算能提交（值对不对由人确认）。"""
        required = set(self.required)
        return all(f.value for f in self.fields if f.name in required)


__all__ = [
    "AUTO_THRESHOLD",
    "CONFIRM_THRESHOLD",
    "DocType",
    "DocumentDraft",
    "DraftField",
    "Extraction",
    "FieldCandidate",
    "LoadedDocument",
    "PageImage",
    "PageText",
    "tier",
]
