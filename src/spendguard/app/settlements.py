"""SG-58：在途付款申请与银行结算分配服务。

严格守则：
- 仅出纳（register 权限）可执行确认与反向更正，支持部分扣款、合并结算与冲销。
- 异主同额、重复确认、超额分配及内部调拨流水（含成对与单边）一律拒绝（409）。
- 保留旧 sg_ledgers 的 paid/in_flight 快照，不伪造全额已付；合同占用 = 已付 + 剩余在途。
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field

from ..contracts import History, Money, q2
from ..contracts.money import require_cny
from ..contracts.payees import supplier_key
from ..contracts.settlements import (
    PaymentSettlementBook,
    PaymentSettlementEvent,
    PaymentSettlementLeg,
)
from . import approvals, ledger, reconciliation as recon, scopes, team, treasury
from .transactions import enterprise_write
from .workspace import WorkspaceError

DDL = (
    """CREATE TABLE IF NOT EXISTS sg_payment_settlements (
        owner TEXT NOT NULL REFERENCES sg_accounts(id),
        version INTEGER NOT NULL,
        body TEXT NOT NULL,
        PRIMARY KEY(owner, version))""",
)

AmountStr = Annotated[str, Field(pattern=r"^[0-9]{1,16}(?:\.[0-9]{1,2})?$")]
RefStr = Annotated[str, Field(min_length=1, max_length=64)]


class SettlementLegInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    contract_no: RefStr
    request_no: RefStr
    bank_entry_id: RefStr
    open_item_id: RefStr | None = None
    amount: AmountStr


class SettlementCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    version: int = Field(ge=0, strict=True)
    legs: tuple[SettlementLegInput, ...] = Field(min_length=1, max_length=50)
    settled_on: date
    reviewer: RefStr = "cashier"
    reference: RefStr
    note: str = Field(default="", max_length=300)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


class SettlementReverseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    version: int = Field(ge=1, strict=True)
    settlement_id: RefStr
    settled_on: date
    reviewer: RefStr = "cashier"
    reference: RefStr
    note: str = Field(min_length=1, max_length=300)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


def _load(q, owner: str) -> PaymentSettlementBook:
    rows = q(
        "SELECT version,body FROM sg_payment_settlements WHERE owner=? ORDER BY version",
        (owner,),
    ).fetchall()
    events = tuple(PaymentSettlementEvent.model_validate_json(body) for _, body in rows)
    return PaymentSettlementBook(version=rows[-1][0] if rows else 0, events=events)


def read(space) -> PaymentSettlementBook:
    recon._company(space)
    with space.db.transaction() as q:
        return _load(q, space.owner)


def _summary_from_books(
    hist: History,
    ledger_version: int,
    ledger_as_of: str,
    book: PaymentSettlementBook,
    *,
    as_of: date,
    duplicate: bool = False,
    last_event: dict[str, Any] | None = None,
) -> dict[str, Any]:
    view_book = book.through(as_of)
    rows = []
    paid_sum = Decimal("0.00")
    in_flight_sum = Decimal("0.00")
    committed_sum = Decimal("0.00")
    for rec in hist.records:
        if rec.paid_on > as_of:
            continue
        item = view_book.request_breakdown(rec)
        rows.append(item)
        paid_sum += Decimal(item["settled_paid"])
        in_flight_sum += Decimal(item["remaining_in_flight"])
        committed_sum += Decimal(item["contract_committed"])
    legacy = ledger.totals(tuple(r for r in hist.records if r.paid_on <= as_of))
    return dict(
        as_of=as_of.isoformat(),
        version=book.version,
        ledger_version=ledger_version,
        ledger_as_of=ledger_as_of,
        duplicate=duplicate,
        legacy_paid=legacy["paid"],
        legacy_in_flight=legacy["in_flight"],
        settled_paid=format(q2(paid_sum), ".2f"),
        remaining_in_flight=format(q2(in_flight_sum), ".2f"),
        contract_committed=format(q2(committed_sum), ".2f"),
        requests=rows,
        events=[e.model_dump(mode="json") for e in view_book.events],
        last_event=last_event,
    )


def summary(space, *, as_of: date | None = None) -> dict[str, Any]:
    recon._company(space)
    day = as_of or date.today()
    with space.db.transaction() as q:
        scopes.current(q, space, "get_payment_settlements")
        row = q(
            "SELECT version,as_of,body FROM sg_ledgers WHERE owner=? AND as_of<=? ORDER BY version DESC LIMIT 1",
            (space.owner, day.isoformat()),
        ).fetchone()
        if row:
            lver, lday, hist = row[0], row[1], History.model_validate_json(row[2])
        else:
            lver, lday, hist = 0, "", History(available=False)
        book = _load(q, space.owner)
    return _summary_from_books(hist, lver, lday, book, as_of=day)


def settle(space, body: SettlementCreateRequest) -> dict[str, Any]:
    """确认一笔或多笔在途付款申请的银行实际扣款（部分扣款或合并结算）。"""
    if space.role not in ("cashier", "solo"):
        raise WorkspaceError("仅出纳可执行付款结算确认", 403)
    if body.settled_on > date.today():
        raise WorkspaceError("结算确认日期不能晚于今天", 400)
    legs_models = tuple(
        PaymentSettlementLeg(
            contract_no=leg.contract_no,
            request_no=leg.request_no,
            bank_entry_id=leg.bank_entry_id,
            open_item_id=leg.open_item_id,
            amount=Money.of(leg.amount),
        )
        for leg in body.legs
    )
    with enterprise_write(space, "post_payment_settlement") as (space, q):
        scopes.current(q, space, "post_payment_settlement")
        book = _load(q, space.owner)
        lrow = q(
            "SELECT version,as_of,body FROM sg_ledgers WHERE owner=? ORDER BY version DESC LIMIT 1",
            (space.owner,),
        ).fetchone()
        if not lrow:
            raise WorkspaceError("企业尚未建立付款台账，无法关联在途申请", 409)
        lver, lday, hist = lrow[0], lrow[1], History.model_validate_json(lrow[2])

        if body.idempotency_key:
            prev = book.by_idempotency_key().get(body.idempotency_key)
            if prev is not None:
                if (
                    prev.kind == "settle"
                    and prev.legs == legs_models
                    and prev.settled_on == body.settled_on
                ):
                    return _summary_from_books(
                        hist, lver, lday, book, as_of=body.settled_on,
                        duplicate=True, last_event=prev.model_dump(mode="json"),
                    )
                raise WorkspaceError("幂等键已用于其他结算分配，禁止复用", 409)

        if book.version != body.version:
            raise WorkspaceError("付款结算分配台账版本已更新，请刷新后重试", 409)
        if body.reference in book.used_references():
            raise WorkspaceError("结算凭据号已使用，请使用唯一凭据号", 409)

        bank_book = recon._load_bank_entries(q, space.owner)
        transfer_book = treasury._load_transfers(q, space.owner)
        open_book = recon._load_open_items(q, space.owner)
        alloc_book = recon._load_allocations(q, space.owner)

        transfer_bank_ids = transfer_book.active_bank_entry_ids()
        # A backdated settlement would overlap a transfer that has since been reversed.
        for event in transfer_book.events:
            if event.kind == "reverse" and event.transfer_date > body.settled_on:
                transfer_bank_ids.update(eid for eid in (
                    event.outflow_bank_entry_id, event.inflow_bank_entry_id) if eid)
        banks_by_id = {e.entry_id: e for e in bank_book.entries}
        items_by_id = {i.item_id: i for i in open_book.items}
        ledger_by_key = {(r.contract_no or "", r.request_no): r for r in hist.records}

        req_used: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
        bank_used: dict[str, Decimal] = defaultdict(Decimal)

        for leg in legs_models:
            require_cny(leg.amount.currency)
            rec = ledger_by_key.get((leg.contract_no, leg.request_no))
            if rec is None:
                raise WorkspaceError(f"未找到本企业付款台账记录 {leg.contract_no}/{leg.request_no}", 404)
            if rec.status != "in_flight":
                raise WorkspaceError(f"申请 {leg.contract_no}/{leg.request_no} 已为全额已付快照，不能重复结算确认", 409)
            if body.settled_on < rec.paid_on:
                raise WorkspaceError("结算确认日期不能早于在途登记日期", 400)

            bank_entry = banks_by_id.get(leg.bank_entry_id)
            if bank_entry is None:
                raise WorkspaceError(f"未找到银行流水 {leg.bank_entry_id}", 404)
            if bank_entry.status != "imported" or bank_entry.direction != "outflow":
                raise WorkspaceError("仅已导入的支出类银行流水可用于抵扣在途付款申请", 409)
            require_cny(bank_entry.amount.currency)
            if leg.bank_entry_id in transfer_bank_ids:
                raise WorkspaceError("内部调拨流水不得用于抵扣在途付款申请", 409)
            if body.settled_on < bank_entry.booked_on:
                raise WorkspaceError("结算确认日期不能早于银行流水记账日", 400)
            if supplier_key(bank_entry.counterparty) != supplier_key(rec.supplier or ""):
                raise WorkspaceError("银行流水交易对方与付款申请供应商不一致，异主同额不得抵扣", 409)

            req_rem = q2(rec.amount.amount - book.settled_for_request(leg.contract_no, leg.request_no) - req_used[(leg.contract_no, leg.request_no)])
            if leg.amount.amount > req_rem:
                raise WorkspaceError(
                    f"申请 {leg.contract_no}/{leg.request_no} 分配额 {leg.amount.amount:.2f} 超过剩余在途 {req_rem:.2f}",
                    409,
                )
            bank_rem = q2(bank_entry.amount.amount - book.settled_for_bank(leg.bank_entry_id) - bank_used[leg.bank_entry_id])
            if leg.amount.amount > bank_rem:
                raise WorkspaceError(
                    f"银行流水 {leg.bank_entry_id} 分配额 {leg.amount.amount:.2f} 超过剩余可分配额 {bank_rem:.2f}",
                    409,
                )

            if leg.open_item_id:
                item = items_by_id.get(leg.open_item_id)
                if item is None or item.direction != "payable":
                    raise WorkspaceError(f"未找到关联应付未结项 {leg.open_item_id}", 404)
                if supplier_key(item.counterparty) != supplier_key(rec.supplier or ""):
                    raise WorkspaceError("关联应付未结项供应商与申请不一致", 409)
                item_rem = alloc_book.item_remaining_map(open_book).get(item.item_id, Decimal("0.00"))
                if leg.amount.amount > item.original_amount.amount:
                    raise WorkspaceError("分配额超过关联应付原额", 409)
                # 应付核销与付款结算分列核算，但不允许指向已超额项目
                if item_rem < Decimal("0.00"):
                    raise WorkspaceError("关联应付未结项余额异常，请先核对往来", 409)

            req_used[(leg.contract_no, leg.request_no)] += leg.amount.amount
            bank_used[leg.bank_entry_id] += leg.amount.amount

        event = PaymentSettlementEvent(
            version=book.version + 1,
            kind="settle",
            legs=legs_models,
            ledger_version=lver,
            bank_version=bank_book.version,
            transfer_version=transfer_book.version,
            settled_on=body.settled_on,
            reviewer=space.actor or body.reviewer,
            reference=body.reference,
            note=body.note,
            idempotency_key=body.idempotency_key,
        )
        added = q(
            "INSERT INTO sg_payment_settlements(owner,version,body) VALUES (?,?,?) ON CONFLICT(owner,version) DO NOTHING",
            (space.owner, event.version, event.model_dump_json()),
        )
        if not added.rowcount:
            raise WorkspaceError("付款结算分配并发冲突，请刷新后重试", 409)
        updated = _load(q, space.owner)
        return _summary_from_books(
            hist, lver, lday, updated, as_of=body.settled_on,
            duplicate=False, last_event=event.model_dump(mode="json"),
        )


def reverse(space, body: SettlementReverseRequest) -> dict[str, Any]:
    """追加反向更正记录，保留原结算分配并精确恢复剩余在途与银行可分配额。"""
    if space.role not in ("cashier", "solo"):
        raise WorkspaceError("仅出纳可执行付款结算反向更正", 403)
    if body.settled_on > date.today():
        raise WorkspaceError("反向更正日期不能晚于今天", 400)
    with enterprise_write(space, "post_payment_settlement_reverse") as (space, q):
        scopes.current(q, space, "post_payment_settlement_reverse")
        book = _load(q, space.owner)
        lrow = q(
            "SELECT version,as_of,body FROM sg_ledgers WHERE owner=? ORDER BY version DESC LIMIT 1",
            (space.owner,),
        ).fetchone()
        if not lrow:
            raise WorkspaceError("企业尚未建立付款台账", 409)
        lver, lday, hist = lrow[0], lrow[1], History.model_validate_json(lrow[2])

        if body.idempotency_key:
            prev = book.by_idempotency_key().get(body.idempotency_key)
            if prev is not None:
                if prev.kind == "reverse" and prev.reverses_settlement_id == body.settlement_id:
                    return _summary_from_books(
                        hist, lver, lday, book, as_of=body.settled_on,
                        duplicate=True, last_event=prev.model_dump(mode="json"),
                    )
                raise WorkspaceError("幂等键已用于其他反向更正，禁止复用", 409)

        if book.version != body.version:
            raise WorkspaceError("付款结算分配台账版本已更新，请刷新后重试", 409)
        if body.reference in book.used_references():
            raise WorkspaceError("凭据号已使用，请使用唯一凭据号", 409)
        orig = book.by_id().get(body.settlement_id)
        if orig is None or orig.kind != "settle":
            raise WorkspaceError("未找到对应的正向结算分配记录", 404)
        if orig.settlement_id in book.reversed_ids():
            raise WorkspaceError("该结算分配记录已被反向更正，禁止重复冲销", 409)
        if body.settled_on < orig.settled_on:
            raise WorkspaceError("反向更正日期不能早于原结算日期", 400)

        event = PaymentSettlementEvent(
            version=book.version + 1,
            kind="reverse",
            legs=orig.legs,
            reverses_settlement_id=orig.settlement_id,
            ledger_version=orig.ledger_version,
            bank_version=orig.bank_version,
            transfer_version=orig.transfer_version,
            settled_on=body.settled_on,
            reviewer=space.actor or body.reviewer,
            reference=body.reference,
            note=body.note,
            idempotency_key=body.idempotency_key,
        )
        added = q(
            "INSERT INTO sg_payment_settlements(owner,version,body) VALUES (?,?,?) ON CONFLICT(owner,version) DO NOTHING",
            (space.owner, event.version, event.model_dump_json()),
        )
        if not added.rowcount:
            raise WorkspaceError("付款结算更正并发冲突，请刷新后重试", 409)
        updated = _load(q, space.owner)
        return _summary_from_books(
            hist, lver, lday, updated, as_of=body.settled_on,
            duplicate=False, last_event=event.model_dump(mode="json"),
        )


__all__ = [
    "DDL",
    "SettlementCreateRequest",
    "SettlementLegInput",
    "SettlementReverseRequest",
    "read",
    "reverse",
    "settle",
    "summary",
]
