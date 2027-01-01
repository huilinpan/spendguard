"""多币种折算、舍入差额计算与跨币种汇率核查引擎（SG-34）。

硬约束：
1. 金额（0.01）与汇率（0.000001）全部采用 Decimal + ROUND_HALF_UP，绝不使用 float。
2. 缺有效汇率时明确拒绝折算与跨币种合计，绝不静默使用默认汇率。
3. 逐行折算保留原币、精确折算值（8 位小数）、四舍五入后本位币（2 位小数）与行级舍入差额；
   汇总层同时披露「分行舍入合计」与「精确加总后舍入」的舍入差额 rounding_adjustment_cny。
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date
from decimal import Decimal
from ..contracts.money import fx_precision
from typing import Sequence

from ..contracts.fx import (
    FxRateBook,
    FxRateSnapshot,
    FxTranslationRow,
    FxValuationSnapshot,
    q6,
    q8,
)
from ..contracts.money import CurrencyScopeError, Money, q2

D0 = Decimal("0.00")


@fx_precision()
def convert_to_cny(
    money: Money,
    *,
    as_of: date,
    rate_book: FxRateBook,
) -> tuple[Money, Decimal, Decimal, FxRateSnapshot | None]:
    """将原币金额按截至 as_of 的有效合成汇率折算为人民币。

    返回：(converted_cny, exact_cny_8dp, rounding_diff_8dp, used_rate_snapshot_or_none_for_cny)
    缺少有效汇率时抛出 CurrencyScopeError。
    """
    if money.currency == "CNY":
        exact = q8(money.amount)
        rounded = q2(money.amount)
        return Money.of(rounded, "CNY"), exact, q8(exact - rounded), None

    snap = rate_book.lookup(money.currency, as_of)
    if snap is None:
        raise CurrencyScopeError(
            f"缺少 {money.currency}/CNY 截至 {as_of.isoformat()} 的有效合成汇率快照，禁止使用默认汇率或直接跨币相加"
        )
    exact = q8(money.amount * snap.rate)
    rounded = q2(money.amount * snap.rate)
    diff = q8(exact - rounded)
    return Money.of(rounded, "CNY"), exact, diff, snap


@fx_precision()
def valuate_balances_to_cny(
    *,
    company: str,
    as_of: date,
    items: Sequence[tuple[str, Money]],
    rate_book: FxRateBook,
    confirmed_conversions_count: int = 0,
) -> FxValuationSnapshot:
    """对多账户/多币种余额执行跨币种本位币折算并披露舍入差额与缺汇率清单。"""
    totals_by_cur: dict[str, Decimal] = defaultdict(lambda: D0)
    rows: list[FxTranslationRow] = []
    missing: list[str] = []
    sum_rounded = D0
    sum_exact = Decimal("0")

    for label, money in items:
        totals_by_cur[money.currency] = q2(totals_by_cur[money.currency] + money.amount)
        if money.currency == "CNY":
            exact = q8(money.amount)
            rounded = q2(money.amount)
            sum_rounded = q2(sum_rounded + rounded)
            sum_exact += money.amount
            rows.append(
                FxTranslationRow(
                    label=label,
                    original_amount=money,
                    applied_rate_id="CNY-BASE",
                    applied_rate="1.000000",
                    rate_date=as_of,
                    rate_source="本位币",
                    rate_source_version="v1",
                    exact_cny=format(exact, ".8f"),
                    converted_cny=rounded,
                    rounding_diff_cny="0.00000000",
                    missing_rate=False,
                )
            )
            continue

        snap = rate_book.lookup(money.currency, as_of)
        if snap is None:
            if money.currency not in missing:
                missing.append(money.currency)
            rows.append(
                FxTranslationRow(
                    label=label,
                    original_amount=money,
                    missing_rate=True,
                )
            )
            continue

        raw_exact = money.amount * snap.rate
        exact_8 = q8(raw_exact)
        rounded = q2(raw_exact)
        diff = q8(exact_8 - rounded)
        sum_rounded = q2(sum_rounded + rounded)
        sum_exact += raw_exact
        rows.append(
            FxTranslationRow(
                label=label,
                original_amount=money,
                applied_rate_id=snap.rate_id,
                applied_rate=format(q6(snap.rate), ".6f"),
                rate_date=snap.rate_date,
                rate_source=snap.source,
                rate_source_version=snap.source_version,
                exact_cny=format(exact_8, ".8f"),
                converted_cny=rounded,
                rounding_diff_cny=format(diff, ".8f"),
                missing_rate=False,
            )
        )

    avail = len(missing) == 0
    rounded_sum = q2(sum_exact) if avail else None
    adj = q2(sum_rounded - rounded_sum) if (avail and rounded_sum is not None) else D0

    notes = [
        "金额精度 0.01（ROUND_HALF_UP），汇率精度 0.000001；仅使用合成汇率，不调用外部收费或真实银行接口。",
        "不同币种严禁直接相加；保留全部原币金额与本位币折算记录。",
    ]
    if not avail:
        notes.append(f"币种 {', '.join(missing)} 缺少截至 {as_of.isoformat()} 的有效汇率快照，拒绝输出跨币种人民币汇总。")
    elif adj != D0:
        notes.append(f"分行四舍五入合计（¥{sum_rounded:.2f}）与精确加总后舍入（¥{rounded_sum:.2f}）存在舍入差额 ¥{adj:.2f}。")

    return FxValuationSnapshot(
        company=company,
        as_of=as_of,
        rate_version=rate_book.version,
        totals_by_currency={k: format(v, ".2f") for k, v in sorted(totals_by_cur.items())},
        rows=tuple(rows),
        missing_rate_currencies=tuple(missing),
        consolidated_cny_available=avail,
        sum_of_rounded_lines_cny=sum_rounded if avail else None,
        rounded_of_exact_sum_cny=rounded_sum,
        rounding_adjustment_cny=adj,
        confirmed_conversions_count=confirmed_conversions_count,
        notes=tuple(notes),
    )


__all__ = ["convert_to_cny", "valuate_balances_to_cny"]
