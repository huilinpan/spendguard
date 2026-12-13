"""异常注入器：在**结构合法**的单据集上精确制造一类异常。

关键设计：注入器只改"该改的那个字段"，保证其余部分依然自洽（否则会被契约层直接拒掉，
或者连带触发别的异常，把 ground truth 弄脏）。

每个注入器返回 `(DocumentSet, History, codes)`，`codes` 就是**ground truth**——
它来自注入意图，不来自引擎判定。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Callable

from ..contracts import (
    Contract,
    DocumentSet,
    History,
    Invoice,
    Money,
    PaidRecord,
    Party,
    PayeeAccount,
    PaymentRequest,
    PaymentTerm,
    PaymentTrigger,
    q2,
)
from ..match.anomaly import AnomalyCode
from ..testing.factories import invoice_amounts

D = Decimal


@dataclass(frozen=True)
class Mutation:
    ds: DocumentSet
    history: History
    codes: tuple[AnomalyCode, ...]


def _inv(m: Invoice, **changes) -> Invoice:
    return Invoice(**{**m.model_dump(), **changes})


def _con(m: Contract, **changes) -> Contract:
    return Contract(**{**m.model_dump(), **changes})


def _pay(m: PaymentRequest, **changes) -> PaymentRequest:
    return PaymentRequest(**{**m.model_dump(), **changes})


def _ds(m: DocumentSet, **changes) -> DocumentSet:
    return DocumentSet(**{**m.model_dump(), **changes})


def _add_history(history: History, record: PaidRecord) -> History:
    return History(records=(*history.records, record))


def total_of(ds: DocumentSet) -> Decimal:
    return ds.contract.total_amount.amount


# ---------------------------------------------------------------- 11 个单点注入


def inject_supplier(ds: DocumentSet, h: History) -> Mutation:
    inv = _inv(ds.invoice, seller=Party(name="北京云启信息技术有限公司"))
    return Mutation(_ds(ds, invoice=inv), h, (AnomalyCode.SUPPLIER_MISMATCH,))


def inject_currency(ds: DocumentSet, h: History) -> Mutation:
    inv = ds.invoice
    usd = {
        "amount_excl_tax": Money(amount=inv.amount_excl_tax.amount, currency="USD"),
        "tax_amount": Money(amount=inv.tax_amount.amount, currency="USD"),
        "amount_incl_tax": Money(amount=inv.amount_incl_tax.amount, currency="USD"),
    }
    return Mutation(_ds(ds, invoice=_inv(inv, **usd)), h, (AnomalyCode.CURRENCY_MISMATCH,))


def inject_expired(ds: DocumentSet, h: History) -> Mutation:
    """合同 2026-12-31 到期，把开票/审核整体推到次年。"""
    issued = date(2027, 1, 5)
    inv = _inv(ds.invoice, issued_on=issued)
    pay = _pay(ds.payment_request, submitted_on=date(2027, 1, 6))
    return Mutation(
        _ds(ds, invoice=inv, payment_request=pay, as_of=date(2027, 1, 10)),
        h,
        (AnomalyCode.CONTRACT_EXPIRED,),
    )


def inject_time_order(ds: DocumentSet, h: History) -> Mutation:
    """开票日早于收货日。"""
    gr = ds.goods_receipt
    assert gr is not None
    inv = _inv(ds.invoice, issued_on=gr.received_on - timedelta(days=4))
    return Mutation(_ds(ds, invoice=inv), h, (AnomalyCode.TIME_ORDER_VIOLATION,))


def inject_duplicate(ds: DocumentSet, h: History) -> Mutation:
    """同号发票已付一半，本次再申请一半——只触发重复付款，不触发累计超限。"""
    half = q2(total_of(ds) / 2)
    pay = _pay(ds.payment_request, requested_amount=Money(amount=half, currency="CNY"))
    record = PaidRecord(
        invoice_no=ds.invoice.invoice_no,
        paid_on=ds.as_of - timedelta(days=1),
        amount=Money(amount=half, currency="CNY"),
        request_no="PAY-OLD-001",
    )
    return Mutation(_ds(ds, payment_request=pay), _add_history(h, record), (AnomalyCode.DUPLICATE_PAYMENT,))


def inject_missing_acceptance(ds: DocumentSet, h: History) -> Mutation:
    """无验收记录。付款条件同步改为"按发票付款"，避免连带触发付款条件异常。"""
    con = _con(
        ds.contract,
        payment_terms=(PaymentTerm(seq=1, ratio=D("1.0"), trigger=PaymentTrigger.INVOICE, days_after_trigger=0),),
    )
    return Mutation(
        _ds(ds, contract=con, goods_receipt=None),
        h,
        (AnomalyCode.MISSING_ACCEPTANCE,),
    )


def inject_qty(ds: DocumentSet, h: History) -> Mutation:
    """实收少 1 台；若订单只有 1 台，则改为多收 1 台。

    不能写成 `received - 1` 了事：1 台订单减 1 会变成"实收 0"，
    那时引擎会同时报「缺验收」，ground truth 就不再是单一异常了。
    """
    gr = ds.goods_receipt
    assert gr is not None
    first = gr.lines[0]
    new_qty = first.qty_received - 1 if first.qty_received > 1 else first.qty_received + 1
    lines = tuple(
        type(ln)(**{**ln.model_dump(), "qty_received": new_qty}) if i == 0 else ln
        for i, ln in enumerate(gr.lines)
    )
    gr2 = type(gr)(**{**gr.model_dump(), "lines": lines})
    return Mutation(_ds(ds, goods_receipt=gr2), h, (AnomalyCode.QTY_MISMATCH,))


def inject_amount(ds: DocumentSet, h: History) -> Mutation:
    """发票少开 5%，请款随之下调——否则会连带触发「付款申请超过发票金额」。

    下调用 `min`：如果别的注入器已经把请款调得更低（比如拆分重复付款），
    不要把它改回去，否则会凭空多出一条累计超限。
    """
    target = q2(total_of(ds) * D("0.95"))
    inv = _inv(ds.invoice, **invoice_amounts(str(target), str(ds.invoice.tax_rate)))
    current = ds.payment_request.requested_amount.amount
    pay = _pay(ds.payment_request, requested_amount=Money(amount=min(current, target), currency="CNY"))
    return Mutation(_ds(ds, invoice=inv, payment_request=pay), h, (AnomalyCode.AMOUNT_MISMATCH,))


def inject_tax_rate(ds: DocumentSet, h: History) -> Mutation:
    """税率改成"与合同不同的那个"，价税合计保持不变（掩盖成"金额没问题"）。

    不能把 0.09 写死：如果合同本来就是 9%，这个"注入"等于没做。
    """
    current = ds.contract.tax_rate if ds.contract.tax_rate is not None else D("0.13")
    other = D("0.13") if current == D("0.09") else D("0.09")
    inv = _inv(ds.invoice, **invoice_amounts(str(ds.invoice.amount_incl_tax.amount), str(other)))
    return Mutation(_ds(ds, invoice=inv), h, (AnomalyCode.TAX_RATE_MISMATCH,))


def inject_cumulative(ds: DocumentSet, h: History) -> Mutation:
    """已付 90%，本次再申请 20% = 110% 超过合同额。"""
    total = total_of(ds)
    paid = q2(total * D("0.9"))
    requested = q2(total * D("0.2"))
    record = PaidRecord(
        invoice_no="INV-OLD-0099",
        paid_on=ds.as_of - timedelta(days=1),
        amount=Money(amount=paid, currency="CNY"),
        request_no="PAY-OLD-099",
    )
    pay = _pay(ds.payment_request, requested_amount=Money(amount=requested, currency="CNY"))
    return Mutation(
        _ds(ds, payment_request=pay),
        _add_history(h, record),
        (AnomalyCode.CUMULATIVE_OVER_CONTRACT,),
    )


def inject_payment_term(ds: DocumentSet, h: History) -> Mutation:
    """60% 验收付 + 40% 一年后付，却申请全额。"""
    con = _con(
        ds.contract,
        payment_terms=(
            PaymentTerm(seq=1, ratio=D("0.6"), trigger=PaymentTrigger.ACCEPTANCE, days_after_trigger=0),
            PaymentTerm(seq=2, ratio=D("0.4"), trigger=PaymentTrigger.FIXED_DATE, days_after_trigger=365),
        ),
    )
    return Mutation(_ds(ds, contract=con), h, (AnomalyCode.PAYMENT_TERM_VIOLATION,))


def inject_buyer(ds: DocumentSet, h: History) -> Mutation:
    """发票抬头开给另一家公司（金额全对，但票不能抵扣）。"""
    inv = _inv(ds.invoice, buyer=Party(name="上海某某贸易有限公司"))
    return Mutation(_ds(ds, invoice=inv), h, (AnomalyCode.BUYER_MISMATCH,))


def inject_over_invoice(ds: DocumentSet, h: History) -> Mutation:
    """合同额度 1.5 倍、申请 1.25 倍，但发票只有 1 倍——超出部分没有票支撑。

    必须先把合同总额抬上去，否则申请额一超就会被付款条件拦住，
    就测不到「超发票」这一条了。
    """
    total = total_of(ds)
    con = _con(ds.contract, total_amount=Money(amount=q2(total * D("1.5")), currency="CNY"))
    pay = _pay(ds.payment_request, requested_amount=Money(amount=q2(total * D("1.25")), currency="CNY"))
    return Mutation(_ds(ds, contract=con, payment_request=pay), h, (AnomalyCode.OVER_INVOICE_AMOUNT,))


def inject_split_payment(ds: DocumentSet, h: History) -> Mutation:
    """历史已付 1,999 + 本次 1,999，两笔单独看都低于 2,000 审批线。"""
    record = PaidRecord(
        invoice_no="INV-OLD-999",
        paid_on=ds.invoice.issued_on - timedelta(days=10),
        amount=Money(amount=D("1999.00"), currency="CNY"),
        request_no="PAY-OLD-999",
        supplier=ds.contract.supplier.name,
    )
    pay = _pay(ds.payment_request, requested_amount=Money(amount=D("1999.00"), currency="CNY"))
    return Mutation(_ds(ds, payment_request=pay), _add_history(h, record), (AnomalyCode.SPLIT_PAYMENT,))


def inject_dup_in_request(ds: DocumentSet, h: History) -> Mutation:
    """同一次申请里把同一张发票写两遍（账本还没更新时也能发现）。"""
    inv_no = ds.invoice.invoice_no
    pay = _pay(ds.payment_request, invoice_nos=(inv_no, inv_no))
    return Mutation(_ds(ds, payment_request=pay), h, (AnomalyCode.DUPLICATE_PAYMENT,))


def inject_gr_before_po(ds: DocumentSet, h: History) -> Mutation:
    """先收货、后补订单（倒签）。金额数量全都对得上，只是顺序不对。"""
    gr = ds.goods_receipt
    assert gr is not None
    po = ds.purchase_order
    created = gr.received_on + timedelta(days=3)
    po2 = type(po)(**{**po.model_dump(), "created_on": created, "approved_on": created + timedelta(days=1)})
    return Mutation(_ds(ds, purchase_order=po2), h, (AnomalyCode.TIME_ORDER_VIOLATION,))


def inject_payee(ds: DocumentSet, h: History) -> Mutation:
    """合同约定账户 vs 本次打款账户不一致（典型 BEC：供应商邮箱被盗后改账号）。"""
    agreed = PayeeAccount(
        bank_name="工商银行北京分行",
        account_no="6222020000000001",
        account_name=ds.contract.supplier.name,
    )
    actual = PayeeAccount(
        bank_name="建设银行上海分行",
        account_no="6227000000000002",
        account_name=ds.contract.supplier.name,
    )
    con = _con(ds.contract, payee_account=agreed)
    pay = _pay(ds.payment_request, payee_account=actual)
    return Mutation(_ds(ds, contract=con, payment_request=pay), h, (AnomalyCode.PAYEE_MISMATCH,))


SINGLE_INJECTORS: dict[AnomalyCode, Callable[[DocumentSet, History], Mutation]] = {
    AnomalyCode.SUPPLIER_MISMATCH: inject_supplier,
    AnomalyCode.CURRENCY_MISMATCH: inject_currency,
    AnomalyCode.CONTRACT_EXPIRED: inject_expired,
    AnomalyCode.TIME_ORDER_VIOLATION: inject_time_order,
    AnomalyCode.DUPLICATE_PAYMENT: inject_duplicate,
    AnomalyCode.MISSING_ACCEPTANCE: inject_missing_acceptance,
    AnomalyCode.QTY_MISMATCH: inject_qty,
    AnomalyCode.AMOUNT_MISMATCH: inject_amount,
    AnomalyCode.TAX_RATE_MISMATCH: inject_tax_rate,
    AnomalyCode.CUMULATIVE_OVER_CONTRACT: inject_cumulative,
    AnomalyCode.PAYMENT_TERM_VIOLATION: inject_payment_term,
    AnomalyCode.BUYER_MISMATCH: inject_buyer,
    AnomalyCode.OVER_INVOICE_AMOUNT: inject_over_invoice,
    AnomalyCode.SPLIT_PAYMENT: inject_split_payment,
    AnomalyCode.PAYEE_MISMATCH: inject_payee,
}


# 真实性套件专用：不参与 W3 的循环注入（避免同一码重复占位）
AUTH_INJECTORS: dict[AnomalyCode, Callable[[DocumentSet, History], Mutation]] = {
    AnomalyCode.BUYER_MISMATCH: inject_buyer,
    AnomalyCode.OVER_INVOICE_AMOUNT: inject_over_invoice,
    AnomalyCode.DUPLICATE_PAYMENT: inject_dup_in_request,
    AnomalyCode.TIME_ORDER_VIOLATION: inject_gr_before_po,
    AnomalyCode.CONTRACT_EXPIRED: inject_expired,
    AnomalyCode.SPLIT_PAYMENT: inject_split_payment,
    AnomalyCode.PAYEE_MISMATCH: inject_payee,
}
