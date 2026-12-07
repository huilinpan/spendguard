"""W3 评测集生成器：150 条，固定种子、可复现、ground truth 来自注入意图。

分布：
    正常 45（含 6 条边界正常）｜ easy 60 ｜ medium 30 ｜ hard 15

难度定义：
    easy   单点注入，一个异常
    medium 两个不冲突的异常
    hard   边界/掩盖/优先级（如差异恰在容差内、税率错但总额对上、重复付款优先于其他）

**ground truth 不由引擎产生**：`codes` 是注入器写进去的，引擎判不出来就是引擎的错。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from ..contracts import (
    Contract,
    Disposition,
    DocumentSet,
    GoodsReceipt,
    History,
    Invoice,
    LineItem,
    Money,
    PaymentRequest,
    PaymentTerm,
    PaymentTrigger,
    ReceiptLine,
    q2,
)
from ..match.anomaly import AnomalyCode, spec
from ..testing.factories import (
    invoice_amounts,
    make_contract,
    make_document_set,
    make_gr,
    make_invoice,
    make_payment,
    make_po,
)
from .inject import SINGLE_INJECTORS, Mutation

D = Decimal

PROFILES: tuple[tuple[str, str], ...] = (
    ("12000.00", "10"),
    ("8000.00", "10"),
    ("2500.00", "20"),
    ("15000.00", "8"),
)

BENIGN_LABELS = (
    "alias_supplier",
    "same_uscc_renamed",
    "no_contract_tax_rate",
    "split_receipt",
    "no_expiry",
    "as_of_equals_invoice",
    "tax_9_percent",
    "service_no_receipt",
)


@dataclass(frozen=True)
class EvalCase:
    case_id: str
    group: str
    difficulty: str
    codes: tuple[AnomalyCode, ...]
    expected_blocking: bool
    expected_disposition: Disposition
    ds: DocumentSet
    history: History
    label: str = ""


# ---------------------------------------------------------------- 基础档案


def profile(unit_price: str, qty: str, *, tax_rate: str = "0.13", case_id: str) -> tuple[DocumentSet, History]:
    """按单价 × 数量构造一份完全自洽的单据集。"""
    unit = D(unit_price)
    q = D(qty)
    total = q2(unit * q)
    lines = (
        LineItem(line_no=1, description="机架式服务器", sku="SRV-2U-01", quantity=q, unit_price=Money.of(unit_price)),
    )
    rate = D(tax_rate)
    con = make_contract(total_amount=Money.of(total), line_items=lines, tax_rate=rate)
    po = make_po(line_items=lines, total_amount=Money.of(total))
    gr = make_gr(lines=(ReceiptLine(line_no=1, sku="SRV-2U-01", qty_ordered=q, qty_received=q),))
    amounts = invoice_amounts(str(total), tax_rate)
    unit_excl = q2(amounts["amount_excl_tax"].amount / q)
    inv = make_invoice(
        **amounts,
        line_items=(LineItem(line_no=1, sku="SRV-2U-01", quantity=q, unit_price=Money.of(unit_excl)),),
    )
    pay = make_payment(requested_amount=Money.of(total))
    ds = make_document_set(
        case_id=case_id,
        contract=con,
        purchase_order=po,
        goods_receipt=gr,
        invoice=inv,
        payment_request=pay,
    )
    return ds, History()


# ---------------------------------------------------------------- 正常变体


def _benign(label: str, ds: DocumentSet) -> tuple[DocumentSet, History]:
    from ..contracts import Party

    if label == "alias_supplier":
        return _ds(ds, invoice=type(ds.invoice)(**{**ds.invoice.model_dump(), "seller": Party(name="云启科技")})), History()
    if label == "same_uscc_renamed":
        seller = Party(name="北京云启科技有限责任公司", uscc="91110108MA01ABCD2X")
        return _ds(ds, invoice=type(ds.invoice)(**{**ds.invoice.model_dump(), "seller": seller})), History()
    if label == "no_contract_tax_rate":
        con = type(ds.contract)(**{**ds.contract.model_dump(), "tax_rate": None})
        return _ds(ds, contract=con), History()
    if label == "split_receipt":
        gr = ds.goods_receipt
        assert gr is not None
        q = gr.lines[0].qty_received
        half = q / 2
        lines = (
            ReceiptLine(line_no=1, sku="SRV-2U-01", qty_ordered=q - half, qty_received=q - half),
            ReceiptLine(line_no=2, sku="SRV-2U-01", qty_ordered=half, qty_received=half),
        )
        return _ds(ds, goods_receipt=type(gr)(**{**gr.model_dump(), "lines": lines})), History()
    if label == "no_expiry":
        con = type(ds.contract)(**{**ds.contract.model_dump(), "effective_to": None})
        return _ds(ds, contract=con), History()
    if label == "as_of_equals_invoice":
        pay = type(ds.payment_request)(
            **{**ds.payment_request.model_dump(), "issued_on": ds.invoice.issued_on, "submitted_on": ds.invoice.issued_on}
        )
        return _ds(ds, as_of=ds.invoice.issued_on, payment_request=pay), History()
    if label == "tax_9_percent":
        con = type(ds.contract)(**{**ds.contract.model_dump(), "tax_rate": D("0.09")})
        inv = type(ds.invoice)(**{**ds.invoice.model_dump(), **invoice_amounts(str(ds.invoice.amount_incl_tax.amount), "0.09")})
        return _ds(ds, contract=con, invoice=inv), History()
    if label == "service_no_receipt":
        con = type(ds.contract)(
            **{
                **ds.contract.model_dump(),
                "requires_acceptance": False,
                "payment_terms": (PaymentTerm(seq=1, ratio=D("1.0"), trigger=PaymentTrigger.INVOICE, days_after_trigger=0),),
            }
        )
        return _ds(ds, contract=con, goods_receipt=None), History()
    raise ValueError(f"未知正常变体：{label}")


def _ds(m: DocumentSet, **changes) -> DocumentSet:
    return DocumentSet(**{**m.model_dump(), **changes})


# ---------------------------------------------------------------- 判定辅助


def derive_blocking(codes: tuple[AnomalyCode, ...]) -> bool:
    return any(spec(c).default_severity.value == "block" for c in codes)


def derive_disposition(codes: tuple[AnomalyCode, ...]) -> Disposition:
    if not codes:
        return Disposition.PASS
    if AnomalyCode.DUPLICATE_PAYMENT in codes:
        return Disposition.REJECT
    if all(spec(c).remediable for c in codes):
        return Disposition.REMEDIATE
    return Disposition.MANUAL


def _mk(cid: str, group: str, difficulty: str, codes: tuple[AnomalyCode, ...], ds: DocumentSet, hist: History, label: str = "") -> EvalCase:
    return EvalCase(
        case_id=cid,
        group=group,
        difficulty=difficulty,
        codes=codes,
        expected_blocking=derive_blocking(codes),
        expected_disposition=derive_disposition(codes),
        ds=ds,
        history=hist,
        label=label,
    )


# ---------------------------------------------------------------- 组装


def _apply(ds: DocumentSet, hist: History, codes: tuple[AnomalyCode, ...]) -> tuple[DocumentSet, History]:
    for code in codes:
        m: Mutation = SINGLE_INJECTORS[code](ds, hist)
        ds, hist = m.ds, m.history
    return ds, hist


def build_cases() -> list[EvalCase]:
    cases: list[EvalCase] = []

    # ---- 正常 45：8 个良性变体 × 4 个档案，轮转取 45
    normal_idx = 0
    for i in range(45):
        unit, qty = PROFILES[i % len(PROFILES)]
        label = BENIGN_LABELS[i % len(BENIGN_LABELS)]
        ds, hist = profile(unit, qty, case_id=f"W3-N{i + 1:03d}")
        ds, hist = _benign(label, ds)
        # 每 8 条保证有一条纯基准
        if i % 8 == 0:
            ds, hist = profile(unit, qty, case_id=f"W3-N{i + 1:03d}")
            label = "baseline"
        normal_idx += 1
        cases.append(_mk(f"W3-N{i + 1:03d}", "normal", "hard" if label in {"as_of_equals_invoice", "no_expiry"} else "easy", (), ds, hist, label))

    # ---- easy 60：11 类 × 轮转，每类 5–6 条
    codes_cycle = list(SINGLE_INJECTORS)
    for i in range(60):
        code = codes_cycle[i % len(codes_cycle)]
        unit, qty = PROFILES[i % len(PROFILES)]
        ds, hist = profile(unit, qty, case_id=f"W3-E{i + 1:03d}")
        ds, hist = _apply(ds, hist, (code,))
        cases.append(_mk(f"W3-E{i + 1:03d}", "anomaly", "easy", (code,), ds, hist, code.value))

    # ---- medium 30：10 组不冲突组合 × 3
    pairs: tuple[tuple[AnomalyCode, AnomalyCode], ...] = (
        (AnomalyCode.SUPPLIER_MISMATCH, AnomalyCode.QTY_MISMATCH),
        (AnomalyCode.SUPPLIER_MISMATCH, AnomalyCode.AMOUNT_MISMATCH),
        (AnomalyCode.QTY_MISMATCH, AnomalyCode.AMOUNT_MISMATCH),
        (AnomalyCode.AMOUNT_MISMATCH, AnomalyCode.CUMULATIVE_OVER_CONTRACT),
        (AnomalyCode.QTY_MISMATCH, AnomalyCode.DUPLICATE_PAYMENT),
        (AnomalyCode.TAX_RATE_MISMATCH, AnomalyCode.QTY_MISMATCH),
        (AnomalyCode.SUPPLIER_MISMATCH, AnomalyCode.CUMULATIVE_OVER_CONTRACT),
        (AnomalyCode.AMOUNT_MISMATCH, AnomalyCode.TAX_RATE_MISMATCH),
        (AnomalyCode.CURRENCY_MISMATCH, AnomalyCode.SUPPLIER_MISMATCH),
        (AnomalyCode.DUPLICATE_PAYMENT, AnomalyCode.CUMULATIVE_OVER_CONTRACT),
    )
    for i in range(30):
        pair = pairs[i % len(pairs)]
        unit, qty = PROFILES[i % len(PROFILES)]
        ds, hist = profile(unit, qty, case_id=f"W3-M{i + 1:03d}")
        ds, hist = _apply(ds, hist, pair)
        cases.append(_mk(f"W3-M{i + 1:03d}", "anomaly", "medium", pair, ds, hist, "+".join(c.value for c in pair)))

    # ---- hard 15：边界、掩盖、优先级
    hard: list[tuple[str, tuple[AnomalyCode, ...], str, str]] = [
        ("amount_plus_qty", (AnomalyCode.AMOUNT_MISMATCH, AnomalyCode.QTY_MISMATCH), "0", "12000.00"),
        ("tax_wrong_total_kept", (AnomalyCode.TAX_RATE_MISMATCH,), "0", "8000.00"),
        ("dup_only_exact_due", (AnomalyCode.DUPLICATE_PAYMENT,), "1", "2500.00"),
        ("missing_plus_term", (AnomalyCode.MISSING_ACCEPTANCE, AnomalyCode.PAYMENT_TERM_VIOLATION), "2", "12000.00"),
        ("qty_under_delivery", (AnomalyCode.QTY_MISMATCH,), "3", "8000.00"),
        ("amount_95pct", (AnomalyCode.AMOUNT_MISMATCH,), "0", "15000.00"),
        ("time_order_before_gr", (AnomalyCode.TIME_ORDER_VIOLATION,), "1", "12000.00"),
        ("triple_qty_amount_dup", (AnomalyCode.QTY_MISMATCH, AnomalyCode.AMOUNT_MISMATCH, AnomalyCode.DUPLICATE_PAYMENT), "2", "8000.00"),
        ("expired_plus_supplier", (AnomalyCode.CONTRACT_EXPIRED, AnomalyCode.SUPPLIER_MISMATCH), "3", "2500.00"),
        ("cumulative_plus_tax", (AnomalyCode.CUMULATIVE_OVER_CONTRACT, AnomalyCode.TAX_RATE_MISMATCH), "0", "12000.00"),
        ("amount_plus_currency", (AnomalyCode.AMOUNT_MISMATCH, AnomalyCode.CURRENCY_MISMATCH), "1", "15000.00"),
        ("qty_plus_time_order", (AnomalyCode.QTY_MISMATCH, AnomalyCode.TIME_ORDER_VIOLATION), "2", "12000.00"),
        ("dup_plus_amount", (AnomalyCode.DUPLICATE_PAYMENT, AnomalyCode.AMOUNT_MISMATCH), "3", "8000.00"),
        ("supplier_plus_payment_term", (AnomalyCode.SUPPLIER_MISMATCH, AnomalyCode.PAYMENT_TERM_VIOLATION), "0", "2500.00"),
        ("missing_plus_amount", (AnomalyCode.MISSING_ACCEPTANCE, AnomalyCode.AMOUNT_MISMATCH), "1", "12000.00"),
    ]
    for i, (label, codes, pidx, _) in enumerate(hard):
        unit, qty = PROFILES[int(pidx) % len(PROFILES)]
        ds, hist = profile(unit, qty, case_id=f"W3-H{i + 1:03d}")
        ds, hist = _apply(ds, hist, codes)
        cases.append(_mk(f"W3-H{i + 1:03d}", "anomaly", "hard", codes, ds, hist, label))

    return cases


def summary(cases: list[EvalCase]) -> dict[str, int]:
    from collections import Counter

    return dict(Counter(f"{c.group}/{c.difficulty}" for c in cases))
