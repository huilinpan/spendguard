"""应收账龄、争议工单、回款承诺与本地催收草稿契约（SG-11 · V2.2）。

硬约束：
1. 全部模型 frozen=True, extra="forbid"，金额严格使用 Money / Decimal。
2. 客户回款承诺（PaymentPromise）和争议工单（DisputeTicket）绝不冲减真实应收余额；
   真实应收余额仅由已确认银行核销（AllocationBook）扣减。
3. 催收跟进草稿（CollectionDraft）恒为本地草稿（delivery_mode="local_draft_only", sent=False），
   绝不触发邮件、短信或外部发送。
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import secrets
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .money import Money

STRICT = ConfigDict(frozen=True, extra="forbid")

AgingBucket = Literal["current", "1_30", "31_60", "61_90", "over_90"]
PromiseStatus = Literal["active", "broken", "fulfilled", "cancelled"]
DisputeStatus = Literal["open", "resolved"]


class PaymentPromise(BaseModel):
    """一条不可变客户回款承诺记录（更新承诺须追加新版本，绝不冲减真实应收）。"""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    promise_id: str = Field(default_factory=lambda: "PM-" + secrets.token_hex(8), min_length=1, max_length=64)
    counterparty: str = Field(min_length=1, max_length=200)
    open_item_ids: tuple[str, ...]
    promised_amount: Money
    expected_on: date
    recorded_on: date
    owner_person: str = Field(min_length=1, max_length=64)
    status: PromiseStatus = "active"
    supersedes_promise_id: str | None = Field(default=None, min_length=1, max_length=64)
    reference: str = Field(min_length=1, max_length=64)
    note: str = Field(default="", max_length=400)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)

    @model_validator(mode="after")
    def _check_promise(self) -> "PaymentPromise":
        if not self.open_item_ids:
            raise ValueError("回款承诺必须关联至少一笔应收未结项")
        if self.promised_amount.amount <= 0:
            raise ValueError("承诺回款金额须为正数")
        return self


class DisputeTicket(BaseModel):
    """一条不可变客户争议工单记录（解决争议须追加 resolved 版本，保留原争议证据）。"""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    dispute_id: str = Field(default_factory=lambda: "DP-" + secrets.token_hex(8), min_length=1, max_length=64)
    open_item_id: str = Field(min_length=1, max_length=64)
    counterparty: str = Field(min_length=1, max_length=200)
    disputed_amount: Money
    reason: str = Field(min_length=1, max_length=300)
    evidence_ref: str = Field(min_length=1, max_length=200)
    owner_person: str = Field(min_length=1, max_length=64)
    deadline_on: date
    recorded_on: date
    status: DisputeStatus = "open"
    resolution_note: str = Field(default="", max_length=400)
    resolved_on: date | None = None
    supersedes_dispute_id: str | None = Field(default=None, min_length=1, max_length=64)
    reference: str = Field(min_length=1, max_length=64)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)

    @model_validator(mode="after")
    def _check_dispute(self) -> "DisputeTicket":
        if self.disputed_amount.amount <= 0:
            raise ValueError("争议金额须为正数")
        if self.status == "resolved":
            if not self.supersedes_dispute_id:
                raise ValueError("争议解决记录必须指向原争议工单 supersedes_dispute_id")
            if not self.resolution_note:
                raise ValueError("争议解决记录必须填写处置说明 resolution_note")
        return self


class CollectionDraft(BaseModel):
    """一条本地催收跟进草稿（恒不发信、不接外部邮件或短信服务）。"""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    draft_id: str = Field(default_factory=lambda: "CD-" + secrets.token_hex(8), min_length=1, max_length=64)
    counterparty: str = Field(min_length=1, max_length=200)
    as_of: date
    open_item_ids: tuple[str, ...]
    total_remaining: Money
    subject: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=4000)
    delivery_mode: Literal["local_draft_only"] = "local_draft_only"
    sent: Literal[False] = False
    author: str = Field(min_length=1, max_length=64)
    created_on: date
    note: str = Field(default="", max_length=300)


class SalesSourceRecord(BaseModel):
    """最小合成销售来源链：销售合同 → 销售开票 → 应收未结项。"""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    source_id: str = Field(default_factory=lambda: "ARS-" + secrets.token_hex(8), min_length=1, max_length=64)
    sales_contract_no: str = Field(min_length=1, max_length=64)
    invoice_no: str = Field(min_length=1, max_length=64)
    counterparty: str = Field(min_length=1, max_length=200)
    open_item_id: str = Field(min_length=1, max_length=64)
    billed_amount: Money
    issued_on: date
    due_on: date
    recorded_on: date
    operator: str = Field(min_length=1, max_length=64)
    reference: str = Field(min_length=1, max_length=64)
    note: str = Field(default="", max_length=300)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)

    @model_validator(mode="after")
    def _check_source(self) -> "SalesSourceRecord":
        if self.billed_amount.amount <= 0:
            raise ValueError("销售开票金额须为正数")
        if self.due_on < self.issued_on:
            raise ValueError("应收款到期日不能早于开票日")
        return self


class ReceivablesBook(BaseModel):
    """企业应收跟踪台账（销售来源、承诺、争议、本地草稿，仅追加）。"""

    model_config = STRICT

    version: int = Field(ge=0)
    sales_sources: tuple[SalesSourceRecord, ...] = ()
    promises: tuple[PaymentPromise, ...] = ()
    disputes: tuple[DisputeTicket, ...] = ()
    drafts: tuple[CollectionDraft, ...] = ()

    def through(self, day: date) -> "ReceivablesBook":
        return self.model_copy(update={
            "sales_sources": tuple(s for s in self.sales_sources if s.recorded_on <= day),
            "promises": tuple(p for p in self.promises if p.recorded_on <= day),
            "disputes": tuple(d for d in self.disputes if d.recorded_on <= day
                              and (d.resolved_on is None or d.resolved_on <= day)),
            "drafts": tuple(d for d in self.drafts if d.created_on <= day),
        })

    def active_promises(self) -> tuple[PaymentPromise, ...]:
        superseded = {p.supersedes_promise_id for p in self.promises if p.supersedes_promise_id}
        return tuple(p for p in self.promises if p.promise_id not in superseded and p.status == "active")

    def open_disputes(self) -> tuple[DisputeTicket, ...]:
        superseded = {d.supersedes_dispute_id for d in self.disputes if d.supersedes_dispute_id}
        return tuple(d for d in self.disputes if d.dispute_id not in superseded and d.status == "open")

    def used_references(self) -> set[str]:
        return (
            {s.reference for s in self.sales_sources}
            | {p.reference for p in self.promises}
            | {d.reference for d in self.disputes}
        )

    def sales_source_by_idempotency_key(self) -> dict[str, SalesSourceRecord]:
        return {s.idempotency_key: s for s in self.sales_sources if s.idempotency_key}

    def promise_by_idempotency_key(self) -> dict[str, PaymentPromise]:
        return {p.idempotency_key: p for p in self.promises if p.idempotency_key}

    def dispute_by_idempotency_key(self) -> dict[str, DisputeTicket]:
        return {d.idempotency_key: d for d in self.disputes if d.idempotency_key}


class AgingInvoiceRow(BaseModel):
    model_config = STRICT

    item_id: str
    source_ref: str
    contract_no: str | None = None
    counterparty: str
    issued_on: date
    due_on: date
    original_amount: Money
    allocated_amount: Money
    remaining_amount: Money
    overdue_days: int = Field(ge=0)
    bucket: AgingBucket
    settled: bool
    disputed_amount: Money
    open_dispute_ids: tuple[str, ...] = ()
    promised_amount: Money
    expected_promise_on: date | None = None
    broken_promise: bool = False


class AgingBucketSummary(BaseModel):
    model_config = STRICT

    bucket: AgingBucket
    label: str
    count: int = Field(ge=0)
    remaining_amount: Money
    disputed_amount: Money


class CustomerAgingSummary(BaseModel):
    model_config = STRICT

    counterparty: str
    invoice_count: int = Field(ge=0)
    original_total: Money
    allocated_total: Money
    remaining_total: Money
    overdue_total: Money
    disputed_total: Money
    promised_total: Money
    next_expected_on: date | None = None
    has_broken_promise: bool = False
    open_dispute_count: int = Field(ge=0)
    draft_count: int = Field(ge=0)


class ReceivablesAgingSnapshot(BaseModel):
    model_config = STRICT

    as_of: date
    receivables_version: int = Field(ge=0)
    allocation_version: int = Field(ge=0)
    total_original: Money
    total_allocated: Money
    total_remaining: Money
    total_overdue: Money
    total_disputed: Money
    total_promised: Money
    promises_reduce_real_ar: Literal[False] = False
    buckets: tuple[AgingBucketSummary, ...]
    customers: tuple[CustomerAgingSummary, ...]
    invoices: tuple[AgingInvoiceRow, ...]
    notes: tuple[str, ...] = ()


__all__ = [
    "AgingBucket",
    "AgingBucketSummary",
    "AgingInvoiceRow",
    "CollectionDraft",
    "CustomerAgingSummary",
    "DisputeStatus",
    "DisputeTicket",
    "PaymentPromise",
    "PromiseStatus",
    "ReceivablesAgingSnapshot",
    "ReceivablesBook",
    "SalesSourceRecord",
]
