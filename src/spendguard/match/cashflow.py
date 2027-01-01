"""确定性七日现金流预测与未确认匹配歧义双情景计算引擎（SG-12 · V2.2）。

硬约束：
1. 全程 Decimal 精确计算，绝不使用 float。
2. 期初余额已反映的实际银行扣款绝不重复扣减：
   - 银行流水确认核销某应付未结项后，该应付剩余额度变为 0，不再计入未来待付；
   - 若银行扣款存在待确认匹配候选（未确认、未拒绝），则并排计算「按同笔匹配处理（不重扣）」与
     「若实际无关（原计划仍需付）」两种情景，显式暴露歧义，绝不静默替财务选一边；
   - 若人工已明确拒绝匹配，则同时保留银行实际余额变化与原应付待付计划。
3. 情景模拟仅只读计算（mutates_real_ledger=False），绝不修改真实应收或账本；
   被暂缓的超额申请显式列入 excluded_held_requests，不计入流出。
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from typing import Iterable

from ..contracts.calendar import HeldRequestItem
from ..contracts.cashflow import (
    ARScenarioMode,
    CashflowBook,
    CashflowForecastSnapshot,
    DailyForecastPoint,
    DrilldownEvent,
    MatchAssumptionMode,
    ScenarioForecast,
    UnconfirmedMatchPair,
)
from ..contracts.money import CurrencyScopeError, Money, q2, require_cny
from ..contracts.reconciliation import (
    AllocationBook,
    BankEntryBook,
    OpenItemBook,
    ReconciliationDecisionBook,
)
from ..match.reconciliation import build_match_candidates

D0 = Decimal("0.00")


def _compute_single_scenario(
    *,
    scenario_id: str,
    label: str,
    ar_mode: ARScenarioMode,
    ar_assumed_inflow: Decimal,
    ar_assumed_on: date | None,
    match_assumption: MatchAssumptionMode,
    start_date: date,
    end_date: date,
    current_balance: Decimal,
    reflected_actual_events: list[DrilldownEvent],
    planned_outflows: list[DrilldownEvent],
    planned_inflows: list[DrilldownEvent],
    ar_open_refs: list[str],
    ar_counterparties: str,
) -> ScenarioForecast:
    if ar_assumed_on is not None and not start_date <= ar_assumed_on <= end_date:
        ar_assumed_inflow = D0
        ar_assumed_on = None
    day_events: dict[date, list[DrilldownEvent]] = defaultdict(list)
    for ev in reflected_actual_events:
        day_events[start_date].append(ev)
    for ev in planned_outflows:
        day_events[ev.event_date].append(ev)
    for ev in planned_inflows:
        day_events[ev.event_date].append(ev)

    if ar_assumed_inflow > D0 and ar_assumed_on is not None:
        inflow_day = ar_assumed_on
        day_events[inflow_day].append(
            DrilldownEvent(
                event_id=f"SCEN-AR-{scenario_id}",
                event_date=inflow_day,
                source_kind="receivable_scenario",
                source_id=",".join(ar_open_refs) or "AR",
                source_ref=",".join(ar_open_refs) or "AR",
                label=f"回款情景假设（{label}）",
                counterparty=ar_counterparties or "应收客户",
                planned_or_actual="scenario_assumption",
                signed_delta=q2(ar_assumed_inflow),
                detail=f"假设回款 ¥{ar_assumed_inflow:.2f}（仅情景测算，不冲减真实应收）",
            )
        )

    running = q2(current_balance)
    total_in = D0
    total_out = D0
    min_bal = running
    first_gap: date | None = start_date if running < D0 else None
    daily_points: list[DailyForecastPoint] = []

    cursor = start_date
    while cursor <= end_date:
        day_opening = running
        evs = tuple(day_events.get(cursor, ()))
        d_in = q2(sum((e.signed_delta for e in evs if not e.already_reflected_in_opening and e.signed_delta > D0), D0))
        d_out = q2(sum((-e.signed_delta for e in evs if not e.already_reflected_in_opening and e.signed_delta < D0), D0))
        running = q2(day_opening + d_in - d_out)
        total_in = q2(total_in + d_in)
        total_out = q2(total_out + d_out)
        if running < min_bal:
            min_bal = running
        if first_gap is None and running < D0:
            first_gap = cursor
        daily_points.append(
            DailyForecastPoint(
                day=cursor,
                opening_balance=day_opening,
                inflow=d_in,
                outflow=d_out,
                closing_balance=running,
                events=evs,
            )
        )
        cursor += timedelta(days=1)

    prefix = {
        "confirmed_only": "已核实口径 · ",
        "assume_matched": "假设待确认扣款与在途为同笔（不重扣） · ",
        "assume_unrelated": "假设待确认扣款无关（原应付仍需支付） · ",
    }[match_assumption]
    formula = f"{prefix}起始银行余额 ¥{current_balance:.2f} + 预计流入 ¥{total_in:.2f} − 未来待付 ¥{total_out:.2f} = ¥{running:.2f}"
    return ScenarioForecast(
        scenario_id=scenario_id,
        label=label,
        ar_mode=ar_mode,
        ar_assumed_inflow=q2(ar_assumed_inflow),
        ar_assumed_on=ar_assumed_on if ar_assumed_inflow > D0 else None,
        match_assumption=match_assumption,
        opening_balance=q2(current_balance),
        total_inflow=total_in,
        total_outflow=total_out,
        ending_balance=running,
        min_balance=min_bal,
        first_gap_day=first_gap,
        formula=formula,
        daily=tuple(daily_points),
    )


def build_cashflow_forecast(
    cash_book: CashflowBook,
    open_book: OpenItemBook,
    bank_book: BankEntryBook,
    alloc_book: AllocationBook,
    dec_book: ReconciliationDecisionBook,
    *,
    start_date: date,
    horizon_days: int = 7,
    ar_collection_on: date | None = None,
    partial_ar_amount: Decimal | None = None,
    held_requests: Iterable[HeldRequestItem] = (),
    match_window_days: int = 30,
) -> CashflowForecastSnapshot:
    """构建确定性 N 日（默认 7 日）现金流预测快照与未确认匹配双情景。"""
    open_book = open_book.through(start_date)
    bank_book = bank_book.through(start_date)
    alloc_book = alloc_book.through(start_date)
    dec_book = dec_book.through(start_date)
    end_date = start_date + timedelta(days=horizon_days - 1)
    ar_day = ar_collection_on or min(end_date, start_date + timedelta(days=2))

    # 1. 期初银行余额与已记账实际银行流水口径（绝不重复扣减期初已含扣款）
    ob = cash_book.latest_opening_on_or_before(start_date)
    base_balance = ob.balance_amount if ob else D0
    base_date = ob.as_of if ob else start_date
    timing = ob.balance_timing if ob else "start_of_day"

    if ob:
        require_cny(ob.currency)
    for item in open_book.items:
        require_cny(item.original_amount.currency)
    matchable_banks = bank_book.matchable_entries()
    for entry in matchable_banks:
        require_cny(entry.amount.currency)
    accounts = {e.account_label for e in matchable_banks}
    if ob:
        accounts.add(ob.account_label)
    if len(accounts) > 1:
        raise CurrencyScopeError("单账户预测无法合并不同银行账户，请核实期初余额与流水归属")
    reflected_banks = [
        e for e in matchable_banks
        if e.booked_on <= start_date and (
            e.booked_on >= base_date if timing == "start_of_day" else e.booked_on > base_date
        )
    ]
    actual_debits = q2(sum((e.amount.amount for e in reflected_banks if e.direction == "outflow"), D0))
    actual_credits = q2(sum((e.amount.amount for e in reflected_banks if e.direction == "inflow"), D0))
    current_balance = q2(base_balance + actual_credits - actual_debits)

    # 已含在当前余额中的实际银行流水，作为可点击追溯明细（already_reflected_in_opening=True，不再二次扣减）
    reflected_actual_events: list[DrilldownEvent] = []
    if ob is not None:
        reflected_actual_events.append(
            DrilldownEvent(
                event_id=f"OPEN-{ob.snapshot_id}",
                event_date=start_date,
                source_kind="opening_balance",
                source_id=ob.snapshot_id,
                source_ref=ob.reference,
                label=f"{ob.account_label} 期初余额（{ob.as_of.isoformat()}）",
                counterparty=ob.account_label,
                planned_or_actual="actual",
                signed_delta=D0,
                already_reflected_in_opening=True,
                detail=f"登记余额 ¥{base_balance:.2f}（{timing}），折算当前可用余额 ¥{current_balance:.2f}",
            )
        )
    # 展示所有 <= start_date 的已入账流水（无论 start_of_day 还是 after_booked_entries，均标记已计入余额不重扣）
    booked_up_to_start = [e for e in matchable_banks if e.booked_on <= start_date]
    for b in booked_up_to_start:
        signed = -b.amount.amount if b.direction == "outflow" else b.amount.amount
        reflected_actual_events.append(
            DrilldownEvent(
                event_id=f"BK-{b.entry_id}",
                event_date=start_date,
                source_kind="bank_actual",
                source_id=b.entry_id,
                source_ref=b.bank_txn_id or b.entry_id,
                label=f"银行实际{'扣款' if b.direction == 'outflow' else '入账'} {b.bank_txn_id}（已反映于当前余额，不重扣）",
                counterparty=b.counterparty,
                planned_or_actual="actual",
                signed_delta=signed,
                already_reflected_in_opening=True,
                linked_bank_entry_id=b.entry_id,
                detail=f"交易日 {b.booked_on.isoformat()} · ¥{b.amount.amount:.2f} · 附言：{b.memo or '无'}",
            )
        )

    # 2. 识别应付未结项（已核销部分自动扣减，避免重复计入未来待付）
    item_rem = alloc_book.item_remaining_map(open_book)
    confirmed_payables_removed = D0
    all_unsettled_payable_events: dict[str, DrilldownEvent] = {}

    for item in open_book.items:
        if item.direction != "payable":
            continue
        allocated = alloc_book.item_allocated(item.item_id)
        rem = item_rem.get(item.item_id, item.original_amount.amount)
        if item.due_on <= end_date:
            confirmed_payables_removed = q2(confirmed_payables_removed + allocated)
        if rem <= D0 or item.due_on > end_date:
            continue
        pay_day = max(start_date, item.due_on)
        all_unsettled_payable_events[item.item_id] = DrilldownEvent(
            event_id=f"AP-{item.item_id}",
            event_date=pay_day,
            source_kind="payable_open_item",
            source_id=item.item_id,
            source_ref=item.source_ref,
            label=f"应付待付 {item.source_ref}（{item.counterparty}）",
            counterparty=item.counterparty,
            planned_or_actual="committed",
            signed_delta=-rem,
            linked_open_item_id=item.item_id,
            detail=f"原额 ¥{item.original_amount.amount:.2f}，已核销 ¥{allocated:.2f}，红冲 ¥{alloc_book.item_credit(item.item_id):.2f}，待付 ¥{rem:.2f}，到期日 {item.due_on.isoformat()}",
        )

    # 3. 识别未确认的银行扣款 ↔ 应付未结项匹配歧义（仅看 <= start_date 的已入账支出流水）
    bank_rem = alloc_book.bank_remaining_map(bank_book)
    pending_cands = build_match_candidates(
        open_book,
        bank_book,
        decisions=dec_book,
        bank_remaining=bank_rem,
        item_remaining=item_rem,
        window_days=match_window_days,
    )
    banks_by_id = {e.entry_id: e for e in bank_book.entries}
    items_by_id = {i.item_id: i for i in open_book.items}
    unconfirmed_pairs: list[UnconfirmedMatchPair] = []
    ambiguous_deduct_by_item: dict[str, Decimal] = defaultdict(lambda: D0)

    # 展示所有候选，但假设分支只使用互相兼容的一组完整分配。
    # 不确认任何候选，也不能把同一笔现金分给多个相互排斥的假设。
    available_bank = dict(bank_rem)
    available_item = dict(item_rem)
    simulated = []
    for c in pending_cands:
        if c.status != "pending" or c.direction != "outflow":
            continue
        # 必须关联到已反映在当前余额内的实际支出流水（booked_on <= start_date）
        if not all(bid in banks_by_id and banks_by_id[bid].booked_on <= start_date for bid in c.bank_entry_ids):
            continue
        for leg in c.legs:
            if leg.open_item_id not in all_unsettled_payable_events:
                continue
            b = banks_by_id[leg.bank_entry_id]
            it = items_by_id[leg.open_item_id]
            unconfirmed_pairs.append(
                UnconfirmedMatchPair(
                    candidate_id=c.candidate_id,
                    bank_entry_id=b.entry_id,
                    bank_txn_id=b.bank_txn_id,
                    open_item_id=it.item_id,
                    source_ref=it.source_ref,
                    counterparty=it.counterparty,
                    amount=leg.suggested_amount,
                    kind=c.kind,
                    ambiguity_flag=c.ambiguity_flag,
                    detail="；".join(c.reasons),
                )
            )
            # 在「假设匹配」分支下，每笔应付最多抵减其剩余未付额
        if not any(leg.open_item_id in all_unsettled_payable_events for leg in c.legs):
            continue
        banks_needed: dict[str, Decimal] = defaultdict(lambda: D0)
        items_needed: dict[str, Decimal] = defaultdict(lambda: D0)
        for leg in c.legs:
            banks_needed[leg.bank_entry_id] += leg.suggested_amount.amount
            items_needed[leg.open_item_id] += leg.suggested_amount.amount
        if (any(amt > available_bank[bid] for bid, amt in banks_needed.items())
                or any(amt > available_item[iid] for iid, amt in items_needed.items())):
            continue
        for bid, amt in banks_needed.items():
            available_bank[bid] -= amt
        for iid, amt in items_needed.items():
            available_item[iid] -= amt
            ambiguous_deduct_by_item[iid] += amt
        simulated.append(c.candidate_id)

    has_ambiguity = bool(unconfirmed_pairs)

    # 4. 非采购类固定/计划收支事件（如工资 70,000、租金 25,000）
    fixed_outflows: list[DrilldownEvent] = []
    fixed_inflows: list[DrilldownEvent] = []
    for ev in cash_book.planned_events:
        if not (start_date <= ev.scheduled_on <= end_date):
            continue
        require_cny(ev.amount.currency)
        delta = -ev.amount.amount if ev.direction == "outflow" else ev.amount.amount
        de = DrilldownEvent(
            event_id=f"PE-{ev.event_id}",
            event_date=ev.scheduled_on,
            source_kind="planned_event",
            source_id=ev.event_id,
            source_ref=ev.reference,
            label=ev.title,
            counterparty=ev.counterparty,
            planned_or_actual="committed" if ev.certainty == "committed" else "scenario_assumption",
            signed_delta=delta,
            detail=f"{ev.category} · 计划日 {ev.scheduled_on.isoformat()} · ¥{ev.amount.amount:.2f}",
        )
        if ev.direction == "outflow":
            fixed_outflows.append(de)
        else:
            fixed_inflows.append(de)

    # 5. 被暂缓的超额付款申请（显式排除出流出，保留追溯）
    excluded_held = tuple(
        DrilldownEvent(
            event_id=f"HELD-{h.request_no}",
            event_date=start_date,
            source_kind="excluded_held_request",
            source_id=h.request_no,
            source_ref=h.request_no,
            label=f"暂缓申请 {h.request_no}（已排除出资金预测流出）",
            counterparty=h.supplier,
            planned_or_actual="excluded",
            signed_delta=D0,
            already_reflected_in_opening=True,
            detail=f"申请 ¥{h.requested_amount.amount:.2f}"
            + (f"，超额 ¥{h.overage_amount.amount:.2f}" if h.overage_amount else "")
            + f"；原因：{'；'.join(h.hold_reasons)}",
        )
        for h in held_requests
    )

    # 6. 应收真实未结总额（供全额/部分/延期三种回款情景测算，绝不改写真实应收）
    ar_items = [i for i in open_book.items if i.direction == "receivable" and item_rem.get(i.item_id, D0) > D0]
    total_ar_rem = q2(sum((item_rem[i.item_id] for i in ar_items), D0))
    ar_refs = [i.source_ref for i in ar_items]
    ar_cps = "、".join(dict.fromkeys(i.counterparty for i in ar_items))

    default_partial = min(total_ar_rem, q2(partial_ar_amount if partial_ar_amount is not None else Decimal("20000.00")))
    ar_variants: list[tuple[ARScenarioMode, str, Decimal]] = [
        ("full", "全额回款", total_ar_rem),
        ("partial", f"部分回款 ¥{default_partial:.2f}", default_partial),
        ("delayed", "回款延期（¥0.00）", D0),
    ]

    # 构造「假设待确认扣款匹配」的应付列表（剔除已由待确认扣款覆盖的应付额）
    matched_payable_events: list[DrilldownEvent] = []
    for iid, ev in all_unsettled_payable_events.items():
        deduct = ambiguous_deduct_by_item.get(iid, D0)
        rem_after = q2((-ev.signed_delta) - deduct)
        if rem_after > D0:
            matched_payable_events.append(ev.model_copy(update={"signed_delta": -rem_after}))

    unrelated_payable_events = list(all_unsettled_payable_events.values())

    scenarios: list[ScenarioForecast] = []
    if has_ambiguity:
        # 未确认匹配存在时，并排输出「假设同笔匹配」与「假设无关仍需付」两套情景
        for mode, ar_label, ar_amt in ar_variants:
            scenarios.append(
                _compute_single_scenario(
                    scenario_id=f"{mode}_assume_matched",
                    label=f"{ar_label} · 假设待确认扣款匹配",
                    ar_mode=mode,
                    ar_assumed_inflow=ar_amt,
                    ar_assumed_on=ar_day,
                    match_assumption="assume_matched",
                    start_date=start_date,
                    end_date=end_date,
                    current_balance=current_balance,
                    reflected_actual_events=reflected_actual_events,
                    planned_outflows=matched_payable_events + fixed_outflows,
                    planned_inflows=fixed_inflows,
                    ar_open_refs=ar_refs,
                    ar_counterparties=ar_cps,
                )
            )
            scenarios.append(
                _compute_single_scenario(
                    scenario_id=f"{mode}_assume_unrelated",
                    label=f"{ar_label} · 假设扣款无关（原应付仍需付）",
                    ar_mode=mode,
                    ar_assumed_inflow=ar_amt,
                    ar_assumed_on=ar_day,
                    match_assumption="assume_unrelated",
                    start_date=start_date,
                    end_date=end_date,
                    current_balance=current_balance,
                    reflected_actual_events=reflected_actual_events,
                    planned_outflows=unrelated_payable_events + fixed_outflows,
                    planned_inflows=fixed_inflows,
                    ar_open_refs=ar_refs,
                    ar_counterparties=ar_cps,
                )
            )
    else:
        for mode, ar_label, ar_amt in ar_variants:
            scenarios.append(
                _compute_single_scenario(
                    scenario_id=f"{mode}_confirmed",
                    label=f"{ar_label} · 已核实口径",
                    ar_mode=mode,
                    ar_assumed_inflow=ar_amt,
                    ar_assumed_on=ar_day,
                    match_assumption="confirmed_only",
                    start_date=start_date,
                    end_date=end_date,
                    current_balance=current_balance,
                    reflected_actual_events=reflected_actual_events,
                    planned_outflows=unrelated_payable_events + fixed_outflows,
                    planned_inflows=fixed_inflows,
                    ar_open_refs=ar_refs,
                    ar_counterparties=ar_cps,
                )
            )

    notes = [
        "期初银行余额已反映的银行实际扣款不会在未来流出中重复扣减。",
        "情景假设（全额/部分/延期回款）仅用于只读预测，绝不改写真实应收或企业账本。",
    ]
    if not start_date <= ar_day <= end_date:
        notes.append("假设回款日不在预测窗口内，本期不计入该笔流入。")
    if has_ambiguity:
        notes.append("匹配情景仅演示一组不超额的候选组合，未执行核销。使用候选 " + "、".join(simulated))
        notes.append(
            f"检测到 {len(unconfirmed_pairs)} 组待人工确认的银行扣款与应付匹配候选，已并排计算「假设匹配」与「假设无关」双情景，确认前绝不自动核销。"
        )
    if excluded_held:
        notes.append(f"另有 {len(excluded_held)} 笔被暂缓的超额付款申请已从未来流出中排除，可在明细中追溯。")

    return CashflowForecastSnapshot(
        calc_version="SG-12-v2",
        start_date=start_date,
        end_date=end_date,
        horizon_days=horizon_days,
        cashflow_version=cash_book.version,
        allocation_version=alloc_book.version,
        decision_version=dec_book.version,
        mutates_real_ledger=False,
        opening_balance_before_day_entries=base_balance,
        current_bank_balance=current_balance,
        actual_booked_debits_reflected=actual_debits,
        actual_booked_credits_reflected=actual_credits,
        confirmed_payables_removed=confirmed_payables_removed,
        total_ar_remaining=total_ar_rem,
        has_unconfirmed_match_ambiguity=has_ambiguity,
        unconfirmed_match_pairs=tuple(unconfirmed_pairs),
        excluded_held_requests=excluded_held,
        scenarios=tuple(scenarios),
        notes=tuple(notes),
    )


__all__ = ["build_cashflow_forecast"]
