"""SG-61：收支与月结跨模块核对（四情景逐日复算、确认与拒绝匹配、跨月调拨/期初重置/冲销重配/月末补录追溯、关账准备与正式关账分离及 PG 并发）。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date
import os

import pytest

from payment_story import TODAY, story
from spendguard.app import (
    budgets,
    cashflow,
    cross_close,
    http_models as schema,
    reconciliation as recon,
    settlements,
    treasury,
    workpaper,
)
from spendguard.app.workspace import Database, WorkspaceError
from spendguard.ingest import sample
from test_budgets import _alloc_req

SUP = sample.SUPPLIER


@pytest.fixture
def db():
    inst = Database()
    try:
        yield inst
    finally:
        inst.close()


def _seed_canonical_june_story(users):
    """构造 6/24-6/30 经典四情景现金流合成数据（余额 120k，在途 30k，工资 70k，租金 25k，应收 50k，6/24 银行扣款 30k）。"""
    op, cashier = users[1], users[4]
    cashflow.set_opening_balance(
        cashier,
        schema.OpeningBalanceRequest(
            version=0,
            account_label="工行基本户",
            as_of=date(2026, 6, 24),
            balance_amount="120000.00",
            balance_timing="start_of_day",
            operator="cash",
            reference="OB-0624",
        ),
    )
    cashflow.add_planned_event(
        cashier,
        schema.PlannedCashEventRequest(
            version=1,
            category="payroll",
            direction="outflow",
            title="六月员工工资",
            counterparty="全体员工工资专户",
            amount="70000.00",
            scheduled_on=date(2026, 6, 29),
            operator="cash",
            reference="PAY-0629",
        ),
    )
    cashflow.add_planned_event(
        cashier,
        schema.PlannedCashEventRequest(
            version=2,
            category="rent",
            direction="outflow",
            title="六月房租",
            counterparty="园区物业",
            amount="25000.00",
            scheduled_on=date(2026, 6, 30),
            operator="cash",
            reference="RENT-0630",
        ),
    )
    oi = recon.import_open_items(
        op,
        schema.OpenItemImportRequest(
            batch_id="SG61-OI",
            items=[
                dict(counterparty="向远设备", direction="payable", source_type="payment_request", source_ref="R-0618", contract_no="C-0621", original_amount="30000.00", issued_on=date(2026, 6, 18), due_on=date(2026, 6, 25)),
                dict(counterparty="海岚商贸", direction="receivable", source_type="invoice", source_ref="AR-0610", original_amount="32000.00", issued_on=date(2026, 5, 20), due_on=date(2026, 6, 10)),
                dict(counterparty="海岚商贸", direction="receivable", source_type="invoice", source_ref="AR-0620", original_amount="18000.00", issued_on=date(2026, 5, 30), due_on=date(2026, 6, 20)),
            ],
        ),
    )
    recon.import_bank_entries(
        cashier,
        schema.BankEntryImportRequest(
            batch_id="SG61-BK",
            entries=[
                dict(account_label="工行基本户", bank_txn_id="B-0624", direction="outflow", booked_on=date(2026, 6, 24), amount="30000.00", counterparty="向远设备", memo="R-0618 首期款"),
            ],
        ),
    )
    return {x["source_ref"]: x["item_id"] for x in oi["items"]}


def test_four_cashflow_scenarios_daily_replay_and_confirmed_vs_rejected_match(db) -> None:
    """验收核心：逐日复算原四种现金情景（+45k/+15k/-5k/-35k），分别验证确认匹配与拒绝匹配分支。"""
    # 企业 A：未确认四情景 -> 确认匹配
    users_a = story(db)
    _seed_canonical_june_story(users_a)
    cash_a, audit_a = users_a[4], users_a[5]

    amb = cross_close.get_cross_check(
        audit_a,
        period="2026-06",
        as_of=date(2026, 6, 24),
        horizon_days=7,
        ar_collection_on=date(2026, 6, 26),
        partial_ar_amount="20000.00",
    )
    cf = amb["cashflow_daily_replay"]
    assert cf["mode"] == "single_account_four_scenarios"
    assert cf["current_bank_balance"] == "90000.00"
    assert cf["has_unconfirmed_match_ambiguity"] is True
    sc = cf["scenarios"]
    assert sc["full_assume_matched"]["ending_balance"] == "45000.00"
    assert sc["partial_assume_matched"]["ending_balance"] == "15000.00"
    assert sc["delayed_assume_matched"]["ending_balance"] == "-5000.00"
    assert sc["delayed_assume_matched"]["first_gap_day"] == "2026-06-30"
    assert sc["delayed_assume_unrelated"]["ending_balance"] == "-35000.00"
    assert sc["delayed_assume_unrelated"]["first_gap_day"] == "2026-06-29"
    # 逐日余额链复算（6/24..6/30 共 7 日）
    daily_unrel = {d["day"]: d for d in sc["delayed_assume_unrelated"]["daily"]}
    assert len(daily_unrel) == 7
    assert daily_unrel["2026-06-24"]["closing_balance"] == "90000.00"
    assert daily_unrel["2026-06-25"]["closing_balance"] == "60000.00"
    assert daily_unrel["2026-06-29"]["closing_balance"] == "-10000.00"
    assert daily_unrel["2026-06-30"]["closing_balance"] == "-35000.00"

    # 确认匹配 B-0624 <-> R-0618
    cid_a = recon.list_candidates(cash_a)["candidates"][0]["candidate_id"]
    recon.decide_candidate(
        cash_a,
        schema.CandidateDecisionRequest(
            version=0, candidate_id=cid_a, action="confirm", reviewer="cash",
            reference="CONF-A", decided_on=date(2026, 6, 24),
        ),
    )
    confirmed = cross_close.get_cross_check(
        audit_a,
        period="2026-06",
        as_of=date(2026, 6, 24),
        horizon_days=7,
        ar_collection_on=date(2026, 6, 26),
        partial_ar_amount="20000.00",
    )
    assert confirmed["match_verification"]["confirmed_decision_count"] == 1
    assert confirmed["match_verification"]["rejected_decision_count"] == 0
    assert confirmed["cashflow_daily_replay"]["has_unconfirmed_match_ambiguity"] is False
    assert confirmed["cashflow_daily_replay"]["scenarios"]["full_confirmed"]["ending_balance"] == "45000.00"
    assert confirmed["cashflow_daily_replay"]["scenarios"]["partial_confirmed"]["ending_balance"] == "15000.00"
    assert confirmed["cashflow_daily_replay"]["scenarios"]["delayed_confirmed"]["ending_balance"] == "-5000.00"
    assert confirmed["unexplained_blocking_count"] == 0
    assert confirmed["formal_close_allowed"] is True

    # 企业 B：拒绝匹配 -> 保留银行扣款 90k 与原应付 30k，延期结余 -35,000.00 且未核销流水阻断正式关账
    users_b = story(db)
    _seed_canonical_june_story(users_b)
    approver_b, cash_b, audit_b = users_b[2], users_b[4], users_b[5]
    cid_b = recon.list_candidates(cash_b)["candidates"][0]["candidate_id"]
    recon.decide_candidate(
        cash_b,
        schema.CandidateDecisionRequest(
            version=0, candidate_id=cid_b, action="reject", reviewer="cash",
            reference="REJ-B", decided_on=date(2026, 6, 24),
        ),
    )
    rejected = cross_close.get_cross_check(
        audit_b,
        period="2026-06",
        as_of=date(2026, 6, 24),
        horizon_days=7,
        ar_collection_on=date(2026, 6, 26),
        partial_ar_amount="20000.00",
    )
    assert rejected["match_verification"]["confirmed_decision_count"] == 0
    assert rejected["match_verification"]["rejected_decision_count"] == 1
    assert rejected["cashflow_daily_replay"]["scenarios"]["delayed_confirmed"]["ending_balance"] == "-35000.00"
    assert rejected["cashflow_daily_replay"]["scenarios"]["delayed_confirmed"]["first_gap_day"] == "2026-06-29"
    assert rejected["unexplained_blocking_count"] >= 1
    assert rejected["accounting_acceptance_blocked"] is True
    with pytest.raises(WorkspaceError) as blocked:
        cross_close.formal_close(
            approver_b,
            cross_close.CloseStageRequest(version=0, period="2026-06", as_of=date(2026, 6, 30), reference="FC-BLOCKED"),
        )
    assert blocked.value.status == 409


def test_cross_month_transfer_opening_reset_reversal_reallocation_and_backfill_preserve_prior_versions(db) -> None:
    """验收核心：内部调拨跨月未达、期初重置、冲销后重配及月末补录均可按截止日追溯，且旧版底稿不变。"""
    users = story(db)
    op, cash, audit = users[1], users[4], users[5]

    # 1. 多账户注册 + 期初重置（6/1 100k -> 6/20 重置为 120k，旧快照保留）
    treasury.register_account(cash, schema.TreasuryAccountRequest(version=0, account_label="工行基本户", bank_name="工行", masked_no="****0001", operator="cash", reference="AC-1"))
    treasury.register_account(cash, schema.TreasuryAccountRequest(version=1, account_label="招行一般户", bank_name="招行", masked_no="****0002", operator="cash", reference="AC-2"))
    cashflow.set_opening_balance(cash, schema.OpeningBalanceRequest(version=0, account_label="工行基本户", as_of=date(2026, 6, 1), balance_amount="100000.00", operator="cash", reference="OB-0601"))
    cashflow.set_opening_balance(cash, schema.OpeningBalanceRequest(version=1, account_label="工行基本户", as_of=date(2026, 6, 20), balance_amount="120000.00", operator="cash", reference="OB-0620"))
    cashflow.set_opening_balance(cash, schema.OpeningBalanceRequest(version=2, account_label="招行一般户", as_of=date(2026, 6, 1), balance_amount="50000.00", operator="cash", reference="OB-CMB"))

    # 2. 跨月未达内部调拨：6/30 转出 15,000.00，7/2 才到账 15,000.00
    b_res = recon.import_bank_entries(
        cash,
        schema.BankEntryImportRequest(
            batch_id="XM-TR",
            entries=[
                dict(account_label="工行基本户", bank_txn_id="TR-OUT-0630", direction="outflow", booked_on=date(2026, 6, 30), amount="15000.00", counterparty="本公司招行一般户"),
                dict(account_label="招行一般户", bank_txn_id="TR-IN-0702", direction="inflow", booked_on=date(2026, 7, 2), amount="15000.00", counterparty="本公司工行基本户"),
                dict(account_label="工行基本户", bank_txn_id="EXT-PAY-0624", direction="outflow", booked_on=date(2026, 6, 24), amount="5000.00", counterparty="华东配件"),
            ],
        ),
    )
    by_tx = {e["bank_txn_id"]: e["entry_id"] for e in b_res["entries"]}
    treasury.record_transfer(
        cash,
        schema.InternalTransferRequest(
            version=0,
            from_account_label="工行基本户",
            to_account_label="招行一般户",
            transfer_date=date(2026, 6, 30),
            outflow_bank_entry_id=by_tx["TR-OUT-0630"],
            inflow_bank_entry_id=by_tx["TR-IN-0702"],
            operator="cash",
            reference="IT-XM-0630",
        ),
    )

    # 3. 冲销后重配：6/24 先核销到 INV-1，6/25 冲销并重配到 INV-2
    oi = recon.import_open_items(
        op,
        schema.OpenItemImportRequest(
            batch_id="RR-OI",
            items=[
                dict(counterparty="华东配件", direction="payable", source_type="invoice", source_ref="INV-1", original_amount="5000.00", issued_on=date(2026, 6, 20), due_on=date(2026, 6, 30)),
                dict(counterparty="华东配件", direction="payable", source_type="invoice", source_ref="INV-2", original_amount="5000.00", issued_on=date(2026, 6, 21), due_on=date(2026, 6, 30)),
            ],
        ),
    )
    oi_map = {x["source_ref"]: x["item_id"] for x in oi["items"]}
    a1 = recon.allocate(
        cash,
        schema.AllocationRequest(
            version=0, reviewer="cash", reference="AL-1", decided_on=date(2026, 6, 24),
            legs=[dict(bank_entry_id=by_tx["EXT-PAY-0624"], open_item_id=oi_map["INV-1"], amount="5000.00")],
        ),
    )
    orig_aid = a1["allocations"][0]["allocation_id"]
    recon.reverse_allocation(
        cash,
        schema.AllocationReverseRequest(
            version=1, reviewer="cash", reference="REV-1", allocation_id=orig_aid,
            decided_on=date(2026, 6, 25), evidence_note="错配至 INV-1，冲销改配 INV-2",
        ),
    )
    recon.allocate(
        cash,
        schema.AllocationRequest(
            version=2, reviewer="cash", reference="AL-2", decided_on=date(2026, 6, 25),
            legs=[dict(bank_entry_id=by_tx["EXT-PAY-0624"], open_item_id=oi_map["INV-2"], amount="5000.00")],
        ),
    )

    # 4. 归档 6 月工作底稿 v1，随后月末补录一笔 6/30 银行流水并归档 v2 -> 检验 v1 毫发无损且补录可追溯
    wp1 = workpaper.generate_workpaper(
        cash,
        schema.CloseWorkpaperRequest(period="2026-06", as_of=date(2026, 6, 30), operator="cash", reference="WP-V1"),
    )["workpaper"]
    recon.import_bank_entries(
        cash,
        schema.BankEntryImportRequest(
            batch_id="BACKFILL-0630",
            entries=[
                dict(account_label="工行基本户", bank_txn_id="LATE-FEE-0630", direction="outflow", booked_on=date(2026, 6, 30), amount="500.00", counterparty="银行手续费"),
            ],
        ),
    )
    wp2 = workpaper.generate_workpaper(
        cash,
        schema.CloseWorkpaperRequest(period="2026-06", as_of=date(2026, 6, 30), operator="cash", reference="WP-V2"),
    )["workpaper"]
    wp1_reloaded = workpaper.get_workpapers(audit, period="2026-06", version=1)["workpaper"]
    assert wp1_reloaded == wp1  # 旧版底稿绝不被修改
    assert wp2["meta"]["version"] == 2

    # 检验 6 月末回放：4 类轨迹全部可追溯，跨月调拨处于单边未达
    june = cross_close.get_cross_check(audit, period="2026-06", as_of=date(2026, 6, 30))
    trace_kinds = {t["trace_kind"] for t in june["traces"]}
    assert {
        "cross_month_in_transit_transfer",
        "opening_balance_reset",
        "reversal_and_reallocation",
        "month_end_backfill",
    }.issubset(trace_kinds)
    assert all(t["prior_version_preserved"] is True for t in june["traces"])
    assert june["module_links"]["treasury"]["in_transit_transfer_count"] == 1
    assert june["module_links"]["treasury"]["in_transit_net_cny"] == "-15000.00"
    assert any(d["category"] == "in_transit_internal_transfer" for d in june["discrepancies"])

    # 检验 6/15 历史回放（早于期初重置 6/20 与冲销 6/25）：无重置轨迹，期初仍为 100,000 + 50,000 = 150,000
    mid_june = cross_close.get_cross_check(audit, period="2026-06", as_of=date(2026, 6, 15))
    assert mid_june["module_links"]["treasury"]["cny_only_closing_balance"] == "150000.00"
    assert not any(t["trace_kind"] == "opening_balance_reset" for t in mid_june["traces"])

    # 检验 7/5 回放：跨月调拨已成对结清（净额 0.00，未达为 0），同时 6 月末快照仍保持未达不变
    july = cross_close.get_cross_check(audit, period="2026-07", as_of=date(2026, 7, 5))
    assert july["module_links"]["treasury"]["in_transit_transfer_count"] == 0
    assert july["module_links"]["treasury"]["paired_transfer_net_cny"] == "0.00"
    assert any(t["trace_kind"] == "cross_month_in_transit_transfer" and "已成对结清" in t["detail"] for t in july["traces"])


def test_prepare_vs_formal_close_settlement_budget_mismatch_resolution_roles_and_isolation(db) -> None:
    """验收核心：结算-预算差异检出、关账准备与正式关账分离、责任人修正后放行、权限与跨企业隔离。"""
    users = story(db)
    op, approver, cash, audit = users[1], users[2], users[4], users[5]
    period = TODAY.strftime("%Y-%m")

    # 1. 在 BUD-IT 对 DEMO-C01 / OLD 预占 10,000.00，同时在 SG-58 确认银行结算 10,000.00，但尚未在 SG-60 转实际
    budgets.mutate(
        op,
        schema.BudgetMutationInput(
            version=2, budget_id="BUD-IT", contract_no="DEMO-C01", request_no="OLD",
            amount="10000.00", operator="op", reference="RES-61",
        ),
        action="reserve",
        as_of=TODAY,
    )
    b_res = recon.import_bank_entries(
        cash,
        schema.BankEntryImportRequest(
            batch_id="SET61-BK",
            entries=[dict(account_label="工行基本户", bank_txn_id="TX-SET-61", direction="outflow", booked_on=TODAY, amount="10000.00", counterparty=SUP)],
        ),
    )
    bank_id = b_res["entries"][0]["entry_id"]
    settlements.settle(
        cash,
        settlements.SettlementCreateRequest(
            version=0,
            legs=(dict(contract_no="DEMO-C01", request_no="OLD", bank_entry_id=bank_id, amount="10000.00"),),
            settled_on=TODAY,
            reference="SET-61",
        ),
    )

    chk = cross_close.get_cross_check(audit, period=period, as_of=TODAY)
    sb_disc = next(d for d in chk["discrepancies"] if d["category"] == "settlement_budget_mismatch")
    bk_disc = next(d for d in chk["discrepancies"] if d["category"] == "unmatched_bank_entry")
    assert sb_disc["amount"]["amount"] == "10000.00"
    assert chk["unexplained_blocking_count"] == 2
    assert chk["accounting_acceptance_blocked"] is True

    # 2. 权限校验：经办不可准备/处置/关账；审批人不可做关账准备；出纳不可做正式关账
    with pytest.raises(WorkspaceError) as e1:
        cross_close.prepare_close(op, cross_close.CloseStageRequest(version=0, period=period, as_of=TODAY, reference="P-DENY"))
    assert e1.value.status == 403
    with pytest.raises(WorkspaceError) as e2:
        cross_close.prepare_close(approver, cross_close.CloseStageRequest(version=0, period=period, as_of=TODAY, reference="P-DENY2"))
    assert e2.value.status == 403
    with pytest.raises(WorkspaceError) as e3:
        cross_close.formal_close(cash, cross_close.CloseStageRequest(version=0, period=period, as_of=TODAY, reference="F-DENY"))
    assert e3.value.status == 403

    # 3. 关账准备（prepare）允许在仍有阻断差异时执行，仅记录核对进度
    prep = cross_close.prepare_close(
        cash,
        cross_close.CloseStageRequest(version=0, period=period, as_of=TODAY, reference="PREP-1", idempotency_key="IDEM-PREP-1"),
    )
    assert prep["stage"] == "prepare" and not prep["duplicate"]
    assert prep["event"]["unexplained_blocking_count"] == 2
    assert cross_close.prepare_close(
        cash,
        cross_close.CloseStageRequest(version=0, period=period, as_of=TODAY, reference="PREP-1", idempotency_key="IDEM-PREP-1"),
    )["duplicate"] is True

    # 4. 正式关账在存在未解释阻断差异时强制 409 拦截
    with pytest.raises(WorkspaceError) as fc_err:
        cross_close.formal_close(
            approver,
            cross_close.CloseStageRequest(version=1, period=period, as_of=TODAY, reference="FC-TRY-1"),
        )
    assert fc_err.value.status == 409

    # 5. 修复结算-预算差额（预算转实际 10,000.00），并对银行未核销项指派责任人 + 登记修正依据
    budgets.convert_to_actual(
        cash,
        budgets.BudgetActualizeRequest(
            version=3, budget_id="BUD-IT", contract_no="DEMO-C01", request_no="OLD",
            amount="10000.00", reference="ACT-61",
        ),
        as_of=TODAY,
    )
    cross_close.record_discrepancy_action(
        approver,
        cross_close.CloseDiscrepancyActionRequest(
            version=1, period=period, as_of=TODAY, action="assign",
            discrepancy_id=bk_disc["discrepancy_id"], owner_person="出纳-王敏", reference="ASN-1",
        ),
    )
    resolved = cross_close.record_discrepancy_action(
        approver,
        cross_close.CloseDiscrepancyActionRequest(
            version=2, period=period, as_of=TODAY, action="resolve",
            discrepancy_id=bk_disc["discrepancy_id"], correction_ref="SET-61",
            note="已通过 SG-58 结算分配 SET-61 关联在途申请 OLD，无需重复生成应付未结项",
            reference="RES-DISC-1",
        ),
    )
    assert resolved["snapshot"]["unexplained_blocking_count"] == 0
    assert resolved["snapshot"]["formal_close_allowed"] is True
    assert resolved["snapshot"]["accounting_acceptance_blocked"] is False

    # 6. 正式关账放行，并保留之前的关账准备记录不变；支持幂等重放与跨企业隔离
    fc = cross_close.formal_close(
        approver,
        cross_close.CloseStageRequest(version=3, period=period, as_of=TODAY, reference="FC-OK-1", idempotency_key="IDEM-FC-1"),
    )
    assert fc["stage"] == "formal_close" and not fc["duplicate"]
    assert len(fc["snapshot"]["prepare_records"]) == 1
    assert len(fc["snapshot"]["formal_close_records"]) == 1
    assert cross_close.formal_close(
        approver,
        cross_close.CloseStageRequest(version=3, period=period, as_of=TODAY, reference="FC-OK-1", idempotency_key="IDEM-FC-1"),
    )["duplicate"] is True

    # 跨企业隔离
    other = story(db)
    other_chk = cross_close.get_cross_check(other[5], period=period, as_of=TODAY)
    assert other_chk["cross_close_version"] == 0
    assert other_chk["formal_close_records"] == []


@pytest.mark.skipif(not os.getenv("SG_TEST_DATABASE_URL"), reason="需隔离 PostgreSQL")
def test_pg_concurrent_formal_close_single_winner() -> None:
    """隔离 PostgreSQL 并发正式关账：两线程同时基于 version=0 执行 formal_close -> 仅一方成功，另一方 409。"""
    db = Database(os.environ["SG_TEST_DATABASE_URL"])
    try:
        users = story(db)
        approver, audit = users[2], users[5]
        period = TODAY.strftime("%Y-%m")

        def run(i: int):
            try:
                return cross_close.formal_close(
                    approver,
                    cross_close.CloseStageRequest(version=0, period=period, as_of=TODAY, reference=f"PG-FC-{i}"),
                )
            except WorkspaceError as exc:
                return exc.status

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(run, (0, 1)))
        assert results.count(409) == 1
        snap = cross_close.get_cross_check(audit, period=period, as_of=TODAY)
        assert len(snap["formal_close_records"]) == 1
    finally:
        db.close()
