"""Run only on a fresh loopback cluster created by this script. No external database input."""
from __future__ import annotations

import argparse
from dataclasses import replace
from datetime import timedelta
import hashlib
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests")]

import psycopg
from payment_story import TODAY, story, configure, archive, decision_for
from spendguard.app import approvals, budgets, ledger, team, history_check, reconciliation as rc
from spendguard.app.http_models import (
    AlertScanRequest,
    AllocationRequest,
    AllocationReverseRequest,
    OpeningBalanceRequest,
    BankEntryImportRequest,
    CloseWorkpaperRequest,
    CollabReviewRunRequest,
    CollabReviewTakeoverRequest,
    ExecutiveBriefingRequest,
    FxConvertRequest,
    FxRateRequest,
    InternalTransferRequest,
    OpenItemImportRequest,
    PolicyDocPublishRequest,
    TreasuryAccountRequest,
    TreasuryPlanCompareRequest,
    TreasuryPlanConfirmRequest,
    TreasuryPlanObligationInput,
)
from spendguard.app import (
    alerts,
    cashflow,
    cockpit,
    collab_review,
    executive_brief,
    expenses,
    fx,
    invoices,
    payables,
    policy_kb,
    supplier_risk,
    treasury,
    treasury_plan,
    workpaper,
)
from spendguard.ingest import sample

FINANCE_TABLES = ("sg_invoice_faces", "sg_expense_events", "sg_supplier_cases", "sg_allocations")
TREASURY_TABLES = (
    "sg_treasury_accounts",
    "sg_internal_transfers",
    "sg_fx_rates",
    "sg_fx_valuations",
    "sg_close_workpapers",
)
ASSISTANT_TABLES = (
    "sg_policy_docs",
    "sg_exec_briefings",
    "sg_alert_todos",
    "sg_treasury_plans",
    "sg_collab_reviews",
)
from spendguard.app.workspace import Database, WorkspaceError
from test_reconciliation_import import SAMPLE_BANK_CSV, SAMPLE_OPEN_CSV


def compare(expected, actual, step):
    if expected != actual:
        raise RuntimeError(f"核对未通过 {step}")


def business_rows(db, owner, finance, treasury_flag=False, assistant_flag=False, populated=False):
    """只返回计数和整表摘要，禁止在日志中打印档案、口令和会话。"""
    result = {}
    with db.transaction() as q:
        for table in ("sg_members", "sg_team_audit", "sg_ledgers", "sg_budgets", "sg_payees",
                      "sg_obligations", "sg_reports", "sg_drafts", "sg_open_items", "sg_bank_entries",
                      "sg_payment_rules", "sg_payment_events", "sg_payment_sources") + (
                          FINANCE_TABLES if finance else ()
                      ) + (TREASURY_TABLES if treasury_flag else ()) + (
                          ASSISTANT_TABLES if assistant_flag else ()
                      ) + (("sg_cashflow",) if populated else ()):
            field = "account" if table == "sg_reports" else "owner"
            rows = q(f"SELECT * FROM {table} WHERE {field}=?", (owner,)).fetchall()
            packed = json.dumps(sorted(rows), ensure_ascii=False).encode()
            result[table] = [len(rows), hashlib.sha256(packed).hexdigest()]
    return result


def snapshot(db, user, finance=False, treasury_flag=False, assistant_flag=False, populated=False):
    space = replace(user, db=db)
    ledger_data = ledger.view(ledger.read(space))
    history = ledger.view(ledger.read(space, version=1))
    book = budgets.read(space)
    queue = approvals.dashboard(space)
    check = history_check.check(space, TODAY)
    extra = {}
    if finance:
        statement = payables.statement(space, TODAY, TODAY, sample.SUPPLIER)
        extra.update(supplier_closing=[r["closing"] for r in statement["statements"]],
                     expenses=[c["status"] for c in expenses.dashboard(space)["claims"]],
                     risk_open=supplier_risk.profile(space, sample.SUPPLIER)["outstanding"])
    if treasury_flag:
        bal = treasury.get_balances_view(space, as_of=TODAY)
        conv = fx.list_conversions(space)
        ov = cockpit.get_cockpit_overview(space, as_of=TODAY)
        wp = workpaper.get_workpapers(space, period=TODAY.strftime("%Y-%m"))
        extra.update(
            treasury_paired_net=bal["cny_paired_transfer_net"],
            treasury_accounts_count=len(bal["accounts"]),
            fx_converted=[c["converted_cny"]["amount"] for c in conv["conversions"]],
            cockpit_checks_ok=all(c["matched"] for c in ov["reconciliation_checks"]),
            workpaper_versions=[v["version"] for v in wp["versions"]],
        )
    if populated:
        items = rc.read_open_items(space)
        ar = next(item for item in items.items if item.source_ref == "INV-AR-01")
        balances = rc.read_allocations(space).item_remaining_map(items)
        extra.update(ar_remaining=format(balances[ar.item_id], ".2f"),
                     usd_balance=bal["totals_by_currency"]["USD"])
    if assistant_flag:
        extra.update(
            policy_docs=len(policy_kb.list_policy_docs(space)["documents"]),
            briefings=len(executive_brief.list_briefings(space)["drafts"]),
            alerts_total=alerts.list_alerts(space)["total"],
            plan_confirmations=len(treasury_plan.list_confirmations(space)["confirmations"]),
            collab_taken_over=[r["human_taken_over"] for r in collab_review.list_reviews(space)["reviews"]],
        )
    return {
        **extra,
        "tables": business_rows(db, space.owner, finance, treasury_flag, assistant_flag, populated),
        "ledger_version": ledger_data["version"], "in_flight": ledger_data["in_flight"],
        "paid": ledger_data["paid"], "old_ledger_in_flight": history["in_flight"],
        "budget_available": {k: str(book.balance(k).available_amount.amount) for k in ("ALL", "BUD-IT")},
        "budget_reserved": {k: str(book.balance(k).reserved_amount.amount) for k in ("ALL", "BUD-IT")},
        "approval": [r["status"] for r in queue["requests"]],
        "actions": [e["action"] for r in queue["requests"] for e in r["events"]],
        "audit_count": len(team.recent(space)["events"]), "review_rows": check["review_rows"],
        "before_day_version": history_check.check(space, TODAY-timedelta(days=1))["ledger_version"],
    }


def imported(space):
    bank = BankEntryImportRequest(batch_id="restore-bank", csv_text=SAMPLE_BANK_CSV)
    items = OpenItemImportRequest(batch_id="restore-items", csv_text=SAMPLE_OPEN_CSV)
    for fn, body in [(rc.import_bank_entries, bank), (rc.import_open_items, items)]:
        compare(2, fn(space, body, preview=True)["would_import"], "preview")
        compare(2, fn(space, body)["version"], "import")
        compare(2, fn(space, body)["summary"]["duplicate_count"], "duplicate")
        bad = body.model_copy(update={"csv_text":body.csv_text + "\nbroken"})
        try:
            fn(space, bad)
        except WorkspaceError:
            pass
        else:
            raise RuntimeError("错误批次不应落账")
        compare(2, fn(space, body, preview=True)["version"], "invalid batch")


def finance_story(users, settle, coverage=False):
    op, approver, cash = users[1], users[2], users[4]
    for no, purpose, total, credit_for in [("INV","purchase","100.01",None),
                                          ("RED","purchase","20.00","INV"),
                                          ("FEE","expense","9.99",None)]:
        invoices.record(op, invoices.Invoice(invoice_no=no, supplier=sample.SUPPLIER, net=total,
            tax="0", total=total, purpose=purpose, issued_on=TODAY, original_ref=no, credit_for=credit_for,
            contract_no="DEMO-C01" if purpose == "purchase" else None, acceptance_ref="GR", due_on=TODAY))
    expenses.submit(op, expenses.Claim(claim_no="TR1", department="RD", kind="expense", purpose="合成办公",
        lines=[dict(category="办公", invoice_no="FEE", amount="9.99", spent_on=TODAY)]))
    if coverage:
        import sg_restore_coverage as extra
        extra.enable_scope(users,0)
    if settle:
        decision = expenses.Action(claim_no="TR1", version=1, action="approve")
        if coverage:
            batch = expenses.Batch(scope_version=1,idempotency_key="drill",decisions=[decision])
            compare(False,expenses.decide_batch(approver,batch)["duplicate"],"batch commit")
            compare(True,expenses.decide_batch(approver,batch)["duplicate"],"batch retry")
        else:
            expenses.act(approver, decision)
        expenses.act(cash, expenses.Action(claim_no="TR1", version=2, action="register"))
    supplier_risk.dispute(op, supplier_risk.Dispute(supplier=sample.SUPPLIER, contract_no="DEMO-C01",
                                                    reference="CASE", reason="合成交货争议"))


def treasury_story(users, variant: int):
    cash = users[4]
    ver = 0
    for label, bank, mask, cur, kind, ref in [
        ("工行基本户", "中国工商银行合成支行", "6222****0001", "CNY", "basic", "ACCT-DRILL-1"),
        ("招行一般户", "招商银行合成支行", "6225****0002", "CNY", "general", "ACCT-DRILL-2"),
        ("中行USD户", "中国银行合成外币部", "4563****8801", "USD", "fx", "ACCT-DRILL-3"),
    ]:
        res = treasury.register_account(cash, TreasuryAccountRequest(
            version=ver, account_label=label, bank_name=bank, masked_no=mask,
            currency=cur, account_kind=kind, operator="cashier", reference=ref,
        ))
        ver = res["version"]
    amt = "10000.00" if variant == 0 else "12000.00"
    tr_csv = "\n".join([
        "账户,银行流水号,方向,交易日,金额,对方户名,附言",
        f"工行基本户,DRILL-OUT-{variant},支出,{TODAY.isoformat()},{amt},本公司招行一般户,内部调拨转出",
        f"招行一般户,DRILL-IN-{variant},收入,{TODAY.isoformat()},{amt},本公司工行基本户,内部调拨转入",
    ])
    rc.import_bank_entries(cash, BankEntryImportRequest(batch_id=f"drill-tr-{variant}", csv_text=tr_csv))
    by_tx = {e["bank_txn_id"]: e["entry_id"] for e in rc.get_bank_entries_view(cash)["entries"]}
    treasury.record_transfer(cash, InternalTransferRequest(
        version=0,
        from_account_label="工行基本户", to_account_label="招行一般户",
        outflow_bank_entry_id=by_tx[f"DRILL-OUT-{variant}"],
        inflow_bank_entry_id=by_tx[f"DRILL-IN-{variant}"],
        transfer_date=TODAY, operator="cashier", reference=f"REF-TR-{variant}",
    ))
    rate = "7.200000" if variant == 0 else "7.250000"
    fx.record_rate(cash, FxRateRequest(
        version=0, base_currency="USD", rate=rate, rate_date=TODAY,
        source="SYNTH-CFETS", source_version=f"v{variant+1}",
        operator="cashier", reference=f"REF-FX-{variant}",
    ))
    fx.convert_and_confirm(cash, FxConvertRequest(
        version=0, source_ref=f"USD-INV-{variant}", amount="100.00", currency="USD",
        as_of=TODAY, persist=True, operator="cashier", reference=f"REF-CONV-{variant}",
    ))
    workpaper.generate_workpaper(cash, CloseWorkpaperRequest(
        period=TODAY.strftime("%Y-%m"), as_of=TODAY,
        operator="cashier", reference=f"WP-DRILL-{variant}", note="合成恢复演练底稿",
    ))


def assistant_story(users, variant: int):
    admin, op, app1 = users[0], users[1], users[2]
    policy_kb.publish_policy_doc(admin, PolicyDocPublishRequest(
        version=0, doc_id=f"POL-DRILL-{variant}", title="合成审批制度", doc_version="v1.0",
        effective_from=TODAY, source_text="[[PAGE 1]]\n1.1 付款审批起点为 5000.00 元。",
        operator="admin", reference=f"POL-REF-{variant}",
    ))
    executive_brief.save_briefing_draft(op, ExecutiveBriefingRequest(
        period=TODAY.strftime("%Y-%m"), as_of=TODAY, title=f"恢复演练简报 {variant}",
        author="op", reference=f"BRF-DRILL-{variant}",
    ))
    alerts.scan_alerts(op, AlertScanRequest(
        as_of=TODAY, min_cash_threshold="50000.00", operator="op", reference=f"AL-DRILL-{variant}",
    ))
    sc = TreasuryPlanCompareRequest(
        as_of=TODAY, horizon_end=TODAY + timedelta(days=2),
        account_opening_balances={"工行基本户": "20000.00", "招行一般户": "60000.00"},
        min_account_buffer="5000.00",
        obligations=[TreasuryPlanObligationInput(
            obligation_id="OB-P", label="工资", account_label="工行基本户",
            category="payroll", amount="30000.00", original_due_on=TODAY + timedelta(days=1),
            negotiable=False,
        )],
    )
    treasury_plan.confirm_plan(app1, TreasuryPlanConfirmRequest(
        version=0, plan_id="PLAN-TRANSFER-ONLY", scenario=sc,
        reviewer="app1", reference=f"TP-DRILL-{variant}",
    ))
    cr = collab_review.start_review(op, CollabReviewRunRequest(
        case_ref=f"CR-DRILL-{variant}", as_of=TODAY, rule_disposition="pass", requested_amount="6000.00",
    ))
    collab_review.human_takeover(app1, CollabReviewTakeoverRequest(
        review_id=cr["review"]["review_id"], version=1, final_disposition="hold_manual",
        reviewer="app1", reference=f"TK-DRILL-{variant}", note="合成演练人工接管",
    ))


def populated_story(cash, variant):
    """Exercise both a live partial allocation and a reversed one on the two synthetic tenants."""
    bank = next(e for e in rc.read_bank_entries(cash).entries if e.bank_txn_id == "TXN-20260402-01")
    ar = next(item for item in rc.read_open_items(cash).items if item.source_ref == "INV-AR-01")
    rc.allocate(cash, AllocationRequest(version=0, reviewer="cash", reference="DR-ALLOC",
        decided_on=max(TODAY, bank.booked_on),
        legs=[dict(bank_entry_id=bank.entry_id, open_item_id=ar.item_id, amount="10.01")]))
    if variant:
        leg = rc.read_allocations(cash).allocations[0]
        rc.reverse_allocation(cash, AllocationReverseRequest(version=1, reviewer="cash", reference="DR-REV",
            allocation_id=leg.allocation_id, decided_on=leg.decided_on, evidence_note="合成演练冲销"))
    cashflow.set_opening_balance(cash, OpeningBalanceRequest(version=0, account_label="中行USD户",
        as_of=TODAY, currency="USD", balance_amount=("100.01", "200.02")[variant],
        operator="cash", reference="DR-USD"))


def drill(pg, directory, finance=False, treasury_flag=False, assistant_flag=False, populated=False, coverage=False):
    if coverage and not populated:
        raise ValueError("--coverage requires --populated")
    if coverage:
        import sg_restore_coverage as extra
    identities = []
    times = {}
    def timed(label, fn):
        start = time.monotonic_ns()
        result = fn()
        times[label] = (time.monotonic_ns()-start)//1_000_000
        return result
    if populated and not (finance and treasury_flag and assistant_flag):
        raise ValueError("--populated requires --finance --treasury --assistant")
    env = {k:v for k,v in os.environ.items() if not k.upper().startswith("PG")}
    def call(name, *args):
        exe = name+".exe" if os.name == "nt" else name
        return subprocess.run([str(pg/exe), *args], cwd=directory, env=env, check=True,
                              stdout=subprocess.DEVNULL)

    env["PGPASSWORD"] = secrets.token_urlsafe(32)
    pw = directory/"init.tmp"
    pw.write_text(env["PGPASSWORD"]+"\n", encoding="ascii")
    call("initdb", "-D", "db", "-U", "sg_local", "--no-locale", "-E", "UTF8",
         "--auth=scram-sha-256", "--pwfile=init.tmp", "--no-sync")
    pw.unlink()
    with socket.socket() as s:
        s.bind(("127.0.0.1",0))
        port = s.getsockname()[1]
    call("pg_ctl", "-D", "db", "-l", "server.log", "-o", f"-h 127.0.0.1 -p {port}", "-w", "start")
    try:
        env.update(PGHOST="127.0.0.1", PGPORT=str(port), PGUSER="sg_local")
        def dsn(name):
            return psycopg.conninfo.make_conninfo(host="127.0.0.1", port=port, user="sg_local",
                        password=env["PGPASSWORD"], dbname=name)

        for name in ("source", "recovered", "rollback"):
            call("createdb", name)
        source = timed("init_ms", lambda: Database(dsn("source")))
        if coverage:
            catalog = extra.schema_state(source)
        groups = [story(source), story(source)]
        for users in groups:
            imported(users[4])
            with source.transaction() as q:
                team.log(q, users[4], "import_drill", 200, version=2)
        # Pre-approval schema/data, captured before any approval rule exists.
        excludes = (["--exclude-table="+t for t in FINANCE_TABLES[:3]] if finance else []) + (
            ["--exclude-table="+t for t in TREASURY_TABLES] if treasury_flag else []
        ) + (["--exclude-table="+t for t in ASSISTANT_TABLES] if assistant_flag else [])
        call("pg_dump", "-Fc", "-f", "previous.dump", "--exclude-table=sg_payment_*", *excludes, "source")
        for i, users in enumerate(groups):
            configure(users)
            key, _, _ = archive(users[1], "6000.00" if i == 0 else "5900.00")
            pending = approvals.submit(users[1], approvals.Submit(report_id=key))
            if i == 0:
                first = decision_for(users[2], pending)
                decision_for(users[3], first)
                ledger.reserve(users[4], key)
            if finance:
                finance_story(users, i == 0, coverage)
            if populated:
                populated_story(users[4], i)
            if treasury_flag:
                treasury_story(users, i)
            if assistant_flag:
                assistant_story(users, i)
            if coverage:
                identities.append(extra.histories(users, i))
                extra.enable_scope(users,1)
            with source.transaction() as q:
                team.log(q, users[1], "submit_payment", 200, key, 1)
        def snapshots(db):
            return [snapshot(db, group[0] if coverage else group[5], finance, treasury_flag, assistant_flag, populated)
                    for group in groups]
        expected = snapshots(source)
        if populated:
            compare(["49989.99", "50000.00"], [s["ar_remaining"] for s in expected], "partial and reversed AR")
            compare(["100.01", "200.02"], [s["usd_balance"] for s in expected], "native currency opening")
            for s in expected:
                compare(28, len(s["tables"]), "populated table count")
                compare([], [t for t, (count, _) in s["tables"].items() if not count], "empty tables")
        if finance:
            compare([["80.01"],["80.01"]], [s["supplier_closing"] for s in expected], "net payables")
            compare([["registered"],["pending"]], [s["expenses"] for s in expected], "expenses")
            compare([1,1], [s["risk_open"] for s in expected], "risk")
        if treasury_flag:
            compare(["0.00", "0.00"], [s["treasury_paired_net"] for s in expected], "paired transfer net zero")
            compare([["720.00"], ["725.00"]], [s["fx_converted"] for s in expected], "fx conversions isolated")
            compare([True, True], [s["cockpit_checks_ok"] for s in expected], "cockpit checks")
            compare([[1, 2], [1, 2]] if coverage else [[1], [1]], [s["workpaper_versions"] for s in expected], "workpaper versions")
        if assistant_flag:
            compare([1, 1], [s["policy_docs"] for s in expected], "policy docs")
            compare([1, 1], [s["briefings"] for s in expected], "briefings")
            compare([1, 1], [s["plan_confirmations"] for s in expected], "plan confirmations")
            compare([[True], [True]], [s["collab_taken_over"] for s in expected], "collab takeover")
        compare(["registered"], expected[0]["approval"], "registered")
        compare(["pending"], expected[1]["approval"], "pending")
        compare(["36000.00","30000.00"], [x["in_flight"] for x in expected], "balances")
        compare(["30000.00"]*2, [x["old_ledger_in_flight"] for x in expected], "old ledger")
        timed("dump_ms", lambda:call("pg_dump", "-Fc", "-f", "current.dump", "source"))
        def restore(name, file):
            call("pg_restore", "--exit-on-error", "--single-transaction", "--no-owner", "-d", name, file)
        timed("restore_ms", lambda:restore("recovered", "current.dump"))
        if coverage:
            with psycopg.connect(dsn("recovered")) as conn:
                compare(catalog, extra.schema_state(extra.BeforeMigrations(conn)), "raw catalog")
        restored = timed("reopen_ms", lambda: Database(dsn("recovered")))
        checks = {}
        if coverage:
            checks["coverage"] = extra.validate(source, restored, groups, identities,
                                               expected[0]["tables"], catalog)
        actual = snapshots(restored)
        compare(expected, actual, "two workspaces and all business tables")
        timed("old_restore_ms", lambda:restore("rollback", "previous.dump"))
        with psycopg.connect(dsn("rollback"), autocommit=True) as conn:
            def rows():
                return conn.execute("SELECT owner,version,body FROM sg_ledgers ORDER BY owner,version").fetchall()
            old = rows()
            start = time.monotonic_ns()
            compare(2, len(old), "pre-upgrade ledger count")
            try:
                with conn.transaction():
                    approvals.migrate(conn.execute)
                    if finance:
                        for sql in (invoices.DDL, expenses.DDL, supplier_risk.DDL):
                            conn.execute(sql)
                    if treasury_flag:
                        for sql in treasury.DDL + fx.DDL + workpaper.DDL:
                            conn.execute(sql)
                    if assistant_flag:
                        for sql in policy_kb.DDL + executive_brief.DDL + alerts.DDL + treasury_plan.DDL + collab_review.DDL:
                            conn.execute(sql)
                    conn.execute("SELECT 1 FROM sg_payment_rules")
                    raise InterruptedError("injected upgrade interruption")
            except InterruptedError:
                pass
            compare(None, conn.execute("SELECT to_regclass('sg_payment_rules')").fetchone()[0], "DDL rollback")
            if finance:
                for table in FINANCE_TABLES[:3]:
                    compare(None, conn.execute("SELECT to_regclass(%s)", (table,)).fetchone()[0], table)
            if treasury_flag:
                for table in TREASURY_TABLES:
                    compare(None, conn.execute("SELECT to_regclass(%s)", (table,)).fetchone()[0], table)
            if assistant_flag:
                for table in ASSISTANT_TABLES:
                    compare(None, conn.execute("SELECT to_regclass(%s)", (table,)).fetchone()[0], table)
            compare(old, rows(), "old ledger after DDL rollback")
        times["rollback_ms"] = (time.monotonic_ns()-start)//1_000_000
        previous = timed("upgrade_ms", lambda: Database(dsn("rollback")))
        if coverage:
            compare(catalog, extra.schema_state(previous), "upgraded catalog")
            baseline = extra.content(previous, catalog["tables"])
            previous.close()
            previous = timed("repeat_upgrade_ms", lambda: Database(dsn("rollback")))
            compare(catalog, extra.schema_state(previous), "repeated upgrade catalog")
            compare(baseline, extra.content(previous, catalog["tables"]), "repeated upgrade rows")
        for users in groups:
            before = snapshot(previous, users[5])
            compare("30000.00", before["in_flight"], "old snapshot")
            compare([], before["actions"], "old snapshot has no approval chain")
        compare(expected, snapshots(restored), "restored database untouched by downgrade drill")
        for snap in actual:
            snap["tables"] = {k: v[0] for k, v in snap["tables"].items()}
        return dict(synthetic=True, postgres="loopback", timings=times, companies=actual,
                    **checks, different_tables=0, migration_rollback=True, pre_upgrade_reads=2,
                    replay_duplicates_skipped=True, malformed_batch_rejected=True)
    finally:
        call("pg_ctl", "-D", "db", "-m", "fast", "-w", "stop")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="仅在新建本机临时实例演练，不接受真实数据库连接串")
    parser.add_argument("--pg-bin", required=True, type=Path)
    parser.add_argument("--finance", action="store_true", help="追加 SG-29 至 SG-32 合成业务")
    parser.add_argument("--treasury", action="store_true", help="追加 SG-33 至 SG-36 多账户、汇率快照与月结底稿合成业务")
    parser.add_argument("--assistant", action="store_true", help="追加 SG-37 至 SG-41 受控财务助手合成业务")
    parser.add_argument("--populated", action="store_true", help="在扩展演练中追加核销、冲销与外币期初，核验 28 张非空表")
    parser.add_argument("--coverage", action="store_true", help="逐表核对目录、重登与临时状态失效，需 --populated")
    args = parser.parse_args()
    for key in list(os.environ):
        if key.upper().startswith("PG") or key.endswith(("DATABASE_URL","API_KEY")):
            os.environ.pop(key)
    work = ROOT/"build"/"restore-drill"
    work.mkdir(exist_ok=True, parents=True)
    with TemporaryDirectory(dir=work) as tmp:
        result = drill(args.pg_bin.resolve(), Path(tmp), args.finance, args.treasury, args.assistant, args.populated, args.coverage)
    print(json.dumps(result, indent=2, ensure_ascii=False))
