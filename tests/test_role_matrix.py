"""SG-44. Two identical business keys, distinct enterprises and independent sessions."""
from datetime import timedelta
import json
import os
import secrets
from urllib.error import HTTPError

import pytest

from payment_story import TODAY, story, configure, archive, decision_for, documents, review
from spendguard.app import approvals, cashflow, http_models as forms, ingest_api, team, workpaper
from spendguard.app.workspace import Database, _verifier
from test_p2_assistant import _Client, _start_server

PERIOD = TODAY.strftime("%Y-%m")
ROLES = ("admin", "operator", "approver", "second", "cashier", "auditor")
AMOUNTS = (("101.01", "102.02"), ("201.01", "202.02"))
READ = ("admin", "auditor")


def credentials(tag, role):
    return {"login": f"synthetic-{tag}-{role}", "password": "OnlyForFixture-" + tag + "-" + role}


def seed(db, tag, browser=False):
    users = story(db)
    for role, user in zip(ROLES, users):
        data = credentials(tag, role)
        salt = secrets.token_hex(16)
        with db.transaction() as q:
            q("UPDATE sg_accounts SET login=?,salt=?,verifier=? WHERE id=?",
              (data["login"], salt, _verifier(data["password"], salt), user.actor))
    configure(users, threshold="5000.00")
    amount = "6000.00" if tag == "a" else "5900.00"
    for i, balance in enumerate(AMOUNTS[int(tag == "b")]):
        cashflow.set_opening_balance(users[4], forms.OpeningBalanceRequest(version=i, as_of=TODAY,
            account_label="合成账户", balance_amount=balance, operator="cash", reference=f"B{i}"))
        workpaper.generate_workpaper(users[4], forms.CloseWorkpaperRequest(period=PERIOD,
            as_of=TODAY, operator="cash", reference=f"W{i}"))
    key = archive(users[1], amount)[0]
    if browser:
        for num in (1, 2, 3):
            ids = documents(users[1], amount)
            draft = users[1].get(ids["payment_request"])
            ingest_api.confirm_document(draft.sid, dict(draft.confirmed, request_no=f"SG44-REQ-{num}"),
                                        store=users[1], revision=draft.revision)
            report = users[1].archive(review(users[1], ids), sessions=ids)
            if num < 3:
                pending = approvals.submit(users[1], approvals.Submit(report_id=report))
                if num == 1:
                    decision_for(users[3], decision_for(users[2], pending))
        for index in (2, 4):
            assert approvals.dashboard(users[index])["tasks"]
    return users, key


def export(client, suffix):
    url = client.base + "/api/close/workpapers/export?period=" + PERIOD + "&" + suffix
    try:
        response = client.opener.open(url, timeout=15)
    except HTTPError as exc:
        response = exc
    with response:
        return response.status, response.read().decode("utf-8-sig")


def count(user, table):
    with user.db.transaction() as q:
        return q(f"SELECT COUNT(*) FROM {table} WHERE owner=?", (user.owner,)).fetchone()[0]


def check_company(tag, users, key, other, base, cells):
    clients = {}
    admin = users[0]
    for role in ROLES:
        client = clients[role] = _Client(base)
        assert client.req("POST", "/api/login", credentials(tag, role))[0] == 200

    def row(action, allowed, table, path, body=None):
        result = None
        roles = sorted((r for r in ROLES if r != "second"), key=lambda r: r in allowed)
        for role in roles:
            client = clients[role]
            user = users[ROLES.index(role)]
            before = count(admin, table)
            if action == "export":
                status, data = export(client, "version=1")
            else:
                status, data = client.req("GET" if body is None else "POST", "/api/" + path, body)
            after = count(admin, table)
            expected = 200 if role in allowed else 403
            assert status == expected, (tag, role, action, status, expected)
            event = team.recent(admin)["events"][0]
            assert (event["actor"], event["role"], event["status"]) == (user.actor, role, status)
            cells.append(dict(company=tag, role=role, action=action, expected=expected,
                              http=status, table=table, before=before, after=after,
                              audit=event["operation"], actor_matched=True))
            if expected == 403 or body is None:
                assert before == after
            else:
                assert after > before
            if expected == 200:
                result = data
        return result

    row("audit", READ, "sg_members", "team/audit")
    row("publish", ("admin",), "sg_policy_docs", "policies/docs", dict(version=0, doc_id="SG44",
        title="合成企业审批制度", doc_version="v1.0", effective_from=str(TODAY),
        source_text="[[PAGE 1]]\n1.1 付款审批起点为 5000.00 元。", operator="spoof", reference="P44"))
    op = clients["operator"]
    before = count(admin, "sg_payment_events")
    assert op.req("POST", "/api/approvals/submit", {"report_id": other})[0] in (400, 404, 409)
    assert count(admin, "sg_payment_events") == before
    submit = row("submit", ("operator",), "sg_payment_events", "approvals/submit", {"report_id": key})
    assert submit["submitter"] == users[1].actor
    decision = dict(report_id=key, version=submit["version"], action="approve")
    assert clients["second"].req("POST", "/api/approvals/decision", decision)[0] == 403
    first = row("approve", ("approver",), "sg_payment_events", "approvals/decision", decision)
    assert first["step"] == 1 and first["status"] == "pending"
    assert clients["second"].req("POST", "/api/approvals/decision",
                                 dict(decision, version=first["version"]))[1]["status"] == "approved"
    row("reserve", ("cashier",), "sg_ledgers", "ledger/reserve/" + key, {})
    row("scan", ("operator",), "sg_alert_todos", "alerts/scan",
        dict(as_of=str(TODAY), operator="spoof", reference="S44"))
    scenario = dict(as_of=str(TODAY), horizon_end=str(TODAY + timedelta(days=2)),
        account_opening_balances={"甲户": "20000.00", "乙户": "60000.00"}, min_account_buffer="5000.00",
        obligations=[dict(obligation_id="W", label="工资", account_label="甲户", category="payroll",
                          amount="30000.00", original_due_on=str(TODAY + timedelta(days=1)), negotiable=False)])
    result = row("confirm", ("approver",), "sg_treasury_plans", "treasury/plans/confirm",
                 dict(version=0, plan_id="PLAN-TRANSFER-ONLY", scenario=scenario, reviewer="spoof", reference="T44"))
    assert not result["auto_transfer_triggered"]
    assert "spoof" not in json.dumps(result)
    row("export", READ, "sg_close_workpapers", "close/workpapers/export")
    for role in ROLES:
        for i, query in enumerate(("version=1", "version=2", "as_of=" + str(TODAY))):
            code, csv_text = export(clients[role], query)
            if role in READ:
                assert code == 200 and PERIOD in csv_text
                assert f"v{(i+1)%3} ({TODAY})" in csv_text
                assert AMOUNTS[int(tag == "b")][min(1, i)] in csv_text
                assert all(v not in csv_text for v in AMOUNTS[int(tag != "b")])
            else:
                assert code == 403
    before = count(admin, "sg_alert_todos")
    team.change(admin, team.Change(actor=users[1].actor, role="operator", version=1, active=False))
    assert op.req("POST", "/api/alerts/scan", dict(operator="op", reference="REVOKED"))[0] == 401
    assert count(admin, "sg_alert_todos") == before


def run_matrix(db):
    fixtures = [seed(db, tag) for tag in "ab"]
    assert fixtures[0][1] != fixtures[1][1]
    server, thread, base = _start_server(db)
    cells = []
    try:
        for i, (users, key) in enumerate(fixtures):
            check_company("ab"[i], users, key, fixtures[1-i][1], base, cells)
        assert len(cells) == 80
        guest = _Client(base)
        assert guest.req("GET", "/api/team/audit")[0] == 403
        assert export(guest, "version=1")[0] == 403
        token = db.authenticate(dict(credentials("solo", "demo"), company="独立合成", invite=db.signup), create=True)
        assert db.resolve(token).role == "solo"
        solo = _Client(base)
        assert solo.req("POST", "/api/login", credentials("solo", "demo"))[0] == 200
        assert solo.req("GET", "/api/team/audit")[0] == 200
        db.logout(token)
        return cells
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def test_two_enterprises_five_roles_http():
    url = os.getenv("SG_TEST_DATABASE_URL")
    if not url:
        pytest.skip("needs disposable PostgreSQL")
    db = Database(url, signup=secrets.token_hex(24))
    try:
        run_matrix(db)
    finally:
        db.close()
