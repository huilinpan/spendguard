"""SG-57：跨采购与费用的发票生命周期、红冲/退款/反向核销分离与并发防负余额测试。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import os

import pytest

from payment_story import TODAY, archive, configure, story
from spendguard.app import expenses, http_models as schema, invoices, payables, reconciliation as recon
from spendguard.app.workspace import Database, WorkspaceError
from test_supplier_finance import D, SUP, act, allocate, bank, claim, put, receipt


@pytest.fixture
def users():
    db = Database()
    try:
        yield story(db)
    finally:
        db.close()


def test_purchase_invoice_lifecycle_exact_100_01_minus_20_minus_70_eq_10_01(users) -> None:
    """验收核心：原票 100.01，红冲 20.00 后净额 80.01，已核销 70.00 后仅剩 10.01；超额再冲与超额核销均阻断。"""
    op, cashier, auditor = users[1], users[4], users[5]
    put(users, "IN-57", "100.01", TODAY)
    put(users, "CN-57-1", "20.00", TODAY, credit_for="IN-57")
    bank(users)
    allocate(users, "70.00")

    reg = invoices.register(auditor)
    orig = next(r for r in reg["items"] if r["face"]["invoice_no"] == "IN-57")
    lc = orig["lifecycle"]
    assert orig["remaining"] == "80.01"
    assert lc["original_amount"] == "100.01"
    assert lc["credited_amount"] == "20.00"
    assert lc["net_amount"] == "80.01"
    assert lc["allocated_amount"] == "70.00"
    assert lc["reversed_allocation_amount"] == "0.00"
    assert lc["bank_refund_amount"] == "0.00"
    assert lc["remaining_balance"] == "10.01"
    assert lc["lifecycle_state"] == "partial"

    # 超额再冲（10.02 仅超 0.01）-> 必须阻断，余额保持 10.01
    with pytest.raises(WorkspaceError) as exc:
        put(users, "CN-57-OVER", "10.02", TODAY, credit_for="IN-57")
    assert exc.value.status == 409

    # 超额核销（10.02 仅超 0.01）-> 必须阻断
    item_id = recon.read_open_items(cashier).items[0].item_id
    bank_id = recon.read_bank_entries(cashier).entries[0].entry_id
    with pytest.raises(WorkspaceError) as exc2:
        recon.allocate(
            cashier,
            schema.AllocationRequest(
                version=1,
                legs=[dict(bank_entry_id=bank_id, open_item_id=item_id, amount="10.02")],
                reviewer="cash",
                reference="OVER-ALLOC",
                decided_on=TODAY,
            ),
        )
    assert exc2.value.status == 409

    # 精确红冲剩余 10.01 -> 结清 0.00，再冲 0.01 阻断
    put(users, "CN-57-EXACT", "10.01", TODAY, credit_for="IN-57")
    orig_done = next(r for r in invoices.register(auditor)["items"] if r["face"]["invoice_no"] == "IN-57")
    assert orig_done["lifecycle"]["remaining_balance"] == "0.00"
    assert orig_done["lifecycle"]["lifecycle_state"] == "settled"
    assert Decimal(orig_done["lifecycle"]["remaining_balance"]) >= Decimal("0.00")

    with pytest.raises(WorkspaceError):
        put(users, "CN-57-EXTRA", "0.01", TODAY, credit_for="IN-57")


def test_credit_note_bank_refund_and_allocation_reversal_recorded_separately(users) -> None:
    """边界：红冲、银行退款、反向核销三者分别记录、互不混用。"""
    cashier, auditor = users[4], users[5]
    put(users, "IN-SEP", "100.01", TODAY)
    put(users, "CN-SEP", "20.00", TODAY, credit_for="IN-SEP")
    bank(users)
    allocate(users, "70.00")
    # 反向核销 70.00，再核销 60.00
    orig_alloc = recon.read_allocations(cashier).allocations[0]
    recon.reverse_allocation(
        cashier,
        schema.AllocationReverseRequest(
            version=1, allocation_id=orig_alloc.allocation_id,
            reviewer="cash", reference="REV-57", decided_on=TODAY, evidence_note="银行退回重核",
        ),
    )
    item_id = recon.read_open_items(cashier).items[0].item_id
    bank_id = recon.read_bank_entries(cashier).entries[0].entry_id
    recon.allocate(
        cashier,
        schema.AllocationRequest(
            version=2,
            legs=[dict(bank_entry_id=bank_id, open_item_id=item_id, amount="60.00")],
            reviewer="cash", reference="ALLOC-60", decided_on=TODAY,
        ),
    )
    # 登记一笔银行退款回款流水（direction=inflow，摘要含发票号）
    recon.import_bank_entries(
        cashier,
        schema.BankEntryImportRequest(
            batch_id="REFUND-B1",
            entries=[
                dict(
                    account_label="合成基本户",
                    bank_txn_id="TX-REFUND-57",
                    direction="inflow",
                    booked_on=TODAY,
                    amount="5.00",
                    counterparty=SUP,
                    memo="原票 IN-SEP 供应商退款",
                )
            ],
        ),
    )
    row = next(r for r in invoices.register(auditor)["items"] if r["face"]["invoice_no"] == "IN-SEP")
    lc = row["lifecycle"]
    assert lc["credited_amount"] == "20.00"
    assert lc["net_amount"] == "80.01"
    assert lc["allocated_amount"] == "60.00"
    assert lc["reversed_allocation_amount"] == "70.00"
    assert lc["bank_refund_amount"] == "5.00"
    assert lc["remaining_balance"] == "20.01"
    assert len(lc["credit_notes"]) == 1
    assert len(lc["bank_refunds"]) == 1
    assert len(lc["allocations"]) == 3


def test_expense_invoice_credit_withdraw_resubmit_and_cross_purpose_guard(users) -> None:
    """费用票部分红冲 -> 超额拦截 -> 提交撤回 -> 重提登记核销 -> 跨采购与费用重复用票阻断。"""
    configure(users)
    op, first, second, cashier, auditor = users[1], users[2], users[3], users[4], users[5]
    receipt(users, "EXP-57", "100.01")
    put(users, "CN-EXP-57", "20.00", TODAY, purpose="expense", credit_for="EXP-57",
        contract_no=None, acceptance_ref=None, due_on=None)

    # 红冲后净额 80.01：申请 80.02 必须被拦
    with pytest.raises(WorkspaceError):
        expenses.submit(op, claim("CL-OVER", invoice="EXP-57", amount="80.02"))

    # 提交 CL-1 (80.01) 后，重复用票被拦
    c1 = expenses.submit(op, claim("CL-1", invoice="EXP-57", amount="80.01"))
    with pytest.raises(WorkspaceError):
        expenses.submit(op, claim("CL-DUP", invoice="EXP-57", amount="10.00"))

    # 撤回 CL-1 后释放发票，可重提 CL-2 (70.00)
    act(op, c1, "withdraw")
    c2 = expenses.submit(op, claim("CL-2", invoice="EXP-57", amount="70.00"))
    c2_reg = act(cashier, act(first, c2), "register")
    assert c2_reg["status"] == "registered"

    # 核销已登记的报销应付 70.00
    bank(users)
    bank_id = recon.read_bank_entries(cashier).entries[0].entry_id
    recon.allocate(
        cashier,
        schema.AllocationRequest(
            version=0,
            legs=[dict(bank_entry_id=bank_id, open_item_id=c2_reg["item_id"], amount="70.00")],
            reviewer="cash", reference="EXP-PAY-70", decided_on=TODAY,
        ),
    )

    row = next(r for r in invoices.register(auditor)["items"] if r["face"]["invoice_no"] == "EXP-57")
    lc = row["lifecycle"]
    assert lc["credited_amount"] == "20.00"
    assert lc["net_amount"] == "80.01"
    assert lc["expense_used_amount"] == "70.00"
    assert lc["allocated_amount"] == "70.00"
    assert lc["remaining_balance"] == "10.01"
    assert {c["claim_no"]: c["status"] for c in lc["expense_claims"]} == {"CL-1": "withdrawn", "CL-2": "registered"}

    # 已用于报销的发票不可转用于采购或再次红冲
    with pytest.raises(WorkspaceError):
        put(users, "EXP-57", "100.01", TODAY, purpose="purchase")
    with pytest.raises(WorkspaceError):
        put(users, "CN-EXP-AFTER", "1.00", TODAY, purpose="expense", credit_for="EXP-57",
            contract_no=None, acceptance_ref=None, due_on=None)


def test_anomaly_history_and_archived_original_lookup(users) -> None:
    """异常处置历史与归档原票回查串联。"""
    configure(users)
    key, report, _ = archive(users[1])
    inv_no = report["sources"]["invoice"]["fields"]["invoice_no"]["normalized"]
    # 先录入一笔价税/总额不符异常记录（离线核对拦截，不建应付）
    bad = put(users, inv_no, "33900.01", report_id=key, acceptance_ref="DEMO-G01")
    assert bad["issues"] and bad["item_id"] is None
    # 修正后重新录入并绑定归档报告原件
    ok = put(users, inv_no, "33900.00", report_id=key, acceptance_ref="DEMO-G01")
    assert not ok["issues"] and ok["item_id"]
    reg_items = [r for r in invoices.register(users[5])["items"] if r["face"]["invoice_no"] == inv_no]
    good = next(r for r in reg_items if not r["issues"])
    assert len(good["lifecycle"]["anomalies"]) == 1
    assert good["origin"]["sha256"] == report["sources"]["invoice"]["sha256"]


@pytest.mark.skipif(not os.getenv("SG_TEST_DATABASE_URL"), reason="需隔离 PostgreSQL")
def test_pg_concurrent_credit_vs_allocate_and_purchase_vs_expense_no_negative_balance() -> None:
    """隔离 PostgreSQL 并发抢占：采购与报销抢占同票号、红冲与核销抢占最后 10.01 均不得写出负余额。"""
    db = Database(os.environ["SG_TEST_DATABASE_URL"])
    try:
        users = story(db)
        configure(users)
        cashier, auditor = users[4], users[5]

        # 1. 采购 vs 报销并发抢占同一发票号 RACE-57
        def compete_purpose(idx: int):
            try:
                if idx == 0:
                    return ("purchase", put(users, "RACE-57", "100.01", TODAY, purpose="purchase"))
                return ("expense", receipt(users, "RACE-57", "100.01"))
            except WorkspaceError as exc:
                return ("err", exc.status)

        with ThreadPoolExecutor(2) as pool:
            r1 = list(pool.map(compete_purpose, (0, 1)))
        assert sum(1 for k, _ in r1 if k == "err") == 1

        # 2. 100.01 - 20.00 - 70.00 = 10.01 时，红冲 10.01 与核销 10.01 并发抢占 -> 必有一方 409，余额永不为负
        put(users, "IN-RACE", "100.01", TODAY)
        put(users, "CN-RACE-1", "20.00", TODAY, credit_for="IN-RACE")
        bank(users)
        item_id = next(i.item_id for i in recon.read_open_items(cashier).items if i.source_ref == "IN-RACE")
        bank_id = recon.read_bank_entries(cashier).entries[0].entry_id
        recon.allocate(
            cashier,
            schema.AllocationRequest(
                version=0,
                legs=[dict(bank_entry_id=bank_id, open_item_id=item_id, amount="70.00")],
                reviewer="cash", reference="RACE-70", decided_on=TODAY,
            ),
        )

        def compete_last_balance(idx: int):
            try:
                if idx == 0:
                    return ("credit", put(users, "CN-RACE-2", "10.01", TODAY, credit_for="IN-RACE"))
                return (
                    "alloc",
                    recon.allocate(
                        cashier,
                        schema.AllocationRequest(
                            version=1,
                            legs=[dict(bank_entry_id=bank_id, open_item_id=item_id, amount="10.01")],
                            reviewer="cash", reference="RACE-10", decided_on=TODAY,
                        ),
                    ),
                )
            except WorkspaceError as exc:
                return ("err", exc.status)

        with ThreadPoolExecutor(2) as pool:
            r2 = list(pool.map(compete_last_balance, (0, 1)))
        assert sum(1 for k, _ in r2 if k == "err") == 1

        stmt = payables.statement(auditor, D, TODAY)
        closing = next(Decimal(i["closing"]) for i in stmt["items"] if i["source_ref"] == "IN-RACE")
        assert closing == Decimal("0.00")
        row = next(r for r in invoices.register(auditor)["items"] if r["face"]["invoice_no"] == "IN-RACE")
        assert row["lifecycle"]["remaining_balance"] == "0.00"
    finally:
        db.close()
