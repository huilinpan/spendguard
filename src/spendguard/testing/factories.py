"""测试用的单据工厂：一套完全自洽的基准单据集。

用法：
    ds = make_document_set()
    ds = make_document_set(payment_request=make_payment_request(requested_amount=Money.of("20000")))
所有 `replace` 都会**重新校验**（不是 model_copy 绕校验），保证测试数据本身合法。
"""

from __future__ import annotations

import hashlib
from datetime import date
from decimal import Decimal
from typing import Any

from pydantic import BaseModel

from spendguard.contracts import (
    Clause,
    ClauseKind,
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
    q2,
)

D = Decimal


def sha(tag: str) -> str:
    return hashlib.sha256(tag.encode("utf-8")).hexdigest()


def replace(model: BaseModel, **changes: Any) -> Any:
    """重建模型并重新校验。禁止用 model_copy 绕校验造数据。"""
    data = model.model_dump()
    data.update(changes)
    return type(model)(**data)


SUPPLIER = Party(name="北京云启科技有限公司", uscc="91110108MA01ABCD2X", aliases=("云启科技",))
BUYER = Party(name="上海恒达制造股份有限公司", uscc="91310115MA1K3XYG7P")


def make_contract(**over: Any) -> Contract:
    base = dict(
        doc_id="DOC-C-001",
        source_hash=sha("contract-001"),
        issued_on=date(2026, 1, 10),
        contract_no="HT-2026-0042",
        title="服务器采购合同",
        supplier=SUPPLIER,
        buyer=BUYER,
        signed_on=date(2026, 1, 10),
        effective_from=date(2026, 1, 15),
        effective_to=date(2026, 12, 31),
        total_amount=Money.of("120000.00"),
        tax_included=True,
        tax_rate=D("0.13"),
        payment_terms=(
            PaymentTerm(seq=1, ratio=D("1.0"), trigger=PaymentTrigger.ACCEPTANCE, days_after_trigger=0),
        ),
        requires_acceptance=True,
        clauses=(
            Clause(
                clause_no="3.2",
                title="付款方式",
                text="验收合格后 30 日内支付合同总价的 60%，预付款 30%，余款 10% 作为质保金于验收满一年后支付。",
                page=4,
                kind=ClauseKind.PAYMENT,
            ),
            Clause(
                clause_no="5.1",
                title="验收",
                text="乙方交付后 10 个工作日内甲方完成验收，验收合格出具验收单。",
                page=7,
                kind=ClauseKind.ACCEPTANCE,
            ),
        ),
        line_items=(
            LineItem(line_no=1, description="机架式服务器", sku="SRV-2U-01", quantity=D("10"), unit_price=Money.of("12000.00")),
        ),
    )
    base.update(over)
    return Contract(**base)


def make_po(**over: Any) -> PurchaseOrder:
    base = dict(
        doc_id="DOC-PO-001",
        source_hash=sha("po-001"),
        issued_on=date(2026, 2, 1),
        po_no="PO-2026-0107",
        contract_no="HT-2026-0042",
        supplier=SUPPLIER,
        buyer=BUYER,
        created_on=date(2026, 2, 1),
        approved_on=date(2026, 2, 2),
        line_items=(
            LineItem(line_no=1, description="机架式服务器", sku="SRV-2U-01", quantity=D("10"), unit_price=Money.of("12000.00")),
        ),
        total_amount=Money.of("120000.00"),
        cost_center="CC-IT-001",
        requester="张伟",
    )
    base.update(over)
    return PurchaseOrder(**base)


def make_gr(**over: Any) -> GoodsReceipt:
    base = dict(
        doc_id="DOC-GR-001",
        source_hash=sha("gr-001"),
        issued_on=date(2026, 3, 5),
        gr_no="GR-2026-0088",
        po_no="PO-2026-0107",
        contract_no="HT-2026-0042",
        received_on=date(2026, 3, 5),
        lines=(ReceiptLine(line_no=1, sku="SRV-2U-01", qty_ordered=D("10"), qty_received=D("10")),),
        signed_by="李娜",
    )
    base.update(over)
    return GoodsReceipt(**base)


def make_invoice(**over: Any) -> Invoice:
    base = dict(
        doc_id="DOC-INV-001",
        source_hash=sha("invoice-001"),
        issued_on=date(2026, 3, 10),
        invoice_no="INV-2026-0007",
        invoice_code="011002600111",
        seller=SUPPLIER,
        buyer=BUYER,
        amount_excl_tax=Money.of("106194.69"),
        tax_amount=Money.of("13805.31"),
        amount_incl_tax=Money.of("120000.00"),
        tax_rate=D("0.13"),
        po_no="PO-2026-0107",
        contract_no="HT-2026-0042",
        line_items=(
            LineItem(
                line_no=1,
                description="机架式服务器",
                sku="SRV-2U-01",
                quantity=D("10"),
                unit_price=Money.of("10619.47"),
            ),
        ),
    )
    base.update(over)
    return Invoice(**base)


def make_payment(**over: Any) -> PaymentRequest:
    base = dict(
        doc_id="DOC-PAY-001",
        source_hash=sha("payment-001"),
        issued_on=date(2026, 3, 12),
        request_no="PAY-2026-0231",
        kind="payment",
        applicant="张伟",
        cost_center="CC-IT-001",
        submitted_on=date(2026, 3, 12),
        invoice_nos=("INV-2026-0007",),
        po_no="PO-2026-0107",
        contract_no="HT-2026-0042",
        requested_amount=Money.of("120000.00"),
        bank_account_tail="8821",
    )
    base.update(over)
    return PaymentRequest(**base)


def make_document_set(**over: Any) -> DocumentSet:
    base = dict(
        case_id="CASE-0001",
        as_of=date(2026, 3, 15),
        contract=make_contract(),
        purchase_order=make_po(),
        goods_receipt=make_gr(),
        invoice=make_invoice(),
        payment_request=make_payment(),
    )
    base.update(over)
    return DocumentSet(**base)


def invoice_amounts(incl: str, rate: str = "0.13") -> dict[str, Any]:
    """按价税合计与税率，反推不含税金额与税额，保证三者自洽。

    用于构造"金额变了但发票内部依然合法"的用例——否则会被契约校验直接拒掉。
    """
    total = D(incl)
    r = D(rate)
    excl = q2(total / (1 + r))
    tax = total - excl
    return {
        "amount_excl_tax": Money.of(excl),
        "tax_amount": Money.of(tax),
        "amount_incl_tax": Money.of(total),
        "tax_rate": r,
    }


def make_history(*records: PaidRecord) -> History:
    return History(records=records)


def paid(invoice_no: str, amount: str, on: date | None = None, status: str = "paid") -> PaidRecord:
    return PaidRecord(
        invoice_no=invoice_no,
        paid_on=on or date(2026, 2, 20),
        amount=Money.of(amount),
        status=status,  # type: ignore[arg-type]
    )
