import os
import secrets
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from urllib.error import HTTPError

import pytest

from spendguard.app import ledger, ingest_api
from spendguard.app.workspace import Database, Workspace, WorkspaceError
from spendguard.ingest import sample
from spendguard.ingest.types import Extraction

TODAY = date.today().isoformat()
ROW = f"DEMO-C01,OLD,DEMO-I01,模拟供应商乙,{TODAY},在途,100.01"
PG = os.getenv("SG_TEST_DATABASE_URL")


def body(rows="", version=0):
    return ledger.Import(version=version, as_of=TODAY, csv_text=ledger.HEADER + "\n" + rows, complete=True)


@pytest.fixture
def company():
    db = Database()
    yield Workspace(db, "a", "甲")
    db.close()


def docs(space, demo=False, suffix=""):
    ids = {}
    for kind, fields in sample.DOCUMENTS.items():
        draft = space.create(doc_type=kind, filename="a.txt", source_hash="a"*64,
                             extraction=Extraction(kind, {}, "sample" if demo else "manual"))
        values = dict(fields)
        if "lines" in values:
            values["lines"] = values["lines"].replace('"8"', '"10"')
        if "request_no" in values:
            values["request_no"] += suffix
        if "invoice_no" in values:
            values["invoice_no"] += suffix
        if "effective_to" in values:
            values["effective_to"] = "2099-12-31"
        space.confirm(draft.sid, values, revision=0)
        ids[kind.value] = draft.sid
    return ids


@pytest.mark.parametrize("bad", ["0", "-1", "0.999", "NaN", "1e4", "1,000"])
def test_bad_amount(company, bad):
    with pytest.raises(WorkspaceError):
        ledger.import_csv(company, body(ROW.replace("100.01", bad)))
    assert ledger.read(company)[0] == 0


def test_preview_and_isolation(company):
    assert ledger.import_csv(company, body(ROW), preview=True)["in_flight"] == "100.01"
    assert not ledger.read(company)[2].available
    with pytest.raises(WorkspaceError):
        ledger.import_csv(company, body().model_copy(update={"complete": False}))
    ledger.import_csv(company, body(ROW))
    other = Workspace(company.db, "b", "乙")
    assert not ledger.read(other)[2].available
    with pytest.raises(WorkspaceError):
        ledger.read(other, 1)
    with pytest.raises(WorkspaceError):
        ledger.import_csv(company, body(ROW, 0))
    for rows in ("", ROW+"\n"+ROW, ROW.replace("100.01","9"), ROW.replace("在途","作废")):
        with pytest.raises(WorkspaceError):
            ledger.import_csv(company, body(rows, 1))
    updated = ledger.import_csv(company, body(ROW.replace("在途","已付"), 1))
    assert updated["paid"] == "100.01" and updated["in_flight"] == "0.00"
    assert ledger.view(ledger.read(company, 1))["in_flight"] == "100.01"


def test_missing_empty_stale_and_cross_contract(company):
    ids = docs(company)
    def audit(**kw):
        return ingest_api.audit_bundle(ids, store=company, **kw)
    assert "data_invalid" in audit()["actual"]
    ledger.import_csv(company, body())
    assert audit()["can_pay"]
    assert not audit(as_of=date.today()-timedelta(days=1))["can_pay"]
    ledger.import_csv(company, body(ROW.replace("DEMO-C01","OTHER"), 1))
    result = audit()
    assert "duplicate_payment" in result["actual"]
    assert result["ledger"]["remaining"] == "11300.00"
    with pytest.raises(WorkspaceError):
        audit(scenario="empty")


def test_split_evidence_crosses_contracts_without_spending_their_limits(company):
    rows = (f"DEMO-C01,OLD,A,模拟供应商乙,{TODAY},已付,500.01\n"
            f"OTHER,OLD,B,模拟供应商乙,{TODAY},在途,599.99\n"
            f"OTHER,LARGE,C,模拟供应商乙,{TODAY},已付,2400")
    ledger.import_csv(company, body(rows))
    ids = docs(company)
    draft = company.get(ids["payment_request"])
    company.confirm(draft.sid, {**draft.confirmed, "requested_amount": "900"}, revision=draft.revision)
    report = ingest_api.audit_bundle(ids, store=company)
    assert report["actual"] == ["split_payment"] and not report["can_pay"]
    assert report["ledger"]["paid"] == "500.01" and report["ledger"]["in_flight"] == "0.00"
    assert report["ledger"]["projected"] == "9899.99"
    key = company.archive(report)
    saved = company.read_report(key)
    assert "已付 500.01 + 在途 599.99 + 本次 900.00 = 2000.00" in saved["report"]
    assert len(saved["evidence"]) == 2 and "LARGE" not in saved["report"]
    with pytest.raises(WorkspaceError):
        ledger.reserve(company, key)


def test_demo_never_uses_company_history(company):
    ledger.import_csv(company, body(ROW))
    ids = docs(company, True)
    def demo(scenario):
        return ingest_api.audit_bundle(ids, store=company, scenario=scenario)
    assert not demo("missing")["ledger"]["available"]
    assert demo("empty")["can_pay"]
    for state in ("paid", "in_flight"):
        result = demo(state)
        assert result["ledger"][state] == "1000.00"
        assert {"duplicate_payment", "cumulative_over_contract"} <= set(result["actual"])
    with pytest.raises(WorkspaceError):
        ledger.reserve(company, company.archive(demo("empty")))


def race(space):
    ledger.import_csv(space, body())
    reports = [ingest_api.audit_bundle(docs(space, suffix=s), store=space) for s in ("1","2")]
    keys = [space.archive(r) for r in reports]
    def claim(key):
        try:
            return ledger.reserve(space, key)["version"]
        except WorkspaceError as exc:
            return exc.status
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(claim, keys)) == [2,409]
    assert ledger.view(ledger.read(space))["in_flight"] == "11300.00"
    assert space.read_report(keys[0])["ledger"]["version"] == 1
    result = ingest_api.audit_bundle(docs(space, suffix="3"), store=space)
    assert "cumulative_over_contract" in result["actual"]
    assert result["ledger"]["projected"] == "-11300.00"


def test_concurrent_reservation(company):
    race(company)


def test_service_calendar(http):
    browser = http[1]()
    assert browser("workspace")["audit_day"] == date.today().isoformat()
    tomorrow = (date.today() + timedelta(days=1)).isoformat()
    with pytest.raises(WorkspaceError, match="截止日"):
        ledger.parse(body().model_copy(update={"as_of": tomorrow}))


def test_guest_denied(http):
    client = http[1]()
    with pytest.raises(HTTPError) as err:
        client("ledger")
    assert err.value.code == 403


@pytest.mark.skipif(not PG, reason="需要独立 PostgreSQL")
def test_postgres_persistence():
    db = Database(PG, signup="local-test")
    token = db.authenticate(dict(company="测试", login=secrets.token_hex(8), invite="local-test",
                                 password=secrets.token_hex(12)), create=True)
    space = db.resolve(token)
    race(space)
    again = Database(PG).resolve(token)
    assert ledger.read(again)[0] == 2 and ledger.read(again, 1)[2].available


@pytest.mark.skipif(not PG, reason="需要独立 PostgreSQL")
def test_http_full_flow(http):
    state, client = http
    state.database = Database(PG, signup="local-test")
    browser = client()
    browser("register", dict(company="测试", login=secrets.token_hex(8), invite="local-test",
                             password=secrets.token_hex(12)))
    assert browser("ledger", body().model_dump())["version"] == 1
    ids = {}
    for kind, fields in sample.DOCUMENTS.items():
        response = browser("ingest/extract", dict(filename="demo.txt", content_b64="eA==",
                                                  doc_type=kind.value, manual=True))
        sid = ids[kind.value] = response["session_id"]
        values = dict(fields)
        if "lines" in values:
            values["lines"] = values["lines"].replace('"8"', '"10"')
        if "effective_to" in values:
            values["effective_to"] = "2099-12-31"
        assert browser("ingest/confirm", dict(session_id=sid, values=values, revision=0))["ok"]
    report = browser("ingest/bundle", {"sessions": ids, "as_of": TODAY})
    assert report["ledger"]["projected"] == "0.00"
    path = "ledger/reserve/" + report["report_id"]
    assert browser(path, {})["in_flight"] == "11300.00"
    with pytest.raises(HTTPError) as err:
        browser(path, {})
    assert err.value.code == 409
    assert browser("ledger?version=1")["rows"] == []
    again = browser("ingest/bundle", {"sessions": ids, "as_of": TODAY})
    assert "duplicate_payment" in again["actual"]
    assert again["ledger"]["projected"] == "0.00"
