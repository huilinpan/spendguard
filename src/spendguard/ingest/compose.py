"""把"人确认过的字段"变成一套可审核的单据。

取舍（必须写清楚）：
- 合同用确认值重建；
- 其余四单（订单/收货/发票/付款申请）目前**按合同自动生成**——
  同一供应商、同一金额、同一税号，日期按合同生效日顺延。
  这样能立刻跑通闭环，但它是**演示行为**，页面上会明确标注。
  真正的做法是四单各自上传抽取（schema 已定义，下一步接）。
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from ..contracts import DocumentSet, History, Money, Party
from ..match.anomaly import AnomalyCode
from ..match.engine import evaluate
from ..testing.factories import invoice_amounts, make_document_set, replace

D = Decimal


class ComposeError(ValueError):
    """字段不足或格式不对，组不出单据。"""


def _parse_date(raw: str | None, label: str) -> date:
    if not raw:
        raise ComposeError(f"缺少{label}")
    text = raw.strip().replace("/", "-").replace(".", "-")
    try:
        year, month, day = (int(x) for x in text.split("-")[:3])
        return date(year, month, day)
    except Exception as exc:  # noqa: BLE001
        raise ComposeError(f"{label}格式不正确：{raw!r}") from exc


def _parse_amount(raw: str | None, label: str) -> Money:
    if not raw:
        raise ComposeError(f"缺少{label}")
    cleaned = raw.replace("¥", "").replace("￥", "").replace(",", "").replace("元", "").strip()
    try:
        amount = Decimal(cleaned)
    except Exception as exc:  # noqa: BLE001
        raise ComposeError(f"{label}不是合法数字：{raw!r}") from exc
    if amount <= 0:
        raise ComposeError(f"{label}必须大于 0")
    return Money.of(amount)


def compose_document_set(values: dict[str, str], *, case_id: str) -> tuple[DocumentSet, History, tuple[str, ...]]:
    """确认值 → DocumentSet。返回 (单据集, 历史, 提示)。"""
    contract_no = (values.get("contract_no") or "").strip()
    supplier_name = (values.get("supplier_name") or "").strip()
    buyer_name = (values.get("buyer_name") or "").strip()
    if not contract_no or not supplier_name or not buyer_name:
        raise ComposeError("合同编号 / 供应商 / 采购方 不能为空")

    amount = _parse_amount(values.get("total_amount"), "合同总金额")
    signed_on = _parse_date(values.get("signed_on"), "签订日期")
    effective_from = _parse_date(values.get("effective_from"), "生效日期")
    effective_to_raw = (values.get("effective_to") or "").strip()
    effective_to = _parse_date(effective_to_raw, "到期日期") if effective_to_raw else None

    rate_raw = (values.get("tax_rate") or "0.13").strip().replace("%", "")
    try:
        rate = Decimal(rate_raw)
        if rate > 1:
            rate = rate / 100
    except Exception as exc:  # noqa: BLE001
        raise ComposeError(f"税率不是合法数字：{rate_raw!r}") from exc

    base = make_document_set()
    supplier = Party(name=supplier_name)
    buyer = Party(name=buyer_name)

    contract = replace(
        base.contract,
        contract_no=contract_no,
        supplier=supplier,
        buyer=buyer,
        signed_on=signed_on,
        effective_from=effective_from,
        effective_to=effective_to,
        issued_on=signed_on,
        total_amount=amount,
        tax_rate=rate,
    )
    # 订单必须早于收货，否则会凭空产生「先收货后补单」
    po_created = effective_from + timedelta(days=1)
    po = replace(
        base.purchase_order,
        contract_no=contract_no,
        supplier=supplier,
        buyer=buyer,
        total_amount=amount,
        created_on=po_created,
        approved_on=po_created,
        issued_on=po_created,
    )
    inv_amounts = invoice_amounts(str(amount.amount), str(rate))
    inv_amounts.pop("tax_rate", None)  # invoice_amounts 里已含税率，避免重复传参
    invoice = replace(
        base.invoice,
        seller=supplier,
        buyer=buyer,
        tax_rate=rate,
        po_no=po.po_no,
        contract_no=contract_no,
        **inv_amounts,
    )
    # 日期链必须自洽：收货 → 开票 → 申请付款，否则会凭空产生 time_order_violation
    received_on = po_created + timedelta(days=4)
    issued_on = received_on + timedelta(days=1)
    requested_on = issued_on + timedelta(days=2)
    gr = replace(base.goods_receipt, po_no=po.po_no, received_on=received_on, issued_on=received_on)
    invoice = replace(invoice, issued_on=issued_on)
    payment = replace(
        base.payment_request,
        requested_amount=amount,
        po_no=po.po_no,
        contract_no=contract_no,
        invoice_nos=(invoice.invoice_no,),
        submitted_on=requested_on,
        issued_on=requested_on,
        payee_account=contract.payee_account,
    )

    ds = replace(
        base,
        case_id=case_id,
        contract=contract,
        purchase_order=po,
        goods_receipt=gr,
        invoice=invoice,
        payment_request=payment,
    )
    history = History(records=())
    notes = ("其余四单按合同自动生成（演示行为），真实场景应逐单上传抽取",)
    return ds, history, notes


def audit_composed(ds: DocumentSet, history: History) -> dict[str, Any]:
    """跑一遍引擎，返回与审核台一致的字段。"""
    from ..agent import run_case

    result = run_case(ds, history)
    verdict = evaluate(ds, history)
    codes = [f.code.value if hasattr(f.code, "value") else str(f.code) for f in result.findings]
    return {
        "case_id": ds.case_id,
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
        "engine_findings": len(verdict.findings),
        "report": result.report,
        "steps": list(result.steps),
    }


__all__ = ["ComposeError", "audit_composed", "compose_document_set"]
