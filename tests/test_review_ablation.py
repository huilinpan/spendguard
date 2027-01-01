"""SG-15（V3.1）12 合同 / 48 报告合同与模板族隔离复核价值消融测试。"""
from __future__ import annotations

from decimal import Decimal

from spendguard.cases.review_ablation import (
    build_ablation_dataset,
    run_ablation,
    verify_split_isolation,
)


def test_ab01_dataset_size_balance_and_strict_contract_template_isolation():
    """AB01: 严格 12 合同 / 48 报告（每合同 2 正常 + 2 异常），dev/holdout 合同、模板族与供应商零重叠。"""
    cases = build_ablation_dataset()
    iso = verify_split_isolation(cases)
    assert iso["total_cases"] == 48
    assert iso["dev_cases"] == 24 and iso["holdout_cases"] == 24
    assert len(iso["dev_contracts"]) == 6 and len(iso["holdout_contracts"]) == 6
    assert iso["contract_overlap"] == []
    assert iso["family_overlap"] == []
    assert iso["supplier_overlap"] == []
    assert iso["balanced"] is True and iso["isolated"] is True


def test_ab02_ablation_reports_added_catches_false_escalations_failures_and_cost():
    """AB02: 分别报告新增拦截、误拦、系统失败、转人工负担与精确 Decimal 成本，并执行采纳守门。"""
    out = run_ablation()
    res = out["results"]

    # 1. 规则基线：holdout 12 异常拦住 6（rule_visible），漏 6（subtle），0 误拦，0 成本
    base_h = res["rule_baseline"]["holdout"]
    assert base_h["total_catches"] == 6 and base_h["missed_anomalies"] == 6
    assert base_h["added_catches"] == 0 and base_h["false_escalations"] == 0
    assert base_h["system_failures"] == 0 and Decimal(base_h["total_cost_cny"]) == Decimal("0.00")
    assert base_h["adoption_verdict"] == "baseline"

    # 2. 独立原文复核员：holdout 新增拦截 6/6（100% 捕获虚假引文与遗漏补充协议），0 误拦（无害地址函不误拦），0 失败 → adopt
    ind_h = res["independent_source_reviewer"]["holdout"]
    assert ind_h["total_catches"] == 12 and ind_h["added_catches"] == 6
    assert ind_h["missed_anomalies"] == 0 and ind_h["false_escalations"] == 0
    assert ind_h["system_failures"] == 0 and ind_h["rechecks_triggered"] == 6
    assert Decimal(ind_h["total_cost_cny"]) > Decimal("0")
    assert ind_h["adoption_verdict"] == "adopt"

    # 3. 噪声模拟模型：产生误拦（对无害地址函误报）与系统解析失败 → 守门拒绝采纳（keep_rule_baseline）
    noisy_h = res["noisy_model_simulator"]["holdout"]
    assert noisy_h["false_escalations"] > 0
    assert noisy_h["system_failures"] > 0
    assert noisy_h["adoption_verdict"] == "keep_rule_baseline"


def test_ab03_ablation_is_deterministic_across_three_rounds():
    """AB03: 三轮离线运行结果零波动。"""
    r1, r2, r3 = run_ablation(), run_ablation(), run_ablation()
    assert r1 == r2 == r3
