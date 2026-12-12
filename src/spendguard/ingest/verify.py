"""原文校验：模型说 100% 不算数，值必须能在原文里找到。

为什么需要它：
实测中模型对所有字段都给 100% 置信度，分级规则（≥0.9 自动过）形同虚设，
"人工确认"退化成"橡皮图章"。所以加一道**与模型无关**的检查：

    值在原文里找不到 → 置信度压到 0.6（进入"需确认"档）

限制（如实写）：
- 只对**有文字层**的文档有效（扫描件没有原文可查）；
- 金额做数值比较（"120,000.00" 与 "120000" 视为一致）；
- 日期比较多种写法；
- 名称类做"去空白/标点后的子串"比较。
"""

from __future__ import annotations

import re
import unicodedata
from decimal import Decimal, InvalidOperation
from typing import Iterable, Sequence

from .types import Extraction, FieldCandidate, PageText

DOWNGRADE_TO = 0.70  # 必须落在 confirm 档（0.70–0.89）；0.60 会掉进"缺失"档，语义就错了

_AMOUNT_FIELDS = {"total_amount", "amount", "requested_amount"}
_DATE_FIELDS = {"signed_on", "effective_from", "effective_to", "issued_on", "created_on", "received_on", "submitted_on"}
_RATE_FIELDS = {"tax_rate"}


def _normalize_text(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).lower()
    return re.sub(r"[\s\u3000,，。;；:：()（）【】\[\]<>《》\-—_/]+", "", text)


def _amount_variants(value: str) -> list[str]:
    try:
        amount = Decimal(value.replace("¥", "").replace("￥", "").replace(",", "").replace("元", "").strip())
    except (InvalidOperation, AttributeError):
        return []
    variants = {f"{amount:,.2f}", f"{amount:.2f}", f"{amount.normalize():f}", str(amount)}
    if amount == amount.to_integral_value():
        variants.add(str(int(amount)))
    return [v for v in variants if v]


def _rate_variants(value: str) -> list[str]:
    """税率在同一种文件里可能写成 0.13、13% 或 13。"""
    try:
        rate = Decimal(value.replace("%", "").strip())
    except InvalidOperation:
        return []
    if rate > 1:  # 写成 13 或 13% 的情况
        rate = rate / 100
    percent = rate * 100
    return [f"{percent.normalize():f}%", f"{percent.normalize():f}", f"{rate.normalize():f}"]


def _date_variants(value: str) -> list[str]:
    text = value.strip().replace("/", "-").replace(".", "-")
    match = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})$", text)
    if not match:
        match = re.match(r"^(\d{4})-(\d{1,2})$", text)
        if not match:
            return [text]
        year, month = match.group(1), match.group(2)
        return [f"{year}年{int(month)}月", f"{year}-{int(month):02d}", f"{year}{int(month):02d}"]
    year, month, day = match.group(1), int(match.group(2)), int(match.group(3))
    return [
        f"{year}年{month}月{day}日",
        f"{year}-{month:02d}-{day:02d}",
        f"{year}/{month}/{day}",
        f"{year}{month:02d}{day:02d}",
    ]


def _found(value: str, field_name: str, haystack: str) -> bool:
    if field_name in _AMOUNT_FIELDS:
        return any(_normalize_text(v) in haystack for v in _amount_variants(value))
    if field_name in _RATE_FIELDS:
        return any(_normalize_text(v) in haystack for v in _rate_variants(value))
    if field_name in _DATE_FIELDS:
        return any(_normalize_text(v) in haystack for v in _date_variants(value))
    return _normalize_text(value) in haystack


def verify_against_source(extraction: Extraction, pages: Sequence[PageText]) -> tuple[Extraction, tuple[str, ...]]:
    """逐字段核对原文；找不到的降级，并返回说明。"""
    if not pages:
        return extraction, ("无原文文本（扫描件 / 图片），跳过原文校验",)

    haystack = _normalize_text("\n".join(p.text for p in pages))
    if not haystack:
        return extraction, ("原文为空，跳过原文校验",)

    notes: list[str] = []
    updated: dict[str, FieldCandidate] = {}
    checked = 0

    for name, candidate in extraction.fields.items():
        if candidate.value is None:
            updated[name] = candidate
            continue

        checked += 1
        if _found(candidate.value, name, haystack):
            updated[name] = candidate
            continue

        downgraded = min(candidate.confidence, DOWNGRADE_TO)
        updated[name] = FieldCandidate(
            value=candidate.value,
            confidence=downgraded,
            page=candidate.page,
            raw=f"not_in_source:{candidate.value}",
        )
        notes.append(f"「{name}」的值未在原文中找到，置信度降到 {downgraded:.0%}：{candidate.value!r}")

    if checked == 0:
        notes.append("没有可校验的字段")

    return (
        Extraction(
            doc_type=extraction.doc_type,
            fields=updated,
            provider=extraction.provider,
            page_count=extraction.page_count,
            cost_cny=extraction.cost_cny,
            notes=tuple(list(extraction.notes) + notes),
        ),
        tuple(notes),
    )


def downgraded_fields(extraction: Extraction) -> tuple[str, ...]:
    return tuple(name for name, c in extraction.fields.items() if (c.raw or "").startswith("not_in_source:"))


__all__ = ["DOWNGRADE_TO", "downgraded_fields", "verify_against_source"]
