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
                 "/ledger.js", "/workspace.js", "/desk.js", "/intake.js", "/team.js", "/scopes.js", "/approvals.js", "/finance.js", "/treasury.js", "/assistant.js", "/coverage.js", "/metrics.js", "/scheduling.js", "/closing.js", "/extensions.js",
                 "/site.css", "/docs"]:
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
    assert set(paths["/api/payees"]) == {"get", "post"}
    assert set(paths["/api/payees/decision"]) == {"post"}
    assert set(paths["/api/obligations"]) == {"get"}
    assert set(paths["/api/obligations/extract"]) == {"post"}
    assert set(paths["/api/obligations/confirm"]) == {"post"}
    assert set(paths["/api/budgets"]) == {"get", "post"}
    assert set(paths["/api/budgets/reserve"]) == {"post"}
    assert set(paths["/api/budgets/commit"]) == {"post"}
    assert set(paths["/api/budgets/release"]) == {"post"}
    assert set(paths["/api/calendar"]) == {"get"}
    assert set(paths["/api/open-items"]) == {"get"}
    assert set(paths["/api/open-items/import"]) == {"post"}
    assert set(paths["/api/bank-entries"]) == {"get"}
    assert set(paths["/api/bank-entries/import"]) == {"post"}
    assert set(paths["/api/reconciliation/candidates"]) == {"get"}
    assert set(paths["/api/reconciliation/decide"]) == {"post"}
    assert set(paths["/api/reconciliation/allocations"]) == {"get", "post"}
    assert set(paths["/api/reconciliation/allocations/reverse"]) == {"post"}
    assert set(paths["/api/receivables/aging"]) == {"get"}
    assert set(paths["/api/receivables/promises"]) == {"post"}
    assert set(paths["/api/receivables/disputes"]) == {"post"}
    assert set(paths["/api/receivables/drafts"]) == {"post"}
    assert set(paths["/api/cashflow/opening-balance"]) == {"post"}
    assert set(paths["/api/cashflow/events"]) == {"get", "post"}
    assert set(paths["/api/cashflow/forecast"]) == {"get"}
    assert set(paths["/api/metrics/catalog"]) == {"get"}
    assert set(paths["/api/metrics/query"]) == {"get"}
    assert set(paths["/api/assistant/ask"]) == {"post"}
    assert set(paths["/api/scheduling/simulate"]) == {"post"}
    assert set(paths["/api/policy/candidates"]) == {"get", "post"}
    assert set(paths["/api/policy/signoff"]) == {"post"}
    assert set(paths["/api/close/month-end"]) == {"get"}
    assert set(paths["/api/ingest/split-pages"]) == {"post"}
    assert set(paths["/api/budgets/variance"]) == {"get"}
    assert set(paths["/api/analytics/price-clues"]) == {"post"}
    collaboration = {"/api/team": "get", "/api/team/audit": "get",
                     "/api/team/join": "post", "/api/team/invite": "post",
                     "/api/team/change": "post", "/api/team/leave": "post",
                     "/api/history/check": "get", "/api/history/export": "get",
                     "/api/approvals": "get", "/api/approvals/policy": "post",
                     "/api/approvals/submit": "post", "/api/approvals/decision": "post",
                     "/api/approvals/withdraw": "post", "/api/open-items/preview": "post",
                     "/api/bank-entries/preview": "post",
                     "/api/payables": "get", "/api/invoices": "get", "/api/invoices/record": "post",
                     "/api/expenses": "get", "/api/expenses/submit": "post", "/api/expenses/withdraw": "post",
                     "/api/expenses/decision": "post", "/api/expenses/register": "post",
                     "/api/supplier-risk": "get", "/api/supplier-risk/disputes": "post",
                     "/api/supplier-risk/follow": "post",
                     "/api/treasury/accounts": "get", "/api/treasury/balances": "get",
                     "/api/treasury/transfers": "get", "/api/treasury/forecast": "get",
                     "/api/treasury/transfers/reverse": "post",
                     "/api/fx/rates": "get", "/api/fx/convert": "post",
                     "/api/fx/conversions": "get", "/api/fx/summary": "get",
                     "/api/cockpit/overview": "get",
                     "/api/close/workpapers": "get",
                     "/api/close/workpapers/compare": "get",
                     "/api/close/workpapers/export": "get",
                     "/api/policies/docs": "get",
                     "/api/policies/search": "get",
                     "/api/assistant/executive-qa": "post",
                     "/api/assistant/briefings": "get",
                     "/api/alerts": "get",
                     "/api/alerts/scan": "post",
                     "/api/alerts/action": "post",
                     "/api/treasury/plans/compare": "post",
                     "/api/treasury/plans/confirmations": "get",
                     "/api/treasury/plans/confirm": "post",
                     "/api/collab-review": "get",
                     "/api/collab-review/run": "post",
                     "/api/collab-review/takeover": "post",
                     "/api/collab-review/late-result": "post"}
    collaboration.update({
        "/api/ingest/intake/preview":"post", "/api/ingest/intake/stage":"post", "/api/ingest/intake/page":"get",
        "/api/team/scope":"get", "/api/team/scope/preview":"post", "/api/team/scope/activate":"post",
        "/api/team/retention":"get", "/api/expenses/detail":"get", "/api/expenses/summary":"get",
        "/api/expenses/export":"get", "/api/expenses/assistant":"post", "/api/expenses/batch":"post",
        "/api/payment-settlements": "get", "/api/payment-settlements/reverse": "post",
        "/api/receivables/sources": "post", "/api/receivables/statement": "get",
        "/api/budgets/actualize": "post", "/api/budgets/refund": "post",
        "/api/budgets/reattribute": "post", "/api/budgets/tiers": "get",
        "/api/close/cross-check": "get", "/api/close/discrepancies": "post",
        "/api/close/prepare": "post", "/api/close/formal": "post",
        "/api/accounting/ledgers": "get", "/api/accounting/ledgers/toggle": "post",
        "/api/accounting/accounts": "post", "/api/accounting/periods": "post",
        "/api/accounting/periods/status": "post", "/api/accounting/grants": "post",
        "/api/accounting/openings/preview": "post", "/api/accounting/openings/submit": "post",
        "/api/accounting/openings/confirm": "post", "/api/accounting/trial-balance": "get",
        "/api/accounting/vouchers": "get", "/api/accounting/vouchers/draft": "post",
        "/api/accounting/vouchers/review": "post", "/api/accounting/vouchers/post": "post",
        "/api/accounting/vouchers/reverse": "post", "/api/accounting/ledger-replay": "get",
        "/api/accounting/mappings": "get", "/api/accounting/mappings/rules": "post",
        "/api/accounting/mappings/generate": "post", "/api/accounting/mappings/source-revision": "post",
        "/api/accounting/reconcile": "get", "/api/accounting/period-close": "get",
        "/api/accounting/period-close/precheck": "post", "/api/accounting/period-close/submit": "post",
        "/api/accounting/period-close/lock": "post", "/api/accounting/period-close/reopen": "post",
        "/api/accounting/statements": "get", "/api/accounting/statements/archive": "post",
        "/api/budgets/rolling": "get", "/api/budgets/revisions": "post",
        "/api/budgets/revisions/decide": "post",
        "/api/fx/exposures": "get", "/api/fx/exposures/settle": "post",
        "/api/cashflow/weekly-forecasts": "get", "/api/cashflow/weekly-forecasts/backtest": "post",
        "/api/treasury/plans/benchmark": "post", "/api/treasury/plans/verify-confirmation": "post",
        "/api/assistant/tools": "get", "/api/assistant/verifiable-qa": "post",
        "/api/assistant/qa-workpapers": "get", "/api/collab-review/recheck": "post",
        "/api/policy/evaluate-candidate": "post", "/api/policy/rollback": "post",
        "/api/policy/explain-historical": "get",
        "/api/procurement/lines": "post", "/api/procurement/monthly": "post",
        "/api/ops/runtime": "get", "/api/ops/recover-jobs": "post",
        "/api/exchange/schema": "get", "/api/exchange/preflight": "post",
        "/api/exchange/import": "post", "/api/exchange/export": "get",
    })
    for path, method in collaboration.items():
        if path in (
            "/api/treasury/accounts", "/api/treasury/transfers", "/api/fx/rates",
            "/api/close/workpapers", "/api/policies/docs", "/api/assistant/briefings",
            "/api/payment-settlements", "/api/accounting/ledgers",
            "/api/fx/exposures", "/api/cashflow/weekly-forecasts",
            "/api/assistant/qa-workpapers",
        ):
            assert set(paths[path]) == {"get", "post"}
        else:
            assert set(paths[path]) == {method}
    original = set(paths) - set(collaboration) - {
        "/api/payees", "/api/payees/decision",
        "/api/obligations", "/api/obligations/extract", "/api/obligations/confirm",
        "/api/budgets", "/api/budgets/reserve", "/api/budgets/commit", "/api/budgets/release",
        "/api/calendar",
        "/api/open-items", "/api/open-items/import",
        "/api/bank-entries", "/api/bank-entries/import",
        "/api/reconciliation/candidates", "/api/reconciliation/decide",
        "/api/reconciliation/allocations", "/api/reconciliation/allocations/reverse",
        "/api/receivables/aging", "/api/receivables/promises",
        "/api/receivables/disputes", "/api/receivables/drafts",
        "/api/cashflow/opening-balance", "/api/cashflow/events", "/api/cashflow/forecast",
        "/api/metrics/catalog", "/api/metrics/query", "/api/assistant/ask",
        "/api/scheduling/simulate", "/api/policy/candidates", "/api/policy/signoff",
        "/api/close/month-end",
        "/api/ingest/split-pages",
        "/api/budgets/variance",
        "/api/analytics/price-clues",
    }
    assert len(original) == 22 and all(path.startswith("/api/") for path in paths)
    assert original == {"/api/" + name for name in (
        "health", "stats", "cases", "cases/{case_id}", "cases/{case_id}/narrative", "workspace",
        "ledger", "ledger/preview", "ledger/reserve/{report_id}", "reports/{report_id}",
        "login", "register", "logout", "ingest/sample", "ingest/extract", "ingest/jobs",
        "ingest/jobs/{key}", "ingest/jobs/{key}/retry", "ingest/session/{session_id}",
        "ingest/confirm", "ingest/bundle", "ingest/audit",
    )}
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
