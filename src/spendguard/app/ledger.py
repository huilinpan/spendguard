"""按企业保存全量人民币账本。每次写入生成不可变版本。"""
import csv
import io
import re
from datetime import date
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, StrictBool

from ..contracts import History, Money, PaidRecord
from .workspace import WorkspaceError

DDL = """CREATE TABLE IF NOT EXISTS sg_ledgers (
    owner TEXT NOT NULL REFERENCES sg_accounts(id), version INTEGER NOT NULL, as_of TEXT NOT NULL,
    body TEXT NOT NULL, PRIMARY KEY(owner,version))"""
HEADER = "合同号,申请号,发票号,供应商,日期,状态,金额"
LIMIT = 2000


class Import(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int = Field(ge=0, strict=True)
    as_of: str
    csv_text: str = Field(max_length=1000000)
    complete: StrictBool = False


def day(value):
    try:
        parsed = date.fromisoformat(value)
        if parsed.isoformat() == value:
            return parsed
    except ValueError:
        pass
    raise WorkspaceError("日期请使用 YYYY-MM-DD")


def parse(body):
    cutoff = day(body.as_of)
    if not body.complete or cutoff > date.today():
        raise WorkspaceError("请确认账本完整，截止日不能晚于今天")
    reader = csv.reader(io.StringIO(body.csv_text.lstrip("\ufeff"), newline=""), strict=True)
    records, keys = [], set()
    try:
        if next(reader, None) != HEADER.split(","):
            raise WorkspaceError("表头不匹配，请使用页面提供的 CSV 模板")
        for row in reader:
            if not row:
                continue
            row = [item.strip() for item in row]
            if len(row) != 7 or any(not v or len(v) > 200 or not v.isprintable() for v in row):
                raise ValueError
            contract, request, invoice, supplier, when, status, amount = row
            if (contract, request) in keys:
                raise WorkspaceError(f"第 {reader.line_num} 行合同号和申请号重复，每笔只保留最新状态")
            keys.add((contract, request))
            if len(keys) > LIMIT:
                raise WorkspaceError(f"每版最多 {LIMIT} 笔")
            if not re.fullmatch(r"[0-9]{1,16}(?:\.[0-9]{1,2})?", amount) or Decimal(amount) <= 0:
                raise WorkspaceError(f"第 {reader.line_num} 行金额须为正数，最多两位小数")
            if day(when) > cutoff:
                raise WorkspaceError(f"第 {reader.line_num} 行日期晚于账本截止日")
            records.append(PaidRecord(contract_no=contract, request_no=request, invoice_no=invoice,
                                      supplier=supplier, paid_on=when, amount=Money.of(amount),
                                      status={"已付": "paid", "在途": "in_flight"}[status]))
    except (KeyError, ValueError, csv.Error) as exc:
        raise WorkspaceError(f"第 {reader.line_num} 行格式错误，请检查七列内容及状态（已付或在途）") from exc
    return History(records=tuple(records))


def read(space, version=None, *, as_of: date | None = None):
    if not space.company:
        raise WorkspaceError("请先登录企业账户", 403)
    with space.db.transaction() as q:
        sql = "SELECT version,as_of,body FROM sg_ledgers WHERE owner=?"
        params = [space.owner]
        if version is not None:
            sql += " AND version=?"
            params.append(version)
        if as_of is not None:
            sql += " AND as_of<=?"
            params.append(as_of.isoformat())
        row = q(sql + " ORDER BY version DESC LIMIT 1", tuple(params)).fetchone()
    if row:
        return row[0], row[1], History.model_validate_json(row[2])
    if version is not None:
        raise WorkspaceError("未找到该账本版本", 404)
    return 0, "", History(available=False)


def totals(records):
    return {state: format(sum((r.amount.amount for r in records if r.status == state), Decimal(0)), ".2f")
            for state in ("paid", "in_flight")}


def view(snapshot):
    version, cutoff, hist = snapshot
    return dict(version=version, as_of=cutoff, available=hist.available, **totals(hist.records),
                rows=[[r.contract_no, r.request_no, r.invoice_no, r.supplier, r.paid_on.isoformat(),
                       "已付" if r.status == "paid" else "在途", format(r.amount.amount, ".2f")]
                      for r in hist.records])


def import_csv(space, body, preview=False):
    if not space.company:
        raise WorkspaceError("请先登录企业账户", 403)
    return save(space, body.version, body.as_of, parse(body), preview=preview)


def save(space, version, cutoff, history, *, preview=False, payee_check=None, obligation_check=None, budget_check=None):
    current, old_day, old = read(space)
    if current != version:
        raise WorkspaceError("账本已更新，请刷新账本后重新核对", 409)
    if cutoff < old_day:
        raise WorkspaceError("不能用较早的账本覆盖当前版本")
    rows = {(r.contract_no, r.request_no): r for r in history.records}
    for prev in old.records:
        row = rows.get((prev.contract_no, prev.request_no))
        if not row or (row.invoice_no, row.supplier, row.amount) != (prev.invoice_no, prev.supplier, prev.amount):
            raise WorkspaceError("全量账本不能遗漏已有申请，或更改其发票、供应商和金额")
        if row != prev and not (prev.status == "in_flight" and row.status == "paid"
                                and row.paid_on >= prev.paid_on):
            raise WorkspaceError("已有记录只允许从在途转为已付，日期不能提前")
    if len(rows) != len(history.records) or len(rows) > LIMIT:
        raise WorkspaceError("申请重复或账本笔数超限", 409)
    added = len(history.records) - len(old.records)
    with space.db.transaction() as q:
        from . import approvals, team
        team._lock(q, space.db, space.owner)
        if added:
            from .invoices import guard_purchase
            guard_purchase(q, space.owner, history.records)
        if budget_check is None and added and approvals._policy(q, space.owner):
            raise WorkspaceError("已启用付款审批，CSV 不可新增付款，请通过审批后登记在途", 409)
        if preview:
            settled = sum(r.status != rows[(r.contract_no, r.request_no)].status for r in old.records)
            return dict(view((current, cutoff, history)), preflight={
                "new": added, "unchanged": len(old.records) - settled, "settled": settled,
            })
        if old_day == cutoff and old == history:
            return view((current, cutoff, history))
        if budget_check is not None:
            approvals.authorize_registration(q, space, budget_check[2])
        if payee_check is not None:
            from .payees import check_reservation

            check_reservation(q, space, *payee_check)
        if obligation_check is not None:
            from .obligations import check_reservation as check_obligation_reservation

            check_obligation_reservation(q, space, *obligation_check)
        if budget_check is not None:
            from .budgets import hold_for_ledger

            hold_for_ledger(q, space, *budget_check)
        # 两个读者基于同一版本提交时，仅有一方能创建下一版。
        result = q("INSERT INTO sg_ledgers(owner,version,as_of,body) VALUES(?,?,?,?) "
                   "ON CONFLICT(owner,version) DO NOTHING",
                   (space.owner, current + 1, cutoff, history.model_dump_json()))
        if not result.rowcount:
            raise WorkspaceError("账本已更新，请刷新后重新审核", 409)
    return view((current + 1, cutoff, history))


def snapshot(space, demo, scenario, review_day):
    if demo:
        if scenario == "missing":
            return 0, "", History(available=False)
        records = ()
        if scenario in ("paid", "in_flight"):
            records = (PaidRecord(contract_no="DEMO-C01", request_no="DEMO-OLD", invoice_no="DEMO-I01",
                                  paid_on=review_day, supplier="模拟供应商乙", amount=Money.of("1000"),
                                  status=scenario),)
        return 0, review_day.isoformat(), History(records=records)
    if scenario != "missing":
        raise WorkspaceError("上传单据不能使用模拟账本")
    if space.company:
        return read(space)
    return 0, "", History(available=False)


def summary(ds, hist, version, cutoff, demo, *, effective_total=None):
    base = dict(version=version, as_of=cutoff, demo=demo, available=hist.available)
    if not hist.available:
        return base
    contract = ds.contract
    total_amt = effective_total if effective_total is not None else contract.total_amount.amount
    records = hist.for_contract(contract.contract_no, "CNY", ds.as_of)
    req = ds.payment_request
    left = total_amt - records.committed_amount()
    after = total_amt - records.committed_amount(exclude_request=req.request_no)
    return dict(**base, **totals(records.records), contract=contract.contract_no,
                enough=after >= req.requested_amount.amount > 0,
                total=format(total_amt, ".2f"), remaining=format(left, ".2f"),
                projected=format(after - req.requested_amount.amount, ".2f"),
                requested=format(req.requested_amount.amount, ".2f"), count=len(records.records))


def reserve(space, key):
    version, cutoff, hist = read(space)
    report = space.read_report(key)
    info = report.get("ledger", {})
    if (report["mode"] != "uploaded" or not report["can_pay"] or not info.get("available")
            or info["version"] != version or cutoff != date.today().isoformat()
            or report["as_of"] != cutoff):
        raise WorkspaceError("仅可登记基于今日最新完整账本且无阻断的上传报告，请重新审核", 409)
    sources = report["sources"]

    def value(kind, name):
        text = sources[kind]["fields"][name]["normalized"].strip()
        if not text or len(text) > 200 or not text.isprintable():
            raise WorkspaceError("申请号、发票号或供应商不符合账本格式")
        return text

    row = PaidRecord(contract_no=info["contract"], request_no=value("payment_request", "request_no"),
                     invoice_no=value("invoice", "invoice_no"), supplier=value("contract", "supplier_name"),
                     amount=Money.of(info["requested"]), paid_on=cutoff, status="in_flight")
    if len(info["contract"]) > 200 or not info["contract"].isprintable():
        raise WorkspaceError("合同号不符合账本格式")
    if row.amount.amount <= 0 or Decimal(info["projected"]) < 0:
        raise WorkspaceError("申请金额或剩余额度不允许登记", 409)
    # 旧归档按未备案/未登记时的版本 0 核对，不能绕过后来启用的账户备案、合同义务或企业预算版本。
    payee_review = report.get("payee_review", {})
    payee_version = payee_review.get("version", 0)
    payee_effective = payee_review.get("effective_version") if payee_version else None
    obligation_version = report.get("obligation_review", {}).get("version", 0)
    return save(space, version, cutoff, History(records=(*hist.records, row)),
                payee_check=(row.supplier, payee_version, payee_effective),
                obligation_check=(row.contract_no, obligation_version),
                budget_check=(row, report.get("budget_review", {}), key))
