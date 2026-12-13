"""用真实的审核入口验证分期额度和历史占用，冻结评测集保持原样。"""

from datetime import timedelta
from decimal import Decimal

import pytest

from spendguard.agent import run_case
from spendguard.agent.tools import build_registry
from spendguard.contracts import History, Money, PaymentTerm, PaymentTrigger
from spendguard.match.engine import due_amount, evaluate
from spendguard.testing.factories import make_document_set, make_history, paid, replace


def installment(amount="20000"):
    ds = make_document_set()
    terms = (
        PaymentTerm(seq=1, ratio=Decimal("0.30"), trigger=PaymentTrigger.ADVANCE),
        PaymentTerm(seq=2, ratio=Decimal("0.70"), trigger=PaymentTrigger.ACCEPTANCE, days_after_trigger=30),
    )
    return replace(
        ds,
        contract=replace(ds.contract, payment_terms=terms, clauses=()),
        payment_request=replace(ds.payment_request, requested_amount=Money.of(amount)),
    )


@pytest.mark.parametrize("status", ["paid", "in_flight"])
def test_prior_commitment_reduces_available_installment(status):
    ds = installment()
    assert due_amount(ds) == Decimal("36000")
    result = run_case(ds, make_history(paid("OTHER", "30000", status=status)))
    assert not result.can_pay
    assert result.codes == {"payment_term_violation"}
    finding, = result.findings
    assert Decimal(finding.expected) == Decimal("6000")
    assert Decimal(finding.actual) == Decimal("20000")
    assert Decimal(finding.delta) == Decimal("14000")
    assert "30000" in result.report and "6000" in result.report


@pytest.mark.parametrize("amount,allowed", [("6000", True), ("6000.01", True), ("6000.02", False)])
def test_remaining_limit_uses_existing_tolerance(amount, allowed):
    history = make_history(paid("P1", "15000"), paid("P2", "15000", status="in_flight"))
    assert evaluate(installment(amount), history).can_pay is allowed


def test_future_payments_do_not_affect_any_check():
    ds = installment()
    future = paid(ds.invoice.invoice_no, "110000", ds.as_of + timedelta(days=1))
    assert evaluate(ds, make_history(future)).can_pay


def test_same_day_included_and_old_payments_do_not_expire():
    ds = installment()
    history = make_history(paid("A", "15000", ds.as_of), paid("B", "15000", ds.as_of - timedelta(days=200)))
    assert not evaluate(ds, history).can_pay


def test_repeated_snapshots_count_once_even_out_of_order():
    ds = installment()
    pending = replace(paid("A", "15000", status="in_flight"), request_no="OLD")
    settled = replace(pending, status="paid", paid_on=ds.as_of)
    for records in [(pending, pending, settled), (settled, pending)]:
        history = make_history(*records)
        assert evaluate(ds, history).can_pay
        summary = build_registry(ds, history).fn("get_history")()
        assert summary["records"] == 1
        assert Decimal(summary["committed"]) == Decimal("15000")


def test_history_scope_is_shared_by_total_installments_and_tool():
    ds = installment()
    other = replace(paid("A", "115000"), contract_no="OTHER")
    current = replace(paid("B", "15000"), contract_no=ds.contract.contract_no)
    history = make_history(other, current)
    assert evaluate(ds, history).can_pay
    summary = build_registry(ds, history).fn("get_history")()
    assert summary["invoice_nos"] == ["B"]
    assert Decimal(summary["committed"]) == Decimal("15000")


def test_retry_of_current_request_is_blocked_without_double_counting():
    ds = installment()
    retry = replace(paid(ds.invoice.invoice_no, "20000", status="in_flight"),
                    request_no=ds.payment_request.request_no)
    result = evaluate(ds, make_history(retry))
    assert [f.code for f in result.findings] == ["duplicate_payment"]


def test_mixed_currency_history_requires_review():
    ds = installment()
    foreign = replace(paid("A", "1"), amount=Money.of("1", currency="USD"))
    assert not evaluate(ds, make_history(foreign)).can_pay


def test_conflicting_snapshots_require_review():
    ds = installment()
    old = replace(paid("A", "100"), request_no="OLD")
    changed = replace(old, amount=Money.of("200"))
    assert not evaluate(ds, make_history(old, changed)).can_pay


def test_unavailable_installment_history_is_not_an_empty_ledger():
    ds = installment()
    assert evaluate(ds, History()).can_pay
    assert not evaluate(ds).can_pay
    assert not run_case(ds).can_pay


def test_fully_due_keeps_single_total_breach():
    ds = make_document_set()
    verdict = evaluate(ds, make_history(paid("OLD", "5000")))
    assert [f.code for f in verdict.findings] == ["cumulative_over_contract"]


def test_contract_scope_does_not_hide_cross_contract_invoice_reuse():
    ds = installment()
    record = replace(paid(ds.invoice.invoice_no, "120000"), contract_no="OTHER")
    result = evaluate(ds, make_history(record))
    assert [f.code for f in result.findings] == ["duplicate_payment"]


def test_no_request_ids_are_not_merged_by_invoice_or_amount():
    record = paid("OLD", "15000")
    result = evaluate(installment(), make_history(record, record))
    assert not result.can_pay


def test_unavailable_ledger_is_explicit_even_for_full_payment():
    ds = make_document_set()
    history = History(available=False)
    result = run_case(ds, history)
    assert not result.can_pay and result.disposition.value == "manual"
    assert build_registry(ds, history).fn("get_history")()["committed"] is None


def test_already_paid_request_cannot_be_reissued_with_different_invoice():
    ds = installment()
    old = paid("OTHER", "20000", ds.as_of - timedelta(days=200))
    record = replace(old, request_no=ds.payment_request.request_no)
    result = evaluate(ds, make_history(record))
    assert [f.code for f in result.findings] == ["duplicate_payment"]
