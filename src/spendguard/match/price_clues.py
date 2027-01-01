"""供应商历史价格波动与异常交易线索确定性检测引擎（SG-20 · V4.1）。

硬约束：
1. 纯 Decimal 中位数与比率计算，绝不使用 float，绝不调用 LLM。
2. 历史样本不足 2 笔的新 SKU 不触发价格基线误报。
3. 全部产出为只读调查线索（advisory_only=True, auto_blocks_payment=False），须人工核实，不替代五单规则。
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from typing import Sequence

from ..contracts.analytics import (
    ClueSeverity,
    HistoricalPriceRecord,
    PriceAnomalyFinding,
    SkuPriceBaseline,
    TransactionClueRecord,
    TransactionCluesSnapshot,
)
from ..contracts.money import Money, q2, require_cny

D0 = Decimal("0.00")
D0_4 = Decimal("0.0000")
SPIKE_WARN = Decimal("0.2000")
SPIKE_HIGH = Decimal("0.3500")
DROP_WARN = Decimal("-0.4000")
PEER_WARN = Decimal("0.2500")
PEER_HIGH = Decimal("0.4500")
STRUCTURING_LOW_RATIO = Decimal("0.9000")
DORMANT_DAYS = 180
DORMANT_LARGE_CNY = Decimal("50000.00")


def _q4(v: Decimal) -> Decimal:
    return v.quantize(Decimal("0.0001"))


def _median_decimal(values: Sequence[Decimal]) -> Decimal:
    ordered = sorted(values)
    n = len(ordered)
    mid = n // 2
    if n % 2 == 1:
        return q2(ordered[mid])
    return q2((ordered[mid - 1] + ordered[mid]) / Decimal(2))


def detect_price_and_tx_clues(
    *,
    company: str,
    as_of: date,
    historical_prices: Sequence[HistoricalPriceRecord] = (),
    candidate_prices: Sequence[HistoricalPriceRecord] = (),
    historical_transactions: Sequence[TransactionClueRecord] = (),
    candidate_transactions: Sequence[TransactionClueRecord] = (),
    approval_threshold_cny: Decimal = Decimal("2000.00"),
) -> TransactionCluesSnapshot:
    """基于历史价格与交易台账，纯确定性检测 6 类只读价格与异常交易调查线索。"""
    findings: list[PriceAnomalyFinding] = []
    fid_seq = 0

    def next_id(prefix: str) -> str:
        nonlocal fid_seq
        fid_seq += 1
        return f"{prefix}-{fid_seq:03d}"

    # 1. 构建全市场 SKU 历史基线（仅统计 <= as_of 的历史价格样本）
    valid_hist_prices = [p for p in historical_prices if p.recorded_on <= as_of]
    by_sku: dict[str, list[HistoricalPriceRecord]] = defaultdict(list)
    by_sup_sku: dict[tuple[str, str], list[HistoricalPriceRecord]] = defaultdict(list)
    for p in valid_hist_prices:
        require_cny(p.unit_price.currency)
        by_sku[p.sku].append(p)
        by_sup_sku[(p.supplier, p.sku)].append(p)

    sku_baselines: list[SkuPriceBaseline] = []
    for sku in sorted(by_sku):
        rows = by_sku[sku]
        prices = [r.unit_price.amount for r in rows]
        sku_baselines.append(
            SkuPriceBaseline(
                sku=sku,
                sample_count=len(rows),
                median_unit_price=Money.of(_median_decimal(prices)),
                min_unit_price=Money.of(min(prices)),
                max_unit_price=Money.of(max(prices)),
                suppliers=tuple(sorted({r.supplier for r in rows})),
            )
        )

    # 2. 候选单价对比检测（同供应商涨价 / 异常暴跌 / 跨供应商溢价）
    for cand in candidate_prices:
        if cand.recorded_on > as_of:
            continue
        require_cny(cand.unit_price.currency)
        cur_p = cand.unit_price.amount
        # 2a. 同供应商同 SKU 历史基线（至少 2 条早于或等于当前日期的历史记录）
        own_hist = [h for h in by_sup_sku.get((cand.supplier, cand.sku), ()) if h.record_id != cand.record_id and h.recorded_on <= cand.recorded_on]
        if len(own_hist) >= 2:
            med = _median_decimal([h.unit_price.amount for h in own_hist])
            if med > D0:
                dev = _q4((cur_p - med) / med)
                refs = tuple([cand.record_id] + [h.record_id for h in own_hist[:4]])
                if dev >= SPIKE_WARN:
                    sev: ClueSeverity = "high" if dev >= SPIKE_HIGH else "warn"
                    findings.append(
                        PriceAnomalyFinding(
                            finding_id=next_id("CLUE-PRC"),
                            kind="price_spike",
                            severity=sev,
                            supplier=cand.supplier,
                            sku=cand.sku,
                            current_value=f"¥{cur_p:.2f}",
                            baseline_value=f"同供应商中位价 ¥{med:.2f}（{len(own_hist)} 笔）",
                            deviation_ratio=dev,
                            evidence_refs=refs,
                            explanation=f"供应商「{cand.supplier}」SKU {cand.sku} 本次单价 ¥{cur_p:.2f} 较其历史中位价 ¥{med:.2f} 上浮 {dev * 100:.2f}%，建议核查涨价依据或调价协议。",
                        )
                    )
                elif dev <= DROP_WARN:
                    findings.append(
                        PriceAnomalyFinding(
                            finding_id=next_id("CLUE-PRC"),
                            kind="price_drop_suspicious",
                            severity="warn",
                            supplier=cand.supplier,
                            sku=cand.sku,
                            current_value=f"¥{cur_p:.2f}",
                            baseline_value=f"同供应商中位价 ¥{med:.2f}（{len(own_hist)} 笔）",
                            deviation_ratio=dev,
                            evidence_refs=refs,
                            explanation=f"供应商「{cand.supplier}」SKU {cand.sku} 单价 ¥{cur_p:.2f} 较历史中位价 ¥{med:.2f} 骤降 {abs(dev) * 100:.2f}%，提示核对规格降级或异常低开票风险。",
                        )
                    )

        # 2b. 跨供应商同 SKU 市场基线（排除自身，至少 2 笔同业记录）
        peer_hist = [h for h in by_sku.get(cand.sku, ()) if h.supplier != cand.supplier and h.recorded_on <= cand.recorded_on]
        if len(peer_hist) >= 2:
            p_med = _median_decimal([h.unit_price.amount for h in peer_hist])
            if p_med > D0:
                p_dev = _q4((cur_p - p_med) / p_med)
                if p_dev >= PEER_WARN:
                    sev = "high" if p_dev >= PEER_HIGH else "warn"
                    peer_sups = "、".join(sorted({h.supplier for h in peer_hist}))
                    findings.append(
                        PriceAnomalyFinding(
                            finding_id=next_id("CLUE-PEER"),
                            kind="cross_supplier_premium",
                            severity=sev,
                            supplier=cand.supplier,
                            sku=cand.sku,
                            current_value=f"¥{cur_p:.2f}",
                            baseline_value=f"其他供应商中位价 ¥{p_med:.2f}（{peer_sups}）",
                            deviation_ratio=p_dev,
                            evidence_refs=tuple([cand.record_id] + [h.record_id for h in peer_hist[:4]]),
                            explanation=f"SKU {cand.sku} 向「{cand.supplier}」采购单价 ¥{cur_p:.2f} 高于其他供应商历史中位价 ¥{p_med:.2f} 达 {p_dev * 100:.2f}%，建议核查比价与指定供应商依据。",
                        )
                    )

    # 3. 异常交易行为线索检测（临线凑整 / 短时频发 / 休眠供应商大额重启）
    all_tx = [t for t in (*historical_transactions, *candidate_transactions) if t.occurred_on <= as_of]
    # 去重 tx_id
    dedup_tx: dict[str, TransactionClueRecord] = {}
    for t in all_tx:
        dedup_tx[t.tx_id] = t
    tx_by_sup: dict[str, list[TransactionClueRecord]] = defaultdict(list)
    for t in dedup_tx.values():
        tx_by_sup[t.supplier].append(t)

    low_bound = q2(approval_threshold_cny * STRUCTURING_LOW_RATIO)
    for tx in all_tx:
        require_cny(tx.amount.currency)
    win30_start = as_of - timedelta(days=30)
    win14_start = as_of - timedelta(days=14)
    win7_start = as_of - timedelta(days=6)

    for sup in sorted(tx_by_sup):
        rows = sorted(tx_by_sup[sup], key=lambda x: (x.occurred_on, x.tx_id))

        # 3a. 临审批线凑整（30 日内 >= 3 笔处于 [90%审批线, 审批线)）或 14 日内 >= 3 笔相同千元整数额
        near_line = [
            r for r in rows
            if win30_start <= r.occurred_on <= as_of and low_bound <= r.amount.amount < approval_threshold_cny
        ]
        if len(near_line) >= 3:
            total_near = q2(sum((r.amount.amount for r in near_line), D0))
            findings.append(
                PriceAnomalyFinding(
                    finding_id=next_id("CLUE-STR"),
                    kind="round_amount_structuring",
                    severity="high",
                    supplier=sup,
                    sku=None,
                    current_value=f"{len(near_line)} 笔合计 ¥{total_near:.2f}",
                    baseline_value=f"审批线 ¥{approval_threshold_cny:.2f}（临线区间 ¥{low_bound:.2f}–¥{approval_threshold_cny:.2f}）",
                    deviation_ratio=_q4(Decimal(len(near_line)) / Decimal(3)),
                    evidence_refs=tuple(r.tx_id for r in near_line[:6]),
                    explanation=f"供应商「{sup}」近 30 日内出现 {len(near_line)} 笔紧贴审批线 ¥{approval_threshold_cny:.2f} 下方的付款（合计 ¥{total_near:.2f}），存在疑似凑整规避线索，请结合拆单规则复核。",
                )
            )
        else:
            recent14 = [r for r in rows if win14_start <= r.occurred_on <= as_of]
            by_round_amt: dict[Decimal, list[TransactionClueRecord]] = defaultdict(list)
            for r in recent14:
                if r.amount.amount >= Decimal("1000.00") and (r.amount.amount % Decimal("1000.00") == D0):
                    by_round_amt[r.amount.amount].append(r)
            for r_amt, r_list in sorted(by_round_amt.items()):
                if len(r_list) >= 3:
                    findings.append(
                        PriceAnomalyFinding(
                            finding_id=next_id("CLUE-RND"),
                            kind="round_amount_structuring",
                            severity="warn",
                            supplier=sup,
                            sku=None,
                            current_value=f"{len(r_list)} 笔相同整额 ¥{r_amt:.2f}",
                            baseline_value="14 日内重复千元整额上限 2 笔",
                            deviation_ratio=_q4(Decimal(len(r_list)) / Decimal(2)),
                            evidence_refs=tuple(r.tx_id for r in r_list[:6]),
                            explanation=f"供应商「{sup}」近 14 日内连续出现 {len(r_list)} 笔相同千元整额交易（单笔 ¥{r_amt:.2f}），建议核实合同明细与验收单据。",
                        )
                    )

        # 3b. 7 日短时高频付款爆发（>= 4 笔）
        recent7 = [r for r in rows if win7_start <= r.occurred_on <= as_of]
        if len(recent7) >= 4:
            tot7 = q2(sum((r.amount.amount for r in recent7), D0))
            sev = "high" if len(recent7) >= 6 else "warn"
            findings.append(
                PriceAnomalyFinding(
                    finding_id=next_id("CLUE-FRQ"),
                    kind="burst_frequency",
                    severity=sev,
                    supplier=sup,
                    sku=None,
                    current_value=f"7 日内 {len(recent7)} 笔（合计 ¥{tot7:.2f}）",
                    baseline_value="常规 7 日频次参考上限 3 笔",
                    deviation_ratio=_q4(Decimal(len(recent7)) / Decimal(3)),
                    evidence_refs=tuple(r.tx_id for r in recent7[:6]),
                    explanation=f"供应商「{sup}」最近 7 日内集中发生 {len(recent7)} 笔交易（合计 ¥{tot7:.2f}），存在短时高频异常线索，建议集中复核往来明细。",
                )
            )

        # 3c. 休眠供应商大额重启（与前序最近交易间隔 >= 180 天且新交易 >= 50,000 或 >= 2 倍历史均值）
        if len(rows) >= 2:
            latest = rows[-1]
            prior = rows[:-1]
            gap_days = (latest.occurred_on - prior[-1].occurred_on).days
            prior_avg = q2(sum((p.amount.amount for p in prior), D0) / Decimal(len(prior)))
            if gap_days >= DORMANT_DAYS and (
                latest.amount.amount >= DORMANT_LARGE_CNY or (prior_avg > D0 and latest.amount.amount >= q2(prior_avg * Decimal("2")))
            ):
                ratio = _q4(latest.amount.amount / prior_avg) if prior_avg > D0 else D0_4
                findings.append(
                    PriceAnomalyFinding(
                        finding_id=next_id("CLUE-DRM"),
                        kind="dormant_supplier_reactivation",
                        severity="high",
                        supplier=sup,
                        sku=None,
                        current_value=f"休眠 {gap_days} 天后单笔 ¥{latest.amount.amount:.2f}",
                        baseline_value=f"历史均值 ¥{prior_avg:.2f}（上次交易 {prior[-1].occurred_on.isoformat()}）",
                        deviation_ratio=ratio,
                        evidence_refs=(prior[-1].tx_id, latest.tx_id),
                        explanation=f"供应商「{sup}」已沉寂 {gap_days} 天（>= 180 天），于 {latest.occurred_on.isoformat()} 突然发生大额交易 ¥{latest.amount.amount:.2f}，请重点复核供应商账户备案、印章与授权变更。",
                    )
                )

    return TransactionCluesSnapshot(
        company=company,
        as_of=as_of,
        approval_threshold_cny=Money.of(approval_threshold_cny),
        sku_baselines=tuple(sku_baselines),
        findings=tuple(findings),
        high_count=sum(1 for f in findings if f.severity == "high"),
        warn_count=sum(1 for f in findings if f.severity == "warn"),
        info_count=sum(1 for f in findings if f.severity == "info"),
    )


__all__ = ["detect_price_and_tx_clues"]
