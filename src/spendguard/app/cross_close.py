"""SG-61：跨模块月结差异核对、责任人处置、关账准备与正式关账服务。

硬约束：
1. 严格按企业 owner 隔离；所有写入走不可变追加表 sg_close_discrepancies(owner, version, body)。
2. 关账准备（prepare，出纳/solo）与正式关账（formal_close，审批人/solo）严格分离；
   存在任何未解释阻断差异时，formal_close 硬拦截返回 409，阻止进入核算验收。
3. 支持幂等键防重、乐观版本控制与 PostgreSQL 行锁并发安全，绝不修改既有工作底稿旧版本。
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation
import json
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from ..contracts.cross_close import CrossCloseBook, CrossCloseEvent
from ..contracts.history import History
from ..match.calendar import build_payment_calendar
from ..match.closing import parse_period_bounds
from ..match.cross_close import build_cross_module_close_check
from . import (
    budgets as budget_app,
    cashflow as cf_app,
    fx as fx_app,
    obligations as ob_app,
    payees as payee_app,
    receivables as ar_app,
    reconciliation as recon_app,
    settlements as set_app,
    treasury as tr_app,
    workpaper as wp_app,
)
from .report_snapshot import consistent_report
from .workspace import WorkspaceError

DDL = (
    """CREATE TABLE IF NOT EXISTS sg_close_discrepancies (
        owner TEXT NOT NULL REFERENCES sg_accounts(id),
        version INTEGER NOT NULL,
        body TEXT NOT NULL,
        PRIMARY KEY(owner, version))""",
)

PeriodStr = Annotated[str, Field(pattern=r"^\d{4}-\d{2}$")]
RefStr = Annotated[str, Field(min_length=1, max_length=80)]


class CloseDiscrepancyActionRequest(BaseModel):
    """指派差异责任人、登记修正/解释依据或重新打开差异项。"""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    version: int = Field(ge=0, strict=True)
    period: PeriodStr
    as_of: date | None = None
    action: Literal["assign", "explain", "resolve", "reopen"]
    discrepancy_id: str = Field(min_length=1, max_length=128)
    owner_person: str | None = Field(default=None, min_length=1, max_length=80)
    correction_ref: str | None = Field(default=None, min_length=1, max_length=80)
    note: str = Field(default="", max_length=400)
    operator: str = Field(default="approver", min_length=1, max_length=64)
    reference: RefStr
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


class CloseStageRequest(BaseModel):
    """关账准备（prepare）或正式关账（formal_close）提交请求。"""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    version: int = Field(ge=0, strict=True)
    period: PeriodStr
    as_of: date | None = None
    workpaper_version: int | None = Field(default=None, ge=1, strict=True)
    operator: str = Field(default="cashier", min_length=1, max_length=64)
    reference: RefStr
    note: str = Field(default="", max_length=400)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


def _company(space) -> None:
    if not space.company:
        raise WorkspaceError("跨模块收支与月结核对仅限已登录企业", 403)


def _lock(q, space) -> None:
    if space.db.url:
        q("SELECT id FROM sg_accounts WHERE id=? FOR UPDATE", (space.owner,)).fetchone()


def _load_book(q, owner: str) -> CrossCloseBook:
    rows = q(
        "SELECT version,body FROM sg_close_discrepancies WHERE owner=? ORDER BY version",
        (owner,),
    ).fetchall()
    events = tuple(CrossCloseEvent.model_validate_json(b) for _, b in rows)
    ver = rows[-1][0] if rows else 0
    return CrossCloseBook(version=ver, events=events)


def _ledger_as_of(q, owner: str, cutoff: date) -> tuple[int, History]:
    rows = q("SELECT version,as_of,body FROM sg_ledgers WHERE owner=? ORDER BY version", (owner,)).fetchall()
    chosen: tuple[int, str] | None = None
    for ver, row_day, body in rows:
        if date.fromisoformat(row_day) <= cutoff:
            chosen = (ver, body)
    if chosen is None:
        return 0, History(available=False)
    return chosen[0], History.model_validate_json(chosen[1])


def _compute_snapshot(
    q,
    space,
    *,
    period: str,
    as_of: date,
    horizon_days: int = 7,
    ar_collection_on: date | None = None,
    partial_ar_amount: Decimal | None = None,
):
    try:
        p_start, p_end = parse_period_bounds(period)
    except ValueError as exc:
        raise WorkspaceError(str(exc), 400) from exc
    cutoff = min(as_of, p_end)
    if cutoff < p_start:
        raise WorkspaceError("截止日早于所选会计期间", 400)

    a_book = tr_app._load_accounts(q, space.owner)
    t_book = tr_app._load_transfers(q, space.owner)
    c_book = cf_app._load_book(q, space.owner)
    o_book = recon_app._load_open_items(q, space.owner)
    b_book = recon_app._load_bank_entries(q, space.owner)
    al_book = recon_app._load_allocations(q, space.owner)
    d_book = recon_app._load_decisions(q, space.owner)
    ar_book = ar_app._load_book(q, space.owner)
    fx_book = fx_app._load_rates(q, space.owner)
    budget_book = budget_app._load(q, space.owner)
    lver, lhist = _ledger_as_of(q, space.owner, cutoff)
    set_book = set_app._load(q, space.owner)
    wps = wp_app._load_versions(q, space.owner, period)
    cross_book = _load_book(q, space.owner)
    contracts = [
        row[0]
        for row in q(
            "SELECT DISTINCT contract_no FROM sg_obligations WHERE owner=? ORDER BY contract_no",
            (space.owner,),
        ).fetchall()
    ]
    ob_books = tuple(ob_app._load(q, space.owner, cno)[0] for cno in contracts)
    suppliers = [
        row[0]
        for row in q(
            "SELECT DISTINCT supplier FROM sg_payees WHERE owner=? ORDER BY supplier",
            (space.owner,),
        ).fetchall()
    ]
    p_books = tuple(payee_app._load(q, space.owner, sup) for sup in suppliers)
    reps: list[dict[str, Any]] = []
    for key, body in q(
        "SELECT id,body FROM sg_reports WHERE account=? AND mode='uploaded' ORDER BY created ASC",
        (space.owner,),
    ).fetchall():
        try:
            data = json.loads(body)
        except Exception:  # noqa: BLE001
            continue
        data["report_id"] = key
        reps.append(data)
    cal_snap = build_payment_calendar(
        as_of=cutoff,
        upcoming_days=14,
        ledger_history=lhist if lhist.available else History(available=False),
        obligation_books=ob_books,
        payee_books=p_books,
        budget_book=budget_book if budget_book.version > 0 else None,
        reports=reps,
    )

    return build_cross_module_close_check(
        company=space.company,
        period=period,
        as_of=as_of,
        account_book=a_book,
        transfer_book=t_book,
        cash_book=c_book,
        open_book=o_book,
        bank_book=b_book,
        alloc_book=al_book,
        dec_book=d_book,
        ar_book=ar_book,
        fx_book=fx_book,
        budget_book=budget_book,
        ledger_history=lhist,
        ledger_version=lver,
        settlement_book=set_book,
        workpapers=wps,
        cross_book=cross_book,
        held_requests=cal_snap.held_requests,
        horizon_days=horizon_days,
        ar_collection_on=ar_collection_on,
        partial_ar_amount=partial_ar_amount,
    )


@consistent_report
def get_cross_check(
    space,
    *,
    period: str,
    as_of: date | None = None,
    horizon_days: int = 7,
    ar_collection_on: date | None = None,
    partial_ar_amount: str | None = None,
) -> dict[str, Any]:
    """只读按截止日回放跨模块差异清单、四情景逐日现金流与可追溯轨迹。"""
    _company(space)
    if not 1 <= horizon_days <= 90:
        raise WorkspaceError("预测窗口天数须在 1 至 90 之间", 400)
    try:
        _, p_end = parse_period_bounds(period)
    except ValueError as exc:
        raise WorkspaceError(str(exc), 400) from exc
    part_amt: Decimal | None = None
    if partial_ar_amount is not None:
        try:
            part_amt = Decimal(partial_ar_amount)
        except InvalidOperation as exc:
            raise WorkspaceError("部分回款金额格式无效", 400) from exc
        if part_amt < 0:
            raise WorkspaceError("部分回款金额不能为负数", 400)

    day = as_of or p_end
    with space.db.transaction() as q:
        snap = _compute_snapshot(
            q,
            space,
            period=period,
            as_of=day,
            horizon_days=horizon_days,
            ar_collection_on=ar_collection_on,
            partial_ar_amount=part_amt,
        )
    return snap.model_dump(mode="json")


def record_discrepancy_action(space, body: CloseDiscrepancyActionRequest) -> dict[str, Any]:
    """登记跨模块差异责任人指派、解释/修正记录或重开（审批人/solo，不可变追加）。"""
    _company(space)
    if space.role not in ("approver", "solo"):
        raise WorkspaceError("仅审批人可处置跨模块月结差异", 403)
    try:
        _, p_end = parse_period_bounds(body.period)
    except ValueError as exc:
        raise WorkspaceError(str(exc), 400) from exc
    day = body.as_of or p_end
    cutoff = min(day, p_end)

    with space.db.transaction() as q:
        _lock(q, space)
        book = _load_book(q, space.owner)
        if body.idempotency_key:
            prev = next((e for e in book.events if e.idempotency_key == body.idempotency_key), None)
            if prev is not None:
                if (
                    prev.action == body.action
                    and prev.period == body.period
                    and prev.discrepancy_id == body.discrepancy_id
                    and prev.reference == body.reference
                    and prev.correction_ref == body.correction_ref
                ):
                    snap = _compute_snapshot(q, space, period=body.period, as_of=day)
                    return {"duplicate": True, "event": prev.model_dump(mode="json"), "snapshot": snap.model_dump(mode="json")}
                raise WorkspaceError("幂等键已绑定其他差异处置操作", 409)
        if book.version != body.version:
            raise WorkspaceError("跨模块月结台账版本已更新，请刷新后重试", 409)
        if any(e.period == body.period and e.reference == body.reference for e in book.events):
            raise WorkspaceError("该期间已存在相同处置凭据号，请填写唯一凭据号", 409)

        pre_snap = _compute_snapshot(q, space, period=body.period, as_of=day)
        known_ids = {d.discrepancy_id for d in pre_snap.discrepancies}
        if body.discrepancy_id not in known_ids:
            raise WorkspaceError(f"截至 {cutoff.isoformat()} 未发现差异项 {body.discrepancy_id}", 404)

        try:
            event = CrossCloseEvent(
                version=book.version + 1,
                action=body.action,
                period=body.period,
                as_of=cutoff,
                discrepancy_id=body.discrepancy_id,
                owner_person=body.owner_person,
                correction_ref=body.correction_ref,
                note=body.note,
                operator=space.actor or body.operator,
                reference=body.reference,
                idempotency_key=body.idempotency_key,
                source_versions=pre_snap.source_versions,
            )
        except ValueError as exc:
            raise WorkspaceError(f"差异处置参数无效：{exc}", 400) from exc

        added = q(
            "INSERT INTO sg_close_discrepancies(owner,version,body) VALUES (?,?,?) ON CONFLICT(owner,version) DO NOTHING",
            (space.owner, event.version, event.model_dump_json()),
        )
        if not added.rowcount:
            raise WorkspaceError("跨模块月结台账并发冲突，请刷新后重试", 409)
        post_snap = _compute_snapshot(q, space, period=body.period, as_of=day)
    return {"duplicate": False, "event": event.model_dump(mode="json"), "snapshot": post_snap.model_dump(mode="json")}


def prepare_close(space, body: CloseStageRequest) -> dict[str, Any]:
    """登记关账准备快照（出纳/solo）：允许在仍有待解差异时生成准备记录，但绝不等同正式关账。"""
    _company(space)
    if space.role not in ("cashier", "solo"):
        raise WorkspaceError("仅出纳可登记关账准备记录", 403)
    try:
        _, p_end = parse_period_bounds(body.period)
    except ValueError as exc:
        raise WorkspaceError(str(exc), 400) from exc
    day = body.as_of or p_end
    cutoff = min(day, p_end)

    with space.db.transaction() as q:
        _lock(q, space)
        book = _load_book(q, space.owner)
        if body.idempotency_key:
            prev = next((e for e in book.events if e.idempotency_key == body.idempotency_key), None)
            if prev is not None:
                if (
                    prev.action == "prepare"
                    and prev.period == body.period
                    and prev.as_of == cutoff
                    and prev.reference == body.reference
                ):
                    snap = _compute_snapshot(q, space, period=body.period, as_of=day)
                    return {"duplicate": True, "stage": "prepare", "event": prev.model_dump(mode="json"), "snapshot": snap.model_dump(mode="json")}
                raise WorkspaceError("幂等键已绑定其他关账准备记录", 409)
        if book.version != body.version:
            raise WorkspaceError("跨模块月结台账版本已更新，请刷新后重试", 409)
        if any(e.period == body.period and e.reference == body.reference for e in book.events):
            raise WorkspaceError("该期间已存在相同关账准备凭据号", 409)

        wps = wp_app._load_versions(q, space.owner, body.period)
        if body.workpaper_version is not None and not any(w.meta.version == body.workpaper_version for w in wps):
            raise WorkspaceError(f"期间 {body.period} 不存在第 {body.workpaper_version} 版月结底稿", 404)

        snap = _compute_snapshot(q, space, period=body.period, as_of=day)
        event = CrossCloseEvent(
            version=book.version + 1,
            action="prepare",
            period=body.period,
            as_of=cutoff,
            workpaper_version=body.workpaper_version or (wps[-1].meta.version if wps else 0),
            unexplained_blocking_count=snap.unexplained_blocking_count,
            source_versions=snap.source_versions,
            snapshot_digest=snap.snapshot_digest,
            operator=space.actor or body.operator,
            reference=body.reference,
            note=body.note or "关账准备快照（仅记录核对进度，未正式关账）",
            idempotency_key=body.idempotency_key,
        )
        added = q(
            "INSERT INTO sg_close_discrepancies(owner,version,body) VALUES (?,?,?) ON CONFLICT(owner,version) DO NOTHING",
            (space.owner, event.version, event.model_dump_json()),
        )
        if not added.rowcount:
            raise WorkspaceError("关账准备并发冲突，请刷新后重试", 409)
        post_snap = _compute_snapshot(q, space, period=body.period, as_of=day)
    return {"duplicate": False, "stage": "prepare", "event": event.model_dump(mode="json"), "snapshot": post_snap.model_dump(mode="json")}


def formal_close(space, body: CloseStageRequest) -> dict[str, Any]:
    """执行正式关账准入确认（审批人/solo）：存在任何未解释阻断差异时强制 409 拦截，阻止进入核算验收。"""
    _company(space)
    if space.role not in ("approver", "solo"):
        raise WorkspaceError("仅审批人可执行正式关账准入确认", 403)
    try:
        _, p_end = parse_period_bounds(body.period)
    except ValueError as exc:
        raise WorkspaceError(str(exc), 400) from exc
    day = body.as_of or p_end
    cutoff = min(day, p_end)

    with space.db.transaction() as q:
        _lock(q, space)
        book = _load_book(q, space.owner)
        if body.idempotency_key:
            prev = next((e for e in book.events if e.idempotency_key == body.idempotency_key), None)
            if prev is not None:
                if (
                    prev.action == "formal_close"
                    and prev.period == body.period
                    and prev.as_of == cutoff
                    and prev.reference == body.reference
                ):
                    snap = _compute_snapshot(q, space, period=body.period, as_of=day)
                    return {"duplicate": True, "stage": "formal_close", "event": prev.model_dump(mode="json"), "snapshot": snap.model_dump(mode="json")}
                raise WorkspaceError("幂等键已绑定其他正式关账记录", 409)
        if book.version != body.version:
            raise WorkspaceError("跨模块月结台账版本已更新，请刷新后重试", 409)
        if any(e.period == body.period and e.reference == body.reference for e in book.events):
            raise WorkspaceError("该期间已存在相同正式关账凭据号", 409)

        wps = wp_app._load_versions(q, space.owner, body.period)
        if body.workpaper_version is not None and not any(w.meta.version == body.workpaper_version for w in wps):
            raise WorkspaceError(f"期间 {body.period} 不存在第 {body.workpaper_version} 版月结底稿", 404)

        snap = _compute_snapshot(q, space, period=body.period, as_of=day)
        if snap.unexplained_blocking_count > 0:
            raise WorkspaceError(
                f"存在 {snap.unexplained_blocking_count} 项无法解释的阻断差异，阻止正式关账及进入核算验收："
                + "；".join(snap.blocking_reasons[:3]),
                409,
            )

        event = CrossCloseEvent(
            version=book.version + 1,
            action="formal_close",
            period=body.period,
            as_of=cutoff,
            workpaper_version=body.workpaper_version or (wps[-1].meta.version if wps else 0),
            unexplained_blocking_count=0,
            source_versions=snap.source_versions,
            snapshot_digest=snap.snapshot_digest,
            operator=space.actor or body.operator,
            reference=body.reference,
            note=body.note or "全部阻断差异已核销或附修正依据，通过正式关账准入",
            idempotency_key=body.idempotency_key,
        )
        added = q(
            "INSERT INTO sg_close_discrepancies(owner,version,body) VALUES (?,?,?) ON CONFLICT(owner,version) DO NOTHING",
            (space.owner, event.version, event.model_dump_json()),
        )
        if not added.rowcount:
            raise WorkspaceError("正式关账并发冲突，请刷新后重试", 409)
        post_snap = _compute_snapshot(q, space, period=body.period, as_of=day)
    return {"duplicate": False, "stage": "formal_close", "event": event.model_dump(mode="json"), "snapshot": post_snap.model_dump(mode="json")}


__all__ = [
    "CloseDiscrepancyActionRequest",
    "CloseStageRequest",
    "DDL",
    "formal_close",
    "get_cross_check",
    "prepare_close",
    "record_discrepancy_action",
]
