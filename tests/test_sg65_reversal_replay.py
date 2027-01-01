"""SG-65：反向凭证、部分冲销（100->30 净 70）、防重冲/超冲 70.01、跨期修正不改原期与总账明细回放测试。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date
import os

import pytest

from payment_story import story
from spendguard.app import accounting
from spendguard.app.workspace import Database, WorkspaceError
from test_sg62_accounting_setup import seed_standard_ledger


@pytest.fixture
def db():
    inst = Database()
    try:
        yield inst
    finally:
        inst.close()


def _draft_review_post(op, app1, cash, *, ledger_id: str, vver: int, coa_ver: int, period: str, day: date, src: str, lines, ref: str):
    d = accounting.create_draft(
        op,
        accounting.VoucherDraftRequest(
            ledger_id=ledger_id, voucher_version=vver, coa_version=coa_ver, period=period, voucher_date=day,
            source_event_key=src, source_version="v1", reference=f"{ref}-D", lines=lines,
        ),
    )
    vid = d["voucher"]["voucher_id"]
    accounting.review_voucher(
        app1, accounting.VoucherReviewRequest(ledger_id=ledger_id, voucher_version=vver + 1, voucher_id=vid, action="approve", reference=f"{ref}-R"),
    )
    p = accounting.post_voucher(
        cash, accounting.VoucherPostRequest(ledger_id=ledger_id, voucher_version=vver + 2, voucher_id=vid, reference=f"{ref}-P"),
    )
    return p["voucher"], vver + 3


def test_partial_reversal_100_minus_30_net_70_over_reversal_rejected_cross_period_and_rollback_readonly(db) -> None:
    """验收核心：原凭证 100.00 冲销 30.00 后净额 70.00；重冲与再冲 70.01 拒绝；跨期不改原期且每期平衡；关闭过账后仍可读。"""
    users = story(db)
    admin, op, app1, _, cash, audit = users
    coa_ver = seed_standard_ledger(users, "L-REV")

    # 1. 2026-06 过账原凭证 100.00（借 管理费用 100 / 贷 应付账款 100）
    orig, vver = _draft_review_post(
        op, app1, cash, ledger_id="L-REV", vver=0, coa_ver=coa_ver,
        period="2026-06", day=date(2026, 6, 20), src="SRC-ORIG-100", ref="ORIG",
        lines=(
            dict(line_no=1, account_code="6602", debit="100.00", department="RD", summary="六月咨询费"),
            dict(line_no=2, account_code="2202", credit="100.00", counterparty="合成供应商", summary="应付咨询费"),
        ),
    )
    orig_id = orig["voucher_id"]
    june_before = accounting.get_trial_balance(audit, ledger_id="L-REV", period="2026-06")
    assert june_before["totals"]["ending_debit"] == "100.00" and june_before["balanced"] is True

    # 2. 在 2026-07 制作部分冲销草稿 30.00（跨期修正）：草稿未过账绝不改变余额或原凭证净额！
    rev_lines_30 = (
        dict(line_no=1, account_code="2202", debit="30.00", counterparty="合成供应商", summary="部分冲销 30"),
        dict(line_no=2, account_code="6602", credit="30.00", department="RD", summary="部分冲销 30"),
    )
    rev_draft = accounting.create_reversal_draft(
        op,
        accounting.VoucherReverseRequest(
            ledger_id="L-REV", voucher_version=vver, coa_version=coa_ver,
            reverses_voucher_id=orig_id, correction_kind="partial_reversal",
            period="2026-07", voucher_date=date(2026, 7, 5),
            source_event_key="SRC-REV-30", source_version="v1",
            lines=rev_lines_30, reference="REV30-D", note="跨期多计部分冲销 30.00",
        ),
    )
    rev_vid = rev_draft["voucher"]["voucher_id"]
    vver += 1
    # 未过账前，原凭证净额仍为 100.00，2026-07 余额仍为 100.00
    assert accounting.get_trial_balance(audit, ledger_id="L-REV", period="2026-07")["totals"]["ending_debit"] == "100.00"
    orig_mid = next(v for v in accounting.list_vouchers(audit, ledger_id="L-REV")["vouchers"] if v["voucher_id"] == orig_id)
    assert orig_mid["net_amount"]["amount"] == "100.00"

    # 复核并过账 30.00 部分冲销
    accounting.review_voucher(
        app1, accounting.VoucherReviewRequest(ledger_id="L-REV", voucher_version=vver, voucher_id=rev_vid, action="approve", reference="REV30-R"),
    )
    vver += 1
    accounting.post_voucher(
        cash, accounting.VoucherPostRequest(ledger_id="L-REV", voucher_version=vver, voucher_id=rev_vid, reference="REV30-P"),
    )
    vver += 1

    # 原凭证净额精确为 70.00，且 2026-06 已归档结果毫发无损，2026-07 期末为 70.00 且两期均试算平衡！
    orig_after = next(v for v in accounting.list_vouchers(audit, ledger_id="L-REV")["vouchers"] if v["voucher_id"] == orig_id)
    assert orig_after["total_amount"]["amount"] == "100.00"
    assert orig_after["posted_reversed_amount"]["amount"] == "30.00"
    assert orig_after["net_amount"]["amount"] == "70.00"
    assert rev_vid in orig_after["reversal_voucher_ids"]

    june_after = accounting.get_trial_balance(audit, ledger_id="L-REV", period="2026-06")
    assert june_after == june_before  # 跨期修正绝不改变原期间归档结果！
    july_tb = accounting.get_trial_balance(audit, ledger_id="L-REV", period="2026-07")
    assert july_tb["balanced"] is True
    assert july_tb["totals"]["opening_debit"] == "100.00"
    assert july_tb["totals"]["period_debit"] == "30.00"
    assert july_tb["totals"]["ending_debit"] == "70.00"

    # 3. 禁止重复全额冲销，禁止再冲 70.01（超过剩余 70.00）
    with pytest.raises(WorkspaceError) as dup_full:
        accounting.create_reversal_draft(
            op,
            accounting.VoucherReverseRequest(
                ledger_id="L-REV", voucher_version=vver, coa_version=coa_ver,
                reverses_voucher_id=orig_id, correction_kind="reversal",
                period="2026-07", voucher_date=date(2026, 7, 6),
                source_event_key="SRC-DUP-FULL", source_version="v1", reference="DUP-FULL", note="试图全冲",
            ),
        )
    assert dup_full.value.status == 409

    with pytest.raises(WorkspaceError) as over_rev:
        accounting.create_reversal_draft(
            op,
            accounting.VoucherReverseRequest(
                ledger_id="L-REV", voucher_version=vver, coa_version=coa_ver,
                reverses_voucher_id=orig_id, correction_kind="partial_reversal",
                period="2026-07", voucher_date=date(2026, 7, 6),
                source_event_key="SRC-OVER", source_version="v1", reference="OVER-7001", note="试图超冲 70.01",
                lines=(
                    dict(line_no=1, account_code="2202", debit="70.01", counterparty="合成供应商", summary="超冲"),
                    dict(line_no=2, account_code="6602", credit="70.01", department="RD", summary="超冲"),
                ),
            ),
        )
    assert over_rev.value.status == 409

    # 4. 制作替代凭证（replacement）关联原凭证并过账
    rep = accounting.create_reversal_draft(
        op,
        accounting.VoucherReverseRequest(
            ledger_id="L-REV", voucher_version=vver, coa_version=coa_ver,
            reverses_voucher_id=orig_id, correction_kind="replacement",
            period="2026-07", voucher_date=date(2026, 7, 8),
            source_event_key="SRC-REP-80", source_version="v2", reference="REP80-D", note="重估后替代凭证 80.00",
            lines=(
                dict(line_no=1, account_code="6602", debit="80.00", department="RD", summary="替代咨询费"),
                dict(line_no=2, account_code="2202", credit="80.00", counterparty="合成供应商", summary="替代应付"),
            ),
        ),
    )
    rep_vid = rep["voucher"]["voucher_id"]
    assert rep["voucher"]["replaces_voucher_id"] == orig_id
    accounting.review_voucher(app1, accounting.VoucherReviewRequest(ledger_id="L-REV", voucher_version=vver + 1, voucher_id=rep_vid, action="approve", reference="REP80-R"))
    accounting.post_voucher(cash, accounting.VoucherPostRequest(ledger_id="L-REV", voucher_version=vver + 2, voucher_id=rep_vid, reference="REP80-P"))
    vver += 3

    # 5. 按科目/来源/凭证号/期间回放总账与明细；验证回退办法（关闭过账入口后仍保留只读查询）
    replay_acct = accounting.query_ledger_replay(audit, ledger_id="L-REV", account_code="6602")
    assert len(replay_acct["detail_entries"]) == 3
    replay_src = accounting.query_ledger_replay(audit, ledger_id="L-REV", source_event_key="SRC-ORIG-100")
    assert len(replay_src["vouchers"]) == 1 and replay_src["vouchers"][0]["voucher_no"] == "V-2026-06-0001"
    replay_vno = accounting.query_ledger_replay(audit, ledger_id="L-REV", voucher_no="V-2026-06-0001")
    assert replay_vno["vouchers"][0]["net_amount"]["amount"] == "70.00"

    # 回退办法：关闭过账入口，禁止新增过账但保留已过账只读查询
    accounting.toggle_ledger(admin, accounting.LedgerToggleRequest(ledger_id="L-REV", version=coa_ver, enabled=False, reference="ROLLBACK-OFF"))
    readonly_after_off = accounting.query_ledger_replay(audit, ledger_id="L-REV", period="2026-07")
    assert readonly_after_off["trial_balance"]["balanced"] is True
    assert readonly_after_off["trial_balance"]["totals"]["ending_debit"] == "150.00"


@pytest.mark.skipif(not os.getenv("SG_TEST_DATABASE_URL"), reason="需隔离 PostgreSQL")
def test_pg_concurrent_partial_reversals_cannot_exceed_original() -> None:
    """隔离 PostgreSQL 并发部分冲销：对 100.00 原凭证并发过账两张 60.00 部分冲销 -> 仅一张成功，净额不负。"""
    db = Database(os.environ["SG_TEST_DATABASE_URL"])
    try:
        users = story(db)
        op, app1, cash, audit = users[1], users[2], users[4], users[5]
        coa_ver = seed_standard_ledger(users, "L-PG-REV")
        orig, vver = _draft_review_post(
            op, app1, cash, ledger_id="L-PG-REV", vver=0, coa_ver=coa_ver,
            period="2026-06", day=date(2026, 6, 15), src="PG-ORIG-100", ref="PO",
            lines=(
                dict(line_no=1, account_code="1002", debit="100.00", summary="借"),
                dict(line_no=2, account_code="4001", credit="100.00", summary="贷"),
            ),
        )
        orig_id = orig["voucher_id"]
        rev60 = (
            dict(line_no=1, account_code="4001", debit="60.00", summary="冲 60"),
            dict(line_no=2, account_code="1002", credit="60.00", summary="冲 60"),
        )
        r1 = accounting.create_reversal_draft(
            op,
            accounting.VoucherReverseRequest(
                ledger_id="L-PG-REV", voucher_version=vver, coa_version=coa_ver,
                reverses_voucher_id=orig_id, correction_kind="partial_reversal",
                period="2026-06", voucher_date=date(2026, 6, 16),
                source_event_key="PG-REV-A", source_version="v1", lines=rev60, reference="PR1", note="冲 A",
            ),
        )
        r2 = accounting.create_reversal_draft(
            op,
            accounting.VoucherReverseRequest(
                ledger_id="L-PG-REV", voucher_version=vver + 1, coa_version=coa_ver,
                reverses_voucher_id=orig_id, correction_kind="partial_reversal",
                period="2026-06", voucher_date=date(2026, 6, 16),
                source_event_key="PG-REV-B", source_version="v1", lines=rev60, reference="PR2", note="冲 B",
            ),
        )
        v1, v2 = r1["voucher"]["voucher_id"], r2["voucher"]["voucher_id"]
        accounting.review_voucher(app1, accounting.VoucherReviewRequest(ledger_id="L-PG-REV", voucher_version=vver + 2, voucher_id=v1, action="approve", reference="PR1-R"))
        accounting.review_voucher(app1, accounting.VoucherReviewRequest(ledger_id="L-PG-REV", voucher_version=vver + 3, voucher_id=v2, action="approve", reference="PR2-R"))
        post_ver = vver + 4

        def run(i: int):
            try:
                return accounting.post_voucher(
                    cash, accounting.VoucherPostRequest(ledger_id="L-PG-REV", voucher_version=post_ver, voucher_id=(v1, v2)[i], reference=f"PR-P-{i}"),
                )
            except WorkspaceError as exc:
                return exc.status

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(run, (0, 1)))
        assert results.count(409) == 1
        loser = v2 if isinstance(results[0], dict) else v1
        with pytest.raises(WorkspaceError) as over_after:
            accounting.post_voucher(
                cash, accounting.VoucherPostRequest(ledger_id="L-PG-REV", voucher_version=post_ver + 1, voucher_id=loser, reference="PR-RETRY-OVER"),
            )
        assert over_after.value.status == 409
        orig_now = next(v for v in accounting.list_vouchers(audit, ledger_id="L-PG-REV")["vouchers"] if v["voucher_id"] == orig_id)
        assert orig_now["net_amount"]["amount"] == "40.00"
    finally:
        db.close()
