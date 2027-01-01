"""G 批（SG-66 至 SG-69）：来源映射状态重放、总分与银行对账（禁净额抵消）及内部管理三表引擎。

硬约束：
1. 全部金额严格使用 Decimal / Money，禁止 float。
2. 对账纯只读，绝不修改任何业务或总账余额；相反方向差异绝不抵消，逐笔列出并定位至原单与凭证行。
3. 内部管理样表严格追溯至已过账凭证与来源事件；缺已确认期初或科目/现金流分类时显式标记不可计算；
   绝不标注为法定财务报表、审计结论或税务申报材料。
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date
from decimal import Decimal
import hashlib
import json
from typing import Any, Iterable

from ..contracts.accounting import (
    GLLedgerState,
    GLOpeningEvent,
    GLVoucherRecord,
)
from ..contracts.budgets import BudgetBook
from ..contracts.cashflow import CashflowBook
from ..contracts.gl_reporting import (
    GLAccountClassification,
    GLMappingEvent,
    GLMappingRule,
    GLPeriodLockEvent,
    GLReconDiscrepancy,
)
from ..contracts.money import Money, q2
from ..contracts.reconciliation import AllocationBook, BankEntryBook, OpenItemBook
from ..contracts.settlements import PaymentSettlementBook
from ..contracts.treasury import InternalTransferBook, TreasuryAccountBook
from .accounting import build_trial_balance
from .treasury import build_multi_account_balances

D0 = Decimal("0.00")

NON_STATUTORY_DISCLAIMER = (
    "本报表为 SpendGuard 独立合成账套生成的内部管理样表（synthetic_internal_only=true），"
    "保留原管理工作底稿，绝不作为法定财务报表、审计结论或税务申报材料。"
)


def replay_mapping_state(events: Iterable[GLMappingEvent]) -> dict[str, Any]:
    """重放来源映射规则、分类表、已映射经济事项与来源变更待复核标记。"""
    rule_version = 0
    rules: dict[str, GLMappingRule] = {}
    classifications: dict[str, GLAccountClassification] = {}
    # (economic_event_id, stage_group) -> list of mapping records
    by_event_stage: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    by_source_key: dict[str, list[dict[str, Any]]] = defaultdict(list)
    stale_vouchers: dict[str, dict[str, Any]] = {}

    for ev in sorted(events, key=lambda e: e.version):
        if ev.action == "save_rules":
            rule_version = ev.rule_version or ev.version
            rules = {r.source_kind: r for r in ev.rules}
            classifications = {c.account_code: c for c in ev.classifications}
        elif ev.action == "record_mapping" and ev.economic_event_id and ev.stage_group and ev.voucher_id:
            rec = {
                "version": ev.version,
                "economic_event_id": ev.economic_event_id,
                "source_kind": ev.source_kind,
                "stage_group": ev.stage_group,
                "source_event_key": ev.source_event_key,
                "source_version": ev.source_version,
                "voucher_id": ev.voucher_id,
                "rule_version": ev.rule_version,
                "reference": ev.reference,
            }
            by_event_stage[(ev.economic_event_id, ev.stage_group)].append(rec)
            if ev.source_event_key:
                by_source_key[ev.source_event_key].append(rec)
        elif ev.action == "mark_stale" and ev.voucher_id:
            stale_vouchers[ev.voucher_id] = {
                "voucher_id": ev.voucher_id,
                "source_event_key": ev.source_event_key,
                "new_source_version": ev.source_version,
                "reference": ev.reference,
                "note": ev.note,
                "version": ev.version,
            }
        elif ev.action == "clear_stale" and ev.voucher_id:
            stale_vouchers.pop(ev.voucher_id, None)

    # Posting requires the current mapping revision. Allow reviewers to withdraw
    # an obsolete approved draft before rebuilding it with the new rules.
    for records in by_source_key.values():
        for rec in records:
            if rec["rule_version"] != rule_version:
                stale_vouchers.setdefault(rec["voucher_id"], {
                    "voucher_id": rec["voucher_id"], "source_event_key": rec["source_event_key"],
                    "new_source_version": rec["source_version"], "version": rule_version,
                    "reference": rec["reference"], "note": f"映射规则已更新至 v{rule_version}，请重新制单",
                })
    return {
        "rule_version": rule_version,
        "rules": rules,
        "classifications": classifications,
        "by_event_stage": dict(by_event_stage),
        "by_source_key": dict(by_source_key),
        "stale_vouchers": stale_vouchers,
    }


def replay_period_lock_state(events: Iterable[GLPeriodLockEvent], period: str) -> dict[str, Any]:
    """重放指定会计期间的预检、送审、锁期版本、授权重开与归档管理报表历史。"""
    period_events = [e for e in sorted(events, key=lambda x: x.version) if e.period == period]
    stage = "open"
    locks: list[GLPeriodLockEvent] = []
    reopens: list[GLPeriodLockEvent] = []
    prechecks: list[GLPeriodLockEvent] = []
    reviews: list[GLPeriodLockEvent] = []
    archived_statements: list[GLPeriodLockEvent] = []

    for ev in period_events:
        if ev.action == "precheck":
            prechecks.append(ev)
            if stage == "open":
                stage = "prechecked"
        elif ev.action == "submit_close_review":
            reviews.append(ev)
            stage = "pending_review"
        elif ev.action == "lock":
            locks.append(ev)
            stage = "locked"
        elif ev.action == "reopen":
            reopens.append(ev)
            stage = "reopened"
        elif ev.action == "archive_statements":
            archived_statements.append(ev)

    return {
        "period": period,
        "stage": stage,
        "current_lock_version": locks[-1].lock_version if locks else 0,
        "last_lock": locks[-1] if locks else None,
        "last_review": reviews[-1] if reviews else None,
        "locks": locks,
        "reopens": reopens,
        "prechecks": prechecks,
        "reviews": reviews,
        "archived_statements": archived_statements,
    }


def build_gl_subledger_reconciliation(
    *,
    company: str,
    ledger: GLLedgerState,
    opening: GLOpeningEvent | None,
    vouchers: dict[str, GLVoucherRecord],
    mapping_state: dict[str, Any],
    period: str,
    as_of: date | None = None,
    open_book: OpenItemBook,
    bank_book: BankEntryBook,
    alloc_book: AllocationBook,
    account_book: TreasuryAccountBook,
    transfer_book: InternalTransferBook,
    cash_book: CashflowBook,
    budget_book: BudgetBook,
    settlement_book: PaymentSettlementBook,
    lock_state: dict[str, Any] | None = None,
    ar_account: str = "1122",
    ap_account: str = "2202",
    bank_account_prefix: str = "1002",
    expense_account_prefix: str = "6602",
) -> dict[str, Any]:
    """SG-67：总账、子账（应收/应付）、银行与预算执行跨口径只读对账（严禁抵消相反方向差异）。"""
    per = ledger.periods[period]
    cutoff = min(as_of, per.end_date) if as_of else per.end_date

    tb = build_trial_balance(ledger, opening, vouchers, period=period, as_of=cutoff)
    tb_by_code = {row["account_code"]: row for row in tb["accounts"]}

    def _gl_normal_ending(prefix: str, normal_side: str) -> Decimal:
        total = D0
        for code, row in tb_by_code.items():
            if code == prefix or code.startswith(prefix + "."):
                edr = Decimal(row["ending_debit"])
                ecr = Decimal(row["ending_credit"])
                total = q2(total + (edr - ecr if normal_side == "debit" else ecr - edr))
        return total

    gl_ar = _gl_normal_ending(ar_account, "debit")
    gl_ap = _gl_normal_ending(ap_account, "credit")
    gl_bank = _gl_normal_ending(bank_account_prefix, "debit")
    gl_expense_period = q2(
        sum(
            (
                Decimal(row["period_debit"]) - Decimal(row["period_credit"])
                for code, row in tb_by_code.items()
                if code == expense_account_prefix or code.startswith(expense_account_prefix + ".")
            ),
            D0,
        )
    )

    o_cut = open_book.through(cutoff)
    al_cut = alloc_book.through(cutoff)
    item_rem = al_cut.item_remaining_map(o_cut)
    bal_snap = build_multi_account_balances(
        company=company,
        as_of=cutoff,
        account_book=account_book,
        transfer_book=transfer_book,
        cash_book=cash_book,
        bank_book=bank_book,
    )

    sub_ar = q2(sum((item_rem.get(i.item_id, D0) for i in o_cut.items if i.direction == "receivable" and i.original_amount.currency == "CNY"), D0))
    sub_ap = q2(sum((item_rem.get(i.item_id, D0) for i in o_cut.items if i.direction == "payable" and i.original_amount.currency == "CNY"), D0))
    sub_bank = bal_snap.cny_only_total_balance

    discrepancies: list[GLReconDiscrepancy] = []

    # 1. 逐笔核对子账项（应收/应付）与总账已过账/未过账凭证，绝不把正负相反差异静默相抵！
    posted_vouchers_cut = [v for v in vouchers.values() if v.status == "posted" and v.voucher_date <= cutoff]
    draft_vouchers_cut = [v for v in vouchers.values() if v.status in ("draft", "reviewed") and v.voucher_date <= cutoff]
    # Bind each AR/AP line once. A free-text summary or a prefix is never a source.
    by_key = defaultdict(set)
    for it in o_cut.items:
        if it.original_amount.currency != "CNY":
            continue
        by_key[(it.direction, it.source_ref, it.counterparty)].add(it.item_id)
        if it.source_type == "invoice":
            key = f"accrual:{it.direction}_invoice:{it.source_ref}"
            by_key[(it.direction, key, it.counterparty)].add(it.item_id)
    by_id = {it.item_id: it for it in o_cut.items if it.original_amount.currency == "CNY"}
    for al in al_cut.allocations:
        if al.kind == "allocate" and al.allocation_id not in al_cut.reversed_ids():
            it = by_id.get(al.open_item_id)
            if it and it.direction == "receivable":
                key = f"settlement:receipt_allocation:{al.allocation_id}"
                by_key[(it.direction, key, it.counterparty)].add(it.item_id)
    payments = settlement_book.through(cutoff)
    for ev in payments.events:
        if ev.kind != "settle" or ev.settlement_id in payments.reversed_ids():
            continue
        for leg in ev.legs:
            it = by_id.get(leg.open_item_id)
            if it and it.direction == "payable":
                key = f"settlement:payment_settlement:{ev.settlement_id}"
                by_key[(it.direction, key, it.counterparty)].add(it.item_id)

    def index_lines(records, *, posted=False):
        hits = {}
        totals = {"receivable": D0, "payable": D0}
        for v in records:
            original = vouchers.get(v.reverses_voucher_id) if v.reverses_voucher_id else None
            key = original.source_event_key if original else v.source_event_key
            for ln in v.lines:
                code = ln.account_code
                if code == ar_account or code.startswith(ar_account + "."):
                    direction, delta = "receivable", q2(ln.debit - ln.credit)
                elif code == ap_account or code.startswith(ap_account + "."):
                    direction, delta = "payable", q2(ln.credit - ln.debit)
                else:
                    continue
                totals[direction] += delta
                ids = by_key.get((direction, key, ln.counterparty), set())
                if len(ids) == 1:
                    iid = next(iter(ids))
                    hits[iid] = (q2(hits.get(iid, (D0,))[0] + delta), v, ln.line_no)
                elif posted:
                    discrepancies.append(GLReconDiscrepancy(
                        discrepancy_id=f"GL-ORPHAN-{v.voucher_id}-{ln.line_no}",
                        domain=direction+"s", kind="unmapped_source", blocking=True,
                        source_ref=key, voucher_id=v.voucher_id, voucher_no=v.voucher_no,
                        line_no=ln.line_no, account_code=code, subledger_amount=Money.of(D0),
                        gl_amount=Money.of(delta), signed_diff=q2(-delta), owner_role="总账会计",
                        basis="总账分录缺少同方向同往来方的唯一子账来源，禁止以摘要推断归属",
                    ))
        return hits, totals

    posted_hits, posted_totals = index_lines(posted_vouchers_cut, posted=True)
    draft_hits, _ = index_lines(draft_vouchers_cut)
    later_hits, _ = index_lines(v for v in vouchers.values() if v.status == "posted" and v.voucher_date > cutoff)
    for direction, ending, prefix in (("receivable", gl_ar, ar_account), ("payable", gl_ap, ap_account)):
        residual = q2(ending - posted_totals[direction])
        if residual:
            discrepancies.append(GLReconDiscrepancy(
                discrepancy_id=f"GL-OPEN-{prefix}", domain=direction+"s", kind="unmapped_source",
                blocking=True, source_ref=f"OPEN-{prefix}", account_code=prefix,
                subledger_amount=Money.of(D0), gl_amount=Money.of(residual), signed_diff=q2(-residual),
                owner_role="总账会计", basis="期初往来余额缺少逐项来源分配，须独立核验",
            ))

    missing = (D0, None, None)
    for item in sorted(o_cut.items, key=lambda x: (x.direction, x.issued_on, x.source_ref)):
        if item.original_amount.currency != "CNY":
            continue
        rem = item_rem.get(item.item_id, D0)
        is_ar = item.direction == "receivable"
        prefix = ar_account if is_ar else ap_account
        domain: Any = "receivables" if is_ar else "payables"

        gl_amt, hit_v, hit_ln = posted_hits.get(item.item_id, missing)
        signed_diff = q2(rem - gl_amt)
        if signed_diff == D0:
            continue

        # 判别差异类别：未过账草稿 / 部分核销未同步 / 未映射 / 错配或金额差（如 0.01）
        draft_amt, draft_v, draft_ln = draft_hits.get(item.item_id, missing)
        allocated = al_cut.item_allocated(item.item_id)
        if hit_v is None and draft_v is not None and q2(rem - draft_amt) == D0:
            kind: Any = "unposted_draft"
            basis = f"单据 {item.source_ref} 已有凭证草稿 {draft_v.voucher_id}（状态 {draft_v.status}），尚未人工过账"
            v_id, v_no, ln_no = draft_v.voucher_id, draft_v.voucher_no, draft_ln
        elif hit_v is None:
            # 检查是否存在跨期时间差（该单据凭证落在 cutoff 之后）
            later_amt, later_v, later_ln = later_hits.get(item.item_id, missing)
            if later_v is not None and q2(rem - later_amt) == D0:
                kind = "timing_difference"
                basis = f"单据 {item.source_ref} 已于后续期间 {later_v.period}（{later_v.voucher_date}）过账 {later_v.voucher_no}，属跨期时间差"
                v_id, v_no, ln_no = later_v.voucher_id, later_v.voucher_no, later_ln
            else:
                kind = "unmapped_source"
                basis = f"子账单据 {item.source_ref}（余额 ¥{rem:.2f}）在合成总账中尚未映射生成凭证"
                v_id, v_no, ln_no = None, None, None
        elif allocated > D0 and q2(item.original_amount.amount - gl_amt) == D0:
            kind = "partial_allocation"
            basis = f"单据 {item.source_ref} 子账已部分核销 ¥{allocated:.2f}（余 ¥{rem:.2f}），总账仍为原额 ¥{gl_amt:.2f}"
            v_id, v_no, ln_no = hit_v.voucher_id, hit_v.voucher_no, hit_ln
        else:
            kind = "misattribution"
            basis = (
                f"单据 {item.source_ref} 子账余额 ¥{rem:.2f} 与总账凭证 {hit_v.voucher_no or hit_v.voucher_id} "
                f"第 {hit_ln} 行（¥{gl_amt:.2f}）存在差额 {signed_diff:+.2f}"
            )
            v_id, v_no, ln_no = hit_v.voucher_id, hit_v.voucher_no, hit_ln

        discrepancies.append(
            GLReconDiscrepancy(
                discrepancy_id=f"RECON-{domain.upper()}-{item.source_ref}",
                domain=domain,
                kind=kind,
                blocking=True,
                source_ref=item.source_ref,
                voucher_id=v_id,
                voucher_no=v_no,
                line_no=ln_no,
                account_code=prefix,
                subledger_amount=Money.of(rem),
                gl_amount=Money.of(gl_amt),
                signed_diff=signed_diff,
                owner_role="应收会计" if is_ar else "应付会计",
                basis=basis,
            )
        )

    # 2. 银行余额核对（含单边未达调拨作为时间差，其余银行差额单列）
    for entry_id in sorted(transfer_book.through(cutoff).active_bank_entry_ids()):
        paid = payments.settled_for_bank(entry_id)
        if paid > D0:
            discrepancies.append(GLReconDiscrepancy(
                discrepancy_id=f"GL-TRANSFER-{entry_id}", domain="bank", kind="misattribution",
                blocking=True, source_ref=entry_id, subledger_amount=Money.of(paid),
                gl_amount=Money.of(D0), signed_diff=paid, owner_role="出纳 / 总账会计",
                basis="付款结算和内部调拨共用银行流水，须冲销错误归属",
            ))

    for tr in bal_snap.in_transit_transfers:
        discrepancies.append(
            GLReconDiscrepancy(
                discrepancy_id=f"RECON-BANK-TRANSIT-{tr.transfer_id}",
                domain="bank",
                kind="timing_difference",
                blocking=True,
                source_ref=tr.transfer_id,
                account_code=bank_account_prefix,
                subledger_amount=Money.of(abs(tr.enterprise_net_effect)),
                gl_amount=Money.of(D0),
                signed_diff=tr.enterprise_net_effect,
                owner_role="出纳 / 资金复核",
                basis=f"内部调拨 {tr.transfer_id} 截至 {cutoff} 处于 {tr.effective_status_as_of}（跨期在途时间差）",
            )
        )

    bank_diff = q2(sub_bank - gl_bank)
    if bank_diff != D0:
        # 查找该期间是否有未过账银行草稿能解释
        unposted_bank_net = D0
        unposted_bank_v: GLVoucherRecord | None = None
        for v in draft_vouchers_cut:
            for ln in v.lines:
                if ln.account_code == bank_account_prefix or ln.account_code.startswith(bank_account_prefix + "."):
                    unposted_bank_net = q2(unposted_bank_net + ln.debit - ln.credit)
                    unposted_bank_v = v
        if unposted_bank_v is not None and q2(bank_diff - unposted_bank_net) == D0:
            b_kind: Any = "unposted_draft"
            b_basis = f"银行子账 ¥{sub_bank:.2f} 与总账 ¥{gl_bank:.2f} 差额 {bank_diff:+.2f} 对应未过账草稿 {unposted_bank_v.voucher_id}"
            bv_id, bv_no = unposted_bank_v.voucher_id, unposted_bank_v.voucher_no
        else:
            b_kind = "unmapped_source" if gl_bank == D0 else "misattribution"
            b_basis = f"人民币银行余额合计 ¥{sub_bank:.2f} 与总账科目 {bank_account_prefix} 余额 ¥{gl_bank:.2f} 存在差额 {bank_diff:+.2f}"
            bv_id, bv_no = None, None
        discrepancies.append(
            GLReconDiscrepancy(
                discrepancy_id=f"RECON-BANK-{period}",
                domain="bank",
                kind=b_kind,
                blocking=True,
                source_ref=f"BANK-{period}",
                voucher_id=bv_id,
                voucher_no=bv_no,
                account_code=bank_account_prefix,
                subledger_amount=Money.of(sub_bank),
                gl_amount=Money.of(gl_bank),
                signed_diff=bank_diff,
                owner_role="出纳 / 总账会计",
                basis=b_basis,
            )
        )

    # 3. 预算执行 vs 总账费用（严格区分各自口径：预占/承诺属预算口径允许差异，不阻断锁期）
    budget_balances = [b for b in budget_book.all_balances(as_of=cutoff) if b.budget.covers_day(cutoff)]
    # 选取不重叠单一层级（优先 department，其次 company）展示独立预算对照
    dept_budgets = [b for b in budget_balances if b.budget.scope_kind == "department"]
    comp_budgets = [b for b in budget_balances if b.budget.scope_kind == "company"]
    chosen_budgets = dept_budgets or comp_budgets or budget_balances
    budget_reserved = q2(sum((b.reserved_amount.amount + b.committed_amount.amount for b in chosen_budgets), D0))
    budget_actual = q2(sum((b.actual_amount.amount for b in chosen_budgets), D0))
    budget_utilized = q2(sum((b.utilized_amount.amount for b in chosen_budgets), D0))
    if budget_utilized != gl_expense_period:
        b_signed = q2(budget_utilized - gl_expense_period)
        discrepancies.append(
            GLReconDiscrepancy(
                discrepancy_id=f"RECON-BUDGET-BASIS-{period}",
                domain="budget",
                kind="budget_basis_difference",
                blocking=False,  # 预算与会计各自独立口径，附分类和依据，允许存在差异
                source_ref=f"BUDGET-{period}",
                account_code=expense_account_prefix,
                subledger_amount=Money.of(budget_utilized),
                gl_amount=Money.of(gl_expense_period),
                signed_diff=b_signed,
                owner_role="预算管理员 / 总账会计",
                basis=(
                    f"预算总占用 ¥{budget_utilized:.2f}（含未转实际预占/承诺 ¥{budget_reserved:.2f}、预算实际 ¥{budget_actual:.2f}）"
                    f"与总账费用发生额 ¥{gl_expense_period:.2f} 属独立口径差异（{b_signed:+.2f}），预算预占与承诺不直接入总账"
                ),
            )
        )

    # 4. 锁期后迟到业务事项检测（仅在期间处于 locked 状态时归入迟到队列；经独立授权重开并补录调整凭证后允许重锁新版本）
    late_items: list[dict[str, Any]] = []
    if lock_state and lock_state.get("stage") == "locked" and lock_state.get("last_lock") is not None:
        last_lock: GLPeriodLockEvent = lock_state["last_lock"]
        lock_snap = last_lock.snapshot_payload or {}
        locked_bank_ids = set(lock_snap.get("bank_entry_ids", ()))
        locked_open_ids = set(lock_snap.get("open_item_ids", ()))
        for e in bank_book.through(per.end_date).entries:
            if per.start_date <= e.booked_on <= per.end_date and e.entry_id not in locked_bank_ids:
                late_items.append({
                    "kind": "bank_entry",
                    "id": e.entry_id,
                    "source_ref": e.bank_txn_id or e.entry_id,
                    "business_date": e.booked_on.isoformat(),
                    "amount": format(e.amount.amount, ".2f"),
                    "note": "原业务日期保持不变，因晚于锁期快照入库，进入迟到差异队列待跨期处理",
                })
                discrepancies.append(
                    GLReconDiscrepancy(
                        discrepancy_id=f"LATE-BK-{e.entry_id}",
                        domain="late_items",
                        kind="late_post_lock_entry",
                        blocking=True,
                        source_ref=e.bank_txn_id or e.entry_id,
                        account_code=bank_account_prefix,
                        subledger_amount=e.amount,
                        gl_amount=Money.of(D0),
                        signed_diff=e.amount.amount,
                        owner_role="出纳 / 财务经理",
                        basis=f"银行流水 {e.bank_txn_id or e.entry_id}（原业务日 {e.booked_on}）晚于锁期 v{last_lock.lock_version} 补录，保留原业务日期并进入差异队列",
                    )
                )
        for it in open_book.through(per.end_date).items:
            if per.start_date <= it.issued_on <= per.end_date and it.item_id not in locked_open_ids:
                late_items.append({
                    "kind": "open_item",
                    "id": it.item_id,
                    "source_ref": it.source_ref,
                    "business_date": it.issued_on.isoformat(),
                    "amount": format(it.original_amount.amount, ".2f"),
                    "note": "原业务日期保持不变，进入锁期后迟到差异队列",
                })
                discrepancies.append(
                    GLReconDiscrepancy(
                        discrepancy_id=f"LATE-OI-{it.item_id}",
                        domain="late_items",
                        kind="late_post_lock_entry",
                        blocking=True,
                        source_ref=it.source_ref,
                        subledger_amount=it.original_amount,
                        gl_amount=Money.of(D0),
                        signed_diff=it.original_amount.amount,
                        owner_role="往来会计 / 财务经理",
                        basis=f"往来单据 {it.source_ref}（原业务日 {it.issued_on}）晚于锁期 v{last_lock.lock_version} 补录，进入差异队列",
                    )
                )

    # 汇总指标（严格同时给出净差额与绝对值总差额，绝不因正负相抵掩盖差异！）
    blocking_discs = [d for d in discrepancies if d.blocking]
    net_signed_diff = q2(sum((d.signed_diff for d in blocking_discs), D0))
    gross_abs_diff = q2(sum((abs(d.signed_diff) for d in blocking_discs), D0))

    return {
        "company": company,
        "ledger_id": ledger.ledger_id,
        "period": period,
        "as_of": cutoff.isoformat(),
        "mutates_balances": False,
        "trial_balance_balanced": tb["balanced"],
        "domain_summary": {
            "receivables": {"subledger": format(sub_ar, ".2f"), "gl": format(gl_ar, ".2f"), "net_diff": format(q2(sub_ar - gl_ar), ".2f")},
            "payables": {"subledger": format(sub_ap, ".2f"), "gl": format(gl_ap, ".2f"), "net_diff": format(q2(sub_ap - gl_ap), ".2f")},
            "bank": {"subledger": format(sub_bank, ".2f"), "gl": format(gl_bank, ".2f"), "net_diff": format(bank_diff, ".2f")},
            "budget_vs_gl_expense": {
                "budget_utilized": format(budget_utilized, ".2f"),
                "budget_reserved_and_committed": format(budget_reserved, ".2f"),
                "budget_actual": format(budget_actual, ".2f"),
                "gl_expense_period": format(gl_expense_period, ".2f"),
                "basis_note": "预算与总账各自采用独立口径，预占/承诺差异显式分类留据，不强制相等",
            },
        },
        "discrepancy_count": len(discrepancies),
        "blocking_discrepancy_count": len(blocking_discs),
        "blocking_net_signed_diff": format(net_signed_diff, ".2f"),
        "blocking_gross_abs_diff": format(gross_abs_diff, ".2f"),
        "opposite_offset_hidden_prevented": True,
        "late_business_items": late_items,
        "discrepancies": [d.model_dump(mode="json") for d in discrepancies],
        "unposted_draft_count": len(draft_vouchers_cut),
        "stale_draft_count": sum(v.voucher_id in mapping_state.get("stale_vouchers", {})
                                 for v in draft_vouchers_cut),
    }


def build_management_statements(
    *,
    company: str,
    ledger: GLLedgerState,
    opening: GLOpeningEvent | None,
    vouchers: dict[str, GLVoucherRecord],
    mapping_state: dict[str, Any],
    lock_state: dict[str, Any],
    period: str,
    as_of: date | None = None,
) -> dict[str, Any]:
    """SG-69：生成资产负债、损益与权益变动、现金流三张内部管理样表，逐行可追溯至已过账凭证与原单。"""
    per = ledger.periods[period]
    cutoff = min(as_of, per.end_date) if as_of else per.end_date
    tb = build_trial_balance(ledger, opening, vouchers, period=period, as_of=cutoff)
    classifications: dict[str, GLAccountClassification] = mapping_state.get("classifications", {})

    # 收集所有在期初或截至 cutoff 的已过账凭证中使用过的科目
    used_accounts: set[str] = set()
    if opening is not None and opening.as_of <= cutoff:
        for ln in opening.lines:
            used_accounts.add(ln.account_code)
    posted_cut = [
        v for v in sorted(vouchers.values(), key=lambda x: (x.period, x.voucher_date, x.voucher_no or "", x.voucher_id))
        if v.status == "posted" and v.voucher_date <= cutoff and ledger.periods[v.period].start_date <= per.start_date
    ]
    posted_in_period = [v for v in posted_cut if v.period == period]
    for v in posted_cut:
        for ln in v.lines:
            used_accounts.add(ln.account_code)

    uncovered_accounts = sorted(code for code in used_accounts if code not in classifications)
    missing_opening = not tb["has_confirmed_opening"]

    # 为每个科目构建已过账凭证追溯链（voucher_id, voucher_no, source_event_key, source_version, line_no, amount）
    def _trace_for_account(code: str, only_current_period: bool) -> list[dict[str, Any]]:
        refs: list[dict[str, Any]] = []
        if not only_current_period and opening is not None and opening.as_of <= cutoff:
            for idx, oln in enumerate(opening.lines, start=1):
                if oln.account_code == code:
                    refs.append({
                        "kind": "confirmed_opening",
                        "opening_id": opening.opening_id,
                        "batch_id": opening.batch_id,
                        "line_no": idx,
                        "side": oln.side,
                        "amount": format(oln.amount.amount, ".2f"),
                    })
        src_list = posted_in_period if only_current_period else posted_cut
        for v in src_list:
            for ln in v.lines:
                if ln.account_code == code:
                    refs.append({
                        "kind": "posted_voucher",
                        "voucher_id": v.voucher_id,
                        "voucher_no": v.voucher_no,
                        "period": v.period,
                        "voucher_date": v.voucher_date.isoformat(),
                        "source_event_key": v.source_event_key,
                        "source_version": v.source_version,
                        "line_no": ln.line_no,
                        "debit": format(ln.debit, ".2f"),
                        "credit": format(ln.credit, ".2f"),
                        "summary": ln.summary,
                    })
        return refs

    tb_by_code = {row["account_code"]: row for row in tb["accounts"]}

    # 1. 损益与权益变动样表（仅需科目分类完整；若缺分类显式不可计算）
    if uncovered_accounts:
        income_stmt: dict[str, Any] = {
            "computable": False,
            "status": "uncomputable_missing_classification",
            "missing_basis": [f"以下已发生科目缺少管理报表与现金流映射分类：{', '.join(uncovered_accounts)}"],
            "uncovered_accounts": uncovered_accounts,
            "lines": [],
        }
    else:
        rev_lines: list[dict[str, Any]] = []
        exp_lines: list[dict[str, Any]] = []
        rev_total = D0
        exp_total = D0
        for code in sorted(used_accounts):
            cls = classifications[code]
            row = tb_by_code[code]
            pdr = Decimal(row["period_debit"])
            pcr = Decimal(row["period_credit"])
            if cls.statement_section == "revenue":
                amt = q2(pcr - pdr)
                rev_total = q2(rev_total + amt)
                rev_lines.append({
                    "section": "revenue",
                    "account_code": code,
                    "label": cls.line_label,
                    "amount": format(amt, ".2f"),
                    "traces": _trace_for_account(code, only_current_period=True),
                })
            elif cls.statement_section == "cost_and_expense":
                amt = q2(pdr - pcr)
                exp_total = q2(exp_total + amt)
                exp_lines.append({
                    "section": "cost_and_expense",
                    "account_code": code,
                    "label": cls.line_label,
                    "amount": format(amt, ".2f"),
                    "traces": _trace_for_account(code, only_current_period=True),
                })
        net_profit = q2(rev_total - exp_total)
        # 权益变动：期初权益（含历史留存损益） + 本期权益科目净变动 + 本期净损益 = 期末权益
        eq_open = D0
        eq_period_change = D0
        for code in sorted(used_accounts):
            cls = classifications[code]
            row = tb_by_code[code]
            odr, ocr = Decimal(row["opening_debit"]), Decimal(row["opening_credit"])
            pdr, pcr = Decimal(row["period_debit"]), Decimal(row["period_credit"])
            if cls.statement_section == "equity":
                eq_open = q2(eq_open + (ocr - odr))
                eq_period_change = q2(eq_period_change + (pcr - pdr))
            elif cls.statement_section == "revenue":
                eq_open = q2(eq_open + (ocr - odr))
            elif cls.statement_section == "cost_and_expense":
                eq_open = q2(eq_open - (odr - ocr))
        eq_ending = q2(eq_open + eq_period_change + net_profit)
        income_stmt = {
            "computable": True,
            "status": "computed_synthetic",
            "revenue_total": format(rev_total, ".2f"),
            "cost_and_expense_total": format(exp_total, ".2f"),
            "net_profit": format(net_profit, ".2f"),
            "equity_movement": {
                "opening_equity": format(eq_open, ".2f"),
                "period_capital_and_equity_change": format(eq_period_change, ".2f"),
                "period_net_profit": format(net_profit, ".2f"),
                "ending_equity": format(eq_ending, ".2f"),
                "reconciled": True,
            },
            "lines": rev_lines + exp_lines,
        }

    # 2. 资产负债样表（必须具备已确认期初 + 完整分类）
    if missing_opening or uncovered_accounts:
        reasons = []
        if missing_opening:
            reasons.append("缺少双人确认的合成期初余额，资产负债样表不可计算")
        if uncovered_accounts:
            reasons.append(f"以下科目缺少报表分类映射：{', '.join(uncovered_accounts)}")
        balance_sheet: dict[str, Any] = {
            "computable": False,
            "status": "uncomputable_missing_opening" if missing_opening else "uncomputable_missing_classification",
            "missing_basis": reasons,
            "uncovered_accounts": uncovered_accounts,
            "lines": [],
        }
    else:
        asset_lines: list[dict[str, Any]] = []
        liab_lines: list[dict[str, Any]] = []
        eq_lines: list[dict[str, Any]] = []
        total_assets = D0
        total_liab = D0
        total_eq_direct = D0
        retained_profit = D0
        for code in sorted(used_accounts):
            cls = classifications[code]
            row = tb_by_code[code]
            edr, ecr = Decimal(row["ending_debit"]), Decimal(row["ending_credit"])
            if cls.statement_section in ("current_asset", "non_current_asset"):
                amt = q2(edr - ecr)
                total_assets = q2(total_assets + amt)
                asset_lines.append({
                    "section": cls.statement_section,
                    "account_code": code,
                    "label": cls.line_label,
                    "amount": format(amt, ".2f"),
                    "traces": _trace_for_account(code, only_current_period=False),
                })
            elif cls.statement_section in ("current_liability", "non_current_liability"):
                amt = q2(ecr - edr)
                total_liab = q2(total_liab + amt)
                liab_lines.append({
                    "section": cls.statement_section,
                    "account_code": code,
                    "label": cls.line_label,
                    "amount": format(amt, ".2f"),
                    "traces": _trace_for_account(code, only_current_period=False),
                })
            elif cls.statement_section == "equity":
                amt = q2(ecr - edr)
                total_eq_direct = q2(total_eq_direct + amt)
                eq_lines.append({
                    "section": "equity",
                    "account_code": code,
                    "label": cls.line_label,
                    "amount": format(amt, ".2f"),
                    "traces": _trace_for_account(code, only_current_period=False),
                })
            elif cls.statement_section == "revenue":
                retained_profit = q2(retained_profit + (ecr - edr))
            elif cls.statement_section == "cost_and_expense":
                retained_profit = q2(retained_profit - (edr - ecr))

        if retained_profit != D0:
            eq_lines.append({
                "section": "equity",
                "account_code": "RETAINED-PNL",
                "label": "未分配损益（累计收入减累计费用）",
                "amount": format(retained_profit, ".2f"),
                "traces": [
                    {**t, "account_code": code}
                    for code in sorted(used_accounts)
                    if classifications[code].statement_section in ("revenue", "cost_and_expense")
                    for t in _trace_for_account(code, only_current_period=False)
                ],
            })
        total_equity = q2(total_eq_direct + retained_profit)
        total_liab_and_eq = q2(total_liab + total_equity)
        balance_sheet = {
            "computable": True,
            "status": "computed_synthetic",
            "total_assets": format(total_assets, ".2f"),
            "total_liabilities": format(total_liab, ".2f"),
            "total_equity": format(total_equity, ".2f"),
            "total_liabilities_and_equity": format(total_liab_and_eq, ".2f"),
            "equation_balanced": (total_assets == total_liab_and_eq),
            "equation_diff": format(q2(total_assets - total_liab_and_eq), ".2f"),
            "assets": asset_lines,
            "liabilities": liab_lines,
            "equity": eq_lines,
        }

    # 3. 现金流样表（按现金类科目期初 + 本期经营/投资/筹资净变动 = 期末现金）
    if missing_opening or uncovered_accounts:
        reasons = []
        if missing_opening:
            reasons.append("缺少双人确认的合成期初余额，现金流样表期初/期末余额不可计算")
        if uncovered_accounts:
            reasons.append(f"以下科目缺少现金流分类映射：{', '.join(uncovered_accounts)}")
        cashflow_stmt: dict[str, Any] = {
            "computable": False,
            "status": "uncomputable_missing_opening" if missing_opening else "uncomputable_missing_classification",
            "missing_basis": reasons,
            "uncovered_accounts": uncovered_accounts,
            "lines": [],
        }
    else:
        cash_codes = {code for code, cls in classifications.items() if cls.cashflow_category == "cash"}
        opening_cash = D0
        ending_cash = D0
        for code in sorted(cash_codes):
            if code in tb_by_code:
                row = tb_by_code[code]
                opening_cash = q2(opening_cash + Decimal(row["opening_debit"]) - Decimal(row["opening_credit"]))
                ending_cash = q2(ending_cash + Decimal(row["ending_debit"]) - Decimal(row["ending_credit"]))

        cf_totals: dict[str, Decimal] = {"operating": D0, "investing": D0, "financing": D0}
        cf_lines: list[dict[str, Any]] = []
        for v in posted_in_period:
            cash_net = q2(sum((ln.debit - ln.credit for ln in v.lines if ln.account_code in cash_codes), D0))
            if cash_net == D0:
                continue  # 非现金凭证或现金账户间内部调拨（净现金变动为 0.00）
            non_cash_lines = [ln for ln in v.lines if ln.account_code not in cash_codes]
            # 按对方科目现金流类别归集（若单张凭证仅一种对方类别直接归类；否则按对方行金额精确分拆）
            cats = {classifications[ln.account_code].cashflow_category for ln in non_cash_lines}
            if len(cats) == 1:
                cat = next(iter(cats))
                cf_totals[cat] = q2(cf_totals[cat] + cash_net)
                cf_lines.append({
                    "category": cat,
                    "voucher_id": v.voucher_id,
                    "voucher_no": v.voucher_no,
                    "voucher_date": v.voucher_date.isoformat(),
                    "source_event_key": v.source_event_key,
                    "source_version": v.source_version,
                    "signed_cash_amount": format(cash_net, ".2f"),
                    "summary": v.note or v.lines[0].summary,
                })
            else:
                for ln in non_cash_lines:
                    cat = classifications[ln.account_code].cashflow_category
                    if cat == "cash":
                        continue
                    # 对方贷方对应现金流入(+)，对方借方对应现金流出(-)
                    signed = q2(ln.credit - ln.debit)
                    cf_totals[cat] = q2(cf_totals[cat] + signed)
                    cf_lines.append({
                        "category": cat,
                        "voucher_id": v.voucher_id,
                        "voucher_no": v.voucher_no,
                        "voucher_date": v.voucher_date.isoformat(),
                        "source_event_key": v.source_event_key,
                        "source_version": v.source_version,
                        "line_no": ln.line_no,
                        "signed_cash_amount": format(signed, ".2f"),
                        "summary": ln.summary,
                    })

        net_cash_change = q2(cf_totals["operating"] + cf_totals["investing"] + cf_totals["financing"])
        reconciled_ending = q2(opening_cash + net_cash_change)
        cashflow_stmt = {
            "computable": True,
            "status": "computed_synthetic",
            "cash_accounts": sorted(cash_codes),
            "opening_cash": format(opening_cash, ".2f"),
            "operating_net": format(cf_totals["operating"], ".2f"),
            "investing_net": format(cf_totals["investing"], ".2f"),
            "financing_net": format(cf_totals["financing"], ".2f"),
            "net_cash_change": format(net_cash_change, ".2f"),
            "ending_cash": format(ending_cash, ".2f"),
            "reconciled": (reconciled_ending == ending_cash),
            "reconcile_diff": format(q2(ending_cash - reconciled_ending), ".2f"),
            "lines": cf_lines,
        }

    scope_info = {
        "company": company,
        "ledger_id": ledger.ledger_id,
        "ledger_name": ledger.name,
        "period": period,
        "as_of": cutoff.isoformat(),
        "period_stage": lock_state["stage"],
        "period_lock_version": lock_state["current_lock_version"],
        "coa_version": ledger.version,
        "mapping_rule_version": mapping_state.get("rule_version", 0),
        "posted_voucher_count": len(posted_cut),
        "uncovered_accounts": uncovered_accounts,
    }
    payload_for_digest = {
        "scope": scope_info,
        "balance_sheet": balance_sheet,
        "income_statement": income_stmt,
        "cashflow_statement": cashflow_stmt,
    }
    digest = hashlib.sha256(json.dumps(payload_for_digest, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()

    return {
        "synthetic_internal_only": True,
        "statutory_report": False,
        "audit_opinion": False,
        "tax_filing_material": False,
        "disclaimer": NON_STATUTORY_DISCLAIMER,
        "scope": scope_info,
        "account_classifications": {k: v.model_dump(mode="json") for k, v in sorted(classifications.items())},
        "balance_sheet": balance_sheet,
        "income_statement": income_stmt,
        "cashflow_statement": cashflow_stmt,
        "statement_digest": digest,
    }


__all__ = [
    "NON_STATUTORY_DISCLAIMER",
    "build_gl_subledger_reconciliation",
    "build_management_statements",
    "replay_mapping_state",
    "replay_period_lock_state",
]
