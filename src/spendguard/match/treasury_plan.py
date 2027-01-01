"""多账户资金调度建议与方案比较确定性引擎（SG-40 · P2）。

硬约束：
1. 全部金额严格使用 Decimal，禁止 float。
2. 严禁移动工资（payroll）、税款（tax）及 negotiable=False 的锁定款项（locked_items_moved=0）。
3. 比较原计划（baseline）与候选计划（账户间调拨 / 可协商微调+调拨）的逐日余额、最低余额、缺口、代价与假设。
4. 无可行解时明确列出全部冲突；任何建议与人工确认绝不触发自动转账。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
import itertools
import time
from typing import Any, Mapping, Sequence

from ..contracts.money import Money, exact_amount, fx_precision, q2
from ..contracts.treasury_plan import (
    PlanDailyPoint,
    ScheduleMoveSuggestion,
    TransferSuggestion,
    TreasuryPlanCandidate,
    TreasuryPlanComparison,
)

D0 = Decimal("0.00")
LOCKED_CATEGORIES = frozenset({"payroll", "tax"})


@dataclass(frozen=True)
class PlanObligation:
    obligation_id: str
    label: str
    account_label: str
    category: str
    amount: Decimal
    original_due_on: date
    negotiable: bool
    latest_allowed_on: date | None = None
    daily_late_fee_rate: Decimal = Decimal("0.0000")
    forfeited_discount: Decimal = D0

    @property
    def is_locked(self) -> bool:
        return (not self.negotiable) or (self.category in LOCKED_CATEGORIES)


@dataclass(frozen=True)
class PlanInflow:
    inflow_id: str
    label: str
    account_label: str
    amount: Decimal
    expected_on: date
    certainty: str = "confirmed"


def _days(start: date, end: date) -> list[date]:
    return [start + timedelta(days=n) for n in range((end - start).days + 1)]


def _simulate_plan(
    *,
    plan_id: str,
    name: str,
    start: date,
    end: date,
    opening: Mapping[str, Decimal],
    min_buffer: Decimal,
    obligations: Sequence[PlanObligation],
    inflows: Sequence[PlanInflow],
    due_overrides: Mapping[str, date],
    transfers: Sequence[TransferSuggestion],
    moves: Sequence[ScheduleMoveSuggestion],
    assumptions: Sequence[str],
) -> TreasuryPlanCandidate:
    balances = {k: q2(v) for k, v in opening.items()}
    costs = {m.obligation_id: m.cost.amount for m in moves}

    series: list[PlanDailyPoint] = []
    min_cons: Decimal | None = None
    min_acct: Decimal | None = None
    total_gap = D0
    conflicts: list[str] = []

    for d in _days(start, end):
        # 1. 当日确认回款入账
        for inf in inflows:
            if inf.expected_on == d:
                balances[inf.account_label] = q2(balances[inf.account_label] + inf.amount)
        # 2. 当日建议内部调拨（转出扣减本金+手续费，转入增加本金）
        for tr in transfers:
            if tr.transfer_on == d:
                balances[tr.from_account_label] = q2(balances[tr.from_account_label] - tr.amount.amount - tr.transfer_fee.amount)
                balances[tr.to_account_label] = q2(balances[tr.to_account_label] + tr.amount.amount)
        # 3. 当日到期付款支出
        day_obs: list[PlanObligation] = []
        for ob in obligations:
            eff_due = due_overrides.get(ob.obligation_id, ob.original_due_on)
            if eff_due == d:
                balances[ob.account_label] = q2(balances[ob.account_label] - ob.amount - costs.get(ob.obligation_id, D0))
                day_obs.append(ob)

        tot = q2(sum(balances.values(), D0))
        low_acct = min(balances.values()) if balances else D0
        if min_cons is None or tot < min_cons:
            min_cons = tot
        if min_acct is None or low_acct < min_acct:
            min_acct = low_acct

        # 当日缺口 = 各账户低于安全底线之和
        day_gap = D0
        for acct, bal in sorted(balances.items()):
            if bal < min_buffer:
                short = q2(min_buffer - bal)
                day_gap = q2(day_gap + short)
                locked_names = [o.label for o in day_obs if o.account_label == acct and o.is_locked]
                suffix = f"（含锁定刚性支出：{'、'.join(locked_names)}）" if locked_names else ""
                conflicts.append(
                    f"{d.isoformat()} 账户「{acct}」预计结余 ¥{bal:.2f} 低于底线 ¥{min_buffer:.2f}，缺口 ¥{short:.2f}{suffix}"
                )
        if day_gap > total_gap:
            total_gap = day_gap
        series.append(
            PlanDailyPoint(
                day=d,
                account_balances={k: format(v, ".2f") for k, v in sorted(balances.items())},
                total_balance=Money.of(tot),
                min_account_balance=Money.of(low_acct),
                daily_gap=Money.of(day_gap),
            )
        )

    ending = q2(sum(balances.values(), D0))
    transfer_cost = q2(sum((t.transfer_fee.amount for t in transfers), D0))
    move_cost = q2(sum((m.cost.amount for m in moves), D0))
    tot_cost = q2(transfer_cost + move_cost)
    feasible = (len(conflicts) == 0)

    return TreasuryPlanCandidate(
        plan_id=plan_id,
        name=name,
        feasible=feasible,
        daily_series=tuple(series),
        ending_balance=Money.of(ending),
        min_consolidated_balance=Money.of(min_cons if min_cons is not None else ending),
        min_account_balance=Money.of(min_acct if min_acct is not None else ending),
        total_gap=Money.of(total_gap),
        total_cost=Money.of(tot_cost),
        transfer_suggestions=tuple(transfers),
        schedule_moves=tuple(moves),
        assumptions=tuple(assumptions),
        conflicts=tuple(conflicts),
        locked_items_moved=0,
    )


def _greedy_transfers(
    *,
    start: date,
    end: date,
    opening: Mapping[str, Decimal],
    min_buffer: Decimal,
    obligations: Sequence[PlanObligation],
    inflows: Sequence[PlanInflow],
    due_overrides: Mapping[str, date],
    transfer_fee: Decimal,
    moves: Sequence[ScheduleMoveSuggestion] = (),
) -> list[TransferSuggestion]:
    """按日从富余人民币账户向缺口账户生成最小必要内部调拨建议，绝不动用低于安全底线的资金。"""
    balances = {k: q2(v) for k, v in opening.items()}
    costs = {m.obligation_id: m.cost.amount for m in moves}

    suggestions: list[TransferSuggestion] = []
    for d in _days(start, end):
        for inf in inflows:
            if inf.expected_on == d:
                balances[inf.account_label] = q2(balances[inf.account_label] + inf.amount)
        for ob in obligations:
            eff_due = due_overrides.get(ob.obligation_id, ob.original_due_on)
            if eff_due == d:
                balances[ob.account_label] = q2(balances[ob.account_label] - ob.amount - costs.get(ob.obligation_id, D0))

        deficits = [(acct, q2(min_buffer - bal)) for acct, bal in sorted(balances.items()) if bal < min_buffer]
        for dst, need in deficits:
            rem_need = need
            surpluses = sorted(
                [(acct, q2(bal - min_buffer - transfer_fee)) for acct, bal in balances.items() if acct != dst and q2(bal - min_buffer - transfer_fee) > D0],
                key=lambda x: (-x[1], x[0]),
            )
            for src, avail in surpluses:
                if rem_need <= D0:
                    break
                move_amt = min(rem_need, avail)
                if move_amt <= D0:
                    continue
                balances[src] = q2(balances[src] - move_amt - transfer_fee)
                balances[dst] = q2(balances[dst] + move_amt)
                rem_need = q2(rem_need - move_amt)
                suggestions.append(
                    TransferSuggestion(
                        from_account_label=src,
                        to_account_label=dst,
                        transfer_on=d,
                        amount=Money.of(move_amt),
                        transfer_fee=Money.of(transfer_fee),
                        reason=f"弥补 {d.isoformat()} 账户「{dst}」低于底线的资金缺口 ¥{move_amt:.2f}",
                    )
                )
    return suggestions


@fx_precision()
def compare_treasury_plans(
    *,
    company: str,
    as_of: date,
    horizon_end: date,
    account_opening_balances: Mapping[str, Decimal],
    min_account_buffer: Decimal,
    obligations: Sequence[PlanObligation],
    inflows: Sequence[PlanInflow],
    transfer_fee_per_tx: Decimal = D0,
) -> TreasuryPlanComparison:
    """比较原计划与两套候选调度方案，严禁移动锁定项，无可行解时列明全部冲突。"""
    if horizon_end < as_of:
        raise ValueError("规划截止日不得早于起始日")
    if (horizon_end - as_of).days >= 366:
        raise ValueError("单次规划最多覆盖 366 天")
    for values in (account_opening_balances.values(), (min_account_buffer, transfer_fee_per_tx)):
        for amount in values:
            exact_amount(amount)
    if len({o.obligation_id for o in obligations}) != len(obligations):
        raise ValueError("付款编号重复")
    if len({i.inflow_id for i in inflows}) != len(inflows):
        raise ValueError("回款编号重复")
    for item in (*obligations, *inflows):
        if item.account_label not in account_opening_balances:
            raise ValueError("收付款账户缺少期初余额")
        if exact_amount(item.amount) <= D0:
            raise ValueError("收付款金额须为正数")
    for ob in obligations:
        if not as_of <= ob.original_due_on <= horizon_end:
            raise ValueError("付款日期超出规划期")
        if ob.latest_allowed_on and ob.latest_allowed_on < ob.original_due_on:
            raise ValueError("可协商截止日早于应付日")
        if exact_amount(ob.forfeited_discount) < D0 or ob.daily_late_fee_rate < D0:
            raise ValueError("调度成本不得为负")
    if any(not as_of <= i.expected_on <= horizon_end for i in inflows):
        raise ValueError("回款日期超出规划期")
    if min_account_buffer < D0:
        raise ValueError("账户安全底线不得为负数")
    if transfer_fee_per_tx < D0:
        raise ValueError("单笔内部调拨手续费不得为负数")

    uncertain = [inf for inf in inflows if inf.certainty != "confirmed"]
    base_assumptions: list[str] = [
        f"单账户最低安全底线：¥{q2(min_account_buffer):.2f}",
        "工资（payroll）、税款（tax）及 negotiable=False 的刚性款项全程锁定，绝不延后或挪动。",
        "全部调度建议均为只读测算，人工确认亦不触发自动转账。",
    ]
    if uncertain:
        base_assumptions.append(
            f"已排除 {len(uncertain)} 笔未确认回款（合计 ¥{q2(sum((i.amount for i in uncertain), D0)):.2f}），仅确认回款可用于覆盖支出。"
        )

    inflows = [i for i in inflows if i.certainty == "confirmed"]

    # 1. 原计划（Baseline）
    baseline = _simulate_plan(
        plan_id="PLAN-BASELINE",
        name="原计划（不调拨、不延后）",
        start=as_of,
        end=horizon_end,
        opening=account_opening_balances,
        min_buffer=min_account_buffer,
        obligations=obligations,
        inflows=inflows,
        due_overrides={},
        transfers=[],
        moves=[],
        assumptions=base_assumptions,
    )

    # 2. 候选方案 A：纯多账户内部调拨平衡（不动任何付款日期）
    tr_a = _greedy_transfers(
        start=as_of,
        end=horizon_end,
        opening=account_opening_balances,
        min_buffer=min_account_buffer,
        obligations=obligations,
        inflows=inflows,
        due_overrides={},
        transfer_fee=transfer_fee_per_tx,
    )
    cand_a = _simulate_plan(
        plan_id="PLAN-TRANSFER-ONLY",
        name="候选方案 A：仅多账户内部调拨平衡",
        start=as_of,
        end=horizon_end,
        opening=account_opening_balances,
        min_buffer=min_account_buffer,
        obligations=obligations,
        inflows=inflows,
        due_overrides={},
        transfers=tr_a,
        moves=[],
        assumptions=base_assumptions + [f"单笔内部调拨假设手续费 ¥{q2(transfer_fee_per_tx):.2f}，当日到账。"],
    )

    # 3. 候选方案 B：可协商款项延后至允许最晚日（严禁触碰锁定项）+ 最小内部调拨
    due_overrides_b: dict[str, date] = {}
    moves_b: list[ScheduleMoveSuggestion] = []
    for ob in obligations:
        if ob.is_locked:
            continue
        target_day = min(ob.latest_allowed_on, horizon_end) if ob.latest_allowed_on else ob.original_due_on
        if target_day > ob.original_due_on:
            delay_days = (target_day - ob.original_due_on).days
            late_fee = q2(ob.amount * ob.daily_late_fee_rate * Decimal(delay_days))
            cost = q2(ob.forfeited_discount + late_fee)
            due_overrides_b[ob.obligation_id] = target_day
            moves_b.append(
                ScheduleMoveSuggestion(
                    obligation_id=ob.obligation_id,
                    label=ob.label,
                    account_label=ob.account_label,
                    from_date=ob.original_due_on,
                    to_date=target_day,
                    amount=Money.of(ob.amount),
                    cost=Money.of(cost),
                    reason=f"在合同允许协商窗内延后 {delay_days} 天（放弃折扣 ¥{ob.forfeited_discount:.2f} + 滞纳费 ¥{late_fee:.2f}）",
                )
            )
    tr_b = _greedy_transfers(
        start=as_of,
        end=horizon_end,
        opening=account_opening_balances,
        min_buffer=min_account_buffer,
        obligations=obligations,
        inflows=inflows,
        due_overrides=due_overrides_b,
        moves=moves_b,
        transfer_fee=transfer_fee_per_tx,
    )
    cand_b = _simulate_plan(
        plan_id="PLAN-TRANSFER-AND-NEGOTIABLE",
        name="候选方案 B：可协商款项微调 + 内部调拨组合",
        start=as_of,
        end=horizon_end,
        opening=account_opening_balances,
        min_buffer=min_account_buffer,
        obligations=obligations,
        inflows=inflows,
        due_overrides=due_overrides_b,
        transfers=tr_b,
        moves=moves_b,
        assumptions=base_assumptions
        + [
            "仅在可协商应付的 [original_due_on, latest_allowed_on] 窗口内调整，绝不移动锁定项。",
            f"单笔内部调拨假设手续费 ¥{q2(transfer_fee_per_tx):.2f}。",
        ],
    )

    candidates = (cand_a, cand_b)
    all_plans = (baseline,) + candidates
    feasible_plans = [p for p in all_plans if p.feasible]
    if feasible_plans:
        # 优先可行方案中总代价最低，再选最低账户余额更高者
        best = min(feasible_plans, key=lambda p: (p.total_cost.amount, -p.min_account_balance.amount, len(p.transfer_suggestions)))
        recommended_id = best.plan_id
        infeasible_conflicts: tuple[str, ...] = ()
    else:
        recommended_id = None
        infeasible_conflicts = (
            "所有调度方案均无法满足安全资金底线（锁定刚性支出不得挪动），冲突明细如下：",
        ) + tuple(dict.fromkeys(c for plan in all_plans for c in plan.conflicts))

    return TreasuryPlanComparison(
        company=company,
        as_of=as_of,
        horizon_end=horizon_end,
        min_account_buffer=Money.of(min_account_buffer),
        baseline=baseline,
        candidates=candidates,
        recommended_plan_id=recommended_id,
        infeasible_conflicts=infeasible_conflicts,
    )


MAX_EXHAUSTIVE_NEGOTIABLE = 6
MAX_EXHAUSTIVE_STATES = 4096


@fx_precision()
def benchmark_greedy_vs_exhaustive(
    *,
    company: str,
    as_of: date,
    horizon_end: date,
    account_opening_balances: Mapping[str, Decimal],
    min_account_buffer: Decimal,
    obligations: Sequence[PlanObligation],
    inflows: Sequence[PlanInflow],
    transfer_fee_per_tx: Decimal = D0,
    max_states: int = MAX_EXHAUSTIVE_STATES,
) -> dict[str, Any]:
    """SG-73：在小规模有上限样本上对照贪心方案与穷举参考方案，验证锁定项零移动与逐日无越界。"""
    t0 = time.perf_counter_ns()
    greedy_comp = compare_treasury_plans(
        company=company,
        as_of=as_of,
        horizon_end=horizon_end,
        account_opening_balances=account_opening_balances,
        min_account_buffer=min_account_buffer,
        obligations=obligations,
        inflows=inflows,
        transfer_fee_per_tx=transfer_fee_per_tx,
    )
    greedy_ms = round((time.perf_counter_ns() - t0) / 1_000_000, 3)

    confirmed_inflows = [i for i in inflows if i.certainty == "confirmed"]
    greedy_all = (greedy_comp.baseline,) + greedy_comp.candidates
    greedy_feasible = [p for p in greedy_all if p.feasible]
    greedy_best = (
        min(greedy_feasible, key=lambda p: (p.total_cost.amount, -p.min_account_balance.amount, len(p.transfer_suggestions)))
        if greedy_feasible
        else None
    )

    # 锁定项（payroll/tax/negotiable=False）严格固定在 original_due_on，零移动
    negotiables = [ob for ob in obligations if not ob.is_locked]
    choice_lists: list[list[date]] = []
    state_space = 1
    for ob in negotiables:
        upper = min(ob.latest_allowed_on, horizon_end) if ob.latest_allowed_on else ob.original_due_on
        days_opts = _days(ob.original_due_on, upper)
        choice_lists.append(days_opts)
        state_space *= len(days_opts)

    within_bounds = (len(negotiables) <= MAX_EXHAUSTIVE_NEGOTIABLE and state_space <= max_states)
    if not within_bounds:
        return {
            "company": company,
            "as_of": as_of.isoformat(),
            "horizon_end": horizon_end.isoformat(),
            "optimality_claim": "candidate_scope_only_not_globally_optimal",
            "within_exhaustive_bounds": False,
            "state_space_size": state_space,
            "max_states_cap": max_states,
            "greedy_feasible": greedy_best is not None,
            "greedy_best_plan_id": greedy_best.plan_id if greedy_best else None,
            "greedy_best_cost": format(greedy_best.total_cost.amount, ".2f") if greedy_best else None,
            "greedy_runtime_ms": greedy_ms,
            "exhaustive_runtime_ms": 0.0,
            "feasible_missed_by_greedy": 0,
            "cost_gap": None,
            "locked_items_moved": 0,
            "auto_transfer_triggered": False,
            "note": f"可协商组合空间 {state_space} 超过穷举上限 {max_states}，仅描述候选范围，不宣称全局最优。",
        }

    t1 = time.perf_counter_ns()
    best_exh: TreasuryPlanCandidate | None = None
    feasible_exh_count = 0
    for combo in itertools.product(*choice_lists) if choice_lists else [()]:
        overrides: dict[str, date] = {}
        moves: list[ScheduleMoveSuggestion] = []
        for ob, target_day in zip(negotiables, combo):
            if target_day > ob.original_due_on:
                delay_days = (target_day - ob.original_due_on).days
                late_fee = q2(ob.amount * ob.daily_late_fee_rate * Decimal(delay_days))
                cost = q2(ob.forfeited_discount + late_fee)
                overrides[ob.obligation_id] = target_day
                moves.append(
                    ScheduleMoveSuggestion(
                        obligation_id=ob.obligation_id,
                        label=ob.label,
                        account_label=ob.account_label,
                        from_date=ob.original_due_on,
                        to_date=target_day,
                        amount=Money.of(ob.amount),
                        cost=Money.of(cost),
                        reason=f"穷举参考：延后 {delay_days} 天（折扣损失 ¥{ob.forfeited_discount:.2f} + 滞纳费 ¥{late_fee:.2f}）",
                    )
                )
        trs = _greedy_transfers(
            start=as_of,
            end=horizon_end,
            opening=account_opening_balances,
            min_buffer=min_account_buffer,
            obligations=obligations,
            inflows=confirmed_inflows,
            due_overrides=overrides,
            moves=moves,
            transfer_fee=transfer_fee_per_tx,
        )
        cand = _simulate_plan(
            plan_id="PLAN-EXHAUSTIVE-REF",
            name="穷举参考最优候选（固定样本有上限范围）",
            start=as_of,
            end=horizon_end,
            opening=account_opening_balances,
            min_buffer=min_account_buffer,
            obligations=obligations,
            inflows=confirmed_inflows,
            due_overrides=overrides,
            transfers=trs,
            moves=moves,
            assumptions=("在有上限的可协商日期组合空间内遍历并校验每日余额底线，锁定项零移动。",),
        )
        if cand.feasible:
            feasible_exh_count += 1
            if best_exh is None or (cand.total_cost.amount, -cand.min_account_balance.amount, len(cand.transfer_suggestions)) < (
                best_exh.total_cost.amount, -best_exh.min_account_balance.amount, len(best_exh.transfer_suggestions)
            ):
                best_exh = cand
    exh_ms = round((time.perf_counter_ns() - t1) / 1_000_000, 3)

    # 独立校验：锁定项移动数恒为 0，且穷举最优解每日余额均 >= min_account_buffer（无负向越界）
    locked_ids = {ob.obligation_id for ob in obligations if ob.is_locked}
    exh_locked_moved = sum(1 for m in (best_exh.schedule_moves if best_exh else ()) if m.obligation_id in locked_ids)
    daily_no_breach = bool(
        best_exh is not None
        and all(pt.min_account_balance.amount >= min_account_buffer and pt.daily_gap.amount == D0 for pt in best_exh.daily_series)
    )
    missed = 1 if (best_exh is not None and greedy_best is None) else 0
    cost_gap = (
        q2(greedy_best.total_cost.amount - best_exh.total_cost.amount)
        if (greedy_best is not None and best_exh is not None)
        else None
    )

    return {
        "company": company,
        "as_of": as_of.isoformat(),
        "horizon_end": horizon_end.isoformat(),
        "optimality_claim": "exhaustive_within_bounds",
        "within_exhaustive_bounds": True,
        "state_space_size": state_space,
        "feasible_states_found": feasible_exh_count,
        "greedy_feasible": greedy_best is not None,
        "greedy_best_plan_id": greedy_best.plan_id if greedy_best else None,
        "greedy_best_cost": format(greedy_best.total_cost.amount, ".2f") if greedy_best else None,
        "exhaustive_feasible": best_exh is not None,
        "exhaustive_best_cost": format(best_exh.total_cost.amount, ".2f") if best_exh else None,
        "feasible_missed_by_greedy": missed,
        "cost_gap": format(cost_gap, ".2f") if cost_gap is not None else None,
        "greedy_runtime_ms": greedy_ms,
        "exhaustive_runtime_ms": exh_ms,
        "locked_items_moved": exh_locked_moved,
        "daily_replay_no_negative_breach": daily_no_breach,
        "auto_transfer_triggered": False,
        "exhaustive_best_plan": best_exh.model_dump(mode="json") if best_exh else None,
        "greedy_comparison": greedy_comp.model_dump(mode="json"),
    }


__all__ = ["PlanInflow", "PlanObligation", "benchmark_greedy_vs_exhaustive", "compare_treasury_plans"]
