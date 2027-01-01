"""SG-63：期初余额预检、双人独立确认、差 0.01/缺往来维度/重复期初拦截、中断无半批与试算平衡测试。"""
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


def test_opening_1000_balanced_dual_confirm_rejects_penny_diff_missing_dim_and_repeat(db) -> None:
    """验收核心：借方 1,000.00 与贷方 1,000.00 平衡；差 0.01、缺往来维度与重复期初均不能落账；双人确认后生效。"""
    users = story(db)
    admin, op, app1, _, cash, audit = users
    seed_standard_ledger(users, "L-OP")

    # 1. 预检差 0.01 -> 不平衡且零落账
    bad_penny = accounting.preview_opening(
        op,
        accounting.OpeningPreviewRequest(
            ledger_id="L-OP", period="2026-06", as_of=date(2026, 6, 1),
            lines=(
                dict(account_code="1002", side="debit", amount="1000.00"),
                dict(account_code="4001", side="credit", amount="999.99"),
            ),
        ),
    )
    assert bad_penny["ok"] is False and bad_penny["balanced"] is False and bad_penny["diff"] == "0.01"
    with pytest.raises(WorkspaceError) as e_penny:
        accounting.submit_opening(
            op,
            accounting.OpeningSubmitRequest(
                ledger_id="L-OP", opening_version=0, period="2026-06", as_of=date(2026, 6, 1),
                batch_id="B-BAD-1", reference="OB-BAD-1",
                lines=(
                    dict(account_code="1002", side="debit", amount="1000.00"),
                    dict(account_code="4001", side="credit", amount="999.99"),
                ),
            ),
        )
    assert e_penny.value.status == 400

    # 2. 缺往来维度（1122 应收账款必选 counterparty）-> 预检与提交均拒绝，不留半批
    bad_dim = accounting.preview_opening(
        op,
        accounting.OpeningPreviewRequest(
            ledger_id="L-OP", period="2026-06", as_of=date(2026, 6, 1),
            lines=(
                dict(account_code="1122", side="debit", amount="1000.00"),
                dict(account_code="4001", side="credit", amount="1000.00"),
            ),
        ),
    )
    assert bad_dim["ok"] is False and any("counterparty" in x for x in bad_dim["issues"])
    with pytest.raises(WorkspaceError) as e_dim:
        accounting.submit_opening(
            op,
            accounting.OpeningSubmitRequest(
                ledger_id="L-OP", opening_version=0, period="2026-06", as_of=date(2026, 6, 1),
                batch_id="B-BAD-DIM", reference="OB-BAD-DIM",
                lines=(
                    dict(account_code="1122", side="debit", amount="1000.00"),
                    dict(account_code="4001", side="credit", amount="1000.00"),
                ),
            ),
        )
    assert e_dim.value.status == 400

    # 确认数据库零半批残留
    with db.transaction() as q:
        assert q("SELECT COUNT(*) FROM sg_gl_openings WHERE owner=?", (admin.owner,)).fetchone()[0] == 0

    # 3. 合法平衡期初 1,000.00（借 1002 600.00 + 借 1122 客户甲 400.00 = 贷 4001 1,000.00）
    valid_lines = (
        dict(account_code="1002", side="debit", amount="600.00"),
        dict(account_code="1122", side="debit", amount="400.00", counterparty="合成客户甲"),
        dict(account_code="4001", side="credit", amount="1000.00"),
    )
    prev = accounting.preview_opening(
        op, accounting.OpeningPreviewRequest(ledger_id="L-OP", period="2026-06", as_of=date(2026, 6, 1), lines=valid_lines),
    )
    assert prev["ok"] is True and prev["balanced"] is True
    assert prev["total_debit"] == "1000.00" and prev["total_credit"] == "1000.00"

    # 第一人提交 + 幂等重放不双计
    sub_req = accounting.OpeningSubmitRequest(
        ledger_id="L-OP", opening_version=0, period="2026-06", as_of=date(2026, 6, 1),
        batch_id="B-OPEN-1", lines=valid_lines, reference="OB-SUB-1", idempotency_key="IDEM-OB-SUB",
    )
    sub = accounting.submit_opening(op, sub_req)
    assert not sub["duplicate"] and sub["status"] == "pending_second_confirm"
    assert accounting.submit_opening(op, sub_req)["duplicate"] is True

    # 未完成双人确认前，试算平衡不含该期初
    tb_before = accounting.get_trial_balance(audit, ledger_id="L-OP", period="2026-06")
    assert tb_before["has_confirmed_opening"] is False
    assert tb_before["totals"]["opening_debit"] == "0.00"

    oid = sub["event"]["opening_id"]
    # 提交人自审自批 -> 403 拒绝
    with pytest.raises(WorkspaceError) as self_conf:
        accounting.confirm_opening(
            op,
            accounting.OpeningConfirmRequest(
                ledger_id="L-OP", opening_version=1, opening_id=oid,
                expected_digest=prev["digest"], reference="SELF-CONF",
            ),
        )
    assert self_conf.value.status == 403

    # 无授权管理员不可确认 -> 403
    with pytest.raises(WorkspaceError) as adm_conf:
        accounting.confirm_opening(
            admin,
            accounting.OpeningConfirmRequest(
                ledger_id="L-OP", opening_version=1, opening_id=oid,
                expected_digest=prev["digest"], reference="ADM-CONF",
            ),
        )
    assert adm_conf.value.status == 403

    # 第二人独立确认生效 + 幂等重放
    conf_req = accounting.OpeningConfirmRequest(
        ledger_id="L-OP", opening_version=1, opening_id=oid,
        expected_digest=prev["digest"], reference="OB-CONF-1", idempotency_key="IDEM-OB-CONF",
    )
    conf = accounting.confirm_opening(app1, conf_req)
    assert not conf["duplicate"] and conf["status"] == "confirmed"
    assert accounting.confirm_opening(app1, conf_req)["duplicate"] is True

    # 试算平衡精确为 1,000.00 / 1,000.00
    tb = accounting.get_trial_balance(audit, ledger_id="L-OP", period="2026-06")
    assert tb["has_confirmed_opening"] is True and tb["balanced"] is True
    assert tb["totals"]["opening_debit"] == "1000.00"
    assert tb["totals"]["opening_credit"] == "1000.00"
    assert tb["totals"]["ending_debit"] == "1000.00"
    assert tb["totals"]["ending_credit"] == "1000.00"

    # 期初启用后重复提交新期初 -> 409 拒绝（必须通过调整凭证更正）
    with pytest.raises(WorkspaceError) as dup_open:
        accounting.submit_opening(
            op,
            accounting.OpeningSubmitRequest(
                ledger_id="L-OP", opening_version=2, period="2026-06", as_of=date(2026, 6, 1),
                batch_id="B-OPEN-2", lines=valid_lines, reference="OB-SUB-2",
            ),
        )
    assert dup_open.value.status == 409


def test_opening_import_interruption_rolls_back_zero_partial_batch(db, monkeypatch) -> None:
    """导入中断回滚验证：写入后模拟事务中断，数据库零半批残留，重跑可干净成功。"""
    users = story(db)
    admin, op = users[0], users[1]
    seed_standard_ledger(users, "L-ROLL")
    lines = (
        dict(account_code="1002", side="debit", amount="1000.00"),
        dict(account_code="4001", side="credit", amount="1000.00"),
    )
    orig_insert = accounting._insert_opening_event

    def crash_after_insert(q, owner, ev):
        orig_insert(q, owner, ev)
        raise RuntimeError("模拟期初落账中断")

    monkeypatch.setattr(accounting, "_insert_opening_event", crash_after_insert)
    with pytest.raises(RuntimeError, match="模拟期初落账中断"):
        accounting.submit_opening(
            op,
            accounting.OpeningSubmitRequest(
                ledger_id="L-ROLL", opening_version=0, period="2026-06", as_of=date(2026, 6, 1),
                batch_id="B-CRASH", lines=lines, reference="OB-CRASH",
            ),
        )
    with db.transaction() as q:
        assert q("SELECT COUNT(*) FROM sg_gl_openings WHERE owner=?", (admin.owner,)).fetchone()[0] == 0
    monkeypatch.setattr(accounting, "_insert_opening_event", orig_insert)
    ok = accounting.submit_opening(
        op,
        accounting.OpeningSubmitRequest(
            ledger_id="L-ROLL", opening_version=0, period="2026-06", as_of=date(2026, 6, 1),
            batch_id="B-CRASH", lines=lines, reference="OB-CRASH",
        ),
    )
    assert ok["opening_version"] == 1


@pytest.mark.skipif(not os.getenv("SG_TEST_DATABASE_URL"), reason="需隔离 PostgreSQL")
def test_pg_concurrent_opening_confirm_single_winner() -> None:
    """隔离 PostgreSQL 并发确认期初：两线程基于 opening_version=1 同时确认 -> 仅一方成功，无双计。"""
    db = Database(os.environ["SG_TEST_DATABASE_URL"])
    try:
        users = story(db)
        op, app1, audit = users[1], users[2], users[5]
        seed_standard_ledger(users, "L-PG-OP")
        lines = (
            dict(account_code="1002", side="debit", amount="1000.00"),
            dict(account_code="4001", side="credit", amount="1000.00"),
        )
        sub = accounting.submit_opening(
            op,
            accounting.OpeningSubmitRequest(
                ledger_id="L-PG-OP", opening_version=0, period="2026-06", as_of=date(2026, 6, 1),
                batch_id="PG-OB-1", lines=lines, reference="PG-SUB",
            ),
        )
        oid, dig = sub["event"]["opening_id"], sub["event"]["digest"]

        def run(i: int):
            try:
                return accounting.confirm_opening(
                    app1,
                    accounting.OpeningConfirmRequest(
                        ledger_id="L-PG-OP", opening_version=1, opening_id=oid,
                        expected_digest=dig, reference=f"PG-CONF-{i}",
                    ),
                )
            except WorkspaceError as exc:
                return exc.status

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(run, (0, 1)))
        assert results.count(409) == 1
        tb = accounting.get_trial_balance(audit, ledger_id="L-PG-OP", period="2026-06")
        assert tb["totals"]["opening_debit"] == "1000.00" and tb["balanced"] is True
    finally:
        db.close()
