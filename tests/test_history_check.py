"""SG-25 只读核查与受权导出。"""
import csv
import io
import os
import secrets
from datetime import timedelta
from http.cookiejar import CookieJar
from urllib.request import build_opener, HTTPCookieProcessor, ProxyHandler, Request
import json

import pytest

from spendguard.app import budgets, ledger
from spendguard.app.workspace import Database, Workspace
from test_budgets import DAY, _alloc_req, _mut_req
from test_obligations import _base_main

NEXT = DAY + timedelta(days=1)


@pytest.fixture
def space():
    db = Database()
    try:
        yield Workspace(db, "sg25", "同名合成企业")
    finally:
        db.close()


def save(space, rows, day=DAY, version=0):
    text = ledger.HEADER + "\n" + "\n".join(
        f"{c},{r},I,甲,{day},{s},{a}" for c, r, s, a in rows)
    ledger.import_csv(space, ledger.Import(version=version, as_of=day.isoformat(), complete=True, csv_text=text))


def hold(space, bid="BUD-IT", amount="10.01", contract="DEMO-C01", kind="department"):
    v = budgets.read(space).version
    budgets.allocate(space, _alloc_req(v, budget_id=bid, scope_kind=kind,
                     department=None if kind == "company" else "CC-IT-001"), as_of=DAY)
    body = _mut_req(v+1, budget_id=bid, amount=amount).model_copy(update={"contract_no": contract})
    budgets.mutate(space, body, action="reserve", as_of=DAY)


def test_cross_contract_same_number_and_missing_contract(space):
    from spendguard.app.history_check import check
    save(space, [("DEMO-C01","REQ-01","在途","10.01"), ("OTHER","REQ-01","已付","50.00")])
    hold(space)
    doc = _base_main().model_copy(update={"contract_no": "DEMO-C01", "supplier": "甲"})
    with space.db.transaction() as q:
        q("INSERT INTO sg_obligations VALUES (?,?,?,?)", (space.owner, "DEMO-C01", 1, doc.model_dump_json()))
    before = (budgets.read(space), ledger.read(space))
    data = check(space, DAY)
    by_contract = {r["contract_no"]: r for r in data["rows"]}
    assert len(by_contract) == 2
    assert by_contract["DEMO-C01"]["issues"] == []
    other = by_contract["OTHER"]
    assert {"missing_contract", "no_hold"} <= set(other["issues"])
    assert other["budget_id"] == "" and not other["event_ids"]
    assert data["paid"] == "50.00" and data["in_flight"] == "10.01"
    assert (budgets.read(space), ledger.read(space)) == before
    assert not check(Workspace(space.db, "other", space.company), DAY)["rows"]


def test_as_of_and_paid_hold_release(space):
    from spendguard.app.history_check import check
    hold(space)
    save(space, [("DEMO-C01","REQ-01","在途","10.02")])
    save(space, [("DEMO-C01","REQ-01","已付","10.02")], NEXT, 1)
    past = check(space, DAY)
    assert past["ledger_version"] == 1
    assert past["rows"][0]["delta"] == "0.01"
    assert "amount_mismatch" in past["rows"][0]["issues"]
    assert "paid_reserved" not in past["rows"][0]["issues"]
    assert "paid_reserved" in check(space, NEXT)["rows"][0]["issues"]
    budgets.mutate(space, _mut_req(2, amount=None), action="commit", as_of=NEXT)
    assert "paid_reserved" not in check(space, NEXT)["rows"][0]["issues"]
    assert past == check(space, DAY)
    assert check(space, DAY-timedelta(days=1))["rows"] == []


def test_hierarchical_holds_not_double_counted_and_overlapping_budgets(space):
    from spendguard.app.history_check import check
    save(space, [("DEMO-C01","REQ-01","在途","10.01")])
    hold(space)
    hold(space, "ALL", kind="company")
    ok = check(space, DAY)
    assert len(ok["rows"]) == 2 and ok["in_flight"] == "10.01"
    assert all("duplicate_hold" not in r["issues"] for r in ok["rows"])
    hold(space, "SECOND")
    data = check(space, DAY)
    assert {r["budget_id"] for r in data["rows"] if "duplicate_hold" in r["issues"]} == {"SECOND", "BUD-IT"}
    assert all(r["ledger_row"] == 1 and r["event_ids"] for r in data["rows"])


def test_legacy_unknown_and_repeated_events(space):
    from spendguard.app.history_check import check
    hold(space)
    event = budgets.read(space).events[-1]
    with space.db.transaction() as q:
        for i, c in enumerate(("DEMO-C01", None), 3):
            changed = event.model_copy(update={"version": i, "contract_no": c, "event_id": secrets.token_hex(12)})
            q("INSERT INTO sg_budgets VALUES (?,?,?)", (space.owner, i, changed.model_dump_json()))
    by_contract = {r["contract_no"]:r for r in check(space, DAY)["rows"]}
    assert {"duplicate_hold", "no_ledger"} <= set(by_contract["DEMO-C01"]["issues"])
    assert len(by_contract["DEMO-C01"]["event_ids"]) == 2
    assert "unassigned" in by_contract[""]["issues"]


def test_csv_escapes_user_fields_and_preserves_decimal(space):
    from spendguard.app.history_check import check, to_csv
    save(space, [("=1+1","@REQ","在途","0.01")])
    text = to_csv(check(space, DAY))
    rows = list(csv.reader(io.StringIO(text.lstrip("\ufeff"))))
    assert len(rows) == 2 and "'=1+1" in rows[1] and "'@REQ" in rows[1]
    assert "0.01" in rows[1] and "甲" not in text


@pytest.mark.skipif(not os.getenv("SG_TEST_DATABASE_URL"), reason="需要隔离 PostgreSQL")
def test_pg_export_permission_and_isolation(live_app):
    state, base = live_app
    db = state.database = Database(os.environ["SG_TEST_DATABASE_URL"], signup="local")
    fields = dict(login=secrets.token_hex(8), password=secrets.token_hex(12), company="合成甲", invite="local")
    other = dict(fields, login=secrets.token_hex(8))
    for user, contract in [(fields, "OWN"), (other, "HIDDEN")]:
        save(db.resolve(db.authenticate(user, create=True)), [(contract,"REQ-01","已付","10.01")])
    op = build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()))
    op.open(Request(base+"/api/login", json.dumps(fields).encode(), {"Content-Type":"application/json"})).close()
    with op.open(base+"/api/history/export?as_of="+str(DAY)) as response:
        assert response.headers["Content-Type"].startswith("text/csv")
        data = response.read().decode("utf-8-sig")
        assert "OWN" in data and "HIDDEN" not in data
    with op.open(base+"/api/team/audit") as result:
        assert any(x["operation"] == "export_history" and x["status"] == 200 for x in json.load(result)["events"])


def test_release_retains_event_trail_and_later_reservation_is_not_duplicate(space):
    from spendguard.app.history_check import check
    hold(space)
    save(space, [("DEMO-C01","REQ-01","在途","10.01")])
    budgets.mutate(space, _mut_req(2, amount=None), action="release", as_of=NEXT)
    row = check(space, NEXT)["rows"][0]
    assert "no_hold" in row["issues"] and len(row["event_ids"]) == 2
    budgets.mutate(space, _mut_req(3, amount="10.01"), action="reserve", as_of=NEXT)
    row = check(space, NEXT)["rows"][0]
    assert "duplicate_hold" not in row["issues"] and len(row["event_ids"]) == 3
