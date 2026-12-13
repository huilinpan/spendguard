"""可离线复现的虚构采购单据，含一处数量差异。"""
from .types import DocType

AS_OF = "2026-04-30"
SUPPLIER = "模拟供应商乙"
BUYER = "模拟采购方甲"
DOCUMENTS = {
    DocType.CONTRACT: {
        "contract_no": "DEMO-C01", "supplier_name": SUPPLIER, "buyer_name": BUYER,
        "total_amount": "11300.00", "tax_rate": "13%", "payment_terms": "验收后全额",
        "signed_on": "2026-04-01", "effective_from": "2026-04-01", "effective_to": "2026-12-31",
    },
    DocType.PURCHASE_ORDER: {
        "po_no": "DEMO-P01", "contract_no": "DEMO-C01", "supplier_name": SUPPLIER, "buyer_name": BUYER,
        "total_amount": "11300.00", "created_on": "2026-04-03",
        "line_items": '[{"sku":"A01","description":"展示屏","quantity":"10","unit_price":"1130"}]',
    },
    DocType.GOODS_RECEIPT: {
        "gr_no": "DEMO-G01", "po_no": "DEMO-P01", "received_on": "2026-04-08",
        "lines": '[{"sku":"A01","qty_ordered":"10","qty_received":"8"}]',
    },
    DocType.INVOICE: {
        "invoice_no": "DEMO-I01", "po_no": "DEMO-P01", "seller_name": SUPPLIER, "buyer_name": BUYER,
        "amount": "11300.00", "tax_rate": "13%", "issued_on": "2026-04-09",
        "line_items": '[{"sku":"A01","description":"展示屏","quantity":"10","unit_price":"1000"}]',
    },
    DocType.PAYMENT_REQUEST: {
        "request_no": "DEMO-R01", "contract_no": "DEMO-C01", "invoice_no": "DEMO-I01",
        "requested_amount": "11300.00", "submitted_on": "2026-04-10",
    },
}
