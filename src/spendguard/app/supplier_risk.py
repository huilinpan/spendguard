"""企业内供应商调查档案。风险线索只供人工复核，不参与付款授权。"""
from collections import defaultdict
from datetime import datetime
import json
from typing import Literal

from pydantic import Field

from ..contracts import Money
from ..contracts.analytics import HistoricalPriceRecord
from ..contracts.payees import supplier_key
from ..match.price_clues import detect_price_and_tx_clues
from . import approvals, invoices, obligations, payees, reconciliation, team
from .invoices import Input, Ref, Supplier
from .workspace import WorkspaceError, _digest

DDL = """CREATE TABLE IF NOT EXISTS sg_supplier_cases (
    owner TEXT NOT NULL REFERENCES sg_accounts(id), supplier TEXT NOT NULL, case_id TEXT NOT NULL,
    version INTEGER NOT NULL, body TEXT NOT NULL, PRIMARY KEY(owner,supplier,case_id,version))"""


class Dispute(Input):
    supplier: Supplier
    contract_no: Ref
    reference: Ref
    reason: str = Field(min_length=1, max_length=240)


class Follow(Input):
    supplier: Supplier
    case_id: str = Field(pattern=r"^[a-f0-9]{64}$")
    responsible: str = Field(pattern=r"^[a-f0-9]{32}$")
    version: int = Field(strict=True, ge=0)
    action: Literal["assign", "close", "reopen"]
    note: str = Field(min_length=1, max_length=240)


def _id(owner, key, kind, ref):
    return _digest(json.dumps([owner, key, kind, ref]))


def _cases(
    q,
    space,
    key,
    *,
    as_of=None,
    preloaded_invoices=None,
    preloaded_history=None,
    preloaded_cases=None,
    preloaded_payees=None,
):
    cases = {}
    owner = space.owner

    def add(kind, ref, explanation, evidence):
        uid = _id(owner, key, kind, ref)
        cases[uid] = dict(case_id=uid, kind=kind, explanation=explanation, evidence=evidence)

    accounts = (
        preloaded_payees.get(key, ())
        if preloaded_payees is not None
        else payees._load(q, owner, key).records
    )
    if as_of:
        accounts = [a for a in accounts if a.submitted_on <= as_of]
    for prev, current in zip(accounts, accounts[1:]):
        status = "pending" if as_of and current.decided_on and current.decided_on > as_of else current.status
        add("account_change", current.proposal_id, "收款备案新增版本，请核实变更授权",
            [prev.proposal_id, current.proposal_id, current.account.masked, status])

    prices = defaultdict(list)
    inv_rows = preloaded_invoices if preloaded_invoices is not None else invoices.rows(q, owner)
    for row in inv_rows:
        face = row["face"]
        if as_of and str(face["issued_on"]) > as_of.isoformat():
            continue
        if (not row["issues"] and face["purpose"] == "purchase" and not face["credit_for"]
                and supplier_key(face["supplier"]) == key and face["sku"]):
            prices[face["sku"]].append(HistoricalPriceRecord(supplier=key, record_id=face["invoice_no"],
                recorded_on=face["issued_on"], sku=face["sku"], unit_price=Money.of(face["unit_price"])))
    sufficient = False
    for group in prices.values():
        group.sort(key=lambda x: x.recorded_on)
        for current in group:
            previous = [p for p in group if p.recorded_on < current.recorded_on]
            if len(previous) < 2:
                continue
            sufficient = True
            findings = detect_price_and_tx_clues(company=space.company, as_of=current.recorded_on,
                historical_prices=previous, candidate_prices=[current]).findings
            for finding in findings:
                add(finding.kind, current.record_id, finding.explanation, list(finding.evidence_refs))

    transactions = defaultdict(list)
    hist_rows = preloaded_history if preloaded_history is not None else invoices.history(q, owner, as_of=as_of)
    for row in hist_rows:
        if as_of and row.paid_on > as_of:
            continue
        if supplier_key(row.supplier) == key and row.invoice_no:
            transactions[invoices.number(row.invoice_no), row.amount.amount].append(row)
    for (no, amount), group in transactions.items():
        for repeated in group[1:]:
            refs = [[r.contract_no, r.request_no] for r in (group[0], repeated)]
            add("duplicate", [no, refs], f"同票同额 ¥{amount:.2f} 多笔申请，请区分分期与重复交易",
                [no, *[" / ".join(r) for r in refs]])

    case_rows = (
        preloaded_cases.get(key, ())
        if preloaded_cases is not None
        else q("SELECT case_id,body FROM sg_supplier_cases WHERE owner=? AND supplier=? ORDER BY version",
               (owner, key)).fetchall()
    )
    for uid, raw in case_rows:
        event = json.loads(raw)
        if as_of and datetime.fromisoformat(event["created"]).astimezone().date() > as_of:
            continue
        # 即使后续补录改变价格基线，也保留当时的处置依据。
        case = cases.setdefault(uid, dict(event["snapshot"]))
        case.setdefault("events", []).append(event)
    for case in cases.values():
        events = case.setdefault("events", [])
        last = events[-1] if events else {}
        case.update(version=last.get("version", 0), status=last.get("status", "open"),
                    responsible=last.get("responsible"), result=last.get("note", ""))
    return cases, sufficient


def profile(space, supplier):
    reconciliation._company(space)
    key = payees._key(supplier)
    with space.db.transaction() as q:
        team._lock(q, space.db, space.owner)
        cases, sufficient = _cases(q, space, key)
        operators = []
        if space.role == "approver":
            operators = [r[0] for r in q("SELECT actor FROM sg_members WHERE owner=? AND active=1 "
                                         "AND role='operator' ORDER BY actor", (space.owner,)).fetchall()]
    count = sum(c["status"] != "closed" for c in cases.values())
    return dict(supplier=supplier, cases=list(cases.values()), operators=operators,
        price_basis="同物料至少两笔早期单价" if sufficient else "依据不足",
        outstanding=count, score=min(100, 10*count) if sufficient else None,
        advisory_only=True, auto_blocks_payment=False)


def _append(q, space, key, case, action, responsible, note):
    snapshot = {k:case[k] for k in ("case_id", "kind", "explanation", "evidence")}
    event = dict(snapshot=snapshot, action=action, actor=space.actor, created=approvals._now(),
                 version=case.get("version", 0)+1, responsible=responsible, note=note,
                 status="closed" if action == "close" else "assigned", case_id=case["case_id"])
    q("INSERT INTO sg_supplier_cases VALUES (?,?,?,?,?)",
      (space.owner, key, event["case_id"], event["version"], json.dumps(event)))
    return event


def dispute(space, body):
    approvals._require(space, "operator")
    key = payees._key(body.supplier)
    with space.db.transaction() as q:
        approvals._begin(q, space)
        contract, _ = obligations._load(q, space.owner, body.contract_no)
        if not contract.version or supplier_key(contract.supplier) != key:
            raise WorkspaceError("未找到本企业对应供应商合同", 404)
        uid = _id(space.owner, key, "dispute", [body.contract_no, body.reference])
        if q("SELECT 1 FROM sg_supplier_cases WHERE owner=? AND supplier=? AND case_id=?",
             (space.owner, key, uid)).fetchone():
            raise WorkspaceError("该合同争议已经登记", 409)
        case = dict(case_id=uid, kind="dispute", explanation=body.reason,
                    evidence=[body.contract_no, body.reference])
        return _append(q, space, key, case, "dispute", space.actor, body.reason)


def handle(space, body):
    approvals._require(space, "approver")
    key = payees._key(body.supplier)
    with space.db.transaction() as q:
        approvals._begin(q, space)
        case = _cases(q, space, key)[0].get(body.case_id)
        if not case:
            raise WorkspaceError("未找到该企业供应商风险", 404)
        if (case["version"] != body.version or (body.action == "reopen") != (case["status"] == "closed")
                or (body.action == "close" and case["responsible"] != body.responsible)):
            raise WorkspaceError("处置版本、状态或负责人不符", 409)
        approvals._member(q, space.owner, body.responsible, "operator")
        return _append(q, space, key, case, body.action, body.responsible, body.note)
