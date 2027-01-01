"""月结工作底稿版本存储、历史版本对比、冲销差异说明与受权导出服务（SG-36）。

硬约束：
1. 严格按企业 owner 隔离；访客 403；生成保存需 register 权限（cashier/solo），导出需 export 权限（admin/auditor/solo）。
2. 按 (owner, period, version) 不可变追加保存 `sg_close_workpapers`，历史版本绝不静默覆盖。
3. 复用 SG-17 月结检查、SG-19 预算偏差、SG-29 应付子账、SG-33 多账户与调拨、SG-34 汇率折算，绝不伪造总账利润或三大报表。
"""
from __future__ import annotations

import csv
from datetime import date, datetime, timezone, timedelta
from decimal import Decimal
import io
from typing import Any

from ..contracts.money import Money, q2
from ..contracts.workpaper import (
    CloseWorkpaperSnapshot,
    WorkpaperComparison,
    WorkpaperFieldDiff,
    WorkpaperVersionMeta,
)
from ..match.budget_variance import build_budget_variance, management_budget
from ..match.closing import build_month_end_close, parse_period_bounds
from ..match.fx import valuate_balances_to_cny
from ..match.receivables import build_receivables_aging
from ..match.treasury import build_multi_account_balances
from . import (
    budgets as budget_app,
    calendar as cal_app,
    cashflow as cf_app,
    fx as fx_app,
    payables as ap_app,
    receivables as ar_app,
    reconciliation as recon_app,
    treasury as tr_app,
)
from .report_snapshot import consistent_report
from .workspace import WorkspaceError

DDL = (
    """CREATE TABLE IF NOT EXISTS sg_close_workpapers (
        owner TEXT NOT NULL REFERENCES sg_accounts(id),
        period TEXT NOT NULL,
        version INTEGER NOT NULL,
        body TEXT NOT NULL,
        PRIMARY KEY(owner, period, version))""",
)

D0 = Decimal("0.00")


def _company(space) -> None:
    if not space.company:
        raise WorkspaceError("月结工作底稿与管理报表仅限已登录企业", 403)


def _lock(q, space) -> None:
    if space.db.url:
        q("SELECT id FROM sg_accounts WHERE id=? FOR UPDATE", (space.owner,)).fetchone()


def _load_versions(q, owner: str, period: str) -> list[CloseWorkpaperSnapshot]:
    rows = q(
        "SELECT version,body FROM sg_close_workpapers WHERE owner=? AND period=? ORDER BY version",
        (owner, period),
    ).fetchall()
    return [CloseWorkpaperSnapshot.model_validate_json(b) for _, b in rows]


def _build_snapshot(
    space,
    *,
    period: str,
    as_of: date,
    version: int,
    saved: bool,
    created_by: str,
    reference: str,
    note: str = "",
    idempotency_key: str | None = None,
) -> CloseWorkpaperSnapshot:
    try:
        p_start, p_end = parse_period_bounds(period)
    except ValueError as exc:
        raise WorkspaceError(str(exc), 400) from exc

    cutoff = min(as_of, p_end)
    if cutoff < p_start:
        raise WorkspaceError("截止日早于所选会计期间")

    with space.db.transaction() as q:
        a_book = tr_app._load_accounts(q, space.owner)
        t_book = tr_app._load_transfers(q, space.owner)
        c_book = cf_app._load_book(q, space.owner)
        o_book = recon_app._load_open_items(q, space.owner)
        b_book = recon_app._load_bank_entries(q, space.owner)
        al_book = recon_app._load_allocations(q, space.owner)
        d_book = recon_app._load_decisions(q, space.owner)
        ar_book = ar_app._load_book(q, space.owner)
        fx_book = fx_app._load_rates(q, space.owner)
        conv_book = fx_app._load_conversions(q, space.owner)

    budget_book = budget_app.read(space)
    cal_snap = cal_app.build_snapshot(space, as_of=cutoff, upcoming_days=14)

    # 1. 月度资金变动表（复用 SG-33 + SG-34）
    bal_end = build_multi_account_balances(
        company=space.company, as_of=cutoff, account_book=a_book, transfer_book=t_book,
        cash_book=c_book, bank_book=b_book, fx_lookup=fx_book.lookup_tuple,
    )
    prior = {}
    if p_start > date.min:
        before = build_multi_account_balances(company=space.company, as_of=p_start-timedelta(days=1),
            account_book=a_book, transfer_book=t_book, cash_book=c_book, bank_book=b_book)
        prior = {a.account_label: a.closing_balance for a in before.accounts
                 if a.opening_as_of or a.entry_count}
    bank_cut = b_book.through(cutoff)
    transfers = t_book.through(cutoff)
    internal_ids = transfers.active_bank_entry_ids()
    movements = []
    ext_in = ext_out = D0
    for a in bal_end.accounts:
        row = a.model_dump(mode="json")
        month = {k:D0 for k in ("external_inflow", "external_outflow", "internal_transfer_in", "internal_transfer_out")}
        entries = [e for e in bank_cut.matchable_entries()
                   if e.account_label == a.account_label and e.booked_on >= p_start]
        for entry in entries:
            key = ("internal_transfer_" + entry.direction.removesuffix("flow")
                   if entry.entry_id in internal_ids else "external_" + entry.direction)
            month[key] += entry.amount.amount
        if a.currency == "CNY":
            ext_in += month["external_inflow"]
            ext_out += month["external_outflow"]
        month["total_inflow"] = month["external_inflow"] + month["internal_transfer_in"]
        month["total_outflow"] = month["external_outflow"] + month["internal_transfer_out"]
        net = month["total_inflow"] - month["total_outflow"]
        start_bal = prior.get(a.account_label, D0)
        # Only a start-of-month, pre-booking opening can stand in for an absent prior balance.
        if a.account_label not in prior:
            snapshots = [b for b in c_book.opening_balances if b.account_label == a.account_label
                         and b.as_of == p_start and b.balance_timing == "start_of_day"]
            if snapshots:
                start_bal = snapshots[0].balance_amount
        month["opening_balance"] = start_bal
        month["balance_adjustment"] = a.closing_balance - start_bal - net
        row.update({k:format(v, ".2f") for k,v in month.items()}, entry_count=len(entries),
                   period_start=p_start.isoformat(), bank_entry_ids=[e.entry_id for e in entries])
        movements.append(row)
    cash_movement = {
        "period": period,
        "as_of": cutoff.isoformat(),
        "totals_by_currency": bal_end.totals_by_currency,
        "cny_only_closing_balance": format(bal_end.cny_only_total_balance, ".2f"),
        "cny_external_inflow": format(ext_in, ".2f"),
        "cny_external_outflow": format(ext_out, ".2f"),
        "cny_paired_transfer_net": format(bal_end.cny_paired_transfer_net, ".2f"),
        "cny_in_transit_net": format(bal_end.cny_in_transit_net, ".2f"),
        "consolidated_cny_available": bal_end.consolidated_cny_available,
        "consolidated_cny_total": format(bal_end.consolidated_cny_total, ".2f") if bal_end.consolidated_cny_total is not None else None,
        "accounts": movements,
    }

    # 2. 应收余额表（按截止日回放期初、本期新增、本期净核销、期末）
    o_cut = o_book.through(cutoff)
    al_cut = al_book.through(cutoff)
    ar_snap = build_receivables_aging(o_cut, al_cut, ar_book, as_of=cutoff)
    ar_opening = D0
    ar_add = D0
    ar_net_alloc = D0
    by_alloc_id = al_cut.by_id()
    ar_alloc_by_item: dict[str, list[tuple[date, Decimal]]] = {}
    for a in al_cut.allocations:
        orig = by_alloc_id.get(a.reverses_allocation_id, a)
        eff_day = max(a.decided_on, orig.decided_on)
        ar_alloc_by_item.setdefault(a.open_item_id, []).append((eff_day, a.signed_amount))
    ar_rows: list[dict[str, Any]] = []
    for it in sorted(o_cut.items, key=lambda x: (x.due_on, x.source_ref)):
        if it.direction != "receivable" or it.original_amount.currency != "CNY":
            continue
        op = it.original_amount.amount if it.issued_on < p_start else D0
        ad = it.original_amount.amount if it.issued_on >= p_start else D0
        na = D0
        for eff_day, s_amt in ar_alloc_by_item.get(it.item_id, ()):
            d_eff = max(it.issued_on, eff_day)
            if d_eff < p_start:
                op = q2(op - s_amt)
            else:
                na = q2(na + s_amt)
        cl = q2(op + ad - na)
        ar_opening = q2(ar_opening + op)
        ar_add = q2(ar_add + ad)
        ar_net_alloc = q2(ar_net_alloc + na)
        ar_rows.append({
            "item_id": it.item_id, "counterparty": it.counterparty, "source_ref": it.source_ref,
            "opening": format(op, ".2f"), "additions": format(ad, ".2f"),
            "net_allocated": format(na, ".2f"), "closing": format(cl, ".2f"),
            "carry_forward_allowed": cl > D0,
        })
    ar_closing = q2(ar_opening + ar_add - ar_net_alloc)
    receivables_report = {
        "period": period, "as_of": cutoff.isoformat(),
        "opening_total": format(ar_opening, ".2f"),
        "additions_total": format(ar_add, ".2f"),
        "net_allocated_total": format(ar_net_alloc, ".2f"),
        "closing_total": format(ar_closing, ".2f"),
        "overdue_total": format(ar_snap.total_overdue.amount, ".2f"),
        "disputed_total": format(ar_snap.total_disputed.amount, ".2f"),
        "items": ar_rows,
    }

    # 3. 应付余额表（复用 SG-29 payables.statement；若含外币应付则单列，不崩溃）
    ap_foreign_items: list[dict[str, Any]] = []
    ap_stmt = ap_app.statement(space, p_start, cutoff)
    ap_open = q2(sum((Decimal(s["opening"]) for s in ap_stmt["statements"]), D0))
    ap_add = q2(sum((Decimal(s["additions"]) for s in ap_stmt["statements"]), D0))
    ap_cred = q2(sum((Decimal(s["credits"]) for s in ap_stmt["statements"]), D0))
    ap_alloc = q2(sum((Decimal(s["net_allocated"]) for s in ap_stmt["statements"]), D0))
    ap_close = q2(sum((Decimal(s["closing"]) for s in ap_stmt["statements"]), D0))
    payables_report = {
        "period": period, "as_of": cutoff.isoformat(),
        "opening_total": format(ap_open, ".2f"),
        "net_additions_total": format(ap_add, ".2f"),
        "credits_total": format(ap_cred, ".2f"),
        "net_allocated_total": format(ap_alloc, ".2f"),
        "closing_total": format(ap_close, ".2f"),
        "statements": ap_stmt["statements"],
        "items": ap_stmt["items"],
        "foreign_currency_items": ap_foreign_items,
    }

    # 4. 预算执行表（复用 SG-19）
    bv = management_budget(budget_book, company=space.company, as_of=cutoff)
    budget_report = bv.model_dump(mode="json")
    budget_report["all_scope_lines"] = build_budget_variance(
        budget_book, company=space.company, as_of=cutoff).model_dump(mode="json")["lines"]

    # 5. 银行流水核对表 & 6. 月结检查（复用 SG-17 build_month_end_close）
    close_snap = build_month_end_close(
        company=space.company, period=period, as_of=cutoff,
        open_book=o_cut, bank_book=transfers.external_entries(bank_cut), alloc_book=al_cut,
        dec_book=d_book.through(cutoff), ar_book=ar_book, held_requests=cal_snap.held_requests,
    )
    bank_cut = transfers.external_entries(bank_cut)
    period_reversals = [
        a for a in al_cut.allocations
        if a.kind == "reverse" and p_start <= a.decided_on <= cutoff
    ]
    tr_reversals = [
        e for e in t_book.through(cutoff).events
        if e.kind == "reverse" and p_start <= e.transfer_date <= cutoff
    ]
    bank_recon_report = {
        "period": period, "as_of": cutoff.isoformat(),
        "matchable_count": len(bank_cut.matchable_entries()),
        "pending_identity_count": len(bank_cut.manual_review_entries()),
        "unmatched_bank_total": format(close_snap.unmatched_bank_total.amount, ".2f"),
        "active_allocations_count": sum(1 for a in al_cut.allocations if a.kind == "allocate" and a.allocation_id not in al_cut.reversed_ids()),
        "period_reversal_count": len(period_reversals),
        "period_reversal_amount": format(q2(sum((a.amount.amount for a in period_reversals), D0)), ".2f"),
    }

    # 7. 内部调拨核对
    transfer_report = {
        "paired_count": len(bal_end.paired_transfers),
        "paired_volume_cny": format(bal_end.cny_paired_transfer_volume, ".2f"),
        "paired_net_cny": format(bal_end.cny_paired_transfer_net, ".2f"),
        "in_transit_count": len(bal_end.in_transit_transfers),
        "in_transit_net_cny": format(bal_end.cny_in_transit_net, ".2f"),
        "paired_transfers": [r.model_dump(mode="json") for r in bal_end.paired_transfers],
        "in_transit_transfers": [r.model_dump(mode="json") for r in bal_end.in_transit_transfers],
    }

    # 8. 外币余额与折算说明（复用 SG-34）
    fx_items = [(a.account_label, Money(amount=a.closing_balance, currency=a.currency)) for a in bal_end.accounts]
    fx_val = valuate_balances_to_cny(
        company=space.company, as_of=cutoff, items=fx_items,
        rate_book=fx_book, confirmed_conversions_count=sum(c.confirmed_on <= cutoff for c in conv_book.conversions),
    )
    fx_report = fx_val.model_dump(mode="json")

    # 9. 未结差异表（汇总阻断项 + 单边未达调拨 + 缺汇率告警）
    variance_rows: list[dict[str, Any]] = [c.model_dump(mode="json") for c in close_snap.checklist if c.disposition != "carry_forward_allowed"]
    for tr in bal_end.in_transit_transfers:
        variance_rows.append({
            "kind": "in_transit_internal_transfer",
            "disposition": "blocking_close",
            "source_ref": tr.transfer_id,
            "counterparty": f"{tr.from_account_label} -> {tr.to_account_label}",
            "amount": tr.amount.model_dump(mode="json"),
            "owner_role": "出纳 / 资金复核",
            "dependency": "等待另一侧银行流水入账并完成调拨配对",
            "next_action": f"核对单边未达调拨 {tr.transfer_id}（{tr.effective_status_as_of}）",
        })
    for cur in fx_val.missing_rate_currencies:
        variance_rows.append({
            "kind": "missing_fx_rate",
            "disposition": "blocking_close",
            "source_ref": f"FX-{cur}-{period}",
            "counterparty": f"{cur}/CNY",
            "amount": {"amount": bal_end.totals_by_currency.get(cur, "0.00"), "currency": cur},
            "owner_role": "财务复核 / 资金专员",
            "dependency": f"截至 {cutoff.isoformat()} 的 {cur}/CNY 有效合成汇率快照",
            "next_action": f"登记 {cur}/CNY 汇率快照后重新生成月结底稿",
        })
    open_variance_report = {
        "total_variance_count": len(variance_rows),
        "blocking_close_count": close_snap.blocking_count + len(bal_end.in_transit_transfers) + len(fx_val.missing_rate_currencies),
        "needs_evidence_count": close_snap.needs_evidence_count,
        "missing_fx_currencies": list(fx_val.missing_rate_currencies),
        "items": variance_rows,
    }

    # 10. 冲销影响明细
    reversals_out: list[dict[str, Any]] = []
    for a in period_reversals:
        reversals_out.append({
            "kind": "allocation_reversal",
            "id": a.allocation_id,
            "reverses_id": a.reverses_allocation_id,
            "decided_on": a.decided_on.isoformat(),
            "amount": format(a.amount.amount, ".2f"),
            "reference": a.reference,
            "explanation": f"冲销原核销 {a.reverses_allocation_id}，恢复未结余额 ¥{a.amount.amount:.2f}（{a.evidence_note}）",
        })
    for e in tr_reversals:
        reversals_out.append({
            "kind": "internal_transfer_reversal",
            "id": e.event_id,
            "reverses_id": e.reverses_event_id,
            "decided_on": e.transfer_date.isoformat(),
            "amount": format(e.amount.amount, ".2f"),
            "reference": e.reference,
            "explanation": f"冲销内部调拨 {e.transfer_id}（{e.from_account_label} -> {e.to_account_label}），释放原流水配对（{e.note}）",
        })

    # 11. 不可计算会计指标边界（SG-17 4 项 + 资产负债表总资产/净资产与权责营业收入，绝不伪造三大财务报表）
    uncomputable = [m.model_dump(mode="json") for m in close_snap.management_metrics]
    uncomputable.extend([
        {
            "metric_id": "accrual_revenue",
            "name": "权责发生制营业收入",
            "status": "uncomputable_missing_accounting_basis",
            "value": None,
            "missing_dependencies": ["收入确认政策与履约进度台账", "已过账主营业务收入总账科目"],
            "explanation": "资金回款不等于会计收入，缺少收入确认与总账过账依据，暂不可计算。",
        },
        {
            "metric_id": "balance_sheet_net_assets",
            "name": "资产负债表总资产与所有者权益",
            "status": "uncomputable_missing_accounting_basis",
            "value": None,
            "missing_dependencies": ["完整会计科目表与复式记账总账试算平衡表", "存货、固定资产折旧、实收资本与未分配利润科目"],
            "explanation": "当前未建立完整复式记账总账体系，绝不伪造资产负债表或三大财务报表，标记为暂不可计算。",
        },
    ])

    ready = (
        close_snap.ready_for_close_review
        and len(bal_end.in_transit_transfers) == 0
        and len(fx_val.missing_rate_currencies) == 0
    )

    meta = WorkpaperVersionMeta(
        period=period,
        version=version,
        as_of=cutoff,
        saved=saved,
        created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        created_by=created_by,
        reference=reference,
        note=note,
        idempotency_key=idempotency_key,
        source_versions={
            "accounts": a_book.version,
            "transfers": t_book.version,
            "cashflow": c_book.version,
            "open_items": o_book.version,
            "bank_entries": b_book.version,
            "allocations": al_book.version,
            "budgets": budget_book.version,
            "fx_rates": fx_book.version,
            "fx_conversions": conv_book.version,
            "receivables": ar_book.version,
            "decisions": d_book.version,
            "invoice_credits": len(al_book.credits),
        },
    )

    return CloseWorkpaperSnapshot(
        company=space.company,
        meta=meta,
        ready_for_close_review=ready,
        cash_movement_report=cash_movement,
        receivables_balance_report=receivables_report,
        payables_balance_report=payables_report,
        budget_execution_report=budget_report,
        bank_reconciliation_report=bank_recon_report,
        open_variance_report=open_variance_report,
        internal_transfer_report=transfer_report,
        fx_translation_report=fx_report,
        month_end_close_check=close_snap.model_dump(mode="json"),
        reversal_impacts=tuple(reversals_out),
        uncomputable_accounting_metrics=tuple(uncomputable),
        notes=(
            "月结工作底稿按会计期间不可变保存版本（formal_close_executed=false），历史版本永不被静默覆盖。",
            "未接入完整会计科目、复式记账与总账过账前，利润、权责收入与资产负债表指标明确标注暂不可计算，绝不伪造三大报表。",
        ),
    )


@consistent_report
def generate_workpaper(space, body) -> dict[str, Any]:
    """生成并不可变保存指定期间的新版本月结工作底稿。"""
    _company(space)
    try:
        _, p_end = parse_period_bounds(body.period)
    except ValueError as exc:
        raise WorkspaceError(str(exc), 400) from exc
    day = body.as_of or p_end
    cutoff = min(day, p_end)

    with space.db.transaction() as q:
        _lock(q, space)
        existing = _load_versions(q, space.owner, body.period)
        if body.idempotency_key:
            for prev in existing:
                if prev.meta.idempotency_key == body.idempotency_key:
                    if (prev.meta.period == body.period and prev.meta.as_of == cutoff
                            and prev.meta.reference == body.reference and prev.meta.note == body.note
                            and prev.meta.created_by == body.operator):
                        return {"company": space.company, "duplicate": True, "workpaper": prev.model_dump(mode="json")}
                    raise WorkspaceError("幂等键已绑定其他期间或截止日的月结底稿", 409)
        if any(prev.meta.reference == body.reference for prev in existing):
            raise WorkspaceError("该期间已存在相同底稿凭据号，请填写唯一凭据号", 409)
        next_ver = (existing[-1].meta.version + 1) if existing else 1
        snap = _build_snapshot(
            space, period=body.period, as_of=day, version=next_ver, saved=True,
            created_by=body.operator, reference=body.reference, note=body.note,
            idempotency_key=body.idempotency_key,
        )
        added = q(
            "INSERT INTO sg_close_workpapers(owner,period,version,body) VALUES (?,?,?,?) ON CONFLICT(owner,period,version) DO NOTHING",
            (space.owner, body.period, next_ver, snap.model_dump_json()),
        )
        if not added.rowcount:
            raise WorkspaceError("月结工作底稿并发冲突，请刷新后重试", 409)
    return {"company": space.company, "duplicate": False, "workpaper": snap.model_dump(mode="json")}


@consistent_report
def get_workpapers(space, *, period: str, version: int | None = None, as_of: date | None = None) -> dict[str, Any]:
    """读取指定期间的已保存版本列表与选定版本（无已保存版本时返回只读实时预览 saved=False）。"""
    _company(space)
    try:
        _, p_end = parse_period_bounds(period)
    except ValueError as exc:
        raise WorkspaceError(str(exc), 400) from exc

    with space.db.transaction() as q:
        saved = _load_versions(q, space.owner, period)
    metas = [w.meta.model_dump(mode="json") for w in saved]

    if version is not None:
        hit = next((w for w in saved if w.meta.version == version), None)
        if hit is None:
            raise WorkspaceError(f"未找到期间 {period} 的第 {version} 版月结底稿", 404)
        return {"company": space.company, "period": period, "versions": metas, "workpaper": hit.model_dump(mode="json")}

    if saved and as_of is None:
        return {"company": space.company, "period": period, "versions": metas, "workpaper": saved[-1].model_dump(mode="json")}

    preview = _build_snapshot(
        space, period=period, as_of=as_of or p_end, version=0, saved=False,
        created_by=space.actor or "preview", reference="LIVE-PREVIEW",
    )
    return {"company": space.company, "period": period, "versions": metas, "workpaper": preview.model_dump(mode="json")}


def compare_workpapers(space, *, period: str, from_version: int, to_version: int) -> dict[str, Any]:
    """对比同一期间两个已保存不可变月结工作底稿版本，输出金额变动与冲销差异说明。"""
    _company(space)
    try:
        parse_period_bounds(period)
    except ValueError as exc:
        raise WorkspaceError(str(exc), 400) from exc
    if from_version < 1 or to_version < 1:
        raise WorkspaceError("对比版本号须为正整数", 400)

    with space.db.transaction() as q:
        saved = {w.meta.version: w for w in _load_versions(q, space.owner, period)}
    w1 = saved.get(from_version)
    w2 = saved.get(to_version)
    if w1 is None or w2 is None:
        raise WorkspaceError("未找到指定对比版本的月结工作底稿", 404)

    probes = (
        ("cash_movement", "cny_only_closing_balance", w1.cash_movement_report["cny_only_closing_balance"], w2.cash_movement_report["cny_only_closing_balance"], True, "人民币资金期末余额变动"),
        ("receivables", "closing_total", w1.receivables_balance_report["closing_total"], w2.receivables_balance_report["closing_total"], True, "应收期末余额变动"),
        ("payables", "closing_total", w1.payables_balance_report["closing_total"], w2.payables_balance_report["closing_total"], True, "应付期末余额变动"),
        ("bank_recon", "unmatched_bank_total", w1.bank_reconciliation_report["unmatched_bank_total"], w2.bank_reconciliation_report["unmatched_bank_total"], True, "未达未核销银行流水金额变动"),
        ("bank_recon", "period_reversal_amount", w1.bank_reconciliation_report["period_reversal_amount"], w2.bank_reconciliation_report["period_reversal_amount"], True, "当期核销冲销金额变动"),
        ("transfers", "in_transit_net_cny", w1.internal_transfer_report["in_transit_net_cny"], w2.internal_transfer_report["in_transit_net_cny"], True, "单边未达内部调拨净额变动"),
        ("open_variance", "blocking_close_count", str(w1.open_variance_report["blocking_close_count"]), str(w2.open_variance_report["blocking_close_count"]), False, "阻断关账项数量变动"),
        ("close_check", "ready_for_close_review", str(w1.ready_for_close_review), str(w2.ready_for_close_review), False, "是否满足月末复核条件变动"),
    )
    diffs: list[WorkpaperFieldDiff] = []
    for sec, fld, v1, v2, is_money, desc in probes:
        if v1 != v2:
            delta = format(q2(Decimal(v2) - Decimal(v1)), ".2f") if is_money else None
            diffs.append(WorkpaperFieldDiff(section=sec, field=fld, from_value=v1, to_value=v2, delta=delta, explanation=desc))

    # Compare every report section, even when two different source versions round to the same sum.
    sections = {"cash_movement":"cash_movement_report", "receivables":"receivables_balance_report",
        "payables":"payables_balance_report", "budget":"budget_execution_report",
        "bank_recon":"bank_reconciliation_report", "transfers":"internal_transfer_report",
        "open_variance":"open_variance_report", "fx":"fx_translation_report",
        "close_check":"month_end_close_check"}
    for key, attr in sections.items():
        left, right = getattr(w1, attr), getattr(w2, attr)
        for field in sorted(left.keys() | right.keys()):
            x, y = left.get(field), right.get(field)
            if x == y or any(d.section == key and d.field == field for d in diffs):
                continue
            def describe(value):
                if isinstance(value, (dict, list)):
                    return f"{len(value)} 项"
                return str(value)
            explanation = "本节明细变化，请对照两版原始记录"
            if isinstance(x, list) and isinstance(y, list):
                indices = [str(i+1) for i in range(max(len(x), len(y))) if x[i:i+1] != y[i:i+1]]
                explanation = "变动行 " + "、".join(indices[:20])
            diffs.append(WorkpaperFieldDiff(section=key, field=field, from_value=describe(x),
                         to_value=describe(y), explanation=explanation))
    old_rev_ids = {r["id"] for r in w1.reversal_impacts}
    new_revs = tuple(r for r in w2.reversal_impacts if r["id"] not in old_rev_ids)
    rev_summary = (
        f"v{from_version} 至 v{to_version} 新增 {len(new_revs)} 笔冲销记录（影响核销或内部调拨余额）"
        if new_revs else f"v{from_version} 至 v{to_version} 无新增冲销记录"
    )
    comp = WorkpaperComparison(
        company=space.company, period=period, from_version=from_version, to_version=to_version,
        from_as_of=w1.meta.as_of, to_as_of=w2.meta.as_of,
        diffs=tuple(diffs), new_reversals=new_revs, reversal_summary=rev_summary,
        identical=(len(diffs) == 0 and len(new_revs) == 0),
    )
    return comp.model_dump(mode="json")


def export_workpaper_csv(space, *, period: str, version: int | None = None, as_of: date | None = None) -> tuple[str, str]:
    """受权限控制的月结工作底稿 CSV 导出（仅 admin / auditor / solo 允许）。"""
    data = get_workpapers(space, period=period, version=version, as_of=as_of)
    wp = data["workpaper"]
    buf = io.StringIO()
    writer = csv.writer(buf)
    from ..sensitive import csv_label as safe
    writer.writerow(["报表分节", "项目", "原币/币种", "金额/数值", "说明"])
    writer.writerow(["底稿元数据", "期间/版本/截止日", "—", f"{wp['meta']['period']} v{wp['meta']['version']} ({wp['meta']['as_of']})", f"formal_close_executed={wp['formal_close_executed']}"])
    for acct in wp["cash_movement_report"]["accounts"]:
        writer.writerow(["月度资金变动表", safe(acct["account_label"]), acct["currency"], acct["closing_balance"], f"期初 {acct['opening_balance']} / 调整 {acct.get('balance_adjustment', '旧版未列')} / 外部入 {acct['external_inflow']} / 外部出 {acct['external_outflow']} / 折人民币 {acct['cny_equivalent'] or '缺汇率'}"])
    writer.writerow(["应收余额表", "期末应收合计", "CNY", wp["receivables_balance_report"]["closing_total"], f"期初 {wp['receivables_balance_report']['opening_total']} / 新增 {wp['receivables_balance_report']['additions_total']} / 净核销 {wp['receivables_balance_report']['net_allocated_total']}"])
    writer.writerow(["应付余额表", "期末应付合计", "CNY", wp["payables_balance_report"]["closing_total"], f"期初 {wp['payables_balance_report']['opening_total']} / 净新增 {wp['payables_balance_report']['net_additions_total']} / 净核销 {wp['payables_balance_report']['net_allocated_total']}"])
    writer.writerow(["预算执行表", "总占用/总限额", "CNY", f"{wp['budget_execution_report']['total_utilized']['amount']} / {wp['budget_execution_report']['total_limit']['amount']}", f"超支 {wp['budget_execution_report']['over_budget_count']} / 预警 {wp['budget_execution_report']['warning_count']}"])
    writer.writerow(["银行流水核对表", "未达未核销总额", "CNY", wp["bank_reconciliation_report"]["unmatched_bank_total"], f"冲销 {wp['bank_reconciliation_report']['period_reversal_count']} 笔（¥{wp['bank_reconciliation_report']['period_reversal_amount']}）"])
    writer.writerow(["内部调拨核对", "成对净额 / 单边未达", "CNY", f"{wp['internal_transfer_report']['paired_net_cny']} / {wp['internal_transfer_report']['in_transit_net_cny']}", f"成对 {wp['internal_transfer_report']['paired_count']} 笔 / 未达 {wp['internal_transfer_report']['in_transit_count']} 笔"])
    for row in wp["fx_translation_report"]["rows"]:
        writer.writerow(["汇率折算", safe(row["label"]), row["original_amount"]["currency"],
                         row["converted_cny"] or "缺汇率",
                         f"原币 {row['original_amount']['amount']} / 汇率 {row['applied_rate']} / {row['rate_date']} / {row['rate_source']} / {row['rate_source_version']}"])
    for row in wp["open_variance_report"]["items"]:
        amount = row.get("amount") or {}
        writer.writerow(["未结差异", safe(row.get("source_ref")), amount.get("currency"),
                         amount.get("amount"), safe(row.get("next_action"))])
    for m in wp["uncomputable_accounting_metrics"]:
        writer.writerow(["不可计算会计指标", m["name"], "—", "无法计算", m["explanation"]])
    fname = f"spendguard-workpaper-{period}-v{wp['meta']['version']}.csv"
    return fname, "\ufeff" + buf.getvalue()


__all__ = [
    "DDL",
    "compare_workpapers",
    "export_workpaper_csv",
    "generate_workpaper",
    "get_workpapers",
]
