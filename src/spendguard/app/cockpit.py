"""财务负责人驾驶舱只读聚合服务（SG-35）。

硬约束：
1. 全部指标由真实业务表与确定性规则按截止日 as_of 计算，绝不硬编码伪造数字。
2. 支持按日期（as_of）、账户（account_label）、部门（department）、供应商（supplier）筛选与逐笔下钻复算。
3. 无法归属指定部门或供应商的数据单独列示于 unattributed_items，绝不强行分摊。
4. 遵守企业严格隔离与服务端五岗权限。
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import Any

from ..contracts.cockpit import (
    CockpitDrilldownItem,
    CockpitOverviewSnapshot,
    CockpitReconciliationCheck,
)
from ..contracts.money import q2
from ..contracts.payees import PayeeRegistration, supplier_key
from ..match.budget_variance import build_budget_variance, management_budget
from ..match.receivables import build_receivables_aging
from ..match.treasury import build_multi_account_balances, build_multi_account_forecast
from . import (
    budgets as budget_app,
    calendar as cal_app,
    cashflow as cf_app,
    fx as fx_app,
    invoices as inv_app,
    ledger as ledger_app,
    obligations as ob_app,
    payees as payee_app,
    receivables as ar_app,
    reconciliation as recon_app,
    supplier_risk as risk_app,
    treasury as tr_app,
)
from .report_snapshot import consistent_report
from .workspace import WorkspaceError

D0 = Decimal("0.00")


def _company(space) -> None:
    if not space.company:
        raise WorkspaceError("财务负责人驾驶舱仅限已登录企业", 403)


def _ledger_history_as_of(q, owner: str, as_of: date):
    """按截止日回放企业付款账本，避免被后续更新为已付的新版本覆盖历史在途。"""
    rows = q(
        "SELECT version,as_of,body FROM sg_ledgers WHERE owner=? ORDER BY version",
        (owner,),
    ).fetchall()
    chosen = None
    for ver, row_as_of, body in rows:
        if date.fromisoformat(row_as_of) <= as_of:
            chosen = (ver, __import__("json").loads(body))
    if chosen is None:
        return 0, ()
    return chosen[0], tuple(chosen[1].get("records", ()))


def _discover_suppliers(
    q,
    owner: str,
    *,
    open_book=None,
    inv_rows=None,
    inv_hist=None,
    payee_suppliers=None,
    case_suppliers=None,
) -> dict[str, str]:
    """从各业务表中发现本企业全部出现过的供应商（规范化键 -> 展示名），优先复用事务内已加载数据。"""
    found: dict[str, str] = {}

    def add(name: str | None) -> None:
        clean = (name or "").strip()
        if not clean:
            return
        k = supplier_key(clean)
        found.setdefault(k, clean)

    p_sups = payee_suppliers if payee_suppliers is not None else [
        sup for (sup,) in q("SELECT DISTINCT supplier FROM sg_payees WHERE owner=?", (owner,)).fetchall()
    ]
    for sup in p_sups:
        add(sup)
    c_sups = case_suppliers if case_suppliers is not None else [
        sup for (sup,) in q("SELECT DISTINCT supplier FROM sg_supplier_cases WHERE owner=?", (owner,)).fetchall()
    ]
    for sup in c_sups:
        add(sup)
    rows_src = inv_rows if inv_rows is not None else inv_app.rows(q, owner)
    for row in rows_src:
        add(row["face"].get("supplier"))
    ob_src = open_book if open_book is not None else recon_app._load_open_items(q, owner)
    for item in ob_src.items:
        if item.direction == "payable":
            add(item.counterparty)
    hist_src = inv_hist if inv_hist is not None else inv_app.history(q, owner)
    for rec in hist_src:
        add(rec.supplier)
    return found


def _preload_supplier_risk_data(q, owner: str, as_of: date):
    """单事务预加载本企业供应商风险所需四表，消除按供应商循环的 N+1 扫描（绝不跨企业共享）。"""
    inv_rows = inv_app.rows(q, owner)
    inv_hist_all = inv_app.history(q, owner)
    inv_hist_as_of = inv_app.history(q, owner, as_of=as_of)
    payees_latest_by_sup: dict[str, dict[int, PayeeRegistration]] = defaultdict(dict)
    for sup, raw in q(
        "SELECT supplier,body FROM sg_payees WHERE owner=? ORDER BY supplier,version",
        (owner,),
    ).fetchall():
        entry = PayeeRegistration.model_validate_json(raw)
        payees_latest_by_sup[sup][entry.version] = entry
    payees_by_sup: dict[str, tuple[PayeeRegistration, ...]] = {
        sup: tuple(entries.values()) for sup, entries in payees_latest_by_sup.items()
    }
    cases_by_sup: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for sup, uid, raw in q(
        "SELECT supplier,case_id,body FROM sg_supplier_cases WHERE owner=? ORDER BY supplier,version",
        (owner,),
    ).fetchall():
        cases_by_sup[sup].append((uid, raw))
    return inv_rows, inv_hist_all, inv_hist_as_of, payees_by_sup, cases_by_sup


@consistent_report
def get_cockpit_overview(
    space,
    *,
    as_of: date | None = None,
    horizon_days: int = 7,
    account_label: str | None = None,
    department: str | None = None,
    supplier: str | None = None,
) -> dict[str, Any]:
    """构建财务负责人驾驶舱全量只读可下钻快照。"""
    return _build_cockpit_overview(
        space,
        as_of=as_of,
        horizon_days=horizon_days,
        account_label=account_label,
        department=department,
        supplier=supplier,
        preload_supplier_risk=True,
    )


def _build_cockpit_overview(
    space,
    *,
    as_of: date | None = None,
    horizon_days: int = 7,
    account_label: str | None = None,
    department: str | None = None,
    supplier: str | None = None,
    preload_supplier_risk: bool = True,
) -> dict[str, Any]:
    _company(space)
    if not 1 <= horizon_days <= 90:
        raise WorkspaceError("预测窗口天数须在 1 至 90 之间", 400)
    day = as_of or date.today()
    acct_f = account_label.strip() if account_label and account_label.strip() else None
    dept_f = department.strip() if department and department.strip() else None
    sup_f = supplier.strip() if supplier and supplier.strip() else None
    sup_f_key = supplier_key(sup_f) if sup_f else None

    unattributed: list[CockpitDrilldownItem] = []

    with space.db.transaction() as q:
        a_book = tr_app._load_accounts(q, space.owner)
        t_book = tr_app._load_transfers(q, space.owner)
        c_book = cf_app._load_book(q, space.owner)
        o_book = recon_app._load_open_items(q, space.owner)
        b_book = recon_app._load_bank_entries(q, space.owner)
        al_book = recon_app._load_allocations(q, space.owner)
        ar_book = ar_app._load_book(q, space.owner)
        fx_book = fx_app._load_rates(q, space.owner)
        _, ledger_records = _ledger_history_as_of(q, space.owner, day)
        if preload_supplier_risk:
            inv_rows, inv_hist_all, inv_hist_as_of, payees_by_sup, cases_by_sup = _preload_supplier_risk_data(
                q, space.owner, day
            )
            all_suppliers = _discover_suppliers(
                q,
                space.owner,
                open_book=o_book,
                inv_rows=inv_rows,
                inv_hist=inv_hist_all,
                payee_suppliers=payees_by_sup.keys(),
                case_suppliers=cases_by_sup.keys(),
            )
        else:
            inv_rows = inv_hist_as_of = payees_by_sup = cases_by_sup = None
            all_suppliers = _discover_suppliers(q, space.owner)

        # 供应商风险档案汇总（启用预加载时消除 N+1 扫描；未启用走原逐供应商查询供 SG-78 基线对照）
        high_risk_list: list[dict[str, Any]] = []
        open_risk_count = 0
        risk_drill: list[CockpitDrilldownItem] = []
        target_sups = {sup_f_key: all_suppliers.get(sup_f_key, sup_f)} if sup_f_key else all_suppliers
        for skey, sname in sorted(target_sups.items()):
            cases, sufficient = risk_app._cases(
                q,
                space,
                skey,
                as_of=day,
                preloaded_invoices=inv_rows,
                preloaded_history=inv_hist_as_of,
                preloaded_cases=cases_by_sup,
                preloaded_payees=payees_by_sup,
            )
            open_cases = [c for c in cases.values() if c["status"] != "closed"]
            if open_cases:
                open_risk_count += len(open_cases)
                score = min(100, 10 * len(open_cases)) if sufficient else None
                high_risk_list.append({
                    "supplier": sname,
                    "open_cases": len(open_cases),
                    "score": score,
                    "price_basis": "同物料至少两笔早期单价" if sufficient else "依据不足",
                    "cases": [
                        {
                            "case_id": c["case_id"],
                            "kind": c["kind"],
                            "status": c["status"],
                            "responsible": c["responsible"],
                            "explanation": c["explanation"],
                            "evidence": c["evidence"],
                        }
                        for c in open_cases
                    ],
                })
                for c in open_cases:
                    risk_drill.append(
                        CockpitDrilldownItem(
                            module="supplier_risk",
                            item_ref=c["case_id"][:12],
                            label=f"{sname} · {c['kind']}（{c['status']}）",
                            supplier=sname,
                            amount=D0,
                            detail=c["explanation"],
                        )
                    )
        high_risk_list.sort(key=lambda x: (-x["open_cases"], x["supplier"]))

    budget_book = budget_app.read(space)
    cal_snap = cal_app.build_snapshot(space, as_of=day, upcoming_days=horizon_days)

    # 1. 多账户资金余额与内部调拨（按账户筛选时仅过滤 accounts，保留完整货币/汇率口径）
    bal_snap = build_multi_account_balances(
        company=space.company,
        as_of=day,
        account_book=a_book,
        transfer_book=t_book,
        cash_book=c_book,
        bank_book=b_book,
        fx_lookup=fx_book.lookup_tuple,
    )
    filtered_accounts = [
        a for a in bal_snap.accounts
        if not acct_f or a.account_label == acct_f
    ]
    cash_drill: list[CockpitDrilldownItem] = []
    cny_cash_sum = D0
    cons_cny_sum = D0
    cons_ok = True
    missing_fx: list[str] = []
    totals_by_cur: dict[str, Decimal] = {}
    for a in filtered_accounts:
        totals_by_cur[a.currency] = q2(totals_by_cur.get(a.currency, D0) + a.closing_balance)
        if a.currency == "CNY":
            cny_cash_sum = q2(cny_cash_sum + a.closing_balance)
        if a.cny_equivalent is None:
            cons_ok = False
            if a.currency not in missing_fx:
                missing_fx.append(a.currency)
        else:
            cons_cny_sum = q2(cons_cny_sum + a.cny_equivalent)
        cash_drill.append(
            CockpitDrilldownItem(
                module="treasury",
                item_ref=a.account_label,
                label=f"{a.account_label}（{a.bank_name} {a.masked_no}）",
                account_label=a.account_label,
                item_date=day,
                currency=a.currency,
                amount=a.cny_equivalent if a.cny_equivalent is not None else a.closing_balance,
                detail=f"原币 {a.closing_balance:.2f} {a.currency}" + (
                    f" · 折人民币 ¥{a.cny_equivalent:.2f}（汇率 {a.fx_rate_used}）"
                    if a.cny_equivalent is not None else " · 缺少汇率快照"
                ),
            )
        )
    total_cash_cny = cons_cny_sum if cons_ok else None

    # 2. 账本已付 & 在途金额（按 as_of 历史账本，支持供应商筛选）
    paid_total = D0
    in_flight_total = D0
    paid_drill: list[CockpitDrilldownItem] = []
    in_flight_drill: list[CockpitDrilldownItem] = []
    for idx, rec in enumerate(ledger_records, start=1):
        rec_day = date.fromisoformat(rec["paid_on"])
        if rec_day > day:
            continue
        rec_sup = (rec.get("supplier") or "").strip()
        if sup_f_key:
            if not rec_sup:
                unattributed.append(
                    CockpitDrilldownItem(
                        module="ledger",
                        item_ref=rec.get("request_no") or f"LED-{idx}",
                        label=f"未标注供应商的账本记录（{rec.get('status')}）",
                        item_date=rec_day,
                        amount=Decimal(str(rec["amount"]["amount"] if isinstance(rec["amount"], dict) else rec["amount"])),
                        detail="筛选供应商时，未填写供应商的账本记录单列，不强行归属",
                    )
                )
                continue
            if supplier_key(rec_sup) != sup_f_key:
                continue
        amt = q2(Decimal(str(rec["amount"]["amount"] if isinstance(rec["amount"], dict) else rec["amount"])))
        item = CockpitDrilldownItem(
            module="ledger",
            item_ref=rec.get("request_no") or f"LED-{idx}",
            label=f"合同 {rec.get('contract_no', '—')} · {rec.get('status')}",
            supplier=rec_sup or None,
            item_date=rec_day,
            amount=amt,
            detail=f"发票 {rec.get('invoice_no', '—')}",
        )
        if acct_f or dept_f:
            unattributed.append(item.model_copy(update={"detail": "账本没有可核验的资金账户或部门归属"}))
            continue
        if rec.get("status") == "paid":
            paid_total = q2(paid_total + amt)
            paid_drill.append(item)
        elif rec.get("status") == "in_flight":
            in_flight_total = q2(in_flight_total + amt)
            in_flight_drill.append(item)

    # 供应商过滤只改变付款明细，企业资金仍应扣除全部在途。账户无对应关系时单列。
    locked = sum((a.cny_equivalent for a in filtered_accounts
                  if a.status != "active" and a.cny_equivalent is not None and a.cny_equivalent > 0), D0)
    enterprise_pending = sum((Decimal(r["amount"]["amount"]) for r in ledger_records
                              if r["status"] == "in_flight" and date.fromisoformat(r["paid_on"]) <= day), D0)
    deducted = D0 if acct_f else enterprise_pending
    avail_cash = q2(total_cash_cny - locked - deducted) if total_cash_cny is not None else None

    # 3. 到期应付与逾期应付（按 as_of 回放 open_items & allocations，仅 CNY 汇总，外币未结单列提示）
    o_cut = o_book.through(day)
    al_cut = al_book.through(day)
    item_rem = al_cut.item_remaining_map(o_cut)
    total_ap = D0
    due_ap = D0
    overdue_ap = D0
    ap_drill: list[CockpitDrilldownItem] = []
    for it in sorted(o_cut.items, key=lambda x: (x.due_on, x.source_ref)):
        if it.direction != "payable":
            continue
        if sup_f_key and supplier_key(it.counterparty) != sup_f_key:
            continue
        rem = item_rem.get(it.item_id, D0)
        if rem <= D0:
            continue
        if it.original_amount.currency != "CNY":
            unattributed.append(
                CockpitDrilldownItem(
                    module="payables",
                    item_ref=it.source_ref,
                    label=f"外币应付 {it.source_ref}（{it.original_amount.currency}）",
                    supplier=it.counterparty,
                    item_date=it.due_on,
                    currency=it.original_amount.currency,
                    amount=rem,
                    detail="外币应付未直接并入人民币应付合计，单列展示",
                )
            )
            continue
        total_ap = q2(total_ap + rem)
        if it.due_on <= day:
            due_ap = q2(due_ap + rem)
            if it.due_on < day:
                overdue_ap = q2(overdue_ap + rem)
            ap_drill.append(
                CockpitDrilldownItem(
                    module="payables",
                    item_ref=it.source_ref,
                    label=f"到期应付 {it.source_ref}（到期 {it.due_on.isoformat()}）",
                    supplier=it.counterparty,
                    item_date=it.due_on,
                    amount=rem,
                    detail=f"合同 {it.contract_no or '—'} · 逾期 {max(0, (day - it.due_on).days)} 天",
                )
            )

    # 4. 逾期应收（复用 SG-11 build_receivables_aging）
    ar_snap = build_receivables_aging(o_cut, al_cut, ar_book, as_of=day)
    total_ar = D0
    overdue_ar = D0
    ar_drill: list[CockpitDrilldownItem] = []
    for inv in ar_snap.invoices:
        if inv.settled:
            continue
        if sup_f_key and supplier_key(inv.counterparty) != sup_f_key:
            continue
        if inv.remaining_amount.currency != "CNY":
            continue
        total_ar = q2(total_ar + inv.remaining_amount.amount)
        if inv.overdue_days > 0:
            overdue_ar = q2(overdue_ar + inv.remaining_amount.amount)
            ar_drill.append(
                CockpitDrilldownItem(
                    module="receivables",
                    item_ref=inv.source_ref,
                    label=f"逾期应收 {inv.source_ref}（逾期 {inv.overdue_days} 天）",
                    supplier=inv.counterparty,
                    item_date=inv.due_on,
                    amount=inv.remaining_amount.amount,
                    detail=f"账龄分桶 {inv.bucket} · 争议 ¥{inv.disputed_amount.amount:.2f}",
                )
            )

    # 5. 预算执行率与偏差（复用 SG-19；筛选部门时将无法归属单一部门的公司级/项目预算单列至 unattributed_items）
    all_bv = build_budget_variance(budget_book, company=space.company, as_of=day)
    matched_bv = management_budget(budget_book, company=space.company, as_of=day, department=dept_f)
    if dept_f:
        for line in all_bv.lines:
            if not line.department:
                unattributed.append(
                    CockpitDrilldownItem(
                        module="budget",
                        item_ref=line.budget_id,
                        label=f"未归属单一部门的预算行 {line.budget_id}（{line.scope_kind}）",
                        item_date=line.period_end,
                        amount=line.total_utilized.amount,
                        detail=f"限额 ¥{line.limit_amount.amount:.2f}，可用 ¥{line.available_amount.amount:.2f}（按部门「{dept_f}」筛选时单列不强行分摊）",
                    )
                )
    budget_drill = [
        CockpitDrilldownItem(
            module="budget",
            item_ref=l.budget_id,
            label=f"{l.budget_id}（{l.department or l.project or l.scope_kind} · {l.alert_level}）",
            department=l.department,
            item_date=l.period_end,
            amount=l.total_utilized.amount,
            detail=f"限额 ¥{l.limit_amount.amount:.2f} · 预占 ¥{l.reserved_amount.amount:.2f} · 承诺 ¥{l.committed_amount.amount:.2f} · 可用 ¥{l.available_amount.amount:.2f}",
        )
        for l in matched_bv.lines
    ]

    # 6. 未来现金流预测与资金缺口（多人民币账户汇总或按账户筛选）
    fc_snap = build_multi_account_forecast(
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
        filter_account_label=acct_f,
    )
    proj_gap = q2(-fc_snap.consolidated_min_balance) if fc_snap.consolidated_min_balance < D0 else D0

    # 7. 近期重要付款事项（合同到期/即将到期节点 + 到期应付，暂缓申请单列不混入）
    upcoming_payments: list[dict[str, Any]] = []
    for n in cal_snap.due_nodes + cal_snap.upcoming_nodes:
        if sup_f_key and supplier_key(n.supplier) != sup_f_key:
            continue
        upcoming_payments.append({
            "kind": "contract_node",
            "contract_no": n.contract_no,
            "node_id": n.node_id,
            "supplier": n.supplier,
            "label": n.label,
            "due_on": n.due_on.isoformat() if n.due_on else day.isoformat(),
            "amount": format(n.amount.amount, ".2f"),
            "status": n.bucket,
        })
    for d_ap in ap_drill:
        upcoming_payments.append({
            "kind": "due_payable",
            "source_ref": d_ap.item_ref,
            "supplier": d_ap.supplier,
            "label": d_ap.label,
            "due_on": d_ap.item_date.isoformat() if d_ap.item_date else day.isoformat(),
            "amount": format(d_ap.amount, ".2f"),
            "status": "due",
        })

    # 若按账户筛选，列出无法归属单一银行账户的计划事件
    if acct_f:
        for ev in c_book.planned_events:
            if ev.account_label is None and day <= ev.scheduled_on <= fc_snap.end_date:
                unattributed.append(
                    CockpitDrilldownItem(
                        module="cashflow",
                        item_ref=ev.reference,
                        label=f"未指定资金账户的计划事件：{ev.title}",
                        supplier=ev.counterparty,
                        item_date=ev.scheduled_on,
                        currency=ev.amount.currency,
                        amount=ev.amount.amount,
                        detail="按账户筛选时单列，不强行计入单一银行账户",
                    )
                )

    # 8. 逐笔复算自校验（证明每一项汇总等于明细之和）
    if acct_f:
        def related(r):
            return acct_f in (r.from_account_label, r.to_account_label)
        paired = tuple(filter(related, bal_snap.paired_transfers))
        transit = tuple(filter(related, bal_snap.in_transit_transfers))
        bal_snap = bal_snap.model_copy(update={
            "paired_transfers": paired, "in_transit_transfers": transit,
            "cny_paired_transfer_volume": sum((t.amount.amount for t in paired if t.amount.currency == "CNY"), D0),
            "cny_in_transit_net": sum((t.enterprise_net_effect for t in transit if t.amount.currency == "CNY"), D0),
        })
    checks: list[CockpitReconciliationCheck] = []
    if total_cash_cny is not None:
        rec_cash = q2(sum((i.amount for i in cash_drill), D0))
        checks.append(CockpitReconciliationCheck(
            metric="total_cash_cny", headline_value=format(total_cash_cny, ".2f"),
            recomputed_from_items=format(rec_cash, ".2f"), matched=(total_cash_cny == rec_cash),
            formula="SUM(各账户人民币折算期末余额)",
        ))
    rec_paid = q2(sum((i.amount for i in paid_drill), D0))
    checks.append(CockpitReconciliationCheck(
        metric="paid_amount", headline_value=format(paid_total, ".2f"),
        recomputed_from_items=format(rec_paid, ".2f"), matched=(paid_total == rec_paid),
        formula="SUM(截至 as_of 企业付款账本已付记录)",
    ))
    rec_if = q2(sum((i.amount for i in in_flight_drill), D0))
    checks.append(CockpitReconciliationCheck(
        metric="in_flight_amount", headline_value=format(in_flight_total, ".2f"),
        recomputed_from_items=format(rec_if, ".2f"), matched=(in_flight_total == rec_if),
        formula="SUM(截至 as_of 企业付款账本在途记录)",
    ))
    rec_due_ap = q2(sum((i.amount for i in ap_drill), D0))
    checks.append(CockpitReconciliationCheck(
        metric="due_payables", headline_value=format(due_ap, ".2f"),
        recomputed_from_items=format(rec_due_ap, ".2f"), matched=(due_ap == rec_due_ap),
        formula="SUM(截至 as_of 到期未核销人民币应付)",
    ))
    rec_ov_ar = q2(sum((i.amount for i in ar_drill), D0))
    checks.append(CockpitReconciliationCheck(
        metric="overdue_receivables", headline_value=format(overdue_ar, ".2f"),
        recomputed_from_items=format(rec_ov_ar, ".2f"), matched=(overdue_ar == rec_ov_ar),
        formula="SUM(截至 as_of 逾期未核销人民币应收)",
    ))
    rec_bud = q2(sum((i.amount for i in budget_drill), D0))
    checks.append(CockpitReconciliationCheck(
        metric="budget_utilized", headline_value=format(matched_bv.total_utilized.amount, ".2f"),
        recomputed_from_items=format(rec_bud, ".2f"), matched=(matched_bv.total_utilized.amount == rec_bud),
        formula="SUM(各预算行：预占 + 已承诺)",
    ))

    snap = CockpitOverviewSnapshot(
        company=space.company,
        as_of=day,
        horizon_days=horizon_days,
        filters={"account_label": acct_f, "department": dept_f, "supplier": sup_f},
        total_cash_cny=total_cash_cny,
        consolidated_cny_available=cons_ok,
        missing_fx_currencies=tuple(missing_fx),
        cny_only_cash=cny_cash_sum,
        totals_by_currency={k: format(v, ".2f") for k, v in sorted(totals_by_cur.items())},
        accounts=tuple(a.model_dump(mode="json") for a in filtered_accounts),
        available_cash_cny=avail_cash,
        paid_amount=paid_total,
        in_flight_amount=in_flight_total,
        total_open_payables=total_ap,
        due_payables=due_ap,
        overdue_payables=overdue_ap,
        total_open_receivables=total_ar,
        overdue_receivables=overdue_ar,
        budget_limit=matched_bv.total_limit.amount,
        budget_reserved=matched_bv.total_reserved.amount,
        budget_committed=matched_bv.total_committed.amount,
        budget_utilized=matched_bv.total_utilized.amount,
        budget_available=matched_bv.total_available.amount,
        budget_utilization_ratio=str(matched_bv.overall_utilization_ratio),
        budget_over_count=matched_bv.over_budget_count,
        budget_warning_count=matched_bv.warning_count,
        budget_watch_count=matched_bv.watch_count,
        budget_lines=tuple(l.model_dump(mode="json") for l in matched_bv.lines),
        forecast_ending_balance=fc_snap.consolidated_ending_balance,
        forecast_min_balance=fc_snap.consolidated_min_balance,
        projected_cash_gap=proj_gap,
        first_gap_day=fc_snap.first_gap_day,
        excluded_held_total=fc_snap.excluded_held_total,
        high_risk_suppliers=tuple(high_risk_list),
        open_risk_case_count=open_risk_count,
        upcoming_payments=tuple(upcoming_payments),
        held_requests=tuple(h.model_dump(mode="json") for h in cal_snap.held_requests),
        paired_transfer_count=len(bal_snap.paired_transfers),
        paired_transfer_volume_cny=bal_snap.cny_paired_transfer_volume,
        paired_transfer_net_cny=bal_snap.cny_paired_transfer_net,
        in_transit_transfer_count=len(bal_snap.in_transit_transfers),
        in_transit_transfer_net_cny=bal_snap.cny_in_transit_net,
        in_transit_transfers=tuple(r.model_dump(mode="json") for r in bal_snap.in_transit_transfers),
        unattributed_items=tuple(unattributed),
        drilldown={
            "cash": tuple(cash_drill),
            "paid": tuple(paid_drill),
            "in_flight": tuple(in_flight_drill),
            "due_payables": tuple(ap_drill),
            "overdue_receivables": tuple(ar_drill),
            "budget": tuple(budget_drill),
            "risk": tuple(risk_drill),
        },
        reconciliation_checks=tuple(checks),
        notes=(
            f"可用资金扣除冻结或关闭账户正余额 {locked:.2f} 元及在途 {deducted:.2f} 元。按账户查询时无账户归属的在途另列。",
            "预算按当前有效的单一层级汇总，优先企业，其次部门、项目。部门筛选仅取该部门。",
            "账户筛选适用于资金、调拨与预测，供应商筛选适用于往来、风险和付款。",
            "资金余额、可用资金、预算可用余额、已付、在途与未来合同义务各自独立口径，不跨模块重复计入。",
            "当前未建立总账复式记账体系，驾驶舱不推算利润或资产负债表科目。",
        ),
    )
    return dict(snap.model_dump(mode="json"), restricted_cash_cny=format(locked, ".2f"),
                deducted_in_flight=format(deducted, ".2f"),
                forecast_accounts=[a.model_dump(mode="json") for a in fc_snap.account_forecasts])


__all__ = ["get_cockpit_overview"]
