"""SG-66..68 来源真实性、双向对账、期间门禁。"""
from datetime import date
import pytest

from payment_story import story
from test_sg62_accounting_setup import seed_standard_ledger
from test_sg65_reversal_replay import _draft_review_post
from test_sg66_source_mapping import seed_standard_mappings
from spendguard.app import accounting as ac, gl_reporting as gl, reconciliation as recon, http_models as schema
from spendguard.app.workspace import Database, WorkspaceError

LID = "P0-GL"
PERIOD = "2026-06"
DAY = date(2026, 6, 15)


@pytest.fixture
def ledger():
    db = Database()
    try:
        users = story(db)
        yield users, seed_standard_ledger(users, LID)
    finally:
        db.close()


def invoices(users, *refs):
    recon.import_open_items(users[1], schema.OpenItemImportRequest(
        batch_id="B-AP", items=[dict(counterparty="合成甲", direction="payable",
            source_type="invoice", source_ref=r, original_amount="100.00",
            issued_on=DAY, due_on=DAY) for r in refs]))


def close(version=0, **kw):
    return gl.PeriodCloseActionRequest(ledger_id=LID, period=PERIOD, reference=f"CL-{version}",
                                       lock_book_version=version, **kw)


def post(users, ver, ref, *, debit=False, vver=0):
    dr, cr = ("credit", "debit") if debit else ("debit", "credit")
    _draft_review_post(users[1], users[2], users[4], ledger_id=LID, vver=vver, coa_ver=ver,
        period=PERIOD, day=DAY, src=ref, ref="DOC-"+str(vver),
        lines=(dict(line_no=1, account_code="6602", department="RD", summary="费用", **{dr:"100.00"}),
               dict(line_no=2, account_code="2202", counterparty="合成甲", summary="应付 INV-1", **{cr:"100.00"})))


@pytest.mark.parametrize("changed", [dict(economic_event_id="MISSING"), dict(amount="100.01"),
                                     dict(counterparty="乙"), dict(source_version="v9"),
                                     dict(source_kind="receivable_invoice"), dict(business_stage="unknown")])
def test_mapping_needs_current_verified_source(ledger, changed):
    u, ver = ledger
    ver, mv = seed_standard_mappings(u, LID, ver)
    invoices(u, "INV-1")
    body = gl.MapSourceToDraftRequest(ledger_id=LID, mapping_version=mv, voucher_version=0,
        coa_version=ver, period=PERIOD, voucher_date=DAY, economic_event_id="INV-1",
        source_kind="payable_invoice", source_version="v1", amount="100.00",
        counterparty="合成甲", department="RD", reference="MAP-1")
    with pytest.raises(WorkspaceError) as err:
        gl.generate_mapped_draft(u[1], body.model_copy(update=changed))
    assert err.value.status == 409
    assert ac.list_vouchers(u[5], ledger_id=LID)["vouchers"] == []


def test_prefix_or_summary_never_covers_another_source(ledger):
    u, ver = ledger
    invoices(u, "INV-1", "INV-10")
    post(u, ver, "accrual:payable_invoice:INV-10")
    r = gl.reconcile_gl(u[5], ledger_id=LID, period=PERIOD)
    assert r["domain_summary"]["payables"]["net_diff"] == "100.00"
    assert [(d["source_ref"], d["signed_diff"]) for d in r["discrepancies"]
            if d["blocking"]] == [("INV-1", "100.00")]
    with pytest.raises(WorkspaceError):
        gl.lock_period(u[3], close())


def test_orphan_gl_entries_block_even_if_net_zero(ledger):
    u, ver = ledger
    post(u, ver, "A")
    first = gl.reconcile_gl(u[5], ledger_id=LID, period=PERIOD)
    assert first["blocking_gross_abs_diff"] == "100.00"
    post(u, ver, "B", debit=True, vver=3)
    r = gl.reconcile_gl(u[5], ledger_id=LID, period=PERIOD)
    assert r["blocking_discrepancy_count"] == 2 and r["blocking_gross_abs_diff"] == "200.00"
    assert r["blocking_net_signed_diff"] == "0.00"
    with pytest.raises(WorkspaceError):
        gl.submit_period_close(u[1], close())


def test_status_route_cannot_close_or_reopen_without_controls(ledger):
    u, ver = ledger
    req = ac.PeriodStatusRequest(ledger_id=LID, version=ver, period=PERIOD,
                                 status="closed", reference="LEGACY")
    with pytest.raises(WorkspaceError) as rejected:
        ac.set_period_status(u[3], req)
    assert rejected.value.status == 409
    gl.precheck_period(u[1], close())
    gl.submit_period_close(u[1], close(1))
    locked = gl.lock_period(u[3], close(2))
    with pytest.raises(WorkspaceError) as forbidden:
        ac.set_period_status(u[3], req.model_copy(update={"status":"open","version":locked["ledger_version"]}))
    assert forbidden.value.status == 409
    assert gl.get_period_close(u[5], ledger_id=LID, period=PERIOD)["period_status"] == "closed"


def test_lock_rejects_truncated_cutoff(ledger):
    u, ver = ledger
    gl.precheck_period(u[1], close())
    gl.submit_period_close(u[1], close(1))
    invoices(u, "INV-LATE")
    with pytest.raises(WorkspaceError) as rejected:
        gl.lock_period(u[3], close(2, as_of=date(2026,6,1)))
    assert rejected.value.status == 409
    assert gl.get_period_close(u[5], ledger_id=LID, period=PERIOD)["period_status"] == "open"


def test_legacy_controls_share_ledger_and_support_safe_retry(ledger):
    u, ver = ledger
    ac.set_grant(u[0], ac.AccountingGrantRequest(ledger_id=LID, version=ver, actor=u[2].actor,
                 capabilities=("review_voucher", "close_period"), reference="ADD-REVIEWER"))
    req = ac.PeriodStatusRequest(ledger_id=LID, version=ver+1, period=PERIOD, status="closed",
                                 reference="LOCK-OLD", idempotency_key="ID-LOCK")
    with pytest.raises(WorkspaceError):
        gl.submit_period_close(u[1], close())
    gl.precheck_period(u[1], close())
    gl.submit_period_close(u[1], close(1))
    assert ac.set_period_status(u[3], req)["duplicate"] is False
    assert ac.set_period_status(u[3], req)["duplicate"] is True
    reopen = req.model_copy(update={"version":ver+2, "status":"open", "note":"独立复核",
                                     "reference":"REOPEN-OLD", "idempotency_key":"ID-OPEN"})
    with pytest.raises(WorkspaceError) as denied:
        ac.set_period_status(u[3], reopen)
    assert denied.value.status == 403
    assert ac.set_period_status(u[2], reopen)["duplicate"] is False
    assert ac.set_period_status(u[2], reopen)["duplicate"] is True
    info = gl.get_period_close(u[5], ledger_id=LID, period=PERIOD)
    assert info["period_status"] == "open" and info["stage"] == "reopened"


@pytest.mark.parametrize("preview", [True, False])
def test_verified_invoice_can_post_but_cannot_prove_a_payment(ledger, preview):
    u, ver = ledger
    ver, mv = seed_standard_mappings(u, LID, ver)
    invoices(u, "INV-1")
    body = gl.MapSourceToDraftRequest(ledger_id=LID, mapping_version=mv, voucher_version=0,
        coa_version=ver, period=PERIOD, voucher_date=DAY, economic_event_id="INV-1",
        source_kind="payment_settlement" if preview else "payable_invoice",
        source_version="s1" if preview else "v1", amount="100.00",
        counterparty="合成甲", department="RD", reference="MAP-1", idempotency_key="ID-MAP")
    result = gl.generate_mapped_draft(u[1], body)
    assert result["source_verified"] is not preview
    assert gl.generate_mapped_draft(u[1], body)["duplicate"]
    with pytest.raises(WorkspaceError):
        gl.generate_mapped_draft(u[1], body.model_copy(update={"amount":"100.01"}))
    vid = result["voucher"]["voucher_id"]
    ac.review_voucher(u[2], ac.VoucherReviewRequest(ledger_id=LID, voucher_version=1,
                      voucher_id=vid, action="approve", reference="R"))
    request = ac.VoucherPostRequest(ledger_id=LID, voucher_version=2, voucher_id=vid, reference="P")
    if preview:
        with pytest.raises(WorkspaceError) as err:
            ac.post_voucher(u[4], request)
        assert err.value.status == 409
    else:
        ac.post_voucher(u[4], request)
        assert gl.reconcile_gl(u[5], ledger_id=LID, period=PERIOD)["blocking_discrepancy_count"] == 0
        gl.precheck_period(u[1], close())
        gl.submit_period_close(u[1], close(1))
        assert gl.lock_period(u[3], close(2))["stage"] == "locked"
