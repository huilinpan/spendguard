"""SG-22/23 · HTTP 账号、旧工作区迁移、权限和审计。"""
import json
import os
import secrets
from concurrent.futures import ThreadPoolExecutor
from urllib.error import HTTPError

import pytest

from spendguard.app.workspace import Database, Workspace, WorkspaceError

PG = os.getenv("SG_TEST_DATABASE_URL")
requires_pg = pytest.mark.skipif(not PG, reason="需要隔离 PostgreSQL")


def credentials():
    return dict(login=secrets.token_hex(8), password=secrets.token_hex(12))


def denied(call, path, body=None, status=403):
    with pytest.raises(HTTPError) as exc:
        call(path, body)
    assert exc.value.code == status, exc.value.read()


def test_guest_cannot_obtain_members_audit_or_register(http):
    _, client = http
    guest = client()
    for path in ["team", "team/audit", "history/check", "history/export"]:
        denied(guest, path)
    denied(guest, "team/invite", {"login": "guest", "role": "admin"})
    denied(guest, "team/join", dict(**credentials(), invite="x"*40))


def test_membership_migration_twice_preserves_single_user_data():
    from spendguard.app import team
    db = Database()
    with db.transaction() as q:
        for owner in ["a", "b"]:
            q("INSERT INTO sg_accounts VALUES (?,?,?,?,?)", (owner, owner, "同名", "stub", "stub"))
        team.migrate(q)
        team.migrate(q)
        rows = q("SELECT actor,owner,role FROM sg_members ORDER BY actor").fetchall()
    assert rows == [("a", "a", "solo"), ("b", "b", "solo")]
    db.close()


@requires_pg
def test_legacy_tenant_migration_and_member_join(http):
    from spendguard.app import team
    from spendguard.app import ingest_api, ledger, budgets
    from test_budgets import _alloc_req, DAY
    state, client = http
    db = state.database = Database(PG, signup="test-only")
    old = dict(**credentials(), company="同名企业", invite="test-only")
    token = db.authenticate(old, create=True)
    space = db.resolve(token)
    drafts = ingest_api.sample_bundle(store=space)
    sid = drafts["documents"]["contract"]["session_id"]
    key = space.archive({"case_id": "shared", "mode": "uploaded"})
    budgets.allocate(space, _alloc_req(limit="99.01"), as_of=DAY)
    ledger.import_csv(space, ledger.Import(version=0, as_of=DAY.isoformat(), complete=True,
                      csv_text=ledger.HEADER+"\nC,R,I,甲,"+DAY.isoformat()+",在途,30.01"))
    with db.transaction() as q:
        q("DELETE FROM sg_members WHERE actor=?", (space.owner,))
    for _ in range(2):
        state.database = Database(PG, signup="test-only")
        again = state.database.resolve(token)
        assert again.owner == space.owner and again.read_report(key)["case_id"] == "shared"
        assert again.get(sid).source_hash == space.get(sid).source_hash
        assert budgets.read(again).version == ledger.read(again)[0] == 1
    admin, stranger = client(), client()
    admin("login", old)
    stranger("register", dict(**credentials(), company=old["company"], invite="test-only"))
    assert not stranger("workspace")["reports"]
    denied(stranger, "reports/"+key, status=404)
    denied(stranger, "ingest/session/"+sid, status=400)
    fields = credentials()
    ticket = admin("team/invite", dict(login=fields["login"], role="operator"))
    denied(client(), "team/join", dict(**credentials(), invite=ticket["invite"]))
    def join(_):
        member = client()
        try:
            member("team/join", dict(**fields, invite=ticket["invite"]))
            return member
        except HTTPError as exc:
            assert exc.code in (403, 409)
    with ThreadPoolExecutor(2) as pool:
        joined = [c for c in pool.map(join, range(2)) if c]
    assert len(joined) == 1
    member = joined[0]
    assert member("workspace")["reports"][0]["id"] == key
    assert member("ingest/session/"+sid)["session_id"] == sid
    assert member("ledger")["in_flight"] == "30.01"
    assert member("budgets")["version"] == 1
    assert admin("workspace")["role"] == "admin"
    denied(stranger, "team/change", dict(actor=member("workspace")["actor"], version=1, role="auditor"), 404)
    older = client()
    older("login", fields)
    member("team/leave", {})
    assert member("workspace")["company"] == ""
    denied(older, "workspace", status=401)
    denied(member, "login", fields, 403)
    with db.transaction() as q:
        team.migrate(q)
    denied(member, "login", fields, 403)
    assert admin("ledger")["version"] == 1


@requires_pg
def test_role_change_revocation_and_audit(http):
    state, client = http
    state.database = Database(PG, signup="test-only")
    admin, user = client(), client()
    admin("register", dict(**credentials(), company="合成乙", invite="test-only"))
    fields = credentials()
    ticket = admin("team/invite", dict(login=fields["login"], role="operator"))
    user("team/join", dict(**fields, invite=ticket["invite"]))
    actor = user("workspace")["actor"]
    assert user("ingest/sample", {})["documents"]
    denied(user, "history/export")
    denied(user, "team/invite", dict(role="cashier", login="member"))
    denied(admin, "payees/decision", {})
    denied(admin, "team/leave", {}, 409)
    admin("team/change", dict(actor=actor, version=1, role="auditor"))
    assert user("workspace")["role"] == "auditor"
    denied(user, "ingest/sample", {})
    denied(user, "ledger/reserve/private-marker", {})
    denied(user, "budgets", {})
    denied(admin, "team/change", dict(actor=actor, version=1, role="admin"), 409)
    log = user("team/audit")["events"]
    assert any(e["actor"] == actor and e["operation"] == "sample" and e["status"] == 200 for e in log)
    assert any(e["actor"] == actor and e["operation"] == "reserve_ledger" and e["status"] == 403
               and e["member_version"] == 2 for e in log)
    assert all(t not in json.dumps(log) for t in (fields["password"], ticket["invite"], "private-marker"))
    admin("team/change", dict(actor=actor, version=2, role="auditor", active=False))
    denied(user, "workspace", status=401)
    denied(user, "login", fields)
    admin("team/change", dict(actor=actor, version=3, role="operator"))
    assert user("login", fields)["ok"]


def test_workspace_post_matrix_is_exhaustive():
    from spendguard.app import team, web
    posts = {r.name for r in web.router.routes if "POST" in r.methods and "space" in r.endpoint.__annotations__}
    assert posts == set(team.POST_ACCESS)
    for route in ("reserve_ledger", "save_ledger", "post_reconciliation_allocation"):
        assert team.allowed("cashier", route, "POST")
        assert not team.allowed("operator", route, "POST")
    for route in ("decide_payee", "confirm_obligations", "post_policy_signoff"):
        assert team.allowed("approver", route, "POST")
        assert not any(team.allowed(r, route, "POST") for r in ("operator", "admin", "cashier", "auditor"))
    assert not team.allowed("admin", "unclassified", "POST")
    assert not team.allowed("auditor", "reserve_budget", "POST")


@requires_pg
def test_three_business_roles_share_data_without_impersonation(http):
    from test_budgets import _alloc_req, _mut_req
    from spendguard.app import ledger
    from datetime import date
    state, client = http
    state.database = Database(PG, signup="test-only")
    admin = client()
    admin("register", dict(**credentials(), company="岗位隔离", invite="test-only"))
    people = {}
    for role in ("operator", "approver", "cashier"):
        fields = credentials()
        invite = admin("team/invite", dict(login=fields["login"], role=role))
        u = people[role] = client()
        u("team/join", dict(**fields, invite=invite["invite"]))
        assert u("workspace")["role"] == role
    operator, approver, cashier = people.values()
    budget = _alloc_req(limit="100.00").model_dump(mode="json")
    denied(operator, "budgets", budget)
    denied(admin, "budgets", budget)
    assert approver("budgets", budget)["version"] == 1
    hold = _mut_req(1, amount="30.01").model_dump(mode="json")
    denied(approver, "budgets/reserve", hold)
    assert operator("budgets/reserve", hold)["version"] == 2
    today = date.today().isoformat()
    raw = dict(version=0, complete=True, as_of=today,
               csv_text=ledger.HEADER+f"\nDEMO-C01,REQ-01,I,甲,{today},在途,30.01")
    denied(admin, "ledger", raw)
    denied(operator, "ledger", raw)
    assert cashier("ledger", raw)["version"] == 1
    row = admin("history/check")["rows"][0]
    assert row["delta"] == "0.00" and row["held"] == "30.01"
    assert operator("history/check")["in_flight"] == "30.01"
    denied(cashier, "team/audit")
    events = admin("team/audit")["events"]
    for name, role in (("reserve_budget", "operator"), ("allocate_budget", "approver"), ("save_ledger", "cashier")):
        assert any(e["actor"] == people[role]("workspace")["actor"] and e["object_version"]
                   for e in events if e["status"] == 200 and e["operation"] == name)
    budget_events = admin("budgets")["events"]
    assert [e["operator"] for e in budget_events] == [approver("workspace")["actor"], operator("workspace")["actor"]]


def test_revocation_guard_at_business_transaction_boundary():
    from spendguard.app import team
    from spendguard.app.team_access import CheckedDatabase
    db = Database()
    with db.transaction() as q:
        q("INSERT INTO sg_accounts VALUES ('a','one','甲','stub','stub')")
        team.migrate(q)
    old = Workspace(db, "a", "甲", actor="a")
    guard = CheckedDatabase(old, True)
    with db.transaction() as q:
        q("UPDATE sg_members SET version=2,role='admin' WHERE actor='a'")
    with pytest.raises(WorkspaceError, match="岗位"):
        with guard.transaction():
            pytest.fail("旧权限不能开始业务写入")
    db.close()


def test_unclassified_get_never_grants_export_or_read():
    from spendguard.app import team, web
    assert not team.allowed("auditor", "new_unclassified_route", "GET")
    assert not team.allowed("admin", "workspace", "PATCH")
    gets = {r.name for r in web.router.routes if "GET" in r.methods and "space" in r.endpoint.__annotations__}
    assert gets == set(team.GET_ACCESS)


def test_migration_failure_rolls_back_without_touching_old_rows():
    from spendguard.app import team
    db = Database()
    with db.transaction() as q:
        q("INSERT INTO sg_accounts VALUES ('legacy','old','同名','s','v')")
        q("INSERT INTO sg_reports VALUES ('legacy','report',1,'X','uploaded','{}')")
    with pytest.raises(RuntimeError, match="模拟中断"):
        with db.transaction() as q:
            team.migrate(q)
            assert q("SELECT COUNT(*) FROM sg_members").fetchone()[0] == 1
            raise RuntimeError("模拟中断")
    with db.transaction() as q:
        assert not q("SELECT actor FROM sg_members").fetchall()
        assert q("SELECT body FROM sg_reports WHERE account='legacy'").fetchone() == ("{}",)
        team.migrate(q)
        assert q("SELECT owner FROM sg_members WHERE actor='legacy'").fetchone()[0] == "legacy"
    db.close()


@requires_pg
def test_expired_reissued_and_revoked_issuer_invites(http):
    state, client = http
    db = state.database = Database(PG, signup="test-only")
    a, b = client(), client()
    a("register", dict(**credentials(), company="合成", invite="test-only"))
    admin = credentials()
    admin_code = a("team/invite", dict(login=admin["login"], role="admin"))["invite"]
    b("team/join", dict(**admin, invite=admin_code))
    fields = credentials()
    def issue():
        return b("team/invite", dict(login=fields["login"], role="approver"))["invite"]
    old, new = issue(), issue()
    denied(client(), "team/join", dict(**fields, invite=old))
    with db.transaction() as q:
        q("UPDATE sg_team_invites SET expires=0 WHERE login=?", (fields["login"],))
    denied(client(), "team/join", dict(**fields, invite=new))
    unused = issue()
    a("team/change", dict(actor=b("workspace")["actor"], role="auditor", version=1))
    denied(client(), "team/join", dict(**fields, invite=unused))
    assert len(a("team")["members"]) == 2
