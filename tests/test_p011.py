"""Independent check of the two quantity sources and simulated ledger labels."""
from datetime import date
import json

import pytest

from spendguard.app import ingest_api
from spendguard.app.workspace import Database, Workspace


@pytest.fixture
def audit():
    db = Database()
    guest = Workspace(db, "guest-review")
    def run(received, billed, scenario="empty"):
        drafts = ingest_api.sample_bundle(store=guest)["documents"]
        sessions = {k: v["session_id"] for k, v in drafts.items()}
        for kind, sid in sessions.items():
            values = {}
            if kind == "goods_receipt":
                values["lines"] = json.dumps([dict(sku="A01", qty_ordered="10", qty_received=received)])
            if kind == "invoice":
                # Keep total ex-tax at 10000. Two lines also test aggregate attribution.
                rows = ([dict(sku="A01", quantity="8", unit_price="1250")] if billed == "8" else
                        [dict(sku="A01", quantity="8", unit_price="1100"),
                         dict(sku="A02", quantity="1", unit_price="1200")] if billed == "9" else
                        [dict(sku="A01", quantity="10", unit_price="1000")])
                values["line_items"] = json.dumps(rows)
            ingest_api.confirm_document(sid, values, store=guest, revision=0)
        return ingest_api.audit_bundle(sessions, store=guest, as_of=date(2026,4,30), scenario=scenario)
    try:
        yield run
    finally:
        db.close()


@pytest.mark.parametrize("received,billed", [("8","10"),("10","8"),("8","9"),("10","10")])
def test_quantity_source(audit, received, billed):
    report = audit(received, billed)
    qty = [f for f in report["findings"] if f["code"] == "qty_mismatch"]
    expected = {}
    if received != "10":
        expected["goods_receipt.lines[].qty_accepted"] = ("实收", received)
    if billed != "10":
        expected["invoice.line_items[].quantity"] = ("开票", billed)
    assert len(qty) == len(expected)
    assert {f["field"] for f in qty} == set(expected)
    for f in qty:
        label, count = expected[f["field"]]
        assert (f["expected"],f["actual"]) == ("10",count)
        assert label + " " + count in f["message"]
        assert f["field"] in report["report"] and f["message"] in report["report"]
    assert report["can_pay"] == (not expected)


@pytest.mark.parametrize("scenario,phrase", [("paid","已付"),("in_flight","在途")])
def test_payment_wording(audit, scenario, phrase):
    report = audit("10","10",scenario)
    duplicate, = [f for f in report["findings"] if f["code"] == "duplicate_payment"]
    assert phrase in duplicate["message"] and duplicate["message"] in report["report"]
    assert "in_flight" not in duplicate["message"]
    if scenario == "in_flight":
        assert "已有付款记录" not in report["report"]
    assert not report["can_pay"]
