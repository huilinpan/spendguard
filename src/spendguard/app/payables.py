"""应付子账投影。同一来源只在 SG-08 往来台账建项一次。"""
from collections import defaultdict
from datetime import date
from decimal import Decimal

from ..contracts.money import require_cny
from ..contracts.payees import supplier_key
from . import reconciliation as recon, team
from .workspace import WorkspaceError


def add_item(q, owner, item, *, allow_existing=False):
    book = recon._load_open_items(q, owner)
    prev = book.by_source().get(item.source_key)
    if prev:
        if allow_existing and prev.semantic_signature() == item.semantic_signature():
            return prev.item_id
        raise WorkspaceError("应付来源已存在，请核对原始凭据和金额", 409)
    q("INSERT INTO sg_open_items(owner,version,body) VALUES (?,?,?)",
      (owner, book.version+1, item.model_dump_json()))
    return item.item_id


def statement(space, start: date, as_of: date, supplier=None):
    from . import invoices
    recon._company(space)
    if start > as_of:
        raise WorkspaceError("起始日不得晚于截止日")
    with space.db.transaction() as q:
        team._lock(q, space.db, space.owner)
        book = recon._load_open_items(q, space.owner).through(as_of)
        alloc = recon._load_allocations(q, space.owner).through(as_of)
        banks = {b.entry_id: b for b in recon._load_bank_entries(q, space.owner).entries}
        faces = {r["item_id"]: r["face"] for r in invoices.rows(q, space.owner)
                 if r["item_id"] and not r["face"]["credit_for"]}
    events = defaultdict(list)
    by_id = alloc.by_id()
    for a in alloc.allocations:
        original = by_id.get(a.reverses_allocation_id, a)
        bank = banks[a.bank_entry_id]
        events[a.open_item_id].append(dict(kind=a.kind, date=max(a.decided_on, original.decided_on),
            amount=format(a.signed_amount, ".2f"), reference=a.reference, allocation_id=a.allocation_id,
            reverses=a.reverses_allocation_id, bank_txn_id=bank.bank_txn_id, bank_entry_id=bank.entry_id))
    for c in alloc.credits:
        events[c.item_id].append(dict(kind="credit", date=c.issued_on, amount=format(c.amount.amount, ".2f"),
                                      reference=c.invoice_no))
    statements, items, due = {}, [], []
    for i in sorted(book.items, key=lambda x: (x.due_on, x.source_ref)):
        key = supplier_key(i.counterparty)
        if i.direction != "payable" or (supplier and key != supplier_key(supplier)):
            continue
        require_cny(i.original_amount.currency)
        amounts = dict.fromkeys(("opening", "additions", "credits", "net_allocated"), Decimal("0.00"))
        amounts["opening" if i.issued_on < start else "additions"] += i.original_amount.amount
        trail = sorted(events[i.item_id], key=lambda e: e["date"])
        for event in trail:
            # 早于开单日的预付款在开单日才抵应付。红字票减少新增，不冒充银行结算。
            day = max(i.issued_on, event["date"])
            event["date"] = day.isoformat()
            value = Decimal(event["amount"])
            if day < start:
                amounts["opening"] -= value
            elif event["kind"] == "credit":
                amounts["credits"] += value
                amounts["additions"] -= value
            else:
                amounts["net_allocated"] += value
        balance = amounts["opening"] + amounts["additions"] - amounts["net_allocated"]
        amounts["closing"] = balance
        total = statements.setdefault(key, dict(supplier=i.counterparty))
        for k, v in amounts.items():
            total[k] = total.get(k, Decimal(0)) + v
        face = faces.get(i.item_id, {})
        state = "settled" if not balance else "partial" if balance < i.original_amount.amount else "open"
        items.append(dict(item_id=i.item_id, supplier=i.counterparty, source_type=i.source_type,
            source_ref=i.source_ref, contract_no=i.contract_no, acceptance_ref=face.get("acceptance_ref"),
            original_ref=face.get("original_ref"), original_amount=format(i.original_amount.amount, ".2f"),
            issued_on=i.issued_on.isoformat(), due_on=i.due_on.isoformat(), state=state, events=trail,
            **{k:format(v, ".2f") for k,v in amounts.items()}))
        if balance:
            due.append(dict(item_id=i.item_id, supplier=i.counterparty, source_ref=i.source_ref,
                due_on=i.due_on.isoformat(), overdue_days=max(0, (as_of-i.due_on).days),
                amount=format(balance, ".2f")))
    return dict(start=start.isoformat(), as_of=as_of.isoformat(), items=items, due=due,
                statements=[{k: format(v, ".2f") if isinstance(v, Decimal) else v for k,v in row.items()}
                            for row in statements.values()])
