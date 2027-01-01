"""SG-61：按截止日回放的跨模块收支与月结差异核对引擎。

硬约束：
1. 全部金额严格使用 Decimal / Money，禁止 float。
2. 逐日复算原四种现金情景（全额/部分/延期 × 匹配/无关），确认与拒绝匹配分别验证且绝不改写原账本。
3. 内部调拨跨月未达、期初重置、冲销后重配及月末补录均按截止日可追溯，旧版底稿与历史记录永不变更。
4. 关账准备与正式关账分开；任何未解释/未修正的阻断差异均标记 accounting_acceptance_blocked=True，阻止正式关账。
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date
from decimal import Decimal
import hashlib
import json
from typing import Any, Iterable

from ..contracts.budgets import BudgetBook
from ..contracts.calendar import HeldRequestItem
from ..contracts.cashflow import CashflowBook
from ..contracts.cross_close import (
    CrossCloseBook,
    CrossCloseCheckSnapshot,
    CrossCloseTraceItem,
    CrossModuleDiscrepancy,
)
from ..contracts.fx import FxRateBook
from ..contracts.history import History
from ..contracts.money import Money, q2
from ..contracts.receivables import ReceivablesBook
from ..contracts.reconciliation import (
    AllocationBook,
    BankEntryBook,
    OpenItemBook,
    ReconciliationDecisionBook,
)
from ..contracts.settlements import PaymentSettlementBook
from ..contracts.treasury import InternalTransferBook, TreasuryAccountBook
from ..contracts.workpaper import CloseWorkpaperSnapshot
from .cashflow import build_cashflow_forecast
from .closing import build_month_end_close, parse_period_bounds
from .fx import valuate_balances_to_cny
from .treasury import build_multi_account_balances, build_multi_account_forecast

D0 = Decimal("0.00")


def _filter_cny_bank(book: BankEntryBook) -> BankEntryBook:
    return BankEntryBook(version=book.version, entries=tuple(e for e in book.entries if e.amount.currency == "CNY"))


def _filter_cny_open(book: OpenItemBook) -> OpenItemBook:
    return OpenItemBook(version=book.version, items=tuple(i for i in book.items if i.original_amount.currency == "CNY"))


def _filter_cny_cash(book: CashflowBook) -> CashflowBook:
    return CashflowBook(
        version=book.version,
        opening_balances=tuple(b for b in book.opening_balances if b.currency == "CNY"),
        planned_events=tuple(e for e in book.planned_events if e.amount.currency == "CNY"),
    )


def build_cross_module_close_check(
    *,
    company: str,
    period: str,
    as_of: date,
    account_book: TreasuryAccountBook,
    transfer_book: InternalTransferBook,
    cash_book: CashflowBook,
    open_book: OpenItemBook,
    bank_book: BankEntryBook,
    alloc_book: AllocationBook,
    dec_book: ReconciliationDecisionBook,
    ar_book: ReceivablesBook,
    fx_book: FxRateBook,
    budget_book: BudgetBook,
    ledger_history: History,
    ledger_version: int,
    settlement_book: PaymentSettlementBook,
    workpapers: Iterable[CloseWorkpaperSnapshot] = (),
    cross_book: CrossCloseBook | None = None,
    held_requests: Iterable[HeldRequestItem] = (),
    horizon_days: int = 7,
    ar_collection_on: date | None = None,
    partial_ar_amount: Decimal | None = None,
) -> CrossCloseCheckSnapshot:
    """按截止日 cutoff=min(as_of, period_end) 跨模块核对申请、预算、结算、流水、未结项与资金预测。"""
    p_start, p_end = parse_period_bounds(period)
    cutoff = min(as_of, p_end)
    held_tuple = tuple(held_requests)
    c_book_events = cross_book or CrossCloseBook()

    open_cut = open_book.through(cutoff)
    bank_cut = bank_book.through(cutoff)
    alloc_cut = alloc_book.through(cutoff)
    dec_cut = dec_book.through(cutoff)
    ar_cut = ar_book.through(cutoff)
    tr_cut = transfer_book.through(cutoff)
    set_cut = settlement_book.through(cutoff)

    ext_bank_all = tr_cut.external_entries(bank_cut)
    cny_ext_bank = _filter_cny_bank(ext_bank_all)
    cny_open = _filter_cny_open(open_cut)
    cny_cash = _filter_cny_cash(cash_book)

    # 1. 月结检查（银行流水、待核实流水、待确认候选、暂缓申请、未决争议）
    close_snap = build_month_end_close(
        company=company,
        period=period,
        as_of=cutoff,
        open_book=cny_open,
        bank_book=cny_ext_bank,
        alloc_book=alloc_cut,
        dec_book=dec_cut,
        ar_book=ar_cut,
        held_requests=held_tuple,
    )

    # 2. 多账户余额与跨月内部调拨、外币汇率核对
    bal_snap = build_multi_account_balances(
        company=company,
        as_of=cutoff,
        account_book=account_book,
        transfer_book=transfer_book,
        cash_book=cash_book,
        bank_book=bank_book,
        fx_lookup=fx_book.lookup_tuple,
    )
    fx_items = [(a.account_label, Money(amount=a.closing_balance, currency=a.currency)) for a in bal_snap.accounts]
    fx_val = valuate_balances_to_cny(company=company, as_of=cutoff, items=fx_items, rate_book=fx_book)

    # 3. 确认匹配 vs 拒绝匹配独立核验
    reversed_alloc_ids = alloc_cut.reversed_ids()
    active_allocs = [a for a in alloc_cut.allocations if a.kind == "allocate" and a.allocation_id not in reversed_alloc_ids]
    confirmed_decs = [d for d in dec_cut.decisions if d.action == "confirm"]
    rejected_decs = [d for d in dec_cut.decisions if d.action == "reject"]
    match_verification = {
        "confirmed_decision_count": len(confirmed_decs),
        "confirmed_candidate_ids": [d.candidate_id for d in confirmed_decs],
        "rejected_decision_count": len(rejected_decs),
        "rejected_candidate_ids": [d.candidate_id for d in rejected_decs],
        "active_allocation_count": len(active_allocs),
        "active_allocation_total": format(q2(sum((a.amount.amount for a in active_allocs), D0)), ".2f"),
        "reversed_allocation_count": len(reversed_alloc_ids),
    }

    # 4. 逐日复算现金流情景（单人民币账户直接运行原四种情景；多人民币账户并行输出多账户汇总逐日复算）
    cny_accounts = {e.account_label for e in cny_ext_bank.matchable_entries()}
    for ob in cny_cash.opening_balances:
        if ob.as_of <= cutoff:
            cny_accounts.add(ob.account_label)
    if len(cny_accounts) <= 1:
        fc = build_cashflow_forecast(
            cny_cash,
            cny_open,
            cny_ext_bank,
            alloc_cut,
            dec_cut,
            start_date=cutoff,
            horizon_days=horizon_days,
            ar_collection_on=ar_collection_on,
            partial_ar_amount=partial_ar_amount,
            held_requests=held_tuple,
        )
        cashflow_daily_replay: dict[str, Any] = {
            "mode": "single_account_four_scenarios",
            "start_date": fc.start_date.isoformat(),
            "end_date": fc.end_date.isoformat(),
            "horizon_days": fc.horizon_days,
            "current_bank_balance": format(fc.current_bank_balance, ".2f"),
            "actual_booked_debits_reflected": format(fc.actual_booked_debits_reflected, ".2f"),
            "confirmed_payables_removed": format(fc.confirmed_payables_removed, ".2f"),
            "has_unconfirmed_match_ambiguity": fc.has_unconfirmed_match_ambiguity,
            "unconfirmed_match_count": len(fc.unconfirmed_match_pairs),
            "mutates_real_ledger": fc.mutates_real_ledger,
            "scenarios": {
                s.scenario_id: {
                    "label": s.label,
                    "ar_mode": s.ar_mode,
                    "match_assumption": s.match_assumption,
                    "opening_balance": format(s.opening_balance, ".2f"),
                    "total_inflow": format(s.total_inflow, ".2f"),
                    "total_outflow": format(s.total_outflow, ".2f"),
                    "ending_balance": format(s.ending_balance, ".2f"),
                    "min_balance": format(s.min_balance, ".2f"),
                    "first_gap_day": s.first_gap_day.isoformat() if s.first_gap_day else None,
                    "daily": [
                        {
                            "day": pt.day.isoformat(),
                            "opening_balance": format(pt.opening_balance, ".2f"),
                            "inflow": format(pt.inflow, ".2f"),
                            "outflow": format(pt.outflow, ".2f"),
                            "closing_balance": format(pt.closing_balance, ".2f"),
                            "event_refs": [ev.source_ref for ev in pt.events],
                        }
                        for pt in s.daily
                    ],
                }
                for s in fc.scenarios
            },
        }
    else:
        mfc = build_multi_account_forecast(
            company=company,
            start_date=cutoff,
            horizon_days=horizon_days,
            account_book=account_book,
            transfer_book=transfer_book,
            cash_book=cash_book,
            open_book=open_book,
            bank_book=bank_book,
            alloc_book=alloc_book,
            held_requests=held_tuple,
        )
        cashflow_daily_replay = {
            "mode": "multi_account_consolidated",
            "start_date": mfc.start_date.isoformat(),
            "end_date": mfc.end_date.isoformat(),
            "horizon_days": mfc.horizon_days,
            "consolidated_start_balance": format(mfc.consolidated_start_balance, ".2f"),
            "consolidated_ending_balance": format(mfc.consolidated_ending_balance, ".2f"),
            "consolidated_min_balance": format(mfc.consolidated_min_balance, ".2f"),
            "first_gap_day": mfc.first_gap_day.isoformat() if mfc.first_gap_day else None,
            "mutates_real_ledger": False,
            "accounts": [
                {
                    "account_label": row.account_label,
                    "start_balance": format(row.start_balance, ".2f"),
                    "ending_balance": format(row.ending_balance, ".2f"),
                    "daily": [
                        {
                            "day": pt.day.isoformat(),
                            "opening_balance": format(pt.opening_balance, ".2f"),
                            "inflow": format(pt.inflow, ".2f"),
                            "outflow": format(pt.outflow, ".2f"),
                            "closing_balance": format(pt.closing_balance, ".2f"),
                            "event_refs": list(pt.event_refs),
                        }
                        for pt in row.daily
                    ],
                }
                for row in mfc.account_forecasts
            ],
        }

    # 5. 跨模块差异收集（银行核对、内部调拨未达、汇率缺失、结算-预算差异、暂缓与争议）
    raw_discrepancies: list[CrossModuleDiscrepancy] = []
    for item in close_snap.checklist:
        if item.disposition == "carry_forward_allowed":
            continue
        raw_discrepancies.append(
            CrossModuleDiscrepancy(
                discrepancy_id=item.item_key,
                category=item.kind,  # type: ignore[arg-type]
                module="bank_reconciliation" if item.kind in ("pending_identity_bank", "unmatched_bank_entry", "unconfirmed_candidate") else "close_review",
                blocking=(item.disposition == "blocking_close"),
                as_of=cutoff,
                amount=item.amount,
                description=f"{item.counterparty} · {item.next_action}",
                source_refs=(item.source_ref,),
                owner_person=item.owner_role,
            )
        )

    for tr in bal_snap.in_transit_transfers:
        raw_discrepancies.append(
            CrossModuleDiscrepancy(
                discrepancy_id=f"TRANSIT-TR-{tr.transfer_id}",
                category="in_transit_internal_transfer",
                module="treasury",
                blocking=True,
                as_of=cutoff,
                amount=tr.amount,
                description=f"跨账户单边未达调拨 {tr.from_account_label} -> {tr.to_account_label}（状态 {tr.effective_status_as_of}）",
                source_refs=tuple(x for x in (tr.transfer_id, tr.outflow_bank_entry_id, tr.inflow_bank_entry_id) if x),
                owner_person="出纳 / 资金复核",
            )
        )

    for cur in fx_val.missing_rate_currencies:
        raw_discrepancies.append(
            CrossModuleDiscrepancy(
                discrepancy_id=f"MISSING-FX-{cur}",
                category="missing_fx_rate",
                module="fx",
                blocking=True,
                as_of=cutoff,
                amount=Money(amount=Decimal(bal_snap.totals_by_currency.get(cur, "0.00")), currency=cur),
                description=f"截至 {cutoff.isoformat()} 缺少 {cur}/CNY 有效汇率快照，无法完成人民币折算",
                source_refs=(f"FX-{cur}-{period}",),
                owner_person="财务复核 / 资金专员",
            )
        )

    # 6. 付款台账 + SG-58 银行结算分配 vs SG-60 预算执行跨模块核对
    for entry_id in sorted(tr_cut.active_bank_entry_ids()):
        overlap = set_cut.settled_for_bank(entry_id)
        if overlap > D0:
            raw_discrepancies.append(CrossModuleDiscrepancy(
                discrepancy_id=f"SET-TRANSFER-{entry_id}", category="settlement_transfer_overlap",
                module="treasury", blocking=True, as_of=cutoff, amount=Money.of(overlap),
                description="同一银行流水同时用于付款结算与内部调拨，须先冲销错误归属",
                source_refs=(entry_id,), owner_person="出纳 / 资金复核",
            ))
    settled_by_req = set_cut.settled_by_request()
    settled_total = q2(sum(settled_by_req.values(), D0))
    ledger_in_flight = q2(sum((r.amount.amount for r in ledger_history.records if r.status == "in_flight" and r.paid_on <= cutoff), D0))
    ledger_paid = q2(sum((r.amount.amount for r in ledger_history.records if r.status == "paid" and r.paid_on <= cutoff), D0))
    remaining_in_flight = q2(max(D0, ledger_in_flight - settled_total))

    budget_balances = budget_book.all_balances(as_of=cutoff)
    for bbal in budget_balances:
        for req_entry in bbal.active_requests:
            key = (req_entry.contract_no or "", req_entry.request_no)
            s_amt = settled_by_req.get(key, D0)
            if s_amt <= D0:
                continue
            b_actual = req_entry.actual_amount.amount if req_entry.actual_amount else D0
            if s_amt > b_actual:
                gap = q2(s_amt - b_actual)
                raw_discrepancies.append(
                    CrossModuleDiscrepancy(
                        discrepancy_id=f"BUDGET-SET-{bbal.budget.budget_id}-{req_entry.contract_no or 'NA'}-{req_entry.request_no}",
                        category="settlement_budget_mismatch",
                        module="settlement_budget",
                        blocking=True,
                        as_of=cutoff,
                        amount=Money(amount=gap, currency=bbal.limit_amount.currency),
                        description=(
                            f"申请 {req_entry.request_no} 已银行结算 ¥{s_amt:.2f}，但预算 {bbal.budget.budget_id} "
                            f"仅转实际 ¥{b_actual:.2f}（差额 ¥{gap:.2f} 尚未完成预算转实际）"
                        ),
                        source_refs=(bbal.budget.budget_id, req_entry.contract_no or "", req_entry.request_no),
                        owner_person="出纳 / 预算管理员",
                    )
                )

    # 7. 可追溯事件轨迹（跨月未达调拨、期初重置、冲销后重配、月末补录，全部保留旧版不变）
    traces: list[CrossCloseTraceItem] = []

    # 7A. 跨月/单边未达内部调拨（含截至 cutoff 仍未达，以及当期跨月后已配对的调拨）
    for tr in bal_snap.in_transit_transfers:
        traces.append(
            CrossCloseTraceItem(
                trace_kind="cross_month_in_transit_transfer",
                event_date=tr.outflow_booked_on or tr.inflow_booked_on or tr.transfer_date,
                source_ref=tr.transfer_id,
                amount=tr.amount,
                prior_version_preserved=True,
                related_refs=tuple(x for x in (tr.outflow_bank_entry_id, tr.inflow_bank_entry_id) if x),
                detail=(
                    f"截至 {cutoff.isoformat()} 调拨 {tr.transfer_id}（{tr.from_account_label} -> {tr.to_account_label}）"
                    f"处于 {tr.effective_status_as_of}，净影响 {tr.enterprise_net_effect:.2f}"
                ),
            )
        )
    for tr in bal_snap.paired_transfers:
        if tr.outflow_booked_on and tr.inflow_booked_on and tr.outflow_booked_on.month != tr.inflow_booked_on.month:
            traces.append(
                CrossCloseTraceItem(
                    trace_kind="cross_month_in_transit_transfer",
                    event_date=tr.inflow_booked_on,
                    source_ref=tr.transfer_id,
                    amount=tr.amount,
                    prior_version_preserved=True,
                    related_refs=tuple(x for x in (tr.outflow_bank_entry_id, tr.inflow_bank_entry_id) if x),
                    detail=(
                        f"跨月调拨 {tr.transfer_id}（转出 {tr.outflow_booked_on} / 到账 {tr.inflow_booked_on}）"
                        f"截至 {cutoff.isoformat()} 已成对结清，企业净额 0.00，上月末未达快照保留不变"
                    ),
                )
            )

    # 7B. 期初余额重置轨迹（同账户存在多条 <= cutoff 的不可变期初快照）
    obs_by_acct: dict[str, list] = defaultdict(list)
    for idx, ob in enumerate(cash_book.opening_balances):
        if ob.as_of <= cutoff:
            obs_by_acct[ob.account_label].append((ob.as_of, idx, ob))
    for acct_label, items in sorted(obs_by_acct.items()):
        items.sort(key=lambda t: (t[0], t[1]))
        for i in range(1, len(items)):
            prev_ob = items[i - 1][2]
            curr_ob = items[i][2]
            diff_amt = q2(abs(curr_ob.balance_amount - prev_ob.balance_amount))
            traces.append(
                CrossCloseTraceItem(
                    trace_kind="opening_balance_reset",
                    event_date=curr_ob.as_of,
                    source_ref=curr_ob.reference,
                    amount=Money(amount=diff_amt, currency=curr_ob.currency),
                    prior_version_preserved=True,
                    related_refs=(prev_ob.snapshot_id, curr_ob.snapshot_id),
                    detail=(
                        f"{acct_label} 期初余额重置：{prev_ob.as_of} {prev_ob.balance_amount:.2f} -> "
                        f"{curr_ob.as_of} {curr_ob.balance_amount:.2f}（原快照 {prev_ob.snapshot_id} 保留不变）"
                    ),
                )
            )

    # 7C. 冲销后重配轨迹（alloc_cut 中的 reverse 与同流水/同未结项的新 allocate）
    by_alloc_id = alloc_cut.by_id()
    for rev in alloc_cut.allocations:
        if rev.kind != "reverse":
            continue
        orig = by_alloc_id.get(rev.reverses_allocation_id or "")
        reallocs = [
            a for a in active_allocs
            if (a.bank_entry_id == rev.bank_entry_id or a.open_item_id == rev.open_item_id)
            and a.decided_on >= rev.decided_on
            and a.allocation_id != (orig.allocation_id if orig else "")
        ]
        related = tuple(
            [x for x in (rev.reverses_allocation_id, rev.allocation_id) if x]
            + [a.allocation_id for a in reallocs]
        )
        traces.append(
            CrossCloseTraceItem(
                trace_kind="reversal_and_reallocation",
                event_date=rev.decided_on,
                source_ref=rev.reference,
                amount=rev.amount,
                prior_version_preserved=True,
                related_refs=related,
                detail=(
                    f"原核销 {rev.reverses_allocation_id} 于 {rev.decided_on} 冲销 ¥{rev.amount.amount:.2f}"
                    + (
                        f"，后续重配 {len(reallocs)} 笔（{','.join(a.allocation_id for a in reallocs)}）"
                        if reallocs
                        else "（尚未重新配对）"
                    )
                ),
            )
        )

    # 7D. 月末补录轨迹（已归档月结工作底稿旧版本 vs 当前实时截止日回放）
    wp_list = sorted(workpapers, key=lambda w: w.meta.version)
    cur_unmatched = format(close_snap.unmatched_bank_total.amount, ".2f")
    cur_cny_close = format(bal_snap.cny_only_total_balance, ".2f")
    for wp in wp_list:
        if wp.meta.period != period:
            continue
        old_unmatched = wp.bank_reconciliation_report.get("unmatched_bank_total", "0.00")
        old_cny_close = wp.cash_movement_report.get("cny_only_closing_balance", "0.00")
        old_bk_ver = wp.meta.source_versions.get("bank_entries", 0)
        old_al_ver = wp.meta.source_versions.get("allocations", 0)
        old_cf_ver = wp.meta.source_versions.get("cashflow", 0)
        if (
            old_unmatched != cur_unmatched
            or old_cny_close != cur_cny_close
            or bank_cut.version > old_bk_ver
            or alloc_cut.version > old_al_ver
            or cash_book.version > old_cf_ver
        ):
            delta = q2(abs(Decimal(cur_cny_close) - Decimal(old_cny_close)))
            traces.append(
                CrossCloseTraceItem(
                    trace_kind="month_end_backfill",
                    event_date=cutoff,
                    source_ref=f"WP-{period}-v{wp.meta.version}",
                    amount=Money(amount=delta, currency="CNY"),
                    prior_version_preserved=True,
                    related_refs=(wp.meta.reference, f"v{wp.meta.version}"),
                    detail=(
                        f"已归档底稿 v{wp.meta.version}（{wp.meta.reference}，人民币余额 {old_cny_close} / 未核销 {old_unmatched}）"
                        f"保留不变；补录后当前截至 {cutoff} 人民币余额 {cur_cny_close} / 未核销 {cur_unmatched}"
                    ),
                )
            )

    # 8. 叠加人工责任人指派与修正记录，计算是否阻断进入核算验收/正式关账
    saved_states = c_book_events.discrepancy_states(period, as_of=cutoff)
    final_discrepancies: list[CrossModuleDiscrepancy] = []
    for disc in raw_discrepancies:
        st = saved_states.get(disc.discrepancy_id)
        if st and disc.category != "settlement_transfer_overlap":
            disc = disc.model_copy(
                update={
                    "owner_person": st["owner_person"] or disc.owner_person,
                    "status": st["status"],
                    "correction_ref": st["correction_ref"],
                    "correction_note": st["correction_note"],
                    "history_count": len(st["history"]),
                }
            )
        final_discrepancies.append(disc)

    unexplained_blocking = [d for d in final_discrepancies if d.blocking and d.status == "open"]
    explained_or_resolved = [d for d in final_discrepancies if d.status in ("explained", "resolved")]
    formal_allowed = len(unexplained_blocking) == 0
    blocking_reasons = tuple(
        f"[{d.discrepancy_id}] {d.category} ({d.amount.amount:.2f} {d.amount.currency})：{d.description}"
        for d in unexplained_blocking
    )

    source_versions = {
        "accounts": account_book.version,
        "transfers": transfer_book.version,
        "cashflow": cash_book.version,
        "open_items": open_book.version,
        "bank_entries": bank_book.version,
        "allocations": alloc_book.version,
        "decisions": dec_book.version,
        "receivables": ar_book.version,
        "fx_rates": fx_book.version,
        "budgets": budget_book.version,
        "ledger": ledger_version,
        "settlements": settlement_book.version,
        "workpapers": wp_list[-1].meta.version if wp_list else 0,
        "cross_close": c_book_events.version,
    }

    module_links = {
        "payment_ledger": {
            "ledger_version": ledger_version,
            "legacy_paid": format(ledger_paid, ".2f"),
            "legacy_in_flight": format(ledger_in_flight, ".2f"),
        },
        "payment_settlements": {
            "settlement_version": settlement_book.version,
            "settled_paid": format(settled_total, ".2f"),
            "remaining_in_flight": format(remaining_in_flight, ".2f"),
        },
        "budgets": {
            "budget_version": budget_book.version,
            "active_budget_count": len(budget_balances),
            "total_reserved": format(q2(sum((b.reserved_amount.amount for b in budget_balances), D0)), ".2f"),
            "total_actual": format(q2(sum((b.actual_amount.amount for b in budget_balances), D0)), ".2f"),
        },
        "treasury": {
            "cny_only_closing_balance": format(bal_snap.cny_only_total_balance, ".2f"),
            "paired_transfer_net_cny": format(bal_snap.cny_paired_transfer_net, ".2f"),
            "in_transit_transfer_count": len(bal_snap.in_transit_transfers),
            "in_transit_net_cny": format(bal_snap.cny_in_transit_net, ".2f"),
        },
        "workpapers": {
            "saved_versions": [w.meta.version for w in wp_list if w.meta.period == period],
        },
    }

    prepare_recs = tuple(e.model_dump(mode="json") for e in c_book_events.stage_records(period, "prepare", as_of=cutoff))
    formal_recs = tuple(e.model_dump(mode="json") for e in c_book_events.stage_records(period, "formal_close", as_of=cutoff))

    digest_payload = {
        "company": company,
        "period": period,
        "cutoff": cutoff.isoformat(),
        "source_versions": source_versions,
        "discrepancies": [d.model_dump(mode="json") for d in final_discrepancies],
        "match_verification": match_verification,
        "module_links": module_links,
    }
    digest = hashlib.sha256(json.dumps(digest_payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()

    return CrossCloseCheckSnapshot(
        company=company,
        period=period,
        period_start=p_start,
        period_end=p_end,
        as_of=as_of,
        cutoff=cutoff,
        cross_close_version=c_book_events.version,
        discrepancies=tuple(final_discrepancies),
        unexplained_blocking_count=len(unexplained_blocking),
        explained_or_resolved_count=len(explained_or_resolved),
        formal_close_allowed=formal_allowed,
        accounting_acceptance_blocked=not formal_allowed,
        blocking_reasons=blocking_reasons,
        match_verification=match_verification,
        cashflow_daily_replay=cashflow_daily_replay,
        module_links=module_links,
        traces=tuple(traces),
        prepare_records=prepare_recs,
        formal_close_records=formal_recs,
        source_versions=source_versions,
        snapshot_digest=digest,
        notes=(
            "关账准备（prepare）仅记录差异核对进度与底稿引用，不代表正式关账。",
            "存在无法解释的阻断差异时，正式关账与进入核算验收被确定性规则阻断（HTTP 409）。",
            "跨月未达调拨、期初余额重置、冲销后重配及月末补录均以不可变追加记录保留，旧版本永不被改写。",
        ),
    )


__all__ = ["build_cross_module_close_check"]
