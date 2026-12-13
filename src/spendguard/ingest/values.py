"""上传、原文核对与确认记录共用的字段解析。"""

import re
from datetime import date
from decimal import Decimal, InvalidOperation

from ..contracts import Money
from .loader import IngestError


class ComposeError(IngestError):
    """单据字段缺失、格式无效或无法关联。"""


def _parse_date(raw: str | None, label: str) -> date:
    text = re.sub(r"[年./月]", "-", (raw or "").strip()).removesuffix("日")
    try:
        year, month, day = map(int, text.split("-"))
        return date(year, month, day)
    except ValueError as exc:
        raise ComposeError(f"{label}需要完整有效的年月日") from exc


def _parse_amount(raw: str | None, label: str) -> Money:
    text = (raw or "").strip().lstrip("¥￥").replace(",", "").removesuffix("元")
    try:
        amount = Decimal(text)
        if not amount.is_finite() or amount <= 0:
            raise ValueError
        return Money.of(amount)
    except (InvalidOperation, ValueError) as exc:
        raise ComposeError(f"{label}必须为正数，最多两位小数") from exc


def parse_rate(raw: str) -> Decimal:
    text = raw.strip().replace("％", "%")
    try:
        value = Decimal(text.removesuffix("%"))
    except InvalidOperation as exc:
        raise ComposeError("税率格式无效") from exc
    if not value.is_finite() or not 0 <= value <= 100:
        raise ComposeError("税率应在 0% 和 100% 之间")
    if text.endswith("%") or value > 1:
        return value / 100
    if value == 1:
        raise ComposeError("税率 1 有歧义，请明确填写 1% 或 100%")
    return value
