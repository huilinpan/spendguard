"""SG-60：预算预占转实际不重复占用、退款返还/不返还政策、归属调整、审批撤回、幂等、权限隔离与并发测试。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import os

import pytest

from payment_story import TODAY, story
from spendguard.app import budgets, http_models as schema
from spendguard.app.workspace import Database, WorkspaceError
from spendguard.match.budget_variance import build_budget_variance
from test_budgets import _alloc_req


@pytest.fixture
def users():
    db = Database()
    try:
        yield story(db)
    finally:
        db.close()


def _by_id(view_res: dict, bid: str) -> dict:
    return next(b for b in view_res["budgets"] if b["budget_id"] == bid)


def test_reserve_100_actualize_40_and_refund_10_both_policies_across_three_tiers(users) -> None:
    """验收核心：预占 100 转实际 40 后，未结预占 60 与实际 40 不重复占用；退款 10 分别演练允许返还与不返还；三级独立复算。"""
    op, approver, cashier, auditor = users[1], users[2], users[4], users[5]
    # story() 已有 ALL (company 90000) 和 BUD-IT (department RD 50000)，再加一个项目预算 BUD-PRJ (project P1 20000)
    budgets.allocate(approver, _alloc_req(2, budget_id="BUD-PRJ", scope_kind="project", department="RD", project="P1", limit="20000.00"), as_of=TODAY)
    ver = budgets.read(auditor).version
    tier_ids = ("ALL", "BUD-IT", "BUD-PRJ")

    # 1. 在公司、部门、项目三个层级同时预占 100.00
    for idx, bid in enumerate(tier_ids):
        budgets.mutate(
            op,
            schema.BudgetMutationInput(
                version=ver + idx,
                budget_id=bid,
                contract_no="CT-60",
                request_no="REQ-60-A",
                amount="100.00",
                operator="op",
                reference=f"RES-{bid}",
            ),
            action="reserve",
            as_of=TODAY,
        )
    ver = budgets.read(auditor).version

    # 2. 三个层级分别转实际 40.00 -> 未结预占 60.00 + 实际 40.00 = 总占用 100.00（绝不双计）
    for idx, bid in enumerate(tier_ids):
        res = budgets.convert_to_actual(
            cashier,
            budgets.BudgetActualizeRequest(
                version=ver + idx,
                budget_id=bid,
                contract_no="CT-60",
                request_no="REQ-60-A",
                amount="40.00",
                reference=f"ACT-{bid}",
                link_key="CT-60:REQ-60-A:PS-1",
            ),
            as_of=TODAY,
        )
        row = _by_id(res, bid)
        assert row["reserved_amount"] == "60.00"
        assert row["actual_amount"] == "40.00"
        assert row["utilized_amount"] == "100.00"
    ver = budgets.read(auditor).version

    # 校验预算偏差引擎亦不重复占用（利用额为 100.00 而非 140.00）
    var = build_budget_variance(budgets.read(auditor), company="合成", as_of=TODAY)
    for bid in tier_ids:
        vline = next(l for l in var.lines if l.budget_id == bid)
        assert vline.total_utilized.amount == vline.limit_amount.amount - vline.available_amount.amount
        assert str(vline.total_utilized.amount) == "100.00"

    # 超出剩余预占 60.00（如 60.01）转实际被拒
    with pytest.raises(WorkspaceError) as over_act:
        budgets.convert_to_actual(
            cashier,
            budgets.BudgetActualizeRequest(
                version=ver, budget_id="BUD-IT", contract_no="CT-60", request_no="REQ-60-A",
                amount="60.01", reference="ACT-OVER",
            ),
            as_of=TODAY,
        )
    assert over_act.value.status == 409

    # 3A. 退款 10.00 — 允许返还政策（return_to_budget）：BUD-IT 可用余额恢复 +10.00（总占用 90.00）
    res_ret = budgets.record_refund(
        cashier,
        budgets.BudgetRefundRequest(
            version=ver,
            budget_id="BUD-IT",
            contract_no="CT-60",
            request_no="REQ-60-A",
            amount="10.00",
            refund_policy="return_to_budget",
            cause="refund",
            reference="REF-RET-1",
            reason="供应商多收退回，按政策返还部门预算",
        ),
        as_of=TODAY,
    )
    dept_row = _by_id(res_ret, "BUD-IT")
    assert dept_row["reserved_amount"] == "60.00"
    assert dept_row["actual_amount"] == "30.00"
    assert dept_row["refunded_returned_amount"] == "10.00"
    assert dept_row["refunded_unreturned_amount"] == "0.00"
    assert dept_row["utilized_amount"] == "90.00"
    assert dept_row["available_amount"] == "49910.00"
    ver += 1

    # 3B. 退款 10.00 — 不返还政策（no_return）：BUD-PRJ 实际净额降为 30.00，但总占用维持 100.00，可用不增加
    res_noret = budgets.record_refund(
        cashier,
        budgets.BudgetRefundRequest(
            version=ver,
            budget_id="BUD-PRJ",
            contract_no="CT-60",
            request_no="REQ-60-A",
            amount="10.00",
            refund_policy="no_return",
            cause="credit_note",
            reference="REF-NORET-1",
            reason="红冲退款按项目冻结政策不返还可用额度",
        ),
        as_of=TODAY,
    )
    prj_row = _by_id(res_noret, "BUD-PRJ")
    assert prj_row["reserved_amount"] == "60.00"
    assert prj_row["actual_amount"] == "30.00"
    assert prj_row["refunded_returned_amount"] == "0.00"
    assert prj_row["refunded_unreturned_amount"] == "10.00"
    assert prj_row["utilized_amount"] == "100.00"
    assert prj_row["available_amount"] == "19900.00"

    # 4. 超额退款（实际仅剩 30.00，尝试退 30.01）阻断
    with pytest.raises(WorkspaceError):
        budgets.record_refund(
            cashier,
            budgets.BudgetRefundRequest(
                version=ver + 1, budget_id="BUD-PRJ", contract_no="CT-60", request_no="REQ-60-A",
                amount="30.01", refund_policy="return_to_budget", reference="REF-OVER", reason="超退",
            ),
            as_of=TODAY,
        )

    # 5. 三级独立复算 + 历史维度缺失进入待归属（禁止平均分摊）
    tiers = budgets.tier_summary(auditor, as_of=TODAY)
    assert tiers["proration_forbidden"] is True
    assert tiers["tiers"]["company"][0]["utilized_amount"] == "100.00"
    assert tiers["tiers"]["department"][0]["utilized_amount"] == "90.00"
    assert tiers["tiers"]["project"][0]["utilized_amount"] == "100.00"
    # story() 中初始账本 OLD (30,000.00) 缺乏部门/项目归属，单列待归属且未平均分摊
    assert tiers["unassigned"]["department_missing_amount"] == "30000.00"
    assert tiers["unassigned"]["project_missing_amount"] == "30000.00"


def test_budget_reattribution_atomic_and_insufficient_target_rejected(users) -> None:
    """归属变更原子迁出迁入并留存依据；目标余额不足整笔拒绝。"""
    op, approver, auditor = users[1], users[2], users[5]
    budgets.allocate(approver, _alloc_req(2, budget_id="BUD-SALES", scope_kind="department", department="SALES", limit="50.00"), as_of=TODAY)
    budgets.mutate(
        op,
        schema.BudgetMutationInput(
            version=3, budget_id="BUD-IT", contract_no="CT-MV", request_no="REQ-MV",
            amount="60.00", operator="op", reference="RES-MV",
        ),
        action="reserve",
        as_of=TODAY,
    )
    # 目标 BUD-SALES 仅 50.00，迁 60.00 必须失败且源预算不受影响
    with pytest.raises(WorkspaceError) as exc:
        budgets.reattribute(
            approver,
            budgets.BudgetReattributeRequest(
                version=4, source_budget_id="BUD-IT", target_budget_id="BUD-SALES",
                contract_no="CT-MV", request_no="REQ-MV", amount="60.00",
                reference="MV-FAIL", reason="调往销售部",
            ),
            as_of=TODAY,
        )
    assert exc.value.status == 409
    assert budgets.read(auditor).balance("BUD-IT").reserved_amount.amount == budgets.Decimal("60.00")

    # 迁 40.00 至 BUD-SALES -> 源余 20.00，目标占 40.00，事件保留 source_budget_id 与原因
    ok = budgets.reattribute(
        approver,
        budgets.BudgetReattributeRequest(
            version=4, source_budget_id="BUD-IT", target_budget_id="BUD-SALES",
            contract_no="CT-MV", request_no="REQ-MV", amount="40.00",
            reference="MV-OK", reason="组织架构调整改归销售部", idempotency_key="IDEM-MV",
        ),
        as_of=TODAY,
    )
    assert _by_id(ok, "BUD-IT")["reserved_amount"] == "20.00"
    assert _by_id(ok, "BUD-SALES")["reserved_amount"] == "40.00"
    assert any(e["action"] == "reattribute" and e["source_budget_id"] == "BUD-IT" for e in ok["events"])

    # 幂等重放不重复迁出
    dup = budgets.reattribute(
        approver,
        budgets.BudgetReattributeRequest(
            version=4, source_budget_id="BUD-IT", target_budget_id="BUD-SALES",
            contract_no="CT-MV", request_no="REQ-MV", amount="40.00",
            reference="MV-OK", reason="组织架构调整改归销售部", idempotency_key="IDEM-MV",
        ),
        as_of=TODAY,
    )
    assert dup["duplicate"] is True
    assert _by_id(dup, "BUD-IT")["reserved_amount"] == "20.00"


def test_partial_actualize_then_release_withdrawal_cross_period_roles_and_isolation(users) -> None:
    """部分转实际后释放余量保留实际留痕、跨期调整标注、权限拦截、幂等与跨企业隔离。"""
    op, approver, cashier, auditor = users[1], users[2], users[4], users[5]
    budgets.allocate(approver, _alloc_req(2, budget_id="BUD-NEXT", scope_kind="department", department="RD", limit="1000.00"), as_of=TODAY)
    budgets.mutate(
        op,
        schema.BudgetMutationInput(
            version=3, budget_id="BUD-IT", contract_no="CT-W", request_no="REQ-W",
            amount="100.00", operator="op", reference="RES-W",
        ),
        action="reserve",
        as_of=TODAY,
    )
    # 权限拦截：经办不可转实际/退款/归属调整；出纳不可归属调整
    with pytest.raises(WorkspaceError) as e_op:
        budgets.convert_to_actual(
            op,
            budgets.BudgetActualizeRequest(
                version=4, budget_id="BUD-IT", contract_no="CT-W", request_no="REQ-W",
                amount="40.00", reference="ACT-DENY",
            ),
            as_of=TODAY,
        )
    assert e_op.value.status == 403
    with pytest.raises(WorkspaceError) as e_cash:
        budgets.reattribute(
            cashier,
            budgets.BudgetReattributeRequest(
                version=4, source_budget_id="BUD-IT", target_budget_id="BUD-NEXT",
                contract_no="CT-W", request_no="REQ-W", amount="20.00",
                cause="cross_period_adjust", reference="XP-DENY", reason="跨期",
            ),
            as_of=TODAY,
        )
    assert e_cash.value.status == 403

    # 转实际 40.00（含幂等键）
    act_req = budgets.BudgetActualizeRequest(
        version=4, budget_id="BUD-IT", contract_no="CT-W", request_no="REQ-W",
        amount="40.00", reference="ACT-W", idempotency_key="IDEM-ACT-W",
    )
    act = budgets.convert_to_actual(cashier, act_req, as_of=TODAY)
    assert not act["duplicate"]
    assert budgets.convert_to_actual(cashier, act_req, as_of=TODAY)["duplicate"] is True

    # 跨期调整：把剩余 60.00 中的 20.00 调入 BUD-NEXT（cause=cross_period_adjust）
    xp = budgets.reattribute(
        approver,
        budgets.BudgetReattributeRequest(
            version=5, source_budget_id="BUD-IT", target_budget_id="BUD-NEXT",
            contract_no="CT-W", request_no="REQ-W", amount="20.00",
            cause="cross_period_adjust", reference="XP-OK", reason="跨期结转至下期预算",
        ),
        as_of=TODAY,
    )
    assert _by_id(xp, "BUD-IT")["reserved_amount"] == "40.00"
    assert _by_id(xp, "BUD-IT")["actual_amount"] == "40.00"
    assert _by_id(xp, "BUD-NEXT")["reserved_amount"] == "20.00"
    assert any(e["cause"] == "cross_period_adjust" for e in xp["events"])

    # 审批撤回释放 BUD-IT 剩余未转实际预占 40.00 -> reserved 归零，actual 仍为 40.00
    rel = budgets.mutate(
        cashier,
        schema.BudgetMutationInput(
            version=7, budget_id="BUD-IT", contract_no="CT-W", request_no="REQ-W",
            amount="40.00", operator="cashier", reference="REL-W", reason="余量审批撤回释放",
        ),
        action="release",
        as_of=TODAY,
    )
    row = _by_id(rel, "BUD-IT")
    assert row["reserved_amount"] == "0.00"
    assert row["actual_amount"] == "40.00"
    assert row["utilized_amount"] == "40.00"

    # 跨企业隔离
    other = story(users[0].db)
    other_tiers = budgets.tier_summary(other[5], as_of=TODAY)
    assert all(b["actual_amount"] == "0.00" for b in other_tiers["tiers"]["department"])


@pytest.mark.skipif(not os.getenv("SG_TEST_DATABASE_URL"), reason="需隔离 PostgreSQL")
def test_pg_concurrent_budget_actualize_no_double_deduction() -> None:
    """隔离 PostgreSQL 并发转实际：两线程同时基于 version=3 各转 60.00（预占仅 100.00）-> 仅一方成功，绝不双计或负余量。"""
    db = Database(os.environ["SG_TEST_DATABASE_URL"])
    try:
        users = story(db)
        op, cashier, auditor = users[1], users[4], users[5]
        budgets.mutate(
            op,
            schema.BudgetMutationInput(
                version=2, budget_id="BUD-IT", contract_no="CT-PG", request_no="REQ-PG",
                amount="100.00", operator="op", reference="RES-PG",
            ),
            action="reserve",
            as_of=TODAY,
        )

        def run(i: int):
            try:
                return budgets.convert_to_actual(
                    cashier,
                    budgets.BudgetActualizeRequest(
                        version=3, budget_id="BUD-IT", contract_no="CT-PG", request_no="REQ-PG",
                        amount="60.00", reference=f"ACT-PG-{i}",
                    ),
                    as_of=TODAY,
                )
            except WorkspaceError as exc:
                return exc.status

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(run, (0, 1)))
        assert results.count(409) == 1
        bal = budgets.read(auditor).balance("BUD-IT")
        assert str(bal.reserved_amount.amount) == "40.00"
        assert str(bal.actual_amount.amount) == "60.00"
        assert str(bal.utilized_amount.amount) == "100.00"
    finally:
        db.close()
