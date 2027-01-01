"""D/E workbench acceptance boundaries, using synthetic documents only."""
import pytest
from pydantic import ValidationError
from test_web import fetch


def test_enterprise_entry_and_guest_denial(live_app):
    _, base = live_app
    page = fetch(base, "/enterprise")[2]
    assert b'/operations.js' in page and b'id="operationsPanel"' in page
    script = fetch(base, "/operations.js")
    assert script[0] == 200 and b"OperationsUI" in script[2]
    for route in ("lines", "monthly"):
        assert fetch(base, "/api/procurement/" + route, b"{}", **{"Content-Type": "application/json"})[0] == 403


def sample():
    return dict(po_no="PO", gr_no="GR", invoice_no="INV", request_no="REQ",
                orders=[dict(line_id=k, sku=k, unit="件", quantity=n, unit_price="10.01")
                        for k, n in [("A", "6"), ("B", "4")]],
                receipts=[dict(line_id="G"+k, po_line_id=k, sku=k, unit="件", qty_ordered=n, qty_received=n)
                          for k, n in [("A", "6"), ("B", "4")]],
                invoices=[dict(line_id="I"+k, po_line_id=k, sku=k, unit="件", quantity=n, unit_price="10.01")
                          for k, n in [("B", "4"), ("A", "6")]])


def test_line_review_does_not_net_skus_or_reuse_receipts():
    from spendguard.app.procurement_preview import LineReview
    data = sample()
    assert not LineReview(**data).review()["findings"]
    data["invoices"][0]["quantity"] = "6"
    data["invoices"][1]["quantity"] = "4"
    assert LineReview(**data).review()["findings"]
    data = sample()
    data.update(partial=True)
    data["receipts"][0]["qty_returned"] = "2"
    data["invoices"][1]["quantity"] = "4"
    result = LineReview(**data).review()
    assert result["expected_partial_amount"] == "80.08" and not result["findings"]
    data["prior"] = [dict(receipt_line_key="GR:GA", quantity="1", request_no="PREVIOUS")]
    assert LineReview(**data).review()["findings"]


def test_monthly_preview_dates_tail_and_limits():
    from spendguard.app.procurement_preview import MonthlyReview
    data = dict(total="100.00", planned="100", start="2024-01-31", count=3, as_of="2024-02-29")
    result = MonthlyReview(**data).review()
    assert [i["planned_amount"] for i in result["rows"]] == ["33.33", "33.33", "33.34"]
    assert [i["period_date"] for i in result["rows"]] == ["2024-01-31", "2024-02-29", "2024-03-31"]
    assert result["due_amount"] == "66.66"
    assert MonthlyReview(**data, per_cap="30").review()["due_amount"] == "60.00"
    assert not MonthlyReview(**{**data, "start": None}).review()["reliable"]
    assert not MonthlyReview(**{**data, "planned": "100.01"}).review()["reliable"]
    for amount in (1.25, "1.001", "1e3", "-1"):
        with pytest.raises(ValidationError):
            MonthlyReview(**{**data, "total": amount})


def confirmed_monthly():
    from datetime import date
    from test_sg55_contract_schedule import _ev, H, SELLER
    from spendguard.contracts import Money, PaymentTrigger
    from spendguard.contracts.obligations import ContractVersionDoc, ObligationConfirmation, PaymentObligation

    start = date(2024, 1, 1)
    term = PaymentObligation(node_id="M1", seq=1, stage="progress", label="按月履约",
                             trigger=PaymentTrigger.MONTHLY, planned_amount=Money.of("100.00"),
                             monthly_start=date(2024, 1, 31), installment_count=3, per_period_cap=Money.of("33.34"),
                             evidence=_ev("V1", "按月支付 100.00 元，分三期"), status="confirmed")
    return ContractVersionDoc(
        version=1, contract_no="CT-55", supplier=SELLER.name, doc_version="V1", doc_role="main",
        source_file="V1.pdf", source_hash=H, signed_on=start, effective_from=start, total_amount=Money.of("100"),
        total_amount_evidence=_ev("V1", "合同总额 100.00 元"), requires_acceptance=False, obligations=(term,),
        status="confirmed", submitted_on=start,
        confirmation=ObligationConfirmation(status="confirmed", reviewer="复核岗", confirmed_on=start, reference="M"))


def test_monthly_projection_tracks_contract_and_calendar():
    from datetime import date
    from decimal import Decimal
    from spendguard.app import obligations
    from spendguard.contracts.obligations import ContractObligationBook
    from spendguard.match.calendar import build_payment_calendar

    doc = confirmed_monthly()
    book = ContractObligationBook(contract_no=doc.contract_no, supplier=doc.supplier, version=1, documents=(doc,))
    for day, expected in [(date(2024, 1, 30), "0.00"), (date(2024, 2, 29), "66.66"), (date(2024, 4, 1), "100.00")]:
        row = obligations.view(book, day)["schedule"]["active_obligations"][0]["monthly_plan"]
        assert row["due_amount"] == expected
        assert row["rows"][-1]["planned_amount"] == "33.34"
        calendar = build_payment_calendar(as_of=day, obligation_books=(book,))
        assert sum((n.amount.amount for n in calendar.due_nodes), Decimal("0")) == Decimal(expected)


def test_lines_missing_links_and_unusable_inputs():
    from spendguard.app.procurement_preview import LineReview
    from spendguard.app.workspace import WorkspaceError
    body = sample()
    body["receipts"][0]["po_line_id"] = "B"
    assert LineReview(**body).review()["findings"]
    body = sample()
    body["orders"][0]["unit_price"] = "10.001"
    with pytest.raises(ValidationError):
        LineReview(**body)
    body = sample()
    body["receipts"][0]["qty_returned"] = "7"
    with pytest.raises(WorkspaceError) as err:
        LineReview(**body).review()
    assert err.value.status == 400
    body = sample()
    body["receipts"] = []
    assert LineReview(**body, partial=True).review()["mapping_status"] == "manual"


def test_partial_review_rounds_once_after_summing_exact_products():
    from decimal import getcontext
    from spendguard.app.procurement_preview import LineReview

    body = sample()
    qty = "99999999.5001"
    for key in ("orders", "invoices"):
        row = next(x for x in body[key] if x["sku"] == "A")
        row.update(quantity=qty, unit_price="9999999999999999.99")
        body[key] = [row]
    body["receipts"] = [dict(body["receipts"][0], qty_ordered=qty, qty_received=qty)]
    precision = getcontext().prec
    # Exact product ends in .004999. Rounding first at 28 significant digits gives .0050.
    result = LineReview(**body, partial=True).review()
    assert result["expected_partial_amount"] == "999999995000999999000000.00"
    assert getcontext().prec == precision
    # Two lines produce .009998 and must round to one cent, not zero or two.
    for key in ("orders", "invoices", "receipts"):
        second = dict(body[key][0], sku="B", line_id="B")
        if key != "orders":
            second.update(po_line_id="B", line_id=key + "-B")
        body[key].append(second)
    result = LineReview(**body, partial=True).review()
    assert result["expected_partial_amount"] == "1999999990001999998000000.01"
