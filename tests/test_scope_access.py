"""SG-46..49. Synthetic claims. No external accounts or provider calls."""
from dataclasses import replace
from datetime import timedelta
import json
import os
import time

import pytest

from payment_story import TODAY, configure, story
from test_budgets import _alloc_req
from test_supplier_finance import receipt, claim
from spendguard.app import budgets, expenses, team
from spendguard.app.workspace import Database, WorkspaceError


@pytest.fixture
def db():
    store = Database()
    try:
        yield store
    finally:
        store.close()


def setup_company(db, amount="100.00"):
    users = story(db)
    configure(users)
    for n, name in enumerate(("SALES", "LEGACY"), 2):
        budgets.allocate(users[2], _alloc_req(n, budget_id="B-"+name, department=name), as_of=TODAY)
    budgets.allocate(users[2], _alloc_req(4, budget_id="B-P", scope_kind="project",
                                        department=None, project="P"), as_of=TODAY)
    for key, dept, money in (("C1", "RD", amount), ("C2", "SALES", "90.00"), ("C3", "LEGACY", "10.00")):
        receipt(users, "INV-"+key, money)
        expenses.submit(users[1], claim(key, invoice="INV-"+key, department=dept,
                                        amount=money, project="P" if key=="C2" else None))
    return users


def proposal(users, version=0):
    return dict(version=version, departments=["RD", "SALES"],
        projects=[dict(code="P", departments=["RD","SALES"])],
        grants=[dict(actor=u.actor, member_version=u.member_version, **(
            dict(enterprise=True) if i in (0,1,4) else dict(departments=["RD"])))
            for i,u in enumerate(users)])


def install(users, data):
    from spendguard.app import scopes
    admin = users[0]
    body = scopes.Proposal(**data)
    preview = scopes.preview(admin, body)
    return scopes.activate(admin, scopes.Activation(proposal=body, preview=preview["preview"]))


def test_default_and_department_projection(db):
    users = setup_company(db)
    assert len(expenses.dashboard(users[-1])["claims"]) == 3
    install(users, proposal(users))
    assert [c["claim_no"] for c in expenses.dashboard(users[-1])["claims"]] == ["C1"]


def test_org_preview_members_and_tenant_boundary(db):
    from spendguard.app import scopes
    a, b = story(db), story(db)
    p = scopes.Proposal(**proposal(a))
    preview = scopes.preview(a[0],p)
    assert preview["version"] == 0 and preview["unmapped"] == 0
    assert scopes.describe(a[0])["version"] == 0
    with pytest.raises(WorkspaceError):
        scopes.preview(b[0],p)
    with pytest.raises(WorkspaceError):
        scopes.preview(a[-1],p)
    with pytest.raises(WorkspaceError):
        scopes.activate(a[0], scopes.Activation(proposal=scopes.Proposal(**proposal(a)),
                        preview="0"*64))
    data = proposal(a)
    data["grants"].pop()
    assert install(a,data)["version"] == 1
    assert not scopes.describe(a[-1])["enterprise"]
    assert scopes.describe(b[-1])["version"] == 0
    with pytest.raises(WorkspaceError):
        install(a,data)


def test_two_tenants_rollups_and_shared_project(db):
    from spendguard.app import expense_view, scopes
    a, b = setup_company(db), setup_company(db,"101.01")
    for users in (a,b):
        data = proposal(users)
        data["grants"][3].update(departments=[],projects=["P"])
        install(users,data)
    summary = expense_view.summarize(a[-1])
    assert summary["count"] == 1 and "unassigned" not in summary
    assert summary["total"] == "100.00" and summary["references"] == [
        dict(claim_no="C1",version=1,amount="100.00")]
    assert expense_view.summarize(b[-1])["total"] == "101.01"
    admin = expense_view.summarize(a[0])
    assert admin["total"] == "200.00" and admin["unassigned"] == "10.00"
    assert expense_view.summarize(a[3])["total"] == "90.00"
    assert expense_view.summarize(a[-1],"C2")["count"] == 0
    with pytest.raises(WorkspaceError) as denial:
        expense_view.detail(a[-1],"C2",1)
    assert denial.value.status == 404
    assert expense_view.detail(a[-1],"C1",1)["version"] == 1
    for text in (expense_view.export_csv(a[-1]),json.dumps(expense_view.assistant(a[-1]))):
        assert "100.00" in text and all(s not in text for s in ("C2","C3","90.00","10.00","101.01"))
    with pytest.raises(WorkspaceError):
        expense_view.export_csv(a[3])
    # A project spans both departments without granting access to other expenses in them.
    data = proposal(a,1)
    data["grants"][-1].update(projects=["P"])
    install(a,data)
    assert expense_view.summarize(a[-1])["total"] == "190.00"
    data = proposal(a,2)
    data["grants"][-1].update(ends=TODAY-timedelta(days=1))
    install(a,data)
    assert expense_view.summarize(a[-1])["count"] == 0
    data = proposal(a,3)
    data["grants"][-1].update(starts=TODAY+timedelta(days=1))
    install(a,data)
    assert not scopes.describe(a[-1])["departments"]


def decision(no, **updates):
    return expenses.Action(**(dict(claim_no=no,version=1,action="approve") | updates))


def batch(*keys, version=1):
    return expenses.Batch(scope_version=version,idempotency_key="decision-1",
                          decisions=[decision(k) for k in keys])


def test_cross_scope_writes_and_batch_atomicity(db):
    from spendguard.app import expense_view
    users = setup_company(db)
    install(users,proposal(users))
    with pytest.raises(WorkspaceError):
        expenses.act(users[2],decision("C2"))
    with pytest.raises(WorkspaceError):
        expenses.decide_batch(users[2],batch("C1","C2"))
    assert expense_view.detail(users[0],"C1")["version"] == 1
    saved=expenses.decide_batch(users[2],batch("C1"))
    assert not saved["duplicate"] and saved["decisions"][0]["version"] == 2
    assert expenses.decide_batch(users[2],batch("C1"))["duplicate"]
    with pytest.raises(WorkspaceError):
        expenses.decide_batch(users[2],batch("C2"))
    install(users,proposal(users,1))
    with pytest.raises(WorkspaceError):
        expenses.decide_batch(users[2],batch("C1"))
    assert len(expense_view.detail(users[0],"C1")["events"]) == 2


def test_role_change_requires_new_scope_and_never_allows_self_review(db):
    from spendguard.app import scopes
    users = setup_company(db)
    install(users,proposal(users))
    team.change(users[0],team.Change(actor=users[1].actor,role="approver",version=1))
    switched = replace(users[1],role="approver",member_version=2)
    assert not scopes.describe(switched)["enterprise"]
    assert not expenses.dashboard(switched)["claims"]
    users[1] = switched
    install(users,proposal(users,1))
    with pytest.raises(WorkspaceError):
        expenses.act(switched,decision("C1"))
    with pytest.raises(WorkspaceError):
        expenses.act(users[2],decision("C1"))


def test_scoped_submission_needs_authoritative_invoice_mapping(db):
    users = story(db)
    configure(users)
    receipt(users,"T1","33.03")
    p=proposal(users)
    p["grants"][1].update(enterprise=False,departments=["RD"])
    install(users,p)
    with pytest.raises(WorkspaceError):
        expenses.submit(users[1],claim(amount="33.03"))
    p.update(version=1,invoices=[dict(invoice_no="T1",department="RD")])
    install(users,p)
    with pytest.raises(WorkspaceError):
        expenses.submit(users[1],claim(amount="33.03",department="SALES"))
    assert expenses.submit(users[1],claim(amount="33.03"))["amount"] == "33.03"
    assert len(expenses.dashboard(users[1])["claims"]) == 1


def test_batch_interrupted_midway_and_no_receipt(db):
    from spendguard.app import expense_view
    users = setup_company(db)
    receipt(users,"T4","1.01")
    expenses.submit(users[1],claim("C4",invoice="T4",amount="1.01"))
    install(users,proposal(users))
    bad = expenses.Batch(scope_version=1,idempotency_key="decision-1",
        decisions=[decision("C1"),decision("C4",version=2)])
    with pytest.raises(WorkspaceError) as error:
        expenses.decide_batch(users[2],bad)
    assert error.value.status == 409
    assert expense_view.detail(users[0],"C1")["version"] == 1
    saved = expenses.decide_batch(users[2],batch("C1","C4"))
    assert len(saved["decisions"]) == 2
    assert expenses.decide_batch(users[2],batch("C1","C4"))["duplicate"]
    assert expense_view.detail(users[2],"C1",1)["status"] == "pending"
    assert expense_view.detail(users[2],"C1",2)["status"] == "approved"


def test_draft_rejection_tool_payload_csv_and_retention(db):
    from spendguard.app import history_check, jobs
    from spendguard.investigation.store import _check_payload, InvalidState
    from test_workspace import submit
    users = story(db)
    admin = users[0]
    ids = submit(admin)
    sid = next(iter(ids.values()))
    draft = admin.get(sid)
    for marker in ("API_KEY=synthetic-sensitive-marker", "银行卡号 6222 0000 0000 1234"):
        with pytest.raises(WorkspaceError) as denial:
            admin.confirm(sid,{"supplier":marker},revision=draft.revision)
        assert marker not in str(denial.value)
        assert marker not in history_check._safe(marker)
        with pytest.raises(InvalidState):
            _check_payload({"observation":[{"snippet":marker}]},where="event")
    assert history_check._safe(" =1+1").startswith("'")
    with db.transaction() as q:
        assert "synthetic-sensitive" not in q("SELECT body FROM sg_drafts WHERE sid=?",(sid,)).fetchone()[0]
        q("UPDATE sg_drafts SET expires=1 WHERE sid=?",(sid,))
        q("INSERT INTO sg_ocr_jobs(id,owner,fingerprint,filename,kind,state,created,expires) "
          "VALUES ('j',?,'test','demo','invoice','queued',1,2)",(admin.owner,))
    preview = jobs.retention(admin)
    assert preview["expired"] == {"sg_drafts":1,"sg_ocr_jobs":1}
    assert preview["dry_run"] and jobs.retention(admin) == preview
    with pytest.raises(WorkspaceError):
        jobs.retention(users[1])


def test_policy_changes_invalidate_old_actor_and_unsplit_data(db):
    from spendguard.app import scopes, expense_view
    from spendguard.app.team_access import CheckedDatabase
    from test_workspace import submit
    users = setup_company(db)
    key = users[0].archive(dict(mode="sample",case_id="SG47"))
    sid = next(iter(submit(users[0]).values()))
    install(users,proposal(users))
    old = replace(users[-1],access=scopes.Access(1,False,("RD",)))
    for operation in ("get_close_workpapers","export_close_workpaper","query_financial_metric",
                      "get_cockpit_overview","post_treasury_plan_confirm","job_list","post_executive_qa"):
        with pytest.raises(WorkspaceError):
            with CheckedDatabase(old,True,operation).transaction():
                pytest.fail("unpartitioned data must be denied")
    assert old.recent() == []
    for read in (lambda:old.read_report(key),lambda:old.get(sid)):
        with pytest.raises(WorkspaceError):
            read()
    new = proposal(users,1)
    new["grants"][-1]["departments"] = ["SALES"]
    install(users,new)
    with pytest.raises(WorkspaceError):
        expense_view.export_csv(old)
    assert expense_view.summarize(users[-1])["total"] == "90.00"


PG = os.getenv("SG_TEST_DATABASE_URL")


@pytest.mark.skipif(not PG,reason="needs disposable PostgreSQL")
def test_pg_policy_revocation_wins_lock_and_stale_replay(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from spendguard.app import scopes, expense_view
    from spendguard.app.team_access import CheckedDatabase
    db = Database(PG)
    users = setup_company(db)
    install(users,proposal(users))
    old = replace(users[2],access=scopes.Access(1,False,("RD",)))
    caller = replace(old,db=CheckedDatabase(old,True,"decide_expense"))
    update = proposal(users,1)
    update["grants"][2].update(departments=[])
    body = scopes.Proposal(**update)
    preview = scopes.preview(users[0],body)
    locked, started, release = Event(), Event(), Event()
    original = scopes._review

    def pause(q,space,proposal):
        result = original(q,space,proposal)
        locked.set()
        assert release.wait(10)
        return result

    def decision_request():
        started.set()
        return expenses.act(caller,decision("C1"))

    monkeypatch.setattr(scopes,"_review",pause)
    with ThreadPoolExecutor(2) as workers:
        writer = workers.submit(scopes.activate,users[0],scopes.Activation(
            proposal=body,preview=preview["preview"]))
        assert locked.wait(10)
        approving = workers.submit(decision_request)
        assert started.wait(10)
        try:
            from concurrent.futures import TimeoutError
            with pytest.raises(TimeoutError):
                approving.result(timeout=0.15)
        finally:
            release.set()
        assert writer.result()["version"] == 2
        with pytest.raises(WorkspaceError) as exc:
            approving.result()
        assert exc.value.status == 403
    assert expense_view.detail(users[0],"C1")["version"] == 1
    for _ in range(2):
        Database(PG).close()
    assert scopes.describe(users[2])["version"] == 2
    assert expense_view.summarize(users[2])["count"] == 0
    db.close()


@pytest.mark.skipif(not PG,reason="needs disposable PostgreSQL")
def test_pg_scope_api_audit_and_expired_links(live_app):
    from test_p2_assistant import _Client
    from test_team_access import credentials
    from urllib.error import HTTPError
    from spendguard.app.workspace import _verifier
    state, base = live_app
    state.database = db = Database(PG)
    users = setup_company(db)
    clients = []
    for idx in (0,5,2,1):
        data = credentials()
        salt = os.urandom(16).hex()
        with db.transaction() as q:
            q("UPDATE sg_accounts SET login=?,salt=?,verifier=? WHERE id=?",
              (data["login"],salt,_verifier(data["password"],salt),users[idx].actor))
        client = _Client(base)
        assert client.req("POST","/api/login",data)[0] == 200
        clients.append(client)
    admin,auditor,approver,operator = clients
    p = proposal(users)
    def activate():
        status,info=admin.req("POST","/api/team/scope/preview",p)
        assert status == 200 and info["unassigned"] == 1
        assert admin.req("POST","/api/team/scope/activate",dict(proposal=p,preview=info["preview"]))[0]==200
    assert auditor.req("POST","/api/team/scope/preview",p)[0]==403
    assert admin.req("GET","/api/team/scope")[1]["mode"]=="legacy"
    activate()
    session = auditor.req("GET","/api/workspace")[1]
    assert session["scope_restricted"] and session["scope_context"]
    assert auditor.req("GET","/api/expenses/summary")[1]["total"]=="100.00"
    assert auditor.req("GET","/api/expenses?query=C2")[1]["claims"]==[]
    assert auditor.req("POST","/api/expenses/assistant",{})[1]["references"][0]["claim_no"]=="C1"
    assert admin.req("GET","/api/team/retention")[1]["dry_run"]
    for path in ("ledger","team/audit","close/workpapers?period=2026-04",
                 "close/workpapers/export?period=2026-04&version=1","ingest/jobs","ingest/session/random"):
        assert auditor.req("GET","/api/"+path)[0]==403, path
    assert auditor.req("GET","/api/expenses/detail?claim_no=C2&version=1")[0]==404
    assert operator.req("GET","/api/expenses/export")[0] == 403
    with auditor.opener.open(base+"/api/expenses/export",timeout=10) as r:
        assert "100.00" in r.read().decode("utf8") and r.headers["Cache-Control"]=="no-store"
    assert approver.req("POST","/api/expenses/batch",batch("C1").model_dump(mode="json"))[0] == 200
    link=base+"/api/expenses/detail?claim_no=C1&version=1"
    with auditor.opener.open(link,timeout=10) as r:
        assert "100.00" in r.read().decode("utf8")
    p["version"]=1
    p["grants"][-1]["departments"]=[]
    activate()
    assert auditor.req("GET","/api/expenses/export?context="+session["scope_context"])[0] == 403
    with pytest.raises(HTTPError) as denied:
        auditor.opener.open(link,timeout=10)
    assert denied.value.code==404
    request_id=denied.value.headers["X-SG-Request-ID"]
    marker="sk-SYNTHETICMARKER1234"
    status, error=auditor.req("GET","/api/expenses/detail?claim_no="+marker)
    assert status==404 and marker not in json.dumps(error)
    events=admin.req("GET","/api/team/audit")[1]["events"]
    assert marker not in json.dumps(events)
    record=next(e for e in events if e["request_id"]==request_id)
    assert record["reason"]=="not_visible" and record["scope_version"]==2
    assert record["actor"]==users[5].actor and record["object_version"] == 1
    assert any(e["reason"]=="scope_denied" for e in events)
    assert any(e["reason"]=="role_denied" for e in events)
    db.close()


def second_admin(db):
    users = story(db)
    team.change(users[0], team.Change(actor=users[-1].actor, version=1, role="admin"))
    users[-1] = replace(users[-1], role="admin", member_version=2)
    return users


def test_temporary_admin_cannot_grant_permanent_access_or_replace_last_admin(db):
    from spendguard.app import scopes
    users = second_admin(db)
    data = proposal(users)
    data["grants"][-1] = dict(actor=users[-1].actor, member_version=2, enterprise=True, ends=TODAY)
    install(users, data)
    assert scopes.describe(users[-1])["enterprise"]
    data["version"] = 1
    del data["grants"][-1]["ends"]
    with pytest.raises(WorkspaceError) as error:
        install([users[-1]], data)
    assert error.value.status == 403
    with pytest.raises(WorkspaceError) as error:
        team.change(users[0])
    assert error.value.status == 409
    assert install(users, data)["version"] == 2
    assert team.change(users[0])["ok"]
    assert scopes.describe(users[-1])["enterprise"]


@pytest.mark.skipif(not PG, reason="needs disposable PostgreSQL")
def test_pg_invitation_loses_authority_even_after_later_regrant():
    from test_team_access import credentials
    db = Database(PG)
    users = second_admin(db)
    account = credentials()
    invitation = team.Invitation(login=account["login"], role="operator")
    code = team.invite(users[-1], invitation)["invite"]
    data = proposal(users)
    install(users, data)
    with pytest.raises(WorkspaceError) as denied:
        team.join(db, team.Join(**account, invite=code))
    assert denied.value.status == 403
    data["version"] = 1
    data["grants"][-1] = dict(actor=users[-1].actor, member_version=2, enterprise=True)
    install(users, data)
    with pytest.raises(WorkspaceError):
        team.join(db, team.Join(**account, invite=code))
    fresh = team.invite(users[-1], invitation)["invite"]
    member = db.resolve(team.join(db, team.Join(**account, invite=fresh)))
    assert member.role == "operator" and not member.access.enterprise
    assert not member.access.departments and not member.access.projects
    db.close()
