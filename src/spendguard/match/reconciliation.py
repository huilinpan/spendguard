"""确定性银行流水—未结项候选匹配引擎（SG-09 · V2.1）。

硬约束：
1. 仅使用 Decimal / Money 进行金额匹配与组合求和，绝不引入 float。
2. 仅处理具备稳定流水号且 status='imported' 的银行流水（pending_identity 绝不参与自动匹配）。
3. 所有候选 auto_post_allowed=False，导入或查询绝不自动入账。
4. 同额异主（金额相同但交易对方不一致）、同额多候选（一对多同额或两笔流水竞争同一未结项）、
   多组等效 1:N / N:1 组合均显式标记 ambiguity_flag=True 与清晰中文解释，绝不自动选第一条。
"""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
import hashlib
from itertools import combinations
import json
from typing import Mapping

from ..contracts.documents import normalize_party_name
from ..contracts.money import Money, q2
from ..contracts.reconciliation import (
    BankEntry,
    BankEntryBook,
    MatchCandidate,
    MatchConfidence,
    MatchKind,
    MatchLeg,
    OpenItem,
    OpenItemBook,
    ReconciliationDecisionBook,
)

MAX_COMBO_SIZE = 4
MAX_COMBO_POOL = 16


def _compatible_direction(bank_dir: str, item_dir: str) -> bool:
    return (bank_dir == "outflow" and item_dir == "payable") or (
        bank_dir == "inflow" and item_dir == "receivable"
    )


def _norm(name: str) -> str:
    return normalize_party_name(name)


def _memo_hits(bank: BankEntry, item: OpenItem) -> tuple[str, ...]:
    memo = bank.memo.casefold()
    if not memo:
        return ()
    hits: list[str] = []
    if item.source_ref and item.source_ref.casefold() in memo:
        hits.append(item.source_ref)
    if item.contract_no and item.contract_no.casefold() in memo and item.contract_no not in hits:
        hits.append(item.contract_no)
    return tuple(hits)


def _date_gap(bank: BankEntry, item: OpenItem) -> int:
    return min(abs((bank.booked_on - item.due_on).days), abs((bank.booked_on - item.issued_on).days))


def _within_window(bank: BankEntry, item: OpenItem, window_days: int) -> bool:
    if _memo_hits(bank, item):
        return True
    return _date_gap(bank, item) <= window_days


def _candidate_id(kind: MatchKind, bank_ids: tuple[str, ...], item_ids: tuple[str, ...], legs: tuple[MatchLeg, ...]) -> str:
    payload = {
        "kind": kind,
        "banks": list(bank_ids),
        "items": list(item_ids),
        "legs": [[l.bank_entry_id, l.open_item_id, str(l.suggested_amount.amount)] for l in legs],
    }
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]
    return f"MC-{digest}"


def _subset_sums(pool: list[tuple[str, Decimal]], target: Decimal) -> list[tuple[int, ...]]:
    """确定性有限集合求精确和（组合数 2..MAX_COMBO_SIZE）。"""
    matches: list[tuple[int, ...]] = []
    n = min(len(pool), MAX_COMBO_POOL)
    for size in range(2, min(MAX_COMBO_SIZE, n) + 1):
        for idxs in combinations(range(n), size):
            total = q2(sum((pool[i][1] for i in idxs), Decimal("0.00")))
            if total == target:
                matches.append(idxs)
    return matches


def build_match_candidates(
    open_book: OpenItemBook,
    bank_book: BankEntryBook,
    *,
    decisions: ReconciliationDecisionBook | None = None,
    bank_remaining: Mapping[str, Decimal] | None = None,
    item_remaining: Mapping[str, Decimal] | None = None,
    window_days: int = 30,
) -> tuple[MatchCandidate, ...]:
    """根据当前未结项和银行流水生成确定性对账候选，并叠加已有人工决定状态。"""
    matchable_banks = sorted(
        bank_book.matchable_entries(),
        key=lambda e: (e.booked_on, e.account_label, e.bank_txn_id or "", e.entry_id),
    )
    items = sorted(
        open_book.items,
        key=lambda i: (i.due_on, i.source_type, i.source_ref, i.item_id),
    )

    def _b_amt(b: BankEntry) -> Decimal:
        if bank_remaining is not None and b.entry_id in bank_remaining:
            return q2(bank_remaining[b.entry_id])
        return b.amount.amount

    def _i_amt(i: OpenItem) -> Decimal:
        if item_remaining is not None and i.item_id in item_remaining:
            return q2(item_remaining[i.item_id])
        return i.original_amount.amount

    dec_by_id = decisions.by_candidate() if decisions else {}

    # 1) 1:1 同金额扫描（含 exact_1to1 与同额异主/同额多候选）
    one_to_one_raw: list[dict] = []
    bank_has_exact_or_combo: set[str] = set()

    for b in matchable_banks:
        b_amt = _b_amt(b)
        if b_amt <= 0:
            continue
        eligible = [
            i for i in items
            if _i_amt(i) == b_amt
            and i.original_amount.currency == b.amount.currency
            and _compatible_direction(b.direction, i.direction)
            and _within_window(b, i, window_days)
        ]
        if not eligible:
            continue

        b_party = _norm(b.counterparty)
        same_party = [i for i in eligible if _norm(i.counterparty) == b_party]
        diff_party = [i for i in eligible if _norm(i.counterparty) != b_party]

        if same_party:
            # 存在同方同额候选
            ref_hits_map = {i.item_id: _memo_hits(b, i) for i in same_party}
            unique_ref_ids = [iid for iid, hits in ref_hits_map.items() if hits]
            multi_same_party = len(same_party) > 1
            for i in same_party:
                hits = ref_hits_map[i.item_id]
                gap = _date_gap(b, i)
                score = 40 + 35 + (20 if hits else 0) + (5 if gap <= 3 else (2 if gap <= 14 else 0))
                reasons = [
                    f"金额一致（¥{b_amt:.2f}）",
                    f"交易对方一致（{i.counterparty}）",
                ]
                if hits:
                    reasons.append(f"附言命中单据号：{', '.join(hits)}")
                reasons.append(f"交易日 {b.booked_on.isoformat()} 与到期日 {i.due_on.isoformat()} 相差 {abs((b.booked_on - i.due_on).days)} 天")
                if diff_party:
                    reasons.append(f"提示：另有 {len(diff_party)} 笔其他主体的同金额未结项，已按对方一致优先区分")

                # 多笔同方同额且无法由附言唯一确定 → 同额多候选歧义，绝不自动选第一条
                if multi_same_party and not (len(unique_ref_ids) == 1 and i.item_id == unique_ref_ids[0]):
                    kind: MatchKind = "same_amount_ambiguous"
                    confidence: MatchConfidence = "ambiguous"
                    amb = True
                    amb_reason = f"同额多候选：同一交易对方「{i.counterparty}」存在 {len(same_party)} 笔金额均为 ¥{b_amt:.2f} 的未结项，禁止自动选第一条"
                    reasons.append(amb_reason)
                elif multi_same_party:
                    # 虽有附言命中其中一条，但仍有同方同额竞争项，仍需人工复核确认
                    kind = "exact_1to1"
                    confidence = "medium"
                    amb = False
                    amb_reason = ""
                    reasons.append(f"同对方另有 {len(same_party) - 1} 笔同金额未结项，虽附言命中单号仍需人工确认")
                else:
                    kind = "exact_1to1"
                    confidence = "high"
                    amb = False
                    amb_reason = ""

                bank_has_exact_or_combo.add(b.entry_id)
                one_to_one_raw.append({
                    "bank": b, "item": i, "amount": b_amt, "kind": kind,
                    "score": min(100, score), "confidence": confidence,
                    "amb": amb, "amb_reason": amb_reason, "reasons": reasons,
                })
        else:
            # 没有任何同方匹配，但存在同金额不同交易对方 → 同额异主，全部列为歧义候选
            for i in diff_party:
                hits = _memo_hits(b, i)
                gap = _date_gap(b, i)
                score = 40 + (15 if hits else 0) + (5 if gap <= 3 else 0)
                amb_reason = (
                    f"同额异主：银行流水对方「{b.counterparty}」与未结项对方「{i.counterparty}」不一致"
                    + (f"（且共存在 {len(diff_party)} 笔同额未结项）" if len(diff_party) > 1 else "")
                    + "，禁止自动入账，须人工核实是否代付或错配"
                )
                reasons = [
                    f"金额一致（¥{b_amt:.2f}）",
                    amb_reason,
                ]
                if hits:
                    reasons.append(f"附言提及单据号：{', '.join(hits)}（仍需核实异主原因）")
                one_to_one_raw.append({
                    "bank": b, "item": i, "amount": b_amt, "kind": "same_amount_ambiguous",
                    "score": min(65, score), "confidence": "ambiguous",
                    "amb": True, "amb_reason": amb_reason, "reasons": reasons,
                })

    # 二次扫描：若同一未结项被多笔同额银行流水竞争，全部升级为同额歧义，防止静默选第一条流水
    by_item_1to1: dict[str, list[dict]] = defaultdict(list)
    for row in one_to_one_raw:
        by_item_1to1[row["item"].item_id].append(row)
    for iid, rows in by_item_1to1.items():
        if len(rows) > 1:
            # 若仅有唯一一条附言精确命中单号，其余仍标歧义；若无唯一命中则全部标歧义
            unique_ref = [r for r in rows if _memo_hits(r["bank"], r["item"])]
            if len(unique_ref) != 1:
                for r in rows:
                    r["kind"] = "same_amount_ambiguous"
                    r["confidence"] = "ambiguous"
                    r["amb"] = True
                    msg = f"多笔同额流水竞争：存在 {len(rows)} 笔金额均为 ¥{r['amount']:.2f} 的银行流水指向未结项 {r['item'].source_ref}，禁止自动选第一条"
                    r["amb_reason"] = (r["amb_reason"] + "；" + msg).strip("；")
                    if msg not in r["reasons"]:
                        r["reasons"].append(msg)

    candidates: list[MatchCandidate] = []
    seen_cids: set[str] = set()

    def _add_candidate(
        *,
        kind: MatchKind,
        direction: str,
        bank_ids: tuple[str, ...],
        item_ids: tuple[str, ...],
        legs: tuple[MatchLeg, ...],
        total_bank: Money,
        total_item: Money,
        score: int,
        confidence: MatchConfidence,
        ambiguity_flag: bool,
        ambiguity_reason: str,
        reasons: list[str],
    ) -> None:
        cid = _candidate_id(kind, bank_ids, item_ids, legs)
        if cid in seen_cids:
            return
        seen_cids.add(cid)
        dec = dec_by_id.get(cid)
        status = "confirmed" if (dec and dec.action == "confirm") else ("rejected" if (dec and dec.action == "reject") else "pending")
        candidates.append(
            MatchCandidate(
                candidate_id=cid,
                kind=kind,
                direction=direction,  # type: ignore[arg-type]
                bank_entry_ids=bank_ids,
                open_item_ids=item_ids,
                legs=legs,
                total_bank_amount=total_bank,
                total_item_amount=total_item,
                score=score,
                confidence="ambiguous" if ambiguity_flag else confidence,
                auto_post_allowed=False,
                ambiguity_flag=ambiguity_flag,
                ambiguity_reason=ambiguity_reason,
                reasons=tuple(reasons),
                status=status,  # type: ignore[arg-type]
                decision_by=dec.reviewer if dec else None,
                decision_ref=dec.reference if dec else None,
                decision_note=dec.note if dec else "",
                decided_on=dec.decided_on if dec else None,
            )
        )

    for r in one_to_one_raw:
        b: BankEntry = r["bank"]
        i: OpenItem = r["item"]
        amt = Money(amount=r["amount"], currency=b.amount.currency)
        leg = MatchLeg(bank_entry_id=b.entry_id, open_item_id=i.item_id, suggested_amount=amt)
        _add_candidate(
            kind=r["kind"],
            direction=b.direction,
            bank_ids=(b.entry_id,),
            item_ids=(i.item_id,),
            legs=(leg,),
            total_bank=amt,
            total_item=amt,
            score=r["score"],
            confidence=r["confidence"],
            ambiguity_flag=r["amb"],
            ambiguity_reason=r["amb_reason"],
            reasons=r["reasons"],
        )

    # 2) 1:N 拆分候选（单笔银行流水 = 同方 2..4 笔未结项精确之和）
    for b in matchable_banks:
        b_amt = _b_amt(b)
        if b_amt <= 0:
            continue
        b_party = _norm(b.counterparty)
        smaller_items = [
            i for i in items
            if Decimal("0.00") < _i_amt(i) < b_amt
            and i.original_amount.currency == b.amount.currency
            and _compatible_direction(b.direction, i.direction)
            and _norm(i.counterparty) == b_party
            and _within_window(b, i, window_days)
        ]
        if len(smaller_items) < 2:
            continue
        pool = [(i.item_id, _i_amt(i)) for i in smaller_items]
        subsets = _subset_sums(pool, b_amt)
        if not subsets:
            continue
        bank_has_exact_or_combo.add(b.entry_id)
        multi = len(subsets) > 1
        for idxs in subsets:
            picked = [smaller_items[k] for k in idxs]
            legs = tuple(
                MatchLeg(
                    bank_entry_id=b.entry_id,
                    open_item_id=i.item_id,
                    suggested_amount=Money(amount=_i_amt(i), currency=b.amount.currency),
                )
                for i in picked
            )
            parts = " + ".join(f"{i.source_ref} ¥{_i_amt(i):.2f}" for i in picked)
            ref_hits = [h for i in picked for h in _memo_hits(b, i)]
            reasons = [
                f"一对多拆分（1:{len(picked)}）：单笔银行流水 {b.bank_txn_id}（¥{b_amt:.2f}）恰好等于 {len(picked)} 笔同方未结项之和（{parts}）",
                f"交易对方一致（{b.counterparty}）",
            ]
            if ref_hits:
                reasons.append(f"附言命中单据号：{', '.join(dict.fromkeys(ref_hits))}")
            amb_reason = ""
            if multi:
                amb_reason = f"存在 {len(subsets)} 种不同的 1:N 拆分组合合计均为 ¥{b_amt:.2f}，禁止自动选第一种，须人工核实拆分明细"
                reasons.append(amb_reason)
            score = 72 + (15 if ref_hits else 0) - (15 if multi else 0)
            _add_candidate(
                kind="split_1toN",
                direction=b.direction,
                bank_ids=(b.entry_id,),
                item_ids=tuple(i.item_id for i in picked),
                legs=legs,
                total_bank=Money(amount=b_amt, currency=b.amount.currency),
                total_item=Money(amount=b_amt, currency=b.amount.currency),
                score=max(40, min(95, score)),
                confidence="ambiguous" if multi else ("high" if ref_hits else "medium"),
                ambiguity_flag=multi,
                ambiguity_reason=amb_reason,
                reasons=reasons,
            )

    # 3) N:1 合并候选（同方 2..4 笔银行流水之和 = 1 笔未结项）
    for i in items:
        i_amt = _i_amt(i)
        if i_amt <= 0:
            continue
        i_party = _norm(i.counterparty)
        smaller_banks = [
            b for b in matchable_banks
            if Decimal("0.00") < _b_amt(b) < i_amt
            and b.amount.currency == i.original_amount.currency
            and _compatible_direction(b.direction, i.direction)
            and _norm(b.counterparty) == i_party
            and _within_window(b, i, window_days)
        ]
        if len(smaller_banks) < 2:
            continue
        pool = [(b.entry_id, _b_amt(b)) for b in smaller_banks]
        subsets = _subset_sums(pool, i_amt)
        if not subsets:
            continue
        multi = len(subsets) > 1
        for idxs in subsets:
            picked = [smaller_banks[k] for k in idxs]
            for b in picked:
                bank_has_exact_or_combo.add(b.entry_id)
            legs = tuple(
                MatchLeg(
                    bank_entry_id=b.entry_id,
                    open_item_id=i.item_id,
                    suggested_amount=Money(amount=_b_amt(b), currency=i.original_amount.currency),
                )
                for b in picked
            )
            parts = " + ".join(f"{b.bank_txn_id} ¥{_b_amt(b):.2f}" for b in picked)
            ref_hits = [h for b in picked for h in _memo_hits(b, i)]
            reasons = [
                f"多对一合并（{len(picked)}:1）：{len(picked)} 笔银行流水之和（{parts}）恰好等于未结项 {i.source_ref}（¥{i_amt:.2f}）",
                f"交易对方一致（{i.counterparty}）",
            ]
            if ref_hits:
                reasons.append(f"附言命中单据号：{', '.join(dict.fromkeys(ref_hits))}")
            amb_reason = ""
            if multi:
                amb_reason = f"存在 {len(subsets)} 种不同的 N:1 流水合并组合合计均为 ¥{i_amt:.2f}，禁止自动选第一种，须人工核实"
                reasons.append(amb_reason)
            score = 72 + (15 if ref_hits else 0) - (15 if multi else 0)
            _add_candidate(
                kind="combine_Nto1",
                direction=picked[0].direction,
                bank_ids=tuple(b.entry_id for b in picked),
                item_ids=(i.item_id,),
                legs=legs,
                total_bank=Money(amount=i_amt, currency=i.original_amount.currency),
                total_item=Money(amount=i_amt, currency=i.original_amount.currency),
                score=max(40, min(95, score)),
                confidence="ambiguous" if multi else ("high" if ref_hits else "medium"),
                ambiguity_flag=multi,
                ambiguity_reason=amb_reason,
                reasons=reasons,
            )

    # 4) 部分核销单笔候选（当银行流水尚无 1:1 或精确组合匹配，且小于同方未结项时提示人工部分核销）
    for b in matchable_banks:
        if b.entry_id in bank_has_exact_or_combo:
            continue
        b_amt = _b_amt(b)
        if b_amt <= 0:
            continue
        b_party = _norm(b.counterparty)
        larger_items = [
            i for i in items
            if _i_amt(i) > b_amt
            and i.original_amount.currency == b.amount.currency
            and _compatible_direction(b.direction, i.direction)
            and _norm(i.counterparty) == b_party
            and _within_window(b, i, window_days)
        ]
        if not larger_items:
            continue
        ref_map = {i.item_id: _memo_hits(b, i) for i in larger_items}
        unique_ref = [iid for iid, hits in ref_map.items() if hits]
        multi = len(larger_items) > 1
        for i in larger_items:
            hits = ref_map[i.item_id]
            amb = multi and not (len(unique_ref) == 1 and i.item_id == unique_ref[0])
            amb_reason = (
                f"部分核销歧义：流水 ¥{b_amt:.2f} 小于对方「{i.counterparty}」的 {len(larger_items)} 笔未结项，须人工指定核销对象与金额"
                if amb else ""
            )
            reasons = [
                f"部分核销候选：银行流水 {b.bank_txn_id}（¥{b_amt:.2f}）小于未结项 {i.source_ref}（¥{_i_amt(i):.2f}），建议部分冲抵 ¥{b_amt:.2f}",
                f"交易对方一致（{i.counterparty}）",
            ]
            if hits:
                reasons.append(f"附言命中单据号：{', '.join(hits)}")
            if amb_reason:
                reasons.append(amb_reason)
            _add_candidate(
                kind="partial_candidate",
                direction=b.direction,
                bank_ids=(b.entry_id,),
                item_ids=(i.item_id,),
                legs=(MatchLeg(
                    bank_entry_id=b.entry_id,
                    open_item_id=i.item_id,
                    suggested_amount=Money(amount=b_amt, currency=b.amount.currency),
                ),),
                total_bank=Money(amount=b_amt, currency=b.amount.currency),
                total_item=Money(amount=_i_amt(i), currency=i.original_amount.currency),
                score=65 if hits else (45 if amb else 55),
                confidence="ambiguous" if amb else "medium",
                ambiguity_flag=amb,
                ambiguity_reason=amb_reason,
                reasons=reasons,
            )

    candidates.sort(key=lambda c: (-c.score, c.kind, c.candidate_id))
    return tuple(candidates)


__all__ = ["MAX_COMBO_POOL", "MAX_COMBO_SIZE", "build_match_candidates"]
