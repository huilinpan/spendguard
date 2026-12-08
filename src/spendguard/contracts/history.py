"""历史账本：用于查重与累计额度判定。

这不是单据，是审核时需要的**外部上下文**：
- 该发票是否已经付过 / 正在付（duplicate_payment）
- 该合同已占用多少额度（cumulative_over_contract）
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .money import Money


class PaidRecord(BaseModel):
    """一笔已发生（或已发起）的付款。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    invoice_no: str = Field(min_length=1)
    paid_on: date
    amount: Money
    request_no: str = ""
    status: Literal["paid", "in_flight"] = "paid"
    supplier: str | None = Field(default=None, description="收款供应商名，用于拆分付款聚合")


class History(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    records: tuple[PaidRecord, ...] = ()

    def within(self, as_of: date, window_days: int) -> tuple[PaidRecord, ...]:
        cutoff = as_of - timedelta(days=window_days)
        return tuple(r for r in self.records if r.paid_on >= cutoff)

    def duplicated(self, invoice_nos: tuple[str, ...], as_of: date, window_days: int) -> tuple[PaidRecord, ...]:
        """窗口期内已存在同号发票的付款记录。"""
        refs = set(invoice_nos)
        return tuple(r for r in self.within(as_of, window_days) if r.invoice_no in refs)

    def committed_amount(self) -> Decimal:
        """已占用额度：已付 + 在途（在途同样占用合同额度）。"""
        return sum((r.amount.amount for r in self.records), Decimal("0"))
