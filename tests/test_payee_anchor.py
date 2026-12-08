"""批次 2 的两个修复：收款账户校验（P0-2）与应付锚点（P2-10）。"""

from __future__ import annotations

import datetime
from decimal import Decimal

import pytest

from spendguard.cases.generator import profile
from spendguard.cases.inject import inject_payee
from spendguard.contracts import PayeeAccount, PaymentTerm, PaymentTrigger
from spendguard.match.engine import due_amount, evaluate
from spendguard.testing.factories import make_contract, make_document_set, make_payment


def _codes(ds, hist=None) -> set[str]:
    return {f.code for f in evaluate(ds, hist).findings}


# ---------------------------------------------------------------- 收款账户


def test_payee_mismatch_detected() -> None:
    ds, hist = profile("12000.00", "10", case_id="T-PAYEE")
    m = inject_payee(ds, hist)
    assert _codes(m.ds, m.history) == {"payee_mismatch"}


def test_payee_missing_on_one_side_is_not_judged() -> None:
    """合同没写账户时不能瞎判——这是"数据不完整"，不是"账户错"。"""
    acc = PayeeAccount(bank_name="工商银行", account_no="6222020000000001", account_name="北京云启科技有限公司")
    ds, hist = profile("12000.00", "10", case_id="T-PAYEE2")
    ds2 = make_document_set(
        case_id="T-PAYEE2",
        contract=ds.contract,  # 无 payee_account
        purchase_order=ds.purchase_order,
        goods_receipt=ds.goods_receipt,
        invoice=ds.invoice,
        payment_request=make_payment(requested_amount=ds.payment_request.requested_amount, payee_account=acc),
    )
    assert "payee_mismatch" not in _codes(ds2, hist)


def test_payee_account_masked() -> None:
    acc = PayeeAccount(bank_name="工商银行", account_no="6222020000000001", account_name="甲公司")
    assert acc.masked.endswith("0001")
    assert "622202" not in acc.masked


def test_payee_same_account_is_clean() -> None:
    acc = PayeeAccount(bank_name="工商银行", account_no="6222020000000001", account_name="北京云启科技有限公司")
    ds, hist = profile("12000.00", "10", case_id="T-PAYEE3")
    ds2 = make_document_set(
        case_id="T-PAYEE3",
        contract=ds.contract.model_copy(update={"payee_account": acc}),
        purchase_order=ds.purchase_order,
        goods_receipt=ds.goods_receipt,
        invoice=ds.invoice,
        payment_request=make_payment(requested_amount=ds.payment_request.requested_amount, payee_account=acc),
    )
    assert "payee_mismatch" not in _codes(ds2, hist)


# ---------------------------------------------------------------- 应付锚点


def test_fixed_date_without_anchor_counts_zero() -> None:
    con = make_contract(
        payment_terms=(PaymentTerm(seq=1, ratio=Decimal("1.0"), trigger=PaymentTrigger.FIXED_DATE),)
    )
    ds = make_document_set(contract=con)
    assert due_amount(ds) == Decimal("0.00")


def test_fixed_date_with_past_anchor_counts() -> None:
    anchor = datetime.date(2026, 3, 1)
    con = make_contract(
        payment_terms=(
            PaymentTerm(
                seq=1,
                ratio=Decimal("1.0"),
                trigger=PaymentTrigger.FIXED_DATE,
                days_after_trigger=0,
                anchor_date=anchor,
            ),
        )
    )
    ds = make_document_set(contract=con, as_of=datetime.date(2026, 3, 15))
    assert due_amount(ds) == ds.contract.total_amount.amount


def test_fixed_date_with_future_anchor_counts_zero() -> None:
    anchor = datetime.date(2026, 6, 1)
    con = make_contract(
        payment_terms=(
            PaymentTerm(
                seq=1,
                ratio=Decimal("1.0"),
                trigger=PaymentTrigger.FIXED_DATE,
                anchor_date=anchor,
            ),
        )
    )
    ds = make_document_set(contract=con, as_of=datetime.date(2026, 3, 15))
    assert due_amount(ds) == Decimal("0.00")


@pytest.mark.parametrize("days", [0, 30])
def test_anchor_respects_days_after_trigger(days: int) -> None:
    anchor = datetime.date(2026, 3, 1)
    con = make_contract(
        payment_terms=(
            PaymentTerm(
                seq=1,
                ratio=Decimal("1.0"),
                trigger=PaymentTrigger.FIXED_DATE,
                days_after_trigger=days,
                anchor_date=anchor,
            ),
        )
    )
    ds = make_document_set(contract=con, as_of=datetime.date(2026, 3, 15))
    expected = ds.contract.total_amount.amount if days == 0 else Decimal("0.00")
    assert due_amount(ds) == expected
