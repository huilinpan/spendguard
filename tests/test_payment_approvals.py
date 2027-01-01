"""SG-26/27 · 走真实上传、审核、预算与付款事务。"""
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote
from decimal import Decimal
import os
import sqlite3

import pytest
from pydantic import ValidationError

from spendguard.app import ledger, budgets, payees, obligations
from spendguard.app.workspace import Database, WorkspaceError
from payment_story import TODAY, story, archive, configure, approved, decision_for
from test_budgets import _alloc_req
from test_obligations import _submit_supp
from test_payees import B, proposal


@pytest.fixture
def people():
    db = Database()
    try:
        yield story(db)
    finally:
        db.close()


def send(people, amount="6000.00"):
    from spendguard.app import approvals as flow
    key, _, _ = archive(people[1], amount)
    return flow.submit(people[1], flow.Submit(report_id=key))


@pytest.mark.parametrize("value,levels", [("5999.99", 1), ("6000", 2), ("6000.01", 2)])
def test_minor_unit_threshold_and_warning(people, value, levels):
    from spendguard.app import approvals as flow
    cfg = configure(people)
    assert len(flow.route(cfg, Decimal(value), False)) == levels
    assert len(flow.route(cfg, Decimal("0.01"), True)) == 2
    assert len(flow.route(dict(cfg, elevate_risk=False), Decimal("0.01"), True)) == 1


@pytest.mark.parametrize("threshold", ["-1", "6000.005", "NaN", "1e18", 0.1])
def test_bad_threshold_rejected(people, threshold):
    with pytest.raises(ValidationError):
        configure(people, threshold)


def test_workflow_separation_return_withdraw_and_resubmit(people):
    from spendguard.app import approvals as flow
    admin, operator, one, two, cashier, auditor = people
    configure(people)
    blocked, report, _ = archive(operator, "20000")
    assert not report["can_pay"] and "超出 14000.00" in report["findings"][0]["message"]
    with pytest.raises(WorkspaceError):
        flow.submit(operator, flow.Submit(report_id=blocked))
    pending = send(people)
    assert pending["version"] == 1 and pending["status"] == "pending"
    assert len(flow.dashboard(one)["tasks"]) == 1 and not flow.dashboard(two)["tasks"]
    for person in (two, operator, admin, auditor):
        with pytest.raises(WorkspaceError):
            decision_for(person, pending)
    with pytest.raises(ValidationError):
        flow.Decision(report_id=pending["report_id"], version=1, action="approve", actor=one.actor)
    with pytest.raises(WorkspaceError):
        ledger.reserve(cashier, pending["report_id"])
    returned = decision_for(one, pending, "return")
    assert returned["status"] == "returned" and len(flow.dashboard(operator)["tasks"]) == 1
    with pytest.raises(WorkspaceError):
        flow.submit(operator, flow.Submit(report_id=pending["report_id"], version=2))
    key, _, _ = archive(operator)
    again = flow.submit(operator, flow.Submit(report_id=key, version=2, note="已补件"))
    assert again["version"] == 3 and again["step"] == 0
    withdrawn = decision_for(operator, again, "withdraw")
    assert withdrawn["status"] == "withdrawn"
    again = flow.submit(operator, flow.Submit(report_id=key, version=4))
    first = decision_for(one, again)
    for old in (again, first):
        with pytest.raises(WorkspaceError):
            decision_for(one, old)
    rejected = decision_for(two, first, "reject")
    assert rejected["status"] == "rejected"
    with pytest.raises(WorkspaceError):
        ledger.reserve(cashier, key)
    assert len(flow.dashboard(auditor)["requests"][0]["events"]) == 7


def test_activation_blocks_legacy_csv_and_unauthorized_shortcuts(people):
    from spendguard.app import approvals as flow
    from spendguard.app.team import PERMISSIONS
    admin, operator, one, two, cashier, auditor = people
    key, _, _ = archive(operator)
    configure(people)
    with pytest.raises(WorkspaceError):
        ledger.reserve(cashier, key)
    before = ledger.read(cashier)
    rows = ledger.view(before)["rows"]
    for status in ("在途", "已付"):
        csv = ledger.HEADER+"\n"+",".join(rows[0])+f"\nC,X,I,合成,{TODAY},{status},0.01"
        with pytest.raises(WorkspaceError, match="审批"):
            ledger.import_csv(cashier, ledger.Import(version=1, complete=True, csv_text=csv, as_of=str(TODAY)))
    assert ledger.read(cashier) == before
    assert "approve" not in PERMISSIONS["admin"]
    with pytest.raises(WorkspaceError):
        flow.configure(admin, flow.Policy(version=1, threshold="100", reviewers=[one.actor, one.actor]))
    with pytest.raises(WorkspaceError):
        flow.configure(admin, flow.Policy(version=1, threshold="100", reviewers=[auditor.actor]))


@pytest.mark.parametrize("change", ["policy","payee","obligation","budget","source","reviewer","new_report"])
def test_expired_evidence_never_registers(people, change):
    from spendguard.app import approvals as flow
    admin, op, one, two, cashier, auditor = people
    final, ids = approved(people)
    if change == "policy":
        configure(people, version=1)
    if change == "payee":
        payees.append(op, proposal(2, B, contract_no="DEMO-C01"))
    if change == "obligation":
        obligations.submit(op, _submit_supp())
    if change == "budget":
        budgets.allocate(one, _alloc_req(2, limit="90000", department="RD"))
    if change == "source":
        draft = op.get(ids["payment_request"])
        op.confirm(draft.sid, dict(draft.confirmed, requested_amount="5999"), revision=draft.revision)
    if change == "reviewer":
        with op.db.transaction() as q:
            q("UPDATE sg_members SET version=version+1,role='auditor' WHERE actor=?", (one.actor,))
    if change == "new_report":
        archive(op, "5999")
    with pytest.raises(WorkspaceError):
        ledger.reserve(cashier, final["report_id"])
    assert ledger.read(cashier)[0] == 1 and budgets.read(admin).balance("ALL").reserved_amount.amount == 0
    assert not flow.dashboard(cashier)["tasks"]


def test_two_levels_dont_pay_and_rollback_on_final_write(people):
    from spendguard.app import approvals as flow
    admin, op, one, two, cashier, auditor = people
    final, _ = approved(people)
    assert final["status"] == "approved" and ledger.read(cashier)[0] == 1
    assert budgets.read(admin).version == 2
    assert len(flow.dashboard(cashier)["tasks"]) == 1
    with cashier.db.transaction() as q:
        q("CREATE TRIGGER fail BEFORE INSERT ON sg_ledgers BEGIN SELECT RAISE(ABORT,'test'); END")
    with pytest.raises(sqlite3.IntegrityError):
        ledger.reserve(cashier, final["report_id"])
    assert budgets.read(admin).version == 2 and len(flow.dashboard(cashier)["tasks"]) == 1
    with cashier.db.transaction() as q:
        q("DROP TRIGGER fail")
    snap = ledger.reserve(cashier, final["report_id"])
    assert snap["paid"] == "0.00" and snap["in_flight"] == "36000.00"
    assert flow.dashboard(auditor)["requests"][0]["status"] == "registered"
    assert not flow.dashboard(cashier)["tasks"]
    assert all(budgets.read(admin).balance(k).reserved_amount.amount == Decimal("6000") for k in ("ALL","BUD-IT"))


@pytest.mark.skipif(not os.getenv("SG_TEST_DATABASE_URL"), reason="需隔离 PostgreSQL")
def test_pg_duplicate_approval_registration_and_isolation():
    from spendguard.app import approvals as flow
    db = Database(os.environ["SG_TEST_DATABASE_URL"])
    people = story(db)
    other = story(db)
    configure(people)
    configure(other)
    pending = send(people)
    with pytest.raises(WorkspaceError):
        decision_for(other[2], pending)
    assert not flow.dashboard(other[5])["requests"]
    def race(fn):
        def attempt(_):
            try:
                return fn()
            except WorkspaceError as e:
                return e.status
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(attempt, range(2)))
        assert 409 in results
        return next(item for item in results if isinstance(item,dict))
    first = race(lambda: decision_for(people[2], pending))
    final = decision_for(people[3], first)
    snap = race(lambda: ledger.reserve(people[4], final["report_id"]))
    assert len(snap["rows"]) == 2 and snap["in_flight"] == "36000.00"
    assert budgets.read(people[4]).version == 4
    assert len(flow.dashboard(people[5])["requests"][0]["events"]) == 4
    assert ledger.read(other[4])[0] == 1
    db.close()


def test_approval_api_full_cycle_and_authority(live_app, monkeypatch):
    from urllib.request import build_opener, ProxyHandler, Request
    from urllib.error import HTTPError
    import json
    from payment_story import A, documents

    state, base = live_app
    users = story(state.database)
    admin, operator, one, two, cashier, auditor = users
    foreign = story(state.database)[1]
    spaces = {u.actor:u for u in (*users, foreign)}
    monkeypatch.setattr(state.database, "resolve", spaces.get)
    opener = build_opener(ProxyHandler({}))

    def call(user, path, payload=None, expected=200):
        headers = {"Content-Type":"application/json", "Cookie":"sg_workspace=" + user.actor}
        req = Request(base+"/api/"+path, json.dumps(payload).encode() if payload is not None else None, headers)
        try:
            with opener.open(req, timeout=10) as resp:
                assert resp.status == expected
                return json.load(resp)
        except HTTPError as exc:
            assert exc.code == expected, exc.read()

    rule = dict(threshold="6000.00", reviewers=[one.actor,two.actor], version=0)
    call(operator,"approvals/policy",rule,403)
    assert call(admin,"approvals/policy",rule)["version"] == 1
    ids = documents(operator)
    payee = A.model_dump(mode="json")
    report = call(operator,"ingest/bundle",dict(sessions=ids, payees=dict(contract=payee, payment_request=payee),
                                                budget=dict(department="RD")))
    key = report["report_id"]
    assert call(operator, "approvals")["choices"][0]["report_id"] == key
    call(cashier,"ledger/reserve/"+key, {}, 409)
    call(foreign, "reports/"+key, expected=404)
    pending = call(operator, "approvals/submit", dict(report_id=key))
    body = dict(report_id=key,version=1,action="approve")
    call(admin, "approvals/decision",body,403)
    call(operator, "approvals/decision",body,403)
    call(auditor, "approvals/decision",body,403)
    call(two, "approvals/decision",body,403)
    call(one, "approvals/decision",dict(body,actor=two.actor),400)
    assert call(one,"approvals")["tasks"] == [pending["flow"]]
    assert call(one,"approvals/decision",body)["status"] == "pending"
    call(cashier,"ledger/reserve/"+key,{},409)
    assert call(two,"approvals/decision",dict(body,version=2))["status"] == "approved"
    call(operator, "ledger/reserve/"+key,{},403)
    assert call(cashier, "ledger/reserve/"+key,{})["in_flight"] == "36000.00"
    assert call(auditor, "approvals")["requests"][0]["status"] == "registered"
    assert call(auditor, "payees?supplier="+quote("模拟供应商乙"))["records"][0]["decision_source"] == "external"


def test_single_approval_and_no_repeat_request(people):
    from spendguard.app import approvals as flow
    configure(people, threshold="6000.01")
    task = send(people)
    assert task["reviewers"] == [people[2].actor]
    with pytest.raises(WorkspaceError):
        flow.submit(people[1], flow.Submit(report_id=task["report_id"],version=1))
    assert decision_for(people[2], task)["status"] == "approved"


def test_old_report_without_source_binding_is_not_approvable(people):
    from spendguard.app import approvals as flow
    from payment_story import review, documents
    configure(people)
    key = people[1].archive(review(people[1], documents(people[1])))
    with pytest.raises(WorkspaceError, match="单据"):
        flow.submit(people[1], flow.Submit(report_id=key))


def test_settlement_keeps_history_and_may_not_create_new_approved_records(people):
    from spendguard.app import approvals as flow
    final, _ = approved(people)
    cashier = people[4]
    snap = ledger.reserve(cashier, final["report_id"])
    csv = ledger.HEADER+"\n"+"\n".join(",".join(row) for row in snap["rows"])
    body = ledger.Import(version=2, complete=True, csv_text=csv.replace("在途,6000.00", "已付,6000.00"),
                         as_of=str(TODAY))
    assert ledger.import_csv(cashier, body)["paid"] == "6000.00"
    assert ledger.view(ledger.read(cashier, 2))["paid"] == "0.00"
    assert flow.dashboard(people[5])["requests"][0]["status"] == "registered"


def test_disabled_approval_user_cannot_sign_via_old_session(people):
    from spendguard.app import approvals as flow
    configure(people)
    pending = send(people)
    one = people[2]
    with one.db.transaction() as q:
        q("UPDATE sg_members SET active=0 WHERE actor=?", (one.actor,))
    with pytest.raises(WorkspaceError):
        decision_for(one, pending)
    assert flow.dashboard(people[5])["requests"][0]["stale_reason"]


def test_wrong_version_and_approval_references_rejected(people):
    from spendguard.app import approvals as flow
    configure(people)
    with pytest.raises(WorkspaceError):
        configure(people)
    pending = send(people)
    with pytest.raises(WorkspaceError):
        decision_for(people[2], pending, "reject", "")
    with pytest.raises(WorkspaceError):
        flow.submit(people[1], flow.Submit(report_id="f"*64))
    assert len(flow.dashboard(people[5])["requests"][0]["events"]) == 1


@pytest.mark.skipif(not os.getenv("SG_TEST_DATABASE_URL"), reason="需隔离 PostgreSQL")
def test_pg_authenticated_submission_through_legacy_ledger_route(http):
    from spendguard.app import approvals as flow, team
    from test_team_access import credentials, denied
    from payment_story import documents, A
    state, client = http
    db = state.database = Database(os.environ["SG_TEST_DATABASE_URL"], signup="drill")
    people = story(db)
    admin = people[0]
    clients = []
    for role in ("operator", "approver", "approver", "cashier", "auditor"):
        fields = credentials()
        code = team.invite(admin, team.Invitation(login=fields["login"],role=role))["invite"]
        c = client()
        c("team/join", dict(**fields,invite=code))
        clients.append(c)
    user, first, second, cash, audit = clients
    flow.configure(admin,flow.Policy(version=0,threshold="6000.00",
        reviewers=[first("workspace")["actor"],second("workspace")["actor"]]))
    ids = documents(people[1])
    acc = A.model_dump(mode="json")
    key = user("ingest/bundle", dict(sessions=ids,payees=dict(contract=acc,payment_request=acc),
                                     budget=dict(department="RD")))["report_id"]
    task = user("approvals/submit", dict(report_id=key))
    denied(cash, "ledger/reserve/"+key, {},409)
    assert task["submitter"] == user("workspace")["actor"]
    assert first("approvals")["tasks"] == [task["flow"]]
    action = dict(report_id=key,action="approve",version=1)
    denied(second, "approvals/decision",action)
    first("approvals/decision",action)
    second("approvals/decision",dict(action,version=2))
    assert cash("ledger/reserve/"+key,{})["in_flight"] == "36000.00"
    denied(cash,"ledger/reserve/"+key,{},409)
    saved = audit("approvals")["requests"][0]
    assert [e["actor"] for e in saved["events"]] == [c("workspace")["actor"] for c in clients[:4]]
    assert all(r["reserved_amount"] == "6000.00" for r in audit("budgets")["budgets"])
    assert audit("ledger?version=1")["in_flight"] == "30000.00"
