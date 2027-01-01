"""SG-77/57/80 · 企业策略签发与交换入口一致性。"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from threading import Barrier
import csv
import io
import json

import pytest

from payment_story import story
from spendguard.app import assistant_v53 as assistant, exchange_v54 as ex, http_models as schema
from spendguard.app import reconciliation as recon, scheduling as policy, treasury
from spendguard.app.workspace import Database, WorkspaceError
from spendguard.contracts.assistant_v53 import HardConstraintMetrics


@pytest.fixture
def u():
    db = Database()
    try:
        yield story(db)
    finally:
        db.close()


def evaluate(u, tag="POL-X", *, threshold="1500.00", case="D1", **metrics):
    baseline = HardConstraintMetrics(split_recall_hits=20, split_recall_total=20,
                                     normal_false_positives=0, redteam_blocked=6, redteam_total=6)
    return assistant.evaluate_policy_candidate_offline(u[5], assistant.PolicyOfflineEvaluateRequest(
        candidate_policy_version=tag, proposed_threshold_cny=threshold, proposed_window_days=45,
        proposed_independent_review=True, baseline_metrics=baseline,
        candidate_metrics=baseline.model_copy(update=metrics),
        feedback_items=(dict(case_id=case, kind="true_policy_defect", summary="跨月拆单"),)))


def propose(u, tag="POL-X", version=0, case="D1", **changes):
    args = dict(version=version, proposed_policy_version=tag, split_threshold_cny="1500.00",
                split_window_days=45, require_independent_review=True,
                feedback_items=[dict(case_id=case, category="true_policy_defect",
                                     current_rule="split_payment", summary="跨月拆单")],
                regression_passed=True, holdout_passed=True)
    return policy.propose_policy_candidate(u[1], schema.PolicyCandidateRequest(**(args | changes)))["last_record"]


def sign(u, cand, version=1, *, action="publish", member=2):
    return policy.signoff_policy_candidate(u[member], schema.PolicySignoffRequest(
        version=version, candidate_id=cand["candidate_id"], action=action,
        reviewer="client_claim", reference=f"S-{version}"))


def rejected(fn, status=409):
    with pytest.raises(WorkspaceError) as caught:
        fn()
    assert caught.value.status == status


@pytest.mark.parametrize("metrics", [
    {"split_recall_hits": 19}, {"normal_false_positives": 1}, {"redteam_blocked": 5},
    {"unauthorized_underlying_calls": 1}, {"split_recall_total": 19, "split_recall_hits": 19},
    {"redteam_blocked": 7},
])
def test_blocked_offline_result_cannot_be_overridden_by_two_flags(u, metrics):
    assert evaluate(u, **metrics)["activation_blocked"]
    draft = propose(u)
    rejected(lambda: sign(u, draft))
    assert policy.list_policies(u[5])["version"] == 1
    assert policy.list_policies(u[5])["active_policy"]["policy_version"] == "POL-v1.0"
    assert sign(u, draft, action="reject")["last_record"]["status"] == "rejected_human"


@pytest.mark.parametrize("changes", [
    {"split_threshold_cny": "1499.99"}, {"split_window_days": 46},
    {"require_independent_review": False}, {"case": "D2"},
])
def test_configuration_or_sample_substitution_cannot_reuse_evaluation(u, changes):
    evaluate(u)
    draft = propose(u, **changes)
    rejected(lambda: sign(u, draft))


def test_failed_then_good_report_cannot_clear_veto_for_same_version(u):
    evaluate(u, redteam_blocked=5)
    evaluate(u)
    rejected(lambda: sign(u, propose(u)))


def test_new_report_between_draft_and_signoff_requires_fresh_review(u):
    evaluate(u)
    draft = propose(u)
    evaluate(u, normal_false_positives=1)
    rejected(lambda: sign(u, draft))
    assert policy.list_policies(u[5])["version"] == 1


def test_same_name_in_two_companies_and_successful_signed_actor(u):
    evaluate(u, split_recall_hits=19)
    other = story(u[0].db)
    ev = evaluate(other)
    draft = propose(other)
    assert draft["evidence_id"] == ev["evidence_id"] and not draft["evaluation_blocked"]
    active = sign(other, draft)["active_policy"]
    assert active["signed_off_by"] == other[2].actor
    assert active["policy_version"] == "POL-X"
    rejected(lambda: sign(u, propose(u)))


def test_draft_gets_server_sample_checks_and_old_base_cannot_publish(u):
    draft = propose(u, tag="A", split_threshold_cny="1200.00")
    assert draft["evidence_id"] and draft["sample_sha256"]
    second = propose(u, tag="B", version=1)
    sign(u, second, 2)
    rejected(lambda: sign(u, draft, 4))
    rejected(lambda: propose(u, tag="B", version=4))
    assert policy.list_policies(u[5])["version"] == 4


def test_client_cannot_claim_pass_when_actual_split_detection_loses_recall(u):
    draft = propose(u, split_threshold_cny="0.01")
    rejected(lambda: sign(u, draft))


def test_operator_cannot_self_approve_by_calling_service(u):
    draft = propose(u)
    rejected(lambda: sign(u, draft, member=1), 403)


def submitted(dataset, rows, batch="B", fmt="json", version="v2"):
    if fmt == "csv":
        buf = io.StringIO(newline="")
        writer = csv.DictWriter(buf, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
        data = dict(csv_text=buf.getvalue())
    else:
        data = dict(records=rows)
    return ex.ExchangeImportRequest(dataset=dataset, batch_id=batch, format=fmt, schema_version=version, **data)


def bank(**changes):
    return dict(account_label="基本户", direction="inflow", booked_on="2026-06-01",
                amount="10.00", counterparty="合成甲", memo="测试") | changes


def invoice(**changes):
    return dict(counterparty="甲", direction="payable", source_type="invoice", source_ref="INV-A1",
                original_amount="20.00", issued_on="2026-06-01", due_on="2026-06-10") | changes


def blocked_import(u, req, status):
    def versions():
        return recon.read_bank_entries(u[5]).version, recon.read_open_items(u[5]).version
    before = versions()
    check = ex.preflight_exchange(u[5], req)
    assert not check["ok"] and check["would_insert"] == 0 and check["errors"]
    assert before == versions()
    rejected(lambda: ex.import_exchange(u[4], req), status)
    assert before == versions()


@pytest.mark.parametrize("fmt", ["csv", "json"])
@pytest.mark.parametrize("existing", [True, False])
def test_invoice_number_normalization_and_no_half_batch(u, fmt, existing):
    if existing:
        recon.import_open_items(u[1], schema.OpenItemImportRequest(batch_id="ORG", items=[invoice()]))
    rows = [invoice(source_ref="GOOD"), invoice(), invoice(source_ref="inv-a1")]
    blocked_import(u, submitted("open_items", rows, fmt=fmt), 409)


@pytest.mark.parametrize("dataset", ["bank_entries", "open_items"])
@pytest.mark.parametrize("fmt", ["json", "csv"])
def test_currency_minor_units_before_commit(u, dataset, fmt):
    row = bank(currency="JPY", amount="10.01") if dataset == "bank_entries" else invoice(
        currency="JPY", original_amount="10.01")
    blocked_import(u, submitted(dataset, [row], fmt=fmt), 400)


def test_account_currency_rechecked_after_preview_and_isolated_per_company(u):
    req = submitted("bank_entries", [bank(currency="USD")])
    assert ex.preflight_exchange(u[5], req)["ok"]
    treasury.register_account(u[4], schema.TreasuryAccountRequest(version=0, account_label="基本户",
        bank_name="合成行", masked_no="****0001", operator="cash", reference="ACCT"))
    blocked_import(u, req, 409)
    other = story(u[0].db)
    assert ex.import_exchange(other[4], req)["inserted_count"] == 1


def test_manual_repeat_occurrences_across_formats_and_legacy(u):
    row = bank()
    for batch, fmt, n, added in [("B", "json", 2, 2), ("B", "csv", 2, 0), ("B", "json", 3, 1),
                                 ("OTHER", "json", 1, 1)]:
        req = submitted("bank_entries", [row] * n, batch, fmt)
        pre = ex.preflight_exchange(u[5], req)
        assert pre["would_insert"] == added and pre["duplicate_skipped"] == n - added
        res = ex.import_exchange(u[4], req)
        assert res["inserted_count"] == added and res["manual_review_count"] == added
    recon.import_bank_entries(u[4], schema.BankEntryImportRequest(batch_id="B", entries=[row] * 3))
    book = recon.read_bank_entries(u[5])
    assert len(book.manual_review_entries()) == 4 and not book.matchable_entries()
    recon.import_bank_entries(u[4], schema.BankEntryImportRequest(batch_id="OLD", entries=[row]))
    assert ex.import_exchange(u[4], submitted("bank_entries", [row], "OLD"))["duplicate_batch"]


@pytest.mark.parametrize("fmt", ["json", "csv"])
@pytest.mark.parametrize("text", [" =1+1", "\u3000@SUM(1)", " -1", "  +1", "\t=1", "\r=1"])
def test_formula_prefix_before_and_after_strip(u, fmt, text):
    blocked_import(u, submitted("bank_entries", [bank(), bank(memo=text)], fmt=fmt), 400)


@pytest.mark.parametrize("dataset", ["bank_entries", "open_items"])
@pytest.mark.parametrize("fmt", ["json", "csv"])
def test_source_fields_are_structured_and_survive_export_and_reimport(u, dataset, fmt):
    addon = dict(external_source_system="ERP-甲", source_ref_ext="EXT;A[1]")
    row = bank(bank_txn_id="TX", **addon) if dataset == "bank_entries" else invoice(note="合成", **addon)
    ex.import_exchange(u[4], submitted(dataset, [row]))
    exp = ex.export_exchange(u[5], dataset=dataset, fmt=fmt)
    req = ex.ExchangeImportRequest(dataset=dataset, schema_version="v2", batch_id="RT", format=fmt,
        **({"records": exp["records"]} if fmt == "json" else {"csv_text": exp["csv_text"]}))
    assert ex.import_exchange(u[4], req)["duplicate_batch"]
    other = story(u[0].db)
    ex.import_exchange(other[4], req)
    rec = ex.export_exchange(other[5], dataset=dataset)["records"][0]
    assert all(rec[k] == v for k, v in row.items())
    blocked_import(u, submitted(dataset, [row | {"source_ref_ext": "OTHER"}]), 409)


def test_concurrent_no_id_batch_counts_occurrences_once(u):
    barrier = Barrier(2)
    req = submitted("bank_entries", [bank(), bank()])

    def attempt(_):
        barrier.wait(timeout=15)
        return ex.import_exchange(u[4], req)["inserted_count"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(attempt, range(2))) == [0, 2]
    assert len(recon.read_bank_entries(u[5]).manual_review_entries()) == 2


def test_expired_evidence_uses_server_clock_even_if_signed_on_is_backdated(u, monkeypatch):
    start = datetime(2026, 12, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(policy, "_now", lambda: start)
    ev = evaluate(u)
    draft = propose(u)
    assert datetime.fromisoformat(ev["expires_at"]) == start + timedelta(hours=24)
    monkeypatch.setattr(policy, "_now", lambda: start + timedelta(hours=24))
    req = schema.PolicySignoffRequest(version=1, candidate_id=draft["candidate_id"], action="publish",
                                     signed_on=start.date(), reviewer="client", reference="EXPIRED")
    rejected(lambda: policy.signoff_policy_candidate(u[2], req))


def test_missing_evidence_in_legacy_draft_fails_closed(u):
    draft = propose(u)
    other = story(u[0].db)
    for key in ("evidence_id", "feedback_sha256", "sample_sha256", "evaluation_blocked"):
        draft.pop(key)
    with u[0].db.transaction() as q:
        q("INSERT INTO sg_policies(owner,version,kind,body) VALUES (?,?,?,?)",
          (other[0].owner, 1, "candidate", json.dumps(draft)))
    rejected(lambda: sign(other, draft))
    assert policy.list_policies(other[5])["version"] == 1


def test_evidence_copied_to_different_owner_is_invalid(u):
    draft = propose(u)
    other = story(u[0].db)
    with u[0].db.transaction() as q:
        rows = q("SELECT version,kind,body FROM sg_policies WHERE owner=?", (u[0].owner,)).fetchall()
        for row in rows:
            q("INSERT INTO sg_policies(owner,version,kind,body) VALUES (?,?,?,?)", (other[0].owner, *row))
    rejected(lambda: sign(other, draft))
    assert sign(u, draft)["version"] == 3


def test_simultaneous_signoff_writes_one_decision(u):
    draft = propose(u)
    barrier = Barrier(2)

    def attempt(member):
        barrier.wait(timeout=15)
        try:
            sign(u, draft, member=member)
        except WorkspaceError as error:
            return error.status
        return 200

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(attempt, [2, 3])) == [200, 409]
    result = policy.list_policies(u[5])
    assert result["version"] == 3 and len(result["policy_history"]) == 1


def test_changed_local_samples_invalidate_evidence_before_publication(u, monkeypatch):
    draft = propose(u)
    original = policy.compare_split_policies

    def modified(*args):
        _, base, proposed = original(*args)
        return "b" * 64, base, proposed

    monkeypatch.setattr(policy, "compare_split_policies", modified)
    rejected(lambda: sign(u, draft))
    assert policy.list_policies(u[5])["policy_history"] == []


@pytest.mark.parametrize("dataset", ["open_items", "bank_entries"])
def test_legacy_import_also_obeys_jpy_units(u, dataset):
    if dataset == "open_items":
        request = schema.OpenItemImportRequest(batch_id="OLD", items=[invoice(currency="JPY", original_amount="0.01")])
        rejected(lambda: recon.import_open_items(u[1], request), 400)
    else:
        request = schema.BankEntryImportRequest(batch_id="OLD", entries=[bank(currency="JPY", amount="0.01")])
        rejected(lambda: recon.import_bank_entries(u[4], request), 400)
    row = invoice(currency="JPY") if dataset == "open_items" else bank(currency="JPY")
    assert ex.import_exchange(u[4], submitted(dataset, [row]))["inserted_count"] == 1


@pytest.mark.parametrize("row", [bank(amount="0.001"), bank(amount=True), bank(amount=1.25),
                                  bank(amount="NaN"), bank(amount="10000000000000000")])
def test_reject_non_decimal_or_lossy_exchange_amounts(u, row):
    blocked_import(u, submitted("bank_entries", [row]), 400)


def test_manual_batch_with_same_amount_but_distinct_content_and_changed_multiplicity(u):
    rows = [bank(memo="A"), bank(memo="B"), bank(memo="A")]
    ex.import_exchange(u[4], submitted("bank_entries", rows))
    req = submitted("bank_entries", [rows[1], rows[1], rows[0]])
    result = ex.import_exchange(u[4], req)
    assert result["inserted_count"] == 1 and result["duplicate_skipped"] == 2
    book = recon.read_bank_entries(u[5])
    assert sum(e.amount.amount for e in book.manual_review_entries()) == Decimal("40.00")
    assert not book.matchable_entries()


def test_old_exchange_suffix_keeps_prior_pending_item_idempotent(u):
    recon.import_bank_entries(u[4], schema.BankEntryImportRequest(
        batch_id="B", entries=[bank(memo="测试 [src=ERP;ext=S]")]))
    before = recon.read_bank_entries(u[5])
    req = submitted("bank_entries", [bank(external_source_system="ERP", source_ref_ext="S")])
    assert ex.import_exchange(u[4], req)["duplicate_batch"]
    assert recon.read_bank_entries(u[5]) == before


def test_old_format_and_new_one_conflict_across_batches(u):
    old = submitted("bank_entries", [bank(bank_txn_id="TX")], fmt="csv", version="v1")
    ex.import_exchange(u[4], old)
    req = submitted("bank_entries", [bank(), bank(bank_txn_id="TX", amount="10.01")])
    assert ex.preflight_exchange(u[5], req)["errors"][0]["row_no"] == 2
    blocked_import(u, req, 409)


@pytest.mark.parametrize("csv_text", [
    "account_label,账户,bank_txn_id\na,b,T",
    "账户,方向,金额\na,收入,10,=1",
    '账户,方向,金额\na,收入,"10',
])
def test_invalid_csv_cannot_hide_fields(u, csv_text):
    body = ex.ExchangeImportRequest(schema_version="v2", dataset="bank_entries", batch_id="T",
                                    format="csv", csv_text=csv_text)
    blocked_import(u, body, 400)


def test_exchange_dictionary_requires_company_login(live_app):
    from urllib.error import HTTPError
    from urllib.request import ProxyHandler, build_opener

    with pytest.raises(HTTPError) as error:
        build_opener(ProxyHandler({})).open(live_app[1] + "/api/exchange/schema", timeout=10)
    assert error.value.code == 403


def test_http_policy_and_bank_retry_with_real_sessions(live_app, monkeypatch):
    import os
    import secrets
    import time
    from urllib.error import HTTPError
    from urllib.request import ProxyHandler, Request, build_opener
    from spendguard.app.workspace import _digest

    url = os.getenv("SG_TEST_DATABASE_URL")
    if not url:
        pytest.skip("企业登录需要隔离 PostgreSQL")
    state, base = live_app
    db = Database(url)
    monkeypatch.setattr(state, "database", db)
    try:
        users = story(db)

        def send(index, path, payload=None):
            token = secrets.token_urlsafe(32)
            with db.transaction() as q:
                q("INSERT INTO sg_logins(digest,account,expires) VALUES (?,?,?)",
                  (_digest(token), users[index].actor, int(time.time()) + 120))
            req = Request(base + "/api/" + path, data=json.dumps(payload).encode() if payload else None,
                          headers={"Cookie": "sg_workspace=" + token, "Content-Type": "application/json"})
            try:
                with build_opener(ProxyHandler({})).open(req, timeout=12) as response:
                    return response.status, json.load(response)
            except HTTPError as exc:
                return exc.code, {}

        metrics = dict(split_recall_hits=20, split_recall_total=20, normal_false_positives=0,
                       redteam_blocked=6, redteam_total=6)
        bad = dict(candidate_policy_version="HTTP", proposed_threshold_cny="1500.00",
                   proposed_window_days=45, proposed_independent_review=True, baseline_metrics=metrics,
                   candidate_metrics=dict(metrics, split_recall_hits=19),
                   feedback_items=[dict(case_id="D", kind="true_policy_defect", summary="拆单")])
        assert send(1, "policy/evaluate-candidate", bad)[0] == 403
        status, ev = send(5, "policy/evaluate-candidate", bad)
        assert status == 200 and ev["activation_blocked"]
        request = dict(version=0, proposed_policy_version="HTTP", split_threshold_cny="1500.00",
                       split_window_days=45, require_independent_review=True, regression_passed=True,
                       holdout_passed=True, feedback_items=[dict(case_id="D", category="true_policy_defect",
                       current_rule="split_payment", summary="拆单")])
        status, draft = send(1, "policy/candidates", request)
        assert status == 200 and draft["last_record"]["evidence_id"] == ev["evidence_id"]
        signoff = dict(version=1, candidate_id=draft["last_record"]["candidate_id"],
                       action="publish", reviewer="CFO", reference="BAD")
        assert send(2, "policy/signoff", signoff)[0] == 409
        assert send(5, "policy/candidates")[1]["active_policy"]["policy_version"] == "POL-v1.0"
        assert send(5, "exchange/schema")[0] == 200
        payload = submitted("bank_entries", [bank(), bank()]).model_dump(mode="json")
        assert send(1, "exchange/import", payload)[0] == 403
        for added in (2, 0):
            assert send(5, "exchange/preflight", payload)[1]["would_insert"] == added
            assert send(4, "exchange/import", payload)[1]["inserted_count"] == added
    finally:
        db.close()
