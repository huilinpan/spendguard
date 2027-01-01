"""企业资金期初余额、计划收支事件与七日资金预测服务（SG-12 · V2.2）。

硬约束：
1. 严格按企业 owner 隔离，访客返回 403。
2. 仅追加写入 `sg_cashflow`，预测接口完全只读（mutates_real_ledger=False）。
3. 联动 SG-07 付款日历暂缓申请、SG-08/09/10 往来流水/候选/核销与 SG-11 应收余额。
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from ..contracts.cashflow import CashflowBook, OpeningBalanceSnapshot, PlannedCashEvent
from ..contracts.money import Money, q2
from ..match.cashflow import build_cashflow_forecast
from . import calendar as cal_app, reconciliation as recon_app
from ..contracts.money import exact_amount
from .workspace import WorkspaceError

DDL = (
    """CREATE TABLE IF NOT EXISTS sg_cashflow (
        owner TEXT NOT NULL REFERENCES sg_accounts(id),
        version INTEGER NOT NULL,
        kind TEXT NOT NULL,
        body TEXT NOT NULL,
        PRIMARY KEY(owner, version))""",
)


def _company(space) -> None:
    if not space.company:
        raise WorkspaceError("七日资金预测与资金事件仅限已登录企业", 403)


def _lock(q, space) -> None:
    if space.db.url:
        q("SELECT id FROM sg_accounts WHERE id=? FOR UPDATE", (space.owner,)).fetchone()


def _parse_signed_decimal(raw: str, label: str) -> Decimal:
    try:
        val = exact_amount(Decimal(raw.strip()))
    except (InvalidOperation, ValueError) as exc:
        raise WorkspaceError(f"{label}金额须为有效金额且最多两位小数") from exc
    return val


def _parse_pos_money(raw: str, currency: str, label: str) -> Money:
    val = _parse_signed_decimal(raw, label)
    if val <= 0:
        raise WorkspaceError(f"{label}金额须为正数")
    return Money(amount=val, currency=currency)  # type: ignore[arg-type]


def _load_book(q, owner: str) -> CashflowBook:
    rows = q(
        "SELECT version,kind,body FROM sg_cashflow WHERE owner=? ORDER BY version",
        (owner,),
    ).fetchall()
    openings: list[OpeningBalanceSnapshot] = []
    events: list[PlannedCashEvent] = []
    for _, kind, body in rows:
        if kind == "opening":
            openings.append(OpeningBalanceSnapshot.model_validate_json(body))
        elif kind == "event":
            events.append(PlannedCashEvent.model_validate_json(body))
    return CashflowBook(
        version=rows[-1][0] if rows else 0,
        opening_balances=tuple(openings),
        planned_events=tuple(events),
    )


def read_book(space) -> CashflowBook:
    _company(space)
    with space.db.transaction() as q:
        return _load_book(q, space.owner)


def _view_events(book: CashflowBook, *, duplicate: bool = False, last_record: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "version": book.version,
        "duplicate": duplicate,
        "last_record": last_record,
        "opening_balances": [b.model_dump(mode="json") for b in book.opening_balances],
        "planned_events": [e.model_dump(mode="json") for e in book.planned_events],
    }


def list_events(space) -> dict[str, Any]:
    _company(space)
    return _view_events(read_book(space))


def set_opening_balance(space, body) -> dict[str, Any]:
    _company(space)
    from .treasury import check_currencies
    amt = _parse_signed_decimal(body.balance_amount, "期初余额")
    with space.db.transaction() as q:
        _lock(q, space)
        book = _load_book(q, space.owner)
        check_currencies(q, space.owner, [(body.account_label, body.currency)])
        if body.idempotency_key:
            prev = book.opening_by_idem().get(body.idempotency_key)
            if prev is not None:
                if prev.account_label == body.account_label and prev.as_of == body.as_of and prev.balance_amount == amt and prev.balance_timing == body.balance_timing and prev.currency == body.currency:
                    return _view_events(book, duplicate=True, last_record=prev.model_dump(mode="json"))
                raise WorkspaceError("幂等键已绑定其他期初余额登记，禁止复用", 409)
        if book.version != body.version:
            raise WorkspaceError("资金台账版本已更新，请刷新后重试", 409)
        if body.reference in book.used_references():
            raise WorkspaceError("凭据号已存在，请填写唯一凭据号", 409)

        rec = OpeningBalanceSnapshot(
            account_label=body.account_label,
            as_of=body.as_of,
            balance_amount=amt,
            currency=body.currency,
            balance_timing=body.balance_timing,
            operator=body.operator,
            reference=body.reference,
            note=body.note,
            idempotency_key=body.idempotency_key,
        )
        next_ver = book.version + 1
        added = q(
            "INSERT INTO sg_cashflow(owner,version,kind,body) VALUES (?,?,?,?) ON CONFLICT(owner,version) DO NOTHING",
            (space.owner, next_ver, "opening", rec.model_dump_json()),
        )
        if not added.rowcount:
            raise WorkspaceError("资金台账并发冲突，请刷新后重试", 409)
        updated = _load_book(q, space.owner)
        return _view_events(updated, duplicate=False, last_record=rec.model_dump(mode="json"))


def add_planned_event(space, body) -> dict[str, Any]:
    _company(space)
    money = _parse_pos_money(body.amount, body.currency, "资金计划事件")
    with space.db.transaction() as q:
        _lock(q, space)
        book = _load_book(q, space.owner)
        from .treasury import check_currencies
        check_currencies(q, space.owner, [(body.account_label, body.currency)])
        if body.idempotency_key:
            prev = book.event_by_idem().get(body.idempotency_key)
            if prev is not None:
                if prev.title == body.title and prev.scheduled_on == body.scheduled_on and prev.amount == money and prev.account_label == body.account_label and prev.direction == body.direction:
                    return _view_events(book, duplicate=True, last_record=prev.model_dump(mode="json"))
                raise WorkspaceError("幂等键已绑定其他资金计划事件，禁止复用", 409)
        if book.version != body.version:
            raise WorkspaceError("资金台账版本已更新，请刷新后重试", 409)
        if body.reference in book.used_references():
            raise WorkspaceError("凭据号已存在，请填写唯一凭据号", 409)

        rec = PlannedCashEvent(
            category=body.category,
            direction=body.direction,
            title=body.title,
            counterparty=body.counterparty,
            amount=money,
            scheduled_on=body.scheduled_on,
            certainty=body.certainty,
            account_label=getattr(body, "account_label", None),
            operator=body.operator,
            reference=body.reference,
            note=body.note,
            idempotency_key=body.idempotency_key,
        )
        next_ver = book.version + 1
        added = q(
            "INSERT INTO sg_cashflow(owner,version,kind,body) VALUES (?,?,?,?) ON CONFLICT(owner,version) DO NOTHING",
            (space.owner, next_ver, "event", rec.model_dump_json()),
        )
        if not added.rowcount:
            raise WorkspaceError("资金台账并发冲突，请刷新后重试", 409)
        updated = _load_book(q, space.owner)
        return _view_events(updated, duplicate=False, last_record=rec.model_dump(mode="json"))


def get_forecast_view(
    space,
    *,
    as_of: date | None = None,
    horizon_days: int = 7,
    ar_collection_on: date | None = None,
    partial_ar_amount: str | None = None,
) -> dict[str, Any]:
    """只读计算七日（或指定窗口）现金流预测及未确认匹配双情景。"""
    _company(space)
    if not 1 <= horizon_days <= 90:
        raise WorkspaceError("预测窗口天数须在 1 至 90 之间", 400)
    day = as_of or date.today()
    parsed_partial: Decimal | None = None
    if partial_ar_amount is not None and partial_ar_amount != "":
        parsed_partial = _parse_signed_decimal(partial_ar_amount, "部分回款情景")
        if parsed_partial < 0:
            raise WorkspaceError("部分回款情景金额不能为负", 400)

    with space.db.transaction() as q:
        cash_book = _load_book(q, space.owner)
        open_book = recon_app._load_open_items(q, space.owner)
        bank_book = recon_app._load_bank_entries(q, space.owner)
        alloc_book = recon_app._load_allocations(q, space.owner)
        dec_book = recon_app._load_decisions(q, space.owner)

    # 读取当前企业的暂缓申请（仅用于显式排除与明细追溯，绝不计入流出）
    cal_snap = cal_app.build_snapshot(space, as_of=day, upcoming_days=horizon_days)
    snap = build_cashflow_forecast(
        cash_book,
        open_book,
        bank_book,
        alloc_book,
        dec_book,
        start_date=day,
        horizon_days=horizon_days,
        ar_collection_on=ar_collection_on,
        partial_ar_amount=parsed_partial,
        held_requests=cal_snap.held_requests,
    )
    return snap.model_dump(mode="json")


__all__ = ["DDL", "add_planned_event", "get_forecast_view", "list_events", "read_book", "set_opening_balance"]
