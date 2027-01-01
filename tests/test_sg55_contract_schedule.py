"""SG-55：合同金额计划、尾差分配、月末/闰日钳位、补充协议生效区间与日历/审核同口径测试。"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from spendguard.contracts import (
    Contract,
    DocumentSet,
    GoodsReceipt,
    History,
    Invoice,
    LineItem,
    Money,
    PaidRecord,
    Party,
    PaymentRequest,
    PaymentTerm,
    PaymentTrigger,
    PurchaseOrder,
    ReceiptLine,
)
from spendguard.contracts.obligations import (
    ContractObligationBook,
    ContractVersionDoc,
    EvidenceRef,
    ObligationConfirmation,
    PaymentObligation,
    text_sha256,
)
from spendguard.match.anomaly import AnomalyCode
from spendguard.match.calendar import build_payment_calendar
from spendguard.match.engine import due_amount, evaluate_with_coverage
from spendguard.match.obligations import review_obligations
from spendguard.match.schedule import add_months_clamped, evaluate_monthly_obligation, split_installments

H = "b" * 64
BUYER = Party(name="合成买方有限公司")
SELLER = Party(name="合成服务有限公司")


def _ev(doc_version: str, quote: str, *, role: str = "main", page: int = 1) -> EvidenceRef:
    return EvidenceRef.build(
        source_file=f"{doc_version}.pdf",
        source_hash=H,
        doc_version=doc_version,
        doc_role=role,
        clause_no="第3条",
        page=page,
        quote=quote,
        verified=True,
    )


def _ds(
    *,
    as_of: date,
    total: str,
    requested: str,
    terms: tuple[PaymentTerm, ...],
    tax_rate: Decimal | None = Decimal("0.06"),
    received_on: date | None = None,
) -> DocumentSet:
    eff = date(2024, 1, 1)
    d = received_on or as_of
    amt = Money.of(total)
    inv_amt = Money.of(requested)
    rate = tax_rate if tax_rate is not None else Decimal("0.06")
    excl = Money.of((inv_amt.amount / (Decimal("1") + rate)).quantize(Decimal("0.01")))
    tax = inv_amt - excl
    con = Contract(
        doc_id="C-55",
        source_hash=H,
        issued_on=eff,
        contract_no="CT-55",
        supplier=SELLER,
        buyer=BUYER,
        signed_on=eff,
        effective_from=eff,
        total_amount=amt,
        tax_rate=tax_rate,
        payment_terms=terms,
        requires_acceptance=False,
    )
    po = PurchaseOrder(
        doc_id="PO-55",
        source_hash=H,
        issued_on=eff,
        po_no="PO-55",
        contract_no="CT-55",
        supplier=SELLER,
        buyer=BUYER,
        created_on=eff,
        total_amount=inv_amt,
        line_items=(LineItem(line_no=1, sku="SVC", quantity=Decimal("1"), unit_price=inv_amt),),
    )
    gr = GoodsReceipt(
        doc_id="GR-55",
        source_hash=H,
        issued_on=d,
        gr_no="GR-55",
        po_no="PO-55",
        contract_no="CT-55",
        received_on=d,
        lines=(ReceiptLine(line_no=1, sku="SVC", qty_ordered=Decimal("1"), qty_received=Decimal("1")),),
    )
    inv = Invoice(
        doc_id="INV-55",
        source_hash=H,
        issued_on=d,
        invoice_no="INV-55",
        po_no="PO-55",
        contract_no="CT-55",
        seller=SELLER,
        buyer=BUYER,
        amount_excl_tax=excl,
        tax_amount=tax,
        amount_incl_tax=inv_amt,
        tax_rate=rate,
        line_items=(LineItem(line_no=1, sku="SVC", quantity=Decimal("1"), unit_price=excl),),
    )
    req = PaymentRequest(
        doc_id="PR-55",
        source_hash=H,
        issued_on=as_of,
        request_no="REQ-55",
        po_no="PO-55",
        contract_no="CT-55",
        submitted_on=as_of,
        invoice_nos=("INV-55",),
        requested_amount=inv_amt,
    )
    return DocumentSet(
        case_id="SG55",
        as_of=as_of,
        contract=con,
        purchase_order=po,
        goods_receipt=gr,
        invoice=inv,
        payment_request=req,
    )


def test_split_installments_100_three_ways_tail_allocation() -> None:
    """验收核心：100.00 分三期按约定尾差为 33.33、33.33、33.34。"""
    parts = split_installments(Decimal("100.00"), 3, tail="last")
    assert parts == (Decimal("33.33"), Decimal("33.33"), Decimal("33.34"))
    assert sum(parts, Decimal("0.00")) == Decimal("100.00")
    first = split_installments(Decimal("100.00"), 3, tail="first")
    assert first == (Decimal("33.34"), Decimal("33.33"), Decimal("33.33"))
    assert sum(first, Decimal("0.00")) == Decimal("100.00")


def test_month_end_and_leap_day_clamping() -> None:
    """验收核心：覆盖月末（1-31 -> 2-28 -> 3-31）与闰日（2024-02-29 -> 2025-02-28 / 2028-02-29）。"""
    assert add_months_clamped(date(2026, 1, 31), 0) == date(2026, 1, 31)
    assert add_months_clamped(date(2026, 1, 31), 1) == date(2026, 2, 28)
    assert add_months_clamped(date(2026, 1, 31), 2) == date(2026, 3, 31)
    assert add_months_clamped(date(2026, 1, 31), 3) == date(2026, 4, 30)
    # 闰年 2024
    assert add_months_clamped(date(2024, 1, 31), 1) == date(2024, 2, 29)
    assert add_months_clamped(date(2024, 2, 29), 12) == date(2025, 2, 28)
    assert add_months_clamped(date(2024, 2, 29), 48) == date(2028, 2, 29)


def test_monthly_due_matches_calendar_and_separates_planned_from_cap() -> None:
    """计划额与上限分离；日历到期额度与审核到期额度完全一致。"""
    ob = PaymentObligation(
        node_id="N-M1",
        seq=1,
        stage="progress",
        label="按月服务费",
        planned_amount=Money.of("100.00"),
        cap_amount=Money.of("100.00"),
        per_period_cap=Money.of("33.34"),
        trigger=PaymentTrigger.MONTHLY,
        monthly_start=date(2026, 1, 31),
        installment_count=3,
        tail_allocation="last",
        evidence=_ev("V1", "总计划 100.00 元，自 2026-01-31 起按月分 3 期支付"),
        status="confirmed",
    )
    doc = ContractVersionDoc(
        version=1,
        contract_no="CT-55",
        supplier=SELLER.name,
        doc_version="V1",
        doc_role="main",
        source_file="V1.pdf",
        source_hash=H,
        signed_on=date(2026, 1, 1),
        effective_from=date(2026, 1, 1),
        total_amount=Money.of("100.00"),
        total_amount_evidence=_ev("V1", "合同总额 100.00 元"),
        requires_acceptance=False,
        obligations=(ob,),
        status="confirmed",
        submitted_on=date(2026, 1, 1),
        confirmation=ObligationConfirmation(status="confirmed", reviewer="复核员", confirmed_on=date(2026, 1, 1), reference="OK1"),
    )
    book = ContractObligationBook(contract_no="CT-55", supplier=SELLER.name, version=1, documents=(doc,))

    for check_day, expected_due in (
        (date(2026, 1, 30), Decimal("0.00")),
        (date(2026, 1, 31), Decimal("33.33")),
        (date(2026, 2, 28), Decimal("66.66")),
        (date(2026, 3, 31), Decimal("100.00")),
    ):
        ds = _ds(as_of=check_day, total="100.00", requested=format(max(expected_due, Decimal("1.00")), ".2f"), terms=(ob.to_payment_term(Money.of("100.00")),))
        # 1. engine due_amount
        assert due_amount(ds) == expected_due
        # 2. obligation review due
        ob_rev = review_obligations(ds, History(available=True), History(available=True), book, cfg=__import__("spendguard.match.engine", fromlist=["default_config"]).default_config())
        assert ob_rev.due == expected_due
        # 3. payment calendar due
        cal = build_payment_calendar(as_of=check_day, obligation_books=(book,))
        cal_due = sum((n.amount.amount for n in cal.due_nodes if n.contract_no == "CT-55"), Decimal("0.00"))
        assert cal_due == expected_due
        # planned_amount 与 cap_amount 分离保留
        assert ob_rev.nodes[0].planned_amount == Money.of("100.00")
        assert ob_rev.nodes[0].cap_amount == Money.of("100.00")


def test_planned_amount_and_cap_amount_expressed_separately() -> None:
    """边界：计划额（120.00）高于上限（100.00）时，两者分别表达且有效额度受上限约束。"""
    term = PaymentTerm(
        seq=1,
        ratio=Decimal("1"),
        trigger=PaymentTrigger.MONTHLY,
        planned_amount=Money.of("120.00"),
        cap_amount=Money.of("100.00"),
        per_period_cap=Money.of("35.00"),
        monthly_start=date(2026, 1, 31),
        installment_count=3,
    )
    ds = _ds(as_of=date(2026, 3, 31), total="120.00", requested="100.00", terms=(term,))
    # 计划每期 40.00（合计 120.00），单期上限 35.00 且总上限 100.00 -> 35.00 + 35.00 + 30.00 = 100.00
    assert due_amount(ds) == Decimal("100.00")


def test_missing_monthly_anchor_never_auto_increases_due_and_missing_tax_never_inferred() -> None:
    """边界：无可靠月度锚点不得自动增加额度；缺合同税率不反推约定。"""
    term_no_end = PaymentTerm(
        seq=1,
        ratio=Decimal("1"),
        trigger=PaymentTrigger.MONTHLY,
        anchor_date=date(2026, 1, 31),  # 缺少 monthly_end 和 installment_count
    )
    ds = _ds(as_of=date(2026, 3, 31), total="100.00", requested="33.33", terms=(term_no_end,), tax_rate=None)
    assert due_amount(ds) == Decimal("0.00")
    verdict, checks = evaluate_with_coverage(ds, History(available=True))
    assert not verdict.can_pay
    assert AnomalyCode.PAYMENT_TERM_VIOLATION.value in {f.code for f in verdict.findings}
    by_code = {c.code: c for c in checks}
    assert by_code[AnomalyCode.PAYMENT_TERM_VIOLATION.value].status == "partial"
    # 缺合同税率不得反推税率，也不误报税率不符
    assert by_code[AnomalyCode.TAX_RATE_MISMATCH.value].status == "needs_data"
    assert AnomalyCode.TAX_RATE_MISMATCH.value not in {f.code for f in verdict.findings}


def test_supplement_effective_date_only_affects_periods_on_or_after_effective_date() -> None:
    """验收核心：补充协议仅影响生效后期间，不改写生效前历史期间，且日历与审核同口径。"""
    # 主合同 V1：自 2026-01-31 起 3 期，合计 300.00（100.00 / 100.00 / 100.00）
    v1_ob = PaymentObligation(
        node_id="N-RENT",
        seq=1,
        stage="progress",
        label="月度租金",
        planned_amount=Money.of("300.00"),
        trigger=PaymentTrigger.MONTHLY,
        monthly_start=date(2026, 1, 31),
        installment_count=3,
        evidence=_ev("V1", "月度租金合计 300.00 元，自 2026-01-31 起分 3 期"),
        status="confirmed",
    )
    v1_doc = ContractVersionDoc(
        version=1,
        contract_no="CT-55",
        supplier=SELLER.name,
        doc_version="V1",
        doc_role="main",
        source_file="V1.pdf",
        source_hash=H,
        signed_on=date(2026, 1, 1),
        effective_from=date(2026, 1, 1),
        total_amount=Money.of("300.00"),
        total_amount_evidence=_ev("V1", "合同总额 300.00 元"),
        requires_acceptance=False,
        obligations=(v1_ob,),
        status="confirmed",
        submitted_on=date(2026, 1, 1),
        confirmation=ObligationConfirmation(status="confirmed", reviewer="复核员", confirmed_on=date(2026, 1, 1), reference="C1"),
    )
    # 补充协议 S1（2026-02-15 生效）：按月末锚点重述全周期月租金由 100.00 调增为 120.00（合同总额调至 340.00），
    # 生效日前第 1 期（2026-01-31）必须维持 V1=100.00，仅 2026-02-15 及之后期间按 S1=120.00 计算。
    s1_ob = PaymentObligation(
        node_id="N-RENT",
        seq=1,
        stage="progress",
        label="月度租金（调价）",
        planned_amount=Money.of("360.00"),
        trigger=PaymentTrigger.MONTHLY,
        monthly_start=date(2026, 1, 31),
        installment_count=3,
        override_mode="replace_node",
        target_node_id="N-RENT",
        evidence=_ev("S1", "自 2026-02-15 起月度租金调整为每期 120.00 元", role="supplement"),
        status="confirmed",
    )
    s1_doc = ContractVersionDoc(
        version=2,
        contract_no="CT-55",
        supplier=SELLER.name,
        doc_version="S1",
        doc_role="supplement",
        source_file="S1.pdf",
        source_hash=H,
        signed_on=date(2026, 2, 10),
        effective_from=date(2026, 2, 15),
        total_amount=Money.of("340.00"),
        total_amount_evidence=_ev("S1", "调整后合同总额 340.00 元", role="supplement"),
        obligations=(s1_ob,),
        status="confirmed",
        submitted_on=date(2026, 2, 10),
        confirmation=ObligationConfirmation(status="confirmed", reviewer="复核员", confirmed_on=date(2026, 2, 12), reference="C2"),
    )
    book = ContractObligationBook(contract_no="CT-55", supplier=SELLER.name, version=2, documents=(v1_doc, s1_doc))

    # 生效日前（2026-02-10）：仅主合同 V1 生效，到期 100.00
    sch_before = book.resolve(date(2026, 2, 10))
    assert not sch_before.conflicts
    assert sch_before.effective_total_amount == Money.of("300.00")
    cal_before = build_payment_calendar(as_of=date(2026, 2, 10), obligation_books=(book,))
    assert sum((n.amount.amount for n in cal_before.due_nodes), Decimal("0.00")) == Decimal("100.00")

    # 生效日后（2026-02-28）：第 1 期（1-31）保持 V1=100.00，第 2 期（2-28）按 S1=120.00 -> 合计到期 220.00
    sch_after = book.resolve(date(2026, 2, 28))
    assert not sch_after.conflicts
    assert sch_after.effective_total_amount == Money.of("340.00")
    m_eval = evaluate_monthly_obligation(
        sch_after.active_obligations[0],
        sch_after.superseded_obligations,
        sch_after.effective_total_amount,
        date(2026, 2, 28),
    )
    assert [(i.due_on, i.effective_amount, i.source_doc_version) for i in m_eval.installments] == [
        (date(2026, 1, 31), Decimal("100.00"), "V1"),
        (date(2026, 2, 28), Decimal("120.00"), "S1"),
        (date(2026, 3, 31), Decimal("120.00"), "S1"),
    ]
    assert m_eval.due_amount == Decimal("220.00")

    # 审核与日历同口径核对
    ds_feb = _ds(as_of=date(2026, 2, 28), total="340.00", requested="120.00", terms=())
    hist_paid = History(
        available=True,
        records=(
            PaidRecord(
                contract_no="CT-55",
                request_no="REQ-M1",
                invoice_no="INV-M1",
                supplier=SELLER.name,
                amount=Money.of("100.00"),
                paid_on=date(2026, 1, 31),
                status="paid",
            ),
        ),
    )
    ob_rev = review_obligations(
        ds_feb, hist_paid, hist_paid, book,
        cfg=__import__("spendguard.match.engine", fromlist=["default_config"]).default_config(),
    )
    cal_after = build_payment_calendar(as_of=date(2026, 2, 28), obligation_books=(book,))
    cal_due = sum((n.amount.amount for n in cal_after.due_nodes), Decimal("0.00"))
    assert ob_rev.due == cal_due == Decimal("220.00")
    assert ob_rev.remaining_due == Decimal("120.00")
    assert not ob_rev.findings


def test_over_contract_monthly_plan_flagged_as_conflict() -> None:
    """验收核心：计划总额超过合同总额时触发冲突阻断。"""
    ob = PaymentObligation(
        node_id="N-OVER",
        seq=1,
        stage="progress",
        label="超合同月付",
        planned_amount=Money.of("150.00"),
        trigger=PaymentTrigger.MONTHLY,
        monthly_start=date(2026, 1, 31),
        installment_count=3,
        evidence=_ev("V1", "月付合计 150.00 元"),
        status="confirmed",
    )
    doc = ContractVersionDoc(
        version=1,
        contract_no="CT-55",
        supplier=SELLER.name,
        doc_version="V1",
        doc_role="main",
        source_file="V1.pdf",
        source_hash=H,
        signed_on=date(2026, 1, 1),
        effective_from=date(2026, 1, 1),
        total_amount=Money.of("100.00"),
        total_amount_evidence=_ev("V1", "合同总额 100.00 元"),
        obligations=(ob,),
        status="confirmed",
        submitted_on=date(2026, 1, 1),
        confirmation=ObligationConfirmation(status="confirmed", reviewer="复核员", confirmed_on=date(2026, 1, 1), reference="C1"),
    )
    book = ContractObligationBook(contract_no="CT-55", supplier=SELLER.name, version=1, documents=(doc,))
    sch = book.resolve(date(2026, 2, 28))
    assert any(c.kind == "schedule_sum_mismatch" for c in sch.conflicts)
