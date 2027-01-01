"""SG-29..32 synthetic purchase, credit, travel and supplier cases."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import os

import pytest
from pydantic import ValidationError

from payment_story import story, configure, TODAY, sample
from spendguard.app import budgets, reconciliation as recon, http_models as schema, ledger, history_check
from spendguard.app.workspace import Database, WorkspaceError

SUP = sample.SUPPLIER
D = TODAY - timedelta(days=5)


@pytest.fixture
def users():
    db = Database()
    yield story(db)
    db.close()


def face(no="IN-1", amount="100.01", day=D, **changes):
    from spendguard.app.invoices import Invoice
    args = dict(invoice_no=no, supplier=SUP, issued_on=day, net=amount, tax="0", total=amount,
                original_ref="附件-"+no, contract_no="DEMO-C01", acceptance_ref="YS-1", due_on=TODAY)
    args.update(changes)
    return Invoice(**args)


def put(users, *args, **kw):
    from spendguard.app import invoices
    return invoices.record(users[1], face(*args, **kw))


def allocate(users, amount, version=0, day=D+timedelta(days=1)):
    bank = recon.read_bank_entries(users[4]).entries[0]
    item = recon.read_open_items(users[4]).items[0]
    return recon.allocate(users[4], schema.AllocationRequest(version=version, reviewer="finance",
        reference="REF-"+str(version), decided_on=day,
        legs=[dict(open_item_id=item.item_id, bank_entry_id=bank.entry_id, amount=amount)]))


def bank(users):
    recon.import_bank_entries(users[4], schema.BankEntryImportRequest(batch_id="B", entries=[
        dict(account_label="合成", bank_txn_id="BK1", direction="outflow", booked_on=D,
             counterparty=SUP, amount="100.01")]))


def test_statement_replay_partial_reverse_close(users):
    from spendguard.app import payables
    put(users)
    assert put(users)["duplicate"]
    assert recon.read_open_items(users[1]).version == 1
    bank(users)
    allocate(users, "40.00")
    alloc_id = recon.read_allocations(users[4]).allocations[0].allocation_id
    recon.reverse_allocation(users[4], schema.AllocationReverseRequest(version=1, allocation_id=alloc_id,
        reviewer="finance", reference="REV", decided_on=D+timedelta(days=3), evidence_note="重核"))
    allocate(users, "100.01", 2, TODAY)

    def report(a, b):
        return payables.statement(users[5], D+timedelta(days=a), D+timedelta(days=b), SUP)
    assert not report(-2, -1)["items"]
    part = report(0, 1)
    row = part["items"][0]
    assert row["state"] == "partial" and row["acceptance_ref"] == "YS-1"
    assert row["contract_no"] == "DEMO-C01" and row["source_ref"] == "IN-1"
    assert row["events"][0]["bank_txn_id"] == "BK1"
    assert part["due"][0]["amount"] == "60.01"
    rev = report(2, 4)["statements"][0]
    assert (rev["opening"], rev["additions"], rev["net_allocated"], rev["closing"]) == (
        "60.01", "0.00", "-40.00", "100.01")
    last = report(0, 5)
    assert last["items"][0]["state"] == "settled" and not last["due"]
    assert last["statements"][0]["closing"] == "0.00"
    with pytest.raises(WorkspaceError):
        report(1, 0)


def test_credit_adjusts_only_ap_not_bank_or_history(users):
    from spendguard.app import invoices, payables
    put(users, net="90.00", tax="10.01")
    put(users, "RED", "20.00", TODAY, credit_for="in-1")
    put(users, "RED2", "0.01", TODAY, credit_for="IN-1")
    with pytest.raises(WorkspaceError):
        put(users, "RED3", "80.01", TODAY, credit_for="IN-1")
    assert invoices.register(users[5])["items"][0]["remaining"] == "80.00"
    assert payables.statement(users[5], D, TODAY-timedelta(days=1))["items"][0]["closing"] == "100.01"
    assert payables.statement(users[5], TODAY, TODAY)["statements"][0]["additions"] == "-20.01"
    assert recon.get_open_items_view(users[5])["payable_remaining"] == "80.00"
    bank(users)
    with pytest.raises(WorkspaceError):
        allocate(users, "80.01")
    allocate(users, "80.00")
    assert recon.get_open_items_view(users[5])["payable_remaining"] == "0.00"
    assert recon.read_allocations(users[5]).bank_allocated(
        recon.read_bank_entries(users[5]).entries[0].entry_id) == 80
    with pytest.raises(WorkspaceError):
        put(users, "R4", "0.01", TODAY, credit_for="IN-1")


def test_bad_originals_duplicate_and_owner(users):
    from spendguard.app import invoices
    bad = put(users, tax="0.01")
    assert bad["issues"] and bad["face"]["original_ref"] == "附件-IN-1"
    assert put(users, "MISS", original_ref=None)["issues"]
    assert put(users, "EMPTY", total=None)["issues"]
    assert recon.read_open_items(users[1]).version == 0
    assert not put(users)["issues"]
    with pytest.raises(WorkspaceError):
        put(users, "ｉｎ-１", "101")
    other = story(users[0].db)
    assert not invoices.register(other[5])["items"]
    with pytest.raises(WorkspaceError):
        put(other, "R", "10", credit_for="IN-1")
    assert not put(other)["duplicate"]
    assert len(invoices.register(users[5])["items"]) == 4


@pytest.mark.parametrize("bad", ["1.001", "1e1", "-1", "NaN", "1"*17, 1.2, True])
def test_currency_boundary(bad):
    with pytest.raises(ValidationError):
        face(amount=bad)


def receipt(users, no="T1", amount="6000"):
    return put(users, no, amount, purpose="expense", contract_no=None, acceptance_ref=None, due_on=None)


def claim(no="C1", invoice="T1", amount="6000", **updates):
    from spendguard.app.expenses import Claim
    data = dict(claim_no=no, department="RD", kind="travel", destination="合成市",
        depart_on=D, return_on=TODAY, purpose="客户拜访",
        lines=[dict(category="住宿", invoice_no=invoice, spent_on=D, amount=amount)])
    data.update(updates)
    return Claim(**data)


def act(user, event, action="approve"):
    from spendguard.app import expenses
    return expenses.act(user, expenses.Action(claim_no=event["claim_no"], version=event["version"],
                                              action=action, note="合成核查"))


def test_travel_order_budget_roles_and_release(users):
    from spendguard.app import expenses
    admin, operator, first, second, cashier, auditor = users
    configure(users)
    receipt(users)
    for stop, actor in [("reject", first), ("withdraw", operator)]:
        pending = expenses.submit(operator, claim(no=stop))
        with pytest.raises(WorkspaceError):
            expenses.submit(operator, claim())
        act(actor, pending, stop)
        assert budgets.read(auditor).version == 2 and not recon.read_open_items(auditor).items
    pending = expenses.submit(operator, claim())
    for user, action in [(admin,"approve"), (operator,"approve"), (second,"approve"), (cashier,"register")]:
        with pytest.raises(WorkspaceError):
            act(user, pending, action)
    step = act(first, pending)
    with pytest.raises(WorkspaceError):
        act(first, pending)
    final = act(second, step)
    assert final["status"] == "approved" and budgets.read(auditor).version == 2
    posted = act(cashier, final, "register")
    assert posted["status"] == "registered" and budgets.read(auditor).version == 4
    assert recon.get_open_items_view(auditor)["payable_remaining"] == "6000.00"
    assert ledger.read(cashier)[0] == 1
    assert all(not r["issues"] for r in history_check.check(auditor, TODAY)["rows"] if r["request_no"] != "OLD")
    with pytest.raises(WorkspaceError):
        act(cashier, final, "register")
    with pytest.raises(WorkspaceError):
        expenses.submit(operator, claim("C2"))


def test_procurement_expense_collision_and_credit(users):
    from spendguard.app import expenses
    configure(users)
    put(users)
    with pytest.raises(WorkspaceError):
        expenses.submit(users[1], claim(invoice="IN-1", amount="100.01"))
    with pytest.raises(WorkspaceError):
        receipt(users, "old-i")
    receipt(users)
    with pytest.raises(WorkspaceError):
        expenses.submit(users[1], claim(amount="6000.01"))
    put(users, "R", "0.01", TODAY, purpose="expense", credit_for="T1",
        contract_no=None, acceptance_ref=None, due_on=None)
    with pytest.raises(WorkspaceError):
        expenses.submit(users[1], claim())
    event = expenses.submit(users[1], claim(amount="5999.99"))
    configure(users, version=1)
    with pytest.raises(WorkspaceError):
        act(users[2], event)
    act(users[1], event, "withdraw")


def test_supplier_risks_and_followup(users):
    from spendguard.app import supplier_risk as risk
    from test_payees import proposal, B
    from spendguard.app import payees
    assert risk.profile(users[5], SUP)["price_basis"] == "依据不足"
    for i, price in enumerate(("10.00", "10.00", "14.00")):
        put(users, f"N{i}", "100", D+timedelta(days=i), sku="A", unit_price=price)
    payees.append(users[1], proposal(version=2, acc=B))
    risk.dispute(users[1], risk.Dispute(supplier=SUP, contract_no="DEMO-C01", reference="D1", reason="交付争议"))
    result = risk.profile(users[5], SUP)
    assert not result["auto_blocks_payment"]
    cases = {r["kind"]:r for r in result["cases"]}
    assert set(cases) >= {"account_change","price_spike","dispute"}
    assert all(r["evidence"] for r in cases.values())
    case = cases["dispute"]
    body = dict(supplier=SUP, case_id=case["case_id"], responsible=users[1].actor, note="已核实协议")
    assert case["version"] == 1 and len(case["events"]) == 1
    action = risk.Follow(**body, version=1, action="assign")
    with pytest.raises(WorkspaceError):
        risk.handle(users[5], action)
    risk.handle(users[2], action)
    with pytest.raises(WorkspaceError):
        risk.handle(users[2], action)
    risk.handle(users[2], risk.Follow(**body, version=2, action="close"))
    closed = next(r for r in risk.profile(users[5], SUP)["cases"] if r["kind"]=="dispute")
    assert closed["status"] == "closed" and len(closed["events"]) == 3


def test_legacy_csv_reverse_collision_and_duplicate_clue(users):
    from spendguard.app import supplier_risk
    receipt(users)
    csv = ledger.HEADER+f"\nDEMO-C01,OLD,OLD-I,{SUP},{TODAY},在途,30000.00"
    def upload(no):
        body = ledger.Import(version=1, as_of=str(TODAY), complete=True,
            csv_text=csv+f"\nOTHER,REQ,{no},{SUP},{TODAY},在途,30000.00")
        ledger.import_csv(users[4], body)
    with pytest.raises(WorkspaceError):
        upload("ｔ１")
    upload("old-i")
    profile = supplier_risk.profile(users[5], SUP)
    assert profile["score"] is None and profile["cases"][0]["kind"] == "duplicate"
    assert "OTHER / REQ" in profile["cases"][0]["evidence"]
    assert not supplier_risk.profile(story(users[0].db)[5], SUP)["cases"]


def test_no_reuse_from_old_open_items_import(users):
    receipt(users)
    def imp(ref):
        recon.import_open_items(users[1], schema.OpenItemImportRequest(batch_id="batch", items=[
            dict(direction="payable", source_type="invoice", source_ref=ref, contract_no="DEMO-C01",
                 original_amount="100.01", counterparty=SUP, issued_on=D, due_on=TODAY)]))
    with pytest.raises(WorkspaceError):
        imp("t 1")
    imp("in-1")
    assert put(users)["item_id"] == recon.read_open_items(users[1]).items[0].item_id
    with pytest.raises(WorkspaceError):
        imp("IN-1")
    assert recon.read_open_items(users[1]).version == 1


def test_expense_multiline_budget_and_trip(users):
    from spendguard.app import expenses
    configure(users)
    receipt(users)
    receipt(users, "T2", "50000.01")
    with pytest.raises(ValidationError):
        claim(return_on=D-timedelta(days=1))
    with pytest.raises(WorkspaceError):
        expenses.submit(users[1], claim(invoice="T2", amount="50000.01"))
    with pytest.raises(WorkspaceError):
        expenses.submit(users[1], claim(department="missing"))
    lines = [dict(category="合成", spent_on=D, invoice_no=no, amount=amount)
             for no,amount in [("T1","0.01"),("T2","5999.99")]]
    with pytest.raises(ValidationError):
        claim(lines=lines+[lines[0]])
    expense = expenses.Claim(kind="expense", purpose="办公", claim_no="R", lines=lines, department="RD")
    event = expenses.submit(users[1], expense)
    assert event["amount"] == "6000.00" and len(event["reviewers"]) == 2
    with pytest.raises(WorkspaceError):
        put(users, "R", "1", TODAY, purpose="expense", credit_for="T1",
            contract_no=None, acceptance_ref=None, due_on=None)


def test_guest_and_foreign_risk(http, users):
    from test_team_access import denied
    from spendguard.app import supplier_risk as risk
    guest = http[1]()
    for path in ("expenses","invoices","payables?start=2025-01-01&as_of=2025-02-01","supplier-risk?supplier=x"):
        denied(guest,path)
    event = risk.dispute(users[1], risk.Dispute(supplier=SUP, contract_no="DEMO-C01", reference="D", reason="争议"))
    foreign = story(users[0].db)
    follow = risk.Follow(supplier=SUP, case_id=event["case_id"], version=1, responsible=foreign[1].actor,
                         action="assign", note="核查")
    with pytest.raises(WorkspaceError):
        risk.handle(users[2], follow)
    with pytest.raises(WorkspaceError):
        risk.handle(foreign[2], follow)
    assert not risk.profile(foreign[5], SUP)["cases"]


@pytest.mark.skipif(not os.getenv("SG_TEST_DATABASE_URL"), reason="需隔离 PostgreSQL")
def test_pg_race_and_atomic_registration(monkeypatch):
    from spendguard.app import expenses
    db = Database(os.environ["SG_TEST_DATABASE_URL"])
    users = story(db)
    configure(users)
    def race(fn):
        def run(i):
            try:
                return fn(i)
            except WorkspaceError as e:
                return e.status
        with ThreadPoolExecutor(2) as pool:
            return list(pool.map(run, (0,1)))
    assert sorted(r["duplicate"] for r in race(lambda _:receipt(users))) == [False, True]
    results = race(lambda i:expenses.submit(users[1], claim("C"+str(i))))
    assert results.count(409) == 1
    submitted = next(r for r in results if isinstance(r, dict))
    final = act(users[3], act(users[2], submitted))
    def fail(*args):
        raise RuntimeError("最后一步失败")
    with monkeypatch.context() as m:
        m.setattr(expenses, "_append", fail)
        with pytest.raises(RuntimeError):
            act(users[4], final, "register")
    assert budgets.read(users[5]).version == 2 and recon.read_open_items(users[5]).version == 0
    assert race(lambda _:act(users[4], final, "register")).count(409) == 1
    assert budgets.read(users[5]).version == 4 and recon.read_open_items(users[5]).version == 1
    # 重复执行迁移后，仍能回看登记事件和唯一应付。
    Database(os.environ["SG_TEST_DATABASE_URL"]).close()
    assert expenses.dashboard(users[5])["claims"][0]["status"] == "registered"
    db.close()


@pytest.mark.skipif(not os.getenv("SG_TEST_DATABASE_URL"), reason="需隔离 PostgreSQL")
def test_pg_signed_in_requests_and_denials(http):
    from urllib.parse import quote
    from spendguard.app import approvals, team
    from test_team_access import credentials, denied
    state, client = http
    db = state.database = Database(os.environ["SG_TEST_DATABASE_URL"], signup="test-only")
    admin = story(db)[0]
    def join(owner, role):
        fields = credentials()
        ticket = team.invite(owner, team.Invitation(login=fields["login"],role=role))
        c = client()
        c("team/join", dict(**fields,invite=ticket["invite"]))
        return c
    op, first, second, cash, audit = [join(admin, r) for r in ("operator","approver","approver","cashier","auditor")]
    other = join(story(db)[0],"operator")
    approvals.configure(admin,approvals.Policy(version=0,threshold="6000.00",
        reviewers=[first("workspace")["actor"],second("workspace")["actor"]]))
    raw = face().model_dump(mode="json")
    denied(audit, "invoices/record",raw)
    assert op("invoices/record",raw)["item_id"]
    assert audit(f"payables?start={D}&as_of={TODAY}")["items"][0]["closing"] == "100.01"
    raw.update(invoice_no="T1", purpose="expense", net="6000", total="6000",
               contract_no=None, acceptance_ref=None, due_on=None, original_ref="T1")
    op("invoices/record",raw)
    assert not other("invoices")["items"]
    body = claim().model_dump(mode="json")
    denied(other,"expenses/submit",body,409)
    denied(op,"expenses/submit",dict(body,actor="spoof"),400)
    op("expenses/submit",body)
    action = dict(claim_no="C1", version=1, action="approve")
    denied(op,"expenses/decision",action)
    denied(second,"expenses/decision",action)
    denied(cash,"expenses/register",dict(action,action="register"),409)
    first("expenses/decision",action)
    second("expenses/decision",dict(action,version=2))
    register = dict(action,action="register",version=3)
    denied(audit,"expenses/register",register)
    cash("expenses/register",register)
    assert not other("expenses")["claims"]
    assert len(audit("expenses")["claims"][0]["events"]) == 4
    issue = op("supplier-risk/disputes", dict(supplier=SUP, contract_no="DEMO-C01",reference="D2",reason="异议"))
    url = "supplier-risk?supplier="+quote(SUP)
    assert not other(url)["cases"]
    follow = dict(supplier=SUP, case_id=issue["case_id"], version=1, note="核实完成",
                  action="close", responsible=op("workspace")["actor"])
    denied(audit,"supplier-risk/follow",follow)
    first("supplier-risk/follow",follow)
    assert audit(url)["cases"][0]["status"] == "closed"
    assert all("原件" not in str(row) for row in audit("team/audit")["events"])


def test_link_enterprise_archived_original_and_pending_procurement(users):
    from payment_story import archive
    from spendguard.app import approvals
    configure(users)
    key, report, _ = archive(users[1])
    raw = report["sources"]["invoice"]["fields"]
    num = raw["invoice_no"]["normalized"]
    args = dict(report_id=key, acceptance_ref="DEMO-G01")
    with pytest.raises(WorkspaceError):
        put(story(users[0].db), num, "33900", **args)
    task = approvals.submit(users[1], approvals.Submit(report_id=key))
    with pytest.raises(WorkspaceError):
        receipt(users, num, "33900")
    bad = put(users, num, "33900.01", **args)
    assert bad["issues"] and bad["origin"]["invoice_no"] == num and bad["origin"]["total"] == "33900.00"
    assert bad["origin"]["sha256"] == report["sources"]["invoice"]["sha256"]
    assert not recon.read_open_items(users[1]).items
    source = put(users, num, "33900", **args)
    assert not source["issues"] and source["origin"]["acceptance_ref"] == "DEMO-G01"
    act_body = approvals.Decision(report_id=key, version=task["version"], action="approve")
    assert approvals.decide(users[2], act_body)["step"] == 1


def test_backdated_credit_and_overdrawn_net_or_tax(users):
    put(users, net="90", tax="10.01")
    with pytest.raises(WorkspaceError):
        put(users, "R1", "10.02", net="0.00", tax="10.02", credit_for="IN-1")
    bank(users)
    allocate(users, "100.01")
    original = recon.read_allocations(users[4]).allocations[0]
    recon.reverse_allocation(users[4], schema.AllocationReverseRequest(version=1, allocation_id=original.allocation_id,
        reviewer="finance", reference="back", decided_on=TODAY, evidence_note="撤销"))
    with pytest.raises(WorkspaceError):
        put(users, "R2", "0.01", D, credit_for="IN-1")
    put(users, "R3", "0.01", TODAY, credit_for="IN-1")
    with pytest.raises(WorkspaceError):
        allocate(users, "1.00", version=2, day=D+timedelta(days=2))
