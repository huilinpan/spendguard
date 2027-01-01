"""H 批（SG-70 至 SG-72）：滚动预算状态重放、外币敞口期末估值与 13 周预测/回测确定性引擎。

硬约束：
1. 全部金额与汇率严格使用 Decimal，禁止 float。
2. SG-70：审批未完成绝不生效；公司/部门/项目分账独立，绝不把父子额度相加。
3. SG-71：估值变动（如 100.00 USD * 7.10 -> 7.20 = +10.00）绝不改写确认日原值，支持负余额、同日多版、缺汇率与舍入差披露。
4. SG-72：信息截断至 forecast_as_of，晚到信息绝不进入早期预测；无后验样本仅报情景差额，不承诺生产准确率。
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Iterable, Sequence

from ..contracts.budgets import BudgetBook
from ..contracts.calendar import HeldRequestItem
from ..contracts.cashflow import CashflowBook
from ..contracts.fx import FxRateBook, FxRateSnapshot, q6, q8
from ..contracts.money import fx_precision, q2
from ..contracts.receivables import ReceivablesBook
from ..contracts.reconciliation import AllocationBook, BankEntryBook, OpenItemBook
from ..contracts.treasury import InternalTransferBook, TreasuryAccountBook
from ..contracts.treasury_v52 import (
    BudgetRevisionEvent,
    FrozenWeeklyForecast,
    FxExposureEvent,
    WeeklyForecastBucket,
    WeeklyScenarioSeries,
    quantize_currency,
)
from .treasury import build_multi_account_balances

D0 = Decimal("0.00")


# ---------------------------------------------------------------------------
# SG-70: Rolling Budget Revision Replay
# ---------------------------------------------------------------------------

def replay_budget_revisions(events: Iterable[BudgetRevisionEvent], *, as_of: date | None = None) -> dict[str, Any]:
    """重放滚动预算与调剂提案，区分待审批（pending）、已审批（approved）与已驳回（rejected）。"""
    proposals: dict[str, dict[str, Any]] = {}
    for ev in sorted(events, key=lambda e: e.version):
        if as_of is not None and ev.effective_on > as_of:
            continue
        if ev.action == "propose":
            proposals[ev.proposal_id] = {
                "proposal_id": ev.proposal_id,
                "kind": ev.kind,
                "status": "pending",
                "effective_on": ev.effective_on.isoformat(),
                "expected_budget_version": ev.expected_budget_version,
                "from_budget_id": ev.from_budget_id,
                "to_budget_id": ev.to_budget_id,
                "target_budget_id": ev.target_budget_id,
                "amount": format(ev.amount.amount, ".2f"),
                "new_limit": format(ev.new_limit.amount, ".2f") if ev.new_limit else None,
                "proposer": ev.actor,
                "decider": None,
                "reference": ev.reference,
                "reason": ev.reason,
                "last_version": ev.version,
            }
        elif ev.proposal_id in proposals:
            cur = proposals[ev.proposal_id]
            cur["status"] = "approved" if ev.action == "approve" else "rejected"
            cur["decider"] = ev.actor
            cur["last_version"] = ev.version
            if ev.reason:
                cur["decision_note"] = ev.reason
    pending = [p for p in proposals.values() if p["status"] == "pending"]
    return {"all": list(proposals.values()), "by_id": proposals, "pending": pending}


def build_rolling_budget_summary(
    book: BudgetBook,
    revision_events: Iterable[BudgetRevisionEvent],
    *,
    as_of: date,
) -> dict[str, Any]:
    """按截止日 as_of 分别输出原预算、在用预算、已执行、可用额度与待审批变更（禁父子叠加）。"""
    # 原预算 = 每条 budget_id 的首条 allocate（<= as_of）
    first_limit: dict[str, Decimal] = {}
    for ev in sorted(book.events, key=lambda e: e.version):
        if ev.occurred_on > as_of:
            continue
        if ev.action == "allocate" and ev.budget_line is not None and ev.budget_id not in first_limit:
            first_limit[ev.budget_id] = ev.budget_line.limit_amount.amount

    revs = replay_budget_revisions(revision_events, as_of=as_of)
    pending_in: dict[str, Decimal] = defaultdict(lambda: D0)
    pending_out: dict[str, Decimal] = defaultdict(lambda: D0)
    pending_reduction: dict[str, Decimal] = defaultdict(lambda: D0)
    limits = defaultdict(list)
    for event in sorted(book.events, key=lambda e: e.version, reverse=True):
        if event.action == "allocate" and event.budget_line:
            limits[event.budget_id].append((event.version, event.budget_line.limit_amount.amount))
    for p in revs["pending"]:
        amt = Decimal(p["amount"])
        if p["kind"] == "transfer":
            if p["from_budget_id"]:
                pending_out[p["from_budget_id"]] = q2(pending_out[p["from_budget_id"]] + amt)
            if p["to_budget_id"]:
                pending_in[p["to_budget_id"]] = q2(pending_in[p["to_budget_id"]] + amt)
        elif p["target_budget_id"]:
            bid = p["target_budget_id"]
            before = next((value for version, value in limits[bid]
                           if version <= p["expected_budget_version"]), None)
            if before is not None:
                target = pending_reduction if Decimal(p["new_limit"]) < before else pending_in
                target[bid] = q2(target[bid] + amt)

    tiers: dict[str, list[dict[str, Any]]] = {"company": [], "department": [], "project": []}
    tier_totals: dict[str, dict[str, Decimal]] = {
        k: {"original": D0, "active": D0, "executed": D0, "available": D0} for k in ("company", "department", "project")
    }
    for bal in book.all_balances(as_of=as_of):
        if not bal.budget.covers_day(as_of):
            continue
        bid = bal.budget.budget_id
        orig = first_limit.get(bid, bal.limit_amount.amount)
        active = bal.limit_amount.amount
        executed = bal.utilized_amount.amount
        avail = bal.available_amount.amount
        sk = bal.budget.scope_kind
        tiers[sk].append({
            "budget_id": bid,
            "scope_kind": sk,
            "department": bal.budget.department,
            "project": bal.budget.project,
            "period": bal.budget.period,
            "original_budget": format(orig, ".2f"),
            "active_budget": format(active, ".2f"),
            "executed_amount": format(executed, ".2f"),
            "actual_amount": format(bal.actual_amount.amount, ".2f"),
            "reserved_amount": format(bal.reserved_amount.amount, ".2f"),
            "committed_amount": format(bal.committed_amount.amount, ".2f"),
            "pending_reduction": format(pending_reduction[bid], ".2f"),
            "available_amount": format(avail, ".2f"),
            "pending_transfer_out": format(pending_out[bid], ".2f"),
            "pending_change_in": format(pending_in[bid], ".2f"),
        })
        tier_totals[sk]["original"] = q2(tier_totals[sk]["original"] + orig)
        tier_totals[sk]["active"] = q2(tier_totals[sk]["active"] + active)
        tier_totals[sk]["executed"] = q2(tier_totals[sk]["executed"] + executed)
        tier_totals[sk]["available"] = q2(tier_totals[sk]["available"] + avail)

    return {
        "as_of": as_of.isoformat(),
        "budget_version": book.version,
        "parent_child_sum_forbidden": True,
        "tiers": tiers,
        "tier_totals": {
            k: {m: format(v, ".2f") for m, v in vals.items()}
            for k, vals in tier_totals.items()
        },
        "pending_changes": revs["pending"],
        "revision_history": revs["all"],
    }


# ---------------------------------------------------------------------------
# SG-71: Foreign Currency Open Exposure Recognition, Settlement & Valuation
# ---------------------------------------------------------------------------

def _same_day_versions(rate_book: FxRateBook, currency: str, day: date) -> list[FxRateSnapshot]:
    return [r for r in rate_book.rates if r.base_currency == currency and r.rate_date == day]


@dataclass(frozen=True)
class FxAllocation:
    remaining_foreign: Decimal
    remaining_book: Decimal
    allocated: Decimal
    adjustment: Decimal
    realized: Decimal


@fx_precision()
def allocate_fx_book(remaining: Decimal, settled: Decimal, currency: str,
                     original_rate: Decimal, settled_cny: Decimal) -> FxAllocation:
    """按剩余外币折回原值，逐笔冲减前后差额。尾差与汇率变动分别披露。"""
    if not settled or remaining * settled <= 0 or abs(settled) > abs(remaining):
        raise ValueError("结算方向或金额与未结敞口不符")
    after = quantize_currency(remaining - settled, currency)
    book = q2(after * original_rate)
    allocated = q2(remaining * original_rate) - book
    standalone = q2(settled * original_rate)
    return FxAllocation(after, book, allocated, standalone - allocated, settled_cny - standalone)


def replay_fx_book(rec: FxExposureEvent, settlements: Iterable[FxExposureEvent]):
    """旧结算按业务日及版本重建。新结算必须能从原确认事件独立复算。"""
    if rec.cny_amount != q2(rec.foreign_amount * rec.applied_rate):
        raise ValueError("外币确认原值不一致")
    remaining = rec.foreign_amount
    for ev in sorted(settlements, key=lambda e: (e.event_date, e.version)):
        if (ev.exposure_id != rec.exposure_id or ev.currency != rec.currency
                or ev.event_date < rec.event_date or ev.cny_amount != q2(ev.foreign_amount * ev.applied_rate)):
            raise ValueError("外币结算与原敞口不一致")
        part = allocate_fx_book(remaining, ev.foreign_amount, rec.currency, rec.applied_rate, ev.cny_amount)
        stored = (ev.allocated_book_cny, ev.book_rounding_adjustment_cny, ev.remaining_book_cny)
        legacy = stored == (None, None, None)
        if ev.realized_fx_diff_cny != part.realized or (
            not legacy and stored != (part.allocated, part.adjustment, part.remaining_book)
        ):
            raise ValueError("外币结算账面分摊与不可变事件不一致")
        remaining = part.remaining_foreign
        yield ev, part, legacy


@fx_precision()
def valuate_fx_exposures(
    *,
    company: str,
    as_of: date,
    events: Iterable[FxExposureEvent],
    rate_book: FxRateBook,
    pin_rate_ids: dict[str, str] | None = None,
) -> dict[str, Any]:
    """区分确认日原值、结算日已实现损益与期末未实现估值变动（绝不改写原值，不自动结售汇/过账）。"""
    originals: dict[str, FxExposureEvent] = {}
    settlements: dict[str, list[FxExposureEvent]] = defaultdict(list)
    for ev in events:
        if ev.event_date > as_of:
            continue
        if ev.action == "recognize":
            if ev.exposure_id in originals:
                raise ValueError("外币敞口重复确认")
            originals[ev.exposure_id] = ev
        else:
            settlements[ev.exposure_id].append(ev)
    if settlements.keys() - originals.keys():
        raise ValueError("结算缺少原敞口")
    rates_by_id = {r.rate_id: r for r in rate_book.rates if r.rate_date <= as_of}
    pin_map = pin_rate_ids or {}

    rows: list[dict[str, Any]] = []
    missing_currencies: list[str] = []
    totals_by_currency: dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
    sum_rounded_val = D0
    sum_exact_val = Decimal("0")
    total_unrealized_diff = D0
    total_realized_diff = D0

    total_adjustment = D0
    for eid, original in sorted(originals.items()):
        cur = original.currency
        rem_f = original.foreign_amount
        book = original.cny_amount
        realized = adjustment = D0
        lines = []
        for ev, part, legacy in replay_fx_book(original, settlements[eid]):
            rem_f, book = part.remaining_foreign, part.remaining_book
            realized += part.realized
            adjustment += part.adjustment
            lines.append({
                "event_id": ev.event_id,
                "settled_on": ev.event_date.isoformat(),
                "settled_foreign": str(ev.foreign_amount),
                "settled_rate_id": ev.applied_rate_id,
                "settled_rate": format(q6(ev.applied_rate), ".6f"),
                "settled_cny": format(ev.cny_amount, ".2f"),
                "realized_fx_diff_cny": format(part.realized, ".2f"),
                "allocated_book_cny": format(part.allocated, ".2f"),
                "book_rounding_adjustment_cny": format(part.adjustment, ".2f"),
                "remaining_book_cny": format(book, ".2f"),
                "legacy_reconstructed": legacy,
                "reference": ev.reference,
            })
        rec = {
            "exposure_id": eid,
            "direction": original.direction,
            "source_ref": original.source_ref,
            "counterparty": original.counterparty,
            "currency": cur,
            "minor_units": original.minor_units,
            "recognized_on": original.event_date.isoformat(),
            "original_foreign": str(original.foreign_amount),
            "remaining_foreign": str(rem_f),
            "recognized_rate_id": original.applied_rate_id,
            "recognized_rate": format(original.applied_rate, ".6f"),
            "recognized_rate_source": original.rate_source,
            "recognized_rate_version": original.rate_source_version,
            "original_cny_book_value": format(original.cny_amount, ".2f"),
            "remaining_cny_book_value": format(book, ".2f"),
            "realized_fx_diff_cny": format(realized, ".2f"),
            "book_rounding_adjustment_cny": format(adjustment, ".2f"),
            "settlements": lines,
        }
        totals_by_currency[cur] = quantize_currency(totals_by_currency[cur] + rem_f, cur)
        total_realized_diff += realized
        total_adjustment += adjustment

        if rem_f == Decimal("0"):
            rows.append({
                **rec,
                "valuation_missing_rate": False,
                "valuation_cny": "0.00",
                "unrealized_valuation_change_cny": "0.00",
                "same_day_rate_versions": 0,
            })
            continue

        snap: FxRateSnapshot | None = None
        if cur in pin_map and pin_map[cur] in rates_by_id:
            cand = rates_by_id[pin_map[cur]]
            if cand.base_currency == cur:
                snap = cand
        if cur not in pin_map:
            snap = rate_book.lookup(cur, as_of)  # type: ignore[arg-type]

        same_day_cnt = len(_same_day_versions(rate_book, cur, snap.rate_date)) if snap else 0
        if snap is None:
            if cur not in missing_currencies:
                missing_currencies.append(cur)
            rows.append({
                **rec,
                "valuation_missing_rate": True,
                "valuation_cny": None,
                "unrealized_valuation_change_cny": None,
                "same_day_rate_versions": 0,
            })
            continue

        raw_exact = rem_f * snap.rate
        exact_8 = q8(raw_exact)
        val_cny = q2(raw_exact)
        line_round_diff = q8(exact_8 - val_cny)
        unrealized = q2(val_cny - book)
        sum_rounded_val = q2(sum_rounded_val + val_cny)
        sum_exact_val += raw_exact
        total_unrealized_diff = q2(total_unrealized_diff + unrealized)

        rows.append({
            **rec,
            "valuation_missing_rate": False,
            "valuation_rate_id": snap.rate_id,
            "valuation_rate": format(q6(snap.rate), ".6f"),
            "valuation_rate_date": snap.rate_date.isoformat(),
            "valuation_rate_source": snap.source,
            "valuation_rate_version": snap.source_version,
            "same_day_rate_versions": same_day_cnt,
            "valuation_exact_cny": format(exact_8, ".8f"),
            "valuation_cny": format(val_cny, ".2f"),
            "line_rounding_diff_cny": format(line_round_diff, ".8f"),
            "unrealized_valuation_change_cny": format(unrealized, ".2f"),
            "original_value_preserved": True,
        })

    avail = len(missing_currencies) == 0
    rounded_exact_sum = q2(sum_exact_val) if avail else None
    rounding_adj = q2(sum_rounded_val - rounded_exact_sum) if (avail and rounded_exact_sum is not None) else D0

    return {
        "company": company,
        "as_of": as_of.isoformat(),
        "auto_fx_settlement_triggered": False,
        "auto_posted_to_gl": False,
        "original_value_preserved": True,
        "totals_by_currency": {k: str(v) for k, v in sorted(totals_by_currency.items())},
        "missing_rate_currencies": missing_currencies,
        "consolidated_cny_available": avail,
        "sum_of_rounded_valuation_cny": format(sum_rounded_val, ".2f") if avail else None,
        "rounded_of_exact_valuation_cny": format(rounded_exact_sum, ".2f") if rounded_exact_sum is not None else None,
        "rounding_adjustment_cny": format(rounding_adj, ".2f"),
        "total_unrealized_valuation_change_cny": format(total_unrealized_diff, ".2f") if avail else None,
        "total_book_rounding_adjustment_cny": format(total_adjustment, ".2f"),
        "total_realized_fx_diff_cny": format(total_realized_diff, ".2f"),
        "exposures": rows,
    }


# ---------------------------------------------------------------------------
# SG-72: 13-Week Rolling Cash Forecast & Historical Backtest
# ---------------------------------------------------------------------------

@fx_precision()
def project_weeks(source: FrozenWeeklyForecast, horizon: int) -> dict[str, WeeklyScenarioSeries]:
    """只用首次冻结的逐周结果，按请求窗口重算合计和首个缺口。"""
    projection = source.frozen_projection or source.scenarios
    result = {}
    for key in ("confirmed", "expected", "stress"):
        series = projection.get(key)
        if series is None or not 1 <= horizon <= len(series.weeks):
            raise ValueError("原冻结版本未覆盖请求的预测期限，请显式重述")
        weeks = series.weeks[:horizon]
        result[key] = series.model_copy(update={
            "weeks": weeks,
            "total_inflow": sum((w.inflow for w in weeks), D0),
            "total_outflow": sum((w.outflow for w in weeks), D0),
            "ending_balance": weeks[-1].ending_balance,
            "min_balance": min(series.opening_balance, *(w.ending_balance for w in weeks)),
            "first_gap_week": next((w.week_index for w in weeks if w.gap_amount > D0), None),
        })
    return result


@fx_precision()
def build_13_week_forecast(
    *,
    version: int,
    forecast_as_of: date,
    horizon_weeks: int = 13,
    account_book: TreasuryAccountBook,
    transfer_book: InternalTransferBook,
    cash_book: CashflowBook,
    open_book: OpenItemBook,
    bank_book: BankEntryBook,
    alloc_book: AllocationBook,
    ar_book: ReceivablesBook,
    held_requests: Sequence[HeldRequestItem] = (),
    company: str = "",
    actor: str = "cashier",
    reference: str = "WF-1",
    note: str = "",
    idempotency_key: str | None = None,
) -> FrozenWeeklyForecast:
    """严格冻结 forecast_as_of 当日可知信息，生成 13 周 confirmed / expected / stress 三情景预测快照。"""
    # 严禁晚到信息渗入：所有台账统一截断至 forecast_as_of
    o_cut = open_book.through(forecast_as_of)
    b_cut = bank_book.through(forecast_as_of)
    al_cut = alloc_book.through(forecast_as_of)
    ar_cut = ar_book.through(forecast_as_of)
    tr_cut = transfer_book.through(forecast_as_of)

    bal = build_multi_account_balances(
        company=company,
        as_of=forecast_as_of,
        account_book=account_book,
        transfer_book=tr_cut,
        cash_book=cash_book,
        bank_book=b_cut,
    )
    opening_cash = bal.cny_only_total_balance
    item_rem = al_cut.item_remaining_map(o_cut)

    # 争议应收金额（仅截至 forecast_as_of 已登记的未决争议）
    disputed_by_item: dict[str, Decimal] = defaultdict(lambda: D0)
    for d in ar_cut.open_disputes():
        if d.recorded_on <= forecast_as_of and d.disputed_amount.currency == "CNY":
            disputed_by_item[d.open_item_id] = q2(disputed_by_item[d.open_item_id] + d.disputed_amount.amount)
    total_disputed_ar = q2(sum(disputed_by_item.values(), D0))

    # 承诺回款日期覆盖（仅 <= forecast_as_of 登记的承诺）
    promise_date_by_item: dict[str, date] = {}
    for p in ar_cut.promises:
        for iid in p.open_item_ids:
            promise_date_by_item[iid] = p.expected_on

    held_total = q2(sum((h.requested_amount.amount for h in held_requests if h.requested_amount.currency == "CNY"), D0))

    horizon_end = forecast_as_of + timedelta(days=horizon_weeks * 7 - 1)

    def _week_of(day: date) -> int | None:
        if day > horizon_end:
            return None
        eff = max(forecast_as_of, day)
        return ((eff - forecast_as_of).days // 7) + 1

    # 收集三情景各自的周流入与周流出
    inflows_by_scen: dict[str, dict[int, list[tuple[Decimal, str]]]] = {s: defaultdict(list) for s in ("confirmed", "expected", "stress")}
    outflows_by_scen: dict[str, dict[int, list[tuple[Decimal, str]]]] = {s: defaultdict(list) for s in ("confirmed", "expected", "stress")}

    # 1. 应付未结项（已确认义务：三情景均计入流出）
    for it in o_cut.items:
        if it.original_amount.currency != "CNY":
            continue
        rem = item_rem.get(it.item_id, D0)
        if rem <= D0:
            continue
        if it.direction == "payable":
            wk = _week_of(it.due_on)
            if wk is not None:
                for sc in ("confirmed", "expected", "stress"):
                    outflows_by_scen[sc][wk].append((rem, it.source_ref))
        else:
            # 应收未结项：扣除争议后的净应收计入 expected（按承诺日或到期日）；confirmed/stress 不依赖未确认应收回款
            disp = min(rem, disputed_by_item.get(it.item_id, D0))
            undisputed = q2(rem - disp)
            if undisputed > D0:
                exp_day = promise_date_by_item.get(it.item_id, it.due_on)
                wk = _week_of(exp_day)
                if wk is not None:
                    inflows_by_scen["expected"][wk].append((undisputed, it.source_ref))

    # 2. 计划现金事件（仅 scheduled_on >= forecast_as_of 且在预测窗内，按 certainty 区分 committed vs planned）
    for ev in cash_book.planned_events:
        if ev.amount.currency != "CNY" or ev.scheduled_on < forecast_as_of:
            continue
        wk = _week_of(ev.scheduled_on)
        if wk is None:
            continue
        if ev.direction == "outflow":
            for sc in ("confirmed", "expected", "stress"):
                outflows_by_scen[sc][wk].append((ev.amount.amount, ev.reference))
        else:
            if ev.certainty == "committed":
                inflows_by_scen["confirmed"][wk].append((ev.amount.amount, ev.reference))
                inflows_by_scen["expected"][wk].append((ev.amount.amount, ev.reference))
            else:
                inflows_by_scen["expected"][wk].append((ev.amount.amount, ev.reference))

    # 3. 压力情景：若存在暂缓/或有风险支出，假设在首周出现流动性挤压（不改写原账本，仅压力测算）
    if held_total > D0:
        outflows_by_scen["stress"][1].append((held_total, "STRESS-HELD"))

    scen_labels = {
        "confirmed": ("确认情景（仅已确认流入与已承诺支出）", ("排除全部未确认应收回款与争议款项", "计入全部已承诺应付及固定支出")),
        "expected": ("预期情景（含无争议应收预期回款与计划流入）", ("扣除已登记争议应收额", "无争议应收按最新承诺日或到期日计入预期流入")),
        "stress": ("压力情景（零非确认回款叠加暂缓风险支出）", ("所有未确认应收与计划流入按 0 计", "已暂缓申请计入压力情景流动性冲击测算")),
    }

    scenarios: dict[str, WeeklyScenarioSeries] = {}
    for sc in ("confirmed", "expected", "stress"):
        label, assums = scen_labels[sc]
        running = opening_cash
        tot_in = D0
        tot_out = D0
        min_bal = running
        first_gap_wk: int | None = None
        buckets: list[WeeklyForecastBucket] = []
        for wk in range(1, horizon_weeks + 1):
            ws = forecast_as_of + timedelta(days=(wk - 1) * 7)
            we = ws + timedelta(days=6)
            w_open = running
            w_in = q2(sum((a for a, _ in inflows_by_scen[sc][wk]), D0))
            w_out = q2(sum((a for a, _ in outflows_by_scen[sc][wk]), D0))
            running = q2(w_open + w_in - w_out)
            gap = q2(-running) if running < D0 else D0
            if running < min_bal:
                min_bal = running
            if first_gap_wk is None and running < D0:
                first_gap_wk = wk
            tot_in = q2(tot_in + w_in)
            tot_out = q2(tot_out + w_out)
            refs = tuple(r for _, r in inflows_by_scen[sc][wk] + outflows_by_scen[sc][wk])
            buckets.append(
                WeeklyForecastBucket(
                    week_index=wk,
                    week_start=ws,
                    week_end=we,
                    opening_balance=w_open,
                    inflow=w_in,
                    outflow=w_out,
                    ending_balance=running,
                    gap_amount=gap,
                    item_refs=refs,
                )
            )
        scenarios[sc] = WeeklyScenarioSeries(
            scenario=sc,  # type: ignore[arg-type]
            label=label,
            opening_balance=opening_cash,
            total_inflow=tot_in,
            total_outflow=tot_out,
            ending_balance=running,
            min_balance=min_bal,
            first_gap_week=first_gap_wk,
            weeks=tuple(buckets),
            assumptions=assums,
        )

    return FrozenWeeklyForecast(
        version=version,
        forecast_as_of=forecast_as_of,
        horizon_weeks=horizon_weeks,
        opening_balance_cny=opening_cash,
        frozen_disputed_ar_cny=total_disputed_ar,
        frozen_held_requests_cny=held_total,
        frozen_source_versions={
            "accounts": account_book.version,
            "transfers": transfer_book.version,
            "cashflow": cash_book.version,
            "open_items": open_book.version,
            "bank_entries": bank_book.version,
            "allocations": alloc_book.version,
            "receivables": ar_book.version,
        },
        scenarios=scenarios,
        production_accuracy_promised=False,
        actor=actor,
        reference=reference,
        note=note,
        idempotency_key=idempotency_key,
    )


@fx_precision()
def backtest_weekly_forecast(
    forecast: FrozenWeeklyForecast,
    *,
    scenario: str = "expected",
    actual_weekly_endings: dict[int, Decimal] | None = None,
) -> dict[str, Any]:
    """回测已冻结的 13 周预测：有后验样本时按周报告绝对误差、缺口漏报与误报；无后验样本只报告情景差额。"""
    if scenario not in forecast.scenarios:
        raise ValueError(f"未知预测情景 {scenario}")
    chosen = forecast.scenarios[scenario]
    conf_s = forecast.scenarios["confirmed"]
    exp_s = forecast.scenarios["expected"]
    str_s = forecast.scenarios["stress"]

    scenario_spreads = [
        {
            "week_index": wk,
            "week_start": exp_s.weeks[wk - 1].week_start.isoformat(),
            "week_end": exp_s.weeks[wk - 1].week_end.isoformat(),
            "confirmed_ending": format(conf_s.weeks[wk - 1].ending_balance, ".2f"),
            "expected_ending": format(exp_s.weeks[wk - 1].ending_balance, ".2f"),
            "stress_ending": format(str_s.weeks[wk - 1].ending_balance, ".2f"),
            "expected_minus_confirmed": format(q2(exp_s.weeks[wk - 1].ending_balance - conf_s.weeks[wk - 1].ending_balance), ".2f"),
            "expected_minus_stress": format(q2(exp_s.weeks[wk - 1].ending_balance - str_s.weeks[wk - 1].ending_balance), ".2f"),
        }
        for wk in range(1, forecast.horizon_weeks + 1)
    ]

    auditable = forecast.knowledge_basis in ("captured", "simulation") and (
        forecast.captured_at is not None and forecast.knowledge_version is not None
    )
    provenance = {
        "knowledge_basis": forecast.knowledge_basis,
        "knowledge_version": forecast.knowledge_version,
        "captured_at": forecast.captured_at.isoformat() if forecast.captured_at else None,
        "contemporaneous": auditable and forecast.knowledge_basis == "captured",
    }
    actuals = (actual_weekly_endings or {}) if auditable else {}
    if not actuals:
        return {
            **provenance,
            "forecast_id": forecast.forecast_id,
            "forecast_version": forecast.version,
            "forecast_as_of": forecast.forecast_as_of.isoformat(),
            "scenario": scenario,
            "has_posterior_samples": False,
            "production_accuracy_promised": False,
            "note": ("当前无后验实际样本，仅报告三情景差额，不输出虚假预测准确率。" if auditable
                     else "事后重述或缺少获知时点的旧快照仅可比较情景，不计入历史回测。"),
            "scenario_spreads": scenario_spreads,
            "weekly_backtest": [],
        }

    rows: list[dict[str, Any]] = []
    abs_errors: list[Decimal] = []
    gap_missed = 0
    gap_false_alarm = 0
    for b in chosen.weeks:
        if b.week_index not in actuals:
            continue
        act = q2(actuals[b.week_index])
        pred = b.ending_balance
        abs_err = q2(abs(act - pred))
        abs_errors.append(abs_err)
        missed = (act < D0 and pred >= D0)
        false_alarm = (pred < D0 and act >= D0)
        if missed:
            gap_missed += 1
        if false_alarm:
            gap_false_alarm += 1
        rows.append({
            "week_index": b.week_index,
            "week_start": b.week_start.isoformat(),
            "week_end": b.week_end.isoformat(),
            "predicted_ending": format(pred, ".2f"),
            "actual_ending": format(act, ".2f"),
            "abs_balance_error": format(abs_err, ".2f"),
            "gap_missed": missed,
            "gap_false_alarm": false_alarm,
        })

    mean_err = q2(sum(abs_errors, D0) / Decimal(len(abs_errors))) if abs_errors else D0
    max_err = max(abs_errors) if abs_errors else D0
    return {
        **provenance,
        "forecast_id": forecast.forecast_id,
        "forecast_version": forecast.version,
        "forecast_as_of": forecast.forecast_as_of.isoformat(),
        "scenario": scenario,
        "has_posterior_samples": True,
        "evaluated_weeks": len(rows),
        "mean_abs_balance_error": format(mean_err, ".2f"),
        "max_abs_balance_error": format(max_err, ".2f"),
        "gap_missed_count": gap_missed,
        "gap_false_alarm_count": gap_false_alarm,
        "production_accuracy_promised": False,
        "note": ("回测结果仅反映历史合成样本偏差，不构成实际企业未来预测准确率承诺。"
                 if provenance["contemporaneous"] else "异日首次冻结，仅用于合成模拟偏差比较，不能证明业务日当时可知。"),
        "scenario_spreads": scenario_spreads,
        "weekly_backtest": rows,
    }


__all__ = [
    "allocate_fx_book",
    "replay_fx_book",
    "backtest_weekly_forecast",
    "project_weeks",
    "build_13_week_forecast",
    "build_rolling_budget_summary",
    "replay_budget_revisions",
    "valuate_fx_exposures",
]
