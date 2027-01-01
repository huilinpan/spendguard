"""SG-54：五单逐行匹配、单位一致性、退货拒收、重复收货行防重与部分履约测试。"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from pydantic import ValidationError

from spendguard.contracts import (
    Contract,
    Disposition,
    DocumentSet,
    GoodsReceipt,
    History,
    Invoice,
    LineItem,
    Money,
    Party,
    PaymentRequest,
    PaymentTerm,
    PaymentTrigger,
    PriorFulfillment,
    PurchaseOrder,
    ReceiptLine,
    q2,
)
from spendguard.match.anomaly import AnomalyCode
from spendguard.match.engine import evaluate

H = "a" * 64
DAY = date(2026, 5, 10)
BUYER = Party(name="合成采购有限公司")
SELLER = Party(name="合成供应有限公司")


def _build_ds(
    *,
    po_lines: tuple[LineItem, ...],
    gr_lines: tuple[ReceiptLine, ...] | None = None,
    goods_receipts: tuple[GoodsReceipt, ...] = (),
    inv_lines: tuple[LineItem, ...],
    inv_total: str | None = None,
    req_amount: str | None = None,
    prior_fulfillments: tuple[PriorFulfillment, ...] = (),
    allow_partial_fulfillment: bool = False,
    contract_total: str | None = None,
) -> DocumentSet:
    po_sum = q2(sum((li.subtotal.amount for li in po_lines), Decimal("0.00")))
    con_amt = Money.of(contract_total or format(po_sum, ".2f"))
    inv_amt = Money.of(inv_total or format(po_sum, ".2f"))
    excl = Money.of(q2(inv_amt.amount / Decimal("1.13")))
    tax = inv_amt - excl
    req_amt = Money.of(req_amount or format(inv_amt.amount, ".2f"))

    con = Contract(
        doc_id="C-54",
        source_hash=H,
        issued_on=DAY,
        contract_no="CT-54",
        supplier=SELLER,
        buyer=BUYER,
        signed_on=DAY,
        effective_from=DAY,
        total_amount=con_amt,
        tax_rate=Decimal("0.13"),
        payment_terms=(PaymentTerm(seq=1, ratio=Decimal("1"), trigger=PaymentTrigger.ACCEPTANCE),),
    )
    po = PurchaseOrder(
        doc_id="PO-54",
        source_hash=H,
        issued_on=DAY,
        po_no="PO-54",
        contract_no="CT-54",
        supplier=SELLER,
        buyer=BUYER,
        created_on=DAY,
        total_amount=Money.of(format(po_sum, ".2f")),
        line_items=po_lines,
    )
    gr = (
        GoodsReceipt(
            doc_id="GR-54",
            source_hash=H,
            issued_on=DAY,
            gr_no="GR-54",
            po_no="PO-54",
            contract_no="CT-54",
            received_on=DAY,
            lines=gr_lines,
        )
        if gr_lines is not None
        else None
    )
    inv = Invoice(
        doc_id="INV-54",
        source_hash=H,
        issued_on=DAY,
        invoice_no="INV-54",
        po_no="PO-54",
        contract_no="CT-54",
        seller=SELLER,
        buyer=BUYER,
        amount_excl_tax=excl,
        tax_amount=tax,
        amount_incl_tax=inv_amt,
        tax_rate=Decimal("0.13"),
        line_items=inv_lines,
    )
    req = PaymentRequest(
        doc_id="PR-54",
        source_hash=H,
        issued_on=DAY,
        request_no="REQ-54",
        po_no="PO-54",
        contract_no="CT-54",
        submitted_on=DAY,
        invoice_nos=("INV-54",),
        requested_amount=req_amt,
    )
    return DocumentSet(
        case_id="SG54",
        as_of=DAY,
        contract=con,
        purchase_order=po,
        goods_receipt=gr,
        goods_receipts=goods_receipts,
        prior_fulfillments=prior_fulfillments,
        allow_partial_fulfillment=allow_partial_fulfillment,
        invoice=inv,
        payment_request=req,
    )


def test_swapped_lines_same_total_blocked() -> None:
    """验收核心：订单 A 6 件、B 4 件，发票 A 4 件、B 6 件，总数相同仍发现错行。"""
    ds = _build_ds(
        po_lines=(
            LineItem(line_no=1, sku="A", unit="件", quantity=Decimal("6"), unit_price=Money.of("1000.00")),
            LineItem(line_no=2, sku="B", unit="件", quantity=Decimal("4"), unit_price=Money.of("1000.00")),
        ),
        gr_lines=(
            ReceiptLine(line_no=1, sku="A", unit="件", qty_ordered=Decimal("6"), qty_received=Decimal("6")),
            ReceiptLine(line_no=2, sku="B", unit="件", qty_ordered=Decimal("4"), qty_received=Decimal("4")),
        ),
        inv_lines=(
            LineItem(line_no=1, sku="A", unit="件", quantity=Decimal("4"), unit_price=Money.of("1000.00")),
            LineItem(line_no=2, sku="B", unit="件", quantity=Decimal("6"), unit_price=Money.of("1000.00")),
        ),
    )
    verdict = evaluate(ds, History(available=True))
    assert not verdict.can_pay
    qty_findings = [f for f in verdict.findings if f.code == AnomalyCode.QTY_MISMATCH.value]
    assert len(qty_findings) == 1
    assert qty_findings[0].disposition is Disposition.MANUAL
    assert "A" in qty_findings[0].message and "B" in qty_findings[0].message


def test_shuffled_line_order_zero_false_positive() -> None:
    """验收核心：打乱顺序不误报。"""
    ds = _build_ds(
        po_lines=(
            LineItem(line_no=1, line_id="PO-L1", sku="A", unit="件", quantity=Decimal("6"), unit_price=Money.of("1000.00")),
            LineItem(line_no=2, line_id="PO-L2", sku="B", unit="件", quantity=Decimal("4"), unit_price=Money.of("500.00")),
        ),
        gr_lines=(
            ReceiptLine(line_no=1, line_id="GR-L1", po_line_id="PO-L2", sku="B", unit="件", qty_ordered=Decimal("4"), qty_received=Decimal("4")),
            ReceiptLine(line_no=2, line_id="GR-L2", po_line_id="PO-L1", sku="A", unit="件", qty_ordered=Decimal("6"), qty_received=Decimal("6")),
        ),
        inv_lines=(
            LineItem(line_no=1, po_line_id="PO-L2", sku="B", unit="件", quantity=Decimal("4"), unit_price=Money.of("500.00")),
            LineItem(line_no=2, po_line_id="PO-L1", sku="A", unit="件", quantity=Decimal("6"), unit_price=Money.of("1000.00")),
        ),
    )
    verdict = evaluate(ds, History(available=True))
    assert verdict.can_pay
    assert [f.code for f in verdict.findings] == [AnomalyCode.NORMAL.value]


def test_missing_stable_mapping_never_trusts_line_no_alone() -> None:
    """边界：不把行号相同当作唯一凭据；缺稳定映射须人工确认。"""
    ds = _build_ds(
        po_lines=(
            LineItem(line_no=1, description="配件甲", quantity=Decimal("6"), unit_price=Money.of("1000.00")),
            LineItem(line_no=2, description="配件乙", quantity=Decimal("4"), unit_price=Money.of("1000.00")),
        ),
        gr_lines=(
            ReceiptLine(line_no=1, qty_ordered=Decimal("6"), qty_received=Decimal("6")),
            ReceiptLine(line_no=2, qty_ordered=Decimal("4"), qty_received=Decimal("4")),
        ),
        inv_lines=(
            LineItem(line_no=1, description="配件甲", quantity=Decimal("6"), unit_price=Money.of("1000.00")),
            LineItem(line_no=2, description="配件乙", quantity=Decimal("4"), unit_price=Money.of("1000.00")),
        ),
    )
    verdict = evaluate(ds, History(available=True))
    assert not verdict.can_pay
    assert verdict.top_disposition is Disposition.MANUAL
    assert any(f.code == AnomalyCode.QTY_MISMATCH.value and "稳定行标识" in f.message for f in verdict.findings)


def test_unit_mismatch_and_sku_conflict_blocked() -> None:
    ds_unit = _build_ds(
        po_lines=(LineItem(line_no=1, line_id="L1", sku="A", unit="箱", quantity=Decimal("5"), unit_price=Money.of("1000.00")),),
        gr_lines=(ReceiptLine(line_no=1, po_line_id="L1", sku="A", unit="箱", qty_ordered=Decimal("5"), qty_received=Decimal("5")),),
        inv_lines=(LineItem(line_no=1, po_line_id="L1", sku="A", unit="件", quantity=Decimal("5"), unit_price=Money.of("1000.00")),),
    )
    v1 = evaluate(ds_unit, History(available=True))
    assert not v1.can_pay and any("单位不一致" in f.message for f in v1.findings)

    ds_conflict = _build_ds(
        po_lines=(LineItem(line_no=1, line_id="L1", sku="A", unit="件", quantity=Decimal("5"), unit_price=Money.of("1000.00")),),
        gr_lines=(ReceiptLine(line_no=1, po_line_id="L1", sku="B", unit="件", qty_ordered=Decimal("5"), qty_received=Decimal("5")),),
        inv_lines=(LineItem(line_no=1, po_line_id="L1", sku="A", unit="件", quantity=Decimal("5"), unit_price=Money.of("1000.00")),),
    )
    v2 = evaluate(ds_conflict, History(available=True))
    assert not v2.can_pay and any("对应物料" in f.message for f in v2.findings)


def test_partial_fulfillment_returns_rejections_and_no_double_consume() -> None:
    """分批验收、退货、拒收与同一收货行禁止重复消耗。"""
    po_lines = (
        LineItem(line_no=1, line_id="PO-1", sku="A", unit="台", quantity=Decimal("10"), unit_price=Money.of("1000.00")),
        LineItem(line_no=2, line_id="PO-2", sku="B", unit="台", quantity=Decimal("10"), unit_price=Money.of("500.00")),
    )
    gr1 = GoodsReceipt(
        doc_id="GR-1", source_hash=H, issued_on=DAY, gr_no="GR-001", po_no="PO-54", contract_no="CT-54", received_on=DAY,
        lines=(
            # A 收 8 拒 1 退 1 -> 净合格 6；B 收 4 -> 净合格 4
            ReceiptLine(line_no=1, line_id="GR1-A", po_line_id="PO-1", sku="A", unit="台",
                        qty_ordered=Decimal("10"), qty_received=Decimal("8"),
                        qty_rejected=Decimal("1"), qty_returned=Decimal("1")),
            ReceiptLine(line_no=2, line_id="GR1-B", po_line_id="PO-2", sku="B", unit="台",
                        qty_ordered=Decimal("10"), qty_received=Decimal("4")),
        ),
    )
    # 批次 1：按净合格 A=6, B=4 开票 8,000.00 -> 放行
    ds_batch1 = _build_ds(
        po_lines=po_lines,
        goods_receipts=(gr1,),
        inv_lines=(
            LineItem(line_no=1, po_line_id="PO-1", sku="A", unit="台", quantity=Decimal("6"), unit_price=Money.of("1000.00")),
            LineItem(line_no=2, po_line_id="PO-2", sku="B", unit="台", quantity=Decimal("4"), unit_price=Money.of("500.00")),
        ),
        inv_total="8000.00",
        req_amount="8000.00",
        allow_partial_fulfillment=True,
    )
    v_b1 = evaluate(ds_batch1, History(available=True))
    assert v_b1.can_pay, v_b1.findings

    # 批次 1 若忽略退货/拒收按实收 8 开票 -> 阻断
    ds_over_return = _build_ds(
        po_lines=po_lines,
        goods_receipts=(gr1,),
        inv_lines=(
            LineItem(line_no=1, po_line_id="PO-1", sku="A", unit="台", quantity=Decimal("7"), unit_price=Money.of("1000.00")),
            LineItem(line_no=2, po_line_id="PO-2", sku="B", unit="台", quantity=Decimal("4"), unit_price=Money.of("500.00")),
        ),
        inv_total="9000.00",
        req_amount="9000.00",
        allow_partial_fulfillment=True,
    )
    assert not evaluate(ds_over_return, History(available=True)).can_pay

    # 尝试重复消耗 GR-001 已被历史申请消耗的收货行 -> 必须阻断
    consumed = (
        PriorFulfillment(receipt_line_key="GR-001:GR1-A", po_line_key="PO-1", quantity=Decimal("6"), request_no="REQ-OLD"),
        PriorFulfillment(receipt_line_key="GR-001:GR1-B", po_line_key="PO-2", quantity=Decimal("4"), request_no="REQ-OLD"),
    )
    ds_reuse = _build_ds(
        po_lines=po_lines,
        goods_receipts=(gr1,),
        prior_fulfillments=consumed,
        inv_lines=(
            LineItem(line_no=1, po_line_id="PO-1", sku="A", unit="台", quantity=Decimal("6"), unit_price=Money.of("1000.00")),
        ),
        inv_total="6000.00",
        req_amount="6000.00",
        allow_partial_fulfillment=True,
    )
    v_reuse = evaluate(ds_reuse, History(available=True))
    assert not v_reuse.can_pay
    assert any("重复消耗" in f.message for f in v_reuse.findings)

    # 批次 2 补充 GR-002（A=4, B=6），连同历史消耗核对 -> 放行
    gr2 = GoodsReceipt(
        doc_id="GR-2", source_hash=H, issued_on=DAY, gr_no="GR-002", po_no="PO-54", contract_no="CT-54", received_on=DAY,
        lines=(
            ReceiptLine(line_no=1, line_id="GR2-A", po_line_id="PO-1", sku="A", unit="台", qty_ordered=Decimal("10"), qty_received=Decimal("4")),
            ReceiptLine(line_no=2, line_id="GR2-B", po_line_id="PO-2", sku="B", unit="台", qty_ordered=Decimal("10"), qty_received=Decimal("6")),
        ),
    )
    ds_batch2 = _build_ds(
        po_lines=po_lines,
        goods_receipts=(gr1, gr2),
        prior_fulfillments=consumed,
        inv_lines=(
            LineItem(line_no=1, po_line_id="PO-1", sku="A", unit="台", quantity=Decimal("4"), unit_price=Money.of("1000.00")),
            LineItem(line_no=2, po_line_id="PO-2", sku="B", unit="台", quantity=Decimal("6"), unit_price=Money.of("500.00")),
        ),
        inv_total="7000.00",
        req_amount="7000.00",
        allow_partial_fulfillment=True,
    )
    v_b2 = evaluate(ds_batch2, History(available=True))
    assert v_b2.can_pay, v_b2.findings

    # 同一批内重复挂载相同收货单 -> 阻断
    ds_dup_gr = _build_ds(
        po_lines=po_lines,
        goods_receipts=(gr1, gr1),
        inv_lines=(
            LineItem(line_no=1, po_line_id="PO-1", sku="A", unit="台", quantity=Decimal("6"), unit_price=Money.of("1000.00")),
        ),
        inv_total="6000.00",
        req_amount="6000.00",
        allow_partial_fulfillment=True,
    )
    v_dup = evaluate(ds_dup_gr, History(available=True))
    assert not v_dup.can_pay and any("重复" in f.message for f in v_dup.findings)


def test_returned_plus_rejected_exceeding_received_rejected_by_contract() -> None:
    with pytest.raises(ValidationError):
        ReceiptLine(
            line_no=1, sku="A", qty_ordered=Decimal("10"), qty_received=Decimal("5"),
            qty_rejected=Decimal("3"), qty_returned=Decimal("3"),
        )


def test_all_returned_triggers_missing_acceptance() -> None:
    ds = _build_ds(
        po_lines=(LineItem(line_no=1, sku="A", quantity=Decimal("5"), unit_price=Money.of("1000.00")),),
        gr_lines=(ReceiptLine(line_no=1, sku="A", qty_ordered=Decimal("5"), qty_received=Decimal("5"), qty_returned=Decimal("5")),),
        inv_lines=(LineItem(line_no=1, sku="A", quantity=Decimal("5"), unit_price=Money.of("1000.00")),),
    )
    v = evaluate(ds, History(available=True))
    assert not v.can_pay
    assert AnomalyCode.MISSING_ACCEPTANCE.value in {f.code for f in v.findings}


def test_four_decimal_quantity_precision() -> None:
    ds = _build_ds(
        po_lines=(
            LineItem(line_no=1, sku="CHEM-A", unit="kg", quantity=Decimal("1.2500"), unit_price=Money.of("1000.00")),
            LineItem(line_no=2, sku="CHEM-B", unit="kg", quantity=Decimal("0.7500"), unit_price=Money.of("1000.00")),
        ),
        gr_lines=(
            ReceiptLine(line_no=1, sku="CHEM-A", unit="kg", qty_ordered=Decimal("1.2500"), qty_received=Decimal("1.2500")),
            ReceiptLine(line_no=2, sku="CHEM-B", unit="kg", qty_ordered=Decimal("0.7500"), qty_received=Decimal("0.7500")),
        ),
        inv_lines=(
            LineItem(line_no=1, sku="CHEM-A", unit="kg", quantity=Decimal("1.2499"), unit_price=Money.of("1000.00")),
            LineItem(line_no=2, sku="CHEM-B", unit="kg", quantity=Decimal("0.7501"), unit_price=Money.of("1000.00")),
        ),
        inv_total="2000.00",
    )
    v = evaluate(ds, History(available=True))
    assert not v.can_pay
    assert AnomalyCode.QTY_MISMATCH.value in {f.code for f in v.findings}
