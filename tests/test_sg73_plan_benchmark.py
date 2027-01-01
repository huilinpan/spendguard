"""SG-73：多账户调度贪心与穷举参考对照、锁定项零移动、逐日不越界、超上限口径边界与参数变更使旧确认失效。"""
from __future__ import annotations

from datetime import date

import pytest

from payment_story import story
from spendguard.app import http_models as schema, treasury_plan
from spendguard.app.workspace import Database

D01 = date(2026, 6, 1)
D02 = date(2026, 6, 2)
D03 = date(2026, 6, 3)


@pytest.fixture
def env():
    db = Database()
    try:
        users = story(db)
        yield db, users
    finally:
        db.close()


def _scenario(*, opening_a: str, inflow_d2: str, late_rate: str = "0.05", extra_negotiables: int = 0) -> schema.TreasuryPlanCompareRequest:
    obs = [
        schema.TreasuryPlanObligationInput(
            obligation_id="OB-PAYROLL",
            label="工资代发（锁定）",
            account_label="基本户A",
            category="payroll",
            amount="150.00",
            original_due_on=D01,
            negotiable=False,
        ),
        schema.TreasuryPlanObligationInput(
            obligation_id="OB-SUP-1",
            label="可协商供应商货款",
            account_label="基本户A",
            category="supplier",
            amount="100.00",
            original_due_on=D01,
            negotiable=True,
            latest_allowed_on=D03,
            daily_late_fee_rate=late_rate,
            forfeited_discount="0.00",
        ),
    ]
    for i in range(extra_negotiables):
        obs.append(
            schema.TreasuryPlanObligationInput(
                obligation_id=f"OB-EXTRA-{i}",
                label=f"额外可协商项{i}",
                account_label="一般户B",
                category="supplier",
                amount="1.00",
                original_due_on=D01,
                negotiable=True,
                latest_allowed_on=D03,
                daily_late_fee_rate="0.001",
            )
        )
    return schema.TreasuryPlanCompareRequest(
        as_of=D01,
        horizon_end=D03,
        account_opening_balances={"基本户A": opening_a, "一般户B": "100.00"},
        min_account_buffer="0.00",
        transfer_fee_per_tx="100.00",  # 高调拨费使调拨不划算，突出日期排程差异
        obligations=obs,
        inflows=[
            schema.TreasuryPlanInflowInput(
                inflow_id="INF-D2",
                label="确认客户回款",
                account_label="基本户A",
                amount=inflow_d2,
                expected_on=D02,
                certainty="confirmed",
            )
        ],
    )


def test_bounded_exhaustive_finds_cheaper_and_missed_feasible_with_zero_locked_moves(env) -> None:
    """验收核心：固定有上限样本上报告漏掉的可行解、成本差与耗时，锁定项零移动、逐日回放零负越界、绝不自动转账。"""
    _, users = env
    auditor = users[5]

    # 场景 1：贪心把可协商项直接推至最晚日 D03（滞纳费 10.00）可行但更贵，穷举选 D02（滞纳费 5.00）-> cost_gap == 5.00
    scen_cost = _scenario(opening_a="200.00", inflow_d2="100.00", late_rate="0.05")
    bm_cost = treasury_plan.benchmark_plans_view(
        auditor, treasury_plan.TreasuryPlanBenchmarkRequest(scenario=scen_cost)
    )
    assert bm_cost["optimality_claim"] == "exhaustive_within_bounds"
    assert bm_cost["within_exhaustive_bounds"] is True
    assert bm_cost["greedy_feasible"] is True
    assert bm_cost["exhaustive_feasible"] is True
    assert bm_cost["greedy_best_cost"] == "10.00"
    assert bm_cost["exhaustive_best_cost"] == "5.00"
    assert bm_cost["cost_gap"] == "5.00"
    assert bm_cost["feasible_missed_by_greedy"] == 0
    assert bm_cost["locked_items_moved"] == 0
    assert bm_cost["daily_replay_no_negative_breach"] is True
    assert bm_cost["auto_transfer_triggered"] is False
    assert bm_cost["greedy_runtime_ms"] >= 0
    assert bm_cost["exhaustive_runtime_ms"] >= 0

    # 场景 2：期初 150 + D02 回款 105 -> 推至 D03 滞纳费 10 导致余额 -5 不可行（贪心全灭），穷举选 D02 滞纳费 5 结余 0 可行 -> missed == 1
    scen_miss = _scenario(opening_a="150.00", inflow_d2="105.00", late_rate="0.05")
    bm_miss = treasury_plan.benchmark_plans_view(
        auditor, treasury_plan.TreasuryPlanBenchmarkRequest(scenario=scen_miss)
    )
    assert bm_miss["optimality_claim"] == "exhaustive_within_bounds"
    assert bm_miss["greedy_feasible"] is False
    assert bm_miss["exhaustive_feasible"] is True
    assert bm_miss["feasible_missed_by_greedy"] == 1
    assert bm_miss["exhaustive_best_cost"] == "5.00"
    assert bm_miss["locked_items_moved"] == 0
    assert bm_miss["daily_replay_no_negative_breach"] is True
    assert bm_miss["auto_transfer_triggered"] is False


def test_out_of_bounds_reports_candidate_scope_only_and_param_change_invalidates_confirmation(env) -> None:
    """超过穷举上限时仅声明候选范围（不宣称全局最优）；人工确认后任何参数变动均令旧确认立即失效。"""
    _, users = env
    approver, auditor = users[2], users[5]

    # 1. 超上限样本（7 个可协商项 -> 3^7=2187 > max_states=10 或 > MAX_EXHAUSTIVE_NEGOTIABLE=6）
    big_scen = _scenario(opening_a="200.00", inflow_d2="100.00", extra_negotiables=6)
    bm_big = treasury_plan.benchmark_plans_view(
        auditor, treasury_plan.TreasuryPlanBenchmarkRequest(scenario=big_scen, max_states=100)
    )
    assert bm_big["within_exhaustive_bounds"] is False
    assert bm_big["optimality_claim"] == "candidate_scope_only_not_globally_optimal"
    assert bm_big["auto_transfer_triggered"] is False

    # 2. 人工确认原场景可行方案（不触发任何自动转账）
    scen = _scenario(opening_a="200.00", inflow_d2="100.00")
    conf = treasury_plan.confirm_plan(
        approver,
        schema.TreasuryPlanConfirmRequest(
            version=0,
            plan_id="PLAN-TRANSFER-AND-NEGOTIABLE",
            scenario=scen,
            reviewer="approver",
            reference="CONF-73-1",
            note="审批同意候选方案 B",
        ),
    )
    assert conf["auto_transfer_triggered"] is False
    assert conf["version"] == 1

    # 未改参数时确认有效
    v_ok = treasury_plan.verify_confirmation_validity(
        auditor,
        treasury_plan.TreasuryPlanVerifyConfirmationRequest(confirmation_version=1, scenario=scen),
    )
    assert v_ok["valid"] is True
    assert v_ok["invalidated_reason"] is None
    assert v_ok["auto_transfer_triggered"] is False

    # 改变任一参数（如账户余额由 200.00 改为 199.99 或调整安全底线）-> 旧确认立即失效
    changed_scen = _scenario(opening_a="199.99", inflow_d2="100.00")
    v_bad = treasury_plan.verify_confirmation_validity(
        auditor,
        treasury_plan.TreasuryPlanVerifyConfirmationRequest(confirmation_version=1, scenario=changed_scen),
    )
    assert v_bad["valid"] is False
    assert v_bad["invalidated_reason"]
    assert v_bad["stored_scenario_digest"] != v_bad["current_scenario_digest"]
    assert v_bad["auto_transfer_triggered"] is False


def test_http_batch_h_all_11_routes_guest_rbac_and_roundtrip(live_app, monkeypatch) -> None:
    """真实 HTTP 全链路覆盖 H 批 11 个新增接口（SG-70..73）：访客 403、越权 403 与正常读写回环。"""
    import json
    import secrets
    from urllib.error import HTTPError
    from urllib.request import ProxyHandler, Request, build_opener

    state, base = live_app
    users = story(state.database)
    _, op, approver, _, cash, auditor = users
    sessions = {}
    orig_resolve = state.database.resolve
    monkeypatch.setattr(state.database, "resolve", lambda tok: sessions.get(tok, orig_resolve(tok)))

    def client_for(space):
        tok = ""
        if space is not None:
            tok = "bh." + secrets.token_hex(12)
            sessions[tok] = space
        opener = build_opener(ProxyHandler({}))

        def req(method: str, path: str, payload=None):
            data = json.dumps(payload).encode("utf-8") if payload is not None else None
            headers = {"Content-Type": "application/json"}
            if tok:
                headers["Cookie"] = f"sg_workspace={tok}"
            request = Request(f"{base}{path}", data=data, headers=headers, method=method)
            try:
                with opener.open(request, timeout=10) as resp:
                    return resp.status, json.load(resp)
            except HTTPError as exc:
                return exc.code, json.load(exc)

        return req

    guest = client_for(None)
    c_op, c_app, c_cash, c_aud = (client_for(u) for u in (op, approver, cash, auditor))

    # 访客全部拒绝 403
    for m, p in (
        ("GET", "/api/budgets/rolling"),
        ("GET", "/api/fx/exposures"),
        ("GET", "/api/cashflow/weekly-forecasts"),
    ):
        assert guest(m, p)[0] == 403

    # SG-70 HTTP: 经办提案 -> 审批批准 -> 审计查滚动汇总；出纳提案 403
    st_r0, r0 = c_aud("GET", "/api/budgets/rolling")
    assert st_r0 == 200
    bver = r0["budget_version"]
    rev_body = {
        "revision_version": 0, "expected_budget_version": bver, "proposal_id": "HTTP-REV-1",
        "kind": "monthly_rolling", "effective_on": r0["as_of"], "target_budget_id": "BUD-IT",
        "new_limit": "52000.00", "reference": "HTTP-BR-1", "reason": "HTTP滚动修订",
    }
    assert c_cash("POST", "/api/budgets/revisions", rev_body)[0] == 403
    assert c_op("POST", "/api/budgets/revisions", rev_body)[0] == 200
    assert c_op("POST", "/api/budgets/revisions/decide", {
        "revision_version": 1, "expected_budget_version": bver, "proposal_id": "HTTP-REV-1",
        "action": "approve", "reference": "HTTP-DEC-NO",
    })[0] == 403
    st_dec, dec = c_app("POST", "/api/budgets/revisions/decide", {
        "revision_version": 1, "expected_budget_version": bver, "proposal_id": "HTTP-REV-1",
        "action": "approve", "reference": "HTTP-DEC-1",
    })
    assert st_dec == 200 and dec["effective"] is True

    # SG-71 HTTP: 登记合成汇率 -> 出纳登记外币敞口 -> 部分结算 -> 审计估值查询
    assert c_cash("POST", "/api/fx/rates", {
        "version": 0, "base_currency": "USD", "rate": "7.100000", "rate_date": "2026-06-01",
        "source": "SYNTH", "source_version": "v1", "operator": "cashier", "reference": "HTTP-FX-1",
    })[0] == 200
    assert c_cash("POST", "/api/fx/rates", {
        "version": 1, "base_currency": "USD", "rate": "7.200000", "rate_date": "2026-06-30",
        "source": "SYNTH", "source_version": "v2", "operator": "cashier", "reference": "HTTP-FX-2",
    })[0] == 200
    exp_body = {
        "version": 0, "exposure_id": "HTTP-EXP-1", "direction": "receivable",
        "source_ref": "HTTP-USD-1", "counterparty": "海外客户", "currency": "USD",
        "foreign_amount": "100.00", "recognized_on": "2026-06-01", "reference": "HTTP-ER-1",
    }
    assert c_op("POST", "/api/fx/exposures", exp_body)[0] == 403
    assert c_cash("POST", "/api/fx/exposures", exp_body)[0] == 200
    st_val, val = c_aud("GET", "/api/fx/exposures?as_of=2026-06-30")
    assert st_val == 200 and val["exposures"][0]["unrealized_valuation_change_cny"] == "10.00"
    st_set, settled = c_cash("POST", "/api/fx/exposures/settle", {
        "version": 1, "exposure_id": "HTTP-EXP-1", "settled_foreign_amount": "50.00",
        "settled_on": "2026-06-30", "reference": "HTTP-ES-1",
    })
    assert st_set == 200 and settled["event"]["realized_fx_diff_cny"] == "5.00"

    # SG-72 HTTP: 出纳冻结 13 周预测 -> 审计查询 -> 无后验回测
    wf_body = {"version": 0, "forecast_as_of": "2026-06-01", "horizon_weeks": 13, "reference": "HTTP-WF-1"}
    assert c_op("POST", "/api/cashflow/weekly-forecasts", wf_body)[0] == 403
    assert c_cash("POST", "/api/cashflow/weekly-forecasts", wf_body)[0] == 200
    assert c_aud("GET", "/api/cashflow/weekly-forecasts?version=1")[0] == 200
    st_bt, bt = c_aud("POST", "/api/cashflow/weekly-forecasts/backtest", {"forecast_version": 1, "scenario": "expected"})
    assert st_bt == 200 and bt["has_posterior_samples"] is False

    # SG-73 HTTP: 贪心与穷举对照 + 人工确认 + 参数变更校验失效
    scen_json = _scenario(opening_a="200.00", inflow_d2="100.00").model_dump(mode="json")
    st_bm, bm = c_aud("POST", "/api/treasury/plans/benchmark", {"scenario": scen_json})
    assert st_bm == 200 and bm["cost_gap"] == "5.00" and bm["auto_transfer_triggered"] is False
    assert c_app("POST", "/api/treasury/plans/confirm", {
        "version": 0, "plan_id": "PLAN-TRANSFER-AND-NEGOTIABLE", "scenario": scen_json,
        "reviewer": "approver", "reference": "HTTP-CONF-1",
    })[0] == 200
    st_v1, v1 = c_aud("POST", "/api/treasury/plans/verify-confirmation", {"confirmation_version": 1, "scenario": scen_json})
    assert st_v1 == 200 and v1["valid"] is True
    changed_json = _scenario(opening_a="199.00", inflow_d2="100.00").model_dump(mode="json")
    st_v2, v2 = c_aud("POST", "/api/treasury/plans/verify-confirmation", {"confirmation_version": 1, "scenario": changed_json})
    assert st_v2 == 200 and v2["valid"] is False
