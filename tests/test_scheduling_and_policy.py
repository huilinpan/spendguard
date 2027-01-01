"""SG-16（V3.2）受限付款排程模拟与离线策略候选治理回归测试。

验证 04-开发工单.csv 验收标准：
1. 锁定工资/税款/不可协商刚性约束（工资/税款试图设为可协商直接被拒）；
2. 在可协商时间窗内计算最小成本排程并显式披露不确定性警示；
3. 刚性支出致缺口或协商窗不足时返回 feasible=False 与精确不可行原因；
4. 离线策略候选按 4 类归因，未经人工签发绝不自动发布；
5. 放宽规则、未过回归/留出验证、或无真实策略缺陷的候选一律拦截（409）；人工签发后保留全部旧版本。
"""
from __future__ import annotations

from datetime import date
import json
import os
import secrets
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import pytest

from spendguard.app import http_models, scheduling
from spendguard.app.workspace import Database, Workspace

PG = os.getenv("SG_TEST_DATABASE_URL")


@pytest.fixture
def company_http(live_app, monkeypatch):
    state, base = live_app
    sessions: dict[str, Workspace] = {}
    orig_resolve = state.database.resolve
    monkeypatch.setattr(state.database, "resolve", lambda tok: sessions.get(tok, orig_resolve(tok)))

    def make_client(company: str | None = None):
        token = ""
        if company is not None:
            token = "c." + secrets.token_hex(12)
            sessions[token] = Workspace(state.database, "owner-" + secrets.token_hex(6), company)
        opener = build_opener(ProxyHandler({}))

        def request(path: str, payload=None):
            data = json.dumps(payload).encode() if payload is not None else None
            headers = {"Content-Type": "application/json"}
            if token:
                headers["Cookie"] = f"sg_workspace={token}"
            req = Request(f"{base}/api/" + path, data, headers)
            with opener.open(req, timeout=10) as resp:
                return json.load(resp)

        return request

    return state, make_client


def _http_err(fn):
    with pytest.raises(HTTPError) as exc:
        fn()
    return exc.value.code, json.load(exc.value)["error"]


def test_sp01_to_sp04_constrained_schedule_feasible_infeasible_locked_and_uncertainty(company_http):
    """SP01-SP04: 锁定约束、协商窗求解含成本与不确定性警示、刚性缺口不可行诊断、禁止推迟工资/税款。"""
    _, make_client = company_http
    c = make_client("排程测试公司")

    # SP01: 期初 35k、底线 10k；原 6/25 付供应商 30k 会跌至 5k，延后 2 天至 6/27（回款 50k 到账日）恢复可行，
    # 锁定 6/29 工资 40k 不动，成本 = 300 + 30000*0.0005*2 = 330.00，并披露未确认回款的不确定性风险
    res = c("scheduling/simulate", {
        "as_of": "2026-06-24", "horizon_end": "2026-06-30",
        "opening_balance": "35000.00", "min_cash_buffer": "10000.00",
        "obligations": [
            {"obligation_id": "OB-PAY", "label": "六月工资", "counterparty": "员工", "category": "payroll", "amount": "40000.00", "original_due_on": "2026-06-29", "negotiable": False},
            {"obligation_id": "OB-SUP", "label": "设备尾款", "counterparty": "向远设备", "category": "supplier", "amount": "30000.00", "original_due_on": "2026-06-25", "negotiable": True, "latest_allowed_on": "2026-06-30", "daily_late_fee_rate": "0.0005", "forfeited_discount": "300.00"},
        ],
        "inflows": [
            {"inflow_id": "IN-1", "label": "海岚预计回款", "amount": "50000.00", "expected_on": "2026-06-27", "certainty": "uncertain"},
        ],
    })
    assert res["feasible"] is True
    assert res["simulation_only"] is True and res["requires_human_confirmation"] is True
    assert res["baseline_min_balance"] == "5000.00" and res["simulated_min_balance"] == "15000.00"
    moves = {m["obligation_id"]: m for m in res["moves"]}
    assert moves["OB-PAY"]["locked"] is True and moves["OB-PAY"]["shifted_days"] == 0
    assert moves["OB-SUP"]["shifted_days"] == 2 and moves["OB-SUP"]["scheduled_on"] == "2026-06-27"
    # 成本 = 300 放弃折扣 + 30000 * 0.0005 * 2 = 330.00
    assert res["total_schedule_cost"]["amount"] == "330.00"
    assert any("不确定性风险" in w for w in res["uncertainty_warnings"])

    # SP02: 刚性锁定支出（工资 70k + 锁定房租 25k）超过余额 90k，无回款 → feasible=False 并明确说明原因
    infeas = c("scheduling/simulate", {
        "as_of": "2026-06-24", "horizon_end": "2026-06-30",
        "opening_balance": "90000.00", "min_cash_buffer": "0.00",
        "obligations": [
            {"obligation_id": "OB-PAY", "label": "六月工资", "counterparty": "员工", "category": "payroll", "amount": "70000.00", "original_due_on": "2026-06-29", "negotiable": False},
            {"obligation_id": "OB-RENT", "label": "六月房租", "counterparty": "物业", "category": "rent", "amount": "25000.00", "original_due_on": "2026-06-30", "negotiable": False},
        ],
    })
    assert infeas["feasible"] is False
    assert infeas["simulated_min_balance"] == "-5000.00"
    assert any("缺口 ¥5000.00" in r and "已锁定" in r for r in infeas["infeasibility_reasons"])

    # SP03: 试图把工资或税款标记为 negotiable=True → 400 拒绝
    code, err = _http_err(lambda: c("scheduling/simulate", {
        "as_of": "2026-06-24", "horizon_end": "2026-06-30", "opening_balance": "90000.00",
        "obligations": [
            {"obligation_id": "OB-TAX", "label": "增值税", "counterparty": "税务局", "category": "tax", "amount": "15000.00", "original_due_on": "2026-06-28", "negotiable": True, "latest_allowed_on": "2026-07-05"},
        ],
    }))
    assert code == 400 and "刚性锁定" in err


def test_sp05_to_sp08_offline_policy_candidates_no_auto_publish_block_relaxation_and_keep_old_versions(company_http):
    """SP05-SP08: 策略候选不自动发布、放宽规则强制拦截、未过验证拦截、人工签发后保留旧版本、访客 403 与企业隔离。"""
    _, make_client = company_http
    guest = make_client(None)
    assert _http_err(lambda: guest("policy/candidates"))[0] == 403

    a = make_client("策略治理企业甲")
    b = make_client("策略治理企业乙")

    # 1. 提交试图「放宽规则」（拆单线从 2000 提到 5000）的候选 → 标 rejected_relaxation，且强行签发返回 409！
    p_relax = a("policy/candidates", {
        "version": 0, "proposed_policy_version": "POL-v1.1-RELAX",
        "split_threshold_cny": "5000.00", "split_window_days": 30, "require_independent_review": False,
        "feedback_items": [{"case_id": "C1", "category": "true_policy_defect", "current_rule": "split_payment", "summary": "希望少拦"}],
        "regression_passed": True, "holdout_passed": True,
    })
    assert p_relax["active_policy"]["policy_version"] == "POL-v1.0"  # 绝不自动发布
    relax_cid = p_relax["last_record"]["candidate_id"]
    assert p_relax["last_record"]["relaxes_any_rule"] is True
    assert p_relax["last_record"]["status"] == "rejected_relaxation"
    assert p_relax["last_record"]["auto_published"] is False

    code, err = _http_err(lambda: a("policy/signoff", {
        "version": 1, "candidate_id": relax_cid, "action": "publish", "reviewer": "CFO", "reference": "SG-RELAX",
    }))
    assert code == 409 and "放宽" in err

    # 2. 提交加严候选但未通过 holdout 验证（或仅含 missing_material 无真实策略缺陷）→ 签发返回 409
    p_unval = a("policy/candidates", {
        "version": 1, "proposed_policy_version": "POL-v1.1-UNVAL",
        "split_threshold_cny": "1800.00", "split_window_days": 45, "require_independent_review": True,
        "feedback_items": [
            {"case_id": "C2", "category": "missing_material", "current_rule": "split_payment", "summary": "缺账本"},
            {"case_id": "C3", "category": "entry_error", "current_rule": "split_payment", "summary": "录错日期"},
        ],
        "regression_passed": True, "holdout_passed": False,
    })
    unval_cid = p_unval["last_record"]["candidate_id"]
    assert p_unval["last_record"]["status"] == "draft_readonly"
    assert p_unval["last_record"]["defect_attribution"]["missing_material"] == 1
    assert p_unval["last_record"]["defect_attribution"]["true_policy_defect"] == 0
    assert _http_err(lambda: a("policy/signoff", {
        "version": 2, "candidate_id": unval_cid, "action": "publish", "reviewer": "CFO", "reference": "SG-UNVAL",
    }))[0] == 409

    # 3. 提交严格加严候选 + 真实策略缺陷归因 + 双验证通过 → 仍为 draft_readonly，人工签发后发布并保留历史
    p_good = a("policy/candidates", {
        "version": 2, "proposed_policy_version": "POL-v2.0",
        "split_threshold_cny": "1500.00", "split_window_days": 45, "require_independent_review": True,
        "feedback_items": [
            {"case_id": "C4", "category": "true_policy_defect", "current_rule": "split_payment", "summary": "40天跨月拆单漏判"},
            {"case_id": "C5", "category": "business_exception", "current_rule": "split_payment", "summary": "特批例外"},
        ],
        "regression_passed": True, "holdout_passed": True,
    })
    good_cid = p_good["last_record"]["candidate_id"]
    assert p_good["active_policy"]["policy_version"] == "POL-v1.0"  # 未签发前仍为旧版！

    signed = a("policy/signoff", {
        "version": 3, "candidate_id": good_cid, "action": "publish",
        "reviewer": "CRO-LI", "reference": "POL-SIGN-20", "note": "经风控委员会审批签发",
    })
    assert signed["active_policy"]["policy_version"] == "POL-v2.0"
    assert signed["active_policy"]["split_threshold_cny"] == "1500.00"
    assert signed["active_policy"]["split_window_days"] == 45
    assert signed["active_policy"]["require_independent_review"] is True
    assert len(signed["policy_history"]) == 1

    # 继续加严发布 POL-v2.1，确认 POL-v2.0 旧版本完整保留于 policy_history
    p_v21 = a("policy/candidates", {
        "version": 5, "proposed_policy_version": "POL-v2.1",
        "split_threshold_cny": "1200.00", "split_window_days": 60, "require_independent_review": True,
        "feedback_items": [{"case_id": "C6", "category": "true_policy_defect", "current_rule": "split_payment", "summary": "长周期拆单"}],
        "regression_passed": True, "holdout_passed": True,
    })
    signed2 = a("policy/signoff", {
        "version": 6, "candidate_id": p_v21["last_record"]["candidate_id"], "action": "publish",
        "reviewer": "CRO-LI", "reference": "POL-SIGN-21",
    })
    assert signed2["active_policy"]["policy_version"] == "POL-v2.1"
    assert [p["policy_version"] for p in signed2["policy_history"]] == ["POL-v2.0", "POL-v2.1"]

    # 企业 B 严格隔离（仍为默认 POL-v1.0）
    assert b("policy/candidates")["active_policy"]["policy_version"] == "POL-v1.0"


@pytest.mark.skipif(not PG, reason="需要 SG_TEST_DATABASE_URL 指向隔离 PostgreSQL 测试库")
def test_sp09_postgres_policy_persistence_and_isolation():
    """SG-16 PostgreSQL 持久化与多企业隔离回归测试。"""
    db = Database(PG, signup="team-invite")
    try:
        tok_a = db.authenticate(
            {"login": f"pol_a_{secrets.token_hex(6)}", "company": "PG策略企业甲", "password": secrets.token_hex(12), "invite": "team-invite"},
            create=True,
        )
        tok_b = db.authenticate(
            {"login": f"pol_b_{secrets.token_hex(6)}", "company": "PG策略企业乙", "password": secrets.token_hex(12), "invite": "team-invite"},
            create=True,
        )
        space_a, space_b = db.resolve(tok_a), db.resolve(tok_b)
        proposed = scheduling.propose_policy_candidate(
            space_a,
            http_models.PolicyCandidateRequest(
                version=0, proposed_policy_version="POL-v2.0-PG",
                split_threshold_cny="1500.00", split_window_days=45, require_independent_review=True,
                feedback_items=[http_models.FeedbackItemInput(case_id="PG-1", category="true_policy_defect", current_rule="split_payment", summary="跨月拆单")],
                regression_passed=True, holdout_passed=True, rationale="PG 持久化验证",
            ),
        )
        cid = proposed["last_record"]["candidate_id"]
        signed = scheduling.signoff_policy_candidate(
            space_a,
            http_models.PolicySignoffRequest(version=1, candidate_id=cid, action="publish", reviewer="CRO-PG", reference="PG-POL-1"),
        )
        assert signed["active_policy"]["policy_version"] == "POL-v2.0-PG"
        assert scheduling.list_policies(space_b)["active_policy"]["policy_version"] == "POL-v1.0"
    finally:
        db.close()
