"""SG-58：在途付款申请与银行结算分配关系契约（不可变、全 Decimal）。

核心边界：
- 保留旧 sg_ledgers 的 paid / in_flight 快照语义，不伪造全额已付。
- 30,000.00 在途确认 10,000.00 扣款后：已付 10,000.00、在途 20,000.00、合同占用仍为 30,000.00。
- 支持部分扣款、合并结算（一笔流水对应多笔在途或多笔流水对应一笔在途）与反向更正。
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import secrets
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .history import PaidRecord
from .money import Money, q2

STRICT = ConfigDict(frozen=True, extra="forbid")
SettlementKind = Literal["settle", "reverse"]


class PaymentSettlementLeg(BaseModel):
    """单条在途付款申请与银行流水的金额分配明细。"""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    contract_no: str = Field(min_length=1, max_length=64)
    request_no: str = Field(min_length=1, max_length=64)
    bank_entry_id: str = Field(min_length=1, max_length=64)
    open_item_id: str | None = Field(default=None, min_length=1, max_length=64)
    amount: Money

    @model_validator(mode="after")
    def _check_leg(self) -> "PaymentSettlementLeg":
        if self.amount.amount <= 0:
            raise ValueError("结算分配金额须为正数")
        return self


class PaymentSettlementEvent(BaseModel):
    """一条不可变的在途付款结算确认或反向更正事件。"""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    version: int = Field(ge=1)
    settlement_id: str = Field(
        default_factory=lambda: "PS-" + secrets.token_hex(8),
        min_length=1,
        max_length=64,
    )
    kind: SettlementKind = "settle"
    legs: tuple[PaymentSettlementLeg, ...] = Field(min_length=1, max_length=50)
    reverses_settlement_id: str | None = Field(default=None, min_length=1, max_length=64)
    ledger_version: int = Field(ge=1)
    bank_version: int = Field(ge=1)
    transfer_version: int = Field(default=0, ge=0)
    settled_on: date
    reviewer: str = Field(min_length=1, max_length=64)
    reference: str = Field(min_length=1, max_length=64)
    note: str = Field(default="", max_length=300)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)

    @model_validator(mode="after")
    def _check_event(self) -> "PaymentSettlementEvent":
        if self.kind == "reverse" and not self.reverses_settlement_id:
            raise ValueError("反向更正记录必须指定原结算编号 reverses_settlement_id")
        if self.kind == "settle" and self.reverses_settlement_id is not None:
            raise ValueError("正向结算确认不得填写 reverses_settlement_id")
        return self

    @property
    def total_amount(self) -> Decimal:
        return q2(sum((leg.amount.amount for leg in self.legs), Decimal("0.00")))


class PaymentSettlementBook(BaseModel):
    """企业级不可变付款结算分配台账（仅追加）。"""

    model_config = STRICT

    version: int = Field(ge=0)
    events: tuple[PaymentSettlementEvent, ...] = ()

    def by_id(self) -> dict[str, PaymentSettlementEvent]:
        return {e.settlement_id: e for e in self.events}

    def reversed_ids(self) -> set[str]:
        return {
            e.reverses_settlement_id
            for e in self.events
            if e.kind == "reverse" and e.reverses_settlement_id
        }

    def used_references(self) -> set[str]:
        return {e.reference for e in self.events}

    def by_idempotency_key(self) -> dict[str, PaymentSettlementEvent]:
        return {e.idempotency_key: e for e in self.events if e.idempotency_key}

    def through(self, day: date) -> "PaymentSettlementBook":
        originals = {
            e.settlement_id
            for e in self.events
            if e.kind == "settle" and e.settled_on <= day
        }
        filtered = tuple(
            e
            for e in self.events
            if e.settled_on <= day
            and (e.kind == "settle" or e.reverses_settlement_id in originals)
        )
        return self.model_copy(update={"events": filtered})

    def settled_for_request(self, contract_no: str, request_no: str) -> Decimal:
        total = Decimal("0.00")
        for ev in self.events:
            sign = Decimal("1") if ev.kind == "settle" else Decimal("-1")
            for leg in ev.legs:
                if leg.contract_no == contract_no and leg.request_no == request_no:
                    total += sign * leg.amount.amount
        return q2(total)

    def settled_by_request(self) -> dict[tuple[str, str], Decimal]:
        totals: dict[tuple[str, str], Decimal] = {}
        for ev in self.events:
            sign = Decimal("1") if ev.kind == "settle" else Decimal("-1")
            for leg in ev.legs:
                k = (leg.contract_no, leg.request_no)
                totals[k] = q2(totals.get(k, Decimal("0.00")) + sign * leg.amount.amount)
        return {k: v for k, v in totals.items() if v > Decimal("0.00")}

    def settled_for_bank(self, bank_entry_id: str) -> Decimal:
        total = Decimal("0.00")
        for ev in self.events:
            sign = Decimal("1") if ev.kind == "settle" else Decimal("-1")
            for leg in ev.legs:
                if leg.bank_entry_id == bank_entry_id:
                    total += sign * leg.amount.amount
        return q2(total)

    def request_breakdown(self, record: PaidRecord) -> dict[str, str]:
        """保留旧 paid/in_flight 快照，同时按结算明细拆分已付、在途与合同占用。"""
        orig = q2(record.amount.amount)
        if record.status == "paid":
            paid = orig
            in_flight = Decimal("0.00")
        else:
            settled = max(Decimal("0.00"), min(orig, self.settled_for_request(record.contract_no or "", record.request_no)))
            paid = settled
            in_flight = q2(orig - settled)
        return {
            "contract_no": record.contract_no or "",
            "request_no": record.request_no,
            "invoice_no": record.invoice_no,
            "supplier": record.supplier or "",
            "legacy_status": record.status,
            "contract_committed": format(orig, ".2f"),
            "settled_paid": format(paid, ".2f"),
            "remaining_in_flight": format(in_flight, ".2f"),
        }


__all__ = [
    "PaymentSettlementBook",
    "PaymentSettlementEvent",
    "PaymentSettlementLeg",
    "SettlementKind",
]
