"""SG-55：合同金额计划、尾差分配与按月履约统一确定性计算引擎。

本模块是付款审核（match/engine.py、match/obligations.py）与付款日历（match/calendar.py）的单一事实来源：
1. 严格使用 Decimal，禁止 float。
2. 明确区分计划金额（planned_amount）与支付上限（cap_amount / per_period_cap）。
3. 支持月末钳位（如 1 月 31 日 → 2 月 28/29 日 → 3 月 31 日）与闰日（2024-02-29 → 2025-02-28）。
4. 缺少月度起止锚点或期数时，绝不自动增加到期额度，如实标记待补/部分检查。
5. 补充协议仅影响生效日（effective_from）当日及之后期间，不静默回改历史已过期间。
"""
from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
from typing import Literal, Sequence

from ..contracts.documents import PaymentTerm
from ..contracts.enums import PaymentTrigger
from ..contracts.money import Money, q2


def add_months_clamped(anchor: date, months: int) -> date:
    """按自然月推进日期并执行月末/闰日钳位（如 1-31 + 1月 → 2-28/29；闰日 + 12月 → 2-28）。"""
    zero_based = (anchor.month - 1) + months
    year = anchor.year + zero_based // 12
    month = (zero_based % 12) + 1
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, min(anchor.day, last_day))


def split_installments(
    total: Decimal,
    count: int,
    *,
    tail: Literal["last", "first"] = "last",
) -> tuple[Decimal, ...]:
    """将总金额按期数精确拆分为分币级 Decimal，并按约定归属尾差，确保各期合计严格等于总额。

    示例：100.00 分 3 期，tail='last' → (33.33, 33.33, 33.34)。
    """
    if count < 1:
        raise ValueError("分期期数必须为正整数")
    target = q2(total)
    if target < 0:
        raise ValueError("待拆分金额不能为负")
    if count == 1:
        return (target,)
    base = (target / Decimal(count)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    remainder = q2(target - base * (count - 1))
    if remainder < Decimal("0.00"):
        base = (target / Decimal(count)).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
        remainder = q2(target - base * (count - 1))
    if tail == "first":
        return (remainder, *(base for _ in range(count - 1)))
    return (*(base for _ in range(count - 1)), remainder)


@dataclass(frozen=True)
class ScheduledInstallment:
    period_index: int
    period_date: date
    due_on: date
    planned_amount: Decimal
    cap_amount: Decimal | None
    effective_amount: Decimal
    source_doc_version: str

    def to_dict(self) -> dict:
        return {
            "period_index": self.period_index,
            "period_date": self.period_date.isoformat(),
            "due_on": self.due_on.isoformat(),
            "planned_amount": format(self.planned_amount, ".2f"),
            "cap_amount": format(self.cap_amount, ".2f") if self.cap_amount is not None else None,
            "effective_amount": format(self.effective_amount, ".2f"),
            "source_doc_version": self.source_doc_version,
        }


@dataclass(frozen=True)
class MonthlyPlanEvaluation:
    reliable: bool
    reason: str
    installments: tuple[ScheduledInstallment, ...]
    total_planned: Decimal
    total_effective: Decimal
    due_amount: Decimal
    over_contract: bool = False


def term_planned_amount(term: PaymentTerm, contract_total: Decimal) -> Decimal:
    if term.planned_amount is not None:
        return q2(term.planned_amount.amount)
    return q2(contract_total * term.ratio)


def term_effective_amount(term: PaymentTerm, contract_total: Decimal) -> Decimal:
    planned = term_planned_amount(term, contract_total)
    if term.cap_amount is not None:
        return q2(min(planned, term.cap_amount.amount))
    return planned


def _monthly_period_dates(
    start: date | None,
    end: date | None,
    count: int | None,
) -> tuple[tuple[date, ...], str]:
    if start is None:
        return (), "月付条款缺少起始锚点日期（monthly_start / anchor_date），未自动计入到期额度"
    if count is not None:
        if count < 1:
            return (), "月付期数无效，未自动计入到期额度"
        dates = tuple(add_months_clamped(start, idx) for idx in range(count))
        if end is not None and dates[-1] > end:
            # 截断不超过明确约定的月度截止日
            dates = tuple(d for d in dates if d <= end)
        if not dates:
            return (), "月度起止区间内无有效分期，未自动计入到期额度"
        return dates, ""
    if end is None:
        return (), "月付条款缺少截止锚点或分期期数（monthly_end / installment_count），未自动计入到期额度"
    if end < start:
        return (), "月付截止日期早于起始锚点，未自动计入到期额度"
    dates_list: list[date] = []
    idx = 0
    while idx < 600:
        cur = add_months_clamped(start, idx)
        if cur > end:
            break
        dates_list.append(cur)
        idx += 1
    if not dates_list:
        return (), "月度起止区间内无有效分期，未自动计入到期额度"
    return tuple(dates_list), ""


def _build_monthly_installments(
    *,
    start: date | None,
    end: date | None,
    count: int | None,
    days_after_trigger: int,
    planned_total: Decimal,
    total_cap: Decimal | None,
    per_period_cap: Decimal | None,
    tail_allocation: Literal["last", "first"],
    source_doc_version: str,
    as_of: date,
    contract_total: Decimal,
) -> MonthlyPlanEvaluation:
    period_dates, err = _monthly_period_dates(start, end, count)
    if err:
        return MonthlyPlanEvaluation(
            reliable=False,
            reason=err,
            installments=(),
            total_planned=Decimal("0.00"),
            total_effective=Decimal("0.00"),
            due_amount=Decimal("0.00"),
        )
    planned_parts = split_installments(planned_total, len(period_dates), tail=tail_allocation)
    rows: list[ScheduledInstallment] = []
    remaining_cap = q2(total_cap) if total_cap is not None else None
    for idx, (p_date, p_amt) in enumerate(zip(period_dates, planned_parts), start=1):
        due_on = p_date + timedelta(days=days_after_trigger)
        eff = p_amt
        cap_used = per_period_cap
        if per_period_cap is not None and eff > per_period_cap:
            eff = q2(per_period_cap)
        if remaining_cap is not None:
            if eff > remaining_cap:
                eff = q2(remaining_cap)
            remaining_cap = max(Decimal("0.00"), q2(remaining_cap - eff))
        rows.append(
            ScheduledInstallment(
                period_index=idx,
                period_date=p_date,
                due_on=due_on,
                planned_amount=p_amt,
                cap_amount=cap_used,
                effective_amount=eff,
                source_doc_version=source_doc_version,
            )
        )
    tot_planned = q2(sum((r.planned_amount for r in rows), Decimal("0.00")))
    tot_effective = q2(sum((r.effective_amount for r in rows), Decimal("0.00")))
    due = q2(sum((r.effective_amount for r in rows if r.due_on <= as_of), Decimal("0.00")))
    over = tot_effective - contract_total > Decimal("0.01")
    return MonthlyPlanEvaluation(
        reliable=True,
        reason="",
        installments=tuple(rows),
        total_planned=tot_planned,
        total_effective=tot_effective,
        due_amount=min(due, q2(contract_total)),
        over_contract=over,
    )


def evaluate_monthly_term(
    term: PaymentTerm,
    contract_total: Decimal,
    as_of: date,
    *,
    source_doc_version: str = "main",
) -> MonthlyPlanEvaluation:
    start = term.monthly_start or term.anchor_date
    planned_total = term_planned_amount(term, contract_total)
    total_cap = term.cap_amount.amount if term.cap_amount is not None else None
    per_cap = term.per_period_cap.amount if term.per_period_cap is not None else None
    return _build_monthly_installments(
        start=start,
        end=term.monthly_end,
        count=term.installment_count,
        days_after_trigger=term.days_after_trigger,
        planned_total=planned_total,
        total_cap=total_cap,
        per_period_cap=per_cap,
        tail_allocation=term.tail_allocation,
        source_doc_version=source_doc_version,
        as_of=as_of,
        contract_total=contract_total,
    )


def is_reliable_monthly_term(term: PaymentTerm) -> bool:
    start = term.monthly_start or term.anchor_date
    dates, err = _monthly_period_dates(start, term.monthly_end, term.installment_count)
    return bool(dates) and not err


def _eval_single_obligation_monthly(
    item,
    fallback_total: Money,
    as_of: date,
) -> MonthlyPlanEvaluation:
    ob = item.obligation
    start = ob.monthly_start or ob.anchor_date
    if ob.planned_amount is not None:
        planned_total = q2(ob.planned_amount.amount)
    elif ob.amount is not None:
        planned_total = q2(ob.amount.amount)
    elif ob.ratio is not None:
        if item.state == "superseded" and item.resolved_amount is not None:
            planned_total = q2(item.resolved_amount.amount)
        else:
            planned_total = q2(fallback_total.amount * ob.ratio)
    else:
        planned_total = Decimal("0.00")
    total_cap = ob.cap_amount.amount if ob.cap_amount is not None else None
    per_cap = ob.per_period_cap.amount if ob.per_period_cap is not None else None
    return _build_monthly_installments(
        start=start,
        end=ob.monthly_end,
        count=ob.installment_count,
        days_after_trigger=ob.days_after_trigger,
        planned_total=planned_total,
        total_cap=total_cap,
        per_period_cap=per_cap,
        tail_allocation=ob.tail_allocation,
        source_doc_version=item.source_doc_version,
        as_of=as_of,
        contract_total=fallback_total.amount,
    )


def evaluate_monthly_obligation(
    item,
    superseded: Sequence,
    effective_total: Money,
    as_of: date,
) -> MonthlyPlanEvaluation:
    """展开单条 MONTHLY 义务，并确保补充协议仅影响 effective_from 当日及之后的期间。"""
    current_eval = _eval_single_obligation_monthly(item, effective_total, as_of)
    if not current_eval.reliable:
        return current_eval

    # 查找本节点所替代的上一版本（若为补充协议替换月付节点，保留生效日前的历史期间）
    ob = item.obligation
    target_id = ob.target_node_id or ob.node_id
    prior = next(
        (
            old
            for old in reversed(superseded)
            if old.superseded_by == item.source_doc_version
            and old.obligation.node_id == target_id
            and old.obligation.trigger is PaymentTrigger.MONTHLY
        ),
        None,
    )
    if prior is None or item.source_doc_role != "supplement":
        return current_eval

    prior_eval = evaluate_monthly_obligation(prior, superseded, effective_total, as_of)
    if not prior_eval.reliable:
        return current_eval

    kept_prior = [inst for inst in prior_eval.installments if inst.due_on < item.effective_from]
    if not kept_prior:
        return current_eval

    # 仅保留生效日（含）之后的补充协议期间，避免静默回改生效日前已到期/已发生期间
    new_periods = [inst for inst in current_eval.installments if inst.due_on >= item.effective_from]
    merged_raw = sorted((*kept_prior, *new_periods), key=lambda x: (x.due_on, x.period_date))
    merged = tuple(
        ScheduledInstallment(
            period_index=idx,
            period_date=inst.period_date,
            due_on=inst.due_on,
            planned_amount=inst.planned_amount,
            cap_amount=inst.cap_amount,
            effective_amount=inst.effective_amount,
            source_doc_version=inst.source_doc_version,
        )
        for idx, inst in enumerate(merged_raw, start=1)
    )
    tot_planned = q2(sum((r.planned_amount for r in merged), Decimal("0.00")))
    tot_effective = q2(sum((r.effective_amount for r in merged), Decimal("0.00")))
    due = q2(sum((r.effective_amount for r in merged if r.due_on <= as_of), Decimal("0.00")))
    over = tot_effective - effective_total.amount > Decimal("0.01")
    return MonthlyPlanEvaluation(
        reliable=True,
        reason="",
        installments=merged,
        total_planned=tot_planned,
        total_effective=tot_effective,
        due_amount=min(due, q2(effective_total.amount)),
        over_contract=over,
    )


__all__ = [
    "MonthlyPlanEvaluation",
    "ScheduledInstallment",
    "add_months_clamped",
    "evaluate_monthly_obligation",
    "evaluate_monthly_term",
    "is_reliable_monthly_term",
    "split_installments",
    "term_effective_amount",
    "term_planned_amount",
]
