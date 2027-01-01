"""SG-68：合成期间预检/送审/锁期/独立复核重开/重锁新版本、迟到业务流水入差异队列及锁期与过账 PG 并发测试。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date
import os

import pytest

from payment_story import story
from spendguard.app import (
    accounting,
    gl_reporting,
    http_models as schema,
    reconciliation as recon,
)
from spendguard.app.workspace import Database, WorkspaceError
from test_sg62_accounting_setup import seed_standard_ledger
from test_sg65_reversal_replay import _draft_review_post


@pytest.fixture
def db():
    inst = Database()
    try:
        yield inst
    finally:
        inst.close()


def test_period_lock_blocks_on_discrepancy_independent_reopen_new_version_and_late_items(db) -> None:
    """验收核心：有阻断项禁锁；独立复核人重开留原快照、重锁生成 v2；锁期后迟到业务流水保留原日期并进差异队列。"""
    users = story(db)
    admin, op, app1, app2, cash, audit = users
    coa_ver = seed_standard_ledger(users, "L-LCK")
    # 赋予 app1 也具备 close_period，以便验证 app2 锁期后须由独立复核人 app1 重开
    accounting.set_grant(
        admin,
        accounting.AccountingGrantRequest(
            ledger_id="L-LCK", version=coa_ver, actor=app1.actor,
            capabilities=("review_voucher", "confirm_opening", "close_period"), reference="GR-CLS2",
        ),
    )
    coa_ver += 1

    # 1. 未过账草稿存在时禁止锁期（409）
    d = accounting.create_draft(
        op,
        accounting.VoucherDraftRequest(
            ledger_id="L-LCK", voucher_version=0, coa_version=coa_ver, period="2026-06", voucher_date=date(2026, 6, 15),
            source_event_key="LCK-EV-1", source_version="v1", reference="D-LCK",
            lines=(
                dict(line_no=1, account_code="6602", debit="100.00", department="RD", summary="费用"),
                dict(line_no=2, account_code="4001", credit="100.00", summary="权益"),
            ),
        ),
    )
    vid = d["voucher"]["voucher_id"]
    pre_bad = gl_reporting.precheck_period(
        op, gl_reporting.PeriodCloseActionRequest(ledger_id="L-LCK", lock_book_version=0, period="2026-06", reference="PRE-BAD"),
    )
    assert pre_bad["ready_for_lock"] is False
    with pytest.raises(WorkspaceError) as block_lock:
        gl_reporting.lock_period(
            app2, gl_reporting.PeriodCloseActionRequest(ledger_id="L-LCK", lock_book_version=1, period="2026-06", reference="LCK-FAIL"),
        )
    assert block_lock.value.status == 409

    # 2. 复核过账该草稿 -> 预检通过 -> 送审 -> app2 锁定 v1
    accounting.review_voucher(app1, accounting.VoucherReviewRequest(ledger_id="L-LCK", voucher_version=1, voucher_id=vid, action="approve", reference="R1"))
    accounting.post_voucher(cash, accounting.VoucherPostRequest(ledger_id="L-LCK", voucher_version=2, voucher_id=vid, reference="P1"))

    pre_ok = gl_reporting.precheck_period(
        op, gl_reporting.PeriodCloseActionRequest(ledger_id="L-LCK", lock_book_version=1, period="2026-06", reference="PRE-OK"),
    )
    assert pre_ok["ready_for_lock"] is True
    gl_reporting.submit_period_close(
        op, gl_reporting.PeriodCloseActionRequest(ledger_id="L-LCK", lock_book_version=2, period="2026-06", reference="SUB-1"),
    )
    lck1 = gl_reporting.lock_period(
        app2, gl_reporting.PeriodCloseActionRequest(ledger_id="L-LCK", lock_book_version=3, period="2026-06", reference="LCK-V1"),
    )
    assert lck1["lock_version"] == 1 and lck1["stage"] == "locked"
    coa_ver = lck1["ledger_version"]

    # 锁期后新制单写入 2026-06 被拒绝（期间已关闭）
    with pytest.raises(WorkspaceError) as closed_err:
        accounting.create_draft(
            op,
            accounting.VoucherDraftRequest(
                ledger_id="L-LCK", voucher_version=3, coa_version=coa_ver, period="2026-06", voucher_date=date(2026, 6, 20),
                source_event_key="AFTER-LOCK", source_version="v1", reference="D-AFTER",
                lines=(
                    dict(line_no=1, account_code="6602", debit="10.00", department="RD", summary="迟到"),
                    dict(line_no=2, account_code="4001", credit="10.00", summary="贷"),
                ),
            ),
        )
    assert closed_err.value.status == 409

    # 3. 锁期仅锁合成核算期间：业务银行流水仍保留原业务日 2026-06-28 补录，并进入迟到差异队列
    recon.import_bank_entries(
        cash,
        schema.BankEntryImportRequest(
            batch_id="LATE-BK",
            entries=[dict(account_label="工行基本户", bank_txn_id="LATE-0628", direction="outflow", booked_on=date(2026, 6, 28), amount="25.00", counterparty="迟到方")],
        ),
    )
    recon_after_late = gl_reporting.reconcile_gl(audit, ledger_id="L-LCK", period="2026-06")
    assert any(x["source_ref"] == "LATE-0628" and x["business_date"] == "2026-06-28" for x in recon_after_late["late_business_items"])

    # 4. 授权重开：原锁期人 app2 不得自行重开（403）；缺原因拒绝（400）；独立复核人 app1 填原因重开成功
    with pytest.raises(WorkspaceError) as self_reopen:
        gl_reporting.reopen_period(
            app2, gl_reporting.PeriodCloseActionRequest(ledger_id="L-LCK", lock_book_version=4, period="2026-06", reference="RO-SELF", reason="自己重开"),
        )
    assert self_reopen.value.status == 403
    with pytest.raises(WorkspaceError) as no_reason:
        gl_reporting.reopen_period(
            app1, gl_reporting.PeriodCloseActionRequest(ledger_id="L-LCK", lock_book_version=4, period="2026-06", reference="RO-NOR", reason=""),
        )
    assert no_reason.value.status == 400
    ro = gl_reporting.reopen_period(
        app1, gl_reporting.PeriodCloseActionRequest(ledger_id="L-LCK", lock_book_version=4, period="2026-06", reference="RO-OK", reason="独立复核批准补录调整"),
    )
    assert ro["stage"] == "reopened" and ro["preserved_lock_version"] == 1
    coa_ver = ro["ledger_version"]

    # 5. 重开 2026-06 后补录对应迟到银行流水 LATE-0628 的 25.00 调整凭证 -> 重新锁定 2026-06 生成 v2，原 v1 快照完好保留！
    _draft_review_post(
        op, app1, cash, ledger_id="L-LCK", vver=3, coa_ver=coa_ver,
        period="2026-06", day=date(2026, 6, 28), src="LATE-ADJ-0628", ref="ADJ6",
        lines=(
            dict(line_no=1, account_code="6602", debit="25.00", department="RD", summary="补录迟到银行支出"),
            dict(line_no=2, account_code="1002", credit="25.00", summary="银行付款 LATE-0628"),
        ),
    )
    lck2 = gl_reporting.lock_period(
        app2, gl_reporting.PeriodCloseActionRequest(ledger_id="L-LCK", lock_book_version=5, period="2026-06", reference="LCK-V2"),
    )
    assert lck2["lock_version"] == 2 and lck2["stage"] == "locked"
    hist6 = gl_reporting.get_period_close(audit, ledger_id="L-LCK", period="2026-06")
    assert [l["lock_version"] for l in hist6["locks"]] == [1, 2]
    assert len(hist6["locks"][0]["posted_voucher_ids"]) == 1
    assert len(hist6["locks"][1]["posted_voucher_ids"]) == 2
    assert len(hist6["reopens"]) == 1 and hist6["reopens"][0]["reason"] == "独立复核批准补录调整"


@pytest.mark.skipif(not os.getenv("SG_TEST_DATABASE_URL"), reason="需隔离 PostgreSQL")
def test_pg_concurrent_lock_and_post_single_deterministic_outcome() -> None:
    """隔离 PostgreSQL 并发竞争：锁期与过账同时执行，只产生唯一确定结果（绝不允许锁期快照遗漏同期已过账凭证）。"""
    db = Database(os.environ["SG_TEST_DATABASE_URL"])
    try:
        users = story(db)
        op, app1, app2, cash, audit = users[1], users[2], users[3], users[4], users[5]
        coa_ver = seed_standard_ledger(users, "L-PG-LCK")
        # 制单并复核，但不立即过账；随后同时发起 post_voucher 与 lock_period！
        # 注意：未过账草稿存在时 lock_period 若先拿锁会因 unposted_draft_count > 0 返回 409，
        # 或 post_voucher 先拿锁过账后再由 lock_period 锁定并完整纳入该凭证！两种结果均完全确定一致！
        d = accounting.create_draft(
            op,
            accounting.VoucherDraftRequest(
                ledger_id="L-PG-LCK", voucher_version=0, coa_version=coa_ver, period="2026-06", voucher_date=date(2026, 6, 15),
                source_event_key="PG-RACE-1", source_version="v1", reference="R-D1",
                lines=(
                    dict(line_no=1, account_code="6602", debit="88.00", department="RD", summary="并发测试"),
                    dict(line_no=2, account_code="4001", credit="88.00", summary="贷"),
                ),
            ),
        )
        vid = d["voucher"]["voucher_id"]
        accounting.review_voucher(app1, accounting.VoucherReviewRequest(ledger_id="L-PG-LCK", voucher_version=1, voucher_id=vid, action="approve", reference="R-R1"))

        def worker(kind: str):
            try:
                if kind == "post":
                    return ("post", "ok", accounting.post_voucher(cash, accounting.VoucherPostRequest(ledger_id="L-PG-LCK", voucher_version=2, voucher_id=vid, reference="R-P1")))
                return ("lock", "ok", gl_reporting.lock_period(app2, gl_reporting.PeriodCloseActionRequest(ledger_id="L-PG-LCK", lock_book_version=0, period="2026-06", reference="R-L1")))
            except WorkspaceError as exc:
                return (kind, "err", exc.status)

        with ThreadPoolExecutor(2) as pool:
            out = dict((r[0], r[1:]) for r in pool.map(worker, ("post", "lock")))

        pc = gl_reporting.get_period_close(audit, ledger_id="L-PG-LCK", period="2026-06")
        if out["lock"][0] == "ok":
            # 若锁期成功，必然是在 post_voucher 之后执行且快照严格包含该已过账凭证
            assert out["post"][0] == "ok"
            assert vid in pc["locks"][0]["posted_voucher_ids"]
            assert pc["period_status"] == "closed"
        else:
            # 若锁期因草稿未过账而返回 409，则 post_voucher 成功且期间仍保持 open
            assert out["lock"][1] == 409 and out["post"][0] == "ok"
            assert pc["period_status"] == "open"
    finally:
        db.close()
