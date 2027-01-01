"""V4 月结未达账项追责清单、跨期结转、凭证草稿与经营扩展边界引擎（SG-17 · V4）。

硬约束：
1. 全部金额采用 Decimal / Money。
2. 未达账项、待确认候选、缺标识流水、争议工单与暂缓申请逐项指定责任角色与依赖；
   未收款应收与未付应付允许跨期结转（carry_forward_allowed），不错误阻断月末复核。
3. 凭证草稿仅从当期已确认且未冲销的 Allocation 生成，强制借贷平衡且 posted=False。
4. 缺完整会计科目、期间、已过账总账凭证及成本分摊依据时，利润/毛利/税额/部门分摊
   全部显式标记 uncomputable_missing_accounting_basis，绝不从银行流水推算。
"""
from __future__ import annotations

import calendar as pycal
from datetime import date
from decimal import Decimal
from typing import Iterable

from ..contracts.calendar import HeldRequestItem
from ..contracts.closing import (
    CloseChecklistItem,
    ManagementExtensionMetric,
    MonthEndCloseSnapshot,
    VoucherDraft,
    VoucherLine,
)
from ..contracts.money import Money, q2
from ..contracts.receivables import ReceivablesBook
from ..contracts.money import require_cny
from ..contracts.reconciliation import (
    AllocationBook,
    BankEntryBook,
    OpenItemBook,
    ReconciliationDecisionBook,
)
from ..match.reconciliation import build_match_candidates

D0 = Decimal("0.00")


def parse_period_bounds(period: str) -> tuple[date, date]:
    parts = period.split("-")
    if len(parts) != 2 or len(parts[0]) != 4 or len(parts[1]) != 2:
        raise ValueError("会计期间 period 须为 YYYY-MM 格式")
    year, month = int(parts[0]), int(parts[1])
    if not 1 <= month <= 12:
        raise ValueError("月份须在 01 至 12 之间")
    last_day = pycal.monthrange(year, month)[1]
    return date(year, month, 1), date(year, month, last_day)


def build_month_end_close(
    *,
    company: str,
    period: str,
    as_of: date,
    open_book: OpenItemBook,
    bank_book: BankEntryBook,
    alloc_book: AllocationBook,
    dec_book: ReconciliationDecisionBook,
    ar_book: ReceivablesBook,
    held_requests: Iterable[HeldRequestItem] = (),
) -> MonthEndCloseSnapshot:
    """构建只读月末结账检查清单、凭证草稿与经营扩展边界报告。"""
    p_start, p_end = parse_period_bounds(period)
    cutoff = min(p_end, as_of)
    open_book = open_book.through(cutoff)
    bank_book = bank_book.through(cutoff)
    alloc_book = alloc_book.through(cutoff)
    dec_book = dec_book.through(cutoff)
    ar_book = ar_book.through(cutoff)
    for entry in bank_book.entries:
        require_cny(entry.amount.currency)
    for item in open_book.items:
        require_cny(item.original_amount.currency)
    checklist: list[CloseChecklistItem] = []

    bank_rem = alloc_book.bank_remaining_map(bank_book)
    item_rem = alloc_book.item_remaining_map(open_book)
    banks_by_id = {e.entry_id: e for e in bank_book.entries}
    items_by_id = {i.item_id: i for i in open_book.items}
    reversed_ids = alloc_book.reversed_ids()

    # 1. 截至期末的缺流水号待人工核实流水（blocking_close）
    unmatched_bank_total = D0
    for e in bank_book.manual_review_entries():
        if e.booked_on > p_end:
            continue
        unmatched_bank_total = q2(unmatched_bank_total + e.amount.amount)
        checklist.append(
            CloseChecklistItem(
                item_key=f"PENDING-ID-{e.entry_id}",
                kind="pending_identity_bank",
                disposition="blocking_close",
                source_ref=e.entry_id,
                counterparty=e.counterparty,
                amount=e.amount,
                owner_role="出纳 / 资金专员",
                dependency="银行回单原件与稳定银行流水号（bank_txn_id）",
                next_action="向开户行补齐电子回单与流水号后重新导入，确认归属后再核销",
                due_on=p_end,
                note=e.review_reason or "缺失稳定银行流水号",
            )
        )

    # 2. 截至期末已入账但未全额核销的银行流水（未达账项 / blocking_close）
    for e in bank_book.matchable_entries():
        if e.booked_on > p_end:
            continue
        rem = bank_rem.get(e.entry_id, D0)
        if rem <= D0:
            continue
        unmatched_bank_total = q2(unmatched_bank_total + rem)
        checklist.append(
            CloseChecklistItem(
                item_key=f"UNMATCHED-BK-{e.entry_id}",
                kind="unmatched_bank_entry",
                disposition="blocking_close",
                source_ref=e.bank_txn_id or e.entry_id,
                counterparty=e.counterparty,
                amount=Money(amount=rem, currency=e.amount.currency),
                owner_role="出纳 / 财务复核",
                dependency="对应应付付款申请或应收发票核销确认",
                next_action=f"核对流水 {e.bank_txn_id}（剩余未核销 ¥{rem:.2f}）并完成人工匹配确认或登记说明",
                due_on=p_end,
                note=f"交易日 {e.booked_on.isoformat()} · 附言：{e.memo or '无'}",
            )
        )

    # 3. 当期尚未人工处理的待确认对账候选（blocking_close）
    cands = build_match_candidates(
        open_book, bank_book, decisions=dec_book,
        bank_remaining=bank_rem, item_remaining=item_rem, window_days=45,
    )
    for c in cands:
        if c.status != "pending":
            continue
        if not any(bid in banks_by_id and banks_by_id[bid].booked_on <= p_end for bid in c.bank_entry_ids):
            continue
        checklist.append(
            CloseChecklistItem(
                item_key=f"CAND-{c.candidate_id}",
                kind="unconfirmed_candidate",
                disposition="blocking_close",
                source_ref=c.candidate_id,
                counterparty=banks_by_id[c.bank_entry_ids[0]].counterparty if c.bank_entry_ids[0] in banks_by_id else "未知",
                amount=c.total_bank_amount,
                owner_role="财务复核经理",
                dependency="人工确认或拒绝该对账候选（禁止自动入账）",
                next_action=f"复核候选 {c.candidate_id}（{c.kind}）并提交 confirm 或 reject",
                due_on=p_end,
                note=c.ambiguity_reason or "；".join(c.reasons[:2]),
            )
        )

    # 4. 被暂缓的超额/风险付款申请（needs_evidence，不计已承诺支出）
    for h in held_requests:
        checklist.append(
            CloseChecklistItem(
                item_key=f"HELD-{h.request_no}",
                kind="held_payment_request",
                disposition="needs_evidence",
                source_ref=h.request_no,
                counterparty=h.supplier,
                amount=h.requested_amount,
                owner_role="采购经办 / 业务负责人",
                dependency="补齐验收单、补充协议或账户变更审批依据",
                next_action=f"核查暂缓申请 {h.request_no}：{'；'.join(h.hold_reasons)}",
                due_on=p_end,
            )
        )

    # 5. 未决客户争议工单（needs_evidence）
    for d in ar_book.open_disputes():
        if d.recorded_on > p_end:
            continue
        checklist.append(
            CloseChecklistItem(
                item_key=f"DISPUTE-{d.dispute_id}",
                kind="open_dispute",
                disposition="needs_evidence",
                source_ref=d.dispute_id,
                counterparty=d.counterparty,
                amount=d.disputed_amount,
                owner_role=d.owner_person,
                dependency=f"争议依据 {d.evidence_ref} 及客户书面确认",
                next_action=f"在 {d.deadline_on.isoformat()} 前解决争议（{d.reason}），未解决前不冲减真实应收",
                due_on=d.deadline_on,
            )
        )

    # 6. 未收款应收与未付应付：明确标记「允许跨期结转」（carry_forward_allowed，不阻断月结！）
    cf_ar = D0
    cf_ap = D0
    for item in open_book.items:
        if item.issued_on > p_end:
            continue
        rem = item_rem.get(item.item_id, D0)
        if rem <= D0:
            continue
        if item.direction == "receivable":
            cf_ar = q2(cf_ar + rem)
            checklist.append(
                CloseChecklistItem(
                    item_key=f"CF-AR-{item.item_id}",
                    kind="uncollected_receivable_carryforward",
                    disposition="carry_forward_allowed",
                    source_ref=item.source_ref,
                    counterparty=item.counterparty,
                    amount=Money(amount=rem, currency=item.original_amount.currency),
                    owner_role="应收会计 / 销售负责人",
                    dependency="跨期结转至下期应收账龄持续跟进（预测或催收草稿不能替代真实到账）",
                    next_action=f"按实际余额 ¥{rem:.2f} 结转下期并继续跟进客户回款",
                    due_on=item.due_on,
                    note="未收款允许跨期结转，不阻断月末复核",
                )
            )
        else:
            cf_ap = q2(cf_ap + rem)
            checklist.append(
                CloseChecklistItem(
                    item_key=f"CF-AP-{item.item_id}",
                    kind="unpaid_payable_carryforward",
                    disposition="carry_forward_allowed",
                    source_ref=item.source_ref,
                    counterparty=item.counterparty,
                    amount=Money(amount=rem, currency=item.original_amount.currency),
                    owner_role="应付会计",
                    dependency="核对到期日与资金计划后跨期结转应付子账",
                    next_action=f"按实际未付余额 ¥{rem:.2f} 结转下期应付台账",
                    due_on=item.due_on,
                )
            )

    # 7. 仅从当期已确认且未冲销的 Allocation 生成借贷平衡的只读凭证草稿（绝不自动过账）
    voucher_drafts: list[VoucherDraft] = []
    for alloc in alloc_book.allocations:
        if alloc.kind != "allocate" or alloc.allocation_id in reversed_ids:
            continue
        if not (p_start <= alloc.decided_on <= p_end):
            continue
        bank = banks_by_id.get(alloc.bank_entry_id)
        item = items_by_id.get(alloc.open_item_id)
        if bank is None or item is None:
            continue
        if bank.direction == "outflow":
            lines = (
                VoucherLine(side="debit", account_code="2202", account_name="应付账款", counterparty=item.counterparty, amount=alloc.amount),
                VoucherLine(side="credit", account_code="1002", account_name=f"银行存款-{bank.account_label}", counterparty=item.counterparty, amount=alloc.amount),
            )
            summary = f"核销应付 {item.source_ref}（银行流水 {bank.bank_txn_id} · 复核 {alloc.reviewer}/{alloc.reference}）"
        else:
            lines = (
                VoucherLine(side="debit", account_code="1002", account_name=f"银行存款-{bank.account_label}", counterparty=item.counterparty, amount=alloc.amount),
                VoucherLine(side="credit", account_code="1122", account_name="应收账款", counterparty=item.counterparty, amount=alloc.amount),
            )
            summary = f"核销应收 {item.source_ref} 回款（银行流水 {bank.bank_txn_id} · 复核 {alloc.reviewer}/{alloc.reference}）"
        voucher_drafts.append(
            VoucherDraft(
                period=period,
                booked_on=alloc.decided_on,
                source_allocation_id=alloc.allocation_id,
                source_bank_txn_id=bank.bank_txn_id,
                source_open_item_ref=item.source_ref,
                summary=summary,
                lines=lines,
            )
        )

    # 8. 经营扩展边界：缺会计科目、总账过账、税务与分摊依据时一律显式标记「无法计算」
    management_metrics = (
        ManagementExtensionMetric(
            metric_id="monthly_profit",
            name="月度净利润",
            status="uncomputable_missing_accounting_basis",
            value=None,
            missing_dependencies=(
                "完整会计科目表（Chart of Accounts）",
                "权责发生制收入确认与成本结转凭证",
                "折旧/摊销、期间费用计提与已过账总账期间数据",
            ),
            explanation="当前未接入会计科目、总账过账与成本费用结转依据，禁止从银行收支流水推导利润，标记为无法计算。",
        ),
        ManagementExtensionMetric(
            metric_id="gross_margin",
            name="业务毛利率",
            status="uncomputable_missing_accounting_basis",
            value=None,
            missing_dependencies=(
                "分合同/SKU 收入确认台账",
                "已出库/验收对应的营业成本结转明细",
            ),
            explanation="缺少权责发生制收入确认与营业成本结转凭证，标记为无法计算。",
        ),
        ManagementExtensionMetric(
            metric_id="tax_payable",
            name="应交增值税与企业所得税",
            status="uncomputable_missing_accounting_basis",
            value=None,
            missing_dependencies=(
                "全量进项/销项税务认证勾选台账",
                "企业适用税收政策、留抵税额与纳税调整表",
            ),
            explanation="税务计算须按适用税法与已认证票据独立核实，缺少税务申报底稿，标记为无法计算。",
        ),
        ManagementExtensionMetric(
            metric_id="department_cost_allocation",
            name="跨部门/项目经营分摊损益",
            status="uncomputable_missing_accounting_basis",
            value=None,
            missing_dependencies=(
                "经审批的公共费用分摊规则与分摊动因（工时/人数/面积）",
                "总账费用明细账",
            ),
            explanation="按部门与项目做损益分析前须先定义并审批分摊依据，当前缺失，标记为无法计算。",
        ),
    )

    blocking_count = sum(1 for c in checklist if c.disposition == "blocking_close")
    needs_ev_count = sum(1 for c in checklist if c.disposition == "needs_evidence")
    cf_count = sum(1 for c in checklist if c.disposition == "carry_forward_allowed")

    dependency_checklist = (
        "总账会计科目映射表（须由企业财务总监确认）",
        "银行月末对账单余额调节表及未达账项说明",
        "税务进销项认证清单与适用会计政策核对表",
        "未收款跨期结转明细与下期回款跟进责任人清单",
    )
    notes = (
        "本报告仅提供月末未结事项追责清单与只读凭证草稿（formal_close_executed=false, posted=false），不执行正式关账、过账或税务申报。",
        "未收款应收与未付应付已标记 carry_forward_allowed，可按实际余额跨期结转，不阻断月结复核。",
        "所有缺完整会计依据的经营指标（利润、毛利、税额、部门分摊）均诚实标记为无法计算。",
    )

    return MonthEndCloseSnapshot(
        period=period,
        period_start=p_start,
        period_end=p_end,
        as_of=as_of,
        company=company,
        formal_close_executed=False,
        ready_for_close_review=(blocking_count == 0),
        blocking_count=blocking_count,
        needs_evidence_count=needs_ev_count,
        carry_forward_count=cf_count,
        total_checklist_count=len(checklist),
        unmatched_bank_total=Money.of(unmatched_bank_total),
        carry_forward_ar_total=Money.of(cf_ar),
        carry_forward_ap_total=Money.of(cf_ap),
        reconciliation_diff_total=Money.of(unmatched_bank_total),
        checklist=tuple(checklist),
        voucher_drafts=tuple(voucher_drafts),
        management_metrics=management_metrics,
        dependency_checklist=dependency_checklist,
        notes=notes,
    )


__all__ = ["build_month_end_close", "parse_period_bounds"]
