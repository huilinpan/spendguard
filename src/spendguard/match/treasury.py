"""多人民币账户余额核对、内部调拨净额零验证与分账户现金流预测引擎（SG-33 · 兼容 SG-34 汇率折算）。

硬约束：
1. 全部金额严格使用 Decimal / Money，绝不使用 float。
2. 内部调拨成对后：转出账户减少 X、转入账户增加 X，企业合计净额恒为 0.00，且双边均不计入外部收入/支出。
3. 单边未达调拨（仅有转出/转入一侧，或历史截止日 as_of 介于转出日与到账日之间）单独列示于 in_transit_transfers。
4. 存在外币账户且未提供汇率时，保留各币种原币合计，绝不将外币与人民币直接相加，consolidated_cny_available=False。
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from ..contracts.money import fx_precision
from typing import Callable, Iterable

from ..contracts.calendar import HeldRequestItem
from ..contracts.cashflow import CashflowBook, OpeningBalanceSnapshot
from ..contracts.money import Money, q2
from ..contracts.reconciliation import AllocationBook, BankEntry, BankEntryBook, OpenItemBook
from ..contracts.treasury import (
    AccountBalanceSummary,
    AccountDailyPoint,
    AccountForecastRow,
    InternalTransferBook,
    InternalTransferStatusRow,
    MultiAccountBalanceSnapshot,
    MultiAccountForecastSnapshot,
    TreasuryAccountBook,
)

D0 = Decimal("0.00")


def _latest_opening_for_account(
    cash_book: CashflowBook, account_label: str, as_of: date
) -> OpeningBalanceSnapshot | None:
    eligible = [
        b for b in cash_book.opening_balances
        if b.account_label == account_label and b.as_of <= as_of
    ]
    if not eligible:
        return None
    idx = max(range(len(eligible)), key=lambda i: (eligible[i].as_of, i))
    return eligible[idx]


@fx_precision()
def build_multi_account_balances(
    *,
    company: str,
    as_of: date,
    account_book: TreasuryAccountBook,
    transfer_book: InternalTransferBook,
    cash_book: CashflowBook,
    bank_book: BankEntryBook,
    fx_lookup: Callable[[str, date], tuple[Decimal, date, str, str] | None] | None = None,
) -> MultiAccountBalanceSnapshot:
    """按截止日 as_of 逐账户核对期初、外部收支、内部调拨与期末余额，并计算企业合计与未达调拨。"""
    bank_cut = bank_book.through(as_of)
    banks_by_id: dict[str, BankEntry] = {e.entry_id: e for e in bank_book.entries}
    matchable_cut = bank_cut.matchable_entries()
    pending_cut = bank_cut.manual_review_entries()

    # 1. 整理截至 as_of 生效的内部调拨状态（支持历史截止日单边未达重放！）
    transfer_entry_ids: set[str] = set()
    paired_rows: list[InternalTransferStatusRow] = []
    in_transit_rows: list[InternalTransferStatusRow] = []
    cny_paired_vol = D0
    cny_paired_net = D0
    cny_in_transit_net = D0

    # 按 transfer_id 仅看最新状态（不晚于 as_of 的事件；若冲销事件发生在 as_of 之后，则历史时点仍按当时状态重放）
    hist_transfers = transfer_book.through(as_of).active_transfers()
    for t in sorted(hist_transfers, key=lambda x: (x.transfer_date, x.transfer_id)):
        out_entry = banks_by_id.get(t.outflow_bank_entry_id) if t.outflow_bank_entry_id else None
        in_entry = banks_by_id.get(t.inflow_bank_entry_id) if t.inflow_bank_entry_id else None
        out_landed = out_entry is not None and out_entry.booked_on <= as_of
        in_landed = in_entry is not None and in_entry.booked_on <= as_of
        if not out_landed and not in_landed:
            continue
        if out_landed and out_entry is not None:
            transfer_entry_ids.add(out_entry.entry_id)
        if in_landed and in_entry is not None:
            transfer_entry_ids.add(in_entry.entry_id)

        if out_landed and in_landed:
            row = InternalTransferStatusRow(
                transfer_id=t.transfer_id,
                event_id=t.event_id,
                from_account_label=t.from_account_label,
                to_account_label=t.to_account_label,
                amount=t.amount,
                transfer_date=t.transfer_date,
                outflow_bank_entry_id=t.outflow_bank_entry_id,
                inflow_bank_entry_id=t.inflow_bank_entry_id,
                outflow_booked_on=out_entry.booked_on if out_entry else t.outflow_booked_on,
                inflow_booked_on=in_entry.booked_on if in_entry else t.inflow_booked_on,
                effective_status_as_of="paired_settled",
                enterprise_net_effect=D0,
                reference=t.reference,
                note=t.note,
            )
            paired_rows.append(row)
            if t.amount.currency == "CNY":
                cny_paired_vol = q2(cny_paired_vol + t.amount.amount)
                # 恒为 0.00：(-amount) + (+amount)
                cny_paired_net = q2(cny_paired_net + (-t.amount.amount + t.amount.amount))
        elif out_landed:
            net_eff = q2(-t.amount.amount)
            row = InternalTransferStatusRow(
                transfer_id=t.transfer_id,
                event_id=t.event_id,
                from_account_label=t.from_account_label,
                to_account_label=t.to_account_label,
                amount=t.amount,
                transfer_date=t.transfer_date,
                outflow_bank_entry_id=t.outflow_bank_entry_id,
                inflow_bank_entry_id=t.inflow_bank_entry_id,
                outflow_booked_on=out_entry.booked_on if out_entry else t.outflow_booked_on,
                inflow_booked_on=in_entry.booked_on if in_entry else t.inflow_booked_on,
                effective_status_as_of="in_transit_out_only",
                enterprise_net_effect=net_eff,
                reference=t.reference,
                note=t.note or "转出已入账、转入尚未到账（单边未达）",
            )
            in_transit_rows.append(row)
            if t.amount.currency == "CNY":
                cny_in_transit_net = q2(cny_in_transit_net + net_eff)
        else:
            net_eff = q2(t.amount.amount)
            row = InternalTransferStatusRow(
                transfer_id=t.transfer_id,
                event_id=t.event_id,
                from_account_label=t.from_account_label,
                to_account_label=t.to_account_label,
                amount=t.amount,
                transfer_date=t.transfer_date,
                outflow_bank_entry_id=t.outflow_bank_entry_id,
                inflow_bank_entry_id=t.inflow_bank_entry_id,
                outflow_booked_on=out_entry.booked_on if out_entry else t.outflow_booked_on,
                inflow_booked_on=in_entry.booked_on if in_entry else t.inflow_booked_on,
                effective_status_as_of="in_transit_in_only",
                enterprise_net_effect=net_eff,
                reference=t.reference,
                note=t.note or "转入已入账、转出流水尚未配对（单边未达）",
            )
            in_transit_rows.append(row)
            if t.amount.currency == "CNY":
                cny_in_transit_net = q2(cny_in_transit_net + net_eff)

    # 2. 汇总所有可见账户（已登记账户档案 + 历史期初/流水中出现的兼容账户）
    reg_map = {a.account_label: a for a in account_book.accounts if a.opened_on <= as_of}
    all_labels: list[str] = list(reg_map.keys())
    for ob in cash_book.opening_balances:
        if ob.as_of <= as_of and ob.account_label not in reg_map and ob.account_label not in all_labels:
            all_labels.append(ob.account_label)
    for e in bank_cut.entries:
        if e.account_label not in reg_map and e.account_label not in all_labels:
            all_labels.append(e.account_label)
    all_labels.sort()

    account_rows: list[AccountBalanceSummary] = []
    totals_by_cur: dict[str, Decimal] = defaultdict(lambda: D0)
    cny_ext_in = D0
    cny_ext_out = D0
    has_foreign = False
    missing_fx: list[str] = []
    sum_rounded_cny = D0
    sum_exact_cny = Decimal("0")

    for label in all_labels:
        reg = reg_map.get(label)
        ob = _latest_opening_for_account(cash_book, label, as_of)
        acct_entries = [e for e in matchable_cut if e.account_label == label]
        acct_pending = [e for e in pending_cut if e.account_label == label]

        # 确定币种：优先登记档案 → 期初登记 → 流水币种
        currency = (
            reg.currency if reg is not None
            else (ob.currency if ob is not None else (acct_entries[0].amount.currency if acct_entries else "CNY"))
        )
        if currency != "CNY":
            has_foreign = True

        # 校验同账户流水币种一致性（防止同账户混入异币种直接加减）
        if ob is not None and ob.currency != currency:
            raise ValueError(f"账户「{label}」期初余额币种 {ob.currency} 与账户币种 {currency} 不一致")
        for e in acct_entries:
            if e.amount.currency != currency:
                raise ValueError(f"账户「{label}」流水 {e.bank_txn_id} 币种 {e.amount.currency} 与账户币种 {currency} 不一致")

        base_bal = ob.balance_amount if ob is not None else D0
        base_date = ob.as_of if ob is not None else date.min
        timing = ob.balance_timing if ob is not None else "start_of_day"

        reflected = [
            e for e in acct_entries
            if e.booked_on <= as_of and (
                e.booked_on >= base_date if timing == "start_of_day" else e.booked_on > base_date
            )
        ]

        ext_in = D0
        ext_out = D0
        tr_in = D0
        tr_out = D0
        for e in reflected:
            is_tr = e.entry_id in transfer_entry_ids
            if e.direction == "inflow":
                if is_tr:
                    tr_in = q2(tr_in + e.amount.amount)
                else:
                    ext_in = q2(ext_in + e.amount.amount)
            else:
                if is_tr:
                    tr_out = q2(tr_out + e.amount.amount)
                else:
                    ext_out = q2(ext_out + e.amount.amount)

        tot_in = q2(ext_in + tr_in)
        tot_out = q2(ext_out + tr_out)
        closing = q2(base_bal + tot_in - tot_out)
        totals_by_cur[currency] = q2(totals_by_cur[currency] + closing)
        if currency == "CNY":
            cny_ext_in = q2(cny_ext_in + ext_in)
            cny_ext_out = q2(cny_ext_out + ext_out)

        # 汇率折算（SG-34 协同）：人民币恒为 1.000000；外币绝不静默使用默认汇率
        cny_eq: Decimal | None = None
        fx_rate_str: str | None = None
        fx_rate_date: date | None = None
        fx_src: str | None = None
        fx_miss = False
        if currency == "CNY":
            cny_eq = closing
            fx_rate_str = "1.000000"
            fx_rate_date = as_of
            fx_src = "本位币"
            sum_rounded_cny = q2(sum_rounded_cny + closing)
            sum_exact_cny += closing
        else:
            fx_hit = fx_lookup(currency, as_of) if fx_lookup is not None else None
            if fx_hit is None:
                fx_miss = True
                if currency not in missing_fx:
                    missing_fx.append(currency)
            else:
                rate_val, r_date, r_src, r_ver = fx_hit
                exact_val = closing * rate_val
                cny_eq = q2(exact_val)
                fx_rate_str = format(rate_val, ".6f")
                fx_rate_date = r_date
                fx_src = f"{r_src} ({r_ver})"
                sum_rounded_cny = q2(sum_rounded_cny + cny_eq)
                sum_exact_cny += exact_val

        account_rows.append(
            AccountBalanceSummary(
                account_label=label,
                account_id=reg.account_id if reg else None,
                bank_name=reg.bank_name if reg else "未建档账户",
                masked_no=reg.masked_no if reg else "",
                account_kind=reg.account_kind if reg else "general",
                status=reg.status if reg else "active",
                registered=reg is not None,
                currency=currency,  # type: ignore[arg-type]
                opening_as_of=ob.as_of if ob else None,
                opening_timing=timing,
                opening_balance=base_bal,
                external_inflow=ext_in,
                external_outflow=ext_out,
                internal_transfer_in=tr_in,
                internal_transfer_out=tr_out,
                total_inflow=tot_in,
                total_outflow=tot_out,
                closing_balance=closing,
                entry_count=len(reflected),
                pending_identity_count=len(acct_pending),
                cny_equivalent=cny_eq,
                fx_rate_used=fx_rate_str,
                fx_rate_date=fx_rate_date,
                fx_source=fx_src,
                fx_missing=fx_miss,
            )
        )

    cny_only_total = totals_by_cur.get("CNY", D0)
    cons_avail = len(missing_fx) == 0
    cons_total: Decimal | None = sum_rounded_cny if cons_avail else None
    rounding_adj = q2(sum_rounded_cny - q2(sum_exact_cny)) if cons_avail else D0

    notes: list[str] = [
        "企业内部成对调拨在企业合计净额恒为 0.00，不重复计入外部收入或支出。",
    ]
    if in_transit_rows:
        notes.append(f"截至 {as_of.isoformat()} 存在 {len(in_transit_rows)} 笔单边未达内部调拨，已单独列示。")
    if missing_fx:
        notes.append(f"外币账户（{', '.join(missing_fx)}）缺少截至 {as_of.isoformat()} 的有效汇率快照，拒绝静默折算与跨币种合计。")

    return MultiAccountBalanceSnapshot(
        company=company,
        as_of=as_of,
        account_version=account_book.version,
        transfer_version=transfer_book.version,
        cashflow_version=cash_book.version,
        bank_version=bank_book.version,
        accounts=tuple(account_rows),
        totals_by_currency={k: format(v, ".2f") for k, v in sorted(totals_by_cur.items())},
        cny_only_total_balance=cny_only_total,
        cny_external_inflow_total=cny_ext_in,
        cny_external_outflow_total=cny_ext_out,
        cny_paired_transfer_volume=cny_paired_vol,
        cny_paired_transfer_net=cny_paired_net,
        cny_in_transit_net=cny_in_transit_net,
        paired_transfers=tuple(paired_rows),
        in_transit_transfers=tuple(in_transit_rows),
        has_foreign_currency=has_foreign,
        consolidated_cny_available=cons_avail,
        consolidated_cny_total=cons_total,
        fx_rounding_adjustment_cny=rounding_adj,
        missing_fx_currencies=tuple(missing_fx),
        notes=tuple(notes),
    )


def build_multi_account_forecast(
    *,
    company: str,
    start_date: date,
    horizon_days: int,
    account_book: TreasuryAccountBook,
    transfer_book: InternalTransferBook,
    cash_book: CashflowBook,
    open_book: OpenItemBook,
    bank_book: BankEntryBook,
    alloc_book: AllocationBook,
    held_requests: Iterable[HeldRequestItem] = (),
    filter_account_label: str | None = None,
) -> MultiAccountForecastSnapshot:
    """分人民币账户及企业多账户汇总现金流预测（仅人民币口径；外币不混算）。"""
    end_date = start_date + timedelta(days=horizon_days - 1)
    bal_snap = build_multi_account_balances(
        company=company,
        as_of=start_date,
        account_book=account_book,
        transfer_book=transfer_book,
        cash_book=cash_book,
        bank_book=bank_book,
    )
    cny_accounts = [a for a in bal_snap.accounts if a.currency == "CNY" and a.status == "active"]
    if filter_account_label:
        cny_accounts = [a for a in cny_accounts if a.account_label == filter_account_label]

    account_labels = {a.account_label for a in cny_accounts}

    # 分账户规划事件（CNY）
    acct_events: dict[str, dict[date, list[tuple[Decimal, str]]]] = {
        a.account_label: defaultdict(list) for a in cny_accounts
    }
    unassigned_events: dict[date, list[tuple[Decimal, str]]] = defaultdict(list)

    for ev in cash_book.planned_events:
        if ev.amount.currency != "CNY":
            continue
        if not (start_date <= ev.scheduled_on <= end_date):
            continue
        signed = ev.amount.amount if ev.direction == "inflow" else -ev.amount.amount
        if ev.account_label and ev.account_label in account_labels:
            acct_events[ev.account_label][ev.scheduled_on].append((signed, ev.reference))
        elif not filter_account_label:
            unassigned_events[ev.scheduled_on].append((signed, ev.reference))

    # 未核销人民币应付未结项（仅在全企业汇总视图计入未归属账户流出，不重复计入单账户）
    open_cut = open_book.through(start_date)
    alloc_cut = alloc_book.through(start_date)
    item_rem = alloc_cut.item_remaining_map(open_cut)
    if not filter_account_label:
        for it in open_cut.items:
            if it.direction != "payable" or it.original_amount.currency != "CNY":
                continue
            rem = item_rem.get(it.item_id, D0)
            if rem <= D0:
                continue
            pay_day = max(start_date, it.due_on)
            if pay_day <= end_date:
                unassigned_events[pay_day].append((-rem, it.source_ref))

    # 计算分账户逐日预测
    acct_rows: list[AccountForecastRow] = []
    for a in cny_accounts:
        running = a.closing_balance
        tot_in = D0
        tot_out = D0
        min_bal = running
        first_gap: date | None = start_date if running < D0 else None
        daily: list[AccountDailyPoint] = []
        cursor = start_date
        while cursor <= end_date:
            day_open = running
            evs = acct_events[a.account_label].get(cursor, [])
            d_in = q2(sum((amt for amt, _ in evs if amt > D0), D0))
            d_out = q2(sum((-amt for amt, _ in evs if amt < D0), D0))
            running = q2(day_open + d_in - d_out)
            tot_in = q2(tot_in + d_in)
            tot_out = q2(tot_out + d_out)
            if running < min_bal:
                min_bal = running
            if first_gap is None and running < D0:
                first_gap = cursor
            daily.append(
                AccountDailyPoint(
                    day=cursor,
                    opening_balance=day_open,
                    inflow=d_in,
                    outflow=d_out,
                    closing_balance=running,
                    event_refs=tuple(ref for _, ref in evs),
                )
            )
            cursor += timedelta(days=1)
        acct_rows.append(
            AccountForecastRow(
                account_label=a.account_label,
                currency="CNY",
                start_balance=a.closing_balance,
                total_inflow=tot_in,
                total_outflow=tot_out,
                ending_balance=running,
                min_balance=min_bal,
                first_gap_day=first_gap,
                daily=tuple(daily),
            )
        )

    # 汇总全企业多账户人民币现金流
    cons_start = q2(sum((r.start_balance for r in acct_rows), D0))
    running_cons = cons_start
    cons_in = D0
    cons_out = D0
    cons_min = running_cons
    cons_gap: date | None = start_date if running_cons < D0 else None
    unass_in = D0
    unass_out = D0

    cursor = start_date
    day_idx = 0
    while cursor <= end_date:
        a_in = q2(sum((r.daily[day_idx].inflow for r in acct_rows), D0))
        a_out = q2(sum((r.daily[day_idx].outflow for r in acct_rows), D0))
        u_evs = unassigned_events.get(cursor, [])
        u_in = q2(sum((amt for amt, _ in u_evs if amt > D0), D0))
        u_out = q2(sum((-amt for amt, _ in u_evs if amt < D0), D0))
        unass_in = q2(unass_in + u_in)
        unass_out = q2(unass_out + u_out)
        d_in = q2(a_in + u_in)
        d_out = q2(a_out + u_out)
        running_cons = q2(running_cons + d_in - d_out)
        cons_in = q2(cons_in + d_in)
        cons_out = q2(cons_out + d_out)
        if running_cons < cons_min:
            cons_min = running_cons
        if cons_gap is None and running_cons < D0:
            cons_gap = cursor
        cursor += timedelta(days=1)
        day_idx += 1

    held_total = q2(sum((h.requested_amount.amount for h in held_requests if h.requested_amount.currency == "CNY"), D0))
    in_transit_total = q2(sum((r.amount.amount for r in bal_snap.in_transit_transfers if r.amount.currency == "CNY"), D0))

    notes = [
        "多账户人民币预测仅汇总人民币账户；内部成对调拨净额为零，不重复计为企业收支。",
        "被暂缓的超额付款申请已排除出流出（excluded_held_total 单独披露）。",
    ]
    if bal_snap.has_foreign_currency:
        notes.append("存在外币账户未纳入本人民币资金流预测，请通过多币种余额与汇率快照视图单独核对。")

    return MultiAccountForecastSnapshot(
        company=company,
        start_date=start_date,
        end_date=end_date,
        horizon_days=horizon_days,
        filter_account_label=filter_account_label,
        account_forecasts=tuple(acct_rows),
        unassigned_outflow_total=unass_out,
        unassigned_inflow_total=unass_in,
        in_transit_transfer_total=in_transit_total,
        consolidated_start_balance=cons_start,
        consolidated_total_inflow=cons_in,
        consolidated_total_outflow=cons_out,
        consolidated_ending_balance=running_cons,
        consolidated_min_balance=cons_min,
        first_gap_day=cons_gap,
        excluded_held_total=held_total,
        notes=tuple(notes),
    )


__all__ = ["build_multi_account_balances", "build_multi_account_forecast"]
