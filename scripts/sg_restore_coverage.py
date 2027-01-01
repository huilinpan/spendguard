"""Additional SG-45 checks. Only invoked inside the disposable SG-28 drill."""
from datetime import timedelta
from decimal import Decimal
from hashlib import sha256
import json
import secrets
from contextlib import contextmanager
import time

from payment_story import TODAY
from spendguard.app import accounting, assistant_v53, budgets, cross_close, gl_reporting, http_models as schema, jobs, receivables as ar, reconciliation as rc, scheduling, settlements, team, treasury_v52, workpaper
from spendguard.app.workspace import WorkspaceError
from spendguard.ingest import sample

DURABLE = ("sg_accounts", "sg_usage", "sg_receivables", "sg_recon_decisions", "sg_policies",
           "sg_org_scopes", "sg_expense_scope", "sg_expense_batches", "sg_intake_batches",
           "sg_payment_settlements", "sg_close_discrepancies",
           "sg_gl_ledgers", "sg_gl_openings", "sg_gl_vouchers",
           "sg_gl_mappings", "sg_gl_period_locks",
           "sg_budget_revisions", "sg_fx_exposures", "sg_rolling_forecasts",
           "sg_qa_workpapers")
TRANSIENT = ("sg_logins", "sg_team_invites", "sg_ocr_jobs")  # immediately quarantined
TTL_RETAINED = ("sg_drafts",)  # included in base_tables


def _check_disposition(db, before, report, step):
    snapshot = content(db, (*TRANSIENT, *TTL_RETAINED))
    for name, pair in snapshot.items():
        expected = pair[0] == 0 if name in TRANSIENT else pair == before[name]
        require(expected, f"{step} disposition {name}")
        report[name][step] = pair[0]


def require(condition, label):
    if not condition:
        raise RuntimeError("SG45 " + label)


class BeforeMigrations:
    """Read pg_restore output without triggering CREATE IF NOT EXISTS first."""
    def __init__(self, conn):
        self.conn = conn

    @contextmanager
    def transaction(self):
        with self.conn.transaction():
            yield self.conn.execute


def schema_state(db):
    with db.transaction() as q:
        tables = q("SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY 1").fetchall()
        columns = q("SELECT table_name,column_name,data_type,is_nullable,column_default "
                    "FROM information_schema.columns WHERE table_schema='public' ORDER BY 1,2").fetchall()
        indexes = q("SELECT tablename,indexname,indexdef FROM pg_indexes "
                    "WHERE schemaname='public' ORDER BY 1,2").fetchall()
        constraints = q("SELECT c.relname,k.conname,pg_get_constraintdef(k.oid) "
                        "FROM pg_constraint k JOIN pg_class c ON c.oid=k.conrelid "
                        "WHERE c.relnamespace='public'::regnamespace ORDER BY 1,2").fetchall()
    return dict(tables=[r[0] for r in tables], columns=columns, indexes=indexes, constraints=constraints)


def content(db, tables):
    # Only constant, classified names are passed here. No identity digests leave the drill.
    with db.transaction() as q:
        result = {}
        for table in tables:
            rows = q(f"SELECT * FROM {table}").fetchall()
            result[table] = (len(rows), sha256(json.dumps(sorted(rows)).encode()).hexdigest())
        return result


def enable_scope(users, version):
    from spendguard.app import scopes
    admin = users[0]
    members = team.members(admin)["members"]
    grants = [dict(actor=m["actor"], member_version=m["version"], enterprise=m["actor"] != users[5].actor,
                   departments=["RD"] if m["actor"] == users[5].actor else []) for m in members]
    body = scopes.Proposal(version=version,departments=["RD","SALES"],grants=grants)
    token = scopes.preview(admin,body)["preview"]
    scopes.activate(admin,scopes.Activation(proposal=body,preview=token))


def expired_fixture(db, owner):
    # Only the disposable recovered database. Production exposes a count-only preview.
    key = secrets.token_hex(16)
    now = int(time.time())
    with db.transaction() as q:
        q("INSERT INTO sg_drafts VALUES (?,?,0,?,?)",(owner,key,now-1,"{}"))
        q("INSERT INTO sg_ocr_jobs(id,owner,fingerprint,filename,kind,state,created,expires) "
          "VALUES (?,?,?,'sample','invoice','queued',?,?)",(key,owner,key,now-2,now-1))
        preview = jobs._expired(q,owner,now)
        require(preview == {"sg_drafts":1,"sg_ocr_jobs":1}, "retention preview")
        for table, count in preview.items():
            removed = q(f"DELETE FROM {table} WHERE owner=? AND expires<=?", (owner,now)).rowcount
            require(removed == count, "expired rows")
        require(not any(jobs._expired(q,owner,now).values()), "repeat cleanup")


def intake_case(user, replay):
    from spendguard.app import intake
    texts = [
        "采购合同 合同编号：HT-A01 合同总金额：600.01",
        "采购订单 订单编号：PO-A01 合同编号：HT-A01 订单总额：600.01",
        "收货验收单 订单编号：PO-A01 实收数量：1 验收合格",
        "增值税专用发票 发票号码：INV-A01 订单编号：PO-A01 价税合计：600.01",
        "付款申请单 申请单号：REQ-A01 发票号码：INV-A01 本次申请金额：600.01",
    ]
    body = intake.Source(batch_key="RECOVERY", pages=[dict(page_no=i, text=t) for i,t in enumerate(texts,1)])
    result = intake.preview(user, body)
    group = result["groups"][0]
    chosen = intake.Review(source=body, preview=result["preview"], group_id=group["group_id"],
                           selection=group["pages_by_type"], verified=True, note="合成来源页已核对")
    staged = intake.stage(user, chosen)
    require(staged["duplicate"] == replay, "intake replay")
    sid = staged["documents"]["contract"]["session_id"]
    require(intake.source_page(user, sid, 1)["text"] == texts[0], "restored page")


def histories(users, i):
    admin, op, reviewer, _, cash, audit = users
    item = next(x for x in rc.read_open_items(cash).items if x.source_ref == "INV-AR-01")
    before = rc.read_allocations(cash).item_remaining_map(rc.read_open_items(cash))
    ar.record_promise(op, schema.PaymentPromiseRequest(version=0, counterparty=item.counterparty,
        open_item_ids=[item.item_id], promised_amount=("21.01", "22.02")[i], expected_on=TODAY + timedelta(days=5),
        owner_person="op", reference="PROMISE"))
    ar.record_dispute(op, schema.DisputeTicketRequest(version=1, open_item_id=item.item_id,
        disputed_amount="1.01", reason="合成数量争议", evidence_ref="SYN", owner_person="op",
        deadline_on=TODAY + timedelta(days=3), reference="DISPUTE"))
    ar.create_local_draft(op, schema.CollectionDraftRequest(version=2, counterparty=item.counterparty,
                                                           author="op", as_of=TODAY))
    require(before == rc.read_allocations(cash).item_remaining_map(rc.read_open_items(cash)), "AR mutated")
    for version, action in enumerate(("reject", "confirm")):
        party = f"合成对账方{version}"
        amount = ("7.01", "8.02")[version]
        ref = f"SG45-{version}"
        rc.import_open_items(op, schema.OpenItemImportRequest(batch_id=ref, items=[schema.OpenItemInput(
            counterparty=party, direction="payable", source_type="payment_request", source_ref=ref,
            original_amount=amount, issued_on=TODAY, due_on=TODAY)]))
        rc.import_bank_entries(cash, schema.BankEntryImportRequest(batch_id=ref, entries=[schema.BankEntryInput(
            account_label="工行基本户", bank_txn_id=ref, direction="outflow", booked_on=TODAY,
            amount=amount, counterparty=party)]))
        candidate = next(c for c in rc.list_candidates(cash)["candidates"]
                         if any(b["bank_txn_id"] == ref for b in c["bank_summaries"]))
        rc.decide_candidate(reviewer, schema.CandidateDecisionRequest(version=version, action=action,
            reviewer="review", reference=ref, candidate_id=candidate["candidate_id"], note="合成对照"))
    proposal = schema.PolicyCandidateRequest(version=0, proposed_policy_version=f"POL-v2.0-{i}",
        split_threshold_cny="1500.00", split_window_days=45, require_independent_review=True,
        feedback_items=[schema.FeedbackItemInput(case_id="D45", category="true_policy_defect",
            current_rule="split_payment", summary="跨月拆单")], regression_passed=True, holdout_passed=True,
        rationale="合成回退对照")
    result = scheduling.propose_policy_candidate(op, proposal)
    scheduling.signoff_policy_candidate(reviewer, schema.PolicySignoffRequest(version=1,
        candidate_id=result["last_record"]["candidate_id"], action="publish", reviewer="CRO", reference="SIGN"))
    scheduling.propose_policy_candidate(op, proposal.model_copy(update={
        "version": 3, "proposed_policy_version": f"POL-v3.0-{i}"}))
    workpaper.generate_workpaper(cash, schema.CloseWorkpaperRequest(
        period=TODAY.strftime("%Y-%m"), as_of=TODAY, operator="cashier",
        reference=f"WP-SECOND-{i}", note="应收跟进与新增对账之后"))
    # SG-58 结算分配与 SG-61 跨模块关账准备持久化核验
    set_amt = ("10.00", "20.00")[i]
    set_ref = f"SG58-DRILL-{i}"
    set_bank = rc.import_bank_entries(cash, schema.BankEntryImportRequest(batch_id=set_ref, entries=[
        schema.BankEntryInput(account_label="工行基本户", bank_txn_id=set_ref, direction="outflow",
                              booked_on=TODAY, amount=set_amt, counterparty=sample.SUPPLIER)]))
    set_entry_id = next(e["entry_id"] for e in set_bank["entries"] if e["bank_txn_id"] == set_ref)
    settlements.settle(cash, settlements.SettlementCreateRequest(
        version=0,
        legs=(dict(contract_no="DEMO-C01", request_no="OLD", bank_entry_id=set_entry_id, amount=set_amt),),
        settled_on=TODAY, reference=set_ref))
    cross_close.prepare_close(cash, cross_close.CloseStageRequest(
        version=0, period=TODAY.strftime("%Y-%m"), as_of=TODAY, workpaper_version=2,
        reference=f"SG61-PREP-{i}", note="跨模块月结关账准备演练"))
    # F 批（SG-62..65）独立合成账套、双人确认期初与人工过账持久化核验
    import calendar as pycal
    gl_period = TODAY.strftime("%Y-%m")
    gl_start = TODAY.replace(day=1)
    gl_end = TODAY.replace(day=pycal.monthrange(TODAY.year, TODAY.month)[1])
    accounting.create_ledger(admin, accounting.LedgerCreateRequest(
        ledger_id="SYN-DRILL", name=f"恢复演练合成账套{i}", reference=f"GL-CRT-{i}"))
    accounting.toggle_ledger(admin, accounting.LedgerToggleRequest(
        ledger_id="SYN-DRILL", version=1, enabled=True, reference=f"GL-EN-{i}"))
    accounting.upsert_account(admin, accounting.AccountUpsertRequest(
        ledger_id="SYN-DRILL", version=2, code="1002", name="银行存款", category="asset",
        normal_side="debit", reference=f"GL-A1-{i}"))
    accounting.upsert_account(admin, accounting.AccountUpsertRequest(
        ledger_id="SYN-DRILL", version=3, code="4001", name="实收资本", category="equity",
        normal_side="credit", reference=f"GL-A2-{i}"))
    accounting.add_period(admin, accounting.PeriodAddRequest(
        ledger_id="SYN-DRILL", version=4, period=gl_period, start_date=gl_start,
        end_date=gl_end, reference=f"GL-P1-{i}"))
    accounting.set_grant(admin, accounting.AccountingGrantRequest(
        ledger_id="SYN-DRILL", version=5, actor=op.actor,
        capabilities=("prepare_voucher", "confirm_opening"), reference=f"GL-G1-{i}"))
    accounting.set_grant(admin, accounting.AccountingGrantRequest(
        ledger_id="SYN-DRILL", version=6, actor=reviewer.actor,
        capabilities=("review_voucher", "confirm_opening"), reference=f"GL-G2-{i}"))
    accounting.set_grant(admin, accounting.AccountingGrantRequest(
        ledger_id="SYN-DRILL", version=7, actor=cash.actor,
        capabilities=("post_voucher",), reference=f"GL-G3-{i}"))
    open_amt = ("1000.00", "2000.00")[i]
    sub_ob = accounting.submit_opening(op, accounting.OpeningSubmitRequest(
        ledger_id="SYN-DRILL", opening_version=0, period=gl_period, as_of=TODAY,
        batch_id=f"GL-OB-{i}", reference=f"GL-OBS-{i}",
        lines=(dict(account_code="1002", side="debit", amount=open_amt),
               dict(account_code="4001", side="credit", amount=open_amt))))
    accounting.confirm_opening(reviewer, accounting.OpeningConfirmRequest(
        ledger_id="SYN-DRILL", opening_version=1, opening_id=sub_ob["event"]["opening_id"],
        expected_digest=sub_ob["event"]["digest"], reference=f"GL-OBC-{i}"))
    v_amt = ("100.00", "200.00")[i]
    v_draft = accounting.create_draft(op, accounting.VoucherDraftRequest(
        ledger_id="SYN-DRILL", voucher_version=0, coa_version=8, period=gl_period,
        voucher_date=TODAY, source_event_key=f"GL-SRC-{i}", source_version="v1",
        reference=f"GL-VD-{i}",
        lines=(dict(line_no=1, account_code="1002", debit=v_amt, summary="演练借"),
               dict(line_no=2, account_code="4001", credit=v_amt, summary="演练贷"))))
    v_id = v_draft["voucher"]["voucher_id"]
    accounting.review_voucher(reviewer, accounting.VoucherReviewRequest(
        ledger_id="SYN-DRILL", voucher_version=1, voucher_id=v_id, action="approve", reference=f"GL-VR-{i}"))
    accounting.post_voucher(cash, accounting.VoucherPostRequest(
        ledger_id="SYN-DRILL", voucher_version=2, voucher_id=v_id, reference=f"GL-VP-{i}"))
    # G 批（SG-66..69）版本化来源映射分类与管理报表归档持久化核验
    gl_reporting.save_mapping_rules(admin, gl_reporting.SaveMappingRulesRequest(
        ledger_id="SYN-DRILL", mapping_version=0, reference=f"GL-MAP-{i}",
        rules=(dict(source_kind="refund", stage_group="refund", debit_account="1002", credit_account="4001", summary_template="演练 {ref}"),),
        classifications=(
            dict(account_code="1002", statement_section="current_asset", cashflow_category="cash", line_label="银行存款"),
            dict(account_code="4001", statement_section="equity", cashflow_category="financing", line_label="实收资本"),
        )))
    gl_reporting.archive_management_statements(reviewer, gl_reporting.StatementArchiveRequest(
        ledger_id="SYN-DRILL", lock_book_version=0, period=gl_period, as_of=TODAY, reference=f"GL-STMT-{i}"))
    # H 批（SG-70..72）滚动预算待审提案（不改动已生效额度）、外币敞口原值与 13 周冻结预测持久化核验
    b_ver = budgets.read(op).version
    treasury_v52.propose_budget_revision(op, treasury_v52.BudgetRevisionProposeRequest(
        revision_version=0, expected_budget_version=b_ver, proposal_id=f"REV-DRILL-{i}",
        kind="monthly_rolling", effective_on=TODAY, target_budget_id="BUD-IT",
        new_limit=("55000.00", "56000.00")[i], reference=f"BR-REF-{i}", reason="演练待审批滚动修订"))
    treasury_v52.recognize_fx_exposure(cash, treasury_v52.FxExposureRecognizeRequest(
        version=0, exposure_id=f"FXE-DRILL-{i}", direction="receivable",
        source_ref=f"USD-SO-{i}", counterparty="合成海外客户", currency="USD",
        foreign_amount="100.00", recognized_on=TODAY, reference=f"FXE-REF-{i}"))
    treasury_v52.create_weekly_forecast(cash, treasury_v52.WeeklyForecastCreateRequest(
        version=0, forecast_as_of=TODAY, horizon_weeks=13, reference=f"WF-DRILL-{i}", note="演练冻结13周预测"))
    # I 批（SG-75）可回算问答证据工作底稿持久化核验
    assistant_v53.save_qa_workpaper(op, assistant_v53.QaWorkpaperSaveRequest(
        version=0,
        qa=assistant_v53.VerifiableQaRequest(
            topic="budget", question="核查本企业当前在用预算", as_of=TODAY,
            human_annotations=(f"演练人工批注-{i}",),
        ),
        reference=f"QAWP-DRILL-{i}",
    ))
    # Change a spare member, leaving the two approval chains untouched.
    login = secrets.token_hex(12)
    fields = dict(login=login, password=secrets.token_hex(20))
    invitation = team.invite(admin, team.Invitation(login=login, role="operator"))
    consumed = team.Join(**fields, invite=invitation["invite"])
    token = team.join(admin.db, consumed)
    member = admin.db.resolve(token)
    team.change(admin, team.Change(actor=member.actor, role="auditor", version=1))
    pending_login = secrets.token_hex(12)
    invitation = team.invite(admin, team.Invitation(login=pending_login, role="cashier"))
    pending = team.Join(login=pending_login, password=secrets.token_hex(18), invite=invitation["invite"])
    intake_case(op, False)
    admin.reserve(i + 1)
    now = int(time.time())
    with admin.db.transaction() as q:
        for state, expiry, pages in (("done", now + 3600, i+1), ("queued", now + 3600, 0),
                                     ("running", now - 1, 0)):
            q("INSERT INTO sg_ocr_jobs(id,owner,fingerprint,filename,kind,payload,state,created,expires,charged)"
              " VALUES (?,?,?,?,?,?,?,?,?,?)", (secrets.token_hex(16), admin.owner, state, "sample.txt",
              "invoice", None if state == "done" else "synthetic", state, now, expiry, pages))
    return fields, token, member.actor, consumed, pending


def inspect_history(space, i):
    with space.db.transaction() as q:
        event = q("SELECT operation,object_version FROM sg_team_audit WHERE owner=? "
                  "ORDER BY created DESC LIMIT 1", (space.owner,)).fetchone()
    require(event == ("submit_payment", 1), "last event")
    for v in (1, 2):
        csv_text = workpaper.export_workpaper_csv(space, period=TODAY.strftime("%Y-%m"), version=v)[1]
        require(f"v{v} ({TODAY})" in csv_text, "archived version")
    book = ar.read_book(space)
    require((len(book.promises), len(book.disputes), len(book.drafts)) == (1, 1, 1), "AR events")
    candidates = rc.list_candidates(space)
    decisions = {c["decision_ref"]: c for c in candidates["candidates"] if c["decision_ref"]}
    require(decisions["SG45-0"]["status"] == "rejected" and
            decisions["SG45-1"]["status"] == "confirmed", "decision statuses")
    legs = [leg for leg in rc.read_allocations(space).allocations if leg.candidate_id]
    require(len(legs) == 1 and legs[0].candidate_id == decisions["SG45-1"]["candidate_id"]
            and legs[0].amount.amount == Decimal("8.02"), "decision allocation")
    policy = scheduling.list_policies(space)
    require(policy["version"] == 4 and policy["active_policy"]["policy_version"] == f"POL-v2.0-{i}"
            and any(c["proposed_policy_version"] == f"POL-v3.0-{i}" for c in policy["candidates"]),
            "unsigned candidate activated")
    set_snap = settlements.summary(space, as_of=TODAY)
    require(set_snap["version"] == 1 and set_snap["settled_paid"] == ("10.00", "20.00")[i], "settlement restored")
    cc_snap = cross_close.get_cross_check(space, period=TODAY.strftime("%Y-%m"), as_of=TODAY)
    require(cc_snap["cross_close_version"] == 1
            and len(cc_snap["prepare_records"]) == 1
            and cc_snap["prepare_records"][0]["reference"] == f"SG61-PREP-{i}", "cross_close restored")
    tb = accounting.get_trial_balance(space, ledger_id="SYN-DRILL", period=TODAY.strftime("%Y-%m"))
    require(tb["balanced"] and tb["has_confirmed_opening"] and tb["posted_voucher_count"] == 1
            and tb["totals"]["opening_debit"] == ("1000.00", "2000.00")[i]
            and tb["totals"]["period_debit"] == ("100.00", "200.00")[i], "synthetic gl restored")
    st_back = gl_reporting.get_management_statements(space, ledger_id="SYN-DRILL", period=TODAY.strftime("%Y-%m"), version=1)
    require(st_back["saved"] and st_back["statements"]["balance_sheet"]["equation_balanced"]
            and st_back["statements"]["balance_sheet"]["total_assets"] == ("1100.00", "2200.00")[i], "gl statements restored")
    rb_back = treasury_v52.get_rolling_budgets(space, as_of=TODAY)
    require(rb_back["revision_version"] == 1 and len(rb_back["pending_changes"]) == 1
            and rb_back["pending_changes"][0]["proposal_id"] == f"REV-DRILL-{i}", "rolling budget restored")
    fx_back = treasury_v52.get_fx_exposures(space, as_of=TODAY)
    require(fx_back["version"] == 1 and len(fx_back["exposures"]) == 1
            and fx_back["exposures"][0]["original_cny_book_value"] == ("720.00", "725.00")[i], "fx exposure restored")
    wf_back = treasury_v52.list_weekly_forecasts(space, version=1)
    require(wf_back["version"] == 1 and wf_back["forecast"]["horizon_weeks"] == 13
            and wf_back["forecast"]["reference"] == f"WF-DRILL-{i}", "rolling forecast restored")
    qa_back = assistant_v53.list_qa_workpapers(space, version=1, read_as_of=TODAY)
    require(qa_back["version"] == 1 and qa_back["workpaper"]["reference"] == f"QAWP-DRILL-{i}"
            and qa_back["workpaper"]["human_annotations"] == [f"演练人工批注-{i}"], "qa workpaper restored")


def quarantine(db):
    # Recovery takes place offline, before any app server/worker is started.
    with db.transaction() as q:
        q("DELETE FROM sg_logins")
        q("DELETE FROM sg_team_invites")
        q("DELETE FROM sg_ocr_jobs")


def validate(source, db, groups, credentials, base_tables, schema_before):
    from spendguard.app import ops_v54
    tables = sorted([*base_tables, *DURABLE, *TRANSIENT])
    ephemeral = set(TRANSIENT) | set(TTL_RETAINED)
    require(ephemeral == set(ops_v54.TRANSIENT_EPHEMERAL_TABLES)
            and not set(TRANSIENT).intersection(TTL_RETAINED)
            and set(TTL_RETAINED) <= set(base_tables), "transient policy mismatch")
    require(set(tables) - ephemeral == set(ops_v54.DURABLE_BUSINESS_TABLES), "durable policy mismatch")
    require(schema_before["tables"] == tables and schema_before == schema_state(db), "catalog mismatch")
    before = content(source, tables)
    require(all(n for n, _ in before.values()) and content(db, tables) == before, "raw recovery mismatch")
    disposition = {t: dict(before=before[t][0], policy="quarantine" if t in TRANSIENT else "retain_until_ttl")
                   for t in sorted(ephemeral)}
    for step in ("after_quarantine", "after_repeat"):
        quarantine(db)
        _check_disposition(db, before, disposition, step)
    for i, (fields, old_token, actor, consumed, pending) in enumerate(credentials):
        require(not db.resolve(old_token).company, "old session")
        require(source.resolve(old_token).actor == actor, "source session changed")
        for request in (pending, consumed):
            try:
                team.join(db, request)
            except WorkspaceError as exc:
                require(exc.status == 403, "invalid invite status")
            else:
                raise RuntimeError("restored invitation reused")
        token = db.authenticate(fields)
        member = db.resolve(token)
        require((member.owner, member.actor, member.role, member.member_version) ==
                (groups[i][0].owner, actor, "auditor", 2), "role re-login")
        require(not team.allowed(member.role, "submit_payment", "POST"), "revoked access")
        require(not jobs.recent(member), "replayed task")
        from spendguard.app import scopes, expense_view
        require(scopes.describe(member)["version"] == 2, "organization history")
        require(expense_view.summarize(member)["total"] == "9.99", "expense history")
        from dataclasses import replace
        auditor = replace(groups[i][5], db=db)
        require(not scopes.describe(auditor)["enterprise"], "scope restriction")
        require(expense_view.summarize(auditor)["total"] == "9.99", "department projection")
        intake_case(replace(groups[i][1], db=db), True)
        expired_fixture(db,member.owner)
        inspect_history(member, i)
        db.logout(token)
    _check_disposition(db, before, disposition, "after_validation")
    require(before == content(source, tables), "source changed")
    require(content(db, [*base_tables, *DURABLE]) == {k:v for k,v in before.items() if k not in TRANSIENT},
            "post-recovery content")
    return dict(catalog={k:len(v) for k,v in schema_before.items()}, transient_disposition=disposition,
                raw_counts={t: pair[0] for t,pair in before.items()}, cleared=list(TRANSIENT),
                intake_replays=2, scope_version=2, expired_drafts=2, expired_jobs=2, identity_relogin=2, invalidated_invites=4, role_version=2, policy_version=4,
                decisions=["rejected", "confirmed"], last_event="submit_payment", discrepancies=0)
