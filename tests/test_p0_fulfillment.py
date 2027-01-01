"""SG-54/58/61 付款限额和流水互斥的独立回归。"""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
import os
from threading import Barrier

import pytest

from payment_story import story, TODAY
import test_sg54_line_match as lm
import test_sg58_payment_settlements as st
from spendguard.app import settlements, treasury
from spendguard.app.workspace import Database, WorkspaceError


@pytest.mark.parametrize("prior_key", [None, "", "UNKNOWN"])
def test_partial_requires_invoice_lines_and_known_prior(prior_key):
    po = lm.LineItem(line_no=1, line_id="PO-1", sku="A", unit="台",
                     quantity=Decimal(10), unit_price=lm.Money.of("100.00"))
    gr = lm.ReceiptLine(line_no=1, line_id="GR-A", po_line_id="PO-1", sku="A", unit="台",
                        qty_ordered=Decimal(10), qty_received=Decimal(1))
    invoice = po.model_copy(update={"quantity": Decimal(1), "po_line_id": "PO-1"})
    prior = () if prior_key is None else (lm.PriorFulfillment(
        receipt_line_key="OLD:1", po_line_key=prior_key or None, quantity=Decimal(10), request_no="OLD"),)
    ds = lm._build_ds(po_lines=(po,), gr_lines=(gr,), inv_lines=(invoice,) if prior else (),
                      inv_total="100.00" if prior else "1000.00",
                      allow_partial_fulfillment=True, prior_fulfillments=prior)
    result = lm.evaluate(ds, lm.History(available=True))
    assert not result.can_pay
    assert any(f.code == "qty_mismatch" and f.disposition.value == "manual" for f in result.findings)


def setup_cash(db):
    cash = story(db)[4]
    for i, name in enumerate(("甲户", "乙户")):
        treasury.register_account(cash, st.schema.TreasuryAccountRequest(
            version=i, account_label=name, bank_name="合成行", masked_no="****000"+str(i+1),
            operator="cash", reference=f"A-{i}"))
    out = st._import_bank(cash, "OUT-01", "10000.00")
    inc = st._import_bank(cash, "IN-01", "10000.00", direction="inflow", account="乙户")
    order = settlements.SettlementCreateRequest(
        version=0, legs=(dict(contract_no="DEMO-C01", request_no="OLD", bank_entry_id=out,
                              amount="0.01"),), settled_on=TODAY, reference="S-01")
    transfer = st.schema.InternalTransferRequest(
        version=0, from_account_label="甲户", to_account_label="乙户", transfer_date=TODAY,
        outflow_bank_entry_id=out, inflow_bank_entry_id=inc, operator="cash", reference="T-01")
    return cash, order, transfer


def test_settlement_blocks_transfer_until_reversed():
    db = Database()
    try:
        cash, order, transfer = setup_cash(db)
        settlements.settle(cash, order)
        with pytest.raises(WorkspaceError) as err:
            treasury.record_transfer(cash, transfer)
        assert err.value.status == 409
        original = settlements.read(cash).events[0]
        settlements.reverse(cash, settlements.SettlementReverseRequest(
            version=1, settlement_id=original.settlement_id, settled_on=TODAY,
            reference="S-REV", note="撤销错误结算"))
        assert treasury.record_transfer(cash, transfer)["version"] == 1
        assert settlements.summary(cash)["settled_paid"] == "0.00"
    finally:
        db.close()


@pytest.mark.skipif(not os.getenv("SG_TEST_DATABASE_URL"), reason="需隔离 PostgreSQL")
def test_pg_settlement_vs_transfer_one_winner():
    db = Database(os.environ["SG_TEST_DATABASE_URL"])
    try:
        cash, order, transfer = setup_cash(db)
        ready = Barrier(2)
        def run(pair):
            ready.wait(timeout=10)
            try:
                pair[0](cash, pair[1])
                return 200
            except WorkspaceError as exc:
                return exc.status

        with ThreadPoolExecutor(2) as pool:
            statuses = list(pool.map(run, [(settlements.settle, order), (treasury.record_transfer, transfer)]))
        assert sorted(statuses) == [200, 409]
        assert settlements.read(cash).version + treasury.list_transfers(cash)["version"] == 1
    finally:
        db.close()


def test_release_day_blocks_backdating_and_preserves_history(monkeypatch):
    db = Database()
    try:
        cash, order, transfer = setup_cash(db)
        settlements.settle(cash, order)
        original = settlements.read(cash).events[0]
        tomorrow = TODAY + timedelta(days=1)

        class NextDay(settlements.date):
            @classmethod
            def today(cls):
                return tomorrow

        monkeypatch.setattr(settlements, "date", NextDay)
        settlements.reverse(cash, settlements.SettlementReverseRequest(
            version=1, settlement_id=original.settlement_id, settled_on=tomorrow,
            reference="S-REV", note="次日撤销结算"))
        with pytest.raises(WorkspaceError) as conflict:
            treasury.record_transfer(cash, transfer)
        assert conflict.value.status == 409
        treasury.record_transfer(cash, transfer.model_copy(update={"transfer_date":tomorrow}))
        assert not treasury.list_transfers(cash, as_of=TODAY)["paired_transfers"]
        assert len(treasury.list_transfers(cash, as_of=tomorrow)["paired_transfers"]) == 1
        book = settlements.read(cash)
        assert book.through(TODAY).settled_for_bank(transfer.outflow_bank_entry_id) == Decimal("0.01")
        assert book.through(tomorrow).settled_for_bank(transfer.outflow_bank_entry_id) == Decimal("0.00")
    finally:
        db.close()


@pytest.mark.parametrize("invoice_detail", [True, False])
def test_explicit_partial_without_receipts_cannot_use_waiver(invoice_detail):
    po = lm.LineItem(line_no=1, line_id="PO-1", sku="A", unit="台",
                     quantity=Decimal(10), unit_price=lm.Money.of("100.00"))
    ds = lm._build_ds(po_lines=(po,), gr_lines=None, inv_lines=(po,) if invoice_detail else (),
                      inv_total="1000.00", allow_partial_fulfillment=True)
    term = lm.PaymentTerm(seq=1, ratio=Decimal(1), trigger=lm.PaymentTrigger.INVOICE)
    contract = ds.contract.model_copy(update={"requires_acceptance":False, "payment_terms":(term,)})
    doc = ds.model_copy(update={"contract":contract})
    doc = lm.DocumentSet.model_validate_json(doc.model_dump_json())
    result = lm.evaluate(doc, lm.History(available=True))
    assert not result.can_pay
    assert any(f.code == "qty_mismatch" and f.disposition.value == "manual" for f in result.findings)
    legacy = doc.model_copy(update={"allow_partial_fulfillment":False})
    assert lm.evaluate(legacy, lm.History(available=True)).can_pay
