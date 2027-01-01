"""多资金账户与企业内部调拨服务（SG-33 · 复用 sg_cashflow 与 sg_bank_entries）。

硬约束：
1. 严格按企业 owner 隔离；访客 403；写入由服务端 RBAC（cashier/solo）与事务内成员版本复核保护。
2. 不可变追加存储 `sg_treasury_accounts` 与 `sg_internal_transfers`，乐观锁 + 幂等键 + 唯一凭据号 + PG FOR UPDATE。
3. 严禁重复调拨、严禁重复配对同一银行流水、严禁将已核销往来的银行流水用于内部调拨。
4. 仅记录人工登记与流水配对，绝不发起任何银行转账。
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

from ..contracts.money import CurrencyScopeError, Money, q2
from ..contracts.treasury import (
    InternalTransferBook,
    InternalTransferEvent,
    TreasuryAccount,
    TreasuryAccountBook,
)
from ..match.treasury import build_multi_account_balances, build_multi_account_forecast
from . import calendar as cal_app, cashflow as cf_app, reconciliation as recon_app
from .report_snapshot import consistent_report
from .workspace import WorkspaceError

DDL = (
    """CREATE TABLE IF NOT EXISTS sg_treasury_accounts (
        owner TEXT NOT NULL REFERENCES sg_accounts(id),
        version INTEGER NOT NULL,
        body TEXT NOT NULL,
        PRIMARY KEY(owner, version))""",
    """CREATE TABLE IF NOT EXISTS sg_internal_transfers (
        owner TEXT NOT NULL REFERENCES sg_accounts(id),
        version INTEGER NOT NULL,
        body TEXT NOT NULL,
        PRIMARY KEY(owner, version))""",
)


def _company(space) -> None:
    if not space.company:
        raise WorkspaceError("企业资金账户与内部调拨仅限已登录企业", 403)


def _lock(q, space) -> None:
    if space.db.url:
        q("SELECT id FROM sg_accounts WHERE id=? FOR UPDATE", (space.owner,)).fetchone()


def _load_accounts(q, owner: str) -> TreasuryAccountBook:
    rows = q(
        "SELECT version,body FROM sg_treasury_accounts WHERE owner=? ORDER BY version",
        (owner,),
    ).fetchall()
    return TreasuryAccountBook(
        version=rows[-1][0] if rows else 0,
        accounts=tuple(TreasuryAccount.model_validate_json(b) for _, b in rows),
    )


def _load_transfers(q, owner: str) -> InternalTransferBook:
    rows = q(
        "SELECT version,body FROM sg_internal_transfers WHERE owner=? ORDER BY version",
        (owner,),
    ).fetchall()
    return InternalTransferBook(
        version=rows[-1][0] if rows else 0,
        events=tuple(InternalTransferEvent.model_validate_json(b) for _, b in rows),
    )


def list_accounts(space) -> dict[str, Any]:
    _company(space)
    with space.db.transaction() as q:
        book = _load_accounts(q, space.owner)
    latest = list(book.by_label().values())
    return {
        "company": space.company,
        "version": book.version,
        "accounts": [a.model_dump(mode="json") for a in sorted(latest, key=lambda x: x.account_label)],
        "history_count": len(book.accounts),
    }


def check_currencies(q, owner, pairs):
    """All entry points must agree on the native currency of a given account."""
    expected = {}
    for label, currency in pairs:
        if label and expected.setdefault(label, currency) != currency:
            raise WorkspaceError("同一账户不能混用多种币种", 409)
    if not expected:
        return
    cash = cf_app._load_book(q, owner)
    known = [(a.account_label, a.currency) for a in _load_accounts(q, owner).accounts]
    known.extend((b.account_label, b.currency) for b in cash.opening_balances)
    known.extend((e.account_label, e.amount.currency) for e in cash.planned_events)
    known.extend((e.account_label, e.amount.currency) for e in recon_app._load_bank_entries(q, owner).entries)
    for tr in _load_transfers(q, owner).active_transfers():
        for label in (tr.from_account_label, tr.to_account_label):
            known.append((label, tr.amount.currency))
    if any(label in expected and expected[label] != cur for label, cur in known):
        raise WorkspaceError("账户币种与已有档案、余额、流水或计划冲突", 409)


def register_account(space, body) -> dict[str, Any]:
    """新建或变更资金账户档案（不可变追加，乐观锁 + 幂等）。"""
    _company(space)
    with space.db.transaction() as q:
        _lock(q, space)
        book = _load_accounts(q, space.owner)
        check_currencies(q, space.owner, [(body.account_label, body.currency)])
        if body.idempotency_key:
            prev = book.by_idem().get(body.idempotency_key)
            if prev is not None:
                if (
                    prev.account_label == body.account_label
                    and prev.bank_name == body.bank_name
                    and prev.currency == body.currency
                    and prev.status == body.status
                    and prev.masked_no == body.masked_no and prev.account_kind == body.account_kind
                    and prev.operator == body.operator
                    and prev.reference == body.reference and prev.note == body.note
                    and (not body.opened_on or prev.opened_on == body.opened_on)
                ):
                    return {
                        "company": space.company,
                        "version": book.version,
                        "duplicate": True,
                        "account": prev.model_dump(mode="json"),
                        "accounts": [a.model_dump(mode="json") for a in sorted(book.by_label().values(), key=lambda x: x.account_label)],
                    }
                raise WorkspaceError("幂等键已绑定其他资金账户档案，禁止复用", 409)
        if book.version != body.version:
            raise WorkspaceError("资金账户档案版本已更新，请刷新后重试", 409)
        if body.reference in book.used_references():
            raise WorkspaceError("凭据号已存在，请填写唯一凭据号", 409)

        existing = book.by_label().get(body.account_label)
        if existing is not None and existing.currency != body.currency:
            raise WorkspaceError(f"资金账户「{body.account_label}」已登记为 {existing.currency}，禁止原地改币种", 409)

        if existing and (body.opened_on or date.today()) < existing.opened_on:
            raise WorkspaceError("账户状态生效日早于上一版本", 409)
        rec = TreasuryAccount(
            account_id=existing.account_id if existing else None or ("TA-" + __import__("secrets").token_hex(8)),
            account_label=body.account_label,
            bank_name=body.bank_name,
            masked_no=body.masked_no,
            currency=body.currency,
            account_kind=body.account_kind,
            status=body.status,
            opened_on=body.opened_on or date.today(),
            operator=body.operator,
            reference=body.reference,
            note=body.note,
            idempotency_key=body.idempotency_key,
        )
        next_ver = book.version + 1
        added = q(
            "INSERT INTO sg_treasury_accounts(owner,version,body) VALUES (?,?,?) ON CONFLICT(owner,version) DO NOTHING",
            (space.owner, next_ver, rec.model_dump_json()),
        )
        if not added.rowcount:
            raise WorkspaceError("资金账户并发冲突，请刷新后重试", 409)
        updated = _load_accounts(q, space.owner)
        return {
            "company": space.company,
            "version": updated.version,
            "duplicate": False,
            "account": rec.model_dump(mode="json"),
            "accounts": [a.model_dump(mode="json") for a in sorted(updated.by_label().values(), key=lambda x: x.account_label)],
        }


@consistent_report
def list_transfers(space, *, as_of: date | None = None) -> dict[str, Any]:
    _company(space)
    day = as_of or date.today()
    with space.db.transaction() as q:
        t_book = _load_transfers(q, space.owner)
        a_book = _load_accounts(q, space.owner)
        c_book = cf_app._load_book(q, space.owner)
        b_book = recon_app._load_bank_entries(q, space.owner)
    bal = build_multi_account_balances(
        company=space.company, as_of=day, account_book=a_book, transfer_book=t_book,
        cash_book=c_book, bank_book=b_book,
    )
    return {
        "company": space.company,
        "as_of": day.isoformat(),
        "version": t_book.version,
        "paired_transfers": [r.model_dump(mode="json") for r in bal.paired_transfers],
        "in_transit_transfers": [r.model_dump(mode="json") for r in bal.in_transit_transfers],
        "cny_paired_transfer_net": format(bal.cny_paired_transfer_net, ".2f"),
        "cny_in_transit_net": format(bal.cny_in_transit_net, ".2f"),
        "events": [e.model_dump(mode="json") for e in t_book.through(day).events],
    }


def record_transfer(space, body) -> dict[str, Any]:
    """登记成对内部调拨、单边未达调拨，或补齐原单边未达调拨的另一侧流水。"""
    _company(space)
    if body.from_account_label == body.to_account_label:
        raise WorkspaceError("内部调拨转出账户与转入账户不能相同", 400)
    if not body.outflow_bank_entry_id and not body.inflow_bank_entry_id:
        raise WorkspaceError("内部调拨至少须关联转出或转入其中一侧银行流水", 400)

    with space.db.transaction() as q:
        _lock(q, space)
        t_book = _load_transfers(q, space.owner)
        if body.idempotency_key:
            prev = t_book.by_idem().get(body.idempotency_key)
            if prev is not None:
                if (
                    prev.from_account_label == body.from_account_label
                    and prev.to_account_label == body.to_account_label
                    and prev.kind != "reverse" and prev.reference == body.reference and prev.operator == body.operator
                    and prev.note == body.note
                    and (not body.transfer_date or prev.transfer_date == body.transfer_date)
                    and (not body.transfer_id or prev.transfer_id == body.transfer_id)
                    and prev.outflow_bank_entry_id == (body.outflow_bank_entry_id or (prev.outflow_bank_entry_id if body.transfer_id else None))
                    and prev.inflow_bank_entry_id == (body.inflow_bank_entry_id or (prev.inflow_bank_entry_id if body.transfer_id else None))
                ):
                    return {
                        "company": space.company,
                        "version": t_book.version,
                        "duplicate": True,
                        "event": prev.model_dump(mode="json"),
                    }
                raise WorkspaceError("幂等键已绑定其他内部调拨记录，禁止复用", 409)
        if t_book.version != body.version:
            raise WorkspaceError("内部调拨台账版本已更新，请刷新后重试", 409)
        if body.reference in t_book.used_references():
            raise WorkspaceError("调拨凭据号已存在，请填写唯一凭据号", 409)

        b_book = recon_app._load_bank_entries(q, space.owner)
        alloc_book = recon_app._load_allocations(q, space.owner)
        banks = {e.entry_id: e for e in b_book.matchable_entries()}

        # 若提供 transfer_id，则是为已有单边未达调拨补配另一侧流水
        existing_tr = None
        if body.transfer_id:
            existing_tr = t_book.latest_by_transfer().get(body.transfer_id)
            if existing_tr is None:
                raise WorkspaceError("未找到待补配的内部调拨编号", 404)
            if existing_tr.status not in {"in_transit_out_only", "in_transit_in_only"}:
                raise WorkspaceError("该内部调拨已完成配对或已冲销，不可重复补配", 409)

        out_id = body.outflow_bank_entry_id or (existing_tr.outflow_bank_entry_id if existing_tr else None)
        in_id = body.inflow_bank_entry_id or (existing_tr.inflow_bank_entry_id if existing_tr else None)

        used_entries = t_book.active_bank_entry_ids()
        if existing_tr:
            if (existing_tr.from_account_label != body.from_account_label
                    or existing_tr.to_account_label != body.to_account_label
                    or not out_id or not in_id
                    or existing_tr.outflow_bank_entry_id not in (None, out_id)
                    or existing_tr.inflow_bank_entry_id not in (None, in_id)):
                raise WorkspaceError("补配只能新增缺失一侧，不可变更已绑定账户或流水", 409)
            if existing_tr.outflow_bank_entry_id:
                used_entries.discard(existing_tr.outflow_bank_entry_id)
            if existing_tr.inflow_bank_entry_id:
                used_entries.discard(existing_tr.inflow_bank_entry_id)

        out_entry = banks.get(out_id) if out_id else None
        in_entry = banks.get(in_id) if in_id else None
        if out_id and out_entry is None:
            raise WorkspaceError("未找到本企业可对账的转出银行流水（或缺失流水号）", 404)
        if in_id and in_entry is None:
            raise WorkspaceError("未找到本企业可对账的转入银行流水（或缺失流水号）", 404)

        for eid, ent, expected_dir, expected_acct, side_label in (
            (out_id, out_entry, "outflow", body.from_account_label, "转出"),
            (in_id, in_entry, "inflow", body.to_account_label, "转入"),
        ):
            if eid is None or ent is None:
                continue
            if eid in used_entries:
                raise WorkspaceError(f"{side_label}流水 {ent.bank_txn_id} 已关联其他有效内部调拨，禁止重复配对", 409)
            if alloc_book.bank_allocated(eid) > Decimal("0.00"):
                raise WorkspaceError(f"{side_label}流水 {ent.bank_txn_id} 已有往来核销记录，不可再记为内部调拨", 409)
            if ent.direction != expected_dir:
                raise WorkspaceError(f"{side_label}流水方向不符（须为 {expected_dir}）", 400)
            if ent.account_label != expected_acct:
                raise WorkspaceError(f"{side_label}流水所属账户「{ent.account_label}」与调拨账户「{expected_acct}」不符", 400)

        if out_entry and in_entry:
            if out_entry.amount.currency != in_entry.amount.currency:
                raise WorkspaceError("同币种内部调拨两端币种必须一致", 400)
            if out_entry.amount.amount != in_entry.amount.amount:
                raise WorkspaceError(
                    f"内部调拨转出金额 {out_entry.amount} 与转入金额 {in_entry.amount} 不一致（差一分也不得配对）",
                    400,
                )
            amount = out_entry.amount
            kind = "pair"
            status = "paired"
            tr_date = body.transfer_date or min(out_entry.booked_on, in_entry.booked_on)
        elif out_entry:
            amount = out_entry.amount
            kind = "unmatched_leg"
            status = "in_transit_out_only"
            tr_date = body.transfer_date or out_entry.booked_on
        else:
            assert in_entry is not None
            amount = in_entry.amount
            kind = "unmatched_leg"
            status = "in_transit_in_only"
            tr_date = body.transfer_date or in_entry.booked_on

        # The owner row is locked by both writers. Recheck both legs, including a late pairing.
        from . import settlements
        paid = settlements._load(q, space.owner)
        legs = {eid for eid in (out_id, in_id) if eid}
        if any(paid.settled_for_bank(eid) > 0 for eid in legs):
            raise WorkspaceError("流水已用于付款结算，冲销前不得登记内部调拨", 409)
        released_on = max((ev.settled_on for ev in paid.events if ev.kind == "reverse"
                           and any(leg.bank_entry_id in legs for leg in ev.legs)), default=None)
        if released_on:
            if body.transfer_date and tr_date < released_on:
                raise WorkspaceError("调拨不得早于付款结算冲销日", 409)
            tr_date = max(tr_date, released_on)

        # Reusing a released leg starts a new interval, never rewrite a prior pairing.
        release = max((e.transfer_date for e in t_book.events if e.kind == "reverse" and
                       ((out_id and out_id == e.outflow_bank_entry_id) or
                        (in_id and in_id == e.inflow_bank_entry_id))), default=date.min)
        if body.transfer_date and tr_date < release:
            raise WorkspaceError("重新配对不得早于原调拨冲销日", 409)
        tr_date = max(tr_date, release)
        if existing_tr and existing_tr.amount != amount:
            raise WorkspaceError("补配流水金额与原单边调拨金额不一致", 400)

        # 若账户已建档，核对账户币种一致
        check_currencies(q, space.owner, [(body.from_account_label, amount.currency),
                                          (body.to_account_label, amount.currency)])
        if existing_tr and tr_date < existing_tr.transfer_date and body.transfer_date:
            raise WorkspaceError("补配日期早于原调拨", 409)
        for entry in (out_entry, in_entry):
            if entry and alloc_book.peak_usage(entry.booked_on, bank_id=entry.entry_id) > 0:
                if alloc_book.peak_usage(tr_date, bank_id=entry.entry_id) > 0:
                    raise WorkspaceError("调拨期间存在已核销流水，请核实冲销日", 409)
        acct_map = _load_accounts(q, space.owner).by_label()
        for acct_lbl in (body.from_account_label, body.to_account_label):
            if acct_lbl in acct_map and acct_map[acct_lbl].currency != amount.currency:
                raise WorkspaceError(f"账户「{acct_lbl}」币种 {acct_map[acct_lbl].currency} 与调拨币种 {amount.currency} 不符", 400)

        ev = InternalTransferEvent(
            transfer_id=existing_tr.transfer_id if existing_tr else ("IT-" + __import__("secrets").token_hex(8)),
            kind=kind,  # type: ignore[arg-type]
            from_account_label=body.from_account_label,
            to_account_label=body.to_account_label,
            outflow_bank_entry_id=out_id,
            inflow_bank_entry_id=in_id,
            amount=amount,
            transfer_date=tr_date,
            settlement_released_on=released_on,
            outflow_booked_on=out_entry.booked_on if out_entry else None,
            inflow_booked_on=in_entry.booked_on if in_entry else None,
            status=status,  # type: ignore[arg-type]
            operator=body.operator,
            reference=body.reference,
            note=body.note,
            idempotency_key=body.idempotency_key,
        )
        next_ver = t_book.version + 1
        added = q(
            "INSERT INTO sg_internal_transfers(owner,version,body) VALUES (?,?,?) ON CONFLICT(owner,version) DO NOTHING",
            (space.owner, next_ver, ev.model_dump_json()),
        )
        if not added.rowcount:
            raise WorkspaceError("内部调拨并发冲突，请刷新后重试", 409)
        return {
            "company": space.company,
            "version": next_ver,
            "duplicate": False,
            "event": ev.model_dump(mode="json"),
        }


def reverse_transfer(space, body) -> dict[str, Any]:
    """追加不可变反向冲销记录，保留原调拨事件并释放原银行流水配对状态。"""
    _company(space)
    with space.db.transaction() as q:
        _lock(q, space)
        t_book = _load_transfers(q, space.owner)
        if body.idempotency_key:
            prev = t_book.by_idem().get(body.idempotency_key)
            if prev is not None:
                if (prev.transfer_id == body.transfer_id and prev.kind == "reverse"
                        and prev.operator == body.operator and prev.reference == body.reference
                        and prev.note == body.reason and (not body.reversed_on or prev.transfer_date == body.reversed_on)):
                    return {
                        "company": space.company,
                        "version": t_book.version,
                        "duplicate": True,
                        "event": prev.model_dump(mode="json"),
                    }
                raise WorkspaceError("幂等键已绑定其他冲销记录", 409)
        if t_book.version != body.version:
            raise WorkspaceError("内部调拨台账版本已更新，请刷新后重试", 409)
        if body.reference in t_book.used_references():
            raise WorkspaceError("冲销凭据号已存在，请填写唯一凭据号", 409)

        target = t_book.latest_by_transfer().get(body.transfer_id)
        if target is None:
            raise WorkspaceError("未找到指定内部调拨记录", 404)
        if target.status == "reversed":
            raise WorkspaceError("该内部调拨已被冲销，禁止重复冲销", 409)

        if (body.reversed_on or date.today()) < max(
                d for d in (target.transfer_date, target.outflow_booked_on, target.inflow_booked_on) if d):
            raise WorkspaceError("冲销日期不得早于调拨及已关联流水", 409)
        rev = InternalTransferEvent(
            transfer_id=target.transfer_id,
            kind="reverse",
            from_account_label=target.from_account_label,
            to_account_label=target.to_account_label,
            outflow_bank_entry_id=target.outflow_bank_entry_id,
            inflow_bank_entry_id=target.inflow_bank_entry_id,
            amount=target.amount,
            transfer_date=body.reversed_on or date.today(),
            outflow_booked_on=target.outflow_booked_on,
            inflow_booked_on=target.inflow_booked_on,
            status="reversed",
            reverses_event_id=target.event_id,
            operator=body.operator,
            reference=body.reference,
            note=body.reason,
            idempotency_key=body.idempotency_key,
        )
        next_ver = t_book.version + 1
        added = q(
            "INSERT INTO sg_internal_transfers(owner,version,body) VALUES (?,?,?) ON CONFLICT(owner,version) DO NOTHING",
            (space.owner, next_ver, rev.model_dump_json()),
        )
        if not added.rowcount:
            raise WorkspaceError("内部调拨并发冲突，请刷新后重试", 409)
        return {
            "company": space.company,
            "version": next_ver,
            "duplicate": False,
            "event": rev.model_dump(mode="json"),
        }


@consistent_report
def get_balances_view(
    space,
    *,
    as_of: date | None = None,
    include_fx: bool = True,
) -> dict[str, Any]:
    _company(space)
    day = as_of or date.today()
    fx_lookup = None
    with space.db.transaction() as q:
        a_book = _load_accounts(q, space.owner)
        t_book = _load_transfers(q, space.owner)
        c_book = cf_app._load_book(q, space.owner)
        b_book = recon_app._load_bank_entries(q, space.owner)
        if include_fx:
            try:
                from . import fx as fx_app
                fx_book = fx_app._load_rates(q, space.owner)
                fx_lookup = fx_book.lookup_tuple
            except ImportError:
                fx_lookup = None
    try:
        snap = build_multi_account_balances(
            company=space.company,
            as_of=day,
            account_book=a_book,
            transfer_book=t_book,
            cash_book=c_book,
            bank_book=b_book,
            fx_lookup=fx_lookup,
        )
    except (ValueError, CurrencyScopeError) as exc:
        raise WorkspaceError(str(exc), 400) from exc
    return snap.model_dump(mode="json")


@consistent_report
def get_multi_account_forecast_view(
    space,
    *,
    as_of: date | None = None,
    horizon_days: int = 7,
    account_label: str | None = None,
) -> dict[str, Any]:
    _company(space)
    if not 1 <= horizon_days <= 90:
        raise WorkspaceError("预测窗口天数须在 1 至 90 之间", 400)
    day = as_of or date.today()
    with space.db.transaction() as q:
        a_book = _load_accounts(q, space.owner)
        t_book = _load_transfers(q, space.owner)
        c_book = cf_app._load_book(q, space.owner)
        o_book = recon_app._load_open_items(q, space.owner)
        b_book = recon_app._load_bank_entries(q, space.owner)
        al_book = recon_app._load_allocations(q, space.owner)
    cal_snap = cal_app.build_snapshot(space, as_of=day, upcoming_days=horizon_days)
    snap = build_multi_account_forecast(
        company=space.company,
        start_date=day,
        horizon_days=horizon_days,
        account_book=a_book,
        transfer_book=t_book,
        cash_book=c_book,
        open_book=o_book,
        bank_book=b_book,
        alloc_book=al_book,
        held_requests=cal_snap.held_requests,
        filter_account_label=(account_label.strip() if account_label and account_label.strip() else None),
    )
    return snap.model_dump(mode="json")


__all__ = [
    "DDL",
    "_load_accounts",
    "_load_transfers",
    "get_balances_view",
    "get_multi_account_forecast_view",
    "list_accounts",
    "list_transfers",
    "record_transfer",
    "register_account",
    "reverse_transfer",
]
