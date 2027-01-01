"""Integration checks for the treasury and evidence workbench (SG-70..77)."""
from pathlib import Path

import pytest

from payment_story import TODAY, story
from spendguard.agent.tool_auth import AssistantToolGateway
from spendguard.app import accounting, assistant_v53 as qa, budgets, http_models as schema, treasury_v52 as funds
from spendguard.app.workspace import Database, WorkspaceError
from test_sg70_rolling_budgets import D15, _make_users, _setup_three_tiers
from test_sg75_verifiable_qa_workpaper import _seed_enabled_ledger_and_statements


@pytest.fixture
def users():
    db = Database()
    try:
        yield story(db)
    finally:
        db.close()


@pytest.fixture
def revisions(users):
    u = _make_users(users[0].db)
    version = _setup_three_tiers(u[2])
    proposal = funds.BudgetRevisionProposeRequest(
        revision_version=0, expected_budget_version=version, proposal_id="LOWER",
        kind="monthly_rolling", effective_on=D15, target_budget_id="BUD-IT", new_limit="49500.00",
        reference="REV", idempotency_key="once")
    return u, proposal


def test_pending_decrease_is_not_a_budget_increase(revisions):
    u, proposal = revisions
    funds.propose_budget_revision(u[1], proposal)
    view = funds.get_rolling_budgets(u[5], as_of=D15)
    line = next(x for x in view["tiers"]["department"] if x["budget_id"] == "BUD-IT")
    assert line["pending_change_in"] == "0.00"
    assert line["pending_reduction"] == "500.00"
    assert line["active_budget"] == "50000.00"


def test_approval_cannot_refresh_an_obsolete_proposal(revisions):
    u, proposal = revisions
    funds.propose_budget_revision(u[1], proposal)
    budgets.mutate(u[1], schema.BudgetMutationInput(
        version=4, budget_id="BUD-IT", request_no="USED", amount="10.00",
        operator="op", reference="RES", occurred_on=D15), action="reserve", as_of=D15)
    req = funds.BudgetRevisionDecideRequest(revision_version=1, expected_budget_version=5,
        proposal_id="LOWER", action="approve", reference="APP")
    with pytest.raises(WorkspaceError) as exc:
        funds.decide_budget_revision(u[2], req)
    assert exc.value.status == 409 and budgets.read(u[2]).version == 5
    assert not funds.decide_budget_revision(u[2], req.model_copy(update={"action": "reject"}))["effective"]


@pytest.mark.parametrize("change", [{"new_limit": "49500.01"}, {"reference": "another"}])
def test_revision_retry_binds_financial_intent(revisions, change):
    u, p = revisions
    funds.propose_budget_revision(u[1], p)
    with pytest.raises(WorkspaceError) as exc:
        funds.propose_budget_revision(u[1], p.model_copy(update=change))
    assert exc.value.status == 409


def test_no_out_of_period_revision(revisions):
    u, prop = revisions
    with pytest.raises(WorkspaceError) as exc:
        funds.propose_budget_revision(u[1], prop.model_copy(update={"effective_on": D15.replace(month=7)}))
    assert exc.value.status == 400


def test_revoked_proposer_cannot_write_or_retry(revisions):
    u, prop = revisions
    funds.propose_budget_revision(u[1], prop)
    with u[0].db.transaction() as q:
        q("UPDATE sg_members SET active=0 WHERE actor=?", (u[1].actor,))
    with pytest.raises(WorkspaceError) as exc:
        funds.propose_budget_revision(u[1], prop)
    assert exc.value.status == 403


def test_qa_and_archive_use_authorized_tools(users, monkeypatch):
    calls = []
    invoke = AssistantToolGateway.invoke

    def spy(gateway, principal, tool, **params):
        calls.append((principal.owner, principal.actor, principal.purpose, tool))
        return invoke(gateway, principal, tool, **params)

    monkeypatch.setattr(AssistantToolGateway, "invoke", spy)
    operator = users[1]
    request = qa.VerifiableQaRequest(topic="budget", question="查预算", as_of=TODAY)
    answer = qa.ask_verifiable_qa(operator, request)
    assert not answer["refused"]
    qa.save_qa_workpaper(operator, qa.QaWorkpaperSaveRequest(version=0, qa=request, reference="REF"))
    assert calls == [(operator.owner, operator.actor, "company_query", "read_budget_rolling")] * 2
    assert qa.ask_verifiable_qa(operator, qa.VerifiableQaRequest(
        topic="statements", question="样表", ledger_id="L", period="2026-07"))["refused"]
    assert len(calls) == 2


def test_qa_refuses_unposted_even_when_flag_is_false(users):
    period = TODAY.strftime("%Y-%m")
    _seed_enabled_ledger_and_statements(users, "L", period)
    accounting.create_draft(users[1], accounting.VoucherDraftRequest(
        ledger_id="L", voucher_version=3, coa_version=9, period=period, voucher_date=TODAY,
        source_event_key="SECOND", source_version="v1", reference="PENDING",
        lines=(dict(line_no=1, account_code="1002", debit="1.00", summary="收款"),
               dict(line_no=2, account_code="6001", credit="1.00", summary="收入"))))
    answer = qa.ask_verifiable_qa(users[2], qa.VerifiableQaRequest(
        topic="statements", question="资产", as_of=TODAY, period=period,
        ledger_id="L", require_all_vouchers_posted=False))
    assert answer["refusal_code"] == "unposted_vouchers_present" and not answer["raw_facts"]


def test_cash_recompute_preserves_horizon_and_digest(users):
    body = qa.VerifiableQaRequest(topic="cash", question="查询", horizon_days=9, as_of=TODAY)
    answer = qa.ask_verifiable_qa(users[5], body)
    assert all("horizon_days=9" in x["recompute_path"] for x in answer["raw_facts"])
    stale = body.model_copy(update={"horizon_days": 10, "expected_evidence_digests": answer["evidence_digests"]})
    assert qa.ask_verifiable_qa(users[5], stale)["refusal_code"] == "evidence_changed"


@pytest.mark.parametrize("amount,days", [("1999.999", 4), ("NaN", 20), ("2000", -1)])
def test_history_never_rounds_or_accepts_invalid_comparison(users, amount, days):
    with pytest.raises(WorkspaceError) as exc:
        qa.explain_historical_decision(users[5], policy_version="POL-v1.0", amount=amount, window_days=days)
    assert exc.value.status == 400


def test_evaluation_projection_only_in_offline_catalog(users):
    for purpose in ("company_query", "historical_replay", "guest_demo"):
        assert "evaluation" not in qa.list_authorized_tools(users[5], purpose=purpose)
    report = qa.list_authorized_tools(users[5], purpose="offline_eval")["evaluation"]
    assert report["rounds"] == 3 and report["consistent"] and report["spread"] == 0
    assert report["result"]["real_model_calls"] == 0
    assert users[5].owner not in str(report)


def test_workbench_assets_registered():
    page = Path("app/static/ingest.html").read_text(encoding="utf8")
    assert 'id="hiPanel"' in page and 'src="/planning.js"' in page and 'src="/evidence.js"' in page


def test_takeover_denies_operator_even_with_forged_reviewer(users):
    from spendguard.app import collab_review

    op = users[1]
    r = collab_review.start_review(op, schema.CollabReviewRunRequest(case_ref="SG77"))["review"]
    with pytest.raises(WorkspaceError) as exc:
        collab_review.human_takeover(op, schema.CollabReviewTakeoverRequest(
            review_id=r["review_id"], version=1, final_disposition="approve_manual",
            reviewer=users[2].actor, reference="FAKE", note="越岗"))
    assert exc.value.status == 403
    assert not collab_review.list_reviews(users[5])["reviews"][0]["human_taken_over"]


def test_recheck_cannot_use_revoked_session(users):
    from spendguard.app import collab_review

    op = users[1]
    r = collab_review.start_review(op, schema.CollabReviewRunRequest(case_ref="SG77"))["review"]
    with op.db.transaction() as q:
        q("UPDATE sg_members SET active=0 WHERE actor=?", (op.actor,))
    with pytest.raises(WorkspaceError) as exc:
        collab_review.request_recheck_after_takeover(op, collab_review.CollabRecheckRequest(review_id=r["review_id"]))
    assert exc.value.status == 403
    assert collab_review.list_reviews(users[5])["reviews"][0]["version"] == 1


def test_archive_uses_live_enterprise_scope_when_workspace_has_no_prefetched_grant(users):
    from spendguard.app import scopes

    admin, op, _, _, _, auditor = users
    policy = scopes.Proposal(version=0, departments=["RD"], grants=[
        dict(actor=u.actor, member_version=u.member_version, enterprise=u != auditor,
             departments=["RD"] if u == auditor else []) for u in users])
    scopes.activate(admin, scopes.Activation(proposal=policy, preview=scopes.preview(admin, policy)["preview"]))
    assert op.access is None
    body = qa.VerifiableQaRequest(topic="budget", question="滚动预算", as_of=TODAY)
    with pytest.raises(WorkspaceError) as denied:
        qa.ask_verifiable_qa(auditor, body)
    assert denied.value.status == 403
    answer = qa.ask_verifiable_qa(op, body)
    assert not answer["refused"]
    saved = qa.save_qa_workpaper(op, qa.QaWorkpaperSaveRequest(
        version=0, qa=body.model_copy(update={"expected_evidence_digests": answer["evidence_digests"]}),
        reference="SCOPE"))
    assert saved["version"] == 1 and saved["workpaper"]["scope_label"] == "全企业"


def test_plan_stopwatch_preserves_submillisecond_intervals(users, monkeypatch):
    from types import SimpleNamespace
    from spendguard.app import treasury_plan
    from spendguard.match import treasury_plan as solver
    from test_sg73_plan_benchmark import _scenario

    ticks = iter((0, 123000, 200000, 656000))
    monkeypatch.setattr(solver, "time", SimpleNamespace(monotonic_ns=lambda: 0, perf_counter_ns=lambda: next(ticks)))
    sample = _scenario(opening_a="200.00", inflow_d2="100.00")
    result = treasury_plan.benchmark_plans_view(users[5], treasury_plan.TreasuryPlanBenchmarkRequest(scenario=sample))
    assert str(result["greedy_runtime_ms"]) == "0.123"
    assert str(result["exhaustive_runtime_ms"]) == "0.456"
    assert result["cost_gap"] == "5.00"
