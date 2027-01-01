"""SG-58：在途申请与银行结算分配关系（部分扣款、合并结算、反向更正、异主/重复/调拨拦截与并发测试）。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import os

import pytest

from payment_story import TODAY, story
from spendguard.app import (
    history_check,
    http_models as schema,
    ledger,
    reconciliation as recon,
    settlements,
    treasury,
)
from spendguard.app.workspace import Database, WorkspaceError
from spendguard.ingest import sample

SUP = sample.SUPPLIER


@pytest.fixture
def users():
    db = Database()
    try:
        yield story(db)
    finally:
        db.close()


def _import_bank(cashier, txn_id: str, amount: str, counterparty: str = SUP, *, direction: str = "outflow", account: str = "甲户"):
    res = recon.import_bank_entries(
        cashier,
        schema.BankEntryImportRequest(
            batch_id=f"B-{txn_id}",
            entries=[
                dict(
                    account_label=account,
                    bank_txn_id=txn_id,
                    direction=direction,
                    booked_on=TODAY,
                    amount=amount,
                    counterparty=counterparty,
                )
            ],
        ),
    )
    return next(e["entry_id"] for e in res["entries"] if e["bank_txn_id"] == txn_id)


def test_partial_settlement_30000_confirm_10000_and_legacy_snapshot_preserved(users) -> None:
    """验收核心：30,000.00 在途先确认 10,000.00 后，在途 20,000.00、已付 10,000.00，合同占用仍 30,000.00；旧账本不伪造全额已付。"""
    op, cashier, auditor = users[1], users[4], users[5]
    # story() 已在 sg_ledgers 写入 DEMO-C01 / OLD / 30000.00 在途
    bank_10k = _import_bank(cashier, "TX-10K", "10000.00")

    # 权限校验：非出纳不可确认
    req = settlements.SettlementCreateRequest(
        version=0,
        legs=(dict(contract_no="DEMO-C01", request_no="OLD", bank_entry_id=bank_10k, amount="10000.00"),),
        settled_on=TODAY,
        reference="SET-01",
        idempotency_key="IDEM-SET-01",
    )
    with pytest.raises(WorkspaceError) as denied:
        settlements.settle(op, req)
    assert denied.value.status == 403

    # 出纳确认首笔 10,000.00 扣款
    res = settlements.settle(cashier, req)
    assert not res["duplicate"]
    assert res["settled_paid"] == "10000.00"
    assert res["remaining_in_flight"] == "20000.00"
    assert res["contract_committed"] == "30000.00"
    # 旧账本快照必须保留 in_flight 30,000.00，不伪造全额 paid
    assert res["legacy_in_flight"] == "30000.00"
    assert res["legacy_paid"] == "0.00"
    legacy_view = ledger.view(ledger.read(auditor))
    assert legacy_view["in_flight"] == "30000.00" and legacy_view["paid"] == "0.00"

    # 幂等重放不重复抵扣
    dup = settlements.settle(cashier, req)
    assert dup["duplicate"] and dup["settled_paid"] == "10000.00"

    # 同幂等键改参被拒绝
    with pytest.raises(WorkspaceError) as conflict:
        settlements.settle(
            cashier,
            req.model_copy(
                update={
                    "reference": "SET-01B",
                    "legs": (settlements.SettlementLegInput(contract_no="DEMO-C01", request_no="OLD", bank_entry_id=bank_10k, amount="5000.00"),),
                }
            ),
        )
    assert conflict.value.status == 409

    # 重复使用同一笔银行流水再次确认被拒绝（银行剩余 0.00）
    with pytest.raises(WorkspaceError) as over_bank:
        settlements.settle(
            cashier,
            settlements.SettlementCreateRequest(
                version=1,
                legs=(dict(contract_no="DEMO-C01", request_no="OLD", bank_entry_id=bank_10k, amount="0.01"),),
                settled_on=TODAY,
                reference="SET-DUP-BANK",
            ),
        )
    assert over_bank.value.status == 409

    # history_check 联动展示已付与剩余在途
    hc = history_check.check(auditor, TODAY)
    assert hc["settled_paid"] == "10000.00"
    assert hc["remaining_in_flight"] == "20000.00"
    assert hc["in_flight"] == "30000.00"

    # 反向更正恢复在途至 30,000.00
    sid = res["last_event"]["settlement_id"]
    rev = settlements.reverse(
        cashier,
        settlements.SettlementReverseRequest(
            version=1, settlement_id=sid, settled_on=TODAY, reference="REV-01", note="银行退票更正"
        ),
    )
    assert rev["settled_paid"] == "0.00"
    assert rev["remaining_in_flight"] == "30000.00"
    assert rev["contract_committed"] == "30000.00"

    # 禁止重复冲销
    with pytest.raises(WorkspaceError):
        settlements.reverse(
            cashier,
            settlements.SettlementReverseRequest(
                version=2, settlement_id=sid, settled_on=TODAY, reference="REV-02", note="重复冲销"
            ),
        )


def test_different_party_same_amount_and_internal_transfer_rejected(users) -> None:
    """验收核心：异主同额不得抵扣；内部调拨流水不得抵扣。"""
    cashier = users[4]
    # 1. 异主同额（金额同为 30,000.00，但交易对方不同）
    other_party_bank = _import_bank(cashier, "TX-OTHER", "30000.00", counterparty="另一家无关供应商")
    with pytest.raises(WorkspaceError) as exc1:
        settlements.settle(
            cashier,
            settlements.SettlementCreateRequest(
                version=0,
                legs=(dict(contract_no="DEMO-C01", request_no="OLD", bank_entry_id=other_party_bank, amount="10000.00"),),
                settled_on=TODAY,
                reference="SET-OTHER",
            ),
        )
    assert exc1.value.status == 409 and "异主同额" in str(exc1.value)

    # 2. 内部调拨流水（即使交易对方写同名且金额相同，一旦纳入内部调拨绝不得用于抵扣申请）
    treasury.register_account(
        cashier,
        schema.TreasuryAccountRequest(version=0, account_label="甲户", bank_name="工行", masked_no="****0001", operator="cash", reference="ACC-1"),
    )
    treasury.register_account(
        cashier,
        schema.TreasuryAccountRequest(version=1, account_label="乙户", bank_name="招行", masked_no="****0002", operator="cash", reference="ACC-2"),
    )
    tr_out = _import_bank(cashier, "TX-TR-OUT", "10000.00", counterparty=SUP, direction="outflow", account="甲户")
    tr_in = _import_bank(cashier, "TX-TR-IN", "10000.00", counterparty=SUP, direction="inflow", account="乙户")
    treasury.record_transfer(
        cashier,
        schema.InternalTransferRequest(
            version=0,
            from_account_label="甲户",
            to_account_label="乙户",
            transfer_date=TODAY,
            outflow_bank_entry_id=tr_out,
            inflow_bank_entry_id=tr_in,
            operator="cash",
            reference="IT-58",
        ),
    )
    with pytest.raises(WorkspaceError) as exc2:
        settlements.settle(
            cashier,
            settlements.SettlementCreateRequest(
                version=0,
                legs=(dict(contract_no="DEMO-C01", request_no="OLD", bank_entry_id=tr_out, amount="10000.00"),),
                settled_on=TODAY,
                reference="SET-TRANSFER",
            ),
        )
    assert exc2.value.status == 409 and "内部调拨" in str(exc2.value)


def test_merged_settlement_and_cross_company_isolation(users) -> None:
    """合并结算（一笔银行流水同时抵扣两笔在途申请）及跨企业隔离。"""
    cashier, auditor = users[4], users[5]
    # 再向账本追加第二笔在途申请 15,000.00（审批规则未启用时允许 CSV 追加）
    csv_text = (
        ledger.HEADER
        + f"\nDEMO-C01,OLD,OLD-I,{SUP},{TODAY},在途,30000.00"
        + f"\nDEMO-C01,OLD-2,OLD-I2,{SUP},{TODAY},在途,15000.00"
    )
    ledger.import_csv(cashier, ledger.Import(version=1, as_of=str(TODAY), complete=True, csv_text=csv_text))
    bank_25k = _import_bank(cashier, "TX-MERGED", "25000.00")

    res = settlements.settle(
        cashier,
        settlements.SettlementCreateRequest(
            version=0,
            legs=(
                dict(contract_no="DEMO-C01", request_no="OLD", bank_entry_id=bank_25k, amount="10000.00"),
                dict(contract_no="DEMO-C01", request_no="OLD-2", bank_entry_id=bank_25k, amount="15000.00"),
            ),
            settled_on=TODAY,
            reference="SET-MERGED",
        ),
    )
    assert res["settled_paid"] == "25000.00"
    assert res["remaining_in_flight"] == "20000.00"
    assert res["contract_committed"] == "45000.00"

    # 另一企业隔离不可见
    other = story(users[0].db)
    assert settlements.summary(other[5], as_of=TODAY)["settled_paid"] == "0.00"
    assert settlements.summary(other[5], as_of=TODAY)["version"] == 0


@pytest.mark.skipif(not os.getenv("SG_TEST_DATABASE_URL"), reason="需隔离 PostgreSQL")
def test_pg_concurrent_settlement_no_over_deduction() -> None:
    """隔离 PostgreSQL 并发抢占：两个出纳同时基于 version=0 对 30,000.00 申请确认 20,000.00 -> 仅一方成功，绝不超抵。"""
    db = Database(os.environ["SG_TEST_DATABASE_URL"])
    try:
        users = story(db)
        cashier, auditor = users[4], users[5]
        b1 = _import_bank(cashier, "TX-PG-1", "20000.00")
        b2 = _import_bank(cashier, "TX-PG-2", "20000.00")

        def run(i: int):
            try:
                return settlements.settle(
                    cashier,
                    settlements.SettlementCreateRequest(
                        version=0,
                        legs=(dict(contract_no="DEMO-C01", request_no="OLD", bank_entry_id=(b1, b2)[i], amount="20000.00"),),
                        settled_on=TODAY,
                        reference=f"PG-SET-{i}",
                    ),
                )
            except WorkspaceError as exc:
                return exc.status

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(run, (0, 1)))
        assert results.count(409) == 1
        snap = settlements.summary(auditor, as_of=TODAY)
        assert snap["settled_paid"] == "20000.00"
        assert snap["remaining_in_flight"] == "10000.00"
        assert snap["contract_committed"] == "30000.00"
    finally:
        db.close()
