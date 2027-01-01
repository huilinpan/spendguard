"""跨模块独立反例。全为合成数据，金额以元计。"""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from decimal import Decimal
import os
import secrets

import pytest
from pydantic import ValidationError

from spendguard.agent.governance import (
    Capability, CapabilityDenied, CapabilitySet, Governor, ManualTakeover, sanitize_public_trace,
)
from spendguard.agent.harness import ToolRegistry, ToolSpec
from spendguard.agents.independent_review import GovernedReviewPipeline
from spendguard.app import budgets, http_models as api, ingest_api, ledger, metrics, obligations, reconciliation
from spendguard.app.workspace import Database, Workspace, WorkspaceError
from spendguard.contracts import Money
from spendguard.contracts.cashflow import CashflowBook, OpeningBalanceSnapshot
from spendguard.contracts.receivables import ReceivablesBook
from spendguard.contracts.reconciliation import (
    Allocation, AllocationBook, BankEntry, BankEntryBook, OpenItem,
    OpenItemBook, ReconciliationDecisionBook,
)
from spendguard.match.budget import review_budget
from spendguard.match.budget_variance import build_budget_variance
from spendguard.match.cashflow import build_cashflow_forecast
from spendguard.match.closing import build_month_end_close
from spendguard.match.receivables import build_receivables_aging
from test_budgets import _alloc_req, _ds, _mut_req, _upload_five_docs
from test_governed_independent_review import _sample_bundle
from test_obligations import _submit_main

DAY = date(2026, 6, 30)
NEXT = DAY + timedelta(days=1)


@pytest.fixture
def tenant():
    db = Database()
    try:
        yield Workspace(db, "audit-test", "合成甲")
    finally:
        db.close()


@pytest.mark.parametrize("bad", ["10.005", "1e500", "10000000000000000.01"])
def test_invalid_money_rejected_before_rounding(bad):
    with pytest.raises(ValidationError):
        _alloc_req(limit=bad)
    with pytest.raises(ValidationError):
        _submit_main(total_amount=bad)


def test_distinct_contract_cannot_consume_another_hold(tenant):
    budgets.allocate(tenant, _alloc_req(limit="100"), as_of=DAY)
    budgets.mutate(tenant, _mut_req(1, amount="90"), action="reserve", as_of=DAY)
    ds = _ds(requested="90", request_no="REQ-01", as_of=DAY)
    assert ds.contract.contract_no != "DEMO-C01"
    assert not review_budget(ds, budgets.read(tenant)).passed


@pytest.mark.parametrize("action", ["commit", "release"])
def test_cannot_change_another_contract_budget(tenant, action):
    budgets.allocate(tenant, _alloc_req(limit="100"), as_of=DAY)
    budgets.mutate(tenant, _mut_req(1, amount="90"), action="reserve", as_of=DAY)
    other = _mut_req(2, amount=None).model_copy(update={"contract_no": "OTHER"})
    with pytest.raises(WorkspaceError):
        budgets.mutate(tenant, other, action=action, as_of=DAY)
    assert budgets.read(tenant).version == 2


def test_separate_budget_holds_and_idempotency(tenant):
    budgets.allocate(tenant, _alloc_req(limit="100"), as_of=DAY)
    budgets.mutate(tenant, _mut_req(1, amount="40", idem="a"), action="reserve", as_of=DAY)
    other = _mut_req(2, amount="40", idem="a").model_copy(update={"contract_no": "OTHER"})
    with pytest.raises(WorkspaceError):
        budgets.mutate(tenant, other, action="reserve", as_of=DAY)
    budgets.mutate(tenant, other.model_copy(update={"idempotency_key": "b"}), action="reserve", as_of=DAY)
    assert budgets.read(tenant).balance("BUD-IT").reserved_amount == Money.of("80")
    budgets.mutate(tenant, _mut_req(3, amount=None), action="release", as_of=DAY)
    left, = budgets.read(tenant).balance("BUD-IT").active_requests
    assert left.contract_no == "OTHER"


def test_explicit_budget_cannot_skip_company_limit(tenant):
    budgets.allocate(tenant, _alloc_req(budget_id="ALL", scope_kind="company",
                                       limit="10", department=None), as_of=DAY)
    budgets.allocate(tenant, _alloc_req(1, limit="100"), as_of=DAY)
    result = budgets.read(tenant).check_admission(as_of=DAY, amount=Money.of("90"), request_no="R",
                                                  department="CC-IT-001", budget_ids=("BUD-IT",))
    assert not result.passed
    assert {i.budget_id for i in result.items} == {"BUD-IT", "ALL"}


def test_ledger_reserve_also_holds_budget_once(tenant):
    day = date.today()
    ledger.import_csv(tenant, ledger.Import(version=0, as_of=day.isoformat(), csv_text=ledger.HEADER, complete=True))
    budgets.allocate(tenant, _alloc_req(limit="20000", department="RD"), as_of=day)
    report = ingest_api.audit_bundle(_upload_five_docs(tenant), store=tenant, as_of=day,
                                     budget_ref=api.BudgetBundleRef(department="RD"))
    assert report["can_pay"]
    key = tenant.archive(report)
    ledger.reserve(tenant, key)
    with pytest.raises(WorkspaceError):
        ledger.reserve(tenant, key)
    balance = budgets.read(tenant).balance("BUD-IT")
    assert balance.reserved_amount == Money.of(report["ledger"]["requested"])


def test_revoke_does_not_rewrite_past_obligation(tenant, monkeypatch):
    class ServerDate(date):
        @classmethod
        def today(cls):
            return cls.day

    ServerDate.day = DAY
    monkeypatch.setattr(obligations, "date", ServerDate)
    original = obligations.submit(tenant, _submit_main(), as_of=DAY)
    pid = original["documents"][0]["proposal_id"]
    for v, action, day in [(1, "confirm", DAY), (2, "revoke", NEXT)]:
        ServerDate.day = day
        obligations.decide(tenant, api.ObligationDecision(contract_no="DEMO-C01", version=v,
                           proposal_id=pid, action=action, reviewer="R", reference=action), as_of=day)
    book = obligations.read(tenant, "DEMO-C01")
    assert book.resolve(DAY).has_confirmed_baseline
    assert not book.resolve(NEXT).has_confirmed_baseline


def item(ref="A", *, incoming=False, day=DAY, currency="CNY"):
    return OpenItem(item_id=ref, source_ref=ref, counterparty="合成乙", source_type="invoice",
                    direction="receivable" if incoming else "payable", original_amount=Money.of("100.00", currency),
                    issued_on=day, due_on=day)


def bank():
    return BankEntry(entry_id="B", bank_txn_id="TX", account_label="合成户", direction="outflow",
                     booked_on=DAY, amount=Money.of("100.00"), counterparty="合成乙", batch_id="TEST")


def allocations(day=DAY, reverse=False):
    rec = Allocation(allocation_id="X", bank_entry_id="B", open_item_id="A", amount=Money.of("100"),
                     reviewer="R", reference="AL", decided_on=day)
    rows = [rec]
    if reverse:
        rows.append(Allocation(kind="reverse", reverses_allocation_id="X", bank_entry_id="B",
                               open_item_id="A", amount=rec.amount, reviewer="R", reference="RV", decided_on=NEXT))
    return AllocationBook(version=len(rows), allocations=tuple(rows))


def forecast(items, *, entries=(), alloc=None, **kwargs):
    opening = OpeningBalanceSnapshot(account_label="合成户", as_of=DAY, balance_amount=Decimal("500.00"),
                                     operator="R", reference="OPEN")
    return build_cashflow_forecast(
        CashflowBook(version=1, opening_balances=(opening,)), OpenItemBook(version=len(items), items=items),
        BankEntryBook(version=len(entries), entries=entries), alloc or AllocationBook(version=0),
        ReconciliationDecisionBook(version=0), start_date=DAY, **kwargs)


def test_ambiguous_outflow_cannot_clear_two_invoices():
    snap = forecast([item(), item("B2")], entries=[bank()])
    assert len(snap.unconfirmed_match_pairs) == 2
    balances = {s.match_assumption: s.ending_balance for s in snap.scenarios}
    assert balances == {"assume_matched": Decimal("300"), "assume_unrelated": Decimal("200")}


def test_future_settlement_cannot_erase_payable():
    snap = forecast([item()], entries=[bank()], alloc=allocations(NEXT))
    assert snap.confirmed_payables_removed == 0
    assert snap.has_unconfirmed_match_ambiguity


def test_outside_horizon_collection_not_moved_into_window():
    snap = forecast([item(incoming=True)], ar_collection_on=DAY + timedelta(days=8))
    assert all(s.total_inflow == 0 for s in snap.scenarios)


def test_aging_ignores_future_invoice_and_future_settlement():
    items = OpenItemBook(version=2, items=(item(incoming=True), item("F", incoming=True, day=NEXT)))
    ar = build_receivables_aging(items, allocations(NEXT), ReceivablesBook(version=0), as_of=DAY)
    assert (ar.total_original, ar.total_allocated) == (Money.of("100"), Money.of("0"))


def test_close_not_rewritten_by_next_month_reversal():
    close = build_month_end_close(company="合成甲", period="2026-06", as_of=NEXT,
        open_book=OpenItemBook(version=1, items=(item(),)), bank_book=BankEntryBook(version=1, entries=(bank(),)),
        alloc_book=allocations(reverse=True), dec_book=ReconciliationDecisionBook(version=0),
        ar_book=ReceivablesBook(version=0))
    assert close.unmatched_bank_total.amount == 0
    assert len(close.voucher_drafts) == 1


def test_budget_variance_and_metric_share_cutoff(tenant):
    budgets.allocate(tenant, _alloc_req(limit="100"), as_of=DAY)
    budgets.mutate(tenant, _mut_req(1, amount="60"), action="reserve", as_of=NEXT)
    book = budgets.read(tenant)
    assert build_budget_variance(book, company="合成甲", as_of=DAY).total_available == Money.of("100")
    assert metrics.compute_metric(tenant, "budget_utilization_summary", as_of=DAY).summary_value == 100
    assert metrics.compute_metric(tenant, "budget_utilization_summary", as_of=NEXT).summary_value == 40


def test_confirm_remaining_candidate_after_manual_partial(tenant):
    data = reconciliation.import_open_items(tenant, api.OpenItemImportRequest(batch_id="A", items=[
        api.OpenItemInput(direction="payable", counterparty="合成乙", source_type="invoice",
                          source_ref="I", original_amount="100", issued_on=DAY, due_on=DAY)]))
    banks = reconciliation.import_bank_entries(tenant, api.BankEntryImportRequest(batch_id="B", entries=[
        api.BankEntryInput(account_label="合成户", bank_txn_id=ref, direction="outflow", booked_on=DAY,
                           amount=amount, counterparty="合成乙") for ref, amount in [("T1", "40"), ("T2", "60")]]))
    reconciliation.allocate(tenant, api.AllocationRequest(
        version=0, reviewer="R", reference="A1", decided_on=DAY,
        legs=[api.AllocationLegInput(bank_entry_id=banks["entries"][0]["entry_id"],
                                     open_item_id=data["items"][0]["item_id"], amount="40")]))
    remaining, = reconciliation.list_candidates(tenant, remaining_only=True)["candidates"]
    decision = api.CandidateDecisionRequest(candidate_id=remaining["candidate_id"], version=0,
        action="confirm", reviewer="R", reference="D", decided_on=DAY, idempotency_key="RETRY")
    reconciliation.decide_candidate(tenant, decision)
    assert reconciliation.decide_candidate(tenant, decision)["duplicate"]
    assert reconciliation.get_open_items_view(tenant)["payable_remaining"] == "0.00"


def governor():
    registry = ToolRegistry()
    registry.register(ToolSpec(name="read", description="合成"), lambda: "ok")
    return Governor(registry=registry, capabilities=CapabilitySet([Capability("read_only", frozenset({"read"}))]))


def test_session_capability_cannot_cross_governors():
    g = governor()
    g.issue("read_only")
    with pytest.raises(CapabilityDenied):
        g.call(governor().issue("read_only"), "read")
    assert not g.cost_events


def test_human_takeover_outlives_machine_rollback():
    g = governor()
    token = g.issue("read_only")
    cp = g.checkpoint()
    g.takeover("R")
    g.rollback(cp)
    with pytest.raises(ManualTakeover):
        g.call(token, "read")
    assert not g.commit_snapshot(g.epoch, "ignored")
    g.release("R")
    assert g.call(token, "read") == "ok"


def test_public_trace_excludes_handler_exception_detail():
    g = governor()

    def failed():
        raise ValueError("SYNTHETIC-PRIVATE")

    with pytest.raises(ValueError):
        g.call(g.issue("read_only"), "read", handler=failed)
    assert "SYNTHETIC-PRIVATE" not in str(sanitize_public_trace(g))


def test_unsubstantiated_report_citation_requires_review():
    review = GovernedReviewPipeline(investigator_fn=lambda *args: []).run(_sample_bundle())
    assert review.recheck_count == 1 and not review.final_can_pay


def test_cashflow_never_sums_incompatible_currency_or_account():
    with pytest.raises(ValueError):
        forecast([item(currency="USD")])
    with pytest.raises(ValueError):
        forecast([], entries=[bank().model_copy(update={"account_label": "另一户"})])


def test_unproven_contract_total_cannot_be_confirmed(tenant):
    req = _submit_main(total_amount="999999", source_text="[[PAGE 1]]\n3.1 预付款 100%，合同生效后支付。")
    record = obligations.submit(tenant, req)
    with pytest.raises(WorkspaceError, match="总额"):
        obligations.decide(tenant, api.ObligationDecision(contract_no=req.contract_no, version=1,
            proposal_id=record["documents"][0]["proposal_id"], action="confirm", reviewer="R", reference="REF"))


def test_contract_fraction_not_misread_as_separate_yuan(tenant):
    req = _submit_main(source_text="[[PAGE 1]]\n合同总额1000元\n3.1 预付款为10.005元，签约后支付。")
    with pytest.raises(WorkspaceError, match="金额"):
        obligations.submit(tenant, req)


def test_historical_ledger_keeps_prior_in_flight(tenant):
    from spendguard.app.calendar import build_snapshot

    for version, day, status in [(0, DAY, "在途"), (1, NEXT, "已付")]:
        ledger.import_csv(tenant, ledger.Import(version=version, as_of=day.isoformat(), complete=True,
            csv_text=f"{ledger.HEADER}\nC,R,I,合成乙,{day},{status},120.01"))
    assert build_snapshot(tenant, as_of=DAY).in_flight_amount == Money.of("120.01")
    assert build_snapshot(tenant, as_of=NEXT).in_flight_amount == Money.of("0")


def test_metric_window_excludes_future_invoice_and_later_due(tenant):
    reconciliation.import_open_items(tenant, api.OpenItemImportRequest(batch_id="A", items=[
        api.OpenItemInput(direction="payable", counterparty="合成乙", source_type="invoice",
                          source_ref=str(n), original_amount="100", issued_on=issued, due_on=due)
        for n, (issued, due) in enumerate([(DAY, DAY), (DAY, NEXT), (NEXT, NEXT), (DAY, NEXT + timedelta(days=1))])]))
    assert metrics.compute_metric(tenant, "payable_due_summary", as_of=DAY, horizon_days=2).summary_value == 200


def prepare_reservation(space):
    day = date.today()
    ledger.import_csv(space, ledger.Import(version=0, as_of=day.isoformat(), csv_text=ledger.HEADER, complete=True))
    budgets.allocate(space, _alloc_req(limit="20000", department="RD"), as_of=day)
    budgets.allocate(space, _alloc_req(1, budget_id="ALL", scope_kind="company",
                                       limit="25000", department=None), as_of=day)
    report = ingest_api.audit_bundle(_upload_five_docs(space), store=space, as_of=day,
                                     budget_ref=api.BudgetBundleRef(department="RD"))
    assert report["can_pay"] and len(report["budget_review"]["items"]) == 2
    return space.archive(report), Money.of(report["ledger"]["requested"])


def test_ledger_failure_rolls_back_all_budget_rows(tenant):
    key, _ = prepare_reservation(tenant)
    # 模拟预算预占写入后，账本最终落库失败。
    import sqlite3

    with tenant.db.transaction() as q:
        q("CREATE TRIGGER simulate_failure BEFORE INSERT ON sg_ledgers "
          "BEGIN SELECT RAISE(ABORT, 'simulated'); END")
    with pytest.raises(sqlite3.IntegrityError, match="simulated"):
        ledger.reserve(tenant, key)
    assert budgets.read(tenant).version == 2 and ledger.read(tenant)[0] == 1


@pytest.mark.skipif(not os.getenv("SG_TEST_DATABASE_URL"), reason="需要独立 PostgreSQL")
def test_postgres_concurrent_budget_and_ledger_registration():
    db = Database(os.environ["SG_TEST_DATABASE_URL"], signup="local")
    try:
        token = db.authenticate(dict(company="合成甲", login=secrets.token_hex(8), invite="local",
                                     password=secrets.token_hex(12)), create=True)
        space = db.resolve(token)
        key, expected = prepare_reservation(space)

        def attempt(_):
            try:
                return ledger.reserve(space, key)["version"]
            except WorkspaceError as exc:
                return exc.status

        with ThreadPoolExecutor(2) as pool:
            assert sorted(pool.map(attempt, range(2))) == [2, 409]
        book = budgets.read(db.resolve(token))
        assert book.version == 4
        assert all(book.balance(b).reserved_amount == expected for b in ("ALL", "BUD-IT"))
        assert len(ledger.read(space)[2].records) == 1
    finally:
        db.close()
