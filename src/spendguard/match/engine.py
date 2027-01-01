"""匹配引擎：纯函数、Decimal、不调用任何模型。

输入 `DocumentSet` + 历史账本，输出 `Verdict`（一组 Finding）。

约定：
- 每个检测器只负责一类异常，顺序与 `anomaly.py` 的 priority 一致；
- **不短路**：一次审核可能同时命中多类，全部返回；
- 阈值一律从矩阵读取（`default_config()`），引擎里不许写魔法数字；
- 严重度可以在容差内降级（如金额差 0.01 降为 WARN），但**默认值只在矩阵里定义**。
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field

from ..contracts import (
    Disposition,
    DocumentSet,
    Finding,
    History,
    PaymentTrigger,
    Severity,
    Verdict,
    q2,
)
from ..contracts.budgets import BudgetBook, BudgetContext
from ..contracts.obligations import ContractObligationBook
from ..contracts.payees import PayeeBook
from .anomaly import AnomalyCode, spec
from .budget import review_budget
from .coverage import RuleCheck, scope
from .line_match import analyze_lines
from .obligations import ObligationReview, review_obligations
from .payee import review_payee
from .schedule import evaluate_monthly_term, term_effective_amount
from .split import SplitRequest, SplitWindow, payment_evidence, split_window


class MatchConfig(BaseModel):
    """阈值配置。默认值全部来自异常矩阵，避免两处漂移。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    abs_amount_tolerance: Decimal = Field(gt=0)
    rel_amount_tolerance: Decimal = Field(gt=0)
    tax_rate_tolerance: Decimal = Field(ge=0)
    qty_tolerance: Decimal = Field(ge=0)
    duplicate_window_days: int = Field(ge=1)
    split_approval_line: Decimal = Field(gt=0)
    split_window_days: int = Field(ge=1)


def default_config() -> MatchConfig:
    split = spec(AnomalyCode.SPLIT_PAYMENT).thresholds
    return MatchConfig(
        abs_amount_tolerance=Decimal(spec(AnomalyCode.AMOUNT_MISMATCH).thresholds["abs_tolerance"]),
        rel_amount_tolerance=Decimal(spec(AnomalyCode.AMOUNT_MISMATCH).thresholds["rel_tolerance"]),
        tax_rate_tolerance=Decimal(spec(AnomalyCode.TAX_RATE_MISMATCH).thresholds["tolerance"]),
        qty_tolerance=Decimal(spec(AnomalyCode.QTY_MISMATCH).thresholds["tolerance"]),
        duplicate_window_days=int(Decimal(spec(AnomalyCode.DUPLICATE_PAYMENT).thresholds["window_days"])),
        split_approval_line=Decimal(split["approval_line"]),
        split_window_days=int(Decimal(split["window_days"])),
    )


def _mk(
    code: AnomalyCode,
    *,
    field_path: str,
    message: str,
    severity: Severity | None = None,
    disposition: Disposition | None = None,
    expected: str | None = None,
    actual: str | None = None,
    delta: str | None = None,
    clause_no: str | None = None,
    evidence: tuple[str, ...] = (),
) -> Finding:
    s = spec(code)
    return Finding(
        code=code.value,
        severity=severity or s.default_severity,
        disposition=disposition or s.disposition,
        field_path=field_path,
        expected=expected,
        actual=actual,
        delta=delta,
        clause_no=clause_no,
        evidence=evidence,
        message=message,
    )


# ---------------------------------------------------------------- 检测器


def _detect_supplier(ds: DocumentSet, hist: History, cfg: MatchConfig) -> list[Finding]:
    ref = ds.contract.supplier
    out: list[Finding] = []
    for path, party in (
        ("invoice.seller", ds.invoice.seller),
        ("purchase_order.supplier", ds.purchase_order.supplier),
    ):
        if not party.same_as(ref):
            out.append(
                _mk(
                    AnomalyCode.SUPPLIER_MISMATCH,
                    field_path=path,
                    expected=ref.name,
                    actual=party.name,
                    message=f"供应商主体不一致：{party.name} ≠ 合同主体 {ref.name}",
                    evidence=(ds.contract.doc_id,),
                )
            )
    return out


def _detect_currency(ds: DocumentSet, hist: History, cfg: MatchConfig) -> list[Finding]:
    base = ds.contract.total_amount.currency
    fields = {
        "invoice.amount_incl_tax.currency": ds.invoice.amount_incl_tax.currency,
        "purchase_order.total_amount.currency": ds.purchase_order.total_amount.currency,
        "payment_request.requested_amount.currency": ds.payment_request.requested_amount.currency,
    }
    bad = {k: v for k, v in fields.items() if v != base}
    if not bad:
        return []
    path, actual = next(iter(bad.items()))
    return [
        _mk(
            AnomalyCode.CURRENCY_MISMATCH,
            field_path=path,
            expected=base,
            actual=actual,
            message=f"币种不一致：合同 {base}，{', '.join(f'{k}={v}' for k, v in bad.items())}",
        )
    ]


def _detect_contract_expired(ds: DocumentSet, hist: History, cfg: MatchConfig) -> list[Finding]:
    c, inv = ds.contract, ds.invoice
    grace = int(Decimal(spec(AnomalyCode.CONTRACT_EXPIRED).thresholds["grace_days"]))
    if inv.issued_on < c.effective_from:
        return [
            _mk(
                AnomalyCode.CONTRACT_EXPIRED,
                field_path="contract.effective_from",
                expected=str(c.effective_from),
                actual=str(inv.issued_on),
                message=f"开票日 {inv.issued_on} 早于合同生效日 {c.effective_from}",
            )
        ]
    if c.effective_to is not None and inv.issued_on > c.effective_to + timedelta(days=grace):
        return [
            _mk(
                AnomalyCode.CONTRACT_EXPIRED,
                field_path="contract.effective_to",
                expected=str(c.effective_to),
                actual=str(inv.issued_on),
                message=f"开票日 {inv.issued_on} 晚于合同失效日 {c.effective_to}",
            )
        ]
    return []


def _detect_time_order(ds: DocumentSet, hist: History, cfg: MatchConfig) -> list[Finding]:
    inv = ds.invoice
    receipts = ds.all_goods_receipts()
    for gr in receipts:
        if inv.issued_on < gr.received_on:
            return [
                _mk(
                    AnomalyCode.TIME_ORDER_VIOLATION,
                    field_path="invoice.issued_on",
                    expected=f">= {gr.received_on}",
                    actual=str(inv.issued_on),
                    message=f"开票日 {inv.issued_on} 早于收货日 {gr.received_on}（先票后货需合同支持）",
                )
            ]
    # 收货早于下单 = 补单/倒签，常见于先干活后补流程
    for gr in receipts:
        if gr.received_on < ds.purchase_order.created_on:
            return [
                _mk(
                    AnomalyCode.TIME_ORDER_VIOLATION,
                    field_path="purchase_order.created_on",
                    expected=f"<= {gr.received_on}",
                    actual=str(ds.purchase_order.created_on),
                    message=(
                        f"收货日 {gr.received_on} 早于订单创建日 {ds.purchase_order.created_on}（先收货后补单）"
                    ),
                )
            ]
    later = [d for d in ds.documents() if d.issued_on > ds.as_of]
    if later:
        d = later[0]
        return [
            _mk(
                AnomalyCode.TIME_ORDER_VIOLATION,
                field_path=f"{d.doc_id}.issued_on",
                expected=f"<= {ds.as_of}",
                actual=str(d.issued_on),
                message=f"单据 {d.doc_id} 的日期 {d.issued_on} 晚于审核时点 {ds.as_of}",
            )
        ]
    return []


def _payment_state(status: str) -> str:
    return {"paid": "存在已付款记录", "in_flight": "有付款申请在途，尚未确认付出"}.get(status, "有历史申请，状态待核实")


def _detect_duplicate(ds: DocumentSet, hist: History, cfg: MatchConfig) -> list[Finding]:
    nos = ds.payment_request.invoice_nos
    # 先查"本次申请内部"重复：账本可能延迟，但请求自己就矛盾
    if len(set(nos)) < len(nos):
        dup = sorted({n for n in nos if nos.count(n) > 1})
        return [
            _mk(
                AnomalyCode.DUPLICATE_PAYMENT,
                field_path="payment_request.invoice_nos",
                expected="每张发票只出现一次",
                actual=f"{len(nos)} 条记录含重复：{dup}",
                message=f"同一发票在本次申请内重复出现：{dup}",
            )
        ]
    # 重试已入账的申请不能再次放行，即使换了发票或超出发票查重窗口。
    for record in hist.records:
        if (record.paid_on <= ds.as_of and record.contract_no in (None, ds.contract.contract_no)
                and record.request_no == ds.payment_request.request_no):
            return [_mk(
                AnomalyCode.DUPLICATE_PAYMENT,
                field_path="payment_request.request_no",
                message=f"本合同申请 {record.request_no} {_payment_state(record.status)}",
                evidence=(record.request_no,),
            )]
    hits = hist.duplicated(nos, ds.as_of, cfg.duplicate_window_days)
    if not hits:
        return []
    h = hits[0]
    return [
        _mk(
            AnomalyCode.DUPLICATE_PAYMENT,
            field_path="payment_request.invoice_nos",
            expected="未付",
            actual=f"{h.status} @ {h.paid_on}",
            message=f"发票 {h.invoice_no} 在 {cfg.duplicate_window_days} 天窗口内{_payment_state(h.status)}",
            evidence=(h.request_no,) if h.request_no else (),
        )
    ]


def _detect_missing_acceptance(ds: DocumentSet, hist: History, cfg: MatchConfig) -> list[Finding]:
    if not ds.contract.requires_acceptance:
        return []
    receipts = ds.all_goods_receipts()
    total_accepted = sum((gr.total_accepted for gr in receipts), Decimal("0"))
    if not receipts or total_accepted == 0:
        clause = next((c for c in ds.contract.clauses if c.kind.value == "acceptance"), None)
        return [
            _mk(
                AnomalyCode.MISSING_ACCEPTANCE,
                field_path="goods_receipt",
                expected="验收记录",
                actual="无" if not receipts else "实收 0",
                clause_no=clause.clause_no if clause else None,
                message="合同要求验收，但无有效验收记录",
            )
        ]
    return []


def _detect_qty(ds: DocumentSet, hist: History, cfg: MatchConfig) -> list[Finding]:
    return list(analyze_lines(ds, cfg).findings)


def _detect_amount(ds: DocumentSet, hist: History, cfg: MatchConfig) -> list[Finding]:
    po_amount = ds.purchase_order.total_amount.amount
    if ds.allow_partial_fulfillment and ds.all_goods_receipts():
        summary = analyze_lines(ds, cfg)
        if summary.expected_partial_amount is not None:
            po_amount = min(po_amount, summary.expected_partial_amount)
    inv_amount = ds.invoice.amount_incl_tax.amount
    diff = inv_amount - po_amount
    abs_diff = abs(diff)
    if abs_diff == 0:
        return []
    rel = abs_diff / po_amount if po_amount else Decimal("1")
    base = dict(
        field_path="invoice.amount_incl_tax",
        expected=str(po_amount),
        actual=str(inv_amount),
        delta=str(diff),
    )
    if abs_diff <= cfg.abs_amount_tolerance and rel <= cfg.rel_amount_tolerance:
        return [
            _mk(
                AnomalyCode.AMOUNT_MISMATCH,
                severity=Severity.WARN,
                disposition=Disposition.PASS,
                message=f"分币级差异 {diff}（≤{cfg.abs_amount_tolerance}），允许通过并备注",
                **base,
            )
        ]
    return [_mk(AnomalyCode.AMOUNT_MISMATCH, message=f"金额不符：发票 {inv_amount}，订单 {po_amount}，差 {diff}", **base)]


def _detect_tax_rate(ds: DocumentSet, hist: History, cfg: MatchConfig) -> list[Finding]:
    c_rate = ds.contract.tax_rate
    i_rate = ds.invoice.tax_rate
    if c_rate is None:
        return []
    if abs(c_rate - i_rate) <= cfg.tax_rate_tolerance:
        return []
    clause = next((c for c in ds.contract.clauses if c.kind.value == "invoice"), None)
    return [
        _mk(
            AnomalyCode.TAX_RATE_MISMATCH,
            field_path="invoice.tax_rate",
            expected=str(c_rate),
            actual=str(i_rate),
            delta=str(i_rate - c_rate),
            clause_no=clause.clause_no if clause else None,
            message=f"税率不符：合同 {c_rate}，发票 {i_rate}",
        )
    ]


def _detect_cumulative(ds: DocumentSet, hist: History, cfg: MatchConfig) -> list[Finding]:
    total = ds.contract.total_amount.amount
    committed = hist.committed_amount(exclude_request=ds.payment_request.request_no)
    requested = ds.payment_request.requested_amount.amount
    projected = committed + requested
    if projected - total <= cfg.abs_amount_tolerance:
        return []
    return [
        _mk(
            AnomalyCode.CUMULATIVE_OVER_CONTRACT,
            field_path="payment_request.requested_amount",
            expected=str(total),
            actual=str(projected),
            delta=str(projected - total),
            message=f"累计超合同额：已占用 {committed} + 本次 {requested} = {projected} > {total}",
        )
    ]


def due_amount(ds: DocumentSet) -> Decimal:
    """按付款条件计算截至 as_of 的应付额度（与付款日历共用 schedule.py 口径）。

    ADVANCE：始终应付；
    DELIVERY / ACCEPTANCE：有有效收货单且 收货日 + 天数 <= as_of 时应付；
    INVOICE：开票日 + 天数 <= as_of 时应付；
    FIXED_DATE：锚点日期 + 天数 <= as_of 时应付（锚点缺失则不计，避免凭空给额度）；
    MONTHLY：具备可靠起止锚点或期数时按自然月尾差精确展开，缺锚点时不自动增加额度。
    """
    total = ds.contract.total_amount.amount
    receipts = ds.all_goods_receipts()
    latest_gr_date = (
        max(g.received_on for g in receipts)
        if receipts and sum((g.total_accepted for g in receipts), Decimal("0")) > 0
        else None
    )
    accrued = Decimal("0")
    for t in ds.contract.payment_terms:
        if t.trigger is PaymentTrigger.MONTHLY:
            m_eval = evaluate_monthly_term(t, total, ds.as_of)
            if m_eval.reliable:
                accrued += m_eval.due_amount
            continue
        amt = term_effective_amount(t, total)
        if t.trigger is PaymentTrigger.ADVANCE:
            accrued += amt
        elif t.trigger in (PaymentTrigger.DELIVERY, PaymentTrigger.ACCEPTANCE):
            if latest_gr_date is not None and latest_gr_date + timedelta(days=t.days_after_trigger) <= ds.as_of:
                accrued += amt
        elif t.trigger is PaymentTrigger.INVOICE:
            if ds.invoice.issued_on + timedelta(days=t.days_after_trigger) <= ds.as_of:
                accrued += amt
        elif t.trigger is PaymentTrigger.FIXED_DATE:
            if t.anchor_date is not None and t.anchor_date + timedelta(days=t.days_after_trigger) <= ds.as_of:
                accrued += amt
    return q2(min(accrued, total))


def _detect_payment_term(ds: DocumentSet, hist: History, cfg: MatchConfig) -> list[Finding]:
    requested = ds.payment_request.requested_amount.amount
    due = due_amount(ds)
    # 全额已到期时，纯粹由历史占用造成的总额超限只报累计超合同额。
    if due == ds.contract.total_amount.amount and requested <= due + cfg.abs_amount_tolerance:
        return []
    committed = hist.committed_amount(exclude_request=ds.payment_request.request_no)
    remaining = max(Decimal("0.00"), due - committed)
    if requested + committed - due <= cfg.abs_amount_tolerance:
        return []
    return [
        _mk(
            AnomalyCode.PAYMENT_TERM_VIOLATION,
            field_path="payment_request.requested_amount",
            expected=str(remaining),
            actual=str(requested),
            delta=str(requested - remaining),
            clause_no=next((c.clause_no for c in ds.contract.clauses if c.kind.value == "payment"), None),
            message=(f"付款条件不符：截至 {ds.as_of} 累计应付 {due}，已占用 {committed}，"
                     f"剩余 {remaining}，本次申请 {requested}"),
        )
    ]


def _detect_buyer(ds: DocumentSet, hist: History, cfg: MatchConfig) -> list[Finding]:
    """发票抬头必须是合同甲方：抬头错了，票不能抵扣，钱还可能付错主体。"""
    inv, con = ds.invoice.buyer, ds.contract.buyer
    if inv.same_as(con):
        return []
    return [
        _mk(
            AnomalyCode.BUYER_MISMATCH,
            field_path="invoice.buyer",
            expected=con.name,
            actual=inv.name,
            message=f"发票购买方与合同甲方不一致：{inv.name} ≠ {con.name}",
        )
    ]


def _detect_over_invoice(ds: DocumentSet, hist: History, cfg: MatchConfig) -> list[Finding]:
    """本次申请不得超出发票价税合计。"""
    invoice_amount = ds.invoice.amount_incl_tax.amount
    requested = ds.payment_request.requested_amount.amount
    diff = requested - invoice_amount
    if diff <= cfg.abs_amount_tolerance:
        return []
    return [
        _mk(
            AnomalyCode.OVER_INVOICE_AMOUNT,
            field_path="payment_request.requested_amount",
            expected=str(invoice_amount),
            actual=str(requested),
            delta=str(diff),
            message=f"付款申请 {requested} 超过发票价税合计 {invoice_amount}，多出 {diff}",
        )
    ]


def assess_split_payment(ds: SplitRequest, history: History, cfg: MatchConfig) -> tuple[SplitWindow, tuple[Finding, ...]]:
    """Stand-alone review of a single rule, using the same evidence and threshold as the full engine."""
    window = split_window(ds, history, cfg)
    return window, tuple(_detect_split_payment(ds, window, cfg))


def _detect_split_payment(ds: DocumentSet | SplitRequest, hist: History | SplitWindow, cfg: MatchConfig) -> list[Finding]:
    """同一供应商跨合同小额累计达线时暂缓，交人工核对审批依据。"""
    window = hist if isinstance(hist, SplitWindow) else split_window(ds, hist, cfg)
    requested = ds.payment_request.requested_amount
    line = cfg.split_approval_line
    if requested.amount >= line:
        return []
    paid = window.subtotal("paid")
    pending = window.subtotal("in_flight")
    total = paid + pending + requested.amount
    rows = window.records
    if total < line and not window.unidentified:
        return []
    start = ds.as_of - timedelta(days=cfg.split_window_days)
    message = (
        f"同一供应商近 {cfg.split_window_days} 天（{start} 至 {ds.as_of}，含两端，{requested.currency}），"
        f"历史已付 {paid:.2f} + 在途 {pending:.2f} + 本次 {requested.amount:.2f} = {total:.2f}"
    )
    if total >= line:
        message += f"，达到审批线 {line}"
    else:
        # 无申请号的旧账本仍提示潜在风险，但不能把未去重的金额报成确定值。
        unknown_paid = window.subtotal("paid", unverified=True)
        unknown_pending = window.subtotal("in_flight", unverified=True)
        possible = total + unknown_paid + unknown_pending
        if possible < line:
            return []
        rows += window.unidentified
        message += (f"。另有缺申请号记录待核实（已付 {unknown_paid:.2f}、在途 {unknown_pending:.2f}），"
                    f"若均为独立申请，合计 {possible:.2f}，可能达到审批线 {line}")

    return [
        _mk(
            AnomalyCode.SPLIT_PAYMENT,
            field_path="payment_request.requested_amount",
            expected=f"< {line}",
            actual=str(total),
            delta=str(total - line) if total >= line else None,
            message=message + "，请人工复核是否拆分付款及审批依据",
            evidence=tuple(payment_evidence(r, ds.contract.contract_no) for r in rows),
        )
    ]


def _detect_payee(ds: DocumentSet, hist: History, cfg: MatchConfig) -> list[Finding]:
    """收款账户必须与合同一致——账户变更诈骗是单笔损失最大的一类。"""
    agreed = ds.contract.payee_account
    actual = ds.payment_request.payee_account
    if agreed is None or actual is None:
        return []  # 缺一侧不判，交给批次 4 的软校验报"数据不完整"
    if agreed.same_as(actual):
        return []
    return [
        _mk(
            AnomalyCode.PAYEE_MISMATCH,
            field_path="payment_request.payee_account",
            expected=f"{agreed.bank_name} {agreed.masked}",
            actual=f"{actual.bank_name} {actual.masked}",
            message=(
                f"收款账户与合同不一致：合同为 {agreed.bank_name} {agreed.masked}，"
                f"本次打款为 {actual.bank_name} {actual.masked}"
            ),
        )
    ]


# 顺序与矩阵 priority 一致
DETECTORS = {
    AnomalyCode.SUPPLIER_MISMATCH: _detect_supplier,
    AnomalyCode.CURRENCY_MISMATCH: _detect_currency,
    AnomalyCode.CONTRACT_EXPIRED: _detect_contract_expired,
    AnomalyCode.TIME_ORDER_VIOLATION: _detect_time_order,
    AnomalyCode.DUPLICATE_PAYMENT: _detect_duplicate,
    AnomalyCode.MISSING_ACCEPTANCE: _detect_missing_acceptance,
    AnomalyCode.QTY_MISMATCH: _detect_qty,
    AnomalyCode.AMOUNT_MISMATCH: _detect_amount,
    AnomalyCode.TAX_RATE_MISMATCH: _detect_tax_rate,
    AnomalyCode.CUMULATIVE_OVER_CONTRACT: _detect_cumulative,
    AnomalyCode.PAYMENT_TERM_VIOLATION: _detect_payment_term,
    AnomalyCode.BUYER_MISMATCH: _detect_buyer,
    AnomalyCode.OVER_INVOICE_AMOUNT: _detect_over_invoice,
    AnomalyCode.SPLIT_PAYMENT: _detect_split_payment,
    AnomalyCode.PAYEE_MISMATCH: _detect_payee,
}


def resolve_history(ds: DocumentSet, history: History | None) -> History:
    """兼容原单笔全额样例的默认空账本。分期或仅部分到期时须显式提供账本。"""
    if history is not None:
        return history
    terms = ds.contract.payment_terms
    return History(available=len(terms) == 1 and terms[0].ratio == 1)


def evaluate(
    ds: DocumentSet,
    history: History | None = None,
    config: MatchConfig | None = None,
    *,
    payees: PayeeBook | None = None,
    obligations: ContractObligationBook | None = None,
    budgets: BudgetBook | None = None,
    budget_context: BudgetContext | None = None,
) -> Verdict:
    """跑完所有检测器，返回 Verdict。"""
    return evaluate_with_coverage(
        ds, history, config, payees=payees, obligations=obligations,
        budgets=budgets, budget_context=budget_context,
    )[0]


def evaluate_with_coverage(
    ds: DocumentSet,
    history: History | None = None,
    config: MatchConfig | None = None,
    *,
    payees: PayeeBook | None = None,
    obligations: ContractObligationBook | None = None,
    budgets: BudgetBook | None = None,
    budget_context: BudgetContext | None = None,
) -> tuple[Verdict, tuple[RuleCheck, ...]]:
    cfg = config or default_config()
    hist = resolve_history(ds, history)
    checks = []
    seen: dict[str, Finding] = {}
    try:
        ledger = hist.for_contract(ds.contract.contract_no, ds.contract.total_amount.currency, ds.as_of)
    except ValueError as exc:
        ledger = None
        issue = _mk(AnomalyCode.DATA_INVALID, field_path="history.records", message=f"{exc}，请人工复核")
        seen[issue.key()] = issue
    ob_review: ObligationReview | None = (
        review_obligations(ds, hist, ledger, obligations, cfg) if obligations is not None else None
    )
    if ob_review is not None and ob_review.applies:
        for f in ob_review.findings:
            seen.setdefault(f.key(), f)
    if budgets is not None:
        # 预算额度与合同额度独立核算，并行判定、互不替代。
        for f in review_budget(ds, budgets, budget_context).findings:
            seen.setdefault(f.key(), f)
    split = split_window(ds, hist, cfg)
    for code, detector in DETECTORS.items():
        if code == AnomalyCode.PAYEE_MISMATCH and payees is not None:
            review = review_payee(ds, payees)
            checks.append(RuleCheck(code=code.value, title=spec(code).title, status=review.status,
                                    reason=review.reason, hit=review.issue == code))
            if review.issue:
                finding = _mk(review.issue, field_path="payment_request.payee_account",
                              message=review.reason, evidence=(ds.contract.doc_id, ds.payment_request.doc_id))
                seen[finding.key()] = finding
            continue
        if ob_review is not None and ob_review.applies and code == AnomalyCode.CUMULATIVE_OVER_CONTRACT:
            hit = any(f.code == code.value for f in ob_review.findings)
            checks.append(RuleCheck(code=code.value, title=spec(code).title, status=ob_review.cumulative_status,
                                    reason=ob_review.cumulative_reason, hit=hit))
            continue
        if ob_review is not None and ob_review.applies and code == AnomalyCode.PAYMENT_TERM_VIOLATION:
            hit = any(f.code == code.value for f in ob_review.findings)
            checks.append(RuleCheck(code=code.value, title=spec(code).title, status=ob_review.term_status,
                                    reason=ob_review.term_reason, hit=hit))
            continue
        if ob_review is not None and ob_review.applies and code == AnomalyCode.MISSING_ACCEPTANCE:
            if not ob_review.requires_acceptance:
                checks.append(RuleCheck(code=code.value, title=spec(code).title,
                                        status="not_applicable", reason="已确认合同义务不要求验收", hit=False))
                continue
            receipts = ds.all_goods_receipts()
            total_acc = sum((g.total_accepted for g in receipts), Decimal("0"))
            hits = []
            if not receipts or total_acc == 0:
                first_clause = next((n.clause_no for n in ob_review.nodes if n.requires_acceptance and n.clause_no), None)
                hits = [_mk(
                    AnomalyCode.MISSING_ACCEPTANCE,
                    field_path="goods_receipt",
                    expected="验收记录",
                    actual="无" if not receipts else "实收 0",
                    clause_no=first_clause,
                    message="生效合同义务要求验收，但无有效验收记录",
                )]
            checks.append(RuleCheck(code=code.value, title=spec(code).title, status="checked", reason="", hit=bool(hits)))
            for f in hits:
                seen.setdefault(f.key(), f)
            continue
        # 查重和供应商拆分检查仍须跨合同检索，只有额度检查使用合同快照。
        context = ledger if detector in (_detect_cumulative, _detect_payment_term) else hist
        if code == AnomalyCode.SPLIT_PAYMENT:
            context = split
        status, reason = scope(code, ds, hist, cfg, ledger is not None, split=split)
        if code == AnomalyCode.PAYMENT_TERM_VIOLATION and ob_review is not None and ob_review.warnings:
            extra = "；".join(ob_review.warnings)
            reason = f"{reason}；{extra}" if reason else extra
        hits = detector(ds, context, cfg) if status in ("checked", "partial") and context is not None else []
        checks.append(RuleCheck(code=code.value, title=spec(code).title, status=status,
                                reason=reason, hit=bool(hits)))
        for f in hits:
            seen.setdefault(f.key(), f)

    findings = sorted(seen.values(), key=lambda f: spec(AnomalyCode(f.code)).priority)

    if not findings:
        findings = [
            _mk(
                AnomalyCode.NORMAL,
                field_path="document_set",
                message="已执行的检查未发现阻断项，详见检查范围",
                evidence=(ds.case_id,),
            )
        ]

    return Verdict(case_id=ds.case_id, findings=tuple(findings)), tuple(checks)
