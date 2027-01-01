"""J · late workers, exact file round trips and old/new reader safeguards."""
import json
import os
from pathlib import Path
import secrets
import time
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import pytest

from payment_story import story
from spendguard.app import exchange_v54 as ex, ingest_api, jobs, ops_v54 as ops, team
from spendguard.app.workspace import Database, WorkspaceError, _digest
from test_jobs import FILE, Fake
from test_p1_governance import bank, blocked_import, invoice, submitted


@pytest.fixture
def users():
    db = Database(os.getenv("SG_TEST_DATABASE_URL"))
    try:
        yield story(db)
    finally:
        db.close()


def test_delivery_panel():
    root = Path(__file__).resolve().parents[1] / "app/static"
    assert 'id="deliveryPanel"' in (root / "ingest.html").read_text("utf8")
    code = (root / "delivery.js").read_text("utf8")
    for endpoint in ("ops/runtime", "ops/recover-jobs", "exchange/schema", "exchange/preflight",
                     "exchange/import", "exchange/export"):
        assert endpoint in code


@pytest.mark.parametrize("loss", ["timeout", "expiry", "recovered"])
def test_late_worker_cannot_publish_or_leave_unreachable_draft(users, monkeypatch, loss):
    admin, op = users[:2]
    db = admin.db
    monkeypatch.setattr(ingest_api, "_provider", Fake)
    key = jobs.submit(op, FILE)["id"]
    assert jobs.submit(op, FILE)["duplicate"]
    original = ingest_api.extract_document
    def invalidate(*args, **kwargs):
        result = original(*args, **kwargs)
        with db.transaction() as q:
            field = "expires" if loss == "expiry" else "lease"
            q(f"UPDATE sg_ocr_jobs SET {field}=0 WHERE id=?", (key,))
        if loss == "recovered":
            assert ops.recover_jobs_and_cleanup(admin)["failed_timeout_jobs"] == 1
        return result
    monkeypatch.setattr(ingest_api, "extract_document", invalidate)
    def state():
        with db.transaction() as q:
            return (q("SELECT COUNT(*) FROM sg_drafts WHERE owner=?", (op.owner,)).fetchone()[0],
                    q("SELECT state,result FROM sg_ocr_jobs WHERE id=?", (key,)).fetchone())
    before = state()[0]
    pages = op.status()["remaining"]
    assert jobs.process_one(db)
    assert state()[0] == before
    assert not state()[1] or state()[1][1] is None
    ops.recover_jobs_and_cleanup(admin)
    if loss == "expiry":
        assert state()[1] is None
    else:
        jobs.retry(op, key)
        monkeypatch.setattr(ingest_api, "extract_document", original)
        assert jobs.process_one(db)
        assert jobs.result(op, key)["revision"] == 0
        assert state()[0] == before + 1
    assert op.status()["remaining"] == pages - 1


def test_expired_lease_cannot_renew_or_charge(users, monkeypatch):
    op = users[1]
    monkeypatch.setattr(ingest_api, "_provider", Fake)
    key = jobs.submit(op, FILE)["id"]
    before = op.status()["remaining"]
    with op.db.transaction() as q:
        q("UPDATE sg_ocr_jobs SET state='running',attempts=1,lease=0 WHERE id=?", (key,))
    with pytest.raises(WorkspaceError):
        jobs.JobSpace(op.db, op.owner, op.company, key, 1).reserve(1)
    assert before == op.status()["remaining"]
    assert ops.recover_jobs_and_cleanup(users[0])["requeued_timeout_jobs"] == 1
    assert jobs.process_one(op.db)


def test_other_company_submission_does_not_take_over_job(users, monkeypatch):
    admin, op = users[:2]
    monkeypatch.setattr(ingest_api, "_provider", Fake)
    key = jobs.submit(op, FILE)["id"]
    with op.db.transaction() as q:
        q("UPDATE sg_ocr_jobs SET state='running',attempts=1,lease=0 WHERE id=?", (key,))
    jobs.submit(story(op.db)[1], FILE)
    assert ops.get_runtime_monitor(admin)["queue"]["stale_running_lease_expired"] == 1
    assert ops.recover_jobs_and_cleanup(admin)["requeued_timeout_jobs"] == 1
    while jobs.process_one(op.db):
        pass


@pytest.mark.parametrize("fmt", ["json", "csv"])
@pytest.mark.parametrize("amount", ["1_000.01", "1e2", "+200", "1.001"])
def test_decimal_literal_only(users, fmt, amount):
    blocked_import(users, submitted("bank_entries", [bank(amount=amount)], fmt=fmt), 400)


@pytest.mark.parametrize("fmt", ["json", "csv"])
def test_mixed_payload_is_not_silently_ignored(users, fmt):
    req = submitted("open_items", [invoice()]).model_copy(update={
        "format": fmt, "csv_text": submitted("open_items", [invoice(original_amount="1.01")], fmt="csv").csv_text})
    blocked_import(users, req, 400)


@pytest.mark.parametrize("dataset", ["open_items", "bank_entries"])
@pytest.mark.parametrize("fmt", ["json", "csv"])
def test_multi_currency_book_per_currency_roundtrip(users, dataset, fmt):
    other = story(users[0].db)
    for code, amount in [("USD", "9007199254740993.01"), ("JPY", "123.00")]:
        row = (invoice(original_amount=amount, source_ref=code) if dataset == "open_items" else
               bank(account_label=code, amount=amount, bank_txn_id=code))
        row.update(currency=code, external_source_system="合成", source_ref_ext="REF-" + code)
        req = submitted(dataset, [row], batch=code)
        assert ex.import_exchange(users[4], req)["inserted_count"] == 1
    assert ex.export_exchange(users[0], dataset=dataset)["record_count"] == 2
    for code in ("USD", "JPY"):
        out = ex.export_exchange(users[5], dataset=dataset, fmt=fmt, currency=code)
        assert out["record_count"] == 1 and out["source_version"] == 2
        payload = {"csv_text": out["csv_text"]} if fmt == "csv" else {"records_text": json.dumps(out["records"])}
        req = ex.ExchangeImportRequest(schema_version="v2", dataset=dataset, format=fmt, batch_id=code,
                                       expected_currency=code, **payload)
        assert ex.preflight_exchange(other[1], req)["would_insert"] == 1
        assert ex.import_exchange(other[4], req)["inserted_count"] == 1
        assert ex.import_exchange(other[4], req)["duplicate_batch"]
        result = ex.export_exchange(other[5], dataset=dataset, currency=code)
        assert result["content_sha256"] == out["content_sha256"]
        assert result["records"][0]["source_ref_ext"] == "REF-" + code
    with pytest.raises(WorkspaceError):
        ex.export_exchange(users[0], dataset=dataset, currency="XXX")


def test_duplicate_json_key_rejected_at_http_boundary(users, live_app, monkeypatch):
    cash = users[4]
    if not cash.db.url:
        pytest.skip("isolated PG required")
    state, base = live_app
    monkeypatch.setattr(state, "database", cash.db)
    token = secrets.token_urlsafe(32)
    with cash.db.transaction() as q:
        q("INSERT INTO sg_logins(digest,account,expires) VALUES (?,?,?)",
          (_digest(token), cash.actor, int(time.time()) + 180))
    body = submitted("open_items", [invoice()]).model_dump_json().replace(
        '"original_amount":', '"original_amount":"0.01","original_amount":')
    for path in ("preflight", "import"):
        req = Request(base + "/api/exchange/" + path, data=body.encode(),
                      headers={"Cookie": "sg_workspace=" + token, "Content-Type": "application/json"})
        with pytest.raises(HTTPError) as err:
            build_opener(ProxyHandler({})).open(req, timeout=10)
        assert err.value.code == 400 and b"0.01" not in err.value.read()
    assert ex.export_exchange(users[5], dataset="open_items")["record_count"] == 0


@pytest.mark.parametrize("value", ['[{"amount":1,"amount":2}]', '[[]]', '[]', 'not JSON', '[{"amount":1.2}]'])
def test_bad_text_payload_rolls_back(users, value):
    req = ex.ExchangeImportRequest(schema_version="v2", dataset="bank_entries", format="json",
                                   batch_id="J", records_text=value)
    blocked_import(users, req, 400)


def test_revoked_service_access(users):
    admin, cash, observer = users[0], users[4], users[5]
    for member in (cash, observer):
        team.change(admin, team.Change(actor=member.actor, role=member.role, version=1, active=False))
    for call in (lambda: ops.get_runtime_monitor(observer),
                 lambda: ex.export_exchange(observer, dataset="open_items"),
                 lambda: ex.import_exchange(cash, submitted("open_items", [invoice()]))):
        with pytest.raises(WorkspaceError) as err:
            call()
        assert err.value.status == 403
