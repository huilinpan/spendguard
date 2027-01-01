"""受限付款排程确定性模拟器（SG-16 · V3.2）。

硬约束：
1. 仅使用 Decimal 计算现金流余额与延期成本。
2. 刚性锁定项（payroll / tax / negotiable=False）绝不移动。
3. 仅在允许协商的时间窗 [original_due_on, latest_allowed_on] 内求解最小成本排程。
4. 若锁定刚性支出本身导致缺口或所有允许协商窗仍无法填补缺口，明确返回 feasible=False 与精确不可行原因。
5. 若可行性依赖不确定回款（certainty='uncertain'），显式输出不确定性警示。
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from typing import Iterable

from ..contracts.money import Money, q2
from ..contracts.scheduling import (
    ExpectedInflow,
    SchedulableObligation,
    ScheduleMove,
    ScheduleSimulationResult,
)

D0 = Decimal("0.00")


def _evaluate_balances(
    *,
    as_of: date,
    horizon_end: date,
    opening_balance: Decimal,
    schedule_dates: dict[str, date],
    obligations: tuple[SchedulableObligation, ...],
    inflows: tuple[ExpectedInflow, ...],
) -> tuple[Decimal, date | None, dict[str, str]]:
    in_by_day: dict[date, Decimal] = defaultdict(lambda: D0)
    out_by_day: dict[date, Decimal] = defaultdict(lambda: D0)

    for inf in inflows:
        if as_of <= inf.expected_on <= horizon_end:
            in_by_day[inf.expected_on] = q2(in_by_day[inf.expected_on] + inf.amount.amount)

    for ob in obligations:
        pay_day = max(as_of, schedule_dates[ob.obligation_id])
        if pay_day <= horizon_end:
            out_by_day[pay_day] = q2(out_by_day[pay_day] + ob.amount.amount)

    running = q2(opening_balance)
    min_bal = running
    min_day: date | None = as_of
    daily: dict[str, str] = {}
    cursor = as_of
    while cursor <= horizon_end:
        running = q2(running + in_by_day[cursor] - out_by_day[cursor])
        daily[cursor.isoformat()] = format(running, ".2f")
        if running < min_bal:
            min_bal = running
            min_day = cursor
        cursor += timedelta(days=1)
    return min_bal, min_day, daily


def _move_cost(ob: SchedulableObligation, shifted_days: int) -> Decimal:
    if shifted_days <= 0:
        return D0
    disc = ob.forfeited_discount.amount if ob.forfeited_discount else D0
    late = q2(ob.amount.amount * ob.daily_late_fee_rate * Decimal(shifted_days))
    return q2(disc + late)


def simulate_constrained_schedule(
    *,
    as_of: date,
    horizon_end: date,
    opening_balance: Decimal,
    obligations: Iterable[SchedulableObligation],
    inflows: Iterable[ExpectedInflow] = (),
    min_cash_buffer: Decimal = D0,
) -> ScheduleSimulationResult:
    """只读模拟受限付款排程，锁定刚性约束并输出成本、不确定性与不可行原因。"""
    if horizon_end < as_of:
        raise ValueError("预测截止日不能早于起始日")
    obs = tuple(sorted(obligations, key=lambda o: (o.original_due_on, o.obligation_id)))
    infs = tuple(sorted(inflows, key=lambda i: (i.expected_on, i.inflow_id)))
    if len({o.obligation_id for o in obs}) != len(obs) or len({i.inflow_id for i in infs}) != len(infs):
        raise ValueError("付款节点或回款编号重复，请核实后再排程")
    if any(x.amount.currency != "CNY" for x in (*obs, *infs)):
        raise ValueError("排程仅支持人民币")
    buf = q2(min_cash_buffer)
    open_bal = q2(opening_balance)

    locked_obs = [o for o in obs if not o.negotiable]
    neg_obs = [o for o in obs if o.negotiable]
    locked_constraints = tuple(
        f"锁定不可协商：{o.label}（{o.category} · ¥{o.amount.amount:.2f} · 固定日 {o.original_due_on.isoformat()}）"
        for o in locked_obs
    )

    # 1. 基线（不调整任何付款日）
    base_dates = {o.obligation_id: o.original_due_on for o in obs}
    base_min, base_min_day, base_daily = _evaluate_balances(
        as_of=as_of, horizon_end=horizon_end, opening_balance=open_bal,
        schedule_dates=base_dates, obligations=obs, inflows=infs,
    )

    # 2. 检查仅锁定项本身是否已突破底线（硬不可行前置诊断）
    infeasibility_reasons: list[str] = []
    locked_min, locked_min_day, _ = _evaluate_balances(
        as_of=as_of, horizon_end=horizon_end, opening_balance=open_bal,
        schedule_dates={o.obligation_id: o.original_due_on for o in locked_obs},
        obligations=tuple(locked_obs), inflows=infs,
    )
    if locked_min < buf:
        shortfall = q2(buf - locked_min)
        infeasibility_reasons.append(
            f"仅刚性锁定支出即导致 {locked_min_day.isoformat() if locked_min_day else as_of.isoformat()} 余额降至 "
            f"¥{locked_min:.2f}（低于安全底线 ¥{buf:.2f}，缺口 ¥{shortfall:.2f}）；工资/税款/不可协商项已锁定，无法靠推迟付款解决"
        )

    # 3. 若基线可行，零调整直接返回；否则仅在允许协商窗内按最低成本贪心搜索可行排程
    best_dates = dict(base_dates)
    if base_min < buf and not infeasibility_reasons and neg_obs:
        # 候选目标日期：每个可协商项允许的「下一笔回款日」及「窗口上限 latest_allowed_on（可延至窗口外或 horizon_end 后）」
        inflow_days = sorted({i.expected_on for i in infs if as_of <= i.expected_on <= horizon_end})

        # 按单位金额调整成本升序、金额降序排列可协商项
        def _sort_key(o: SchedulableObligation):
            span = max(1, (o.latest_allowed_on - o.original_due_on).days) if o.latest_allowed_on else 1
            unit_cost = _move_cost(o, span) / o.amount.amount
            return (unit_cost, -o.amount.amount, o.obligation_id)

        for ob in sorted(neg_obs, key=_sort_key):
            cur_min, cur_min_day, _ = _evaluate_balances(
                as_of=as_of, horizon_end=horizon_end, opening_balance=open_bal,
                schedule_dates=best_dates, obligations=obs, inflows=infs,
            )
            if cur_min >= buf:
                break
            assert ob.latest_allowed_on is not None
            # 若该笔付款原本就在缺口日之后，移动它无法缓解当前最早缺口
            if cur_min_day is not None and ob.original_due_on > cur_min_day:
                continue
            cand_days = sorted({
                d for d in inflow_days + [ob.latest_allowed_on]
                if ob.original_due_on < d <= ob.latest_allowed_on
            })
            best_choice: tuple[date, Decimal, Decimal] | None = None
            for target_day in cand_days:
                trial = dict(best_dates)
                trial[ob.obligation_id] = target_day
                t_min, _, _ = _evaluate_balances(
                    as_of=as_of, horizon_end=horizon_end, opening_balance=open_bal,
                    schedule_dates=trial, obligations=obs, inflows=infs,
                )
                cost = _move_cost(ob, (target_day - ob.original_due_on).days)
                if t_min >= buf:
                    if best_choice is None or cost < best_choice[2]:
                        best_choice = (target_day, t_min, cost)
                elif best_choice is None or t_min > best_choice[1]:
                    best_choice = (target_day, t_min, cost)
            if best_choice is not None and best_choice[1] > cur_min:
                best_dates[ob.obligation_id] = best_choice[0]

    sim_min, sim_min_day, sim_daily = _evaluate_balances(
        as_of=as_of, horizon_end=horizon_end, opening_balance=open_bal,
        schedule_dates=best_dates, obligations=obs, inflows=infs,
    )
    feasible = sim_min >= buf
    if not feasible and not infeasibility_reasons:
        shortfall = q2(buf - sim_min)
        infeasibility_reasons.append(
            f"在全部可协商时间窗上限内调整后，{sim_min_day.isoformat() if sim_min_day else as_of.isoformat()} 仍存在最低余额 "
            f"¥{sim_min:.2f}（低于安全底线 ¥{buf:.2f}，缺口 ¥{shortfall:.2f}）；可协商窗口不足以覆盖缺口，需催收或融资"
        )

    moves: list[ScheduleMove] = []
    total_cost = D0
    for ob in obs:
        sched = best_dates[ob.obligation_id]
        shifted = max(0, (sched - ob.original_due_on).days)
        cost = _move_cost(ob, shifted)
        total_cost = q2(total_cost + cost)
        reason = (
            "刚性锁定约束，原期支付"
            if not ob.negotiable
            else (f"在协商窗内延后 {shifted} 天至 {sched.isoformat()}（上限 {ob.latest_allowed_on.isoformat()}）" if shifted > 0 else "无需调整，按原到期日支付")
        )
        moves.append(
            ScheduleMove(
                obligation_id=ob.obligation_id,
                label=ob.label,
                category=ob.category,
                amount=ob.amount,
                original_due_on=ob.original_due_on,
                scheduled_on=sched,
                shifted_days=shifted,
                estimated_cost=Money.of(cost),
                locked=not ob.negotiable,
                reason=reason,
            )
        )

    # 不确定性警示：检验剔除 uncertain 回款后方案是否仍可行
    warnings: list[str] = []
    uncertain_infs = [i for i in infs if i.certainty == "uncertain" and as_of <= i.expected_on <= horizon_end]
    if uncertain_infs:
        confirmed_only = tuple(i for i in infs if i.certainty == "confirmed")
        strict_min, strict_day, _ = _evaluate_balances(
            as_of=as_of, horizon_end=horizon_end, opening_balance=open_bal,
            schedule_dates=best_dates, obligations=obs, inflows=confirmed_only,
        )
        unc_total = q2(sum((i.amount.amount for i in uncertain_infs), D0))
        if feasible and strict_min < buf:
            warnings.append(
                f"不确定性风险：当前可行方案依赖 ¥{unc_total:.2f} 未确认预计回款；若回款延期，"
                f"{strict_day.isoformat() if strict_day else as_of.isoformat()} 余额将跌至 ¥{strict_min:.2f}（低于底线 ¥{buf:.2f}）"
            )
        else:
            warnings.append(f"模拟包含 ¥{unc_total:.2f} 未核实预计回款，实际付款前须核对银行到账流水并人工确认。")

    return ScheduleSimulationResult(
        as_of=as_of,
        horizon_end=horizon_end,
        opening_balance=open_bal,
        min_cash_buffer=buf,
        feasible=feasible,
        locked_constraints=locked_constraints,
        infeasibility_reasons=tuple(infeasibility_reasons),
        baseline_min_balance=base_min,
        simulated_min_balance=sim_min,
        total_schedule_cost=Money.of(total_cost),
        uncertainty_warnings=tuple(warnings),
        moves=tuple(moves),
        daily_balances=sim_daily,
    )


__all__ = ["simulate_constrained_schedule"]
