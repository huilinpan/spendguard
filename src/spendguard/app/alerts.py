"""主动风险提醒扫描与站内跟进待办服务（SG-39 · P2）。

硬约束：
1. 扫描到期应付、逾期应收、余额不足/资金缺口、供应商账户异常、单边未达调拨与未闭案供应商风险，创建站内待办。
2. 重复运行按 `dedup_key` 严格去重，活跃待办绝不重复派单；关闭后若风险持续，再次扫描可创建新跟进单或手工重开。
3. 支持认领（claim）、关闭（close，须处理依据）与重开（reopen，须依据），全量不可变事件存储于 `sg_alert_todos`，绝不外发消息。
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import secrets
from typing import Any

from ..contracts.alerts import AlertTodoBook, AlertTodoEvent
from ..contracts.money import Money
from . import calendar as cal_app, cockpit as cockpit_app
from .report_snapshot import consistent_report
from .workspace import WorkspaceError

DDL = (
    """CREATE TABLE IF NOT EXISTS sg_alert_todos (
        owner TEXT NOT NULL REFERENCES sg_accounts(id),
        version INTEGER NOT NULL,
        body TEXT NOT NULL,
        PRIMARY KEY(owner, version))""",
)


def _company(space) -> None:
    if not space.company:
        raise WorkspaceError("风险提醒与待办仅限已登录企业使用", 403)


def _lock(q, space) -> None:
    if space.db.url:
        q("SELECT id FROM sg_accounts WHERE id=? FOR UPDATE", (space.owner,)).fetchone()


def _load_book(q, owner: str) -> AlertTodoBook:
    rows = q(
        "SELECT version,body FROM sg_alert_todos WHERE owner=? ORDER BY version",
        (owner,),
    ).fetchall()
    events = tuple(AlertTodoEvent.model_validate_json(b) for _, b in rows)
    ver = rows[-1][0] if rows else 0
    return AlertTodoBook(version=ver, events=events)


def _collect_candidates(space, as_of: date, horizon_days: int, min_cash_threshold: Decimal) -> list[dict[str, Any]]:
    """在同一企业事务内从驾驶舱与付款日历实时提取需要站内跟进的风险事项。"""
    ov = cockpit_app.get_cockpit_overview(space, as_of=as_of, horizon_days=horizon_days)
    cal = cal_app.build_snapshot(space, as_of=as_of, upcoming_days=horizon_days)
    items: list[dict[str, Any]] = []

    # 1. 到期应付
    for d in ov["drilldown"]["due_payables"]:
        items.append({
            "dedup_key": f"due_payable:{d['item_ref']}",
            "category": "due_payable",
            "severity": "high",
            "title": f"到期应付待安排：{d['item_ref']}",
            "summary": f"{d['label']}（{d['supplier'] or '—'}），未结 ¥{d['amount']}",
            "amount": Money.of(d["amount"]),
            "evidence_ref": f"open_item:{d['item_ref']}",
        })

    # 2. 逾期应收
    for d in ov["drilldown"]["overdue_receivables"]:
        items.append({
            "dedup_key": f"overdue_receivable:{d['item_ref']}",
            "category": "overdue_receivable",
            "severity": "high",
            "title": f"逾期应收待催收：{d['item_ref']}",
            "summary": f"{d['label']}（{d['supplier'] or '—'}），逾期未结 ¥{d['amount']}",
            "amount": Money.of(d["amount"]),
            "evidence_ref": f"receivable:{d['item_ref']}",
        })

    # 3. 预计资金缺口或可用资金低于阈值
    gap = Decimal(ov["projected_cash_gap"])
    avail = Decimal(ov["available_cash_cny"]) if ov["available_cash_cny"] is not None else None
    if gap > Decimal("0.00"):
        items.append({
            "dedup_key": f"low_cash_gap:{as_of.strftime('%Y-%m')}:gap",
            "category": "low_cash_gap",
            "severity": "high",
            "title": f"未来 {horizon_days} 日预计出现资金缺口 ¥{gap:.2f}",
            "summary": f"预计最低结余 ¥{ov['forecast_min_balance']}，首次缺口日 {ov['first_gap_day'] or as_of.isoformat()}",
            "amount": Money.of(gap),
            "evidence_ref": f"cockpit:forecast:{as_of.isoformat()}",
        })
    elif avail is not None and avail < min_cash_threshold:
        items.append({
            "dedup_key": f"low_cash_gap:{as_of.strftime('%Y-%m')}:threshold",
            "category": "low_cash_gap",
            "severity": "medium",
            "title": f"可用资金 ¥{avail:.2f} 低于预警底线 ¥{min_cash_threshold:.2f}",
            "summary": f"截至 {as_of.isoformat()} 折算总资金 ¥{ov['total_cash_cny']}，扣除在途 ¥{ov['in_flight_amount']} 后低于设定阈值。",
            "amount": Money.of(min_cash_threshold - avail),
            "evidence_ref": f"cockpit:cash:{as_of.isoformat()}",
        })

    # 4. 供应商收款账户风险
    for ar in cal.account_risks:
        items.append({
            "dedup_key": f"account_risk:{ar.supplier}:{ar.risk_kind}",
            "category": "account_risk",
            "severity": ar.severity,
            "title": f"收款账户异常：{ar.supplier}（{ar.risk_kind}）",
            "summary": ar.detail,
            "amount": None,
            "evidence_ref": f"payee:{ar.supplier}:{ar.risk_kind}",
        })

    # 5. 单边未达内部调拨
    for tr in ov["in_transit_transfers"]:
        items.append({
            "dedup_key": f"in_transit_transfer:{tr['transfer_id']}",
            "category": "in_transit_transfer",
            "severity": "medium",
            "title": f"单边未达内部调拨：{tr['transfer_id']}",
            "summary": f"{tr['from_account_label']} -> {tr['to_account_label']}（{tr['effective_status_as_of']}）",
            "amount": Money.of(tr["amount"]["amount"], tr["amount"]["currency"]),
            "evidence_ref": f"transfer:{tr['transfer_id']}",
        })

    # 6. 供应商风险档案未闭案事项
    for rc in ov["drilldown"]["risk"]:
        items.append({
            "dedup_key": f"supplier_risk:{rc['item_ref']}",
            "category": "supplier_risk",
            "severity": "medium",
            "title": f"供应商风险待跟进：{rc['label']}",
            "summary": rc["detail"],
            "amount": None,
            "evidence_ref": f"supplier_case:{rc['item_ref']}",
        })
    return items


def list_alerts(space, *, status: str | None = None) -> dict[str, Any]:
    _company(space)
    with space.db.transaction() as q:
        book = _load_book(q, space.owner)
    alerts = book.current_alerts()
    if status:
        alerts = tuple(a for a in alerts if a.status == status)
    return {
        "company": space.company,
        "version": book.version,
        "total": len(alerts),
        "open_count": sum(1 for a in alerts if a.status == "open"),
        "claimed_count": sum(1 for a in alerts if a.status == "claimed"),
        "closed_count": sum(1 for a in alerts if a.status == "closed"),
        "delivery_mode": "in_app_only",
        "external_message_sent": False,
        "alerts": [a.model_dump(mode="json") for a in alerts],
    }


@consistent_report
def scan_alerts(space, body) -> dict[str, Any]:
    """扫描企业风险并幂等创建站内待办（重复运行绝不重复派单，绝不外发消息）。"""
    _company(space)
    day = body.as_of or date.today()
    threshold = Decimal(body.min_cash_threshold)
    candidates = _collect_candidates(space, day, body.horizon_days, threshold)

    created: list[dict[str, Any]] = []
    skipped = 0
    with space.db.transaction() as q:
        _lock(q, space)
        book = _load_book(q, space.owner)
        active_keys = book.active_dedup_keys()
        ver = book.version
        for idx, c in enumerate(candidates, start=1):
            if c["dedup_key"] in active_keys:
                skipped += 1
                continue
            aid = "ALT-" + secrets.token_hex(6)
            ev = AlertTodoEvent(
                alert_id=aid,
                dedup_key=c["dedup_key"],
                category=c["category"],
                severity=c["severity"],
                title=c["title"],
                summary=c["summary"],
                amount=c["amount"],
                as_of=day,
                evidence_ref=c["evidence_ref"],
                status="open",
                action="create",
                actor=body.operator,
                evidence_note=f"扫描截止 {day.isoformat()} 自动生成站内待办（未外发消息）",
                reference=f"{body.reference}-{idx}",
            )
            ver += 1
            added = q(
                "INSERT INTO sg_alert_todos(owner,version,body) VALUES (?,?,?) ON CONFLICT(owner,version) DO NOTHING",
                (space.owner, ver, ev.model_dump_json()),
            )
            if not added.rowcount:
                raise WorkspaceError("风险待办扫描并发冲突，请重试", 409)
            active_keys.add(c["dedup_key"])
            created.append(ev.model_dump(mode="json"))

    return {
        "company": space.company,
        "version": ver,
        "as_of": day.isoformat(),
        "created_count": len(created),
        "skipped_duplicates": skipped,
        "delivery_mode": "in_app_only",
        "external_message_sent": False,
        "created": created,
    }


def act_on_alert(space, body) -> dict[str, Any]:
    """对站内风险待办执行认领（claim）、关闭（close）或重开（reopen），保留不可变审计轨迹。"""
    _company(space)
    with space.db.transaction() as q:
        _lock(q, space)
        book = _load_book(q, space.owner)
        if body.idempotency_key:
            prev = book.by_idem().get(body.idempotency_key)
            if prev is not None:
                if (prev.alert_id == body.alert_id and prev.action == body.action and prev.actor == body.operator
                        and prev.reference == body.reference and prev.evidence_note == body.evidence_note):
                    return {"company": space.company, "version": book.version, "duplicate": True, "event": prev.model_dump(mode="json")}
                raise WorkspaceError("幂等键已绑定其他待办操作", 409)
        if body.version != book.version:
            raise WorkspaceError(f"风险待办版本已更新为 v{book.version}，请刷新后重试", 409)
        by_id = {a.alert_id: a for a in book.current_alerts()}
        target = by_id.get(body.alert_id)
        if target is None:
            raise WorkspaceError("未找到指定的风险待办", 404)

        if body.action == "claim":
            if target.status != "open":
                raise WorkspaceError(f"当前待办状态为 {target.status}，仅 open 状态可认领", 409)
            new_status = "claimed"
            assignee = body.operator
        elif body.action == "close":
            if target.assignee and target.assignee != body.operator:
                raise WorkspaceError("仅认领人可关闭该待办", 403)
            if target.status == "closed":
                raise WorkspaceError("该待办已关闭，无需重复关闭", 409)
            new_status = "closed"
            assignee = target.assignee or body.operator
        elif body.action == "reopen":
            if target.dedup_key in book.active_dedup_keys():
                raise WorkspaceError("已存在同一风险的活跃待办，请处理当前记录", 409)
            if target.status != "closed":
                raise WorkspaceError("仅已关闭的待办可执行重开", 409)
            new_status = "open"
            assignee = None
        else:
            raise WorkspaceError("不支持的待办处理动作", 400)

        try:
            ev = AlertTodoEvent(
                alert_id=target.alert_id,
                dedup_key=target.dedup_key,
                category=target.category,
                severity=target.severity,
                title=target.title,
                summary=target.summary,
                amount=target.amount,
                as_of=target.as_of,
                evidence_ref=target.evidence_ref,
                status=new_status,  # type: ignore[arg-type]
                assignee=assignee,
                action=body.action,
                actor=body.operator,
                evidence_note=body.evidence_note,
                reference=body.reference,
                idempotency_key=body.idempotency_key,
            )
        except ValueError as exc:
            raise WorkspaceError(str(exc), 400) from exc

        next_ver = book.version + 1
        added = q(
            "INSERT INTO sg_alert_todos(owner,version,body) VALUES (?,?,?) ON CONFLICT(owner,version) DO NOTHING",
            (space.owner, next_ver, ev.model_dump_json()),
        )
        if not added.rowcount:
            raise WorkspaceError("待办处理并发冲突，请刷新后重试", 409)
    return {"company": space.company, "version": next_ver, "duplicate": False, "event": ev.model_dump(mode="json")}


__all__ = ["DDL", "act_on_alert", "list_alerts", "scan_alerts"]
