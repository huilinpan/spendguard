"""Public examples must never read from or write to the enterprise ledger."""
from http.cookiejar import CookieJar
import json
from urllib.request import build_opener, HTTPCookieProcessor, ProxyHandler, Request
from urllib.error import HTTPError

import pytest


def visitor(base):
    opener = build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()))

    def request(path, payload=None):
        data = json.dumps(payload).encode() if payload is not None else None
        req = Request(base + path, data, {"Content-Type": "application/json"})
        with opener.open(req, timeout=10) as resp:
            return json.load(resp) if path.startswith("/api/") else resp.read().decode()

    return request


def test_guest_data_boundaries(live_app):
    state, base = live_app
    assert state.demo_db is not state.database
    assert not state.demo_db.url
    user, other = visitor(base), visitor(base)
    with pytest.raises(HTTPError) as err:
        user("/api/preview/sample", {})
    assert err.value.code == 401
    assert 'data-preview="local"' in user("/ingest")
    assert 'data-preview="local"' not in user("/enterprise")
    assert other("/api/workspace")["company"] == ""
    other("/ingest")
    status = user("/api/preview/workspace")
    assert not status["ocr"] and not status["accounts"] and not status["reports"]
    demo = user("/api/preview/sample", {})
    sid = demo["documents"]["contract"]["session_id"]
    body = dict(session_id=sid, values={}, revision=0)
    for client, url in [(other, "/api/preview/confirm"), (user, "/api/ingest/confirm")]:
        with pytest.raises(HTTPError) as err:
            client(url, body)
        assert err.value.code in {400, 404}
    assert user("/api/preview/confirm", body)["revision"] == 1


def test_guest_invoice_audit(live_app):
    _, base = live_app
    client = visitor(base)
    client("/ingest")
    sample = client("/api/preview/sample", {})
    sessions = {k: doc["session_id"] for k, doc in sample["documents"].items()}
    for sid in sessions.values():
        client("/api/preview/confirm", dict(session_id=sid, values={}, revision=0))
    payload = dict(sessions=sessions, demo_history="empty", as_of=sample["as_of"])
    first = client("/api/preview/bundle", payload)
    assert {f["code"] for f in first["findings"]} == {"qty_mismatch"}
    payload["demo_history"] = "paid"
    paid = client("/api/preview/bundle", payload)
    assert paid["report_id"] is None
    assert {"duplicate_payment", "cumulative_over_contract"} <= {f["code"] for f in paid["findings"]}
    with pytest.raises(HTTPError) as err:
        client("/api/preview/investigate", dict(payload, snapshot=first["snapshot"]))
    assert err.value.code == 409
    reply = client("/api/preview/investigate", dict(payload, snapshot=paid["snapshot"]))
    assert reply["status"] == "paid" and reply["external_requests"] == 0
    assert client("/api/preview/workspace")["reports"] == []
