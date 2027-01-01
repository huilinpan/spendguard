"""Q5. Compare the real exercise, workflow, and replay for the same synthetic input."""
from decimal import Decimal

import pytest

from test_o_workflow import (
    LocalClient, act, board, boot, c, payment, report, role, send, server, start,
)


@pytest.mark.parametrize("changes,total,hits", [
    ({}, "53000.00", ["split"]),
    ({"third": "12000.0"}, "50000.00", ["split"]),
    ({"third": "11999.99"}, "49999.99", []),
    ({"third": "11999.99", "first": "20000.01"}, "50000.00", ["split"]),
    ({"third": "11999.99", "second": "18000.01"}, "50000.00", ["split"]),
    ({"third": "12000", "invoice": "49999.99"}, "50000.00", ["excess", "split"]),
    ({"third": "50000"}, "88000.00", ["excess", "large"]),
    ({"first": "0.01", "second": "0.02", "third": "0.03"}, "0.06", []),
])
def test_payment_matches_draft_and_first_event(c, changes, total, hits):
    request = payment(c.snap["revision"], **changes)
    preview = send(c, "preview", request)
    assert preview["line"] == "50000.00"
    assert (preview["total"], preview["hits"]) == (total, hits)
    assert sum(Decimal(request[k]) for k in ("first", "second", "third")) == Decimal(total)
    assert preview["refs"] == ["FK-X001-1", "FK-X001-2", "FK-X001-3"]
    assert preview["invoice_ref"] == "FP-X001"
    if "split" in hits:
        paid, pending = preview["evidence"]
        assert "FK-X001-1" in paid and "已付" in paid
        assert "FK-X001-2" in pending and "在途" in pending
    assert board(c)["cases"] == []
    item = start(c, **changes)
    assert item["assessment"] == preview
    event, = report(c, item)["events"]
    assert (event["amount"], event["total"], event["hits"]) == (item["payment"]["third"], total, hits)
    role(c, "admin")
    assert boot(c) == c.snap


@pytest.mark.parametrize("original,revision,origin", [
    ("15000", "11999.99", 1),
    ("12000", "11999.99", 1),
    ("11999.99", "12000", 3),
    ("11999.99", "11999.99", None),
])
def test_first_risk_and_actual_reviewer(c, server, original, revision, origin):
    first = start(c, third=original)
    role(c, "approver")
    returned = act(c, "return", first)
    role(c, "operator")
    revised = act(c, "resubmit", returned, material="AUTH-2026-2", third=revision)
    expected = send(c, "preview", payment(c.snap["revision"], third=revision))
    assert revised["assessment"] == expected
    assert revised["elevated"] is (origin is not None)
    events = report(c, revised)["events"]
    assert [e["action"] for e in events] == ["submit", "return", "resubmit"]
    assert next((e["version"] for e in events if e["hits"]), None) == origin
    assert events[-1]["hits"] == expected["hits"]
    assert events[0]["amount"] == first["payment"]["third"]
    assert events[-1]["amount"] == revised["payment"]["third"]
    other = LocalClient(server)
    boot(other)
    assert not board(other)["cases"]
    report(other, revised, 404)
    role(c, "approver")
    decision = act(c, "approve", revised)
    assert decision["state"] == ("elevated" if origin else "checked")
    assert decision["owner"] == ("admin" if origin else "cashier")
    assert report(c, decision)["events"][:3] == events
    role(c, "admin")
    assert boot(c) == c.snap


@pytest.mark.parametrize("invalid", ["12000.001", "12,000.00", "1.2e4", "0"])
def test_failed_preview_preserves_valid_result_and_ledger(c, invalid):
    body = payment(c.snap["revision"], third="11999.99")
    first = send(c, "preview", body)
    send(c, "preview", body | {"third": invalid}, 400)
    assert send(c, "preview", body) == first
    assert not board(c)["cases"] and boot(c) == c.snap


def test_identical_amounts_distinct_documents(c):
    first, second = [send(c, "preview", payment(c.snap["revision"], contract=k))
                     for k in ("HT-001", "HT-002")]
    assert first["total"] == second["total"]
    assert first["supplier"] != second["supplier"]
    assert first["invoice_ref"] != second["invoice_ref"]
    assert set(first["refs"]).isdisjoint(second["refs"])
    assert all("HT-002" in line for line in second["evidence"])
    assert boot(c) == c.snap
