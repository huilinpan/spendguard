"""把抽取结果整理成"确认页草稿"。

这一步不做业务判定，只做三件事：
1. 按置信度分级（自动 / 需确认 / 缺失）；
2. 检查必填项、金额格式、日期格式；
3. 把问题列出来给人看。

**绝不自动提交**——草稿必须经过人确认才能变成正式单据（见 v2 规划 §3.3）。
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from .extract import normalize_amount
from .providers import FIELD_SCHEMA
from .types import DocType, DocumentDraft, DraftField, Extraction, tier

REQUIRED: dict[DocType, tuple[str, ...]] = {
    DocType.CONTRACT: ("contract_no", "supplier_name", "buyer_name", "total_amount"),
    DocType.INVOICE: ("invoice_no", "seller_name", "amount"),
    DocType.PURCHASE_ORDER: ("po_no", "supplier_name", "total_amount"),
    DocType.GOODS_RECEIPT: ("gr_no", "po_no", "received_on"),
    DocType.PAYMENT_REQUEST: ("request_no", "requested_amount"),
}

AMOUNT_FIELDS = {"total_amount", "amount", "requested_amount"}
DATE_FIELDS = {"signed_on", "effective_from", "effective_to", "issued_on", "created_on", "received_on", "submitted_on"}


def _parse_date(raw: str | None) -> date | None:
    if not raw:
        return None
    text = raw.strip().replace("/", "-").replace(".", "-")
    for fmt in ("%Y-%m-%d", "%Y-%m"):
        try:
            from datetime import datetime

            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def build_draft(extraction: Extraction) -> DocumentDraft:
    doc_type = extraction.doc_type
    labels = FIELD_SCHEMA[doc_type]
    required = REQUIRED[doc_type]

    fields: list[DraftField] = []
    issues: list[str] = []

    for name, label in labels.items():
        candidate = extraction.fields.get(name)
        value = candidate.value if candidate else None
        confidence = candidate.confidence if candidate else 0.0
        page = candidate.page if candidate else None

        if value is None:
            level = "missing"
        else:
            level = tier(confidence)

        fields.append(
            DraftField(name=name, label=label, value=value, confidence=confidence, tier=level, page=page)
        )

        if name in required and value is None:
            issues.append(f"缺少必填字段：{label}")
        elif name in required and level != "auto":
            issues.append(f"必填字段置信度偏低，请核对：{label}（{confidence:.0%}）")

        if value is not None and name in AMOUNT_FIELDS:
            parsed = normalize_amount(value)
            if parsed is None:
                issues.append(f"金额格式无法解析：{label} = {value!r}")
            else:
                value = f"{parsed:.2f}"  # 统一成两位小数，避免 120000.0 这种写法
                fields[-1] = DraftField(
                    name=name, label=label, value=value, confidence=confidence, tier=level, page=page
                )
        if value is not None and name in DATE_FIELDS and _parse_date(value) is None:
            issues.append(f"日期格式无法解析：{label} = {value!r}")

    return DocumentDraft(
        doc_type=doc_type,
        fields=tuple(fields),
        issues=tuple(issues),
        provider=extraction.provider,
        required=required,
    )


def typed_value(field: DraftField) -> Decimal | date | str | None:
    """确认页提交时，把字符串转成业务类型；转不了返回 None。"""
    if field.value is None:
        return None
    if field.name in AMOUNT_FIELDS:
        return normalize_amount(field.value)
    if field.name in DATE_FIELDS:
        return _parse_date(field.value)
    return field.value


__all__ = ["AMOUNT_FIELDS", "DATE_FIELDS", "REQUIRED", "build_draft", "typed_value"]
