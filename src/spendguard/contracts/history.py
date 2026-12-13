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

from .money import Currency, Money


class PaidRecord(BaseModel):
    """一笔已发生（或已发起）的付款。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    invoice_no: str = Field(min_length=1)
    paid_on: date
    amount: Money
    request_no: str = ""
    status: Literal["paid", "in_flight"] = "paid"
    supplier: str | None = Field(default=None, description="收款供应商名，用于拆分付款聚合")
    contract_no: str | None = Field(default=None, min_length=1, description="旧版单合同账本可省略")


class History(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    records: tuple[PaidRecord, ...] = ()
    available: bool = Field(default=True, description="已查询且无记录与未接入账本必须区分")

    def for_contract(self, contract_no: str, currency: Currency, as_of: date) -> "History":
        """合同额度快照。旧记录无合同号时沿用单合同输入约定。"""
        if not self.available:
            raise ValueError("未取得历史账本，无法核实已付和在途额度")
        anonymous: list[PaidRecord] = []
        requests: dict[str, PaidRecord] = {}
        for record in self.records:
            if record.paid_on > as_of or record.contract_no not in (None, contract_no):
                continue
            if record.amount.currency != currency or record.amount.amount < 0:
                raise ValueError("本合同账本币种不符或付款金额为负，无法合计")
            if not record.request_no:
                # 旧数据没有请求号时不能按金额、发票号猜测是否为同一次付款。
                anonymous.append(record)
                continue
            previous = requests.get(record.request_no)
            if previous is not None:
                if previous.amount != record.amount or previous.invoice_no != record.invoice_no:
                    raise ValueError(f"申请 {record.request_no} 的历史金额或发票号冲突")
                if (previous.status == "paid", previous.paid_on) >= (record.status == "paid", record.paid_on):
                    continue
            requests[record.request_no] = record
        return History(records=(*anonymous, *requests.values()))

    def within(self, as_of: date, window_days: int) -> tuple[PaidRecord, ...]:
        cutoff = as_of - timedelta(days=window_days)
        return tuple(r for r in self.records if cutoff <= r.paid_on <= as_of)

    def duplicated(self, invoice_nos: tuple[str, ...], as_of: date, window_days: int) -> tuple[PaidRecord, ...]:
        """窗口期内已存在同号发票的付款记录。"""
        refs = set(invoice_nos)
        return tuple(r for r in self.within(as_of, window_days) if r.invoice_no in refs)

    def committed_amount(self, *, exclude_request: str | None = None) -> Decimal:
        """已占用额度：已付 + 在途（在途同样占用合同额度）。"""
        if not self.available:
            raise ValueError("未取得历史账本")
        return sum((r.amount.amount for r in self.records if r.request_no != exclude_request), Decimal("0"))
