"""企业付款日历与待补事项聚合服务（SG-07 · V2.0）。"""
from __future__ import annotations

from datetime import date
import json
from typing import Any

from ..contracts import History
from ..contracts.obligations import ContractObligationBook
from ..contracts.payees import PayeeBook
from ..match.calendar import build_payment_calendar
from . import budgets as enterprise_budgets, ledger, obligations as enterprise_obligations, payees as enterprise_payees
from .workspace import WorkspaceError


def _company(space) -> None:
    if not space.company:
        raise WorkspaceError("付款日历与待补事项仅限已登录企业", 403)


def _all_obligation_books(space) -> tuple[ContractObligationBook, ...]:
    with space.db.transaction() as q:
        contracts = [
            row[0]
            for row in q(
                "SELECT DISTINCT contract_no FROM sg_obligations WHERE owner=? ORDER BY contract_no",
                (space.owner,),
            ).fetchall()
        ]
    return tuple(enterprise_obligations.read(space, cno) for cno in contracts)


def _all_payee_books(space) -> tuple[PayeeBook, ...]:
    with space.db.transaction() as q:
        suppliers = [
            row[0]
            for row in q(
                "SELECT DISTINCT supplier FROM sg_payees WHERE owner=? ORDER BY supplier",
                (space.owner,),
            ).fetchall()
        ]
    return tuple(enterprise_payees.read(space, sup) for sup in suppliers)


def _uploaded_reports(space) -> list[dict[str, Any]]:
    with space.db.transaction() as q:
        rows = q(
            "SELECT id,body FROM sg_reports WHERE account=? AND mode='uploaded' ORDER BY created ASC",
            (space.owner,),
        ).fetchall()
    out: list[dict[str, Any]] = []
    for key, body in rows:
        try:
            data = json.loads(body)
        except Exception:  # noqa: BLE001
            continue
        data["report_id"] = key
        out.append(data)
    return out


def build_snapshot(space, *, as_of: date | None = None, upcoming_days: int = 14):
    _company(space)
    if not 1 <= upcoming_days <= 365:
        raise WorkspaceError("即将到期窗口天数须在 1 至 365 之间")
    day = as_of or date.today()
    _, _, hist = ledger.read(space, as_of=day)
    active_hist = hist if hist.available else History(available=False)
    ob_books = _all_obligation_books(space)
    p_books = _all_payee_books(space)
    b_book = enterprise_budgets.read_if_present(space)
    reps = _uploaded_reports(space)
    return build_payment_calendar(
        as_of=day,
        upcoming_days=upcoming_days,
        ledger_history=active_hist,
        obligation_books=ob_books,
        payee_books=p_books,
        budget_book=b_book,
        reports=reps,
    )


def view(space, *, as_of: date | None = None, upcoming_days: int = 14) -> dict[str, Any]:
    return build_snapshot(space, as_of=as_of, upcoming_days=upcoming_days).model_dump(mode="json")


__all__ = ["build_snapshot", "view"]
