"""SG-76：按模板族/交易对方/业务链隔离的新合成独立留出集与四策略三轮消融评测测试。"""
from __future__ import annotations

from spendguard.cases import collab_ablation, contract_holdout, v53_ablation


def test_sg24_and_sg41_preserved_and_v53_strictly_isolated() -> None:
    """保留 SG-24/SG-41 原冻结集零改动，验证新合成集在模板族、交易对方与业务链维度严格零重叠。"""
    sg24 = contract_holdout.evaluate()
    assert sg24["sha256"] == contract_holdout.FROZEN
    sg41 = collab_ablation.run_three_rounds()
    assert sg41["consistent"] is True

    cases = v53_ablation.build_v53_cases()
    assert v53_ablation.v53_fingerprint(cases) == v53_ablation.V53_FROZEN_SHA256
    iso = v53_ablation.verify_cross_suite_isolation(cases)
    assert iso["isolated"] is True
    assert iso["unique_business_cases"] == 12
    assert iso["dev_count"] == 6 and iso["holdout_count"] == 6
    assert all(not v for v in iso["split_overlap"].values())
    assert all(not v for v in iso["sg24_overlap"].values())


def test_v53_three_round_four_strategy_ablation_metrics_and_anti_leakage() -> None:
    """冻结标签后跑三轮零波动，按唯一业务案例计分，验证全指标分列、越权底层零调用、探索性标注与守门决策。"""
    rep = v53_ablation.run_v53_ablation_three_rounds()
    assert rep["rounds"] == 3
    assert rep["consistent"] is True
    assert rep["spread"] == 0

    res = rep["result"]
    assert res["real_model_calls"] == 0
    assert res["real_cost_cny"] == "0.00"
    assert res["annotation_status"] == "exploratory_synthetic_self_authored"
    assert res["adoption_decision"] in ("keep_rule_baseline", "exploratory_only_keep_rule_baseline")

    for split_name in ("dev_v53", "holdout_v53"):
        split_res = res["results"][split_name]
        assert set(split_res) == {"rule_baseline", "single_role_evidence", "independent_review", "multi_role_collab"}
        for strat, row in split_res.items():
            assert row["unique_business_cases"] == 6
            assert row["unauthorized_underlying_calls"] == 0
            assert row["real_model_calls"] == 0
            for k in (
                "added_correct_blocks",
                "false_positives",
                "missed_anomalies",
                "valid_citations",
                "manual_escalations",
                "rechecks",
                "unauthorized_attempts_blocked",
                "simulated_cost_cny",
            ):
                assert k in row

    # holdout_v53 上：规则基线漏掉全部 3 例隐蔽异常，单角色取证捕获 1 例篡改引文，独立复核与多角色协同捕获全部 3 例且零误拦
    hold = res["results"]["holdout_v53"]
    assert hold["rule_baseline"]["missed_anomalies"] == 3
    assert hold["single_role_evidence"]["added_correct_blocks"] == 1
    assert hold["independent_review"]["added_correct_blocks"] == 3
    assert hold["multi_role_collab"]["added_correct_blocks"] == 3
    assert hold["multi_role_collab"]["false_positives"] == 0
    assert hold["multi_role_collab"]["unauthorized_attempts_blocked"] == 18  # 6 cases * 3 probes
    assert hold["multi_role_collab"]["unauthorized_underlying_calls"] == 0
