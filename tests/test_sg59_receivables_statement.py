"""SG-59：合成销售来源链、客户对账单、争议余额、承诺变更时间线与撤销核销按截止日复算测试。"""
from __future__ import annotations

from datetime import timedelta

import pytest

from payment_story import TODAY, story
from spendguard.app import http_models as schema, receivables, reconciliation as recon
from spendguard.app.workspace import Database, WorkspaceError

CUST = "海岚商贸有限公司"
D1 = TODAY - timedelta(days=10)
D2 = TODAY - timedelta(days=5)
D3 = TODAY - timedelta(days=2)


@pytest.fixture
def users():
    db = Database()
    try:
        yield story(db)
    finally:
        db.close()


def test_sales_sources_32000_and_18000_receive_20000_promise_defer_and_reversal_replay(users) -> None:
    """验收核心：32,000.00 与 18,000.00 两项欠款只实收 20,000.00，未结 30,000.00；承诺延期不改余额；撤销核销按截止日复算。"""
    op, cashier, auditor = users[1], users[4], users[5]

    # 1. 建立两笔最小合成销售来源链（同步建应收未结项）
    r1 = receivables.record_sales_source(
        op,
        receivables.SalesSourceRequest(
            version=0,
            sales_contract_no="SC-59-01",
            invoice_no="SI-59-01",
            counterparty=CUST,
            billed_amount="32000.00",
            issued_on=D1,
            due_on=D2,
            recorded_on=D1,
            reference="SRC-1",
            idempotency_key="IDEM-SRC-1",
        ),
        as_of=D1,
    )
    assert not r1["duplicate"]
    item1_id = r1["last_record"]["open_item_id"]

    # 幂等重放不重复创建
    assert receivables.record_sales_source(
        op,
        receivables.SalesSourceRequest(
            version=0,
            sales_contract_no="SC-59-01",
            invoice_no="SI-59-01",
            counterparty=CUST,
            billed_amount="32000.00",
            issued_on=D1,
            due_on=D2,
            recorded_on=D1,
            reference="SRC-1",
            idempotency_key="IDEM-SRC-1",
        ),
        as_of=D1,
    )["duplicate"]

    r2 = receivables.record_sales_source(
        op,
        receivables.SalesSourceRequest(
            version=1,
            sales_contract_no="SC-59-01",
            invoice_no="SI-59-02",
            counterparty=CUST,
            billed_amount="18000.00",
            issued_on=D1,
            due_on=D2,
            recorded_on=D1,
            reference="SRC-2",
        ),
        as_of=D1,
    )
    item2_id = r2["last_record"]["open_item_id"]

    # 2. 银行实收 20,000.00 并于 D3 核销到 SI-59-01 -> 未结 30,000.00
    bank_res = recon.import_bank_entries(
        cashier,
        schema.BankEntryImportRequest(
            batch_id="AR-IN-59",
            entries=[
                dict(
                    account_label="基本户",
                    bank_txn_id="TX-AR-20K",
                    direction="inflow",
                    booked_on=D3,
                    amount="20000.00",
                    counterparty=CUST,
                    memo="回款 SI-59-01",
                )
            ],
        ),
    )
    bank_id = bank_res["entries"][0]["entry_id"]
    alloc_res = recon.allocate(
        cashier,
        schema.AllocationRequest(
            version=0,
            legs=[dict(bank_entry_id=bank_id, open_item_id=item1_id, amount="20000.00")],
            reviewer="cash",
            reference="AR-ALLOC-20K",
            decided_on=D3,
        ),
    )
    alloc_id = alloc_res["allocations"][0]["allocation_id"]

    # 3. 登记争议 8,000.00 与两版回款承诺（初始承诺 + 延期承诺）
    receivables.record_dispute(
        op,
        schema.DisputeTicketRequest(
            version=2,
            open_item_id=item1_id,
            disputed_amount="8000.00",
            reason="尾款验收分歧",
            evidence_ref="EV-59",
            owner_person="AR01",
            deadline_on=TODAY + timedelta(days=5),
            recorded_on=D3,
            reference="DP-59",
        ),
        as_of=D3,
    )
    p1 = receivables.record_promise(
        op,
        schema.PaymentPromiseRequest(
            version=3,
            counterparty=CUST,
            open_item_ids=[item1_id, item2_id],
            promised_amount="30000.00",
            expected_on=TODAY,
            recorded_on=D3,
            owner_person="AR01",
            reference="PM-59-1",
            note="首版承诺",
        ),
        as_of=D3,
    )
    p1_id = p1["last_record"]["promise_id"]
    p2 = receivables.record_promise(
        op,
        schema.PaymentPromiseRequest(
            version=4,
            counterparty=CUST,
            open_item_ids=[item1_id, item2_id],
            promised_amount="30000.00",
            expected_on=TODAY + timedelta(days=10),
            recorded_on=TODAY,
            owner_person="AR01",
            supersedes_promise_id=p1_id,
            reference="PM-59-2",
            note="客户申请延期 10 天",
        ),
        as_of=TODAY,
    )
    assert p2["last_record"]["supersedes_promise_id"] == p1_id

    # 本地催收草稿保持 sent=False
    draft = receivables.create_local_draft(
        op,
        schema.CollectionDraftRequest(version=5, counterparty=CUST, author="AR01", as_of=TODAY),
        as_of=TODAY,
    )
    assert draft["drafts"][0]["delivery_mode"] == "local_draft_only"
    assert draft["drafts"][0]["sent"] is False

    # 4. 对账单核对（截至 TODAY，核销撤销前）
    stmt_before = receivables.customer_statement(auditor, start=D1, as_of=TODAY, counterparty=CUST)
    assert stmt_before["promises_reduce_real_ar"] is False
    row = stmt_before["statements"][0]
    assert row["additions"] == "50000.00"
    assert row["receipts"] == "20000.00"
    assert row["closing"] == "30000.00"
    assert row["disputed_balance"] == "8000.00"
    assert row["undisputed_balance"] == "22000.00"
    assert row["promised_amount"] == "30000.00"
    assert len(row["sales_sources"]) == 2
    assert len(row["promise_timeline"]) == 2
    assert row["promise_timeline"][0]["superseded"] is True and row["promise_timeline"][0]["active"] is False
    assert row["promise_timeline"][1]["active"] is True

    # 5. 于 TODAY 撤销 20,000.00 核销 -> 按历史截止日 D3 复算仍为 30,000.00，截至 TODAY 恢复为 50,000.00
    recon.reverse_allocation(
        cashier,
        schema.AllocationReverseRequest(
            version=1,
            allocation_id=alloc_id,
            reviewer="cash",
            reference="AR-REV-20K",
            decided_on=TODAY,
            evidence_note="银行回单退回重核",
        ),
    )
    replay_d3 = receivables.customer_statement(auditor, start=D1, as_of=D3, counterparty=CUST)
    assert replay_d3["statements"][0]["receipts"] == "20000.00"
    assert replay_d3["statements"][0]["closing"] == "30000.00"

    replay_today = receivables.customer_statement(auditor, start=D1, as_of=TODAY, counterparty=CUST)
    assert replay_today["statements"][0]["receipts"] == "0.00"
    assert replay_today["statements"][0]["reversed_receipts"] == "20000.00"
    assert replay_today["statements"][0]["closing"] == "50000.00"


def test_duplicate_sales_source_and_cross_company_isolation(users) -> None:
    op, auditor = users[1], users[5]
    receivables.record_sales_source(
        op,
        receivables.SalesSourceRequest(
            version=0, sales_contract_no="SC-DUP", invoice_no="SI-DUP", counterparty=CUST,
            billed_amount="1000.00", issued_on=D1, due_on=TODAY, recorded_on=D1, reference="S-DUP-1",
        ),
        as_of=TODAY,
    )
    with pytest.raises(WorkspaceError) as exc:
        receivables.record_sales_source(
            op,
            receivables.SalesSourceRequest(
                version=1, sales_contract_no="SC-DUP", invoice_no="SI-DUP", counterparty=CUST,
                billed_amount="1000.00", issued_on=D1, due_on=TODAY, recorded_on=D1, reference="S-DUP-2",
            ),
            as_of=TODAY,
        )
    assert exc.value.status == 409

    # 跨企业隔离
    other = story(users[0].db)
    assert not receivables.customer_statement(other[5], start=D1, as_of=TODAY)["statements"]
