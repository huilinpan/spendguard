"""服务端核实合成映射来源。调用方持有企业行锁，所有读取共用同一事务。"""
from datetime import date
from decimal import Decimal

from ..contracts.money import Money
from ..contracts.reconciliation import OpenItem, BankEntry, Allocation
from ..contracts.treasury import InternalTransferEvent
from . import expenses, reconciliation, settlements, treasury
from .workspace import WorkspaceError


STAGES = {
    "payable_invoice": "accrual", "receivable_invoice": "accrual", "expense_claim": "accrual",
    "payment_settlement": "settlement", "receipt_allocation": "settlement",
    "internal_transfer": "transfer", "refund": "refund",
}


def _require(condition):
    if not condition:
        raise WorkspaceError("未找到本企业有效业务来源，或来源版本、金额、日期、方向、归属不符", 409)


def _one(rows):
    if len(rows) != 1:
        raise WorkspaceError("业务来源缺失或存在多个匹配项，须先核实原单", 409)
    return rows[0]


def verify(q, owner, *, kind, stage, ref, version, amount, party, day, department, project,
           allow_preview=False) -> bool:
    """核实来源并返回是否已具备过账证据。仅允许已挂账应付单作结算预览。"""
    _require(STAGES.get(kind) == stage and amount > 0)

    def check(index, value, effective, counterparty=None, prefix="v"):
        _require(version in {f"v{index}", f"{prefix}{index}"})
        _require(value.currency == "CNY" and value.amount == amount and effective <= day)
        if counterparty is not None:
            _require(party == counterparty)

    def invoice(direction, prefix="v"):
        rows = q("SELECT version,body FROM sg_open_items WHERE owner=?", (owner,)).fetchall()
        i, item = _one([(i, it) for i, raw in rows if (it := OpenItem.model_validate_json(raw)).source_key
                        == (direction, "invoice", ref)])
        check(i, item.original_amount, item.issued_on, item.counterparty, prefix)

    if kind in ("payable_invoice", "receivable_invoice"):
        invoice(kind.split("_")[0])
    elif kind == "payment_settlement":
        book = settlements._load(q, owner)
        event = book.by_id().get(ref)
        if event is None and allow_preview:
            # 兼容旧版以应付发票为依据的试制草稿。此编号不能充当银行结算证据。
            invoice("payable", "s")
            return False
        _require(event and event.kind == "settle" and ref not in book.reversed_ids())
        banks = {e.entry_id: e for e in reconciliation._load_bank_entries(q, owner).matchable_entries()}
        transfers = treasury._load_transfers(q, owner).active_bank_entry_ids()
        for leg in event.legs:
            entry = banks.get(leg.bank_entry_id)
            _require(entry and entry.direction == "outflow" and entry.entry_id not in transfers
                     and entry.amount.currency == "CNY" and entry.counterparty == party)
        check(event.version, Money.of(event.total_amount), event.settled_on, party, "s")
    elif kind == "receipt_allocation":
        rows = q("SELECT version,body FROM sg_allocations WHERE owner=?", (owner,)).fetchall()
        i, event = _one([(i, ev) for i, raw in rows if (ev := Allocation.model_validate_json(raw)).allocation_id == ref])
        _require(event.kind == "allocate" and ref not in reconciliation._load_allocations(q, owner).reversed_ids())
        item = _one([it for it in reconciliation._load_open_items(q, owner).items
                     if it.item_id == event.open_item_id and it.direction == "receivable"])
        check(i, event.amount, event.decided_on, item.counterparty)
    elif kind == "internal_transfer":
        rows = q("SELECT version,body FROM sg_internal_transfers WHERE owner=? ORDER BY version", (owner,)).fetchall()
        hits = [(i, tr) for i, raw in rows if (tr := InternalTransferEvent.model_validate_json(raw)).transfer_id == ref]
        _require(hits and hits[-1][1].kind == "pair")
        i, event = hits[-1]
        check(i, event.amount, max(event.transfer_date, event.outflow_booked_on, event.inflow_booked_on))
        _require(party in (None, f"{event.from_account_label}->{event.to_account_label}"))
    elif kind == "expense_claim":
        events = expenses._events(q, owner).get(ref)
        _require(events and events[-1]["status"] in ("approved", "registered"))
        event = events[-1]
        _require((department, project) == (event["claim"]["department"], event["claim"].get("project")))
        check(event["version"], Money.of(Decimal(event["amount"])), date.fromisoformat(event["created"][:10]))
    elif kind == "refund":
        rows = q("SELECT version,body FROM sg_bank_entries WHERE owner=?", (owner,)).fetchall()
        i, entry = _one([(i, e) for i, raw in rows if (e := BankEntry.model_validate_json(raw)).entry_id == ref])
        _require(entry.status == "imported" and entry.direction == "inflow"
                 and ref not in treasury._load_transfers(q, owner).active_bank_entry_ids()
                 and not reconciliation._load_allocations(q, owner).bank_allocated(ref))
        check(i, entry.amount, entry.booked_on, entry.counterparty)
    else:
        raise WorkspaceError("未支持的映射来源", 409)
    return True
