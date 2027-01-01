"""SG-25 · 只读交叉核查，按合同和申请对齐，不汇总不同层级的预算占用。"""
from __future__ import annotations

import csv
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal
import io

import json

from ..contracts import History, Money
from .expenses import Registration
from ..contracts.budgets import BudgetBook, BudgetEvent, norm_dim
from ..contracts.money import require_cny
from ..contracts.obligations import ContractObligationBook, ContractVersionDoc
from ..contracts.payees import supplier_key
from ..contracts.settlements import PaymentSettlementBook, PaymentSettlementEvent
from . import ledger
from .workspace import WorkspaceError

ISSUES = {
    "missing_contract": "缺合同台账",
    "inactive_contract": "无有效已确认主合同",
    "contract_conflict": "合同版本冲突",
    "supplier_mismatch": "供应商与合同不符",
    "above_contract": "合同累计金额超限",
    "unassigned": "缺合同归属，转人工",
    "no_ledger": "占用无对应账本行",
    "no_hold": "未见预算占用，核对导入来源",
    "duplicate_hold": "同维度重复预占待核",
    "paid_reserved": "已付仍在预占",
    "amount_mismatch": "占用金额不符",
    "missing_company_hold": "缺适用企业级预算占用",
}


def _snapshot(space, day):
    # 单条 SELECT 保证各版本流使用同一数据库快照，不锁定或修改业务表。
    with space.db.transaction() as q:
        rows = q(
            "SELECT 'ledger',version,as_of,body FROM sg_ledgers WHERE owner=? AND version=("
            "SELECT MAX(version) FROM sg_ledgers WHERE owner=? AND as_of<=?) "
            "UNION ALL SELECT 'budget',version,'',body FROM sg_budgets WHERE owner=? "
            "UNION ALL SELECT 'contract',version,contract_no,body FROM sg_obligations WHERE owner=? "
            "UNION ALL SELECT 'expense',version,claim,body FROM sg_expense_events WHERE owner=? "
            "UNION ALL SELECT 'settlement',version,'',body FROM sg_payment_settlements WHERE owner=? "
            "ORDER BY 2",
            (space.owner, space.owner, day.isoformat(), space.owner, space.owner, space.owner, space.owner),
        ).fetchall()
    expenses = []
    history, version, cutoff = History(available=False), 0, ""
    events, docs, settle_events = [], defaultdict(dict), []
    for kind, number, ref, body in rows:
        if kind == "ledger":
            history, version, cutoff = History.model_validate_json(body), number, ref
        elif kind == "expense":
            data = json.loads(body)
            if data["status"] == "registered" and data["registered_on"] <= day.isoformat():
                expenses.append(Registration("EXP-"+ref, "EXP-"+ref, Money.of(data["amount"]),
                                             date.fromisoformat(data["registered_on"])))
        elif kind == "budget":
            ev = BudgetEvent.model_validate_json(body)
            if ev.occurred_on <= day:
                require_cny(ev.amount.currency)
                events.append(ev)
        elif kind == "settlement":
            settle_events.append(PaymentSettlementEvent.model_validate_json(body))
        else:
            doc = ContractVersionDoc.model_validate_json(body)
            if doc.submitted_on <= day and (not doc.confirmation or doc.confirmation.confirmed_on <= day):
                docs[ref][doc.proposal_id] = doc
    book = BudgetBook(version=events[-1].version if events else 0, events=tuple(events))
    s_book = PaymentSettlementBook(
        version=settle_events[-1].version if settle_events else 0,
        events=tuple(settle_events),
    ).through(day)
    return history, version, cutoff, book, docs, expenses, s_book


def _trails(events):
    """保留被后一次预占覆盖的旧事件。释放后再次预占不算重复。"""
    active, trails, duplicates = set(), defaultdict(list), set()
    for ev in events:
        if ev.action == "allocate":
            continue
        key = (ev.budget_id, ev.contract_no or "", ev.request_no)
        if not ev.contract_no and ev.action != "reserve" and key not in active:
            matches = [k for k in active if k[0] == ev.budget_id and k[2] == ev.request_no]
            if len(matches) == 1:
                key = matches[0]
        trails[key].append(ev.event_id)
        if ev.action == "release":
            active.discard(key)
            duplicates.discard(key)
        else:
            if ev.action == "reserve" and key in active:
                duplicates.add(key)
            active.add(key)
    return trails, duplicates


def _contracts(docs, day):
    result = {}
    for number, versions in docs.items():
        items = tuple(versions.values())
        schedule = ContractObligationBook(contract_no=number, supplier=items[0].supplier,
            version=max(d.version for d in items), documents=items).resolve(day)
        if schedule.effective_total_amount:
            require_cny(schedule.effective_total_amount.currency)
        result[number] = schedule
    return result


def check(space, day: date):
    if not space.company:
        raise WorkspaceError("仅限企业工作区", 403)
    history, version, cutoff, book, docs, expenses, s_book = _snapshot(space, day)
    contracts = _contracts(docs, day)
    lines = book.lines(day)
    trails, duplicates = _trails(book.events)
    previous = defaultdict(set)
    for bid, contract, request in trails:
        previous[(contract, request)].add(bid)
    payments, holds = {}, defaultdict(dict)
    cumulative = defaultdict(Decimal)
    for index, row in enumerate(history.records, 1):
        require_cny(row.amount.currency)
        payments[(row.contract_no, row.request_no)] = (index, row)
        cumulative[row.contract_no] += row.amount.amount
    for expense in expenses:
        payments.setdefault((expense.contract_no, expense.request_no), (None, expense))
    for bid in lines:
        for entry in book.balance(bid, day).active_requests:
            holds[(entry.contract_no or "", entry.request_no)][bid] = entry

    def dimension(bid):
        line = lines[bid]
        return line.scope_kind, norm_dim(line.department), norm_dim(line.project)

    rows = []
    for key in sorted(payments.keys() | holds.keys()):
        contract, request = key
        index, row = payments.get(key, (None, None))
        schedule = contracts.get(contract)
        group = holds.get(key, {})
        counts = Counter(dimension(bid) for bid in group)
        flags = []
        if row and row.status == "expense":
            pass  # 费用登记只有内部申请键，没有采购合同。
        elif not contract:
            flags.append("unassigned")
        elif schedule is None:
            flags.append("missing_contract")
        else:
            if not schedule.has_confirmed_baseline:
                flags.append("inactive_contract")
            if schedule.conflicts:
                flags.append("contract_conflict")
            if row and supplier_key(row.supplier) != supplier_key(schedule.supplier):
                flags.append("supplier_mismatch")
            if schedule.effective_total_amount and cumulative[contract] > schedule.effective_total_amount.amount:
                flags.append("above_contract")
        if not row:
            flags.append("no_ledger")
        if not group:
            flags.append("no_hold")
        if row and group and any(line.scope_kind == "company" and line.covers_day(row.paid_on)
                                and bid not in group for bid, line in lines.items()):
            flags.append("missing_company_hold")
        for bid in sorted(group or previous[key]) or [""]:
            issues = flags.copy()
            entry = group.get(bid)
            event_key = (bid, contract, request)
            if entry and (event_key in duplicates or counts[dimension(bid)] > 1):
                issues.append("duplicate_hold")
            if entry and row:
                if entry.state == "reserved" and row.status == "paid":
                    issues.append("paid_reserved")
                if row.amount != entry.amount:
                    issues.append("amount_mismatch")
            # 差额只在单个预算维度内计算，不累计层级间差额。
            money = row.amount.amount if row else Decimal(0)
            held = entry.amount.amount if entry else Decimal(0)
            settled_amt = Decimal("0.00")
            rem_in_flight = Decimal("0.00")
            if row and row.status in ("paid", "in_flight"):
                br = s_book.request_breakdown(row)
                settled_amt = Decimal(br["settled_paid"])
                rem_in_flight = Decimal(br["remaining_in_flight"])
            rows.append(dict(contract_no=contract, request_no=request, budget_id=bid, ledger_row=index,
                contract_version=schedule.book_version if schedule else None,
                status=row.status if row else "", amount=format(money, ".2f"),
                settled_paid=format(settled_amt, ".2f"), remaining_in_flight=format(rem_in_flight, ".2f"),
                state=entry.state if entry else ("released" if bid else ""),
                held=format(held, ".2f"), delta=format(money-held, ".2f"),
                event_ids=trails.get(event_key, []), issues=issues))
    settled_paid_sum = Decimal("0.00")
    rem_in_flight_sum = Decimal("0.00")
    for rec in history.records:
        br = s_book.request_breakdown(rec)
        settled_paid_sum += Decimal(br["settled_paid"])
        rem_in_flight_sum += Decimal(br["remaining_in_flight"])
    return dict(as_of=day.isoformat(), ledger_version=version, ledger_as_of=cutoff, budget_version=book.version,
                settlement_version=s_book.version,
                settled_paid=format(settled_paid_sum, ".2f"),
                remaining_in_flight=format(rem_in_flight_sum, ".2f"),
                **ledger.totals(history.records), rows=rows, issue_labels=ISSUES,
                review_rows=sum(bool(r["issues"]) for r in rows))


def _safe(value):
    from ..sensitive import csv_label
    return csv_label(value)


def to_csv(data):
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(["截止日", "合同号", "合同版本", "申请号", "预算编号", "账本版本", "账本行",
                     "付款状态", "账本金额", "预算状态", "预算占用", "单维差额", "预算版本", "事件编号", "待核事项"])
    for r in data["rows"]:
        writer.writerow([data["as_of"], _safe(r["contract_no"]), r["contract_version"], _safe(r["request_no"]),
            _safe(r["budget_id"]), data["ledger_version"], r["ledger_row"],
            {"paid": "已付", "in_flight": "在途", "expense": "报销应付"}.get(r["status"], ""), r["amount"],
            {"reserved": "预占", "committed": "承诺", "released": "释放"}.get(r["state"], ""),
            r["held"], r["delta"],
            data["budget_version"], " / ".join(r["event_ids"]), " / ".join(ISSUES[k] for k in r["issues"])])
    return "\ufeff" + output.getvalue()
