"""企业多币种合成汇率快照与不可变折算记录服务（SG-34）。

硬约束：
1. 仅使用合成汇率，绝不访问真实银行或外部接口。
2. 不可变追加存储 `sg_fx_rates` 与 `sg_fx_valuations`，历史已确认折算不因新汇率改写。
3. 严格企业隔离、访客 403、五岗权限保护、乐观锁 + 幂等键 + PG FOR UPDATE。
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from ..contracts.fx import (
    ConfirmedFxBook,
    ConfirmedFxConversion,
    FxRateBook,
    FxRateSnapshot,
    exact_rate,
    q6,
)
from ..contracts.money import CurrencyScopeError, Money, exact_amount
from ..match.fx import convert_to_cny, valuate_balances_to_cny
from ..match.treasury import build_multi_account_balances
from . import cashflow as cf_app, reconciliation as recon_app, treasury as tr_app
from .report_snapshot import consistent_report
from .workspace import WorkspaceError

DDL = (
    """CREATE TABLE IF NOT EXISTS sg_fx_rates (
        owner TEXT NOT NULL REFERENCES sg_accounts(id),
        version INTEGER NOT NULL,
        body TEXT NOT NULL,
        PRIMARY KEY(owner, version))""",
    """CREATE TABLE IF NOT EXISTS sg_fx_valuations (
        owner TEXT NOT NULL REFERENCES sg_accounts(id),
        version INTEGER NOT NULL,
        body TEXT NOT NULL,
        PRIMARY KEY(owner, version))""",
)


def _company(space) -> None:
    if not space.company:
        raise WorkspaceError("企业多币种与汇率快照仅限已登录企业", 403)


def _lock(q, space) -> None:
    if space.db.url:
        q("SELECT id FROM sg_accounts WHERE id=? FOR UPDATE", (space.owner,)).fetchone()


def _load_rates(q, owner: str) -> FxRateBook:
    rows = q(
        "SELECT version,body FROM sg_fx_rates WHERE owner=? ORDER BY version",
        (owner,),
    ).fetchall()
    return FxRateBook(
        version=rows[-1][0] if rows else 0,
        rates=tuple(FxRateSnapshot.model_validate_json(b) for _, b in rows),
    )


def _load_conversions(q, owner: str) -> ConfirmedFxBook:
    rows = q(
        "SELECT version,body FROM sg_fx_valuations WHERE owner=? ORDER BY version",
        (owner,),
    ).fetchall()
    return ConfirmedFxBook(
        version=rows[-1][0] if rows else 0,
        conversions=tuple(ConfirmedFxConversion.model_validate_json(b) for _, b in rows),
    )


def list_rates(space, *, as_of: date | None = None) -> dict[str, Any]:
    _company(space)
    day = as_of or date.today()
    with space.db.transaction() as q:
        book = _load_rates(q, space.owner)
    effective: dict[str, dict[str, Any]] = {}
    for cur in ("USD", "EUR", "HKD", "JPY"):
        snap = book.lookup(cur, day)  # type: ignore[arg-type]
        if snap is not None:
            effective[cur] = snap.model_dump(mode="json")
    return {
        "company": space.company,
        "as_of": day.isoformat(),
        "version": book.version,
        "effective_rates": effective,
        "history": [r.model_dump(mode="json") for r in book.rates],
    }


def record_rate(space, body) -> dict[str, Any]:
    """追加一条不可变合成汇率快照。"""
    _company(space)
    try:
        r_val = exact_rate(Decimal(body.rate.strip()))
    except (InvalidOperation, ValueError) as exc:
        raise WorkspaceError(f"汇率格式无效：{exc}", 400) from exc
    if body.base_currency == "CNY":
        raise WorkspaceError("人民币本位币恒为 1.000000，无需登记 CNY 汇率", 400)

    with space.db.transaction() as q:
        _lock(q, space)
        book = _load_rates(q, space.owner)
        if body.idempotency_key:
            prev = book.by_idem().get(body.idempotency_key)
            if prev is not None:
                if (
                    prev.base_currency == body.base_currency
                    and prev.rate == r_val
                    and prev.rate_date == body.rate_date
                    and prev.source == body.source
                    and prev.source_version == body.source_version
                    and (prev.operator, prev.reference, prev.note) == (body.operator, body.reference, body.note)
                ):
                    return {
                        "company": space.company,
                        "version": book.version,
                        "duplicate": True,
                        "rate": prev.model_dump(mode="json"),
                    }
                raise WorkspaceError("幂等键已绑定其他汇率快照，禁止复用", 409)
        if book.version != body.version:
            raise WorkspaceError("汇率快照台账版本已更新，请刷新后重试", 409)
        if body.reference in book.used_references():
            raise WorkspaceError("汇率凭据号已存在，请填写唯一凭据号", 409)

        snap = FxRateSnapshot(
            base_currency=body.base_currency,
            rate=r_val,
            rate_date=body.rate_date,
            source=body.source,
            source_version=body.source_version,
            operator=body.operator,
            reference=body.reference,
            note=body.note,
            idempotency_key=body.idempotency_key,
        )
        next_ver = book.version + 1
        added = q(
            "INSERT INTO sg_fx_rates(owner,version,body) VALUES (?,?,?) ON CONFLICT(owner,version) DO NOTHING",
            (space.owner, next_ver, snap.model_dump_json()),
        )
        if not added.rowcount:
            raise WorkspaceError("汇率快照并发冲突，请刷新后重试", 409)
        return {
            "company": space.company,
            "version": next_ver,
            "duplicate": False,
            "rate": snap.model_dump(mode="json"),
        }


def convert_and_confirm(space, body) -> dict[str, Any]:
    """按截至日合成汇率折算金额；persist=True 时落盘不可变历史折算快照（后续新汇率不改写）。"""
    _company(space)
    try:
        amt = exact_amount(Decimal(body.amount.strip()))
    except (InvalidOperation, ValueError) as exc:
        raise WorkspaceError(f"原币金额格式无效：{exc}", 400) from exc
    if amt <= 0:
        raise WorkspaceError("折算金额须为正数", 400)
    money = Money(amount=amt, currency=body.currency)
    day = body.as_of or date.today()

    with space.db.transaction() as q:
        if body.persist:
            _lock(q, space)
        rate_book = _load_rates(q, space.owner)
        conv_book = _load_conversions(q, space.owner)
        if body.persist and body.idempotency_key:
            prev = conv_book.by_idem().get(body.idempotency_key)
            if prev is not None:
                if (
                    prev.source_ref == body.source_ref
                    and prev.original_amount == money
                    and prev.confirmed_on == day
                    and (prev.operator, prev.reference, prev.note) == (body.operator, body.reference, body.note)
                ):
                    return {
                        "company": space.company,
                        "version": conv_book.version,
                        "duplicate": True,
                        "persisted": True,
                        "conversion": prev.model_dump(mode="json"),
                    }
                raise WorkspaceError("幂等键已绑定其他折算确认记录", 409)
        try:
            cny_money, exact_8, diff_8, used_rate = convert_to_cny(money, as_of=day, rate_book=rate_book)
        except CurrencyScopeError as exc:
            raise WorkspaceError(str(exc), 409) from exc
        except (InvalidOperation, ValueError) as exc:
            raise WorkspaceError("折算金额超出可保存的人民币范围", 400) from exc

        conv = ConfirmedFxConversion(
            source_ref=body.source_ref,
            original_amount=money,
            applied_rate_id=used_rate.rate_id if used_rate else "CNY-BASE",
            applied_rate=used_rate.rate if used_rate else q6(Decimal("1")),
            rate_date=used_rate.rate_date if used_rate else day,
            rate_source=used_rate.source if used_rate else "本位币",
            rate_source_version=used_rate.source_version if used_rate else "v1",
            exact_cny=exact_8,
            converted_cny=cny_money,
            rounding_diff_cny=diff_8,
            confirmed_on=day,
            operator=body.operator,
            reference=body.reference,
            note=body.note,
            idempotency_key=body.idempotency_key,
        )
        if not body.persist:
            return {
                "company": space.company,
                "version": conv_book.version,
                "duplicate": False,
                "persisted": False,
                "conversion": conv.model_dump(mode="json"),
            }
        if conv_book.version != body.version:
            raise WorkspaceError("外币折算台账版本已更新，请刷新后重试", 409)
        if body.reference in conv_book.used_references():
            raise WorkspaceError("折算凭据号已存在，请填写唯一凭据号", 409)
        next_ver = conv_book.version + 1
        added = q(
            "INSERT INTO sg_fx_valuations(owner,version,body) VALUES (?,?,?) ON CONFLICT(owner,version) DO NOTHING",
            (space.owner, next_ver, conv.model_dump_json()),
        )
        if not added.rowcount:
            raise WorkspaceError("外币折算并发冲突，请刷新后重试", 409)
        return {
            "company": space.company,
            "version": next_ver,
            "duplicate": False,
            "persisted": True,
            "conversion": conv.model_dump(mode="json"),
        }


def list_conversions(space) -> dict[str, Any]:
    _company(space)
    with space.db.transaction() as q:
        book = _load_conversions(q, space.owner)
    return {
        "company": space.company,
        "version": book.version,
        "conversions": [c.model_dump(mode="json") for c in book.conversions],
    }


@consistent_report
def get_fx_summary(space, *, as_of: date | None = None) -> dict[str, Any]:
    """按截止日重算企业全部资金账户跨币种折算汇总、舍入差额与缺汇率告警。"""
    _company(space)
    day = as_of or date.today()
    with space.db.transaction() as q:
        rate_book = _load_rates(q, space.owner)
        conv_book = _load_conversions(q, space.owner)
        a_book = tr_app._load_accounts(q, space.owner)
        t_book = tr_app._load_transfers(q, space.owner)
        c_book = cf_app._load_book(q, space.owner)
        b_book = recon_app._load_bank_entries(q, space.owner)
    bal = build_multi_account_balances(
        company=space.company, as_of=day, account_book=a_book, transfer_book=t_book,
        cash_book=c_book, bank_book=b_book, fx_lookup=rate_book.lookup_tuple,
    )
    items = [(a.account_label, Money(amount=a.closing_balance, currency=a.currency)) for a in bal.accounts]
    snap = valuate_balances_to_cny(
        company=space.company,
        as_of=day,
        items=items,
        rate_book=rate_book,
        confirmed_conversions_count=sum(c.confirmed_on <= day for c in conv_book.conversions),
    )
    return snap.model_dump(mode="json")


__all__ = [
    "DDL",
    "_load_conversions",
    "_load_rates",
    "convert_and_confirm",
    "get_fx_summary",
    "list_conversions",
    "list_rates",
    "record_rate",
]
