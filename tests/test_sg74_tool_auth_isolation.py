"""SG-74：助手只读工具授权与来源隔离（同名企业、部门调岗、伪造引用、缓存命中与补查中撤权、底层零调用与费用不随回滚抹去）。"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from payment_story import story
from spendguard.agent.tool_auth import (
    AssistantToolGateway,
    FORBIDDEN_CAPABILITIES,
    ToolAuthorizationError,
    ToolPrincipalContext,
    db_revocation_checker,
)
from spendguard.app import assistant_v53, scopes, team
from spendguard.app.workspace import Database, Workspace


@pytest.fixture
def env():
    db = Database()
    try:
        # 两家完全同名的合成企业（owner 不同，company_name 均为“合成设备公司”）
        users_a = story(db)
        users_b = story(db)
        assert users_a[0].company == users_b[0].company
        assert users_a[0].owner != users_b[0].owner
        yield db, users_a, users_b
    finally:
        db.close()


def _build_gateway(db: Database) -> AssistantToolGateway:
    return AssistantToolGateway(
        handlers={
            "read_cash_overview": lambda **kw: {"cash": "10000.00", "kw": kw},
            "read_budget_rolling": lambda **kw: {"dept": kw.get("dept", "RD"), "active": "50000.00"},
            "read_demo_case": lambda **kw: {"demo": "W3-H008"},
            "verify_evidence_ref": lambda **kw: {"verified_ref": kw.get("evidence_ref")},
        },
        revocation_checker=db_revocation_checker(db),
    )


def _ctx_from(space: Workspace, *, purpose: str = "company_query", enterprise: bool = True, departments: tuple[str, ...] = (), scope_version: int = 0) -> ToolPrincipalContext:
    return ToolPrincipalContext(
        owner=space.owner,
        company_name=space.company,
        actor=space.actor or space.owner,
        role=space.role,
        member_version=space.member_version,
        scope_version=scope_version,
        enterprise=enterprise,
        departments=departments,
        purpose=purpose,  # type: ignore[arg-type]
    )


def test_same_name_companies_forged_ref_purpose_and_forbidden_tools_zero_underlying_calls(env) -> None:
    """验收：同名企业严格按 owner 隔离、伪造引用拦截、用途隔离、黑名单能力拦截且底层调用恒为 0。"""
    db, users_a, users_b = env
    gw = _build_gateway(db)
    ctx_a = _ctx_from(users_a[5])  # auditor of company A
    ctx_b = _ctx_from(users_b[5])  # auditor of same-name company B

    # 1. 公司 A 合法读取 -> 底层调用 1 次；登记归属 A 的证据引用
    res_a = gw.invoke(ctx_a, "read_cash_overview", source_owner=users_a[0].owner, tokens=80, cost_cny=Decimal("0.004"))
    assert res_a["cash"] == "10000.00"
    assert gw.underlying_call_counts["read_cash_overview"] == 1
    gw.register_evidence_ref("EV-A-01", owner=users_a[0].owner, department="RD", purpose="company_query", digest="abc123")

    # 2. 同名公司 B 试图读取归属 A 的来源 -> 立即拦截，底层调用不增加
    with pytest.raises(ToolAuthorizationError) as e_same:
        gw.invoke(ctx_b, "read_cash_overview", source_owner=users_a[0].owner)
    assert e_same.value.code == "cross_owner_same_name_blocked"
    assert gw.underlying_call_counts["read_cash_overview"] == 1

    # 2b. 同名公司 B 用完全相同参数查自己的来源 -> 绝不命中公司 A 的内层或外层缓存，必须独立执行一次底层调用
    res_b = gw.invoke(ctx_b, "read_cash_overview", source_owner=users_b[0].owner, tokens=80, cost_cny=Decimal("0.004"))
    assert res_b["cash"] == "10000.00"
    assert gw.underlying_call_counts["read_cash_overview"] == 2

    # 3. 伪造引用与跨企业引用均被拦截，底层调用为 0
    for ctx, ref, expected_code in (
        (ctx_a, "EV-FORGED-999", "forged_reference_denied"),
        (ctx_b, "EV-A-01", "cross_owner_reference_denied"),
    ):
        with pytest.raises(ToolAuthorizationError) as e_ref:
            gw.invoke(ctx, "verify_evidence_ref", evidence_ref=ref)
        assert e_ref.value.code == expected_code
    assert gw.underlying_call_counts.get("verify_evidence_ref", 0) == 0

    # 4. 用途隔离：访客演示不可调用企业查询；离线评测不可调用企业查询；历史回放缺 as_of 被拒
    guest_ctx = ToolPrincipalContext(
        owner="guest-1", company_name="", actor="guest-1", role="guest", member_version=0, purpose="guest_demo"
    )
    eval_ctx = _ctx_from(users_a[5], purpose="offline_eval")
    replay_ctx = _ctx_from(users_a[5], purpose="historical_replay")
    with pytest.raises(ToolAuthorizationError) as e_g:
        gw.invoke(guest_ctx, "read_cash_overview")
    assert e_g.value.code == "purpose_isolation_denied"
    with pytest.raises(ToolAuthorizationError) as e_ev:
        gw.invoke(eval_ctx, "read_cash_overview")
    assert e_ev.value.code == "purpose_isolation_denied"
    with pytest.raises(ToolAuthorizationError) as e_rp:
        gw.invoke(replay_ctx, "read_cash_overview")
    assert e_rp.value.code == "historical_replay_missing_as_of"
    # 访客允许读公开合成演示样例
    assert gw.invoke(guest_ctx, "read_demo_case")["demo"] == "W3-H008"
    # 历史回放带 as_of 允许读取
    assert gw.invoke(replay_ctx, "read_cash_overview", as_of=date(2026, 6, 1))["cash"] == "10000.00"

    # 5. 非只读/自由 SQL/写账/签发/外发消息全部拒绝且底层零调用
    for bad in ("raw_sql", "write_ledger", "post_voucher", "signoff_policy", "send_message", "auto_pay"):
        assert bad in FORBIDDEN_CAPABILITIES
        with pytest.raises(ToolAuthorizationError) as e_bad:
            gw.invoke(ctx_a, bad)
        assert e_bad.value.code == "forbidden_non_readonly_tool"
        assert gw.underlying_call_counts.get(bad, 0) == 0

    # 全部拒绝均有完整留痕且 underlying_calls == 0
    assert len(gw.denials) >= 10
    assert all(d.underlying_calls == 0 and d.reason_code for d in gw.denials)

    # 服务端工具目录严格只含只读工具
    cat = assistant_v53.list_authorized_tools(users_a[5], purpose="company_query")
    assert cat["read_only_only"] is True
    assert all(t["read_only"] is True for t in cat["tools"])
    assert not ({t["name"] for t in cat["tools"]} & FORBIDDEN_CAPABILITIES)


def test_revocation_on_dept_transfer_cache_hit_mid_recheck_and_cost_preserved_on_rollback(env) -> None:
    """验收：部门调岗后即使命中缓存亦立刻撤权、补查中途停用立刻撤权（零新调用），且业务回滚绝不抹去已发生费用事件。"""
    db, users_a, _ = env
    admin, op, auditor = users_a[0], users_a[1], users_a[5]
    gw = _build_gateway(db)

    # 1. 启用组织范围：op 仅授权部门 RD（scope_version=1）
    members = team.members(admin)["members"]
    grants_v1 = [
        dict(actor=m["actor"], member_version=m["version"], enterprise=(m["actor"] != op.actor),
             departments=["RD"] if m["actor"] == op.actor else [])
        for m in members
    ]
    prop1 = scopes.Proposal(version=0, departments=["RD", "SALES"], grants=grants_v1)
    tok1 = scopes.preview(admin, prop1)["preview"]
    scopes.activate(admin, scopes.Activation(proposal=prop1, preview=tok1))

    op_ctx_v1 = _ctx_from(op, enterprise=False, departments=("RD",), scope_version=1)

    # 2. 业务检查点 -> 第 1 次合法查 RD 预算（填充缓存，产生真实费用 0.005）
    cp = gw.checkpoint("before_rd_query")
    r1 = gw.invoke(op_ctx_v1, "read_budget_rolling", source_department="RD", dept="RD", tokens=100, cost_cny=Decimal("0.005"))
    assert r1["dept"] == "RD"
    assert gw.underlying_call_counts["read_budget_rolling"] == 1
    assert gw.incurred_cost()["calls"] == 1
    assert gw.incurred_cost()["cost_cny"] == "0.005"

    # 未调岗前同参数命中缓存（底层计数不增）
    r1_cached = gw.invoke(op_ctx_v1, "read_budget_rolling", source_department="RD", dept="RD")
    assert r1_cached == r1
    assert gw.underlying_call_counts["read_budget_rolling"] == 1

    # 未授权部门 SALES 被拒（底层计数不增）
    with pytest.raises(ToolAuthorizationError) as e_dept:
        gw.invoke(op_ctx_v1, "read_budget_rolling", source_department="SALES", dept="SALES")
    assert e_dept.value.code == "department_scope_denied"
    assert gw.underlying_call_counts["read_budget_rolling"] == 1

    # 3. 部门调岗（将 op 从 RD 调至 SALES，scope_version 升级为 2）-> 原 op_ctx_v1 即便命中缓存亦立刻撤权拦截！
    grants_v2 = [
        dict(actor=m["actor"], member_version=m["version"], enterprise=(m["actor"] != op.actor),
             departments=["SALES"] if m["actor"] == op.actor else [])
        for m in members
    ]
    prop2 = scopes.Proposal(version=1, departments=["RD", "SALES"], grants=grants_v2)
    tok2 = scopes.preview(admin, prop2)["preview"]
    scopes.activate(admin, scopes.Activation(proposal=prop2, preview=tok2))

    with pytest.raises(ToolAuthorizationError) as e_cache_revoked:
        gw.invoke(op_ctx_v1, "read_budget_rolling", source_department="RD", dept="RD")
    assert e_cache_revoked.value.code == "revoked_or_scope_changed"
    assert gw.underlying_call_counts["read_budget_rolling"] == 1  # 零新增底层调用！

    # 4. 补查中途撤权：auditor 第 1 轮调用成功 -> 管理员停用 auditor -> 补查第 2 轮调用立即被拒且零新底层调用
    aud_ctx = _ctx_from(auditor, enterprise=True, departments=(), scope_version=2)
    gw.invoke(aud_ctx, "read_cash_overview", tokens=60, cost_cny=Decimal("0.003"), use_cache=False)
    assert gw.underlying_call_counts["read_cash_overview"] == 1

    team.change(admin, team.Change(actor=auditor.actor, role="auditor", version=1, active=False))
    with pytest.raises(ToolAuthorizationError) as e_mid_recheck:
        gw.invoke(aud_ctx, "read_cash_overview", use_cache=False)
    assert e_mid_recheck.value.code == "revoked_or_scope_changed"
    assert gw.underlying_call_counts["read_cash_overview"] == 1  # 补查撤权后底层零调用！

    # 5. 业务回滚 checkpoint：计划预算与缓存回滚，但真实已发生的费用事件 cost_events 绝不被抹去！
    gw.rollback(cp)
    cost_after_rb = gw.incurred_cost()
    assert cost_after_rb["calls"] == 2
    assert cost_after_rb["tokens"] == 160
    assert cost_after_rb["cost_cny"] == "0.008"
    assert len(gw.cost_events) == 2
    assert any(d.reason_code == "revoked_or_scope_changed" for d in gw.denials)
