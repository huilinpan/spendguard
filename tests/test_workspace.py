"""应用层隔离、OCR 预算和 PostgreSQL 恢复。集成测试只连接显式指定的测试库。"""
import base64
import json
import os
import secrets
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from http.cookiejar import CookieJar
from http.server import ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.request import HTTPCookieProcessor, ProxyHandler, Request, build_opener

import pytest

from scripts.serve import Handler
from spendguard.app import ingest_api
from spendguard.app.workspace import Database, WorkspaceError
from spendguard.ingest import sample
from spendguard.ingest.loader import IngestError
from spendguard.ingest.providers import GLMProvider
from spendguard.ingest.session import SessionNotFound

PG = os.getenv("SG_TEST_DATABASE_URL")
requires_pg = pytest.mark.skipif(not PG, reason="请提供独立 PostgreSQL 测试库 SG_TEST_DATABASE_URL")


def fields():
    return {"login": secrets.token_hex(10), "password": secrets.token_hex(12),
            "company": "测试企业", "invite": "test-only"}


def submit(space):
    bundle = ingest_api.sample_bundle(store=space)
    ids = {k: v["session_id"] for k, v in bundle["documents"].items()}
    for kind, values in sample.DOCUMENTS.items():
        ingest_api.confirm_document(ids[kind.value], values, store=space, revision=0)
    return ids


def concurrent_budget(space):
    def take(_):
        try:
            space.reserve(2)
            return 2
        except WorkspaceError as exc:
            assert exc.status == 429
            return 0

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(take, range(15))) == 10
    assert space.status()["remaining"] == 1


def test_guest_limit_is_shared():
    db = Database(guest_pages=11)
    concurrent_budget(db.resolve("g.one"))
    assert db.resolve("g.two").status()["remaining"] == 1
    with pytest.raises(WorkspaceError):
        db.resolve("g.two").reserve(2)


def test_guest_draft_and_revision():
    db = Database()
    a, b = db.resolve("g.one"), db.resolve("g.two")
    ids = submit(a)
    with pytest.raises(SessionNotFound):
        b.get(ids["invoice"])
    with pytest.raises(IngestError):
        ingest_api.confirm_document(ids["invoice"], {}, store=a, revision=0)
    assert a.get(ids["invoice"]).revision == 1
    report = ingest_api.audit_bundle(ids, store=a, as_of=date.fromisoformat(sample.AS_OF))
    assert "qty_mismatch" in report["actual"]
    assert a.archive(report) is None and not a.recent()
    assert a.status()["remaining"] == 50
    with db.transaction() as query:
        query("UPDATE sg_drafts SET expires=0")
    with pytest.raises(SessionNotFound):
        a.get(ids["contract"])


def test_model_and_manual_modes(monkeypatch):
    space = Database(guest_pages=2).resolve("g.one")
    calls = []

    def chat(messages):
        calls.append(messages)
        if len(calls) == 2:
            raise RuntimeError("model service unavailable")
        return '{"fields":{"invoice_no":{"value":"SAMPLE-345","confidence":0.94}}}'

    monkeypatch.setattr(ingest_api, "_provider", lambda: GLMProvider(api_key="stub", chat=chat))
    file = ("invoice.txt", base64.b64encode(b"SAMPLE-345").decode(), "invoice")
    result = ingest_api.extract_document(*file, store=space)
    assert result["provider"] == "glm"
    assert space.status()["remaining"] == 1
    with pytest.raises(WorkspaceError) as failure:
        ingest_api.extract_document(*file, store=space)
    assert failure.value.status == 502 and "unavailable" not in str(failure.value)
    with pytest.raises(WorkspaceError) as failure:
        ingest_api.extract_document(*file, store=space)
    assert failure.value.status == 429
    assert ingest_api.extract_document(*file, store=space, manual=True)["provider"] == "manual"
    assert len(calls) == 2


def test_guest_accounts_disabled():
    with pytest.raises(WorkspaceError):
        Database().authenticate(fields(), create=True)


def test_over_budget_pdf_never_reaches_model(monkeypatch):
    import pymupdf

    calls = []
    monkeypatch.setattr(ingest_api, "_provider", lambda: GLMProvider(api_key="stub", chat=calls.append))
    space = Database(guest_pages=3).resolve("g.example")
    with pymupdf.open() as pdf:
        for _ in range(5):
            pdf.new_page(width=100, height=100)
        file = ("demo.pdf", base64.b64encode(pdf.tobytes()).decode(), "contract")
    with pytest.raises(WorkspaceError) as err:
        ingest_api.extract_document(*file, store=space)
    assert err.value.status == 429 and not calls
    assert space.status()["remaining"] == 3
    manual = ingest_api.extract_document(*file, store=space, manual=True)
    assert manual["provider"] == "manual" and "第 5 页" in manual["read_warning"]


@pytest.fixture
def http():
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.database = Database()
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def client():
            opener = build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()))

            def request(path, payload=None):
                data = json.dumps(payload).encode() if payload is not None else None
                req = Request(f"http://127.0.0.1:{server.server_port}/api/" + path, data,
                              {"Content-Type": "application/json"})
                with opener.open(req, timeout=10) as resp:
                    return json.load(resp)
            return request

        try:
            yield server, client
        finally:
            server.shutdown()
            thread.join()


def test_http_guest_sample(http):
    _, client = http
    a, b = client(), client()
    assert not a("workspace")["accounts"]
    docs = a("ingest/sample", {})["documents"]
    sid = docs["contract"]["session_id"]
    assert not a("ingest/session/" + sid)["confirmed"]
    with pytest.raises(HTTPError) as exc:
        b("ingest/session/" + sid)
    assert exc.value.code == 400


@requires_pg
def test_postgres_concurrent_usage_and_restart():
    db = Database(PG, signup="test-only", company_pages=11)
    u, v = fields(), fields()
    a = db.resolve(db.authenticate(u, create=True))
    b = db.resolve(db.authenticate(v, create=True))
    concurrent_budget(a)
    assert b.status()["remaining"] == 11
    ids = submit(a)
    after = Database(PG, company_pages=11)
    restored = after.resolve(after.authenticate(u))
    assert restored.status()["remaining"] == 1
    assert restored.get(ids["contract"]).confirmed["contract_no"] == "DEMO-C01"
    with pytest.raises(IngestError):
        ingest_api.audit_bundle(ids, store=b)
    report = ingest_api.audit_bundle(ids, store=restored, as_of=date.fromisoformat(sample.AS_OF))
    key = restored.archive(report)
    assert key == restored.archive(report)
    assert len(a.recent()) == 1 and not b.recent()
    assert a.read_report(key)["sources"] == report["sources"]
    with pytest.raises(WorkspaceError) as exc:
        b.read_report(key)
    assert exc.value.status == 404


@requires_pg
def test_postgres_account_lifecycle(http):
    server, client = http
    server.database = Database(PG, signup="test-only")
    browser = client()
    u = fields()
    with pytest.raises(HTTPError) as exc:
        browser("register", {**u, "invite": ""})
    assert exc.value.code == 403
    assert browser("register", u)["ok"]
    assert browser("workspace")["company"] == u["company"]
    docs = browser("ingest/sample", {})["documents"]
    ids = {k: doc["session_id"] for k, doc in docs.items()}
    for kind, values in sample.DOCUMENTS.items():
        assert browser("ingest/confirm", {"session_id": ids[kind], "values": values})["ok"]
    report = browser("ingest/bundle", {"sessions": ids, "as_of": sample.AS_OF})
    key = report["report_id"]
    assert browser("logout", {})["ok"]
    assert not browser("workspace")["reports"]
    server.database = Database(PG)
    assert browser("login", u)["ok"]
    assert browser("workspace")["reports"][0]["id"] == key
    assert len(browser("reports/" + key)["coverage"]) == 15
