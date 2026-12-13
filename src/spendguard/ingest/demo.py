"""旧版单合同演示。所有模拟编号均带 DEMO 前缀，不提供合同引用。"""

import json
from datetime import timedelta

from ..contracts import DocumentSet, History
from .compose import compose_from_documents
from .types import DocType
from .values import _parse_amount, _parse_date, parse_rate


def compose_document_set(values: dict[str, str], *, case_id: str) -> tuple[DocumentSet, History, tuple[str, ...]]:
    from ..contracts import q2

    start = _parse_date(values.get("effective_from"), "生效日期")
    total = _parse_amount(values.get("total_amount"), "合同总额").amount
    tax = values.get("tax_rate") or "0.13"
    net = q2(total / (1 + parse_rate(tax)))
    common = {"contract_no": values.get("contract_no", "")}
    buyer, supplier = values.get("buyer_name", ""), values.get("supplier_name", "")
    request_day = start + timedelta(days=8)
    docs = {
        DocType.CONTRACT: {**values, "tax_rate": tax, "payment_terms": "验收后全额"},
        DocType.PURCHASE_ORDER: {
            **common, "po_no": "DEMO-PO", "buyer_name": buyer, "supplier_name": supplier,
            "created_on": str(start + timedelta(days=1)), "total_amount": str(total),
            "line_items": json.dumps([{"quantity": "1", "unit_price": str(total)}]),
        },
        DocType.GOODS_RECEIPT: {
            **common, "gr_no": "DEMO-GR", "po_no": "DEMO-PO", "received_on": str(start + timedelta(days=5)),
            "lines": json.dumps([{"qty_ordered": "1", "qty_received": "1"}]),
        },
        DocType.INVOICE: {
            **common, "invoice_no": "DEMO-INV", "po_no": "DEMO-PO", "seller_name": supplier,
            "buyer_name": buyer, "issued_on": str(start + timedelta(days=6)), "amount": str(total),
            "tax_rate": tax, "line_items": json.dumps([{"quantity": "1", "unit_price": str(net)}]),
        },
        DocType.PAYMENT_REQUEST: {
            **common, "request_no": "DEMO-PAY", "invoice_no": "DEMO-INV",
            "requested_amount": str(total), "submitted_on": str(request_day),
        },
    }
    ds, history, notes = compose_from_documents(docs, case_id=case_id, history=History(), as_of=request_day)
    return ds, history, ("仅供演示。其余四单、验收后全额付款条件和空账本均为模拟。", *notes)
