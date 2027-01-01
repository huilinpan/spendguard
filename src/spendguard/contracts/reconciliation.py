"""应收应付未结项（open_item）与银行流水（bank_entry）契约（SG-08 · V2.1）。

设计严格遵循 03-架构与实验约束.md：
1. 全部模型 frozen=True, extra="forbid"，金额严格使用 Money / Decimal。
2. 未结项来源唯一（(direction, source_type, source_ref)），余额由已确认分配及冲销推导。
3. 银行流水按 (account_label, bank_txn_id) 判定稳定唯一身份：
   - 重导内容完全一致 → 幂等无副作用；
   - 同流水号内容冲突 → 明确报错拒绝覆盖；
   - 缺稳定标识（bank_txn_id 缺失）→ 标记为 pending_identity 转人工核实，绝不静默去重或自动入账。
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import hashlib
import json
import secrets
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .money import Money, q2

STRICT = ConfigDict(frozen=True, extra="forbid")
_HEX24 = r"^[0-9a-f]{24}$"

OpenItemDirection = Literal["payable", "receivable"]
OpenItemSourceType = Literal["payment_request", "invoice", "contract_node", "manual"]
BankDirection = Literal["outflow", "inflow"]
BankEntryStatus = Literal["imported", "pending_identity"]
MatchKind = Literal["exact_1to1", "same_amount_ambiguous", "split_1toN", "combine_Nto1", "partial_candidate"]
MatchConfidence = Literal["high", "medium", "ambiguous"]
CandidateStatus = Literal["pending", "confirmed", "rejected"]
DecisionAction = Literal["confirm", "reject"]
AllocationKind = Literal["allocate", "reverse"]


def _source_signature(row) -> tuple:
    # 不带扩展来源的旧记录继续沿用原摘要。
    if row.external_source_system or row.source_ref_ext:
        return (row.external_source_system, row.source_ref_ext)
    return ()


class OpenItem(BaseModel):
    """一条应收或应付未结项。来源唯一，不可原地修改。"""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    item_id: str = Field(default_factory=lambda: "OI-" + secrets.token_hex(8), min_length=1, max_length=64)
    counterparty: str = Field(min_length=1, max_length=200)
    direction: OpenItemDirection
    source_type: OpenItemSourceType
    source_ref: str = Field(min_length=1, max_length=64)
    contract_no: str | None = Field(default=None, min_length=1, max_length=64)
    original_amount: Money
    due_on: date
    issued_on: date
    batch_id: str = Field(default="manual", min_length=1, max_length=64)
    note: str = Field(default="", max_length=300)
    external_source_system: str | None = Field(default=None, min_length=1, max_length=128)
    source_ref_ext: str | None = Field(default=None, min_length=1, max_length=128)

    @model_validator(mode="after")
    def _check_item(self) -> "OpenItem":
        if self.original_amount.amount <= 0:
            raise ValueError("未结项原金额须为正数")
        return self

    @property
    def source_key(self) -> tuple[str, str, str]:
        return (self.direction, self.source_type, self.source_ref)

    def semantic_signature(self) -> tuple:
        return (
            self.counterparty,
            self.direction,
            self.source_type,
            self.source_ref,
            self.contract_no or "",
            str(self.original_amount.amount),
            self.original_amount.currency,
            self.due_on.isoformat(),
            self.issued_on.isoformat(),
        ) + _source_signature(self)


class BankEntry(BaseModel):
    """一条银行流水。原流水不可删除或篡改。"""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    entry_id: str = Field(default_factory=lambda: "BE-" + secrets.token_hex(8), min_length=1, max_length=64)
    account_label: str = Field(min_length=1, max_length=100)
    bank_txn_id: str | None = Field(default=None, max_length=64)
    direction: BankDirection
    booked_on: date
    amount: Money
    counterparty: str = Field(min_length=1, max_length=200)
    memo: str = Field(default="", max_length=300)
    batch_id: str = Field(min_length=1, max_length=64)
    status: BankEntryStatus = "imported"
    review_reason: str = Field(default="", max_length=300)
    external_source_system: str | None = Field(default=None, min_length=1, max_length=128)
    source_ref_ext: str | None = Field(default=None, min_length=1, max_length=128)

    @model_validator(mode="after")
    def _check_entry(self) -> "BankEntry":
        if self.amount.amount <= 0:
            raise ValueError("银行流水金额须为正数")
        clean_id = (self.bank_txn_id or "").strip() or None
        if clean_id is None and self.status == "imported":
            raise ValueError("缺少稳定银行流水号 bank_txn_id 时必须标记为 pending_identity 转人工核实")
        return self

    @property
    def stable_key(self) -> tuple[str, str] | None:
        clean_id = (self.bank_txn_id or "").strip()
        if not clean_id:
            return None
        return (self.account_label, clean_id)

    def semantic_signature(self) -> tuple:
        return (
            self.account_label,
            (self.bank_txn_id or "").strip(),
            self.direction,
            self.booked_on.isoformat(),
            str(self.amount.amount),
            self.amount.currency,
            self.counterparty,
            self.memo,
        ) + _source_signature(self)

    def content_digest(self) -> str:
        raw = json.dumps(self.semantic_signature(), ensure_ascii=False)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class ImportSummary(BaseModel):
    model_config = STRICT

    batch_id: str
    version: int = Field(ge=0)
    imported_count: int = Field(ge=0)
    duplicate_count: int = Field(ge=0)
    manual_review_count: int = Field(default=0, ge=0)
    total_count: int = Field(ge=0)


class OpenItemBook(BaseModel):
    model_config = STRICT

    version: int = Field(ge=0)
    items: tuple[OpenItem, ...] = ()

    def through(self, day: date) -> "OpenItemBook":
        """按业务日期截取记录，版本号仍标识读取的原始台账。"""
        return self.model_copy(update={"items": tuple(r for r in self.items if r.issued_on <= day)})

    def by_source(self) -> dict[tuple[str, str, str], OpenItem]:
        return {item.source_key: item for item in self.items}

    def total_by_direction(self, direction: OpenItemDirection) -> Decimal:
        return q2(sum((i.original_amount.amount for i in self.items if i.direction == direction), Decimal("0.00")))


class BankEntryBook(BaseModel):
    model_config = STRICT

    version: int = Field(ge=0)
    entries: tuple[BankEntry, ...] = ()

    def through(self, day: date) -> "BankEntryBook":
        """按业务日期截取记录，版本号仍标识读取的原始台账。"""
        return self.model_copy(update={"entries": tuple(r for r in self.entries if r.booked_on <= day)})

    def by_stable_key(self) -> dict[tuple[str, str], BankEntry]:
        return {e.stable_key: e for e in self.entries if e.stable_key is not None and e.status == "imported"}

    def matchable_entries(self) -> tuple[BankEntry, ...]:
        return tuple(e for e in self.entries if e.status == "imported" and e.stable_key is not None)

    def manual_review_entries(self) -> tuple[BankEntry, ...]:
        return tuple(e for e in self.entries if e.status == "pending_identity")


class MatchLeg(BaseModel):
    """一条建议或已确认的流水—未结项配对明细。"""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    bank_entry_id: str = Field(min_length=1, max_length=64)
    open_item_id: str = Field(min_length=1, max_length=64)
    suggested_amount: Money

    @model_validator(mode="after")
    def _check_leg(self) -> "MatchLeg":
        if self.suggested_amount.amount <= 0:
            raise ValueError("配对金额须为正数")
        return self


class MatchCandidate(BaseModel):
    """一条确定性对账候选（绝不自动入账，模糊候选须人工核实）。"""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    candidate_id: str = Field(min_length=1, max_length=64)
    kind: MatchKind
    direction: BankDirection
    bank_entry_ids: tuple[str, ...]
    open_item_ids: tuple[str, ...]
    legs: tuple[MatchLeg, ...]
    total_bank_amount: Money
    total_item_amount: Money
    score: int = Field(ge=0, le=100)
    confidence: MatchConfidence
    auto_post_allowed: bool = False
    ambiguity_flag: bool = False
    ambiguity_reason: str = Field(default="", max_length=400)
    reasons: tuple[str, ...] = ()
    status: CandidateStatus = "pending"
    decision_by: str | None = Field(default=None, max_length=64)
    decision_ref: str | None = Field(default=None, max_length=64)
    decision_note: str = Field(default="", max_length=300)
    decided_on: date | None = None

    @model_validator(mode="after")
    def _check_candidate(self) -> "MatchCandidate":
        if not self.bank_entry_ids or not self.open_item_ids or not self.legs:
            raise ValueError("对账候选必须包含银行流水、未结项及至少一条配对明细")
        if self.auto_post_allowed:
            raise ValueError("对账候选禁止自动入账，必须经人工确认")
        if self.ambiguity_flag and self.confidence == "high":
            raise ValueError("存在歧义的候选不得标记为 high 置信度")
        return self


class CandidateDecision(BaseModel):
    """一条不可变的人工确认/拒绝决定记录。"""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    decision_id: str = Field(default_factory=lambda: "MD-" + secrets.token_hex(8), min_length=1, max_length=64)
    candidate_id: str = Field(min_length=1, max_length=64)
    action: DecisionAction
    kind: MatchKind
    bank_entry_ids: tuple[str, ...]
    open_item_ids: tuple[str, ...]
    legs: tuple[MatchLeg, ...]
    reviewer: str = Field(min_length=1, max_length=64)
    reference: str = Field(min_length=1, max_length=64)
    decided_on: date
    note: str = Field(default="", max_length=300)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


class ReconciliationDecisionBook(BaseModel):
    """企业对账候选人工决定台账（仅追加）。"""

    model_config = STRICT

    version: int = Field(ge=0)
    decisions: tuple[CandidateDecision, ...] = ()

    def through(self, day: date) -> "ReconciliationDecisionBook":
        """按业务日期截取记录，版本号仍标识读取的原始台账。"""
        return self.model_copy(update={"decisions": tuple(r for r in self.decisions if r.decided_on <= day)})

    def by_candidate(self) -> dict[str, CandidateDecision]:
        return {d.candidate_id: d for d in self.decisions}

    def confirmed_bank_ids(self) -> set[str]:
        return {bid for d in self.decisions if d.action == "confirm" for bid in d.bank_entry_ids}

    def confirmed_item_ids(self) -> set[str]:
        return {iid for d in self.decisions if d.action == "confirm" for iid in d.open_item_ids}

    def by_idempotency_key(self) -> dict[str, CandidateDecision]:
        return {d.idempotency_key: d for d in self.decisions if d.idempotency_key}

    def used_references(self) -> set[str]:
        return {d.reference for d in self.decisions}


class Allocation(BaseModel):
    """一条不可变核销或冲销分配记录（SG-10 · V2.1）。原流水与原核销记录永不删除。"""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    allocation_id: str = Field(default_factory=lambda: "AL-" + secrets.token_hex(8), min_length=1, max_length=64)
    kind: AllocationKind = "allocate"
    bank_entry_id: str = Field(min_length=1, max_length=64)
    open_item_id: str = Field(min_length=1, max_length=64)
    amount: Money
    reverses_allocation_id: str | None = Field(default=None, min_length=1, max_length=64)
    candidate_id: str | None = Field(default=None, min_length=1, max_length=64)
    batch_id: str | None = Field(default=None, min_length=1, max_length=64)
    reviewer: str = Field(min_length=1, max_length=64)
    reference: str = Field(min_length=1, max_length=64)
    decided_on: date
    evidence_note: str = Field(default="", max_length=400)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)

    @model_validator(mode="after")
    def _check_allocation(self) -> "Allocation":
        if self.amount.amount <= 0:
            raise ValueError("核销或冲销金额须为正数")
        if self.kind == "reverse" and not self.reverses_allocation_id:
            raise ValueError("反向冲销记录必须指向原核销记录 reverses_allocation_id")
        if self.kind == "allocate" and self.reverses_allocation_id is not None:
            raise ValueError("正向核销记录不得填写 reverses_allocation_id")
        return self

    @property
    def signed_amount(self) -> Decimal:
        return self.amount.amount if self.kind == "allocate" else -self.amount.amount


class InvoiceCredit(BaseModel):
    """仅减少原票应付，不占用银行流水。"""
    model_config = STRICT
    item_id: str
    invoice_no: str
    issued_on: date
    amount: Money


class AllocationBook(BaseModel):
    """企业不可变核销与冲销台账（仅追加）。两端剩余余额由此实时推导。"""

    model_config = STRICT

    version: int = Field(ge=0)
    allocations: tuple[Allocation, ...] = ()
    credits: tuple[InvoiceCredit, ...] = ()

    def item_credit(self, item_id: str) -> Decimal:
        return sum((c.amount.amount for c in self.credits if c.item_id == item_id), Decimal("0.00"))

    def peak_usage(self, since: date, *, item_id=None, bank_id=None) -> Decimal:
        """补录占用要满足自生效日起所有历史日末的余额。冲销不能先于原核销生效。"""
        if (item_id is None) == (bank_id is None):
            raise ValueError("须指定一端")
        changes = {since: Decimal("0.00")}
        originals = self.by_id()
        for a in self.allocations:
            if (item_id is not None and a.open_item_id != item_id) or (
                    bank_id is not None and a.bank_entry_id != bank_id):
                continue
            day = max(since, a.decided_on, originals.get(a.reverses_allocation_id, a).decided_on)
            changes[day] = changes.get(day, Decimal(0)) + a.signed_amount
        for credit in self.credits:
            if credit.item_id == item_id:
                day = max(since, credit.issued_on)
                changes[day] = changes.get(day, Decimal(0)) + credit.amount.amount
        peak = used = Decimal("0.00")
        for day in sorted(changes):
            used += changes[day]
            peak = max(peak, used)
        return peak

    def through(self, day: date) -> "AllocationBook":
        """按业务日期截取记录，版本号仍标识读取的原始台账。"""
        # 旧记录可能补录了更早的冲销日期，原核销发生前不得算成负核销。
        originals = {r.allocation_id for r in self.allocations if r.kind == "allocate" and r.decided_on <= day}
        return self.model_copy(update={"credits": tuple(c for c in self.credits if c.issued_on <= day),
                                       "allocations": tuple(
            r for r in self.allocations if r.decided_on <= day
            and (r.kind == "allocate" or r.reverses_allocation_id in originals)
        )})

    def by_id(self) -> dict[str, Allocation]:
        return {a.allocation_id: a for a in self.allocations}

    def reversed_ids(self) -> set[str]:
        return {a.reverses_allocation_id for a in self.allocations if a.kind == "reverse" and a.reverses_allocation_id}

    def used_references(self) -> set[str]:
        return {a.reference for a in self.allocations}

    def by_idempotency_key(self) -> dict[str, tuple[Allocation, ...]]:
        grouped: dict[str, list[Allocation]] = {}
        for a in self.allocations:
            if a.idempotency_key:
                grouped.setdefault(a.idempotency_key, []).append(a)
        return {k: tuple(v) for k, v in grouped.items()}

    def bank_allocated(self, bank_entry_id: str) -> Decimal:
        return q2(sum((a.signed_amount for a in self.allocations if a.bank_entry_id == bank_entry_id), Decimal("0.00")))

    def item_allocated(self, open_item_id: str) -> Decimal:
        return q2(sum((a.signed_amount for a in self.allocations if a.open_item_id == open_item_id), Decimal("0.00")))

    def bank_remaining_map(self, bank_book: BankEntryBook) -> dict[str, Decimal]:
        return {
            e.entry_id: q2(e.amount.amount - self.bank_allocated(e.entry_id))
            for e in bank_book.entries
            if e.status == "imported" and e.stable_key is not None
        }

    def item_remaining_map(self, open_book: OpenItemBook) -> dict[str, Decimal]:
        return {
            i.item_id: q2(i.original_amount.amount - self.item_allocated(i.item_id) - self.item_credit(i.item_id))
            for i in open_book.items
        }


__all__ = [
    "Allocation",
    "AllocationBook",
    "AllocationKind",
    "BankDirection",
    "BankEntry",
    "BankEntryBook",
    "BankEntryStatus",
    "CandidateDecision",
    "CandidateStatus",
    "DecisionAction",
    "ImportSummary",
    "MatchCandidate",
    "MatchConfidence",
    "MatchKind",
    "MatchLeg",
    "OpenItem",
    "OpenItemBook",
    "OpenItemDirection",
    "OpenItemSourceType",
    "ReconciliationDecisionBook",
]
