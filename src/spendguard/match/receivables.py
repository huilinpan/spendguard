"""应收账龄分桶、争议/回款承诺汇总与本地催收草稿生成（SG-11 · V2.2）。

硬约束：
1. 所有金额计算严格使用 Decimal / Money。
2. 真实应收余额仅由 OpenItem 原金额减去 AllocationBook 已确认核销净额推导。
3. 回款承诺（PaymentPromise）只作为跟踪信息与后续资金情景输入，绝不冲减真实应收余额。
4. 本地催收草稿（CollectionDraft）仅组装文本，绝不执行发信或外部网络调用。
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date
from decimal import Decimal

from ..contracts.documents import normalize_party_name
from ..contracts.money import Money, q2
from ..contracts.money import require_cny
from ..contracts.reconciliation import AllocationBook, OpenItemBook
from ..contracts.receivables import (
    AgingBucket,
    AgingBucketSummary,
    AgingInvoiceRow,
    CollectionDraft,
    CustomerAgingSummary,
    ReceivablesAgingSnapshot,
    ReceivablesBook,
)

BUCKET_ORDER: tuple[tuple[AgingBucket, str], ...] = (
    ("current", "未逾期"),
    ("1_30", "逾期 1–30 天"),
    ("31_60", "逾期 31–60 天"),
    ("61_90", "逾期 61–90 天"),
    ("over_90", "逾期 90 天以上"),
)


def classify_aging_bucket(overdue_days: int) -> AgingBucket:
    if overdue_days <= 0:
        return "current"
    if overdue_days <= 30:
        return "1_30"
    if overdue_days <= 60:
        return "31_60"
    if overdue_days <= 90:
        return "61_90"
    return "over_90"


def build_receivables_aging(
    open_book: OpenItemBook,
    alloc_book: AllocationBook,
    ar_book: ReceivablesBook,
    *,
    as_of: date,
) -> ReceivablesAgingSnapshot:
    """按截止日 as_of 计算全企业应收账龄、争议金额与回款承诺（承诺绝不冲减真实应收）。"""
    open_book = open_book.through(as_of)
    alloc_book = alloc_book.through(as_of)
    ar_book = ar_book.through(as_of)
    ar_items = sorted(
        (i for i in open_book.items if i.direction == "receivable"),
        key=lambda i: (i.due_on, i.source_ref, i.item_id),
    )
    open_disputes = ar_book.open_disputes()
    active_promises = ar_book.active_promises()

    disputes_by_item: dict[str, list] = defaultdict(list)
    for d in open_disputes:
        disputes_by_item[d.open_item_id].append(d)

    promises_by_item: dict[str, list] = defaultdict(list)
    for p in active_promises:
        for iid in p.open_item_ids:
            promises_by_item[iid].append(p)

    drafts_by_norm_cp: dict[str, int] = defaultdict(int)
    for dr in ar_book.drafts:
        drafts_by_norm_cp[normalize_party_name(dr.counterparty)] += 1

    invoice_rows: list[AgingInvoiceRow] = []
    bucket_rem: dict[AgingBucket, Decimal] = {k: Decimal("0.00") for k, _ in BUCKET_ORDER}
    bucket_disp: dict[AgingBucket, Decimal] = {k: Decimal("0.00") for k, _ in BUCKET_ORDER}
    bucket_cnt: dict[AgingBucket, int] = {k: 0 for k, _ in BUCKET_ORDER}

    cust_rows: dict[str, list[AgingInvoiceRow]] = defaultdict(list)
    cust_display: dict[str, str] = {}

    for item in ar_items:
        require_cny(item.original_amount.currency)
        allocated = alloc_book.item_allocated(item.item_id)
        remaining = q2(item.original_amount.amount - allocated)
        settled = remaining == Decimal("0.00")
        overdue_days = max(0, (as_of - item.due_on).days) if not settled else 0
        bucket = classify_aging_bucket(overdue_days)

        item_disputes = disputes_by_item.get(item.item_id, [])
        raw_disputed = q2(sum((d.disputed_amount.amount for d in item_disputes), Decimal("0.00")))
        disputed = min(remaining, raw_disputed)

        item_promises = promises_by_item.get(item.item_id, [])
        # 单张发票仅展示关联承诺的最新预计日期与是否违约；承诺总额按承诺记录去重汇总避免多票重复累加
        expected_on = min((p.expected_on for p in item_promises), default=None)
        broken = bool(not settled and expected_on is not None and expected_on < as_of)
        # 若承诺单票绑定则记该承诺额，若多票合并承诺则按原比例/剩余上限标示单票承诺参考
        item_promised = Decimal("0.00")
        for p in item_promises:
            if len(p.open_item_ids) == 1:
                item_promised = q2(item_promised + p.promised_amount.amount)
            else:
                item_promised = q2(item_promised + min(remaining, p.promised_amount.amount))
        item_promised = min(remaining, item_promised)

        row = AgingInvoiceRow(
            item_id=item.item_id,
            source_ref=item.source_ref,
            contract_no=item.contract_no,
            counterparty=item.counterparty,
            issued_on=item.issued_on,
            due_on=item.due_on,
            original_amount=item.original_amount,
            allocated_amount=Money(amount=allocated, currency=item.original_amount.currency),
            remaining_amount=Money(amount=remaining, currency=item.original_amount.currency),
            overdue_days=overdue_days,
            bucket=bucket,
            settled=settled,
            disputed_amount=Money(amount=disputed, currency=item.original_amount.currency),
            open_dispute_ids=tuple(d.dispute_id for d in item_disputes),
            promised_amount=Money(amount=item_promised, currency=item.original_amount.currency),
            expected_promise_on=expected_on,
            broken_promise=broken,
        )
        invoice_rows.append(row)
        norm_cp = normalize_party_name(item.counterparty)
        cust_display.setdefault(norm_cp, item.counterparty)
        cust_rows[norm_cp].append(row)

        if not settled:
            bucket_cnt[bucket] += 1
            bucket_rem[bucket] = q2(bucket_rem[bucket] + remaining)
            bucket_disp[bucket] = q2(bucket_disp[bucket] + disputed)

    # 按客户去重计算有效承诺总额（单条跨两张发票的承诺只计一次，绝不重复叠加）
    promises_by_norm_cp: dict[str, list] = defaultdict(list)
    for p in active_promises:
        promises_by_norm_cp[normalize_party_name(p.counterparty)].append(p)

    open_disputes_by_norm_cp: dict[str, int] = defaultdict(int)
    for d in open_disputes:
        open_disputes_by_norm_cp[normalize_party_name(d.counterparty)] += 1

    customers: list[CustomerAgingSummary] = []
    for norm_cp in sorted(cust_rows):
        rows = cust_rows[norm_cp]
        orig_t = q2(sum((r.original_amount.amount for r in rows), Decimal("0.00")))
        alloc_t = q2(sum((r.allocated_amount.amount for r in rows), Decimal("0.00")))
        rem_t = q2(sum((r.remaining_amount.amount for r in rows), Decimal("0.00")))
        overdue_t = q2(sum((r.remaining_amount.amount for r in rows if r.overdue_days > 0), Decimal("0.00")))
        disp_t = q2(sum((r.disputed_amount.amount for r in rows), Decimal("0.00")))
        cp_promises = promises_by_norm_cp.get(norm_cp, [])
        prom_t = q2(sum((p.promised_amount.amount for p in cp_promises), Decimal("0.00")))
        next_exp = min((p.expected_on for p in cp_promises), default=None)
        has_broken = any(r.broken_promise for r in rows) or bool(rem_t > 0 and next_exp is not None and next_exp < as_of)
        customers.append(
            CustomerAgingSummary(
                counterparty=cust_display[norm_cp],
                invoice_count=len(rows),
                original_total=Money.of(orig_t),
                allocated_total=Money.of(alloc_t),
                remaining_total=Money.of(rem_t),
                overdue_total=Money.of(overdue_t),
                disputed_total=Money.of(disp_t),
                promised_total=Money.of(prom_t),
                next_expected_on=next_exp,
                has_broken_promise=has_broken,
                open_dispute_count=open_disputes_by_norm_cp.get(norm_cp, 0),
                draft_count=drafts_by_norm_cp.get(norm_cp, 0),
            )
        )

    buckets = tuple(
        AgingBucketSummary(
            bucket=b_key,
            label=b_label,
            count=bucket_cnt[b_key],
            remaining_amount=Money.of(bucket_rem[b_key]),
            disputed_amount=Money.of(bucket_disp[b_key]),
        )
        for b_key, b_label in BUCKET_ORDER
    )

    total_orig = q2(sum((r.original_amount.amount for r in invoice_rows), Decimal("0.00")))
    total_alloc = q2(sum((r.allocated_amount.amount for r in invoice_rows), Decimal("0.00")))
    total_rem = q2(sum((r.remaining_amount.amount for r in invoice_rows), Decimal("0.00")))
    total_overdue = q2(sum((r.remaining_amount.amount for r in invoice_rows if r.overdue_days > 0), Decimal("0.00")))
    total_disp = q2(sum((r.disputed_amount.amount for r in invoice_rows), Decimal("0.00")))
    total_prom = q2(sum((p.promised_amount.amount for p in active_promises), Decimal("0.00")))

    notes = (
        "客户回款承诺仅用于回款跟进与资金情景分析，绝不冲减真实应收余额；真实应收仅随已确认银行流水核销减少。",
        "所有催收跟进草稿仅保存在企业本地台账（sent=false），绝不自动发送邮件或外部消息。",
    )
    return ReceivablesAgingSnapshot(
        as_of=as_of,
        receivables_version=ar_book.version,
        allocation_version=alloc_book.version,
        total_original=Money.of(total_orig),
        total_allocated=Money.of(total_alloc),
        total_remaining=Money.of(total_rem),
        total_overdue=Money.of(total_overdue),
        total_disputed=Money.of(total_disp),
        total_promised=Money.of(total_prom),
        promises_reduce_real_ar=False,
        buckets=buckets,
        customers=tuple(customers),
        invoices=tuple(invoice_rows),
        notes=notes,
    )


def compose_local_collection_draft(
    snapshot: ReceivablesAgingSnapshot,
    counterparty: str,
    *,
    author: str,
    custom_body: str | None = None,
    note: str = "",
) -> CollectionDraft:
    """根据客户当前未结应收发票、账龄与争议生成本地跟进草稿（恒不发送）。"""
    norm_cp = normalize_party_name(counterparty)
    unpaid = [r for r in snapshot.invoices if normalize_party_name(r.counterparty) == norm_cp and not r.settled]
    if not unpaid:
        raise ValueError(f"客户「{counterparty}」当前没有未结应收发票，无需生成催收草稿")
    display_name = unpaid[0].counterparty
    total_rem = q2(sum((r.remaining_amount.amount for r in unpaid), Decimal("0.00")))
    parts = [
        f"{r.source_ref}（未结 ¥{r.remaining_amount.amount:,.2f}，到期日 {r.due_on.isoformat()}"
        + (f"，已逾期 {r.overdue_days} 天" if r.overdue_days > 0 else "，未逾期")
        + (f"，含争议 ¥{r.disputed_amount.amount:,.2f}" if r.disputed_amount.amount > 0 else "")
        + "）"
        for r in unpaid
    ]
    subject = f"【对账与回款确认·本地草稿】{display_name}（截至 {snapshot.as_of.isoformat()} 未结 ¥{total_rem:,.2f}）"
    default_body = (
        f"您好，{display_name}：\n"
        f"截至 {snapshot.as_of.isoformat()}，贵司尚有以下 {len(unpaid)} 笔应收发票未结清，合计 ¥{total_rem:,.2f}：\n"
        + "\n".join(f"- {p}" for p in parts)
        + "\n请协助核对上述单据结算进度并告知预计到账日期；如已安排汇款，烦请提供银行回单编号以便核销。"
        + "若存在验收、退货或金额差异，也请及时反馈相关凭证。谢谢！\n"
        + "（本内容为 SpendGuard 本地跟进草稿，尚未通过任何外部通道发送。）"
    )
    return CollectionDraft(
        counterparty=display_name,
        as_of=snapshot.as_of,
        open_item_ids=tuple(r.item_id for r in unpaid),
        total_remaining=Money.of(total_rem),
        subject=subject,
        body=(custom_body or "").strip() or default_body,
        delivery_mode="local_draft_only",
        sent=False,
        author=author,
        created_on=snapshot.as_of,
        note=note,
    )


def build_customer_statements(
    open_book: OpenItemBook,
    alloc_book: AllocationBook,
    ar_book: ReceivablesBook,
    bank_book=None,
    *,
    start: date,
    as_of: date,
    counterparty: str | None = None,
) -> dict:
    """SG-59：按会计区间与截止日复算客户对账单、争议余额、销售来源链与承诺变更时间线。"""
    open_cut = open_book.through(as_of)
    alloc_cut = alloc_book.through(as_of)
    ar_cut = ar_book.through(as_of)
    banks = {b.entry_id: b for b in (bank_book.entries if bank_book else ())}
    by_alloc_id = alloc_cut.by_id()
    sources_by_item = {s.open_item_id: s for s in ar_cut.sales_sources}

    target_norm = normalize_party_name(counterparty) if counterparty else None
    ar_items = [
        i
        for i in sorted(open_cut.items, key=lambda x: (x.issued_on, x.due_on, x.source_ref))
        if i.direction == "receivable"
        and (target_norm is None or normalize_party_name(i.counterparty) == target_norm)
    ]

    events_by_item: dict[str, list[dict]] = defaultdict(list)
    for a in alloc_cut.allocations:
        orig = by_alloc_id.get(a.reverses_allocation_id, a)
        eff_day = max(a.decided_on, orig.decided_on)
        b_entry = banks.get(a.bank_entry_id)
        events_by_item[a.open_item_id].append(
            {
                "kind": a.kind,
                "date": eff_day,
                "amount": a.signed_amount,
                "abs_amount": a.amount.amount,
                "reference": a.reference,
                "allocation_id": a.allocation_id,
                "reverses": a.reverses_allocation_id,
                "bank_entry_id": a.bank_entry_id,
                "bank_txn_id": b_entry.bank_txn_id if b_entry else None,
            }
        )

    open_disputes = ar_cut.open_disputes()
    disputes_by_item: dict[str, Decimal] = defaultdict(lambda: Decimal("0.00"))
    for d in open_disputes:
        disputes_by_item[d.open_item_id] = q2(disputes_by_item[d.open_item_id] + d.disputed_amount.amount)

    superseded_promises = {p.supersedes_promise_id for p in ar_cut.promises if p.supersedes_promise_id}
    active_promise_ids = {p.promise_id for p in ar_cut.active_promises()}

    cust_totals: dict[str, dict] = {}
    items_out: list[dict] = []
    for item in ar_items:
        require_cny(item.original_amount.currency)
        norm_cp = normalize_party_name(item.counterparty)
        opening = item.original_amount.amount if item.issued_on < start else Decimal("0.00")
        additions = Decimal("0.00") if item.issued_on < start else item.original_amount.amount
        receipts = Decimal("0.00")
        reversed_receipts = Decimal("0.00")
        trail_out = []
        for ev in sorted(events_by_item.get(item.item_id, ()), key=lambda e: (e["date"], e["allocation_id"])):
            day = max(item.issued_on, ev["date"])
            if day < start:
                opening = q2(opening - ev["amount"])
            else:
                receipts = q2(receipts + ev["amount"])
                if ev["kind"] == "reverse":
                    reversed_receipts = q2(reversed_receipts + ev["abs_amount"])
            trail_out.append(
                {
                    "kind": ev["kind"],
                    "date": day.isoformat(),
                    "amount": format(ev["amount"], ".2f"),
                    "reference": ev["reference"],
                    "allocation_id": ev["allocation_id"],
                    "reverses": ev["reverses"],
                    "bank_entry_id": ev["bank_entry_id"],
                    "bank_txn_id": ev["bank_txn_id"],
                }
            )
        closing = q2(opening + additions - receipts)
        disputed = min(max(Decimal("0.00"), closing), disputes_by_item.get(item.item_id, Decimal("0.00")))
        src = sources_by_item.get(item.item_id)
        items_out.append(
            {
                "item_id": item.item_id,
                "counterparty": item.counterparty,
                "sales_contract_no": src.sales_contract_no if src else item.contract_no,
                "invoice_no": src.invoice_no if src else item.source_ref,
                "source_id": src.source_id if src else None,
                "issued_on": item.issued_on.isoformat(),
                "due_on": item.due_on.isoformat(),
                "original_amount": format(item.original_amount.amount, ".2f"),
                "opening": format(opening, ".2f"),
                "additions": format(additions, ".2f"),
                "receipts": format(receipts, ".2f"),
                "reversed_receipts": format(reversed_receipts, ".2f"),
                "closing": format(closing, ".2f"),
                "disputed_balance": format(disputed, ".2f"),
                "undisputed_balance": format(q2(closing - disputed), ".2f"),
                "events": trail_out,
            }
        )
        bucket = cust_totals.setdefault(
            norm_cp,
            {
                "counterparty": item.counterparty,
                "opening": Decimal("0.00"),
                "additions": Decimal("0.00"),
                "receipts": Decimal("0.00"),
                "reversed_receipts": Decimal("0.00"),
                "closing": Decimal("0.00"),
                "disputed_balance": Decimal("0.00"),
            },
        )
        bucket["opening"] = q2(bucket["opening"] + opening)
        bucket["additions"] = q2(bucket["additions"] + additions)
        bucket["receipts"] = q2(bucket["receipts"] + receipts)
        bucket["reversed_receipts"] = q2(bucket["reversed_receipts"] + reversed_receipts)
        bucket["closing"] = q2(bucket["closing"] + closing)
        bucket["disputed_balance"] = q2(bucket["disputed_balance"] + disputed)

    promise_timeline = [
        {
            "promise_id": p.promise_id,
            "counterparty": p.counterparty,
            "open_item_ids": list(p.open_item_ids),
            "promised_amount": format(p.promised_amount.amount, ".2f"),
            "recorded_on": p.recorded_on.isoformat(),
            "expected_on": p.expected_on.isoformat(),
            "status": p.status,
            "active": p.promise_id in active_promise_ids,
            "superseded": p.promise_id in superseded_promises,
            "supersedes_promise_id": p.supersedes_promise_id,
            "reference": p.reference,
            "note": p.note,
        }
        for p in sorted(ar_cut.promises, key=lambda x: (x.recorded_on, x.promise_id))
        if target_norm is None or normalize_party_name(p.counterparty) == target_norm
    ]

    statements = []
    for norm_cp in sorted(cust_totals):
        c = cust_totals[norm_cp]
        cp_promises = [p for p in ar_cut.active_promises() if normalize_party_name(p.counterparty) == norm_cp]
        prom_amt = q2(sum((p.promised_amount.amount for p in cp_promises), Decimal("0.00")))
        cp_timeline = [p for p in promise_timeline if normalize_party_name(p["counterparty"]) == norm_cp]
        cp_sources = [s.model_dump(mode="json") for s in ar_cut.sales_sources if normalize_party_name(s.counterparty) == norm_cp]
        cp_drafts = [d.model_dump(mode="json") for d in ar_cut.drafts if normalize_party_name(d.counterparty) == norm_cp]
        statements.append(
            {
                "counterparty": c["counterparty"],
                "opening": format(c["opening"], ".2f"),
                "additions": format(c["additions"], ".2f"),
                "receipts": format(c["receipts"], ".2f"),
                "reversed_receipts": format(c["reversed_receipts"], ".2f"),
                "closing": format(c["closing"], ".2f"),
                "disputed_balance": format(c["disputed_balance"], ".2f"),
                "undisputed_balance": format(q2(c["closing"] - c["disputed_balance"]), ".2f"),
                "promised_amount": format(prom_amt, ".2f"),
                "promises_reduce_real_ar": False,
                "sales_sources": cp_sources,
                "promise_timeline": cp_timeline,
                "local_drafts": cp_drafts,
            }
        )

    return {
        "start": start.isoformat(),
        "as_of": as_of.isoformat(),
        "receivables_version": ar_cut.version,
        "allocation_version": alloc_cut.version,
        "promises_reduce_real_ar": False,
        "statements": statements,
        "items": items_out,
        "promise_timeline": promise_timeline,
    }


__all__ = [
    "BUCKET_ORDER",
    "build_customer_statements",
    "build_receivables_aging",
    "classify_aging_bucket",
    "compose_local_collection_draft",
]
