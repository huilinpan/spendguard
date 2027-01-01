"""SG-70：滚动预算与审批版本（调剂总额不变、未审批不生效、旧版本/超可用/跨范围/自批拦截、历史版本回放与并发控制）。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date
import secrets
import threading

import pytest

from spendguard.app import budgets, http_models as schema, treasury_v52
from spendguard.app.workspace import Database, Workspace, WorkspaceError

D01 = date(2026, 6, 1)
D10 = date(2026, 6, 10)
D15 = date(2026, 6, 15)
D20 = date(2026, 6, 20)
P_START = date(2026, 4, 1)
P_END = date(2026, 6, 30)


def _alloc(version: int, *, budget_id: str, scope_kind: str, limit: str,
           department: str | None = None, project: str | None = None) -> schema.BudgetAllocationInput:
    return schema.BudgetAllocationInput(
        version=version,
        budget_id=budget_id,
        scope_kind=scope_kind,
        department=department,
        project=project,
        period="2026-Q2",
        period_start=P_START,
        period_end=P_END,
        limit_amount=limit,
        operator="approver",
        reference=f"ALLOC-{budget_id}-{version}",
    )


def _make_users(db: Database, name: str = "滚动预算合成公司"):
    owner = secrets.token_hex(16)
    with db.transaction() as q:
        q("INSERT INTO sg_accounts VALUES (?,?,?,?,?)", (owner, owner, name, "00" * 16, "00" * 64))
        q("INSERT INTO sg_members VALUES (?,?,'admin',1,1)", (owner, owner))
    users = [Workspace(db, owner, name, role="admin", actor=owner)]
    for role in ("operator", "approver", "approver", "cashier", "auditor"):
        actor = secrets.token_hex(16)
        with db.transaction() as q:
            q("INSERT INTO sg_accounts VALUES (?,?,?,?,?)", (actor, actor, name, "00" * 16, "00" * 64))
            q("INSERT INTO sg_members VALUES (?,?,?,1,1)", (actor, owner, role))
        users.append(Workspace(db, owner, name, actor=actor, role=role))
    return users


@pytest.fixture
def env():
    db = Database()
    try:
        users = _make_users(db)
        yield db, users
    finally:
        db.close()


def _setup_three_tiers(approver) -> int:
    budgets.allocate(approver, _alloc(0, budget_id="ALL", scope_kind="company", limit="90000.00"), as_of=D01)
    budgets.allocate(approver, _alloc(1, budget_id="BUD-IT", scope_kind="department", department="RD", limit="50000.00"), as_of=D01)
    budgets.allocate(approver, _alloc(2, budget_id="BUD-SALES", scope_kind="department", department="SALES", limit="10000.00"), as_of=D01)
    budgets.allocate(approver, _alloc(3, budget_id="BUD-PRJ", scope_kind="project", department="RD", project="P1", limit="15000.00"), as_of=D01)
    return budgets.read(approver).version


def test_transfer_500_total_unchanged_unapproved_inert_and_historical_replay(env) -> None:
    """验收核心：转出 500.00 + 转入 500.00 部门合计不变、企业总预算不变、未审批不生效、旧日期按旧版本回放。"""
    _, users = env
    op, approver, auditor = users[1], users[2], users[5]
    bver = _setup_three_tiers(approver)

    before = treasury_v52.get_rolling_budgets(auditor, as_of=D15)
    assert before["parent_child_sum_forbidden"] is True
    assert before["tier_totals"]["company"]["active"] == "90000.00"
    assert before["tier_totals"]["department"]["active"] == "60000.00"  # 50000 + 10000

    # 1. 提交调剂提案：从 BUD-IT 转出 500.00 至 BUD-SALES，生效日 D15
    prop = treasury_v52.propose_budget_revision(
        op,
        treasury_v52.BudgetRevisionProposeRequest(
            revision_version=0,
            expected_budget_version=bver,
            proposal_id="TR-500",
            kind="transfer",
            effective_on=D15,
            from_budget_id="BUD-IT",
            to_budget_id="BUD-SALES",
            amount="500.00",
            reference="REF-TR-500",
            reason="二季度研发向销售调剂 500 元",
            idempotency_key="idem-tr-500",
        ),
    )
    assert prop["effective"] is False
    assert prop["duplicate"] is False

    # 幂等重放不重复写入
    dup = treasury_v52.propose_budget_revision(
        op,
        treasury_v52.BudgetRevisionProposeRequest(
            revision_version=0,
            expected_budget_version=bver,
            proposal_id="TR-500",
            kind="transfer",
            effective_on=D15,
            from_budget_id="BUD-IT",
            to_budget_id="BUD-SALES",
            amount="500.00",
            reference="REF-TR-500",
            reason="二季度研发向销售调剂 500 元",
            idempotency_key="idem-tr-500",
        ),
    )
    assert dup["duplicate"] is True

    # 2. 未审批前在用预算完全不变，仅在待审批变更区展示
    mid = treasury_v52.get_rolling_budgets(auditor, as_of=D15)
    dept_mid = {r["budget_id"]: r for r in mid["tiers"]["department"]}
    assert dept_mid["BUD-IT"]["active_budget"] == "50000.00"
    assert dept_mid["BUD-IT"]["pending_transfer_out"] == "500.00"
    assert dept_mid["BUD-SALES"]["active_budget"] == "10000.00"
    assert dept_mid["BUD-SALES"]["pending_change_in"] == "500.00"
    assert len(mid["pending_changes"]) == 1

    # 3. 审批生效：独立审批人批准
    dec = treasury_v52.decide_budget_revision(
        approver,
        treasury_v52.BudgetRevisionDecideRequest(
            revision_version=1,
            expected_budget_version=bver,
            proposal_id="TR-500",
            action="approve",
            reference="APP-TR-500",
            reason="核对可用余额后同意调剂",
        ),
    )
    assert dec["effective"] is True
    assert dec["budget_version"] == bver + 2

    # 4. 生效日 D15 查：BUD-IT 原 50000 -> 在用 49500，BUD-SALES 原 10000 -> 在用 10500；部门总计仍为 60000，企业总计仍为 90000
    after = treasury_v52.get_rolling_budgets(auditor, as_of=D15)
    dept_after = {r["budget_id"]: r for r in after["tiers"]["department"]}
    assert dept_after["BUD-IT"]["original_budget"] == "50000.00"
    assert dept_after["BUD-IT"]["active_budget"] == "49500.00"
    assert dept_after["BUD-SALES"]["original_budget"] == "10000.00"
    assert dept_after["BUD-SALES"]["active_budget"] == "10500.00"
    assert after["tier_totals"]["department"]["original"] == "60000.00"
    assert after["tier_totals"]["department"]["active"] == "60000.00"
    assert after["tier_totals"]["company"]["active"] == "90000.00"
    assert after["pending_changes"] == []

    # 5. 历史日期 D10（早于生效日 D15）回放仍按旧版本呈现
    hist = treasury_v52.get_rolling_budgets(auditor, as_of=D10)
    dept_hist = {r["budget_id"]: r for r in hist["tiers"]["department"]}
    assert dept_hist["BUD-IT"]["active_budget"] == "50000.00"
    assert dept_hist["BUD-SALES"]["active_budget"] == "10000.00"


def test_reject_cross_scope_over_available_stale_version_and_self_approval(env) -> None:
    """拦截跨范围调剂、超可用余额调剂、旧版本审批、驳回不生效以及提案人自批。"""
    db, users = env
    op, approver, cashier, auditor = users[1], users[2], users[4], users[5]
    bver = _setup_three_tiers(approver)

    # 1. 跨范围调剂：company -> department 拒绝 (400)
    with pytest.raises(WorkspaceError) as e_cross1:
        treasury_v52.propose_budget_revision(
            op,
            treasury_v52.BudgetRevisionProposeRequest(
                revision_version=0, expected_budget_version=bver, proposal_id="CROSS-1",
                kind="transfer", effective_on=D15, from_budget_id="ALL", to_budget_id="BUD-IT",
                amount="100.00", reference="REF-C1",
            ),
        )
    assert e_cross1.value.status == 400

    # 2. 跨范围调剂：department -> project 拒绝 (400)
    with pytest.raises(WorkspaceError) as e_cross2:
        treasury_v52.propose_budget_revision(
            op,
            treasury_v52.BudgetRevisionProposeRequest(
                revision_version=0, expected_budget_version=bver, proposal_id="CROSS-2",
                kind="transfer", effective_on=D15, from_budget_id="BUD-IT", to_budget_id="BUD-PRJ",
                amount="100.00", reference="REF-C2",
            ),
        )
    assert e_cross2.value.status == 400

    # 3. 越权岗位（出纳/审计不可提案，经办不可审批）
    with pytest.raises(WorkspaceError) as e_cash:
        treasury_v52.propose_budget_revision(
            cashier,
            treasury_v52.BudgetRevisionProposeRequest(
                revision_version=0, expected_budget_version=bver, proposal_id="UNAUTH-1",
                kind="monthly_rolling", effective_on=D15, target_budget_id="BUD-SALES",
                new_limit="12000.00", reference="REF-U1",
            ),
        )
    assert e_cash.value.status == 403

    # 4. 超可用余额调剂：BUD-SALES 仅 10000，先预占 9600，仅剩 400，申请转出 500 拒绝 (409)
    budgets.mutate(
        op,
        schema.BudgetMutationInput(
            version=bver, budget_id="BUD-SALES", request_no="REQ-9600", amount="9600.00",
            operator="op", reference="RES-9600", occurred_on=D01,
        ),
        action="reserve",
        as_of=D01,
    )
    bver = budgets.read(auditor).version
    with pytest.raises(WorkspaceError) as e_over:
        treasury_v52.propose_budget_revision(
            op,
            treasury_v52.BudgetRevisionProposeRequest(
                revision_version=0, expected_budget_version=bver, proposal_id="OVER-500",
                kind="transfer", effective_on=D15, from_budget_id="BUD-SALES", to_budget_id="BUD-IT",
                amount="500.00", reference="REF-O1",
            ),
        )
    assert e_over.value.status == 409

    # 5. 提交合法 300 调剂提案，之后预算发生变动使版本过期 -> 旧版本审批返回 409
    treasury_v52.propose_budget_revision(
        op,
        treasury_v52.BudgetRevisionProposeRequest(
            revision_version=0, expected_budget_version=bver, proposal_id="STALE-300",
            kind="transfer", effective_on=D15, from_budget_id="BUD-SALES", to_budget_id="BUD-IT",
            amount="300.00", reference="REF-S1",
        ),
    )
    budgets.mutate(
        op,
        schema.BudgetMutationInput(
            version=bver, budget_id="BUD-SALES", request_no="REQ-200", amount="200.00",
            operator="op", reference="RES-200", occurred_on=D01,
        ),
        action="reserve",
        as_of=D01,
    )
    # 此时可用仅 200 且预算版本已变为 bver+1
    with pytest.raises(WorkspaceError) as e_stale:
        treasury_v52.decide_budget_revision(
            approver,
            treasury_v52.BudgetRevisionDecideRequest(
                revision_version=1, expected_budget_version=bver, proposal_id="STALE-300",
                action="approve", reference="APP-STALE",
            ),
        )
    assert e_stale.value.status == 409

    # 即使刷新为新预算版本，因可用余额已仅剩 200 (< 300)，审批复核依然拒绝 (409)
    with pytest.raises(WorkspaceError) as e_avail:
        treasury_v52.decide_budget_revision(
            approver,
            treasury_v52.BudgetRevisionDecideRequest(
                revision_version=1, expected_budget_version=bver + 1, proposal_id="STALE-300",
                action="approve", reference="APP-OVER2",
            ),
        )
    assert e_avail.value.status == 409

    # 驳回提案：状态转为 rejected 且预算不动
    rej = treasury_v52.decide_budget_revision(
        approver,
        treasury_v52.BudgetRevisionDecideRequest(
            revision_version=1, expected_budget_version=bver + 1, proposal_id="STALE-300",
            action="reject", reference="REJ-S1", reason="余额不足退回",
        ),
    )
    assert rej["effective"] is False

    # 6. 独立工作区（solo）亦禁止同人自批
    solo_owner = "solo-sg70"
    with db.transaction() as q:
        q("INSERT INTO sg_accounts(id,login,company,salt,verifier) VALUES (?,?,?,?,?)",
          (solo_owner, "solo70@syn", "自批测试公司", "s", "v"))
    solo = Workspace(db, solo_owner, "自批测试公司")
    budgets.allocate(solo, _alloc(0, budget_id="B1", scope_kind="department", department="D1", limit="5000.00"), as_of=D01)
    treasury_v52.propose_budget_revision(
        solo,
        treasury_v52.BudgetRevisionProposeRequest(
            revision_version=0, expected_budget_version=1, proposal_id="SELF-1",
            kind="monthly_rolling", effective_on=D15, target_budget_id="B1",
            new_limit="6000.00", operator="alice", reference="REF-SELF",
        ),
    )
    with pytest.raises(WorkspaceError) as e_self:
        treasury_v52.decide_budget_revision(
            solo,
            treasury_v52.BudgetRevisionDecideRequest(
                revision_version=1, expected_budget_version=1, proposal_id="SELF-1",
                action="approve", reviewer="alice", reference="APP-SELF",
            ),
        )
    assert e_self.value.status == 403


def test_concurrent_transfer_approval_and_company_isolation(env) -> None:
    """并发审批同一版本修订仅一个成功，跨企业严格隔离。"""
    db, users = env
    op, approver, auditor = users[1], users[2], users[5]
    bver = _setup_three_tiers(approver)
    treasury_v52.propose_budget_revision(
        op,
        treasury_v52.BudgetRevisionProposeRequest(
            revision_version=0, expected_budget_version=bver, proposal_id="RACE-1",
            kind="transfer", effective_on=D20, from_budget_id="BUD-IT", to_budget_id="BUD-SALES",
            amount="1000.00", reference="REF-RACE",
        ),
    )

    barrier = threading.Barrier(2)

    def _approve(idx: int):
        barrier.wait()
        try:
            res = treasury_v52.decide_budget_revision(
                approver,
                treasury_v52.BudgetRevisionDecideRequest(
                    revision_version=1, expected_budget_version=bver, proposal_id="RACE-1",
                    action="approve", reference=f"APP-RACE-{idx}",
                ),
            )
            return ("ok", res["budget_version"])
        except WorkspaceError as exc:
            return ("err", exc.status)

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(_approve, (1, 2)))
    assert sorted(o[0] for o in outcomes) == ["err", "ok"]
    assert next(o[1] for o in outcomes if o[0] == "err") == 409

    # 企业 B 隔离：无法读取或审批企业 A 的预算修订
    other = _make_users(db, "另一家合成公司")
    other_auditor = other[5]
    other_view = treasury_v52.get_rolling_budgets(other_auditor, as_of=D20)
    assert other_view["revision_version"] == 0
    assert other_view["revision_history"] == []


@pytest.mark.skipif(not __import__("os").getenv("SG_TEST_DATABASE_URL"), reason="需隔离 PostgreSQL")
def test_pg_concurrent_budget_transfer_approval_atomic_for_update() -> None:
    """隔离 PostgreSQL 并发审批同一预算调剂提案：仅一次成功写入两笔 allocate，部门合计守恒。"""
    import os

    db = Database(os.environ["SG_TEST_DATABASE_URL"])
    try:
        users = _make_users(db, "PG滚动预算并发测试公司")
        op, approver, auditor = users[1], users[2], users[5]
        bver = _setup_three_tiers(approver)
        treasury_v52.propose_budget_revision(
            op,
            treasury_v52.BudgetRevisionProposeRequest(
                revision_version=0, expected_budget_version=bver, proposal_id="PG-RACE-500",
                kind="transfer", effective_on=D15, from_budget_id="BUD-IT", to_budget_id="BUD-SALES",
                amount="500.00", reference="REF-PG-RACE",
            ),
        )
        barrier = threading.Barrier(2)

        def _approve(idx: int):
            barrier.wait()
            try:
                res = treasury_v52.decide_budget_revision(
                    approver,
                    treasury_v52.BudgetRevisionDecideRequest(
                        revision_version=1, expected_budget_version=bver, proposal_id="PG-RACE-500",
                        action="approve", reference=f"PG-APP-{idx}",
                    ),
                )
                return ("ok", res["budget_version"])
            except WorkspaceError as exc:
                return ("err", exc.status)

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(_approve, (1, 2)))
        assert sorted(o[0] for o in outcomes) == ["err", "ok"]
        assert next(o[1] for o in outcomes if o[0] == "err") == 409
        snap = treasury_v52.get_rolling_budgets(auditor, as_of=D15)
        assert snap["tier_totals"]["department"]["active"] == "60000.00"
        dept = {r["budget_id"]: r for r in snap["tiers"]["department"]}
        assert dept["BUD-IT"]["active_budget"] == "49500.00"
        assert dept["BUD-SALES"]["active_budget"] == "10500.00"
    finally:
        db.close()
