"""SG-62..69 · Desktop entry, effective grants and statement evidence in an isolated ledger."""
from dataclasses import replace
from datetime import date

import pytest

from payment_story import story
from spendguard.app import accounting as ac, gl_reporting as gl, team
from spendguard.app.workspace import Database, WorkspaceError
from test_sg62_accounting_setup import seed_standard_ledger
from test_sg65_reversal_replay import _draft_review_post
from test_sg66_source_mapping import seed_standard_mappings
from test_web import fetch

LID, PERIOD = "WORK", "2026-06"


@pytest.fixture
def books():
    db = Database()
    try:
        u = story(db)
        ver, _ = seed_standard_mappings(u, LID, seed_standard_ledger(u, LID))
        yield u, ver
    finally:
        db.close()


def submit(u):
    return ac.submit_opening(u[1], ac.OpeningSubmitRequest(
        ledger_id=LID, opening_version=0, period=PERIOD, as_of=date(2026, 6, 2),
        batch_id="OB", reference="first", idempotency_key="internal-key",
        lines=[dict(account_code="1002", side="debit", amount="1000.00"),
               dict(account_code="4001", side="credit", amount="1000.00")]))["event"]


def confirm(u, e):
    return ac.confirm_opening(u[2], ac.OpeningConfirmRequest(
        ledger_id=LID, opening_version=1, opening_id=e["opening_id"], expected_digest=e["digest"],
        reference="second"))


def detail(space):
    return ac.list_ledgers(space, ledger_id=LID)["ledgers"][0]


def reactivate(u, index):
    old = u[index]
    for v, active in [(1, False), (2, True)]:
        team.change(u[0], team.Change(actor=old.actor, version=v, role=old.role, active=active))
    u[index] = replace(old, member_version=3, access=None)


def test_gl_entry_and_guest(live_app):
    _, base = live_app
    assert b'id="glPanel"' in fetch(base, "/enterprise")[2]
    assert b'AccountingUI' in fetch(base, "/accounting.js")[2]
    for path in ["ledgers", "vouchers", "statements", "period-close"]:
        assert fetch(base, "/api/accounting/" + path + "?ledger_id=WORK&period=2026-06")[0] == 403


def test_pending_opening_projection_scoped_and_verifiable(books):
    u, _ = books
    e = submit(u)
    assert "opening_review" not in ac.list_ledgers(u[2])["ledgers"][0]
    assert "opening_review" not in detail(u[5])
    view = detail(u[2])["opening_review"]
    assert view["version"] == 1 and not view["confirmed"]
    assert view["pending"][0]["digest"] == e["digest"]
    assert view["pending"][0]["lines"] == e["lines"]
    assert "internal-key" not in str(view)
    confirm(u, e)
    assert detail(u[2])["opening_review"] == {"version": 2, "confirmed": True, "pending": []}
    other = story(u[0].db)
    seed_standard_ledger(other, LID)
    assert detail(other[2])["opening_review"]["version"] == 0


@pytest.mark.parametrize("index", [1, 2])
def test_pending_opening_requires_current_signers(books, index):
    u, _ = books
    e = submit(u)
    reactivate(u, index)
    with pytest.raises(WorkspaceError) as exc:
        confirm(u, e)
    assert exc.value.status == 403
    assert not ac.get_trial_balance(u[5], ledger_id=LID)["has_confirmed_opening"]
    assert "opening_review" not in detail(u[index])


@pytest.mark.parametrize("archive", [True, False])
def test_close_and_archive_recheck_grants_after_reactivation(books, archive):
    u, _ = books
    reactivate(u, 3)
    data = dict(ledger_id=LID, period=PERIOD, lock_book_version=0, reference="X")
    with pytest.raises(WorkspaceError) as exc:
        if archive:
            gl.archive_management_statements(u[3], gl.StatementArchiveRequest(**data))
        else:
            gl.precheck_period(u[3], gl.PeriodCloseActionRequest(**data))
    assert exc.value.status == 403
    assert gl.get_period_close(u[5], ledger_id=LID, period=PERIOD)["lock_book_version"] == 0


def test_statement_cutoff_excludes_later_opening(books):
    u, _ = books
    confirm(u, submit(u))
    kwargs = dict(ledger_id=LID, period=PERIOD, as_of=date(2026, 6, 1))
    st = gl.get_management_statements(u[5], **kwargs)["statements"]
    assert not st["cashflow_statement"]["computable"] and not st["balance_sheet"]["computable"]
    assert not ac.get_trial_balance(u[5], **kwargs)["has_confirmed_opening"]


def test_accumulated_profit_traces_prior_period_without_changing_current_income(books):
    u, ver = books
    confirm(u, submit(u))
    _draft_review_post(u[1], u[2], u[4], ledger_id=LID, vver=0, coa_ver=ver, period=PERIOD,
                       day=date(2026, 6, 15), src="SALE-A", ref="A", lines=[
                           dict(line_no=1, account_code="1002", debit="10.01", summary="sale"),
                           dict(line_no=2, account_code="6001", credit="10.01", summary="sale")])
    st = gl.get_management_statements(u[5], ledger_id=LID, period="2026-07")["statements"]
    row = next(r for r in st["balance_sheet"]["equity"] if r["account_code"] == "RETAINED-PNL")
    assert row["amount"] == "10.01" and st["income_statement"]["net_profit"] == "0.00"
    assert [(x["source_event_key"], x["line_no"]) for x in row["traces"]] == [("SALE-A", 2)]


def stale_july(u, ver):
    d = ac.create_draft(u[1], ac.VoucherDraftRequest(
        ledger_id=LID, coa_version=ver, voucher_version=0, period="2026-07", voucher_date=date(2026, 7, 3),
        source_event_key="JUL", source_version="v1", reference="A",
        lines=[dict(line_no=1, account_code="6602", department="RD", debit="10", summary="fee"),
               dict(line_no=2, account_code="4001", credit="10", summary="capital")]))
    vid = d["voucher"]["voucher_id"]
    ac.review_voucher(u[2], ac.VoucherReviewRequest(ledger_id=LID, voucher_version=1, voucher_id=vid,
                                                    action="approve", reference="B"))
    gl.record_source_revision(u[1], gl.SourceRevisionSyncRequest(
        ledger_id=LID, mapping_version=1, source_event_key="JUL", new_source_version="v2",
        reference="C", note="source updated"))
    return vid


def test_future_stale_voucher_does_not_block_prior_period(books):
    u, ver = books
    stale_july(u, ver)
    result = gl.reconcile_gl(u[5], ledger_id=LID, period=PERIOD)
    assert result["stale_draft_count"] == result["unposted_draft_count"] == 0


def test_reviewed_stale_draft_can_be_rejected_without_altering_balances(books):
    u, ver = books
    vid = stale_july(u, ver)
    req = ac.VoucherReviewRequest(ledger_id=LID, voucher_version=2, voucher_id=vid, action="reject",
                                  reference="D", note="withdraw for correction")
    with pytest.raises(WorkspaceError):
        ac.review_voucher(u[2], req.model_copy(update={"action": "approve"}))
    assert ac.review_voucher(u[2], req)["voucher"]["status"] == "rejected"
    assert not gl.get_mapping_view(u[2], ledger_id=LID)["stale_vouchers"]
    result = gl.reconcile_gl(u[2], ledger_id=LID, period="2026-07")
    assert result["stale_draft_count"] == result["unposted_draft_count"] == 0
    assert ac.get_trial_balance(u[2], ledger_id=LID)["posted_voucher_count"] == 0


def test_archive_binds_reviewed_snapshot_and_cutoff(books):
    u, ver = books
    confirm(u, submit(u))
    view = dict(ledger_id=LID, period=PERIOD, as_of=date(2026, 6, 14))
    before = gl.get_management_statements(u[2], **view)["statements"]
    _draft_review_post(u[1], u[2], u[4], ledger_id=LID, vver=0, coa_ver=ver, period=PERIOD,
                       day=date(2026, 6, 15), src="SALE", ref="A", lines=[
                           dict(line_no=1, account_code="1002", debit="10.01", summary="sale"),
                           dict(line_no=2, account_code="6001", credit="10.01", summary="sale")])
    req = gl.StatementArchiveRequest(**view, lock_book_version=0, reference="SAVE",
                                     expected_digest=before["statement_digest"], idempotency_key="save")
    with pytest.raises(WorkspaceError) as err:
        gl.archive_management_statements(u[2], req.model_copy(update={"as_of": date(2026, 6, 30)}))
    assert err.value.status == 409
    assert gl.archive_management_statements(u[2], req)["statements"] == before
    assert gl.archive_management_statements(u[2], req)["duplicate"]
    with pytest.raises(WorkspaceError) as err:
        gl.archive_management_statements(u[2], req.model_copy(update={"expected_digest": "0"*64}))
    assert err.value.status == 409
    with u[0].db.transaction() as q:
        saved = gl._load_lock_events(q, u[0].owner, LID)
    assert len(saved) == 1 and not saved[0].posted_voucher_ids


def test_unmapped_items_use_exact_stage_and_kind_and_existing_draft(books):
    from test_p0_accounting import invoices
    u, ver = books
    invoices(u, "INV", "INV-1")
    ac.create_draft(u[1], ac.VoucherDraftRequest(
        ledger_id=LID, coa_version=ver, voucher_version=0, period=PERIOD, voucher_date=date(2026, 6, 15),
        source_event_key="accrual:payable_invoice:INV-1", source_version="v1", reference="D",
        lines=[dict(line_no=1, account_code="6602", department="RD", debit="100", summary="fee"),
               dict(line_no=2, account_code="2202", counterparty="合成甲", credit="100", summary="AP")]))
    view = gl.get_mapping_view(u[1], ledger_id=LID, period=PERIOD)
    assert [x["economic_event_id"] for x in view["unmapped_sources"]] == ["INV"]
    with pytest.raises(WorkspaceError) as err:
        gl.generate_mapped_draft(u[1], gl.MapSourceToDraftRequest(
            ledger_id=LID, mapping_version=1, voucher_version=1, coa_version=ver, period=PERIOD,
            voucher_date=date(2026, 6, 15), economic_event_id="INV-1", source_kind="payable_invoice",
            source_version="v2", amount="100.00", counterparty="合成甲", department="RD", reference="DUP"))
    assert err.value.status == 409
    assert ac.list_vouchers(u[1], ledger_id=LID)["voucher_version"] == 1


def test_mapping_rule_replacement_invalidates_reviewed_draft(books):
    from test_p0_accounting import invoices
    u, ver = books
    invoices(u, "INV-OLD")
    mapped = gl.generate_mapped_draft(u[1], gl.MapSourceToDraftRequest(
        ledger_id=LID, mapping_version=1, voucher_version=0, coa_version=ver, period=PERIOD,
        voucher_date=date(2026, 6, 15), economic_event_id="INV-OLD", source_kind="payable_invoice",
        source_version="v1", amount="100.00", counterparty="合成甲", department="RD", reference="MAP"))
    vid = mapped["voucher"]["voucher_id"]
    ac.review_voucher(u[2], ac.VoucherReviewRequest(ledger_id=LID, voucher_version=1, voucher_id=vid,
                                                    action="approve", reference="APP"))
    gl.save_mapping_rules(u[0], gl.SaveMappingRulesRequest(ledger_id=LID, mapping_version=2, reference="NEW"))
    pending = gl.get_mapping_view(u[2], ledger_id=LID)["stale_vouchers"]
    assert [v["voucher_id"] for v in pending] == [vid]
    with pytest.raises(WorkspaceError) as err:
        ac.post_voucher(u[4], ac.VoucherPostRequest(ledger_id=LID, voucher_version=2, voucher_id=vid, reference="POST"))
    assert err.value.status == 409
    ac.review_voucher(u[2], ac.VoucherReviewRequest(ledger_id=LID, voucher_version=2, voucher_id=vid,
                                                    action="reject", reference="RJ", note="mapping changed"))
    assert not gl.get_mapping_view(u[2], ledger_id=LID)["stale_vouchers"]


def test_close_counts_each_stale_draft_once(books):
    u, ver = books
    stale_july(u, ver)
    view = gl.reconcile_gl(u[1], ledger_id=LID, period="2026-07")
    assert view["stale_draft_count"] == view["unposted_draft_count"] == 1
    gl.precheck_period(u[1], gl.PeriodCloseActionRequest(
        ledger_id=LID, period="2026-07", lock_book_version=0, reference="TEST"))
    latest = gl.get_period_close(u[1], ledger_id=LID, period="2026-07")["prechecks"][-1]
    assert latest["blocking_count"] == view["blocking_discrepancy_count"] + 1
