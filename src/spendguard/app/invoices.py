"""离线票面核对和应付来源绑定。保留异常原始录入和原件索引，不作官方验真。"""
from __future__ import annotations

from collections import defaultdict
from datetime import date
from decimal import Decimal
import json
from typing import Annotated, Literal
import unicodedata

from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..contracts import History, Money
from ..contracts.payees import supplier_key
from ..contracts.reconciliation import InvoiceCredit, OpenItem
from . import approvals, payables, reconciliation as recon
from .workspace import WorkspaceError

DDL = """CREATE TABLE IF NOT EXISTS sg_invoice_faces (
    owner TEXT NOT NULL REFERENCES sg_accounts(id), version INTEGER NOT NULL,
    body TEXT NOT NULL, PRIMARY KEY(owner,version))"""

Amount = Annotated[str, Field(pattern=r"^[0-9]{1,16}(?:\.[0-9]{1,2})?$")]
Ref = Annotated[str, Field(min_length=1, max_length=64)]
Supplier = Annotated[str, Field(min_length=1, max_length=200)]


def number(value):
    return "".join(unicodedata.normalize("NFKC", value).split()).upper()


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    @field_validator("*", mode="before")
    @classmethod
    def printable(cls, v):
        if isinstance(v, str) and not v.isprintable():
            raise ValueError("请删除控制字符")
        return v


class Invoice(Input):
    invoice_no: Ref
    supplier: Supplier
    purpose: Literal["purchase", "expense"] = "purchase"
    issued_on: date | None = None
    net: Amount | None = None
    tax: Amount | None = None
    total: Amount | None = None
    original_ref: Ref | None = None
    report_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    contract_no: Ref | None = None
    acceptance_ref: Ref | None = None
    due_on: date | None = None
    credit_for: Ref | None = None
    sku: Ref | None = None
    unit_price: Amount | None = None

    @field_validator("invoice_no", "credit_for")
    @classmethod
    def identity(cls, v):
        if v is None:
            return None
        key = number(v)
        if not key or len(key) > 64:
            raise ValueError("发票号格式无效")
        return key


def rows(q, owner):
    return [json.loads(r[0]) for r in q("SELECT body FROM sg_invoice_faces WHERE owner=? ORDER BY version",
                                       (owner,)).fetchall()]


def credits(q, owner):
    return tuple(InvoiceCredit(item_id=r["item_id"], invoice_no=f["invoice_no"],
        issued_on=f["issued_on"], amount=Money.of(f["total"])) for r in rows(q, owner)
        if r["item_id"] and (f := r["face"])["credit_for"])


def indexed(entries):
    result = {}
    for row in entries:
        if row["issues"]:
            continue
        f = row["face"]
        if f["credit_for"]:
            parent = result[f["credit_for"]]
            parent["remaining"] -= Decimal(f["total"])
            for k in ("net", "tax"):
                parent[k] -= Decimal(f[k])
        result[f["invoice_no"]] = dict(row, net=Decimal(f["net"]), tax=Decimal(f["tax"]),
                                        remaining=Decimal(0) if f["credit_for"] else Decimal(f["total"]))
    return result


def register(space):
    from . import expenses
    recon._company(space)
    with space.db.transaction() as q:
        entries = rows(q, space.owner)
        alloc = recon._load_allocations(q, space.owner)
        banks = recon._load_bank_entries(q, space.owner).entries
        ledger_rows = history(q, space.owner)
        expense_trails = expenses._events(q, space.owner)
    valid = indexed(entries)

    credits_by_parent = defaultdict(list)
    anomalies_by_no = defaultdict(list)
    for row in entries:
        f = row["face"]
        if row["issues"]:
            anomalies_by_no[f["invoice_no"]].append(
                dict(version=row["version"], created=row.get("created"), issues=list(row["issues"]),
                     original_ref=f.get("original_ref"))
            )
        elif f["credit_for"]:
            credits_by_parent[f["credit_for"]].append(
                dict(invoice_no=f["invoice_no"], issued_on=f["issued_on"], amount=f["total"],
                     original_ref=f.get("original_ref"))
            )

    ledger_by_inv = defaultdict(Decimal)
    for rec in ledger_rows:
        if rec.invoice_no:
            ledger_by_inv[number(rec.invoice_no)] += rec.amount.amount

    claims_by_inv = defaultdict(list)
    for claim_no, trail in expense_trails.items():
        latest = trail[-1]
        for ln in latest["claim"]["lines"]:
            claims_by_inv[number(ln["invoice_no"])].append(
                dict(
                    claim_no=claim_no,
                    version=latest["version"],
                    status=latest["status"],
                    amount=ln["amount"],
                    item_id=latest.get("item_id"),
                )
            )

    def _item_settlement(item_id: str | None) -> tuple[Decimal, Decimal, list[dict]]:
        if not item_id:
            return Decimal("0.00"), Decimal("0.00"), []
        net_alloc = alloc.item_allocated(item_id)
        rev_amt = sum(
            (a.amount.amount for a in alloc.allocations if a.open_item_id == item_id and a.kind == "reverse"),
            Decimal("0.00"),
        )
        trail = [
            dict(
                allocation_id=a.allocation_id,
                kind=a.kind,
                amount=format(a.amount.amount, ".2f"),
                decided_on=a.decided_on.isoformat(),
                reference=a.reference,
                reverses=a.reverses_allocation_id,
            )
            for a in alloc.allocations
            if a.open_item_id == item_id
        ]
        return net_alloc, rev_amt, trail

    def _bank_refunds(inv_no: str, sup: str, item_id: str | None) -> tuple[Decimal, list[dict]]:
        sup_norm = supplier_key(sup)
        matched = []
        total_ref = Decimal("0.00")
        for b in banks:
            if b.status != "imported" or b.direction != "inflow":
                continue
            if supplier_key(b.counterparty) != sup_norm:
                continue
            memo_norm = number(b.memo or "")
            if inv_no in memo_norm or (item_id and number(item_id) in memo_norm):
                total_ref += b.amount.amount
                matched.append(
                    dict(
                        entry_id=b.entry_id,
                        bank_txn_id=b.bank_txn_id,
                        booked_on=b.booked_on.isoformat(),
                        amount=format(b.amount.amount, ".2f"),
                        memo=b.memo,
                    )
                )
        return total_ref, matched

    for row in entries:
        f = row["face"]
        inv_no = f["invoice_no"]
        if row["issues"]:
            row["remaining"] = "0.00"
            row["lifecycle"] = dict(
                original_amount=f.get("total") or "0.00",
                credited_amount="0.00",
                net_amount="0.00",
                allocated_amount="0.00",
                reversed_allocation_amount="0.00",
                bank_refund_amount="0.00",
                ledger_used_amount="0.00",
                expense_used_amount="0.00",
                remaining_balance="0.00",
                credit_notes=[],
                expense_claims=[],
                allocations=[],
                bank_refunds=[],
                anomalies=anomalies_by_no.get(inv_no, []),
                lifecycle_state="issue",
                original_ref=f.get("original_ref"),
            )
            continue

        net_face = valid[inv_no]["remaining"]
        row["remaining"] = format(net_face, ".2f")
        if f["credit_for"]:
            row["lifecycle"] = dict(
                original_amount=f["total"],
                credited_amount="0.00",
                net_amount="0.00",
                allocated_amount="0.00",
                reversed_allocation_amount="0.00",
                bank_refund_amount="0.00",
                ledger_used_amount="0.00",
                expense_used_amount="0.00",
                remaining_balance="0.00",
                credit_notes=[],
                expense_claims=[],
                allocations=[],
                bank_refunds=[],
                anomalies=[],
                lifecycle_state="credit_note",
                original_ref=f.get("original_ref"),
            )
            continue

        orig_amt = Decimal(f["total"])
        cnotes = credits_by_parent.get(inv_no, [])
        credited = sum((Decimal(c["amount"]) for c in cnotes), Decimal("0.00"))
        e_claims = claims_by_inv.get(inv_no, [])
        active_claims = [c for c in e_claims if c["status"] in ("pending", "approved", "registered")]
        expense_used = sum((Decimal(c["amount"]) for c in active_claims), Decimal("0.00"))
        ledger_used = ledger_by_inv.get(inv_no, Decimal("0.00"))

        linked_item_ids = []
        if row.get("item_id"):
            linked_item_ids.append(row["item_id"])
        for c in active_claims:
            if c.get("item_id") and c["item_id"] not in linked_item_ids:
                linked_item_ids.append(c["item_id"])

        allocated = Decimal("0.00")
        reversed_alloc = Decimal("0.00")
        alloc_trail: list[dict] = []
        for iid in linked_item_ids:
            na, ra, tr = _item_settlement(iid)
            allocated += na
            reversed_alloc += ra
            alloc_trail.extend(tr)

        refund_amt, refund_list = _bank_refunds(inv_no, f["supplier"], row.get("item_id"))
        if f["purpose"] == "expense":
            consumed = max(expense_used, allocated)
        else:
            consumed = max(allocated, ledger_used)
        rem_bal = max(Decimal("0.00"), net_face - consumed)

        if net_face == Decimal("0.00"):
            state = "credited"
        elif rem_bal == Decimal("0.00"):
            state = "settled"
        elif consumed > Decimal("0.00") or credited > Decimal("0.00"):
            state = "partial"
        else:
            state = "open"

        row["lifecycle"] = dict(
            original_amount=format(orig_amt, ".2f"),
            credited_amount=format(credited, ".2f"),
            net_amount=format(net_face, ".2f"),
            allocated_amount=format(allocated, ".2f"),
            reversed_allocation_amount=format(reversed_alloc, ".2f"),
            bank_refund_amount=format(refund_amt, ".2f"),
            ledger_used_amount=format(ledger_used, ".2f"),
            expense_used_amount=format(expense_used, ".2f"),
            remaining_balance=format(rem_bal, ".2f"),
            credit_notes=cnotes,
            expense_claims=e_claims,
            allocations=alloc_trail,
            bank_refunds=refund_list,
            anomalies=anomalies_by_no.get(inv_no, []),
            lifecycle_state=state,
            original_ref=f.get("original_ref"),
        )
    return dict(offline_only=True, version=len(entries), items=entries)


def history(q, owner, *, as_of=None):
    if as_of is None:
        row = q("SELECT body FROM sg_ledgers WHERE owner=? ORDER BY version DESC LIMIT 1", (owner,)).fetchone()
    else:
        row = q("SELECT body FROM sg_ledgers WHERE owner=? AND as_of<=? ORDER BY version DESC LIMIT 1",
                (owner, as_of.isoformat())).fetchone()
    return History.model_validate_json(row[0]).records if row else ()


def guard_purchase(q, owner, records):
    """同一原票可分次登记，累计不能超过净额。未入新台账的历史票沿用原规则。"""
    valid = indexed(rows(q, owner))
    totals = defaultdict(Decimal)
    for r in records:
        key = number(r.invoice_no)
        if key not in valid:
            continue
        f = valid[key]["face"]
        totals[key] += r.amount.amount
        if (f["purpose"] != "purchase" or f["credit_for"] or f["contract_no"] != r.contract_no
                or supplier_key(f["supplier"]) != supplier_key(r.supplier) or totals[key] > valid[key]["remaining"]):
            raise WorkspaceError("采购与费用票据重复、归属冲突或超过原票净额", 409)


def guard_report(q, owner, report):
    from ..contracts import PaidRecord
    if not q("SELECT 1 FROM sg_invoice_faces WHERE owner=? LIMIT 1", (owner,)).fetchone():
        return
    sources = report["sources"]
    row = PaidRecord(contract_no=report["ledger"]["contract"], request_no="review",
        invoice_no=sources["invoice"]["fields"]["invoice_no"]["normalized"],
        supplier=sources["contract"]["fields"]["supplier_name"]["normalized"],
        amount=Money.of(report["ledger"]["requested"]), paid_on=date.today(), status="in_flight")
    guard_purchase(q, owner, (*history(q, owner), row))


def check_import(q, owner, candidates, existing):
    keys = {number(i.source_ref): i for i in existing
            if i.direction == "payable" and i.source_type == "invoice"}
    valid = indexed(rows(q, owner))
    for idx, i in enumerate(candidates, 1):
        if i.direction != "payable" or i.source_type != "invoice":
            continue
        key = number(i.source_ref)
        if ((key in keys and i.source_ref != keys[key].source_ref)
                or (key in valid and (valid[key]["face"]["credit_for"] or not valid[key]["item_id"]))):
            error = WorkspaceError("发票已绑定其他来源或费用，不能重复建项", 409)
            error.row_no = idx
            raise error
        keys[key] = i


def _origin(q, owner, f, issues):
    if not f.report_id:
        return None
    report, *_ = approvals._report(q, owner, f.report_id)
    sources = report["sources"]

    def field(kind, name):
        return sources.get(kind, {}).get("fields", {}).get(name, {}).get("normalized", "").strip()

    ref = dict(invoice_no=field("invoice", "invoice_no"), supplier=field("invoice", "seller_name"),
        total=field("invoice", "amount"), issued_on=field("invoice", "issued_on"),
        contract_no=field("contract", "contract_no"), acceptance_ref=field("goods_receipt", "gr_no"),
        sha256=sources.get("invoice", {}).get("sha256"), revision=sources.get("invoice", {}).get("revision"))
    if (not all(ref.values()) or f.purpose != "purchase" or f.credit_for
            or f.invoice_no != number(ref["invoice_no"]) or f.acceptance_ref != ref["acceptance_ref"]
            or f.contract_no != ref["contract_no"] or str(f.issued_on) != ref["issued_on"]
            or supplier_key(f.supplier) != supplier_key(ref["supplier"])
            or not f.total or Decimal(f.total) != Decimal(ref["total"])):
        issues.append("与本企业归档的合同、验收或发票不一致")
    return ref


def _pending_purchase(q, owner, invoice_no):
    active = q("SELECT body FROM sg_payment_events e WHERE owner=? AND version=("
               "SELECT MAX(version) FROM sg_payment_events WHERE owner=e.owner AND flow=e.flow)",
               (owner,)).fetchall()
    for (raw,) in active:
        event = json.loads(raw)
        if event["status"] in ("pending", "approved"):
            report, *_ = approvals._report(q, owner, event["report_id"])
            if number(report["sources"]["invoice"]["fields"]["invoice_no"]["normalized"]) == invoice_no:
                return True
    return False


def _issues(f):
    issues = []
    if not f.original_ref or not f.issued_on or None in (f.net, f.tax, f.total):
        issues.append("缺原件索引、日期或价税资料")
    elif Decimal(f.total) <= 0 or Decimal(f.net)+Decimal(f.tax) != Decimal(f.total):
        issues.append("价税合计不符或合计非正")
    if f.issued_on and f.issued_on > date.today():
        issues.append("开票日期晚于今天")
    if f.purpose == "purchase" and not f.credit_for:
        if not (f.contract_no and f.acceptance_ref and f.due_on):
            issues.append("缺合同、验收或到期日")
        elif f.issued_on and f.due_on < f.issued_on:
            issues.append("到期日早于开票日")
    if bool(f.sku) != bool(f.unit_price) or (f.unit_price and Decimal(f.unit_price) <= 0):
        issues.append("物料与正单价须同时提供")
    return issues


def _bind(q, space, f, valid):
    owner = space.owner
    existing = [i for i in recon._load_open_items(q, owner).items
                if i.direction == "payable" and i.source_type == "invoice" and number(i.source_ref) == f.invoice_no]
    if f.credit_for or f.purpose == "expense":
        if existing or _pending_purchase(q, owner, f.invoice_no):
            raise WorkspaceError("此发票已用于采购应付或审批", 409)
    if f.credit_for:
        base = valid.get(f.credit_for)
        if not base or base["face"]["credit_for"]:
            raise WorkspaceError("未找到有效原票", 409)
        old = base["face"]
        if (old["purpose"] != f.purpose or supplier_key(old["supplier"]) != supplier_key(f.supplier)
                or f.issued_on.isoformat() < old["issued_on"] or Decimal(f.total) > base["remaining"]
                or Decimal(f.net) > base["net"] or Decimal(f.tax) > base["tax"]
                or (f.contract_no and f.contract_no != old["contract_no"])):
            raise WorkspaceError("红冲归属、日期或剩余额度不符", 409)
        item_id = base["item_id"]
        if item_id:
            alloc = recon._load_allocations(q, owner)
            if alloc.peak_usage(f.issued_on, item_id=item_id) + Decimal(f.total) > Decimal(old["total"]):
                raise WorkspaceError("红冲超过可用应付余额，请先核实结算", 409)
        else:
            from .expenses import used
            if f.credit_for in used(q, owner):
                raise WorkspaceError("原票已用于有效报销，须先撤回或人工核对", 409)
        return item_id
    if f.purpose == "expense":
        return None
    if len(existing) > 1:
        raise WorkspaceError("发现多笔同号应付，请先核对", 409)
    item = OpenItem(direction="payable", source_type="invoice", counterparty=f.supplier,
        source_ref=existing[0].source_ref if existing else f.invoice_no, contract_no=f.contract_no,
        original_amount=Money.of(f.total), issued_on=f.issued_on, due_on=f.due_on,
        batch_id="invoice", note="验收凭据 "+f.acceptance_ref)
    return payables.add_item(q, owner, item, allow_existing=True)


def record(space, body: Invoice):
    approvals._require(space, "operator")
    with space.db.transaction() as q:
        approvals._begin(q, space)
        entries = rows(q, space.owner)
        valid = indexed(entries)
        face = body.model_dump(mode="json")
        for r in entries:
            if r["face"] == face:
                return dict(r, duplicate=True)
        if body.invoice_no in valid:
            raise WorkspaceError("重复发票，不能覆盖已核对原票", 409)
        issues = _issues(body)
        origin = _origin(q, space.owner, body, issues)
        item = None if issues else _bind(q, space, body, valid)
        row = dict(face=face, origin=origin, version=len(entries)+1, item_id=item, issues=issues,
                   actor=space.actor, created=approvals._now())
        q("INSERT INTO sg_invoice_faces VALUES (?,?,?)", (space.owner, row["version"], json.dumps(row)))
        if not issues:
            guard_purchase(q, space.owner, history(q, space.owner))
        return dict(row, duplicate=False)
