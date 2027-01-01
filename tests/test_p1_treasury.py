"""SG-71/72 · 分次结清账面守恒、当时可知快照与事后重述。"""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from decimal import Decimal, localcontext
import json
import os
from threading import Barrier

import pytest

from payment_story import story
from spendguard.app import cashflow, http_models as schema, reconciliation as recon
from spendguard.app import treasury, treasury_v52 as tr
from spendguard.app.workspace import Database, WorkspaceError
from test_sg71_fx_exposures import _add_rate

DAY = date(2026, 6, 1)
NEXT = DAY + timedelta(days=1)


@pytest.fixture
def u():
    db = Database()
    try:
        yield story(db)
    finally:
        db.close()


def recognize(u, amount="0.03", currency="USD", rate="7.600000"):
    _add_rate(u[4], 0, currency, rate, DAY, "v1", "RATE")
    return tr.recognize_fx_exposure(u[4], tr.FxExposureRecognizeRequest(
        version=0, exposure_id="E", direction="cash_holding", source_ref="S",
        counterparty="合成甲", currency=currency, foreign_amount=amount,
        recognized_on=DAY, reference="REC"))["event"]


def settle(u, version, amount="0.01", day=DAY, **options):
    return tr.settle_fx_exposure(u[4], tr.FxExposureSettleRequest(
        version=version, exposure_id="E", settled_foreign_amount=amount,
        settled_on=day, reference="SET", **options))


def view(u, day=DAY):
    return tr.get_fx_exposures(u[5], as_of=day)["exposures"][0]


@pytest.mark.parametrize("sign", ["", "-"])
def test_each_cent_reconciles_with_book_in_both_directions(u, sign):
    rec = recognize(u, sign + "0.03")
    original = Decimal(sign + "0.23")
    assert Decimal(rec["cny_amount"]) == original
    allocated = actual = adjustment = Decimal(0)
    for i, rest in enumerate(("0.15", "0.08", "0.00"), 1):
        ev = settle(u, i, sign + "0.01")["event"]
        row = view(u)
        line = row["settlements"][-1]
        assert Decimal(row["remaining_cny_book_value"]) == Decimal(sign + rest)
        assert row["unrealized_valuation_change_cny"] == row["realized_fx_diff_cny"] == "0.00"
        for field in ("allocated_book_cny", "book_rounding_adjustment_cny", "remaining_book_cny"):
            assert ev[field] == line[field]
        allocated += Decimal(ev["allocated_book_cny"])
        actual += Decimal(ev["cny_amount"])
        adjustment += Decimal(ev["book_rounding_adjustment_cny"])
        assert allocated + Decimal(row["remaining_cny_book_value"]) == original
        assert allocated + adjustment == actual
        assert Decimal(row["book_rounding_adjustment_cny"]) == adjustment
        assert not line["legacy_reconstructed"]
    assert adjustment == Decimal(sign + "0.01")
    assert actual == Decimal(sign + "0.24")
    report = tr.get_fx_exposures(u[5], as_of=DAY)
    assert Decimal(report["total_book_rounding_adjustment_cny"]) == adjustment
    assert report["rounding_adjustment_cny"] == "0.00"


def test_rate_change_separates_realized_fx_and_rounding_and_cutoff(u):
    recognize(u)
    _add_rate(u[4], 1, "USD", "8.500000", NEXT, "v2", "LATER")
    settle(u, 1)
    before = view(u)
    settle(u, 2, day=NEXT)
    settle(u, 3, day=NEXT)
    assert view(u) == before
    row = view(u, NEXT)
    assert row["realized_fx_diff_cny"] == "0.02"
    assert row["book_rounding_adjustment_cny"] == "0.01"
    assert sum(Decimal(e["settled_cny"]) for e in row["settlements"]) == Decimal("0.26")
    assert row["original_cny_book_value"] == "0.23"


def test_zero_minor_unit_and_negative_adjustment(u):
    recognize(u, "3", "JPY", "0.044000")
    for i in range(1, 4):
        settle(u, i, "1")
    row = view(u)
    assert row["remaining_foreign"] == "0"
    assert row["book_rounding_adjustment_cny"] == "-0.01"
    assert row["remaining_cny_book_value"] == "0.00"


def test_large_exact_product_and_full_settlement(u):
    amount, rate = "9999999999999999.99", "999999999.999999"
    with localcontext() as ctx:
        ctx.prec = 50
        exact = Decimal(amount) * Decimal(rate)
    assert Decimal(recognize(u, amount, rate=rate)["exact_cny"]) == exact
    assert Decimal(settle(u, 1, amount)["event"]["exact_cny"]) == exact
    assert view(u)["remaining_cny_book_value"] == "0.00"


def test_settlement_replay_rejects_changed_terms_or_inserting_before_posted_allocation(u):
    recognize(u)
    settle(u, 1, day=NEXT, idempotency_key="S")
    assert settle(u, 1, day=NEXT, idempotency_key="S")["duplicate"]
    for options in [dict(day=DAY, idempotency_key="S"), dict(day=NEXT, idempotency_key="S", pin_rate_id="bad"),
                    dict(day=NEXT, idempotency_key="S", note="changed"), dict(day=DAY)]:
        with pytest.raises(WorkspaceError) as exc:
            settle(u, 2, **options)
        assert exc.value.status == 409
    assert view(u, NEXT)["remaining_foreign"] == "0.02"


def test_unknown_pinned_valuation_does_not_fall_back_to_latest(u):
    recognize(u)
    result = tr.get_fx_exposures(u[5], as_of=DAY, pin_rate_ids={"USD": "missing"})
    assert not result["consolidated_cny_available"]
    assert result["missing_rate_currencies"] == ["USD"]


def race(call):
    barrier = Barrier(2)

    def attempt(idx):
        barrier.wait(timeout=15)
        try:
            call(idx)
        except WorkspaceError as exc:
            return exc.status
        return 200

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(attempt, range(2))) == [200, 409]


def test_two_closing_requests_only_allocate_once(u):
    recognize(u)
    settle(u, 1)
    settle(u, 2)
    race(lambda i: settle(u, 3, idempotency_key=str(i)))
    assert len(view(u)["settlements"]) == 3
    assert view(u)["book_rounding_adjustment_cny"] == "0.01"


def opening(u):
    treasury.register_account(u[4], schema.TreasuryAccountRequest(
        version=0, account_label="基本户", bank_name="合成行", masked_no="****0001",
        operator="cashier", reference="ACC"))
    cashflow.set_opening_balance(u[4], schema.OpeningBalanceRequest(
        version=0, account_label="基本户", as_of=DAY, balance_amount="10000.00",
        balance_timing="start_of_day", operator="cashier", reference="OB"))


def payable(u, ref="LATE", days=2):
    recon.import_open_items(u[1], schema.OpenItemImportRequest(batch_id=ref, items=[
        dict(counterparty="供应商甲", direction="payable", source_type="payment_request",
             source_ref=ref, original_amount="12000.00", issued_on=DAY, due_on=DAY+timedelta(days=days))]))


def bank(u, day):
    recon.import_bank_entries(u[4], schema.BankEntryImportRequest(batch_id="BANK", entries=[
        dict(account_label="基本户", bank_txn_id="TX", direction="outflow", booked_on=day,
             amount="1000.00", counterparty="合成扣款")]))


def create(u, version, weeks=13, day=DAY, **options):
    return tr.create_weekly_forecast(u[4], tr.WeeklyForecastCreateRequest(
        version=version, forecast_as_of=day, horizon_weeks=weeks, reference="WF", **options))["forecast"]


def backtest(u, version=1, **options):
    return tr.backtest_weekly_forecast_view(u[5], tr.WeeklyForecastBacktestRequest(
        forecast_version=version, **options))


def test_replay_does_not_reread_backfilled_sources_even_after_restatement(u, monkeypatch):
    opening(u)
    first = create(u, 0)
    payable(u)
    bank(u, DAY)
    second = create(u, 1)
    assert second["scenarios"] == first["scenarios"]
    assert second["frozen_source_versions"] == first["frozen_source_versions"]
    assert first["knowledge_basis"] == "simulation"
    assert datetime.fromisoformat(first["captured_at"]).tzinfo
    revised = create(u, 2, mode="restated")
    assert revised["knowledge_basis"] == "restated"
    assert revised["scenarios"]["confirmed"]["ending_balance"] == "-3000.00"
    assert revised["knowledge_version"] == 3
    assert revised["frozen_source_versions"]["open_items"] > first["frozen_source_versions"]["open_items"]
    monkeypatch.setattr(tr, "_load_held_requests_in_tx", lambda *a: pytest.fail("read live reports"))
    monkeypatch.setattr(recon, "_load_open_items", lambda *a: pytest.fail("read live payables"))
    replay = create(u, 3)
    assert replay["knowledge_version"] == 1 and replay["version"] == 4
    assert replay["captured_at"] == first["captured_at"]
    assert replay["scenarios"] == first["scenarios"]
    assert replay["forecast_id"] != first["forecast_id"]
    assert tr.list_weekly_forecasts(u[5], version=1)["forecast"] == first


def test_horizon_changes_recompute_totals_only_from_original_projection(u):
    opening(u)
    payable(u, "WK2", 9)
    short = create(u, 0, 1)
    assert "frozen_projection" not in short
    payable(u)
    full = create(u, 1)
    assert full["scenarios"]["confirmed"]["weeks"][0]["ending_balance"] == "10000.00"
    assert full["scenarios"]["expected"]["weeks"][1]["item_refs"] == ["WK2"]
    for s in full["scenarios"].values():
        assert s["total_outflow"] == "12000.00" and s["first_gap_week"] == 2
    cropped = create(u, 2, 1)
    assert cropped["scenarios"] == short["scenarios"]
    for s in cropped["scenarios"].values():
        assert s["first_gap_week"] is None and s["min_balance"] == s["ending_balance"] == "10000.00"
        assert s["total_outflow"] == "0.00" and len(s["weeks"]) == 1
    assert "WK2" not in json.dumps(tr.list_weekly_forecasts(u[5], version=1))


def test_today_capture_and_retrospective_synthetic_backtest_are_distinct(u):
    now = create(u, 0, day=date.today())
    assert now["knowledge_basis"] == "captured"
    create(u, 1)
    bt = backtest(u, 2, actual_weekly_endings={"1": "0.00"})
    assert bt["has_posterior_samples"] and bt["knowledge_basis"] == "simulation"
    assert not bt["contemporaneous"] and not bt["production_accuracy_promised"]


def test_restatement_never_seeds_replay_or_claims_backtest(u):
    opening(u)
    create(u, 0, mode="restated")
    payable(u)
    assert create(u, 1)["knowledge_version"] == 2
    bt = backtest(u, actual_weekly_endings={"1": "0.00"})
    assert not bt["has_posterior_samples"] and "mean_abs_balance_error" not in bt
    assert bt["knowledge_basis"] == "restated" and len(bt["scenario_spreads"]) == 13


def test_no_bank_observation_is_not_a_posterior_sample(u):
    opening(u)
    create(u, 0)
    end = DAY + timedelta(days=20)
    assert not backtest(u, derive_from_bank_as_of=end)["has_posterior_samples"]
    bank(u, NEXT)
    measured = backtest(u, derive_from_bank_as_of=end)
    assert measured["evaluated_weeks"] == 1
    assert measured["weekly_backtest"][0]["actual_ending"] == "9000.00"
    assert not backtest(u, derive_from_bank_as_of=NEXT)["has_posterior_samples"]


@pytest.mark.parametrize("values", [{"01": "1.00", "1": "2.00"}, {"1": "0.001"}, {"0": "1.00"}])
def test_reject_ambiguous_or_imprecise_actuals(u, values):
    create(u, 0)
    with pytest.raises(WorkspaceError) as exc:
        backtest(u, actual_weekly_endings=values)
    assert exc.value.status == 400


def test_forecast_idempotency_conflict_and_company_isolation(u):
    opening(u)
    first = create(u, 0, idempotency_key="ID")
    assert first == create(u, 0, idempotency_key="ID")
    for changes in [dict(note="changed"), dict(mode="restated")]:
        with pytest.raises(WorkspaceError) as exc:
            create(u, 1, idempotency_key="ID", **changes)
        assert exc.value.status == 409
    other = story(u[0].db)
    assert create(other, 0, idempotency_key="ID")["opening_balance_cny"] == "0.00"
    assert tr.list_weekly_forecasts(u[5])["version"] == 1


def test_concurrent_same_day_first_forecast_has_single_anchor(u):
    race(lambda i: create(u, 0, idempotency_key=str(i)))
    payable(u)
    assert create(u, 1)["knowledge_version"] == 1
    assert create(u, 2)["scenarios"]["confirmed"]["ending_balance"] == "0.00"


def test_old_settlements_rebuild_without_rewriting_and_corruption_blocks_append(u):
    recognize(u)
    first = settle(u, 1)["event"]
    second = settle(u, 2)["event"]
    legacy = story(u[0].db)
    _add_rate(legacy[4], 0, "USD", "7.600000", DAY, "v1", "RATE")
    with u[0].db.transaction() as q:
        rec = tr._load_exposures(q, u[0].owner)[0].model_dump(mode="json")
        old_rows = []
        for event in (rec, first, second):
            for key in ("requested_rate_id", "allocated_book_cny", "remaining_book_cny", "book_rounding_adjustment_cny"):
                event.pop(key)
            body = json.dumps(event)
            old_rows.append(body)
            q("INSERT INTO sg_fx_exposures(owner,version,body) VALUES (?,?,?)",
              (legacy[0].owner, event["version"], body))
    prev = view(legacy)
    assert prev["remaining_cny_book_value"] == "0.08"
    assert all(line["legacy_reconstructed"] for line in prev["settlements"])
    settle(legacy, 3)
    assert view(legacy)["book_rounding_adjustment_cny"] == "0.01"
    with u[0].db.transaction() as q:
        rows = q("SELECT body FROM sg_fx_exposures WHERE owner=? ORDER BY version", (legacy[0].owner,)).fetchall()
        assert [row[0] for row in rows[:3]] == old_rows
        corrupt = json.loads(rows[3][0])
        corrupt["allocated_book_cny"] = "0.07"
        q("INSERT INTO sg_fx_exposures(owner,version,body) VALUES (?,?,?)",
          (u[0].owner, 4, json.dumps(corrupt)))
    with pytest.raises(WorkspaceError) as exc:
        view(u)
    assert exc.value.status == 409
    with pytest.raises(WorkspaceError) as exc:
        settle(u, 4)
    assert exc.value.status == 409


def test_legacy_forecast_without_capture_time_is_never_backfilled_or_scored(u):
    legacy = story(u[0].db)
    old = create(u, 0, 1)
    for key in ("captured_at", "knowledge_version", "knowledge_basis", "held_snapshot_sha256"):
        old.pop(key)
    raw = json.dumps(old)
    with u[0].db.transaction() as q:
        q("INSERT INTO sg_rolling_forecasts(owner,version,body) VALUES (?,?,?)", (legacy[0].owner, 1, raw))
    payable(legacy)
    replay = create(legacy, 1, 1)
    assert replay["knowledge_basis"] == "legacy_unknown" and replay["captured_at"] is None
    assert replay["scenarios"] == old["scenarios"]
    assert not backtest(legacy, 2, actual_weekly_endings={"1": "0.00"})["has_posterior_samples"]
    with pytest.raises(WorkspaceError) as exc:
        create(legacy, 2, 13)
    assert exc.value.status == 409
    assert create(legacy, 2, mode="restated")["scenarios"]["expected"]["ending_balance"] == "-12000.00"
    with u[0].db.transaction() as q:
        assert q("SELECT body FROM sg_rolling_forecasts WHERE owner=? AND version=1",
                 (legacy[0].owner,)).fetchone()[0] == raw


def test_unchanged_bank_day_and_ambiguous_sources_are_not_samples(u):
    opening(u)
    bank(u, DAY)
    create(u, 0)
    end = DAY + timedelta(days=13)
    assert not backtest(u, derive_from_bank_as_of=end)["has_posterior_samples"]
    with pytest.raises(WorkspaceError) as exc:
        backtest(u, actual_weekly_endings={"1": "1.00"}, derive_from_bank_as_of=end)
    assert exc.value.status == 400


def test_reject_unsupported_forecast_horizon_without_inserting(u):
    with pytest.raises(WorkspaceError) as exc:
        create(u, 0, 14)
    assert exc.value.status == 400
    assert tr.list_weekly_forecasts(u[5])["version"] == 0


def test_stale_cashier_cannot_settle_or_freeze(u):
    from dataclasses import replace

    recognize(u)
    stale = list(u)
    stale[4] = replace(u[4], member_version=99)
    for call in (lambda: settle(stale, 1), lambda: create(stale, 0)):
        with pytest.raises(WorkspaceError) as exc:
            call()
        assert exc.value.status == 403
    assert not view(u)["settlements"]
    assert tr.list_weekly_forecasts(u[5])["version"] == 0


@pytest.fixture
def signed_company():
    # SQLite 只提供访客模式，企业登录会话从隔离 PG 读取。
    url = os.getenv("SG_TEST_DATABASE_URL")
    if not url:
        pytest.skip("企业 HTTP 需要隔离 PostgreSQL")
    store = Database(url)
    try:
        yield story(store)
    finally:
        store.close()


def test_http_forecast_replay_restatement_and_settlement(signed_company, live_app, monkeypatch):
    u = signed_company
    import secrets
    import time
    from urllib.error import HTTPError
    from urllib.request import ProxyHandler, Request, build_opener
    from spendguard.app.workspace import _digest

    state, base = live_app
    store = u[0].db
    monkeypatch.setattr(state, "database", store)

    def send(actor, path, body=None):
        session = secrets.token_urlsafe(32)
        with store.transaction() as q:
            q("INSERT INTO sg_logins(digest,account,expires) VALUES (?,?,?)",
              (_digest(session), actor.actor, int(time.time()) + 120))
        req = Request(base + "/api/" + path, data=json.dumps(body).encode() if body else None,
                      headers={"Cookie": "sg_workspace=" + session, "Content-Type": "application/json"})
        try:
            with build_opener(ProxyHandler({})).open(req, timeout=12) as response:
                return response.status, json.load(response)
        except HTTPError as err:
            return err.code, {}

    opening(u)
    wf = "cashflow/weekly-forecasts"
    data = dict(version=0, forecast_as_of=str(DAY), horizon_weeks=1, reference="HTTP")
    assert send(u[1], wf, data)[0] == 403
    status, first = send(u[4], wf, data)
    assert status == 200 and "frozen_projection" not in first["forecast"]
    payable(u)
    assert send(u[4], wf, dict(data, version=1))[1]["forecast"]["scenarios"] == first["forecast"]["scenarios"]
    assert send(u[4], wf, dict(data, version=2, mode="restated"))[1]["forecast"]["knowledge_basis"] == "restated"
    assert send(u[5], wf + "?version=1")[1]["forecast"] == first["forecast"]
    assert send(story(store)[5], wf + "?version=1")[0] == 404
    recognize(u)
    for i in range(1, 4):
        status, res = send(u[4], "fx/exposures/settle", dict(version=i, exposure_id="E",
                           settled_foreign_amount="0.01", settled_on=str(DAY), reference="HTTP"))
        assert status == 200 and res["event"]["actor"] == u[4].actor
    report = send(u[5], "fx/exposures?as_of=" + str(DAY))[1]
    assert report["total_book_rounding_adjustment_cny"] == "0.01"
