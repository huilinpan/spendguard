"""预算执行偏差分析与分级预警确定性引擎（SG-19 · V4.1）。

全部计算严格使用 Decimal / Money，绝不引入 float：
- 时间进度 elapsed_ratio = elapsed_days / total_days
- 预算执行率 utilization_ratio = (reserved + committed) / limit_amount
- 线性预期进度金额 expected_linear = limit_amount * elapsed_ratio
- 进度偏差 pace_variance = total_utilized - expected_linear（正值表示消耗超前于时间进度）
- 日均消耗 burn_rate_per_day = total_utilized / elapsed_days（elapsed_days == 0 时为 0.00）
- 期末预计总支出 projected = burn_rate_per_day * total_days（elapsed_days == 0 时取 total_utilized）
- 分级规则（确定性）：
  1. over_budget：已占用 > 预算总额（或可用余额 < 0）
  2. warning：执行率 >= 85%，或（已过天数 >= 7 且进度超前率 >= 20% 且预计期末超支 > 0）
  3. watch：执行率 >= 70%，或（已过天数 >= 7 且进度超前率 >= 10%）
  4. normal：其余正常执行区间
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

from ..contracts.analytics import BudgetVarianceLine, BudgetVarianceSnapshot, VarianceAlertLevel
from ..contracts.budgets import BudgetBook
from ..contracts.money import Money, q2, require_cny

D0 = Decimal("0.00")
D0_4 = Decimal("0.0000")
D1_4 = Decimal("1.0000")

WARNING_UTIL_THRESHOLD = Decimal("0.8500")
WATCH_UTIL_THRESHOLD = Decimal("0.7000")
WARNING_PACE_THRESHOLD = Decimal("0.2000")
WATCH_PACE_THRESHOLD = Decimal("0.1000")
MIN_PACE_DAYS = 7


def _q4(v: Decimal) -> Decimal:
    return v.quantize(Decimal("0.0001"))


def build_budget_variance(
    book: BudgetBook,
    *,
    company: str,
    as_of: date,
    department: str | None = None,
    project: str | None = None,
) -> BudgetVarianceSnapshot:
    """基于企业预算台账，按审核日 as_of 纯确定性计算各预算行执行偏差与分级预警。"""
    dept_filter = department.strip() if department and department.strip() else None
    proj_filter = project.strip() if project and project.strip() else None

    out_lines: list[BudgetVarianceLine] = []
    tot_limit = D0
    tot_res = D0
    tot_com = D0
    tot_util = D0
    tot_avail = D0

    for line in sorted(book.lines(as_of=as_of).values(), key=lambda x: x.budget_id):
        if dept_filter and line.department != dept_filter:
            continue
        if proj_filter and line.project != proj_filter:
            continue
        # 仅统计在预算期间内或已到期期间（未到期的未来预算不触发进度偏差误报）
        if as_of < line.period_start:
            continue

        bal = book.balance(line.budget_id, as_of=as_of)
        limit_amt = bal.limit_amount.amount
        res_amt = bal.reserved_amount.amount
        com_amt = bal.committed_amount.amount
        util_amt = bal.utilized_amount.amount
        avail_amt = bal.available_amount.amount

        total_days = (line.period_end - line.period_start).days + 1
        raw_elapsed = (min(as_of, line.period_end) - line.period_start).days + 1
        elapsed_days = max(0, min(total_days, raw_elapsed))
        elapsed_ratio = _q4(Decimal(elapsed_days) / Decimal(total_days))

        util_ratio = _q4(util_amt / limit_amt) if limit_amt > D0 else D0_4
        expected_linear = q2(limit_amt * elapsed_ratio)
        pace_var_amt = q2(util_amt - expected_linear)
        pace_var_ratio = _q4(util_ratio - elapsed_ratio)

        if elapsed_days > 0:
            exact_daily = util_amt / Decimal(elapsed_days)
            burn_rate = q2(exact_daily)
            projected_end = q2(exact_daily * Decimal(total_days))
        else:
            burn_rate = D0
            projected_end = util_amt
        projected_overrun = q2(max(D0, projected_end - limit_amt))

        reasons: list[str] = []
        level: VarianceAlertLevel = "normal"

        if util_amt > limit_amt or avail_amt < D0:
            level = "over_budget"
            over_amt = q2(util_amt - limit_amt)
            reasons.append(f"预算已超支 ¥{over_amt:.2f}（执行率 {util_ratio * 100:.2f}%，预占 ¥{res_amt:.2f} + 已承诺 ¥{com_amt:.2f}）")
        else:
            warn_hit = False
            watch_hit = False
            if util_ratio >= WARNING_UTIL_THRESHOLD:
                warn_hit = True
                reasons.append(f"预算执行率达 {util_ratio * 100:.2f}%（>= 85% 预警线），剩余可用 ¥{avail_amt:.2f}")
            elif util_ratio >= WATCH_UTIL_THRESHOLD:
                watch_hit = True
                reasons.append(f"预算执行率达 {util_ratio * 100:.2f}%（>= 70% 关注线），剩余可用 ¥{avail_amt:.2f}")

            if elapsed_days >= MIN_PACE_DAYS and pace_var_ratio >= WARNING_PACE_THRESHOLD and projected_overrun > D0:
                warn_hit = True
                reasons.append(
                    f"消耗进度超前时间进度 {pace_var_ratio * 100:.2f}%（超前 ¥{pace_var_amt:.2f}），按当前日均 ¥{burn_rate:.2f} 推算期末预计超支 ¥{projected_overrun:.2f}"
                )
            elif elapsed_days >= MIN_PACE_DAYS and pace_var_ratio >= WATCH_PACE_THRESHOLD:
                watch_hit = True
                reasons.append(
                    f"消耗进度超前时间进度 {pace_var_ratio * 100:.2f}%（超前 ¥{pace_var_amt:.2f}），建议关注后续申请节奏"
                )

            if warn_hit:
                level = "warning"
            elif watch_hit:
                level = "watch"

        cur = bal.limit_amount.currency
        require_cny(cur)
        out_lines.append(
            BudgetVarianceLine(
                budget_id=line.budget_id,
                scope_kind=line.scope_kind,
                department=line.department,
                project=line.project,
                period=line.period,
                period_start=line.period_start,
                period_end=line.period_end,
                total_days=total_days,
                elapsed_days=elapsed_days,
                elapsed_ratio=elapsed_ratio,
                limit_amount=bal.limit_amount,
                reserved_amount=bal.reserved_amount,
                committed_amount=bal.committed_amount,
                total_utilized=Money(amount=util_amt, currency=cur),
                available_amount=bal.available_amount,
                utilization_ratio=util_ratio,
                expected_linear_amount=Money(amount=expected_linear, currency=cur),
                pace_variance_amount=pace_var_amt,
                pace_variance_ratio=pace_var_ratio,
                burn_rate_per_day=Money(amount=burn_rate, currency=cur),
                projected_period_end_spend=Money(amount=projected_end, currency=cur),
                projected_overrun_amount=Money(amount=projected_overrun, currency=cur),
                alert_level=level,
                alert_reasons=tuple(reasons),
            )
        )
        tot_limit = q2(tot_limit + limit_amt)
        tot_res = q2(tot_res + res_amt)
        tot_com = q2(tot_com + com_amt)
        tot_util = q2(tot_util + util_amt)
        tot_avail = q2(tot_avail + avail_amt)

    overall_ratio = _q4(tot_util / tot_limit) if tot_limit > D0 else D0_4
    return BudgetVarianceSnapshot(
        company=company,
        as_of=as_of,
        budget_version=book.version,
        total_limit=Money.of(tot_limit),
        total_reserved=Money.of(tot_res),
        total_committed=Money.of(tot_com),
        total_utilized=Money.of(tot_util),
        total_available=Money.of(tot_avail),
        overall_utilization_ratio=overall_ratio,
        over_budget_count=sum(1 for x in out_lines if x.alert_level == "over_budget"),
        warning_count=sum(1 for x in out_lines if x.alert_level == "warning"),
        watch_count=sum(1 for x in out_lines if x.alert_level == "watch"),
        normal_count=sum(1 for x in out_lines if x.alert_level == "normal"),
        lines=tuple(out_lines),
    )


__all__ = ["build_budget_variance"]


def management_budget(book, *, company, as_of, department=None):
    """Use a single active scope for the headline. Keep every tier in the source book."""
    active = [line for line in book.lines(as_of=as_of).values() if line.covers_day(as_of)]
    scope = "department" if department else next(
        (s for s in ("company", "department", "project") if any(l.scope_kind == s for l in active)), None)
    ids = {l.budget_id for l in active if l.scope_kind == scope}
    selected = book.model_copy(update={"events": tuple(e for e in book.events if e.budget_id in ids)})
    return build_budget_variance(selected, company=company, as_of=as_of, department=department)
