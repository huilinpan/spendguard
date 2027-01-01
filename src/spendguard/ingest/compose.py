"""用五份独立确认值组装单据。单合同自动补单只走 demo 模块。"""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from typing import Any

from pydantic import ValidationError

from ..contracts import (
    Contract, DocumentSet, GoodsReceipt, History, Invoice, LineItem, Money, Party,
    PaymentRequest, PaymentTerm, PaymentTrigger, PurchaseOrder, ReceiptLine, content_hash, q2,
)
from ..contracts.budgets import BudgetBook, BudgetContext
from ..contracts.obligations import ContractObligationBook
from ..contracts.payees import PayeeBook
from ..match.anomaly import AnomalyCode
from .types import DocType
from .values import ComposeError, _parse_amount, _parse_date, parse_rate


def compose_document_set(values: dict[str, str], *, case_id: str) -> tuple[DocumentSet, History, tuple[str, ...]]:
    """兼容旧版演示 API。"""
    from .demo import compose_document_set as demo
    return demo(values, case_id=case_id)


def audit_composed(
    ds: DocumentSet,
    history: History,
    *,
    payees: PayeeBook | None = None,
    obligations: ContractObligationBook | None = None,
    budgets: BudgetBook | None = None,
    budget_context: BudgetContext | None = None,
) -> dict[str, Any]:
    """跑一遍引擎，返回与审核台一致的字段。"""
    from ..agent import run_case

    result = run_case(
        ds, history, payees=payees, obligations=obligations,
        budgets=budgets, budget_context=budget_context,
    )
    codes = [f.code.value if hasattr(f.code, "value") else str(f.code) for f in result.findings]
    return {
        "case_id": ds.case_id,
        "as_of": ds.as_of.isoformat(),
        "can_pay": result.can_pay,
        "disposition": result.disposition.value,
        "expected": [],
        "actual": sorted({c for c in codes if c != AnomalyCode.NORMAL.value}),
        "findings": [
            {
                "code": f.code.value if hasattr(f.code, "value") else str(f.code),
                "severity": f.severity.value,
                "disposition": f.disposition.value,
                "field": f.field_path,
                "expected": f.expected,
                "actual": f.actual,
                "clause_no": f.clause_no,
                "message": f.message,
            }
            for f in result.findings
        ],
        "evidence": [{"ref": e.ref, "kind": e.kind, "page": e.page, "text": e.text} for e in result.evidence],
        "engine_findings": len(result.findings),
        "coverage": [c.row() for c in result.coverage],
        "report": result.report,
        "steps": list(result.steps),
    }


REQUIRED_FIELDS = {
    DocType.CONTRACT: ("contract_no", "supplier_name", "buyer_name", "total_amount",
                       "signed_on", "effective_from", "tax_rate"),
    DocType.PURCHASE_ORDER: ("po_no", "contract_no", "supplier_name", "buyer_name", "total_amount",
                             "created_on", "line_items"),
    DocType.GOODS_RECEIPT: ("gr_no", "po_no", "received_on", "lines"),
    DocType.INVOICE: ("invoice_no", "seller_name", "buyer_name", "po_no", "amount", "tax_rate",
                      "issued_on", "line_items"),
    DocType.PAYMENT_REQUEST: ("request_no", "contract_no", "invoice_no", "requested_amount", "submitted_on"),
}


class ReferenceConflict(ComposeError):
    def __init__(self, path: str, actual: str, target: str, expected: str):
        self.path, self.expected, self.actual = path, expected, actual
        super().__init__(f"单据关联冲突：{path} 为 {actual}，{target} 为 {expected}")


def _rows(raw: str, field: str) -> list[dict]:
    try:
        rows = json.loads(raw, parse_float=str)
    except ValueError as exc:
        raise ComposeError(f"{field} 需填写 JSON 数组") from exc
    if not isinstance(rows, list) or not rows or not all(isinstance(r, dict) for r in rows):
        raise ComposeError(f"{field} 需要至少一条有效明细")
    return rows


def _items(raw: str, *, receipt: bool = False):
    result = []
    for index, row in enumerate(_rows(raw, "lines" if receipt else "line_items"), 1):
        row.setdefault("line_no", index)
        if receipt:
            result.append(ReceiptLine.model_validate(row))
        else:
            row["unit_price"] = _parse_amount(str(row.get("unit_price", "")), f"第 {index} 行单价")
            result.append(LineItem.model_validate(row))
    return tuple(result)


def _terms(raw: str) -> tuple[PaymentTerm, ...]:
    if not raw:
        raise ComposeError("请按合同确认付款条件 payment_terms，无法确定时转人工复核")
    if raw == "验收后全额":
        return (PaymentTerm(seq=1, ratio=Decimal("1"), trigger=PaymentTrigger.ACCEPTANCE),)
    return tuple(PaymentTerm.model_validate(item) for item in _rows(raw, "payment_terms"))


def _build(kind: DocType, values: dict[str, str], digest: str | None, *, confirming: bool = False):
    v = {key: val.strip() for key, val in values.items() if val and val.strip()}
    missing = [key for key in REQUIRED_FIELDS[kind] if key not in v]
    if missing:
        raise ComposeError(f"{kind.value} 缺少必填字段：{', '.join(missing)}")
    source = digest or content_hash(v)
    meta = {"doc_id": f"{kind.value}-{source[:16]}", "source_hash": source}
    contract_no = v.get("contract_no")
    try:
        if kind is DocType.CONTRACT:
            signed = _parse_date(v["signed_on"], "签订日期")
            terms = v.get("payment_terms", "")
            return Contract(
                **meta, contract_no=contract_no, issued_on=signed, signed_on=signed,
                supplier=Party(name=v["supplier_name"]), buyer=Party(name=v["buyer_name"]),
                effective_from=_parse_date(v["effective_from"], "生效日期"),
                effective_to=_parse_date(v["effective_to"], "到期日期") if v.get("effective_to") else None,
                total_amount=_parse_amount(v["total_amount"], "合同总额"), tax_rate=parse_rate(v["tax_rate"]),
                payment_terms=() if confirming and not terms else _terms(terms),
            )
        if kind is DocType.PURCHASE_ORDER:
            created = _parse_date(v["created_on"], "下单日期")
            return PurchaseOrder(
                **meta, po_no=v["po_no"], contract_no=contract_no, issued_on=created, created_on=created,
                supplier=Party(name=v["supplier_name"]), buyer=Party(name=v["buyer_name"]),
                total_amount=_parse_amount(v["total_amount"], "订单总额"), line_items=_items(v["line_items"]),
            )
        if kind is DocType.GOODS_RECEIPT:
            received = _parse_date(v["received_on"], "收货日期")
            return GoodsReceipt(
                **meta, gr_no=v["gr_no"], po_no=v["po_no"], contract_no=contract_no,
                received_on=received, issued_on=received, lines=_items(v["lines"], receipt=True),
            )
        if kind is DocType.INVOICE:
            amount = _parse_amount(v["amount"], "发票金额")
            rate = parse_rate(v["tax_rate"])
            net = Money.of(q2(amount.amount / (1 + rate)))
            return Invoice(
                **meta, invoice_no=v["invoice_no"], po_no=v["po_no"], contract_no=contract_no,
                seller=Party(name=v["seller_name"]), buyer=Party(name=v["buyer_name"]),
                issued_on=_parse_date(v["issued_on"], "开票日期"), tax_rate=rate, amount_incl_tax=amount,
                amount_excl_tax=net, tax_amount=amount - net, line_items=_items(v["line_items"]),
            )
        submitted = _parse_date(v["submitted_on"], "申请日期")
        return PaymentRequest(
            **meta, request_no=v["request_no"], po_no=v.get("po_no"), contract_no=contract_no,
            submitted_on=submitted, issued_on=submitted, invoice_nos=(v["invoice_no"],),
            requested_amount=_parse_amount(v["requested_amount"], "申请金额"),
        )
    except ValidationError as exc:
        err = exc.errors()[0]
        path = ".".join(str(part) for part in err["loc"])
        raise ComposeError(f"{kind.value} {path}：{err['msg']}") from exc


def validate_document(doc_type: DocType, values: dict[str, str]) -> None:
    _build(doc_type, values, None, confirming=True)


def compose_from_documents(
    docs: dict[DocType, dict[str, str]], *, case_id: str, history: History | None = None,
    as_of: date | None = None, source_hashes: dict[DocType, str] | None = None,
) -> tuple[DocumentSet, History, tuple[str, ...]]:
    """各单只使用本单确认值。结构化输入无源文件时，用确认值摘要标识单据。"""
    missing = [kind.value for kind in DocType if kind not in docs]
    if missing:
        raise ComposeError(f"还缺少单据：{', '.join(missing)}")
    parts = {kind.value: _build(kind, docs[kind], (source_hashes or {}).get(kind)) for kind in DocType}
    if not parts["purchase_order"].buyer.same_as(parts["contract"].buyer):
        raise ReferenceConflict("purchase_order.buyer_name", parts["purchase_order"].buyer.name,
                                "contract.buyer_name", parts["contract"].buyer.name)
    anchors = {"contract_no": "contract", "po_no": "purchase_order", "invoice_no": "invoice"}
    for kind, values in docs.items():
        for key, target in anchors.items():
            value = (values.get(key) or "").strip()
            expected = getattr(parts[target], key)
            if kind.value != target and value and value != expected:
                raise ReferenceConflict(f"{kind.value}.{key}", value, f"{target}.{key}", expected)
    ds = DocumentSet(case_id=case_id, as_of=as_of or date.today(), **parts)
    ledger = history if history is not None else History(available=False)
    notes = ["人民币五单核对。发票税额由价税合计及税率反算，未核对合同条款原文。"]
    if not ledger.available:
        notes.append("未接入历史账本，无法核实查重、已付和在途占用，请补充账本后复核。")
    return ds, ledger, tuple(notes)
