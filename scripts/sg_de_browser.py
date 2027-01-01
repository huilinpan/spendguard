"""D/E acceptance fixture. Run from repo root with --pg-bin and --browser (Chromium)."""
import argparse
from datetime import timedelta
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / name) for name in ("src", "tests", "scripts")]
from sg_cluster import isolated
from sg_inventory import new_run, save


def seed(db, tag):
    from payment_story import TODAY, story, configure, archive, decision_for
    from spendguard.app import approvals, payees, budgets, receivables as ar, http_models as schema, reconciliation as rc
    from spendguard.app.workspace import _verifier
    from test_sg58_payment_settlements import _import_bank
    from test_supplier_finance import put, bank, allocate
    from test_payees import proposal, B, decision

    users = story(db)
    admin, op, reviewer, other, cash, auditor = users
    accounts = {}
    for member in (admin, op, reviewer, cash, auditor):
        login, password, salt = secrets.token_hex(8), secrets.token_hex(16), secrets.token_hex(16)
        with db.transaction() as q:
            q("UPDATE sg_accounts SET login=?,salt=?,verifier=? WHERE id=?",
              (login, salt, _verifier(password, salt), member.actor))
        accounts[tag + member.role] = dict(login=login, password=password)
    if tag == "c":
        from test_sg61_cross_module_closing import _seed_canonical_june_story
        _seed_canonical_june_story(users)
        return users, accounts
    if tag == "a":
        from test_de_workbench import confirmed_monthly
        monthly = confirmed_monthly()
        with db.transaction() as q:
            q("INSERT INTO sg_obligations(owner,contract_no,version,body) VALUES (?,?,?,?)",
              (admin.owner, monthly.contract_no, monthly.version, monthly.model_dump_json()))
        configure(users, threshold="5000.00")
        key, report, _ = archive(op)
        item = approvals.submit(op, approvals.Submit(report_id=key))
        decision_for(other, decision_for(reviewer, item))
        change = payees.append(op, proposal(version=2, acc=B, contract_no="DEMO-C01"))
        payees.append(reviewer, decision(change), decision=True)
        put(users, "IN-57", "100.01", TODAY)
        put(users, "CN-57", "20.00", TODAY, credit_for="IN-57")
        bank(users)
        allocate(users, "70.00", day=TODAY)
        inv = report["sources"]["invoice"]["fields"]["invoice_no"]["normalized"]
        for value in ("33900.01", "33900.00"):
            put(users, inv, value, report_id=key, acceptance_ref="DEMO-G01")
    _import_bank(cash, "BANK-" + tag, "10000.00")
    budgets.mutate(op, schema.BudgetMutationInput(
        version=2, budget_id="BUD-IT", contract_no="CT-60", request_no="REQ-60-" + tag,
        amount="100.00", operator="op", reference="R-60"), action="reserve", as_of=TODAY)
    name = "合成客户-" + tag
    ids = []
    for v, amount in enumerate(("32000.00", "18000.00")):
        out = ar.record_sales_source(op, ar.SalesSourceRequest(
            version=v, sales_contract_no="SALE", invoice_no="AR-" + str(v), counterparty=name,
            billed_amount=amount, issued_on=TODAY, due_on=TODAY, reference="AR" + str(v)))
        ids.append(out["last_record"]["open_item_id"])
    bid = _import_bank(cash, "AR-PAY", "20000.00", name, direction="inflow")
    rc.allocate(cash, schema.AllocationRequest(
        version=rc.read_allocations(cash).version, reviewer="cash", reference="RC-59", decided_on=TODAY,
        legs=[dict(bank_entry_id=bid, open_item_id=ids[0], amount="20000.00")]))
    previous = None
    for v in range(2):
        promise = ar.record_promise(op, schema.PaymentPromiseRequest(
            version=2+v, counterparty=name, open_item_ids=ids, promised_amount="30000.00",
            expected_on=TODAY + timedelta(days=v+1), recorded_on=TODAY, owner_person="AR",
            reference="PROM-" + str(v), supersedes_promise_id=previous))
        previous = promise["last_record"]["promise_id"]
    return users, accounts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pg-bin", type=Path, required=True)
    parser.add_argument("--browser", type=Path, required=True)
    parser.add_argument("--accounting", action="store_true", help="Run the SG-62..69 accounting workflow")
    parser.add_argument("--planning", action="store_true", help="Run the SG-70..77 treasury and evidence workflow")
    parser.add_argument("--delivery", action="store_true", help="Run the SG-79..81 offline workflow")
    args = parser.parse_args()
    if sum((args.planning, args.accounting, args.delivery)) > 1:
        parser.error("Choose one workflow")
    folder = new_run("browser-j" if args.delivery else "browser-hi" if args.planning else "browser-fg" if args.accounting else "browser-de")
    print(folder.relative_to(ROOT).as_posix(), flush=True)
    with isolated(args.pg_bin) as env, patch.dict(os.environ, env, clear=True):
        from test_p2_assistant import _start_server
        from spendguard.app.workspace import Database
        from spendguard.app import team
        from sg_restore_coverage import enable_scope
        db = Database(env["SG_TEST_DATABASE_URL"], company_pages=0, guest_pages=0)
        try:
            if args.planning or args.delivery:
                from sg_hi_browser import seed as seed_planning
                a, one = seed_planning(db, "a")
                b, two = seed_planning(db, "b")
                if args.delivery:
                    with db.transaction() as q:
                        for group in (a, b):
                            q("INSERT INTO sg_drafts(owner,sid,revision,expires,body) VALUES (?,?,0,0,?)",
                              (group[0].owner, group[0].owner, "expired"))
                three = {}
            elif args.accounting:
                from sg_fg_browser import seed as seed_ledger
                a, one = seed_ledger(db, "a")
                b, two = seed_ledger(db, "b")
                three = {}
            else:
                a, one = seed(db, "a")
                b, two = seed(db, "b")
                _, three = seed(db, "c")
            server, thread, base = _start_server(db)
            try:
                # Test identities travel over private pipes only. No control endpoints on the app.
                results = []
                phases = ("opening", "posting", "closing", "b", "switch") if args.accounting else ("a", "b", "switch")
                if args.planning:
                    phases = ("funds", "qa", "policy", "b", "switch")
                for phase in phases:
                    print("browser", phase, flush=True)
                    with TemporaryDirectory(dir=folder, prefix="edge-", ignore_cleanup_errors=True) as profile, \
                            subprocess.Popen(["node", "scripts/sg_de_browser.cjs", str(args.browser), str(folder), profile],
                                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, encoding="utf8") as child:
                        def send(obj):
                            child.stdin.write(json.dumps(obj) + "\n")
                            child.stdin.flush()

                        send(dict(base=base, accounts={**one, **two, **three}, phase=phase, accounting=args.accounting, planning=args.planning, delivery=args.delivery))
                        for line in child.stdout:
                            action = line.strip()
                            if action == "restrict":
                                enable_scope(b, 0)
                            elif action == "revoke":
                                team.change(a[0], team.Change(actor=a[5].actor, role="auditor", version=1, active=False))
                            else:
                                raise RuntimeError("Unknown browser fixture action")
                            send(True)
                        if child.wait(timeout=15):
                            raise RuntimeError("Browser checks failed")
                        # Allow Chromium to release profile handles before TemporaryDirectory cleanup.
                        import time
                        time.sleep(1)
                    results.append(json.loads((folder / (phase + ".json")).read_text(encoding="utf8")))
                save(folder / "acceptance.json", dict(browser=results[0]["browser"], **{
                    key: [item for r in results for item in r[key]] for key in ("roles", "checks", "errors")}))
                with db.transaction() as q:
                    audit = {tag: [dict(operation=operation, role=role, status=status)
                                   for operation, role, status in q(
                                       "SELECT operation,role,status FROM sg_team_audit WHERE owner=? ORDER BY created",
                                       (group[0].owner,)).fetchall()]
                             for tag, group in (("a", a), ("b", b))}
                save(folder / "audit.json", audit)
            finally:
                server.should_exit = True
                thread.join(15)
        finally:
            db.close()


if __name__ == "__main__":
    main()
