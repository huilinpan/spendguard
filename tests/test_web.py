"""通过真实 HTTP 请求锁定网页协议。所有材料均为合成数据。"""
import base64
import json
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import pytest

from spendguard.app import web
from spendguard.ingest import sample


def fetch(base, path, body=None, **headers):
    req = Request(base + path, data=body, headers=headers)
    try:
        resp = build_opener(ProxyHandler({})).open(req, timeout=10)
    except HTTPError as exc:
        resp = exc
    with resp:
        return resp.status, resp.headers, resp.read()


def test_openapi_and_pages(live_app):
    _, base = live_app
    for path in ["/", "/index.html", "/ingest", "/ingest.html", "/installment", "/evidence",
                 "/ledger.js", "/workspace.js", "/coverage.js", "/site.css", "/docs"]:
        status, headers, data = fetch(base, path)
        assert status == 200 and data
        assert headers["Cache-Control"] == "no-store"
        if path in ("/ingest", "/ingest.html"):
            assert "sg_workspace=" in headers["Set-Cookie"]
            assert "HttpOnly" in headers["Set-Cookie"]
    spec = json.loads(fetch(base, "/openapi.json")[2])
    assert spec["info"]["title"].startswith("SpendGuard")
    paths = spec["paths"]
    assert set(paths["/api/ingest/jobs"]) == {"get", "post"}
    assert set(paths["/api/ledger"]) == {"get", "post"}
    assert len(paths) == 22 and all(path.startswith("/api/") for path in paths)
    upload = paths["/api/ingest/extract"]["post"]
    assert set(upload["responses"]) >= {"200", "400", "413", "429", "502"}
    assert "422" not in upload["responses"]
    assert "requestBody" in paths["/api/ingest/bundle"]["post"]


def test_examples_and_unknown_case(http):
    _, client = http
    browser = client()
    assert browser("health") == {"ok": True, "ocr": False}
    assert browser("stats") == {"total": 150, "by_group": {"normal": 45, "anomaly": 105}}
    assert len(browser("cases")) == 150
    example = browser("cases/W3-H008")
    assert example["match"] and len(example["coverage"]) == 15
    with pytest.raises(HTTPError) as err:
        browser("cases/missing")
    assert err.value.code == 404 and json.load(err.value)["error"]


@pytest.mark.parametrize("path,body,why", [
    ("login", b'{"login":"x","password":"private-example"}', "账号"),
    ("ingest/confirm", b'{"session_id":"abc","values":[]}', "单据字段"),
    ("ingest/bundle", b'{"sessions":{},"as_of":"2026-02-29"}', "日期"),
    ("ingest/bundle", b'{"sessions":[]}', "五单"),
    ("ingest/extract", b'{"filename":"example.txt","content_b64":"eA==","manual":"false"}', "格式"),
    ("ingest/extract", b'{"filename":"example.txt","content_b64":"eA==","doc_type":"other"}', "单据类型"),
    ("ingest/extract", b'{"filename":', "JSON"),
])
def test_invalid_request(live_app, path, body, why):
    _, base = live_app
    status, _, data = fetch(base, "/api/" + path, body, **{"Content-Type": "application/json"})
    assert status == 400 and why in json.loads(data)["error"]
    assert b"private-example" not in data


def test_upload_limits_and_content_type(live_app, monkeypatch):
    _, base = live_app
    path = "/api/ingest/extract"
    monkeypatch.setattr(web, "MAX_BODY", 32)
    headers = {"Content-Type": "application/json"}
    for _ in range(5):
        assert fetch(base, path, b"{}")[0] == 415
        assert fetch(base, path, b"x" * 33, **headers)[0] == 413
        assert fetch(base, path, iter([b"x" * 16, b"x" * 17]), **headers)[0] == 413
    assert fetch(base, path, b"{}", **headers, **{"Sec-Fetch-Site": "cross-site"})[0] == 403


def test_manual_and_sample_without_body(live_app):
    _, base = live_app
    status, _, data = fetch(base, "/api/ingest/sample", b"")
    assert status == 200 and len(json.loads(data)["documents"]) == 5
    body = json.dumps({"filename": "demo.txt", "content_b64": base64.b64encode(b"demo").decode(),
                       "doc_type": "invoice", "manual": True}).encode()
    status, _, data = fetch(base, "/api/ingest/extract", body, **{"Content-Type": "application/json"})
    assert status == 200 and json.loads(data)["provider"] == "manual"


def test_guest_sample_two_revisions(http):
    _, client = http
    browser = client()
    start = browser("workspace")["remaining"]
    docs = browser("ingest/sample", {})["documents"]
    ids = {k: doc["session_id"] for k, doc in docs.items()}
    for kind, values in sample.DOCUMENTS.items():
        assert browser("ingest/confirm", {"session_id": ids[kind], "values": values, "revision": 0})["revision"] == 1
    body = {"sessions": ids, "as_of": sample.AS_OF}
    before = browser("ingest/bundle", body)
    assert sorted(before["actual"]) == ["data_invalid", "qty_mismatch"]
    assert before["report_id"] is None and len(before["coverage"]) == 15
    lines = json.loads(sample.DOCUMENTS["goods_receipt"]["lines"])
    lines[0]["qty_received"] = "10"
    edit = {"session_id": ids["goods_receipt"], "values": {"lines": json.dumps(lines)}, "revision": 1}
    assert browser("ingest/confirm", edit)["revision"] == 2
    with pytest.raises(HTTPError) as err:
        browser("ingest/confirm", edit)
    assert err.value.code == 400
    after = browser("ingest/bundle", body)
    assert after["actual"] == ["data_invalid"] and len(after["coverage"]) == 15
    assert after["sources"]["goods_receipt"]["changes"][0]["revision"] == 2
    assert browser("workspace")["remaining"] == start and not browser("workspace")["reports"]


def test_http_model_failure_and_manual_recovery(http, monkeypatch):
    state, client = http
    state.database.guest_pages = 1
    browser = client()

    class Unavailable:
        def extract(self, doc, doc_type):
            raise RuntimeError("external error details")

    monkeypatch.setattr(web.ingest_api, "_provider", Unavailable)
    body = {"filename": "example.txt", "content_b64": "eA==", "doc_type": "invoice"}
    for code in (502, 429):
        with pytest.raises(HTTPError) as err:
            browser("ingest/extract", body)
        assert err.value.code == code
        assert "手工录入" in json.load(err.value)["error"]
    assert browser("ingest/extract", {**body, "manual": True})["provider"] == "manual"
    assert browser("workspace")["remaining"] == 0


def test_deployment_check(live_app, monkeypatch):
    from scripts import check_deploy

    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    assert check_deploy.main([live_app[1]]) == 0
