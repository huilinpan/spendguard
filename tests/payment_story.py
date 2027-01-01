"""Shared synthetic 120k story for approval tests and the isolated restore drill."""
from datetime import date
import secrets

from spendguard.app import budgets, http_models as schema, ingest_api, ledger, obligations, payees
from spendguard.app.workspace import Workspace
from spendguard.ingest import sample
from test_budgets import _alloc_req
from test_obligations import _submit_main, MAIN_SOURCE, _upload_five_docs
from test_payees import A, proposal, decision

TODAY = date.today()
NAME = "合成设备公司"


def populate(admin):
    owner = admin.owner
    db = admin.db
    roles = ("operator", "approver", "approver", "cashier", "auditor")
    users = [admin]
    # The isolated SQLite fixture, like the test PG fixture, contains no live credentials.
    for role in roles:
        actor = secrets.token_hex(16)
        with db.transaction() as q:
            q("INSERT INTO sg_accounts VALUES (?,?,?,?,?)", (actor, actor, NAME, "00"*16, "00"*64))
            q("INSERT INTO sg_members VALUES (?,?,?,1,1)", (actor, owner, role))
        users.append(Workspace(db, owner, NAME, actor=actor, role=role))
    prior = ledger.HEADER + f"\nDEMO-C01,OLD,OLD-I,{sample.SUPPLIER},{TODAY},在途,30000.00"
    ledger.import_csv(users[4], ledger.Import(version=0, as_of=str(TODAY), complete=True, csv_text=prior))
    budgets.allocate(users[2], _alloc_req(limit="50000", department="RD"), as_of=TODAY)
    budgets.allocate(users[2], _alloc_req(1, budget_id="ALL", scope_kind="company",
                                        limit="90000", department=None), as_of=TODAY)
    pending = payees.append(users[1], proposal())
    payees.append(users[2], decision(pending), decision=True)
    main = obligations.submit(users[1], _submit_main(source_text=MAIN_SOURCE.replace("11300", "120000")))
    obligations.decide(users[2], schema.ObligationDecision(contract_no="DEMO-C01", version=1,
        proposal_id=main["documents"][0]["proposal_id"], action="confirm", reviewer=users[2].actor, reference="OK"))
    return users


def story(db):
    owner = secrets.token_hex(16)
    with db.transaction() as q:
        q("INSERT INTO sg_accounts VALUES (?,?,?,?,?)", (owner, owner, NAME, "00"*16, "00"*64))
        q("INSERT INTO sg_members VALUES (?,?,'admin',1,1)", (owner, owner))
    return populate(Workspace(db, owner, NAME, role="admin", actor=owner))


def documents(user, amount="6000.00"):
    ids = _upload_five_docs(user, requested=amount)
    for kind in ("contract", "purchase_order", "invoice"):
        draft = user.get(ids[kind])
        values = dict(draft.confirmed)
        if kind == "contract":
            values["total_amount"] = "120000.00"
        elif kind == "purchase_order":
            values["total_amount"] = "33900.00"
            values["line_items"] = values["line_items"].replace("1130", "3390")
        else:
            values["amount"] = "33900.00"
            values["line_items"] = values["line_items"].replace("1000", "3000")
        ingest_api.confirm_document(draft.sid, values, store=user, revision=draft.revision)
    return ids


def review(user, ids):
    return ingest_api.audit_bundle(ids, store=user, as_of=TODAY,
        payee_documents=schema.PayeeDocuments(contract=A.model_dump(), payment_request=A.model_dump()),
        budget_ref=schema.BudgetBundleRef(department="RD"))


def archive(user, amount="6000.00"):
    ids = documents(user, amount)
    report = review(user, ids)
    return user.archive(report, sessions=ids), report, ids


def configure(users, threshold="6000.00", version=0):
    from spendguard.app import approvals as flow
    return flow.configure(users[0], flow.Policy(version=version, threshold=threshold,
        reviewers=[users[2].actor, users[3].actor], elevate_risk=True))


def decision_for(user, pending, action="approve", note="核对原件"):
    from spendguard.app import approvals as flow
    return flow.decide(user, flow.Decision(report_id=pending["report_id"], version=pending["version"],
                                          action=action, note=note))


def approved(users):
    from spendguard.app import approvals as flow
    configure(users)
    key, report, ids = archive(users[1])
    pending = flow.submit(users[1], flow.Submit(report_id=key))
    first = decision_for(users[2], pending)
    final = decision_for(users[3], first)
    return final, ids
