"""原文校验：模型说 100% 不算数，值必须能在原文里找到。

为什么需要它：
实测中模型对所有字段都给 100% 置信度，分级规则（≥0.9 自动过）形同虚设，
"人工确认"退化成"橡皮图章"。所以加一道**与模型无关**的检查：

    值在原文里找不到 → 置信度压到 0.70（进入"需确认"档）

限制（如实写）：
- 只对**有文字层**的文档有效（扫描件没有原文可查）；
- 金额做数值比较（"120,000.00" 与 "120000" 视为一致）；
- 日期比较多种写法；
- 名称类做"去空白/标点后的子串"比较。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import replace
from decimal import Decimal, InvalidOperation
from typing import Iterable, Sequence

from .types import Extraction, FieldCandidate, PageText
from .values import ComposeError, parse_rate

DOWNGRADE_TO = 0.70  # 必须落在 confirm 档（0.70–0.89）；0.60 会掉进"缺失"档，语义就错了

_AMOUNT_FIELDS = {"total_amount", "amount", "requested_amount"}
_DATE_FIELDS = {"signed_on", "effective_from", "effective_to", "issued_on", "created_on", "received_on", "submitted_on"}
_RATE_FIELDS = {"tax_rate"}


def _normalize_text(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).lower()
    return re.sub(r"[\s\u3000,，。;；:：()（）【】\[\]<>《》\-—_/]+", "", text)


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


def _found(value: str, field_name: str, text: str) -> bool:
    if field_name in _AMOUNT_FIELDS or field_name in _RATE_FIELDS:
        # 数值必须是完整数字，不能把 1% 定位到 13% 或编号中的一个数字。
        numeric = unicodedata.normalize("NFKC", text).replace(",", "")
        if field_name in _AMOUNT_FIELDS:
            try:
                amount = Decimal(value.strip().lstrip("¥￥").replace(",", "").removesuffix("元"))
            except InvalidOperation:
                return False
            return amount.is_finite() and any(
                Decimal(number) == amount for number in re.findall(r"(?<![\d.])\d+(?:\.\d+)?(?![\d.%])", numeric)
            )
        try:
            rate = parse_rate(value)
        except ComposeError:
            return False
        for match in re.finditer(r"(?<![\d.])(\d+(?:\.\d+)?)(?![\d.])\s*(%?)", numeric):
            if not match[2] and not re.search(r"税率\s*[:：]?\s*$", numeric[:match.start()]):
                continue
            try:
                if parse_rate(match[1] + match[2]) == rate:
                    return True
            except ComposeError:
                continue
        return False
    haystack = _normalize_text(text)
    if field_name in _DATE_FIELDS:
        return any(_normalize_text(v) in haystack for v in _date_variants(value))
    return bool(_normalize_text(value)) and _normalize_text(value) in haystack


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
        matches = [p.page_no for p in pages if _found(candidate.value, name, p.text)]
        if matches:
            page = candidate.page if candidate.page in matches else matches[0] if len(matches) == 1 else None
            updated[name] = replace(candidate, page=page)
            continue

        downgraded = min(candidate.confidence, DOWNGRADE_TO)
        updated[name] = FieldCandidate(
            value=candidate.value,
            confidence=downgraded,
            page=None,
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
