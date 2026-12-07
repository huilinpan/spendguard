"""契约层测试：结构合法、业务异常不在这里报错。"""

from __future__ import annotations

from decimal import Decimal

import pytest
from pydantic import ValidationError

from spendguard.testing.factories import (
    make_contract,
    make_document_set,
    make_gr,
    make_invoice,
    make_po,
    make_payment,
)
from spendguard.contracts import (
    Money,
    Party,
    ReceiptLine,
    normalize_party_name,
    q2,
)

D = Decimal


# ---------------------------------------------------------------- 基准


def test_baseline_set_is_valid() -> None:
    ds = make_document_set()
    assert ds.contract.contract_no == ds.purchase_order.contract_no
    assert ds.goods_receipt.po_no == ds.purchase_order.po_no
    assert ds.invoice.invoice_no in ds.payment_request.invoice_nos
    assert ds.payment_request.requested_amount.amount == D("120000.00")


def test_business_inconsistency_is_not_a_schema_error() -> None:
    """金额与订单不符属于业务异常，契约层必须放行，交给 match/ 产出 Finding。"""
    inv = make_invoice(
        amount_excl_tax=Money.of("101769.91"),
        tax_amount=Money.of("13230.09"),
        amount_incl_tax=Money.of("115000.00"),
    )
    ds = make_document_set(invoice=inv)
    assert ds.invoice.amount_incl_tax.amount != ds.purchase_order.total_amount.amount


# ---------------------------------------------------------------- Money


def test_money_rejects_cross_currency() -> None:
    with pytest.raises(ValueError, match="币种不一致"):
        _ = Money.of("1.00", "CNY") + Money.of("1.00", "USD")


def test_money_rejects_float_multiplication() -> None:
    with pytest.raises(TypeError):
        _ = Money.of("100.00") * 1.13  # type: ignore[operator]


def test_money_multiplication_is_exact() -> None:
    got = Money.of("12000.00") * D("10")
    assert got.amount == D("120000.00")


def test_q2_rounds_half_up() -> None:
    assert q2(D("0.005")) == D("0.01")
    assert q2(D("0.004")) == D("0.00")
    assert q2(D("106194.6902654867")) == D("106194.69")


def test_money_rejects_more_than_two_decimals() -> None:
    with pytest.raises(ValidationError):
        Money(amount=D("1.234"))


# ---------------------------------------------------------------- 发票算术


def test_invoice_rejects_bad_totals() -> None:
    with pytest.raises(ValidationError, match="价税合计"):
        make_invoice(amount_incl_tax=Money.of("120000.00"), amount_excl_tax=Money.of("100000.00"))


def test_invoice_rejects_tax_not_matching_rate() -> None:
    with pytest.raises(ValidationError, match="税额"):
        make_invoice(amount_excl_tax=Money.of("106194.69"), tax_amount=Money.of("9560.00"))


# ---------------------------------------------------------------- 行项目 / 单据


def test_po_total_must_equal_lines() -> None:
    with pytest.raises(ValidationError, match="订单行合计"):
        make_po(total_amount=Money.of("130000.00"))


def test_contract_payment_ratio_must_not_exceed_one() -> None:
    from spendguard.contracts import PaymentTerm, PaymentTrigger

    with pytest.raises(ValidationError, match="比例合计"):
        make_contract(
            payment_terms=(
                PaymentTerm(seq=1, ratio=D("0.7"), trigger=PaymentTrigger.ADVANCE),
                PaymentTerm(seq=2, ratio=D("0.5"), trigger=PaymentTrigger.ACCEPTANCE),
            )
        )


def test_receipt_rejected_cannot_exceed_received() -> None:
    with pytest.raises(ValidationError, match="拒收"):
        ReceiptLine(line_no=1, qty_ordered=D("10"), qty_received=D("9"), qty_rejected=D("10"))


def test_receipt_accepted_quantity() -> None:
    line = ReceiptLine(line_no=1, qty_ordered=D("10"), qty_received=D("10"), qty_rejected=D("1"))
    assert line.qty_accepted == D("9")


# ---------------------------------------------------------------- 不可变 / 严格


def test_models_are_frozen() -> None:
    contract = make_contract()
    with pytest.raises(ValidationError):
        contract.total_amount = Money.of("1.00")  # type: ignore[misc]


def test_extra_fields_forbidden() -> None:
    with pytest.raises(ValidationError):
        make_contract(unexpected_field="x")


def test_source_hash_must_be_sha256_hex() -> None:
    with pytest.raises(ValidationError):
        make_contract(source_hash="not-a-hash")


# ---------------------------------------------------------------- 主体归一


def test_party_normalization_ignores_suffix_and_width() -> None:
    assert normalize_party_name("北京云启科技有限公司") == normalize_party_name("北京云启科技")
    assert normalize_party_name("北京 云启科技（有限）公司") == normalize_party_name("北京云启科技有限公司")


def test_party_same_as_by_alias() -> None:
    a = Party(name="北京云启科技有限公司", aliases=("云启科技",))
    b = Party(name="云启科技")
    assert a.same_as(b)


def test_party_same_as_false_for_different_entity() -> None:
    a = Party(name="北京云启科技有限公司")
    b = Party(name="北京云启信息技术有限公司")
    assert not a.same_as(b)


def test_party_same_as_prefers_uscc() -> None:
    a = Party(name="甲公司", uscc="91110108MA01ABCD2X")
    b = Party(name="乙公司", uscc="91110108MA01ABCD2X")
    assert a.same_as(b)


# ---------------------------------------------------------------- 引用完整性


def test_document_set_detects_broken_reference() -> None:
    with pytest.raises(ValidationError, match="收货单关联订单号"):
        make_document_set(goods_receipt=make_gr(po_no="PO-OTHER"))


def test_payment_cannot_reference_unknown_invoice() -> None:
    with pytest.raises(ValidationError, match="未知发票"):
        make_document_set(payment_request=make_payment(invoice_nos=("INV-NOT-EXIST",)))
