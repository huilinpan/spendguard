"""跨模块共享的枚举。"""

from __future__ import annotations

from enum import Enum


class Severity(str, Enum):
    """阻断级别。只有 BLOCK 会阻止付款。"""

    BLOCK = "block"
    WARN = "warn"
    INFO = "info"

    @property
    def rank(self) -> int:
        return {"info": 0, "warn": 1, "block": 2}[self.value]


class Disposition(str, Enum):
    """处置建议。"""

    PASS = "pass"  # 可直接通过
    REMEDIATE = "remediate"  # 补齐材料后可过
    MANUAL = "manual"  # 转人工复核
    REJECT = "reject"  # 拒绝，不可补正


class DocType(str, Enum):
    CONTRACT = "contract"
    PURCHASE_ORDER = "purchase_order"
    GOODS_RECEIPT = "goods_receipt"
    INVOICE = "invoice"
    PAYMENT_REQUEST = "payment_request"


class ClauseKind(str, Enum):
    PAYMENT = "payment"
    ACCEPTANCE = "acceptance"
    DELIVERY = "delivery"
    PENALTY = "penalty"
    WARRANTY = "warranty"
    INVOICE = "invoice"
    OTHER = "other"


class PaymentTrigger(str, Enum):
    ADVANCE = "advance"
    DELIVERY = "delivery"
    ACCEPTANCE = "acceptance"
    INVOICE = "invoice"
    MONTHLY = "monthly"
    FIXED_DATE = "fixed_date"
