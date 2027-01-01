"""付款日历、待补事项、账户风险、预算占用与已承诺支出聚合引擎（SG-07 · V2.0）。

硬约束：
1. 纯函数、全 Decimal 计算、无外部请求。
2. 合同付款节点、已付/在途账本、预算占用与暂缓申请分列核算。
3. 被暂缓/阻断的付款申请（can_pay=False）绝不计入 committed_outflow。
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping, Sequence

from ..contracts import Currency, History, Money, PaidRecord, PaymentTrigger, q2
from ..contracts.budgets import BudgetBook
from ..contracts.calendar import (
    AccountRiskItem,
    BudgetSummaryItem,
    CalendarBucket,
    CalendarNodeItem,
    HeldRequestItem,
    PaymentCalendarSnapshot,
    TodoItem,
)
from ..contracts.obligations import ContractObligationBook, TRIGGER_LABELS
from ..contracts.payees import PayeeBook
from .schedule import evaluate_monthly_obligation


def _money_or_none(raw: Any, currency: Currency = "CNY") -> Money | None:
    if raw is None or raw == "":
        return None
    try:
        return Money(amount=q2(Decimal(str(raw))), currency=currency)
    except (InvalidOperation, ValueError):
        return None


def _dedupe_ledger(hist: History | None, as_of: date, currency: Currency) -> tuple[PaidRecord, ...]:
    if hist is None or not hist.available:
        return ()
    latest: dict[tuple[str, str], PaidRecord] = {}
    anonymous: list[PaidRecord] = []
    for rec in hist.records:
        if rec.paid_on > as_of or rec.amount.currency != currency or rec.amount.amount <= 0:
            continue
        if not rec.request_no:
            anonymous.append(rec)
            continue
        key = (rec.contract_no or "", rec.request_no)
        prev = latest.get(key)
        if prev is None or (rec.status == "paid", rec.paid_on) > (prev.status == "paid", prev.paid_on):
            latest[key] = rec
    return (*anonymous, *latest.values())


def _resolve_node_due_date(
    ob,
    *,
    effective_from: date,
    receipt_date: date | None,
    invoice_date: date | None,
) -> tuple[date | None, str]:
    if ob.trigger is PaymentTrigger.ADVANCE:
        due = effective_from + timedelta(days=ob.days_after_trigger)
        return due, f"合同生效 {effective_from} + {ob.days_after_trigger} 天"
    if ob.trigger in (PaymentTrigger.DELIVERY, PaymentTrigger.ACCEPTANCE):
        if receipt_date is None:
            return None, f"等待{TRIGGER_LABELS[ob.trigger]}（验收/收货日后 {ob.days_after_trigger} 天）"
        due = receipt_date + timedelta(days=ob.days_after_trigger)
        return due, f"验收/收货 {receipt_date} + {ob.days_after_trigger} 天"
    if ob.trigger is PaymentTrigger.INVOICE:
        if invoice_date is None:
            return None, f"等待开票（开票后 {ob.days_after_trigger} 天）"
        due = invoice_date + timedelta(days=ob.days_after_trigger)
        return due, f"开票 {invoice_date} + {ob.days_after_trigger} 天"
    if ob.trigger is PaymentTrigger.FIXED_DATE:
        if ob.anchor_date is None:
            return None, "缺少固定付款日期锚点"
        due = ob.anchor_date + timedelta(days=ob.days_after_trigger)
        return due, f"固定日期 {ob.anchor_date} + {ob.days_after_trigger} 天"
    return None, f"{TRIGGER_LABELS[ob.trigger]}（按月周期核算）"


def _classify_bucket(due_on: date | None, as_of: date, upcoming_days: int) -> tuple[CalendarBucket, int | None]:
    if due_on is None:
        return "pending_trigger", None
    delta = (due_on - as_of).days
    if delta <= 0:
        return "due", delta
    if delta <= upcoming_days:
        return "upcoming", delta
    return "future", delta


def _source_field(report: Mapping[str, Any], doc_kind: str, field_name: str) -> str:
    sources = report.get("sources") or {}
    doc = sources.get(doc_kind) or {}
    fields = doc.get("fields") or {}
    entry = fields.get(field_name) or {}
    return str(entry.get("normalized") or entry.get("confirmed") or "").strip()


def build_payment_calendar(
    *,
    as_of: date,
    upcoming_days: int = 14,
    currency: Currency = "CNY",
    ledger_history: History | None = None,
    obligation_books: Sequence[ContractObligationBook] = (),
    payee_books: Sequence[PayeeBook] = (),
    budget_book: BudgetBook | None = None,
    reports: Sequence[Mapping[str, Any]] = (),
    receipt_dates: Mapping[str, date] | None = None,
    invoice_dates: Mapping[str, date] | None = None,
) -> PaymentCalendarSnapshot:
    """汇合合同节点、账本已付/在途、暂缓申请、账户风险、预算占用和待补事项。"""
    receipts = dict(receipt_dates or {})
    invoices = dict(invoice_dates or {})

    # 从最近上传报告补充各合同收货日/开票日（不覆盖显式传入值）
    for rep in reversed(reports):
        if rep.get("as_of") and str(rep["as_of"]) > as_of.isoformat():
            continue
        if rep.get("mode") in ("sample", "demo"):
            continue
        cno = _source_field(rep, "contract", "contract_no") or (rep.get("obligation_review") or {}).get("contract_no") or ""
        if not cno:
            continue
        rec_str = _source_field(rep, "goods_receipt", "received_on")
        if rec_str and cno not in receipts:
            try:
                receipts[cno] = date.fromisoformat(rec_str)
            except ValueError:
                pass
        inv_str = _source_field(rep, "invoice", "issued_on")
        if inv_str and cno not in invoices:
            try:
                invoices[cno] = date.fromisoformat(inv_str)
            except ValueError:
                pass

    # 1. 账本已付、在途与已承诺支出（已付不重复计入未来待付，暂缓申请绝不计入已承诺支出）
    ledger_rows = _dedupe_ledger(ledger_history, as_of, currency)
    paid_sum = q2(sum((r.amount.amount for r in ledger_rows if r.status == "paid"), Decimal("0.00")))
    in_flight_sum = q2(sum((r.amount.amount for r in ledger_rows if r.status == "in_flight"), Decimal("0.00")))
    committed_outflow = Money(amount=in_flight_sum, currency=currency)
    in_flight_by_contract: dict[str, Decimal] = {}
    active_ledger_keys: set[tuple[str, str]] = set()
    for r in ledger_rows:
        if r.contract_no and r.request_no:
            active_ledger_keys.add((r.contract_no, r.request_no))
        if r.status == "in_flight" and r.contract_no:
            in_flight_by_contract[r.contract_no] = q2(in_flight_by_contract.get(r.contract_no, Decimal("0.00")) + r.amount.amount)

    # 2. 合同付款节点（SG-05）
    due_nodes: list[CalendarNodeItem] = []
    upcoming_nodes: list[CalendarNodeItem] = []
    other_nodes: list[CalendarNodeItem] = []
    todos: list[TodoItem] = []
    todo_seq = 0

    def add_todo(category, priority, title, action, *, contract_no=None, request_no=None, supplier=None, source_ref=""):
        nonlocal todo_seq
        todo_seq += 1
        todos.append(
            TodoItem(
                todo_id=f"TD-{todo_seq:03d}",
                category=category,
                priority=priority,
                contract_no=contract_no,
                request_no=request_no,
                supplier=supplier,
                title=title,
                action_required=action,
                source_ref=source_ref,
            )
        )

    for book in sorted(obligation_books, key=lambda b: b.contract_no):
        schedule = book.resolve(as_of)
        for pending_ver in schedule.pending_versions:
            add_todo(
                "supplement_confirm",
                "medium",
                f"合同 {book.contract_no} 存在待人工确认版本 {pending_ver}",
                "核对条款页码与原文引文后执行人工确认或撤销；未确认前不影响正式额度。",
                contract_no=book.contract_no,
                supplier=book.supplier,
                source_ref=f"{book.contract_no}:{pending_ver}",
            )
        for conflict in schedule.conflicts:
            add_todo(
                "contract_evidence",
                "high",
                f"合同 {book.contract_no} 条款冲突或缺证（{conflict.doc_version}）",
                conflict.message,
                contract_no=book.contract_no,
                supplier=book.supplier,
                source_ref=f"{book.contract_no}:{conflict.doc_version}",
            )
        if not schedule.has_confirmed_baseline or schedule.effective_total_amount is None:
            continue
        for item in schedule.active_obligations:
            ob = item.obligation
            ev = ob.evidence
            if ob.trigger is PaymentTrigger.MONTHLY:
                m_eval = evaluate_monthly_obligation(
                    item, schedule.superseded_obligations, schedule.effective_total_amount, as_of
                )
                if m_eval.reliable:
                    if schedule.effective_total_amount.currency != currency:
                        continue
                    for inst in m_eval.installments:
                        bucket, days_left = _classify_bucket(inst.due_on, as_of, upcoming_days)
                        cap_note = f"（单期上限 {inst.cap_amount:.2f}）" if inst.cap_amount is not None else ""
                        node_item = CalendarNodeItem(
                            contract_no=book.contract_no,
                            supplier=book.supplier,
                            node_id=f"{ob.node_id}-M{inst.period_index:02d}",
                            label=f"{ob.label} 第{inst.period_index}期",
                            stage=ob.stage,
                            doc_version=inst.source_doc_version,
                            amount=Money(amount=inst.effective_amount, currency=currency),
                            due_on=inst.due_on,
                            bucket=bucket,
                            days_until_due=days_left,
                            clause_no=ev.clause_no if ev else None,
                            page=ev.page if ev else None,
                            quote=ev.quote if ev else None,
                            trigger_note=f"按月第{inst.period_index}期（基准 {inst.period_date} + {ob.days_after_trigger} 天，计划 {inst.planned_amount:.2f}{cap_note}）",
                        )
                        if bucket == "due":
                            due_nodes.append(node_item)
                        elif bucket == "upcoming":
                            upcoming_nodes.append(node_item)
                        else:
                            other_nodes.append(node_item)
                    continue
                add_todo(
                    "contract_evidence",
                    "medium",
                    f"合同 {book.contract_no} 月付节点 {ob.node_id} 缺少月度起止锚点",
                    m_eval.reason,
                    contract_no=book.contract_no,
                    supplier=book.supplier,
                    source_ref=f"{book.contract_no}:{ob.node_id}",
                )
            amt = item.resolved_amount or ob.resolved_amount(schedule.effective_total_amount)
            if amt.currency != currency:
                continue
            due_on, note = _resolve_node_due_date(
                ob,
                effective_from=item.effective_from,
                receipt_date=receipts.get(book.contract_no),
                invoice_date=invoices.get(book.contract_no),
            )
            bucket, days_left = _classify_bucket(due_on, as_of, upcoming_days)
            node_item = CalendarNodeItem(
                contract_no=book.contract_no,
                supplier=book.supplier,
                node_id=ob.node_id,
                label=ob.label,
                stage=ob.stage,
                doc_version=item.source_doc_version,
                amount=amt,
                due_on=due_on,
                bucket=bucket,
                days_until_due=days_left,
                clause_no=ev.clause_no if ev else None,
                page=ev.page if ev else None,
                quote=ev.quote if ev else None,
                trigger_note=note,
            )
            if bucket == "due":
                due_nodes.append(node_item)
            elif bucket == "upcoming":
                upcoming_nodes.append(node_item)
            else:
                other_nodes.append(node_item)

    # 3. 供应商账户风险（SG-04）
    account_risks: list[AccountRiskItem] = []
    for pbook in sorted(payee_books, key=lambda b: b.supplier):
        active = pbook.effective(as_of)
        pending = [r for r in pbook.records if r.status == "pending" and r.submitted_on <= as_of]
        if active is None:
            expired_prev = [
                r for r in pbook.records
                if r.status == "approved" and r.decided_on and r.decided_on <= as_of
                and r.effective_to and r.effective_to < as_of
            ]
            if expired_prev:
                last = max(expired_prev, key=lambda r: r.version)
                detail = f"供应商 {pbook.supplier} 备案 v{last.version} 已于 {last.effective_to} 到期，当前无有效账户备案"
                account_risks.append(
                    AccountRiskItem(
                        supplier=pbook.supplier,
                        risk_kind="expired",
                        severity="high",
                        detail=detail,
                        effective_version=None,
                        effective_to=last.effective_to,
                    )
                )
                add_todo("payee_account", "high", f"供应商 {pbook.supplier} 收款账户备案已过期", detail, supplier=pbook.supplier, source_ref=f"payee:{pbook.supplier}")
            elif pending:
                detail = f"供应商 {pbook.supplier} 首笔账户备案待审批，审核日尚无有效备案"
                account_risks.append(AccountRiskItem(supplier=pbook.supplier, risk_kind="pending_approval", severity="high", detail=detail))
                add_todo("payee_account", "high", f"供应商 {pbook.supplier} 账户备案待审批", detail, supplier=pbook.supplier, source_ref=f"payee:{pbook.supplier}")
            else:
                detail = f"供应商 {pbook.supplier} 审核日 {as_of} 无有效收款账户备案"
                account_risks.append(AccountRiskItem(supplier=pbook.supplier, risk_kind="missing_registration", severity="high", detail=detail))
                add_todo("payee_account", "high", f"补齐供应商 {pbook.supplier} 账户备案", detail, supplier=pbook.supplier, source_ref=f"payee:{pbook.supplier}")
        else:
            if active.effective_to is not None and 0 <= (active.effective_to - as_of).days <= upcoming_days:
                detail = f"供应商 {pbook.supplier} 有效备案 v{active.version} 将于 {active.effective_to} 到期，请提前复核续备"
                account_risks.append(
                    AccountRiskItem(
                        supplier=pbook.supplier,
                        risk_kind="expiring_soon",
                        severity="medium",
                        detail=detail,
                        effective_version=active.version,
                        effective_to=active.effective_to,
                    )
                )
                add_todo("payee_account", "medium", f"供应商 {pbook.supplier} 账户备案即将到期", detail, supplier=pbook.supplier, source_ref=f"payee:v{active.version}")
            if pending:
                detail = f"供应商 {pbook.supplier} 存在待审批换号申请（当前仍以 v{active.version} 为准）"
                account_risks.append(
                    AccountRiskItem(
                        supplier=pbook.supplier,
                        risk_kind="pending_approval",
                        severity="medium",
                        detail=detail,
                        effective_version=active.version,
                        effective_to=active.effective_to,
                    )
                )
                add_todo("payee_account", "medium", f"核实供应商 {pbook.supplier} 待审批账户变更", detail, supplier=pbook.supplier, source_ref=f"payee:pending")

    # 4. 审核报告中的暂缓申请与待补事项（同一合同+申请只看最新一次审核结果；暂缓绝不计入已承诺支出）
    latest_reports: dict[tuple[str, str], Mapping[str, Any]] = {}
    for idx, rep in enumerate(reports):
        if rep.get("mode") in ("sample", "demo"):
            continue
        rep_day_raw = rep.get("as_of")
        if rep_day_raw:
            try:
                if date.fromisoformat(str(rep_day_raw)) > as_of:
                    continue
            except ValueError:
                pass
        cno = _source_field(rep, "contract", "contract_no") or (rep.get("ledger") or {}).get("contract") or (rep.get("obligation_review") or {}).get("contract_no") or str(rep.get("case_id") or f"R-{idx}")
        rno = _source_field(rep, "payment_request", "request_no") or (rep.get("budget_review") or {}).get("request_no") or str(rep.get("case_id") or f"REQ-{idx}")
        latest_reports[(cno, rno)] = rep

    held_requests: list[HeldRequestItem] = []
    for (cno, rno), rep in sorted(latest_reports.items()):
        if rep.get("can_pay", False):
            continue
        if (cno, rno) in active_ledger_keys:
            # 若后续已进入正式账本，不再当作暂缓申请重复统计
            continue
        findings = [f for f in (rep.get("findings") or []) if f.get("code") != "normal"]
        supplier = _source_field(rep, "contract", "supplier_name") or str(rep.get("supplier") or "未注明供应商")
        req_amt = (
            _money_or_none(_source_field(rep, "payment_request", "requested_amount"), currency)
            or _money_or_none((rep.get("ledger") or {}).get("requested"), currency)
            or _money_or_none((rep.get("budget_review") or {}).get("requested_amount"), currency)
            or _money_or_none(rep.get("requested_amount"), currency)
        )
        if req_amt is None:
            pt_f = next((f for f in findings if f.get("code") == "payment_term_violation"), None)
            req_amt = _money_or_none(pt_f.get("actual") if pt_f else None, currency) or Money(amount=Decimal("0.00"), currency=currency)

        ob_rev = rep.get("obligation_review") or {}
        due_amt = _money_or_none(ob_rev.get("due_amount"), currency) or _money_or_none(rep.get("due_amount"), currency)
        in_flight_amt = (
            _money_or_none(ob_rev.get("committed_in_flight"), currency)
            or _money_or_none((rep.get("ledger") or {}).get("in_flight"), currency)
            or (Money(amount=in_flight_by_contract[cno], currency=currency) if cno in in_flight_by_contract else None)
        )
        avail_due = _money_or_none(ob_rev.get("remaining_due"), currency)
        overage = None
        pt_finding = next((f for f in findings if f.get("code") == "payment_term_violation"), None)
        if pt_finding:
            if avail_due is None:
                avail_due = _money_or_none(pt_finding.get("expected"), currency)
            overage = _money_or_none(pt_finding.get("delta"), currency)
            if overage is None and avail_due is not None and req_amt.amount > avail_due.amount:
                overage = Money(amount=q2(req_amt.amount - avail_due.amount), currency=currency)

        codes = tuple(sorted({str(f.get("code")) for f in findings if f.get("code")}))
        reasons = tuple(str(f.get("message")) for f in findings if f.get("message"))
        rep_as_of = date.fromisoformat(str(rep["as_of"])) if rep.get("as_of") else as_of
        held_requests.append(
            HeldRequestItem(
                report_id=rep.get("report_id"),
                case_id=str(rep.get("case_id") or rno),
                contract_no=cno,
                request_no=rno,
                supplier=supplier,
                as_of=rep_as_of,
                requested_amount=req_amt,
                due_amount=due_amt,
                in_flight_amount=in_flight_amt,
                available_due_amount=avail_due,
                overage_amount=overage,
                disposition=str(rep.get("disposition") or "manual"),
                hold_codes=codes,
                hold_reasons=reasons,
                included_in_committed=False,
            )
        )

        # 按暂缓原因自动生成精准待补事项与账户风险
        for f in findings:
            code = f.get("code")
            field = f.get("field") or f.get("field_path") or ""
            msg = str(f.get("message") or "")
            if code == "payment_term_violation":
                over_txt = f"超出当期可用额度 {overage.amount:.2f} 元" if overage else "超出当期到期额度"
                add_todo(
                    "over_due_quota",
                    "high",
                    f"暂缓申请 {rno}（合同 {cno}）：{over_txt}",
                    f"核对下一期验收依据或补充协议后再审；暂缓申请 {req_amt.amount:.2f} 元未计入已承诺支出。详情：{msg}",
                    contract_no=cno,
                    request_no=rno,
                    supplier=supplier,
                    source_ref=str(rep.get("report_id") or rep.get("case_id") or rno),
                )
            elif code == "missing_acceptance":
                add_todo(
                    "acceptance_missing",
                    "high",
                    f"补齐验收记录（合同 {cno} / 申请 {rno}）",
                    f"补齐有效收货验收单后重新审核。详情：{msg}",
                    contract_no=cno,
                    request_no=rno,
                    supplier=supplier,
                    source_ref=str(rep.get("report_id") or rno),
                )
            elif code == "payee_mismatch" or field == "payment_request.payee_account":
                account_risks.append(
                    AccountRiskItem(
                        supplier=supplier,
                        contract_no=cno,
                        risk_kind="mismatch_blocked",
                        severity="high",
                        detail=f"申请 {rno} 账户核对未通过：{msg}",
                    )
                )
                add_todo(
                    "payee_account",
                    "high",
                    f"核实收款账户与授权变更（{supplier} / {rno}）",
                    msg,
                    contract_no=cno,
                    request_no=rno,
                    supplier=supplier,
                    source_ref=str(rep.get("report_id") or rno),
                )
            elif field == "budget.admission":
                add_todo(
                    "budget",
                    "high",
                    f"预算准入不足（合同 {cno} / 申请 {rno}）",
                    f"预算与合同额度独立核算，请核对预算余额、期间或释放闲置预占。详情：{msg}",
                    contract_no=cno,
                    request_no=rno,
                    supplier=supplier,
                    source_ref=str(rep.get("report_id") or rno),
                )
            elif field == "history.records":
                add_todo(
                    "ledger_missing",
                    "high",
                    f"补充当日完整付款账本（申请 {rno}）",
                    msg,
                    contract_no=cno,
                    request_no=rno,
                    supplier=supplier,
                    source_ref=str(rep.get("report_id") or rno),
                )
            elif code not in ("data_incomplete", "normal"):
                add_todo(
                    "general_remediation",
                    "medium",
                    f"核查暂缓异常 {code}（合同 {cno} / 申请 {rno}）",
                    msg,
                    contract_no=cno,
                    request_no=rno,
                    supplier=supplier,
                    source_ref=str(rep.get("report_id") or rno),
                )

    # 5. 预算占用摘要（SG-06，独立列示）
    budget_items: list[BudgetSummaryItem] = []
    if budget_book is not None:
        for bal in budget_book.all_balances(as_of=as_of):
            budget_items.append(
                BudgetSummaryItem(
                    budget_id=bal.budget.budget_id,
                    scope_kind=bal.budget.scope_kind,
                    label=bal.budget.label,
                    period=bal.budget.period,
                    active_on_day=bal.budget.covers_day(as_of),
                    limit_amount=bal.limit_amount,
                    reserved_amount=bal.reserved_amount,
                    committed_amount=bal.committed_amount,
                    available_amount=bal.available_amount,
                )
            )

    due_total = Money(amount=q2(sum((n.amount.amount for n in due_nodes), Decimal("0.00"))), currency=currency)
    upcoming_total = Money(amount=q2(sum((n.amount.amount for n in upcoming_nodes), Decimal("0.00"))), currency=currency)
    held_total = Money(amount=q2(sum((h.requested_amount.amount for h in held_requests), Decimal("0.00"))), currency=currency)

    notes = [
        "合同到期额度、预算占用与账本已承诺支出分别核算，不能相互替代。",
        "被暂缓或阻断的付款申请仅列于暂缓清单与待补事项，绝不计入已承诺支出。",
    ]
    if ledger_history is None or not ledger_history.available:
        notes.append("当前未接入当日有效付款账本，已付、在途与已承诺支出按 0.00 展示，请先导入完整账本。")

    due_nodes.sort(key=lambda n: (n.due_on or date.max, n.contract_no, n.node_id))
    upcoming_nodes.sort(key=lambda n: (n.due_on or date.max, n.contract_no, n.node_id))
    other_nodes.sort(key=lambda n: (n.due_on or date.max, n.contract_no, n.node_id))

    return PaymentCalendarSnapshot(
        as_of=as_of,
        upcoming_days=upcoming_days,
        currency=currency,
        due_total=due_total,
        upcoming_total=upcoming_total,
        paid_amount=Money(amount=paid_sum, currency=currency),
        in_flight_amount=Money(amount=in_flight_sum, currency=currency),
        committed_outflow=committed_outflow,
        held_amount=held_total,
        due_nodes=tuple(due_nodes),
        upcoming_nodes=tuple(upcoming_nodes),
        other_nodes=tuple(other_nodes),
        held_requests=tuple(held_requests),
        account_risks=tuple(account_risks),
        todos=tuple(todos),
        budgets=tuple(budget_items),
        notes=tuple(notes),
    )


__all__ = ["build_payment_calendar"]
