"""Independent SG-33..41 boundary probes, using only synthetic transactions."""
from datetime import date, timedelta
from decimal import Decimal
import json
import os

import pytest
from pydantic import ValidationError

from payment_story import story, TODAY
from spendguard.app import (alerts, cashflow, cockpit, collab_review, executive_brief as brief,
                            fx, http_models as schema, policy_kb, reconciliation as recon,
                            treasury, treasury_plan, workpaper)
from spendguard.app.workspace import Database, WorkspaceError

D = date(2026, 4, 1)
P = "2026-04"


@pytest.fixture
def users():
    db = Database()
    yield story(db)
    db.close()


def opening(space, label="A", amount="100", cur="CNY", day=D, timing="start_of_day"):
    v = cashflow.read_book(space).version
    return cashflow.set_opening_balance(space, schema.OpeningBalanceRequest(
        version=v, account_label=label, as_of=day, balance_amount=amount, currency=cur,
        balance_timing=timing, operator="cash", reference=f"OPEN-{v}"))


def bank(space, *entries):
    recon.import_bank_entries(space, schema.BankEntryImportRequest(batch_id="test", entries=[
        dict(account_label=acct, booked_on=day, direction=direction, counterparty="合成交易对方",
             amount=amount, bank_txn_id=f"TX-{i}") for i, (acct, day, direction, amount) in enumerate(entries)]))
    return [e.entry_id for e in recon.read_bank_entries(space).entries]


def payable(space, day=D):
    recon.import_open_items(space, schema.OpenItemImportRequest(batch_id="test", items=[
        dict(direction="payable", source_type="invoice", source_ref="ITEM1", original_amount="20.00",
             issued_on=day, due_on=day, counterparty="合成交易对方")]))
    return recon.read_open_items(space).items[0].item_id


def transfer(space, out, inc=None, v=0, **kw):
    return treasury.record_transfer(space, schema.InternalTransferRequest(
        version=v, from_account_label="A", to_account_label="B", outflow_bank_entry_id=out,
        inflow_bank_entry_id=inc, operator="cash", reference=f"TR-{v}", **kw))


def pair(space):
    out, inc = bank(space, ("A", D, "outflow", "20"), ("B", D+timedelta(days=1), "inflow", "20"))
    transfer(space, out, inc)
    return out, inc


def paper(space, day=D):
    return workpaper.get_workpapers(space, period=P, as_of=day)["workpaper"]


def test_default_pair_date_replays_first_leg(users):
    cash = users[4]
    pair(cash)
    bal = treasury.get_balances_view(cash, as_of=D)
    assert bal["cny_external_outflow_total"] == "0.00"
    assert bal["cny_in_transit_net"] == "-20.00"
    assert not bal["in_transit_transfers"][0]["inflow_bank_entry_id"]


def test_transfer_never_consumes_ap(users):
    cash = users[4]
    out, _ = pair(cash)
    item = payable(cash)
    with pytest.raises(WorkspaceError):
        recon.allocate(cash, schema.AllocationRequest(version=0, decided_on=D, reviewer="cash",
            reference="NO", legs=[dict(bank_entry_id=out, open_item_id=item, amount="20")]))
    assert recon.read_allocations(cash).version == 0
    assert not recon.list_candidates(cash)["candidates"]


def test_no_replacing_existing_leg_or_backdating_reversal(users):
    cash = users[4]
    old, alternate, incoming = bank(cash, ("A",D,"outflow","20"), ("A",D,"outflow","20"),
                                    ("B",D,"inflow","20"))
    uid = transfer(cash, old)["event"]["transfer_id"]
    with pytest.raises(WorkspaceError):
        transfer(cash, alternate, incoming, 1, transfer_id=uid)
    with pytest.raises(WorkspaceError):
        treasury.reverse_transfer(cash, schema.InternalTransferReverseRequest(version=1, transfer_id=uid,
            reversed_on=D-timedelta(days=1), operator="cash", reference="R", reason="测试"))
    assert transfer(cash, None, incoming, 1, transfer_id=uid)["event"]["outflow_bank_entry_id"] == old


def test_settled_transfer_not_unmatched_at_month_end(users):
    pair(users[4])
    wp = paper(users[4], D+timedelta(days=1))
    assert wp["bank_reconciliation_report"]["unmatched_bank_total"] == "0.00"
    assert wp["internal_transfer_report"]["paired_volume_cny"] == "20.00"


def test_opening_and_currency_cannot_contradict_bank(users):
    cash = users[4]
    bank(cash, ("A",D,"inflow","1"))
    with pytest.raises(WorkspaceError):
        opening(cash, cur="USD")
    assert cashflow.read_book(cash).version == 0


def test_unmasked_account_rejected(users):
    with pytest.raises((ValidationError, WorkspaceError)):
        treasury.register_account(users[4], schema.TreasuryAccountRequest(version=0, account_label="A",
            masked_no="123456789999", bank_name="合成", reference="T1", operator="cash"))


def test_future_account_not_visible_and_frozen_cash_unavailable(users):
    cash = users[4]
    treasury.register_account(cash, schema.TreasuryAccountRequest(version=0, account_label="A",
        masked_no="****1234", bank_name="合成", opened_on=D, status="frozen", reference="T1", operator="cash"))
    opening(cash)
    assert not treasury.get_balances_view(cash, as_of=D-timedelta(days=1))["accounts"]
    ov = cockpit.get_cockpit_overview(cash, as_of=D)
    assert ov["total_cash_cny"] == "100.00" and ov["available_cash_cny"] == "0.00"


def test_period_movement_uses_month_opening_and_reset(users):
    cash = users[4]
    prev = D-timedelta(days=1)
    opening(cash, day=prev)
    bank(cash, ("A",prev,"inflow","60"), ("A",D,"outflow","10"), ("A",D,"inflow","1"))
    view = paper(cash)["cash_movement_report"]
    assert view["accounts"][0]["opening_balance"] == "160.00"
    assert view["cny_external_inflow"] == "1.00"
    assert view["cny_external_outflow"] == "10.00" and view["cny_only_closing_balance"] == "151.00"
    opening(cash, day=D, amount="152", timing="after_booked_entries")
    row = paper(cash)["cash_movement_report"]["accounts"][0]
    assert (row["opening_balance"],row["external_inflow"],row["external_outflow"]) == ("160.00","1.00","10.00")
    assert row["balance_adjustment"] == "1.00" and row["closing_balance"] == "152.00"


def test_invalid_period_cutoff_and_source_failure_never_saved(users, monkeypatch):
    from spendguard.app import payables
    cash = users[4]
    with pytest.raises(WorkspaceError):
        paper(cash, D-timedelta(days=1))
    def broken(*args, **kwargs):
        raise WorkspaceError("无法读取应付", 409)
    monkeypatch.setattr(payables, "statement", broken)
    with pytest.raises(WorkspaceError):
        workpaper.generate_workpaper(cash, schema.CloseWorkpaperRequest(period=P, reference="W1", operator="cash"))
    with cash.db.transaction() as q:
        assert not workpaper._load_versions(q, cash.owner, P)


def test_csv_and_fx_only_version_change(users):
    cash = users[4]
    opening(cash, label="=1+1", cur="USD")
    for i, rate in enumerate(("7.123456", "7.123457")):
        ref = f"R{i}"
        fx.record_rate(cash, schema.FxRateRequest(version=i, base_currency="USD", rate=rate, rate_date=D,
            source="合成", source_version=ref, operator="cash", reference=ref))
        workpaper.generate_workpaper(cash, schema.CloseWorkpaperRequest(period=P, reference=ref, operator="cash"))
    result = workpaper.compare_workpapers(users[5], period=P, from_version=1, to_version=2)
    assert not result["identical"] and any(x["section"]=="fx" for x in result["diffs"])
    data = workpaper.export_workpaper_csv(users[5], period=P, version=1)[1]
    assert "'=1+1" in data and "汇率" in data and "预算" in data


def test_high_fx_overflow_reports_user_error_no_write(users):
    cash = users[4]
    fx.record_rate(cash, schema.FxRateRequest(version=0, base_currency="JPY", rate="999999999.999999",
        rate_date=D, source="合成", source_version="1", operator="cash", reference="T1"))
    with pytest.raises(WorkspaceError):
        fx.convert_and_confirm(cash, schema.FxConvertRequest(version=0, persist=True, currency="JPY",
            amount="9999999999999999.99", source_ref="MAX", as_of=D, operator="cash", reference="T2"))
    assert not fx.list_conversions(cash)["conversions"]


def test_budget_tiers_not_counted_twice(users):
    overview = cockpit.get_cockpit_overview(users[5], as_of=TODAY)
    assert overview["budget_limit"] == "90000.00"
    assert all(c["matched"] for c in overview["reconciliation_checks"])
    department = cockpit.get_cockpit_overview(users[5], as_of=TODAY, department="RD")
    assert department["budget_limit"] == "50000.00"


def test_account_filter_does_not_deduct_company_inflight(users):
    opening(users[4], day=TODAY)
    ov = cockpit.get_cockpit_overview(users[5], as_of=TODAY, account_label="A")
    assert ov["available_cash_cny"] == "100.00" and ov["in_flight_amount"] == "0.00"
    assert any(i["item_ref"] == "OLD" for i in ov["unattributed_items"])


def test_policy_citation_cannot_leak_via_brief(users):
    policy_kb.publish_policy_doc(users[0], schema.PolicyDocPublishRequest(version=0,
        doc_id="X", doc_version="v1", title="合成限制制度", allowed_roles=["operator"],
        source_text="[[PAGE 1]]\n1.1 差旅授权仅用于合成甲组", effective_from=D, operator="admin", reference="POL"))
    brief.save_briefing_draft(users[1], schema.ExecutiveBriefingRequest(period=P,
        policy_query="差旅授权", author="op", reference="BRF"))
    assert "合成甲组" in json.dumps(brief.list_briefings(users[1]),ensure_ascii=False)
    assert "合成甲组" not in json.dumps(brief.list_briefings(users[4]),ensure_ascii=False)
    assert brief.ask_executive_question(users[4],schema.ExecutiveQaRequest(question="差旅授权制度",as_of=D))["refused"]


def test_missing_rate_does_not_claim_verified_cash(users):
    opening(users[4], cur="USD")
    result = brief.ask_executive_question(users[5], schema.ExecutiveQaRequest(question="资金余额",as_of=D))
    assert result["refused"] and "¥缺" not in result["answer_summary"]


def test_reopen_cannot_duplicate_active_followup(users):
    payable(users[4])
    op = users[1]
    scan = schema.AlertScanRequest(as_of=D, reference="S", operator="op")
    alerts.scan_alerts(op, scan)
    rows = alerts.list_alerts(op)
    key = rows["alerts"][0]["alert_id"]
    def action(name):
        return alerts.act_on_alert(op, schema.AlertActionRequest(version=alerts.list_alerts(op)["version"],
            alert_id=key, action=name, reference="T"+name, operator="op", evidence_note="已核实"))
    action("close")
    alerts.scan_alerts(op, scan)
    with pytest.raises(WorkspaceError):
        action("reopen")


def scenario(**changes):
    data = dict(as_of=D, horizon_end=D+timedelta(days=1), account_opening_balances={"A":"100"},
        obligations=[dict(obligation_id="W", label="工资", account_label="A", category="payroll",
                          amount="200", original_due_on=D)])
    return schema.TreasuryPlanCompareRequest(**{**data, **changes})


@pytest.mark.parametrize("bad", ["0.001","1e3","NaN","1"*17])
def test_plan_rejects_invalid_precision(bad):
    with pytest.raises(ValidationError):
        scenario(transfer_fee_per_tx=bad)


def test_duplicate_id_cannot_move_payroll_and_out_of_range_cannot_hide_it(users):
    base = scenario()
    duplicate = base.obligations[0].model_dump()
    duplicate.update(category="supplier", negotiable=True, latest_allowed_on=base.horizon_end)
    with pytest.raises(WorkspaceError, match="付款编号重复"):
        treasury_plan.compare_plans_view(users[1], scenario(obligations=[base.obligations[0],duplicate]))
    with pytest.raises(WorkspaceError, match="付款日期超出规划期"):
        treasury_plan.compare_plans_view(users[1], scenario(as_of=base.horizon_end))


def test_collab_idempotency_cannot_substitute_rule_or_amount(users):
    form = dict(case_ref="CR", as_of=D, idempotency_key="same")
    collab_review.start_review(users[1],schema.CollabReviewRunRequest(**form))
    with pytest.raises(WorkspaceError):
        collab_review.start_review(users[1],schema.CollabReviewRunRequest(**form,requested_amount="50.00"))


def test_fee_split_and_unconfirmed_receipts(users):
    plan = scenario(account_opening_balances={"A":"100", "B":"72","C":"64"},
                    min_account_buffer="10", transfer_fee_per_tx="3")
    trial = treasury_plan.compare_plans_view(users[1], plan)
    candidate = trial["candidates"][0]
    assert candidate["feasible"]
    assert candidate["total_cost"]["amount"] == "6.00"
    assert candidate["daily_series"][0]["account_balances"] == dict(A="10.00", B="10.00", C="10.00")
    uncertain = dict(inflow_id="I", label="预估回款", account_label="A", amount="100",
                     expected_on=D, certainty="uncertain")
    assert treasury_plan.compare_plans_view(users[1], scenario(inflows=[uncertain]))["recommended_plan_id"] is None
    for bad, reason in [(dict(inflows=[uncertain, uncertain]), "回款编号重复"),
                        (dict(account_opening_balances={"B":"100"}), "期初余额"),
                        (dict(horizon_end=D+timedelta(days=366)), "366")]:
        with pytest.raises(WorkspaceError, match=reason):
            treasury_plan.compare_plans_view(users[1], scenario(**bad))


def test_delay_charge_affects_feasibility_and_replayed_confirmation(users):
    ob = scenario().obligations[0].model_dump()
    ob.update(category="supplier", negotiable=True, latest_allowed_on=D+timedelta(days=1),
              daily_late_fee_rate="0.000025", forfeited_discount="0.10")
    plan = scenario(obligations=[ob], account_opening_balances={"A":"200"})
    result = treasury_plan.compare_plans_view(users[1], plan)
    delayed = result["candidates"][1]
    assert not delayed["feasible"] and delayed["ending_balance"]["amount"] == "-0.11"
    assert delayed["total_cost"]["amount"] == "0.11"
    params = dict(plan_id=result["baseline"]["plan_id"], version=0, reference="CONF", reviewer="app", idempotency_key="IC")
    def confirm(s):
        return treasury_plan.confirm_plan(users[2], schema.TreasuryPlanConfirmRequest(scenario=s, **params))
    assert not confirm(plan)["duplicate"]
    assert confirm(plan)["duplicate"]
    with pytest.raises(WorkspaceError):
        confirm(scenario(account_opening_balances={"A":"201"}))
    assert len(treasury_plan.list_confirmations(users[2])["confirmations"]) == 1


def test_no_downgrade_and_replay_after_takeover(users):
    form = schema.CollabReviewRunRequest(case_ref="HARD", rule_disposition="block",
        source_discrepancy="合成差异", idempotency_key="same")
    r = collab_review.start_review(users[1], form)["review"]
    assert r["machine_disposition"] == "block"
    take = schema.CollabReviewTakeoverRequest(review_id=r["review_id"], version=1,
        final_disposition="reject_manual", reviewer="app", reference="R", note="已核对", idempotency_key="take")
    collab_review.human_takeover(users[2], take)
    assert collab_review.start_review(users[1], form)["review"]["final_disposition"] == "reject_manual"
    with pytest.raises(WorkspaceError):
        collab_review.human_takeover(users[2], take.model_copy(update={"final_disposition":"approve_manual"}))


def test_reversal_and_reuse_have_disjoint_history(users):
    cash = users[4]
    out, inc = pair(cash)
    first = treasury.get_balances_view(cash, as_of=D)["in_transit_transfers"][0]["transfer_id"]
    day = D + timedelta(days=2)
    req = schema.InternalTransferReverseRequest(version=1, transfer_id=first, reversed_on=day,
        operator="cash", reference="R", reason="更正", idempotency_key="rev")
    treasury.reverse_transfer(cash, req)
    second = transfer(cash, out, inc, 2)["event"]
    assert second["transfer_date"] == str(day)
    assert treasury.get_balances_view(cash, as_of=day)["paired_transfers"][0]["transfer_id"] == second["transfer_id"]
    assert treasury.get_balances_view(cash, as_of=day-timedelta(days=1))["paired_transfers"][0]["transfer_id"] == first
    with pytest.raises(WorkspaceError):
        treasury.reverse_transfer(cash, req.model_copy(update={"reason":"另一理由"}))


@pytest.fixture
def pg_review():
    url = os.environ.get("SG_TEST_DATABASE_URL")
    if not url:
        pytest.skip("需要隔离的 PostgreSQL")
    db = Database(url, signup="test-signup-code")
    try:
        yield db
    finally:
        db.close()


def test_pg_atomic_workpaper_snapshot(pg_review, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    cash = story(pg_review)[4]
    opening(cash)
    ready, release, started = Event(), Event(), Event()
    build = workpaper._build_snapshot

    def pause(*args, **kw):
        result = build(*args, **kw)
        ready.set()
        assert release.wait(10)
        return result

    def write():
        started.set()
        return opening(cash, amount="180")

    monkeypatch.setattr(workpaper, "_build_snapshot", pause)
    with ThreadPoolExecutor(2) as pool:
        saved = pool.submit(workpaper.generate_workpaper, cash, schema.CloseWorkpaperRequest(
            period=P, as_of=D, operator="cash", reference="WP-PG"))
        try:
            assert ready.wait(10)
            change = pool.submit(write)
            assert started.wait(5)
            from concurrent.futures import TimeoutError
            with pytest.raises(TimeoutError):
                change.result(timeout=0.4)
        finally:
            release.set()
        change.result(timeout=10)
        wp = saved.result(timeout=10)["workpaper"]
    assert wp["cash_movement_report"]["cny_only_closing_balance"] == "100.00"
    assert paper(cash)["cash_movement_report"]["cny_only_closing_balance"] == "180.00"
    assert workpaper.get_workpapers(cash, period=P, version=1)["workpaper"] == wp


def test_pg_race_transfer_vs_allocation(pg_review):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    cash = story(pg_review)[4]
    out = bank(cash, ("A", D, "outflow", "20"))[0]
    item = payable(cash)
    gate = Barrier(2, timeout=10)

    def compete(tr):
        gate.wait()
        try:
            if tr:
                transfer(cash, out)
            else:
                recon.allocate(cash, schema.AllocationRequest(version=0, decided_on=D, reviewer="cash",
                    reference="ALLOC", legs=[dict(bank_entry_id=out, open_item_id=item, amount="20")]))
            return True
        except WorkspaceError as exc:
            assert exc.status == 409
            return False
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(compete, [True,False])) == [False,True]
    assert treasury.list_transfers(cash)["version"] + recon.read_allocations(cash).version == 1


def test_pg_http_brief_enforces_current_role_and_owner(pg_review):
    import secrets
    from test_p2_assistant import _start_server, _setup_team_http
    server, thread, base = _start_server(pg_review)
    try:
        team = _setup_team_http(base, secrets.token_hex(5), "同名测试公司")
        other = _setup_team_http(base, secrets.token_hex(5), "同名测试公司")
        status, _ = team["admin"].req("POST", "/api/policies/docs", dict(version=0, doc_id="X", doc_version="v1",
            title="合成", allowed_roles=["operator"], source_text="[[PAGE 1]]\n1.1 行程授权只供蓝色小组",
            effective_from=str(D), operator="test", reference="POL"))
        assert status == 200
        path = "/api/assistant/briefings"
        status, draft = team["operator"].req("POST", path, dict(period=P, author="spoof", reference="DR",
            policy_query="行程授权"))
        assert status == 200 and draft["draft"]["author"] != "spoof"
        assert "蓝色小组" in str(draft)
        for cli in [team["cashier"], team["auditor"], team["admin"], other["operator"]]:
            status, listing = cli.req("GET", path)
            assert status == 200 and "蓝色小组" not in str(listing)
        assert other["operator"].req("GET", path)[1]["drafts"] == []
    finally:
        server.should_exit = True
        thread.join(timeout=8)


def test_preview_exports_cutoff_instead_of_latest_archive(users):
    cash = users[4]
    opening(cash, cur="JPY", amount="0.01")
    fx.record_rate(cash, schema.FxRateRequest(version=0, base_currency="JPY", rate="0.048765",
        rate_date=D, source="合成", source_version="R1", operator="cash", reference="T1"))
    bank(cash, ("B", D+timedelta(days=1), "inflow", "5.55"))
    workpaper.generate_workpaper(cash, schema.CloseWorkpaperRequest(period=P, reference="R", operator="cash"))
    exported = workpaper.export_workpaper_csv(users[5], period=P, as_of=D)[1]
    saved = workpaper.export_workpaper_csv(users[5], period=P, version=1)[1]
    assert "v0 (2026-04-01)" in exported and "5.55" not in exported
    assert "v1 (2026-04-30)" in saved and "5.55" in saved
    fx_report = paper(cash)["fx_translation_report"]
    assert fx_report["rows"][0]["rounding_diff_cny"] == "0.00048765"
    assert fx_report["rows"][0]["converted_cny"] == "0.00"


def test_policy_retry_cannot_widen_access(users):
    form = schema.PolicyDocPublishRequest(version=0, doc_id="Y", doc_version="1", title="合成",
        allowed_roles=["operator"], source_text="[[PAGE 1]]\n1.1 发票对账", effective_from=D,
        operator="admin", reference="POL", idempotency_key="p")
    policy_kb.publish_policy_doc(users[0], form)
    assert policy_kb.publish_policy_doc(users[0], form)["duplicate"]
    with pytest.raises(WorkspaceError):
        policy_kb.publish_policy_doc(users[0], form.model_copy(update={"allowed_roles":["cashier"]}))
    assert not policy_kb.list_policy_docs(users[4])["documents"]


def test_history_does_not_expose_restricted_successor(users):
    for i, (version, roles) in enumerate([("v1", ["cashier"]), ("LIMITED-V2", ["operator"])]):
        policy_kb.publish_policy_doc(users[0], schema.PolicyDocPublishRequest(version=i, doc_id="TZ",
            title="合成差旅", doc_version=version, supersedes_version="v1" if i else None, allowed_roles=roles,
            source_text="[[PAGE 1]]\n1.1 差旅核销条件", effective_from=D+timedelta(days=i),
            operator="admin", reference=f"H-{i}"))
    day = D+timedelta(days=2)
    history = policy_kb.search_policies(users[4], query="差旅核销", as_of=day, include_historical=True)
    assert history["hits"] and "LIMITED-V2" not in str(history)
    assert not policy_kb.search_policies(users[4], query="差旅核销", as_of=day)["hits"]


def test_supersession_chain_is_not_a_parallel_conflict(users):
    for i in (1, 2, 3):
        policy_kb.publish_policy_doc(users[0], schema.PolicyDocPublishRequest(version=i-1, doc_id="PX",
            title="合成差旅", doc_version=f"v{i}", supersedes_version=f"v{i-1}" if i > 1 else None,
            source_text=f"[[PAGE 1]]\n1.1 差旅核销标准 {i} 元", effective_from=D+timedelta(days=i),
            operator="admin", reference=f"H-{i}"))
    day = D+timedelta(days=4)
    r = policy_kb.search_policies(users[4], query="差旅核销", as_of=day)
    assert [h["doc_version"] for h in r["hits"]] == ["v3"]
    assert r["conflicts"] and all(c["kind"] == "version_override" for c in r["conflicts"])
    assert not brief.ask_executive_question(users[4], schema.ExecutiveQaRequest(question="差旅核销制度",as_of=day))["refused"]


def test_no_unrelated_verified_answer_and_budget_has_no_fx_dependency(users):
    form = schema.ExecutiveQaRequest(question="明天的天气", as_of=TODAY)
    assert brief.ask_executive_question(users[4],form)["refused"]
    opening(users[4], cur="USD", day=TODAY)
    result = brief.ask_executive_question(users[4], form.model_copy(update={"question":"本期预算超支情况"}))
    assert not result["refused"] and result["topic"] == "budget_variance"
