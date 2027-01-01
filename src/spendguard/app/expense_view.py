"""One visibility predicate for native expense events, history, exports and evidence."""
import csv
from decimal import Decimal
import io
import json

from ..sensitive import csv_label
from . import scopes, team
from .workspace import WorkspaceError


def visible(q, space, claim_no=None, version=None):
    if not space.company or not space.actor:
        raise WorkspaceError("请先登录企业账号",403)
    team.current(q, space)
    _, rights = scopes.current(q, space, "expense_queue")
    where, args = scopes.filter_sql(rights)
    sql = ("SELECT e.claim,e.body FROM sg_expense_events e "
           "LEFT JOIN sg_expense_scope s ON s.owner=e.owner AND s.claim=e.claim "
           "WHERE e.owner=?" + where)
    if claim_no is not None:
        sql += " AND e.claim=?"
        args += (claim_no,)
    if version is not None:
        sql += " AND e.version<=?"
        args += (version,)
    records = {}
    for key,raw in q(sql + " ORDER BY e.claim,e.version", (space.owner,*args)).fetchall():
        records.setdefault(key,[]).append(json.loads(raw))
    return records


def _rows(space, *, query="", claim_no=None, version=None):
    with space.db.transaction() as q:
        return _select(visible(q,space,claim_no,version), query, version)


def _select(records, query, version=None):
    rows = []
    for key, trail in records.items():
        event = trail[-1]
        if version is not None and event["version"] != version:
            continue
        if query.casefold() not in key.casefold():
            continue
        rows.append(dict(event,events=trail))
    return rows


def detail(space, key, version=None):
    rows = _rows(space,claim_no=key,version=version)
    if not rows:
        raise WorkspaceError("未找到费用单据",404)
    return rows[0]


def dashboard(space, query=""):
    return {"claims": _rows(space,query=query)}


def summarize(space, query=""):
    with space.db.transaction() as q:
        body, rights = scopes.current(q,space,"expense_summary")
        rows = _select(visible(q,space), query)
    total = Decimal("0.00")
    unassigned = Decimal("0.00")
    refs = []
    for row in rows:
        value = Decimal(row["amount"])
        total += value
        item = row["claim"]
        if body and not body.known(item.get("department"),item.get("project")):
            unassigned += value
        refs.append(dict(claim_no=row["claim_no"], version=row["version"], amount=row["amount"]))
    result = dict(count=len(rows),total=format(total,".2f"),currency="CNY",references=refs,
                  scope_version=rights.version)
    if rights.enterprise:
        result["unassigned"] = format(unassigned,".2f") if body else None
    return result


def assistant(space, query=""):
    rollup = summarize(space, query)
    return dict(rollup, answer=f"可见报销 {rollup['count']} 笔，申请金额合计 {rollup['total']} 元。",
                formula="每张可见申请仅计最新版本，包含撤回及驳回，非已付金额")


def _safe_cell(text):
    return csv_label(text or "")


def export_csv(space, query=""):
    if not team.allowed(space.role, "expense_export", "GET"):
        raise WorkspaceError("当前岗位无导出权限",403)
    content = io.StringIO(newline="")
    writer = csv.writer(content)
    writer.writerow(("申请号","版本","部门","项目","状态","申请金额 CNY"))
    for row in _rows(space,query=query):
        writer.writerow((_safe_cell(row["claim_no"]), row["version"], _safe_cell(row["claim"]["department"]),
                         _safe_cell(row["claim"].get("project")), row["status"], row["amount"]))
    return content.getvalue()
