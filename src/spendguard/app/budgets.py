"""按企业追加不可变预算定义与预占/转承诺/释放审计事件（SG-06 · V2.0）。"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from hashlib import sha256
import json
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from ..contracts import History, Money, q2
from ..contracts.budgets import (
    BudgetBook,
    BudgetCause,
    BudgetEvent,
    BudgetLine,
    RefundPolicy,
    SCOPE_LABELS,
    STATE_LABELS,
)
from .workspace import WorkspaceError

DDL = """CREATE TABLE IF NOT EXISTS sg_budgets (
    owner TEXT NOT NULL REFERENCES sg_accounts(id),
    version INTEGER NOT NULL,
    body TEXT NOT NULL,
    PRIMARY KEY(owner, version))"""


def _company(space) -> None:
    if not space.company:
        raise WorkspaceError("企业预算管理仅限已登录企业", 403)


def _lock(q, space) -> None:
    if space.db.url:
        q("SELECT id FROM sg_accounts WHERE id=? FOR UPDATE", (space.owner,)).fetchone()


def _load(q, owner: str) -> BudgetBook:
    rows = q(
        "SELECT version,body FROM sg_budgets WHERE owner=? ORDER BY version",
        (owner,),
    ).fetchall()
    events = tuple(BudgetEvent.model_validate_json(body) for _, body in rows)
    return BudgetBook(version=rows[-1][0] if rows else 0, events=events)


def read(space) -> BudgetBook:
    _company(space)
    with space.db.transaction() as q:
        return _load(q, space.owner)


def read_if_present(space) -> BudgetBook | None:
    if not space.company:
        return None
    with space.db.transaction() as q:
        book = _load(q, space.owner)
    return book if book.version > 0 else None


def check_reservation(q, space, version: int) -> None:
    _lock(q, space)
    current = q("SELECT MAX(version) FROM sg_budgets WHERE owner=?", (space.owner,)).fetchone()[0] or 0
    if current != version:
        raise WorkspaceError("企业预算台账已更新，请重新审核后再登记", 409)


def hold_for_ledger(q, space, row, review, report_id: str, *, expense=False) -> None:
    """登记在途时，在同一事务内重查归属并补齐尚未预占的预算行。"""
    check_reservation(q, space, review.get("version", 0))
    if not review.get("version"):
        return
    book = _load(q, space.owner)
    ids = tuple(item["budget_id"] for item in review["items"])
    admission = book.check_admission(
        as_of=row.paid_on, amount=row.amount, request_no=row.request_no, contract_no=row.contract_no,
        department=review.get("department"), project=review.get("project"), budget_ids=ids,
    )
    if not admission.passed or set(ids) != {i.budget_id for i in admission.items}:
        raise WorkspaceError("预算归属或余额已变化，请重新审核", 409)
    version = book.version
    for item in admission.items:
        if any(e.budget_id == item.budget_id and e.occurred_on > row.paid_on for e in book.events):
            raise WorkspaceError("预算已有未来变动，登记在途前请核实", 409)
        if item.existing_amount:
            if item.existing_amount != row.amount:
                raise WorkspaceError("预算占用与本次金额不同，请核实预占后重新审核", 409)
            continue
        if any(r.request_no == row.request_no and not r.contract_no
               for r in book.balance(item.budget_id).active_requests):
            raise WorkspaceError("同号申请存在无合同归属的预占，请先核实", 409)
        version += 1
        try:
            event = BudgetEvent(
                version=version, action="reserve", budget_id=item.budget_id, request_no=row.request_no,
                contract_no=row.contract_no, amount=row.amount, occurred_on=row.paid_on, operator="expense" if expense else "ledger",
                reference=report_id, reason="报销登记时同步预占" if expense else "审核报告登记在途时同步预占",
            )
        except ValueError as exc:
            raise WorkspaceError("申请或合同编号不符合预算台账格式") from exc
        q("INSERT INTO sg_budgets(owner,version,body) VALUES (?,?,?)",
          (space.owner, version, event.model_dump_json()))


def view(
    book: BudgetBook,
    day: date,
    *,
    department: str | None = None,
    project: str | None = None,
    duplicate: bool = False,
) -> dict[str, Any]:
    balances = book.all_balances(as_of=day, department=department, project=project)
    return {
        "version": book.version,
        "as_of": day.isoformat(),
        "duplicate": duplicate,
        "independent_note": "预算额度与合同额度独立核算，不能相互替代。",
        "budgets": [
            {
                "budget_id": b.budget.budget_id,
                "scope_kind": b.budget.scope_kind,
                "scope_label": SCOPE_LABELS[b.budget.scope_kind],
                "label": b.budget.label,
                "department": b.budget.department,
                "project": b.budget.project,
                "period": b.budget.period,
                "period_start": b.budget.period_start.isoformat(),
                "period_end": b.budget.period_end.isoformat(),
                "active_on_day": b.budget.covers_day(day),
                "currency": b.limit_amount.currency,
                "limit_amount": format(b.limit_amount.amount, ".2f"),
                "reserved_amount": format(b.reserved_amount.amount, ".2f"),
                "committed_amount": format(b.committed_amount.amount, ".2f"),
                "actual_amount": format(b.actual_amount.amount, ".2f"),
                "refunded_returned_amount": format(b.refunded_returned_amount.amount, ".2f"),
                "refunded_unreturned_amount": format(b.refunded_unreturned_amount.amount, ".2f"),
                "utilized_amount": format(b.utilized_amount.amount, ".2f"),
                "available_amount": format(b.available_amount.amount, ".2f"),
                "active_requests": [
                    {
                        "request_no": r.request_no,
                        "contract_no": r.contract_no,
                        "state": r.state,
                        "state_label": STATE_LABELS[r.state],
                        "amount": format(r.amount.amount, ".2f"),
                        "reserved_amount": format(r.reserved_amount.amount, ".2f") if r.reserved_amount else "0.00",
                        "committed_amount": format(r.committed_amount.amount, ".2f") if r.committed_amount else "0.00",
                        "actual_amount": format(r.actual_amount.amount, ".2f") if r.actual_amount else "0.00",
                        "refunded_returned": format(r.refunded_returned.amount, ".2f") if r.refunded_returned else "0.00",
                        "refunded_unreturned": format(r.refunded_unreturned.amount, ".2f") if r.refunded_unreturned else "0.00",
                        "link_key": r.link_key,
                        "updated_on": r.updated_on.isoformat(),
                        "reference": r.reference,
                    }
                    for r in b.active_requests
                ],
            }
            for b in balances
        ],
        "events": [
            {
                "version": ev.version,
                "event_id": ev.event_id,
                "action": ev.action,
                "budget_id": ev.budget_id,
                "contract_no": ev.contract_no,
                "request_no": ev.request_no,
                "amount": format(ev.amount.amount, ".2f"),
                "currency": ev.amount.currency,
                "occurred_on": ev.occurred_on.isoformat(),
                "operator": ev.operator,
                "reference": ev.reference,
                "reason": ev.reason,
                "cause": ev.cause,
                "refund_policy": ev.refund_policy,
                "link_key": ev.link_key,
                "source_budget_id": ev.source_budget_id,
            }
            for ev in book.events[-30:]
        ],
    }


def _check_idempotency(
    book: BudgetBook,
    *,
    idempotency_key: str | None,
    action: str,
    budget_id: str,
    request_no: str | None,
    amount: Money | None,
    contract_no: str | None = None,
) -> bool:
    if not idempotency_key:
        return False
    prev = next((ev for ev in book.events if ev.idempotency_key == idempotency_key), None)
    if prev is None:
        return False
    if (
        prev.action == action
        and prev.budget_id == budget_id
        and prev.request_no == request_no
        and prev.contract_no == contract_no
        and (amount is None or prev.amount == amount)
    ):
        return True
    raise WorkspaceError("幂等键已用于不同的预算操作，请更换幂等键", 409)


def allocate(space, body, *, as_of: date | None = None) -> dict[str, Any]:
    """新建或调整企业/部门/项目预算额度。"""
    _company(space)
    today = as_of or date.today()
    limit_money = Money(amount=q2(Decimal(body.limit_amount)), currency=body.currency)
    with space.db.transaction() as q:
        _lock(q, space)
        book = _load(q, space.owner)
        if _check_idempotency(
            book,
            idempotency_key=body.idempotency_key,
            action="allocate",
            budget_id=body.budget_id,
            request_no=None,
            amount=limit_money,
        ):
            return view(book, today, duplicate=True)
        if book.version != body.version:
            raise WorkspaceError("预算台账版本已更新，请刷新后重试", 409)
        existing_lines = book.lines()
        if body.budget_id in existing_lines:
            bal = book.balance(body.budget_id)
            if bal.limit_amount.currency != limit_money.currency:
                raise WorkspaceError("已有预算不允许变更币种")
            if limit_money.amount < bal.utilized_amount.amount:
                raise WorkspaceError(
                    f"调整后的预算总额 {limit_money.amount:.2f} 低于当前已占用额 {bal.utilized_amount.amount:.2f}"
                )
        try:
            line = BudgetLine(
                budget_id=body.budget_id,
                scope_kind=body.scope_kind,
                department=body.department,
                project=body.project,
                period=body.period,
                period_start=body.period_start,
                period_end=body.period_end,
                limit_amount=limit_money,
                active=True,
                note=body.note,
            )
            event = BudgetEvent(
                version=book.version + 1,
                idempotency_key=body.idempotency_key,
                action="allocate",
                budget_id=body.budget_id,
                amount=limit_money,
                occurred_on=body.occurred_on or today,
                operator=body.operator,
                reference=body.reference,
                reason=body.note or "配置预算额度",
                budget_line=line,
            )
        except ValueError as exc:
            raise WorkspaceError(f"预算配置校验失败：{exc}") from exc

        added = q(
            "INSERT INTO sg_budgets(owner,version,body) VALUES (?,?,?) ON CONFLICT(owner,version) DO NOTHING",
            (space.owner, event.version, event.model_dump_json()),
        )
        if not added.rowcount:
            raise WorkspaceError("预算台账版本已更新，请刷新后重试", 409)
        return view(_load(q, space.owner), today)


def mutate(space, body, *, action: str, as_of: date | None = None) -> dict[str, Any]:
    """执行预算预占(reserve)、预占转承诺(commit)或拒绝/撤销释放(release)。"""
    _company(space)
    today = as_of or date.today()
    day = body.occurred_on or today
    req_amount = (
        Money(amount=q2(Decimal(body.amount)), currency=body.currency)
        if body.amount is not None
        else None
    )
    with space.db.transaction() as q:
        _lock(q, space)
        book = _load(q, space.owner)
        if _check_idempotency(
            book,
            idempotency_key=body.idempotency_key,
            action=action,
            budget_id=body.budget_id,
            request_no=body.request_no,
            amount=req_amount,
            contract_no=body.contract_no,
        ):
            return view(book, today, duplicate=True)
        if book.version != body.version:
            raise WorkspaceError("预算台账版本已更新，请刷新后重试", 409)
        lines = book.lines()
        line = lines.get(body.budget_id)
        if line is None:
            raise WorkspaceError(f"未找到预算 {body.budget_id}", 404)
        bal = book.balance(body.budget_id)
        related = [r for r in bal.active_requests if r.request_no == body.request_no]
        if related and (body.contract_no is None or any(r.contract_no is None for r in related)):
            if len(related) != 1 or related[0].contract_no != body.contract_no:
                raise WorkspaceError("申请归属不明确，请核实原预占的合同号", 409)
        state, prev_amt = book.request_state(body.budget_id, body.request_no, contract_no=body.contract_no)
        if any(ev.budget_id == body.budget_id and ev.occurred_on > day for ev in book.events):
            raise WorkspaceError("预算变动日期不能早于已有事件，请核实日期", 409)

        if action == "reserve":
            if req_amount is None:
                raise WorkspaceError("预算预占必须提供正数金额")
            if not line.covers_day(day):
                raise WorkspaceError(
                    f"预算 {body.budget_id} 期间为 {line.period_start} 至 {line.period_end}，不覆盖日期 {day}"
                )
            if req_amount.currency != line.limit_amount.currency:
                raise WorkspaceError("预占金额币种与预算币种不一致")
            if state in ("reserved", "committed"):
                raise WorkspaceError(
                    f"申请 {body.request_no} 在预算 {body.budget_id} 已处于{STATE_LABELS[state]}，禁止重复占用",
                    409,
                )
            if req_amount.amount > bal.available_amount.amount:
                deficit = q2(req_amount.amount - bal.available_amount.amount)
                raise WorkspaceError(
                    f"预算 {body.budget_id} 可用余额不足：可用 {bal.available_amount.amount:.2f}，"
                    f"本次预占 {req_amount.amount:.2f}，超出 {deficit:.2f}",
                    409,
                )
            final_amount = req_amount
        elif action == "commit":
            if state == "committed":
                raise WorkspaceError(f"申请 {body.request_no} 已转承诺，请勿重复操作", 409)
            if state != "reserved" or prev_amt is None:
                raise WorkspaceError(f"申请 {body.request_no} 尚未预占预算 {body.budget_id}，无法直接转承诺", 409)
            final_amount = req_amount or prev_amt
            if final_amount.currency != line.limit_amount.currency:
                raise WorkspaceError("承诺金额币种与预算币种不一致")
            extra = q2(final_amount.amount - prev_amt.amount)
            if extra > bal.available_amount.amount:
                raise WorkspaceError(
                    f"转承诺增额 {extra:.2f} 超出预算可用余额 {bal.available_amount.amount:.2f}", 409
                )
        elif action == "release":
            if state not in ("reserved", "committed") or prev_amt is None:
                raise WorkspaceError(f"申请 {body.request_no} 在预算 {body.budget_id} 无有效占用，无法释放", 409)
            entry_for_rel = _find_entry(bal, body.request_no, body.contract_no)
            releasable = (
                Money(
                    amount=q2(
                        (entry_for_rel.reserved_amount.amount if entry_for_rel.reserved_amount else Decimal("0.00"))
                        + (entry_for_rel.committed_amount.amount if entry_for_rel.committed_amount else Decimal("0.00"))
                    ),
                    currency=line.limit_amount.currency,
                )
                if entry_for_rel is not None
                else prev_amt
            )
            if releasable.amount <= Decimal("0.00"):
                raise WorkspaceError(f"申请 {body.request_no} 在预算 {body.budget_id} 无可释放未转实际预占", 409)
            if req_amount is not None and req_amount != releasable:
                raise WorkspaceError(
                    f"释放金额须与当前未转实际占用金额 {releasable.amount:.2f} 一致，避免残留悬空额度"
                )
            final_amount = releasable
        else:
            raise WorkspaceError(f"不支持的预算动作：{action}")

        try:
            event = BudgetEvent(
                version=book.version + 1,
                idempotency_key=body.idempotency_key,
                action=action,  # type: ignore[arg-type]
                budget_id=body.budget_id,
                contract_no=body.contract_no,
                request_no=body.request_no,
                amount=final_amount,
                occurred_on=day,
                operator=body.operator,
                reference=body.reference,
                reason=body.reason,
            )
        except ValueError as exc:
            raise WorkspaceError(f"预算变动参数无效：{exc}") from exc

        added = q(
            "INSERT INTO sg_budgets(owner,version,body) VALUES (?,?,?) ON CONFLICT(owner,version) DO NOTHING",
            (space.owner, event.version, event.model_dump_json()),
        )
        if not added.rowcount:
            raise WorkspaceError("预算台账版本已更新，请刷新后重试", 409)
        return view(_load(q, space.owner), today)


AmountStr = Annotated[str, Field(pattern=r"^[0-9]{1,16}(?:\.[0-9]{1,2})?$")]
RefStr = Annotated[str, Field(min_length=1, max_length=64)]


class BudgetActualizeRequest(BaseModel):
    """SG-60：将预占或承诺按实际扣款部分/全额转为实际执行（不重复占用）。"""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    version: int = Field(ge=1, strict=True)
    budget_id: RefStr
    contract_no: RefStr | None = None
    request_no: RefStr
    amount: AmountStr
    currency: str = "CNY"
    occurred_on: date | None = None
    cause: BudgetCause = "normal"
    link_key: str | None = Field(default=None, min_length=1, max_length=128)
    operator: RefStr = "cashier"
    reference: RefStr
    reason: str = Field(default="", max_length=300)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


class BudgetRefundRequest(BaseModel):
    """SG-60：登记预算实际执行后的退款或红冲回退（由样例显式配置允许返还或不返还政策）。"""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    version: int = Field(ge=1, strict=True)
    budget_id: RefStr
    contract_no: RefStr | None = None
    request_no: RefStr
    amount: AmountStr
    currency: str = "CNY"
    refund_policy: RefundPolicy
    cause: BudgetCause = "refund"
    occurred_on: date | None = None
    link_key: str | None = Field(default=None, min_length=1, max_length=128)
    operator: RefStr = "cashier"
    reference: RefStr
    reason: str = Field(min_length=1, max_length=300)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


class BudgetReattributeRequest(BaseModel):
    """SG-60：将未转实际的预算占用按明确依据调整归属至目标预算。"""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    version: int = Field(ge=1, strict=True)
    source_budget_id: RefStr
    target_budget_id: RefStr
    contract_no: RefStr | None = None
    request_no: RefStr
    amount: AmountStr
    currency: str = "CNY"
    occurred_on: date | None = None
    cause: BudgetCause = "reattribute"
    link_key: str | None = Field(default=None, min_length=1, max_length=128)
    operator: RefStr = "approver"
    reference: RefStr
    reason: str = Field(min_length=1, max_length=300)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


def _find_entry(bal, request_no: str, contract_no: str | None):
    matches = [
        r for r in bal.active_requests
        if r.request_no == request_no and (contract_no is None or r.contract_no == contract_no)
    ]
    if not matches:
        return None
    if len(matches) > 1:
        raise WorkspaceError("同号申请存在多份合同，须明确合同号", 409)
    return matches[0]


def convert_to_actual(space, body: BudgetActualizeRequest, *, as_of: date | None = None) -> dict[str, Any]:
    """将已有预占/承诺转为实际执行，剩余未转预占与实际执行严格互补、不重复占用。"""
    _company(space)
    if space.role not in ("cashier", "solo"):
        raise WorkspaceError("仅出纳可执行预算转实际确认", 403)
    today = as_of or date.today()
    day = body.occurred_on or today
    req_money = Money(amount=q2(Decimal(body.amount)), currency=body.currency)
    if req_money.amount <= 0:
        raise WorkspaceError("转实际金额须为正数", 400)
    with space.db.transaction() as q:
        _lock(q, space)
        book = _load(q, space.owner)
        if _check_idempotency(
            book,
            idempotency_key=body.idempotency_key,
            action="actualize",
            budget_id=body.budget_id,
            request_no=body.request_no,
            contract_no=body.contract_no,
            amount=req_money,
        ):
            return view(book, today, duplicate=True)
        if book.version != body.version:
            raise WorkspaceError("预算台账版本已更新，请刷新后重试", 409)
        if body.budget_id not in book.lines():
            raise WorkspaceError(f"未找到预算 {body.budget_id}", 404)
        bal = book.balance(body.budget_id)
        if req_money.currency != bal.limit_amount.currency:
            raise WorkspaceError("转实际金额币种与预算币种不一致", 400)
        entry = _find_entry(bal, body.request_no, body.contract_no)
        if entry is None:
            raise WorkspaceError(f"申请 {body.request_no} 在预算 {body.budget_id} 无有效占用", 409)
        convertible = q2(
            (entry.reserved_amount.amount if entry.reserved_amount else Decimal("0.00"))
            + (entry.committed_amount.amount if entry.committed_amount else Decimal("0.00"))
        )
        if req_money.amount > convertible:
            raise WorkspaceError(
                f"转实际金额 {req_money.amount:.2f} 超过当前未转预占/承诺余额 {convertible:.2f}", 409
            )
        event = BudgetEvent(
            version=book.version + 1,
            idempotency_key=body.idempotency_key,
            action="actualize",
            budget_id=body.budget_id,
            contract_no=body.contract_no or entry.contract_no,
            request_no=body.request_no,
            amount=req_money,
            occurred_on=day,
            operator=space.actor or body.operator,
            reference=body.reference,
            reason=body.reason or "预算预占转实际执行",
            cause=body.cause,
            link_key=body.link_key or entry.link_key,
        )
        added = q(
            "INSERT INTO sg_budgets(owner,version,body) VALUES (?,?,?) ON CONFLICT(owner,version) DO NOTHING",
            (space.owner, event.version, event.model_dump_json()),
        )
        if not added.rowcount:
            raise WorkspaceError("预算台账并发更新冲突，请刷新后重试", 409)
        return view(_load(q, space.owner), today)


def _refund_binding(book, body, money, operator):
    """Bind caller inputs before resolving optional fields. The optimistic version is transport state."""
    if not body.idempotency_key:
        return None, False
    payload = body.model_dump(mode="json", exclude={"version", "idempotency_key"})
    payload.update(action="refund", operator=operator, amount=format(money.amount, ".2f"), currency=money.currency)
    digest = sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    prev = next((ev for ev in book.events if ev.idempotency_key == body.idempotency_key), None)
    if prev is None:
        return digest, False
    if prev.action == "refund" and prev.refund_request_sha256 == digest:
        return digest, True
    if (prev.action == "refund" and prev.refund_request_sha256 is None
            and prev.budget_id == body.budget_id and prev.request_no == body.request_no
            and prev.amount == money and prev.operator == operator and prev.reference == body.reference
            and prev.reason == body.reason and prev.refund_policy == body.refund_policy
            and prev.cause == body.cause and body.occurred_on in (None, prev.occurred_on)):
        # Old events stored only resolved defaults. Replay the original prefix, never today's balance.
        prior = BudgetBook(version=prev.version - 1, events=tuple(e for e in book.events if e.version < prev.version))
        entry = _find_entry(prior.balance(body.budget_id), body.request_no, body.contract_no)
        if (entry and prev.contract_no == entry.contract_no and prev.link_key == (body.link_key or entry.link_key)):
            return digest, True
    raise WorkspaceError("幂等键已绑定不同的预算操作或退款依据", 409)


def record_refund(space, body: BudgetRefundRequest, *, as_of: date | None = None) -> dict[str, Any]:
    """登记退款/票面红冲对应的预算处理：显式区分允许返还（return_to_budget）与不返还（no_return）。"""
    _company(space)
    if space.role not in ("cashier", "solo"):
        raise WorkspaceError("仅出纳可执行预算退款登记", 403)
    today = as_of or date.today()
    day = body.occurred_on or today
    req_money = Money(amount=q2(Decimal(body.amount)), currency=body.currency)
    if req_money.amount <= 0:
        raise WorkspaceError("退款金额须为正数", 400)
    with space.db.transaction() as q:
        _lock(q, space)
        book = _load(q, space.owner)
        digest, duplicate = _refund_binding(book, body, req_money, space.actor or body.operator)
        if duplicate:
            return view(book, today, duplicate=True)
        if book.version != body.version:
            raise WorkspaceError("预算台账版本已更新，请刷新后重试", 409)
        if body.budget_id not in book.lines():
            raise WorkspaceError(f"未找到预算 {body.budget_id}", 404)
        bal = book.balance(body.budget_id)
        if req_money.currency != bal.limit_amount.currency:
            raise WorkspaceError("退款金额币种与预算币种不一致", 400)
        entry = _find_entry(bal, body.request_no, body.contract_no)
        if entry is None:
            raise WorkspaceError(f"申请 {body.request_no} 在预算 {body.budget_id} 无有效实际执行记录", 409)
        actual_avail = entry.actual_amount.amount if entry.actual_amount else Decimal("0.00")
        if req_money.amount > actual_avail:
            raise WorkspaceError(
                f"退款金额 {req_money.amount:.2f} 超过当前已实际执行净额 {actual_avail:.2f}", 409
            )
        event = BudgetEvent(
            version=book.version + 1,
            idempotency_key=body.idempotency_key,
            action="refund",
            budget_id=body.budget_id,
            contract_no=body.contract_no or entry.contract_no,
            request_no=body.request_no,
            amount=req_money,
            occurred_on=day,
            operator=space.actor or body.operator,
            reference=body.reference,
            reason=body.reason,
            cause=body.cause,
            refund_policy=body.refund_policy,
            refund_request_sha256=digest,
            link_key=body.link_key or entry.link_key,
        )
        added = q(
            "INSERT INTO sg_budgets(owner,version,body) VALUES (?,?,?) ON CONFLICT(owner,version) DO NOTHING",
            (space.owner, event.version, event.model_dump_json()),
        )
        if not added.rowcount:
            raise WorkspaceError("预算台账并发更新冲突，请刷新后重试", 409)
        return view(_load(q, space.owner), today)


def reattribute(space, body: BudgetReattributeRequest, *, as_of: date | None = None) -> dict[str, Any]:
    """按明确归属变更依据将未转实际预占从源预算原子迁移至目标预算。"""
    _company(space)
    if space.role not in ("approver", "admin", "solo"):
        raise WorkspaceError("仅审批人或管理员可执行预算归属调整", 403)
    if body.source_budget_id == body.target_budget_id:
        raise WorkspaceError("源预算与目标预算不能相同", 400)
    today = as_of or date.today()
    day = body.occurred_on or today
    req_money = Money(amount=q2(Decimal(body.amount)), currency=body.currency)
    if req_money.amount <= 0:
        raise WorkspaceError("归属调整金额须为正数", 400)
    with space.db.transaction() as q:
        _lock(q, space)
        book = _load(q, space.owner)
        if body.idempotency_key:
            prev = next((e for e in book.events if e.idempotency_key == body.idempotency_key), None)
            if prev is not None:
                if (
                    prev.action == "reattribute"
                    and prev.budget_id == body.source_budget_id
                    and prev.request_no == body.request_no
                    and prev.amount == req_money
                ):
                    return view(book, today, duplicate=True)
                raise WorkspaceError("幂等键已用于其他归属调整，禁止复用", 409)
        if book.version != body.version:
            raise WorkspaceError("预算台账版本已更新，请刷新后重试", 409)
        lines = book.lines()
        if body.source_budget_id not in lines or body.target_budget_id not in lines:
            raise WorkspaceError("源预算或目标预算不存在", 404)
        src_bal = book.balance(body.source_budget_id)
        tgt_bal = book.balance(body.target_budget_id)
        if req_money.currency != src_bal.limit_amount.currency or src_bal.limit_amount.currency != tgt_bal.limit_amount.currency:
            raise WorkspaceError("归属调整涉及的预算与金额币种必须一致", 400)
        entry = _find_entry(src_bal, body.request_no, body.contract_no)
        if entry is None:
            raise WorkspaceError("源预算中无该申请的有效占用", 409)
        movable = q2(
            (entry.reserved_amount.amount if entry.reserved_amount else Decimal("0.00"))
            + (entry.committed_amount.amount if entry.committed_amount else Decimal("0.00"))
        )
        if req_money.amount > movable:
            raise WorkspaceError(f"可迁出未转实际占用仅 {movable:.2f}，不足 {req_money.amount:.2f}", 409)
        if req_money.amount > tgt_bal.available_amount.amount:
            raise WorkspaceError(
                f"目标预算 {body.target_budget_id} 可用余额 {tgt_bal.available_amount.amount:.2f} 不足", 409
            )
        if _find_entry(tgt_bal, body.request_no, body.contract_no) is not None:
            raise WorkspaceError("目标预算已存在该申请占用，避免重复归属", 409)

        cno = body.contract_no or entry.contract_no
        lkey = body.link_key or entry.link_key
        ev_out = BudgetEvent(
            version=book.version + 1,
            idempotency_key=body.idempotency_key,
            action="reattribute",
            budget_id=body.source_budget_id,
            contract_no=cno,
            request_no=body.request_no,
            amount=req_money,
            occurred_on=day,
            operator=space.actor or body.operator,
            reference=body.reference,
            reason=body.reason,
            cause=body.cause,
            link_key=lkey,
            source_budget_id=body.source_budget_id,
        )
        ev_in = BudgetEvent(
            version=book.version + 2,
            action="reserve",
            budget_id=body.target_budget_id,
            contract_no=cno,
            request_no=body.request_no,
            amount=req_money,
            occurred_on=day,
            operator=space.actor or body.operator,
            reference=body.reference,
            reason=f"归属调整迁入（自 {body.source_budget_id}）：{body.reason}",
            cause=body.cause,
            link_key=lkey,
            source_budget_id=body.source_budget_id,
        )
        for ev in (ev_out, ev_in):
            added = q(
                "INSERT INTO sg_budgets(owner,version,body) VALUES (?,?,?) ON CONFLICT(owner,version) DO NOTHING",
                (space.owner, ev.version, ev.model_dump_json()),
            )
            if not added.rowcount:
                raise WorkspaceError("预算归属调整并发冲突，请刷新后重试", 409)
        return view(_load(q, space.owner), today)


def tier_summary(space, *, as_of: date | None = None) -> dict[str, Any]:
    """按公司、部门、项目三级分别独立复算，禁止跨层叠加，历史缺维度记录归入待归属且禁止平均分摊。"""
    _company(space)
    day = as_of or date.today()
    with space.db.transaction() as q:
        book = _load(q, space.owner)
        lrow = q(
            "SELECT body FROM sg_ledgers WHERE owner=? AND as_of<=? ORDER BY version DESC LIMIT 1",
            (space.owner, day.isoformat()),
        ).fetchone()
        hist = History.model_validate_json(lrow[0]) if lrow else History(available=False)

    balances = book.all_balances(as_of=day)
    tiers: dict[str, list[dict[str, Any]]] = {"company": [], "department": [], "project": []}
    attributed_keys: dict[str, set[tuple[str, str]]] = {"company": set(), "department": set(), "project": set()}
    for b in balances:
        if not b.budget.covers_day(day):
            continue
        tiers[b.budget.scope_kind].append(
            {
                "budget_id": b.budget.budget_id,
                "department": b.budget.department,
                "project": b.budget.project,
                "period": b.budget.period,
                "limit_amount": format(b.limit_amount.amount, ".2f"),
                "reserved_amount": format(b.reserved_amount.amount, ".2f"),
                "committed_amount": format(b.committed_amount.amount, ".2f"),
                "actual_amount": format(b.actual_amount.amount, ".2f"),
                "refunded_returned_amount": format(b.refunded_returned_amount.amount, ".2f"),
                "refunded_unreturned_amount": format(b.refunded_unreturned_amount.amount, ".2f"),
                "utilized_amount": format(b.utilized_amount.amount, ".2f"),
                "available_amount": format(b.available_amount.amount, ".2f"),
            }
        )
        for req in b.active_requests:
            attributed_keys[b.budget.scope_kind].add((req.contract_no or "", req.request_no))

    # 历史付款台账记录若未在部门/项目预算归属，统一进入待归属清单，绝不平均分摊
    unassigned_dept = []
    unassigned_proj = []
    for rec in hist.records:
        if rec.paid_on > day:
            continue
        key = (rec.contract_no or "", rec.request_no)
        entry = {
            "contract_no": rec.contract_no or "",
            "request_no": rec.request_no,
            "supplier": rec.supplier or "",
            "amount": format(rec.amount.amount, ".2f"),
            "status": rec.status,
        }
        if key not in attributed_keys["department"]:
            unassigned_dept.append(entry)
        if key not in attributed_keys["project"]:
            unassigned_proj.append(entry)

    return {
        "as_of": day.isoformat(),
        "version": book.version,
        "independent_tiers_note": "公司、部门、项目三级预算各自独立复算，禁止将父级与子级相加；历史维度缺失单列待归属，禁止平均分摊。",
        "proration_forbidden": True,
        "tiers": tiers,
        "unassigned": {
            "department_missing_count": len(unassigned_dept),
            "department_missing_amount": format(
                q2(sum((Decimal(r["amount"]) for r in unassigned_dept), Decimal("0.00"))), ".2f"
            ),
            "department_missing_records": unassigned_dept,
            "project_missing_count": len(unassigned_proj),
            "project_missing_amount": format(
                q2(sum((Decimal(r["amount"]) for r in unassigned_proj), Decimal("0.00"))), ".2f"
            ),
            "project_missing_records": unassigned_proj,
        },
    }


__all__ = [
    "BudgetActualizeRequest",
    "BudgetReattributeRequest",
    "BudgetRefundRequest",
    "DDL",
    "allocate",
    "check_reservation",
    "convert_to_actual",
    "mutate",
    "read",
    "read_if_present",
    "reattribute",
    "record_refund",
    "tier_summary",
    "view",
]
