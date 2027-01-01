"""Synthetic regressions for the fifth review batch."""
from datetime import timedelta
import json
import os

import pytest

from payment_story import story, TODAY
import test_sg58_payment_settlements as settlements
import test_sg75_verifiable_qa_workpaper as qa
from spendguard.app import assistant_v53 as assistant, budgets, gl_reporting as gl, ops_v54, team
from spendguard.app.workspace import Database, WorkspaceError
from spendguard.cases import v53_ablation as abl


@pytest.fixture
def members():
    db = Database()
    try:
        yield story(db)
    finally:
        db.close()


def refund_request(users):
    kw = dict(budget_id="BUD-IT", contract_no="CT-60", request_no="REQ-60-A")
    budgets.mutate(users[1], settlements.schema.BudgetMutationInput(
        version=2, **kw, amount="100.00", operator="op", reference="RES-1"), action="reserve", as_of=TODAY)
    budgets.convert_to_actual(users[4], budgets.BudgetActualizeRequest(
        version=3, **kw, amount="40.00", reference="ACT-1"), as_of=TODAY)
    return budgets.BudgetRefundRequest(version=4, **kw, amount="10.00", refund_policy="return_to_budget",
                                       reference="REF-A", reason="退回", idempotency_key="RR-ID")


def denied(code, fn, *args, **kwargs):
    with pytest.raises(WorkspaceError) as err:
        fn(*args, **kwargs)
    assert err.value.status == code


@pytest.mark.parametrize("field,value", [
    ("refund_policy", "no_return"), ("reason", "不同依据"), ("reference", "REF-B"),
    ("cause", "credit_note"), ("link_key", "DIFF"), ("occurred_on", TODAY + timedelta(days=1)),
    ("contract_no", None), ("amount", "10.01"), ("currency", "USD"), ("request_no", "REQ-B"),
])
def test_refund_conflicting_retry_is_atomic(members, field, value):
    cash = members[4]
    req = refund_request(members)
    budgets.record_refund(cash, req, as_of=TODAY)
    before = budgets.read(cash)
    denied(409, budgets.record_refund, cash, req.model_copy(update={field: value}), as_of=TODAY)
    assert budgets.read(cash) == before


def test_refund_repeat_and_historical_event(members):
    cash = members[4]
    req = refund_request(members)
    budgets.record_refund(cash, req, as_of=TODAY)
    event = budgets.read(cash).events[-1]
    assert event.cause == "refund"
    retry = req.model_copy(update={"amount": "10.0", "version": 5})
    assert budgets.record_refund(cash, retry, as_of=TODAY + timedelta(days=1))["duplicate"]
    with cash.db.transaction() as q:
        q("UPDATE sg_budgets SET body=? WHERE owner=? AND version=5",
          (event.model_dump_json(exclude={"refund_request_sha256"}), cash.owner))
    assert budgets.record_refund(cash, req, as_of=TODAY)["duplicate"]
    denied(409, budgets.record_refund, cash, req.model_copy(update={"refund_policy": "no_return"}), as_of=TODAY)
    assert budgets.read(cash).version == 5


def statement(members):
    period = TODAY.strftime("%Y-%m")
    qa._seed_enabled_ledger_and_statements(members, "TEST", period)
    req = assistant.VerifiableQaRequest(topic="statements", question="合成样表",
                                        as_of=TODAY, ledger_id="TEST", period=period)
    saved = assistant.QaWorkpaperSaveRequest(version=0, qa=req, reference="WP")
    assistant.save_qa_workpaper(members[2], saved)
    return saved


@pytest.mark.parametrize("index", [1, 4])
def test_no_statement_bypass(members, index):
    saved = statement(members)
    viewer = members[index]
    assert assistant.ask_verifiable_qa(viewer, saved.qa)["refused"]
    denied(403, gl.get_management_statements, viewer, ledger_id="TEST", period=saved.qa.period)
    assert assistant.list_qa_workpapers(viewer)["workpapers"] == []
    denied(403, assistant.list_qa_workpapers, viewer, version=1)
    denied(403, assistant.save_qa_workpaper, viewer, saved)
    assert not team.allowed(viewer.role, "get_gl_statements", "GET")


def test_statement_roles_and_version(members):
    saved = statement(members)
    for reader in (members[0], members[2], members[5]):
        assert team.allowed(reader.role, "get_gl_statements", "GET")
        assert gl.get_management_statements(reader, ledger_id="TEST", period=saved.qa.period)["statements"]
        assert assistant.list_qa_workpapers(reader, version=1)["workpaper"]["raw_facts"]
    assert team.allowed("approver", "post_qa_workpaper", "POST")
    assert not team.allowed("approver", "intake_stage", "POST")


def test_log_uses_complete_owner_and_no_raw_text():
    sink = ops_v54.DiagnosticLogSink()
    record = sink.emit(owner="samepref-A", actor="private-actor", event="untrusted-marker",
                       detail={"company": "untrusted-company", "note": "untrusted-note",
                               "untrusted-field": 1, "duplicate_charges_incurred": "untrusted-value"})
    assert sink.snapshot(owner="samepref-B") == []
    assert "untrusted" not in str(sink) and "private-" not in str(record) and "samepref" not in str(record)
    record["detail"]["note"] = "modified"
    first = sink.snapshot(owner="samepref-A")
    assert len(first) == 1 and "modified" not in str(first)
    first[0]["detail"]["note"] = "modified"
    assert "modified" not in str(sink.snapshot())


def test_reviewed_digest_and_paired_chains(monkeypatch):
    assert abl.V53_FROZEN_SHA256 == "29aeed9adf1759b68be880c6db08486aa814977109d23666e1bcf76fa1db3a45"
    report = abl.run_v53_ablation_once()
    assert report["isolation"]["paired_business_chains"] == 6
    assert report["isolation"]["pairs_by_split"] == {"dev_v53": 3, "holdout_v53": 3}
    assert len(report["paired_results"]) == 6
    for pair in report["paired_results"]:
        assert pair["normal"] != pair["anomaly"]
        assert set(pair["both_correct"]) == set(report["results"][pair["split"]])
    cases = abl.build_v53_cases()
    changed = (cases[0].model_copy(update={"ground_truth_anomaly": not cases[0].ground_truth_anomaly}), *cases[1:])
    assert not abl.verify_cross_suite_isolation(changed)["isolated"]
    monkeypatch.setattr(abl, "build_v53_cases", lambda: changed)
    with pytest.raises(ValueError, match="指纹"):
        abl.run_v53_ablation_once()


def test_recovery_observes_actual_changes(members, monkeypatch):
    from spendguard.app.workspace import _digest
    admin = members[0]
    original = ops_v54._recovery_state
    calls = []

    def inject(q, owner, now):
        calls.append(owner)
        if len(calls) == 2:
            q("INSERT INTO sg_logins(digest,account,expires) VALUES (?,?,?)", (_digest(owner), admin.actor, now + 500))
            q("UPDATE sg_usage SET pages=pages+2 WHERE bucket=?", (owner,))
        return original(q, owner, now)

    admin.reserve(1)
    with admin.db.transaction() as q:
        q("INSERT INTO sg_logins(digest,account,expires) VALUES (?,?,?)", (_digest(admin.owner), admin.actor, 0))
    monkeypatch.setattr(ops_v54, "_recovery_state", inject)
    report = ops_v54.recover_jobs_and_cleanup(admin)
    admin.db.logout(admin.owner)
    assert report["resurrected_sessions"] == 1 and report["duplicate_charges_incurred"] == 2


def test_recovery_disposition_guard(members, monkeypatch):
    import test_sg81_joint_delivery as joint
    cov = joint._load_restore_coverage()
    db = members[0].db
    assert set(cov.TRANSIENT) == {"sg_logins", "sg_ocr_jobs", "sg_team_invites"}
    assert cov.TTL_RETAINED == ("sg_drafts",)
    names = set(cov.TRANSIENT + cov.TTL_RETAINED)
    assert names == set(ops_v54.TRANSIENT_EPHEMERAL_TABLES)
    # Other tests may own valid logins in the shared PG fixture. Use only this draft snapshot.
    before = {n: (0, "") for n in cov.TRANSIENT}
    before.update(cov.content(db, cov.TTL_RETAINED))
    with db.transaction() as q:
        q("INSERT INTO sg_drafts(owner,sid,revision,expires,body) VALUES (?,?,0,?,?)",
          (members[0].owner, "extra", 100, "{}"))
    snapshot = {**before, **cov.content(db, cov.TTL_RETAINED)}
    monkeypatch.setattr(cov, "content", lambda db, names: snapshot)
    with pytest.raises(RuntimeError, match="sg_drafts"):
        cov._check_disposition(db, before, {n: {} for n in names}, "test")


def test_expired_and_revoked_tokens_and_billed_retry(monkeypatch):
    import time
    import secrets
    from spendguard.app import jobs, ingest_api
    from spendguard.app.workspace import _digest

    url = os.getenv("SG_TEST_DATABASE_URL")
    if not url:
        pytest.skip("requires isolated PostgreSQL token resolution")
    db = Database(url)
    try:
        admin, op, _, _, cash, _ = story(db)
        now = int(time.time())
        expired, revoked, active, job = [secrets.token_hex(16) for _ in range(4)]
        team.change(admin, team.Change(actor=cash.actor, role="cashier", version=1, active=False))
        op.reserve(1)
        with db.transaction() as q:
            for token, actor, offset in ((expired, op.actor, -60), (revoked, cash.actor, 600), (active, op.actor, 600)):
                q("INSERT INTO sg_logins(digest,account,expires) VALUES (?,?,?)", (_digest(token), actor, now + offset))
            q("INSERT INTO sg_ocr_jobs(id,owner,fingerprint,filename,kind,payload,state,created,expires,lease,attempts,charged) "
              "VALUES (?,?,?,?,?,?,'running',?,?,?,1,1)",
              (job, admin.owner, job, "synthetic.txt", "invoice", "ZGVtbw==", now - 900, now + 900, now - 10))

        def readback():
            with db.transaction() as q:
                pages = q("SELECT day,pages FROM sg_usage WHERE bucket=? ORDER BY day", (admin.owner,)).fetchall()
                state = q("SELECT charged,state,attempts,payload FROM sg_ocr_jobs WHERE id=? AND owner=?",
                          (job, admin.owner)).fetchone()
                tokens = q("SELECT digest FROM sg_logins WHERE account IN (?,?)", (op.actor, cash.actor)).fetchall()
            return pages, state, {row[0] for row in tokens}

        def check_sessions():
            assert not db.resolve(expired).company and not db.resolve(revoked).company
            assert db.resolve(active).actor == op.actor

        def synthetic(filename, payload, kind, *, store):
            store.reserve(1)
            return {"provider": "synthetic"}

        check_sessions()
        before, state, tokens = readback()
        assert before[0][1] == 1 and state[:3] == (1, "running", 1) and len(tokens) == 3
        report = ops_v54.recover_jobs_and_cleanup(admin, now_override=now)
        assert report["resurrected_sessions"] == report["duplicate_charges_incurred"] == 0
        assert readback() == (before, (1, "failed", 1, "ZGVtbw=="), {_digest(active)})
        jobs.retry(op, job)
        monkeypatch.setattr(ingest_api, "extract_document", synthetic)
        assert jobs.process_one(db)
        assert readback() == (before, (1, "done", 2, None), {_digest(active)})
        check_sessions()
        denied(409, jobs.retry, op, job)
    finally:
        db.close()


def test_http_statement_access_and_role_change(live_app, monkeypatch):
    import secrets
    import time
    from urllib.error import HTTPError
    from urllib.request import ProxyHandler, Request, build_opener
    from spendguard.app.workspace import _digest

    url = os.getenv("SG_TEST_DATABASE_URL")
    if not url:
        pytest.skip("requires isolated PostgreSQL sessions")
    state, base = live_app
    db = Database(url)
    monkeypatch.setattr(state, "database", db)
    try:
        users = story(db)
        saved = statement(users)
        tokens = [secrets.token_urlsafe(32) for _ in users]
        with db.transaction() as q:
            for token, user in zip(tokens, users):
                q("INSERT INTO sg_logins(digest,account,expires) VALUES (?,?,?)",
                  (_digest(token), user.actor, int(time.time()) + 180))

        def send(index, path, data=None):
            req = Request(base + "/api/" + path, data=json.dumps(data).encode() if data else None,
                          headers={"Cookie": "sg_workspace=" + tokens[index], "Content-Type": "application/json"})
            try:
                with build_opener(ProxyHandler({})).open(req, timeout=12) as response:
                    return response.status, json.load(response)
            except HTTPError as exc:
                return exc.code, {}

        live = f"accounting/statements?ledger_id=TEST&period={saved.qa.period}"
        archive = dict(ledger_id="TEST", lock_book_version=0, period=saved.qa.period,
                       reference="ARCH", idempotency_key="ARCH-REPLAY")
        path = "assistant/qa-workpapers"
        assert send(2, "accounting/statements/archive", archive)[0] == 200
        for index in (1, 4):
            assert send(index, live)[0] == send(index, live + "&version=1")[0] == 403
            assert send(index, "accounting/statements/archive", archive)[0] == 403
            assert send(index, path)[1]["workpapers"] == []
            assert send(index, path + "?version=1")[0] == 403
            assert send(index, path, saved.model_dump(mode="json"))[0] == 403
        assert send(5, live + "&version=1")[1]["saved"]
        assert send(2, path, {**saved.model_dump(mode="json"), "version": 1, "reference": "WP2"})[0] == 200
        team.change(users[0], team.Change(actor=users[2].actor, role="operator", version=1))
        denied(403, assistant.list_qa_workpapers, users[2], version=1)
        denied(403, gl.get_management_statements, users[2], ledger_id="TEST", period=saved.qa.period)
        assert send(2, path + "?version=1")[0] == 403
    finally:
        db.close()


def test_same_size_probe_and_every_request(monkeypatch):
    import test_sg78_capacity_optimization as capacity
    bench = capacity._load_bench()
    result = bench.run_benchmark(suppliers=6, calls_per_round=6)
    assert result["cross_company_isolation_verified"] and result["equal_size_distinct_details"]
    assert result["mutation_probe"]["passed"]
    assert len(set(result["expected_sha256"].values())) == 2
    for row in result["rounds_before"] + result["rounds_after"]:
        assert len(row["samples"]) == 6
        for sample in row["samples"]:
            assert sample["sha256"] == result["expected_sha256"][sample["company"]]

    original = bench._overview
    first = {}

    def mixed(user, optimized):
        if not optimized:
            return original(user, False)
        if not first:
            first["output"] = original(user, True)
        return first["output"]

    monkeypatch.setattr(bench, "_overview", mixed)
    bad = bench.run_benchmark(suppliers=2, calls_per_round=2, concurrency=1)
    assert not bad["cross_company_isolation_verified"] and not bad["parity_verified"]
    assert bad["shared_cross_company_cache_used"] and not bad["optimization_gain_verified"]


@pytest.mark.parametrize("field,value", [
    ("failure_rate", 0.2), ("failures", 1), ("p95_ms", 500), ("p50_ms", 300),
    ("queries_per_call", 9), ("profile_matches", False), ("samples", []),
])
def test_capacity_cannot_ignore_a_bad_round(field, value):
    import test_sg78_capacity_optimization as capacity
    bench = capacity._load_bench()

    def run(n):
        return dict(queries_per_call=n, failures=0, failure_rate=0, p50_ms=n, p95_ms=2*n,
                    profile_matches=True, samples=[dict(company="A", matches=True, queries=n)])

    before = [run(8) for _ in range(3)]
    after = [run(4) for _ in range(3)]
    assert bench._gain_verified(before, after)
    after[2][field] = value
    assert not bench._gain_verified(before, after)
