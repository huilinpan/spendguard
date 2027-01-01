"""企业只读月末结账检查与凭证草稿服务（SG-17 · V4）。"""
from __future__ import annotations

from datetime import date
from typing import Any

from ..match.closing import build_month_end_close, parse_period_bounds
from . import calendar as cal_app, receivables as ar_app, reconciliation as recon_app
from .report_snapshot import consistent_report
from .workspace import WorkspaceError


def _company(space) -> None:
    if not space.company:
        raise WorkspaceError("月末结账检查与凭证草稿仅限已登录企业", 403)


@consistent_report
def get_month_end_view(space, *, period: str | None = None, as_of: date | None = None) -> dict[str, Any]:
    """只读汇总指定会计期间（YYYY-MM）的未达账项、结转清单、凭证草稿与经营扩展边界。"""
    _company(space)
    day = as_of or date.today()
    target_period = period or day.strftime("%Y-%m")
    try:
        _, p_end = parse_period_bounds(target_period)
    except ValueError as exc:
        raise WorkspaceError(str(exc), 400) from exc

    with space.db.transaction() as q:
        open_book = recon_app._load_open_items(q, space.owner)
        from .treasury import _load_transfers
        transfers = _load_transfers(q, space.owner).through(min(day, p_end))
        bank_book = transfers.external_entries(recon_app._load_bank_entries(q, space.owner))
        alloc_book = recon_app._load_allocations(q, space.owner)
        dec_book = recon_app._load_decisions(q, space.owner)
        ar_book = ar_app._load_book(q, space.owner)

    cal_snap = cal_app.build_snapshot(space, as_of=min(day, p_end), upcoming_days=14)
    snap = build_month_end_close(
        company=space.company,
        period=target_period,
        as_of=day,
        open_book=open_book,
        bank_book=bank_book,
        alloc_book=alloc_book,
        dec_book=dec_book,
        ar_book=ar_book,
        held_requests=cal_snap.held_requests,
    )
    return snap.model_dump(mode="json")


__all__ = ["get_month_end_view"]
