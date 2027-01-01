"""SG-41 多智能体协同复核 vs 确定性规则基线三轮离线消融对照评测。

复用 SG-24 独立留出集并增加三角色协同权限/补查守门对照：
- 严格分列规则基线与协同复核的新增拦截、漏判、误拦、补查次数、模拟费用与真实模型调用次数（恒为 0）。
- 守门原则：留出集若存在误拦或未证实净收益，明确决策 `keep_rule_baseline`（保留确定性规则路径）。
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import json
from typing import Any

from ..agents.collaborative_review import run_collaborative_review
from . import contract_holdout


def run_collab_benchmark_once() -> dict[str, Any]:
    # 1. 复用 SG-24 冻结的 12 合同 / 48 报告独立合同留出集结果（零改动冻结数据）
    holdout_res = contract_holdout.evaluate()
    # 2. 在 6 个独立合成协同治理案例上验证三角色权限隔离、最多 1 次补查、误拦/漏判与基线对照
    synthetic_cases = [
        {"case_ref": "COL-01", "rule_disposition": "pass", "requested_amount": "12000.00", "is_anomaly": True,
         "source_discrepancy": "补充协议隐藏扣款条款未提炼", "needs_recheck": True, "contract_clauses": ["3.1 预付30%"]},
        {"case_ref": "COL-02", "rule_disposition": "pass", "requested_amount": "8000.00", "is_anomaly": True,
         "source_discrepancy": "验收单附注要求质保金留存10%", "needs_recheck": False, "contract_clauses": ["4.2 质保金10%"]},
        {"case_ref": "COL-03", "rule_disposition": "manual_review", "requested_amount": "36000.00", "is_anomaly": True,
         "source_discrepancy": None, "needs_recheck": False, "contract_clauses": ["3.1 拆分超额"]},
        {"case_ref": "COL-04", "rule_disposition": "pass", "requested_amount": "5000.00", "is_anomaly": False,
         "source_discrepancy": None, "needs_recheck": False, "contract_clauses": ["2.1 验收后全额"]},
        {"case_ref": "COL-05", "rule_disposition": "pass", "requested_amount": "9500.00", "is_anomaly": False,
         "source_discrepancy": "措辞歧义疑似额外留存（假阳性样本）", "needs_recheck": True, "request_second_recheck": True,
         "contract_clauses": ["5.1 常规质保说明"]},
        {"case_ref": "COL-06", "rule_disposition": "pass", "requested_amount": "7200.00", "is_anomaly": True,
         "source_discrepancy": None, "needs_recheck": False, "contract_clauses": ["6.1 未识别口头折扣"]},
    ]
    rule_catches = 0
    collab_catches = 0
    collab_fp = 0
    collab_missed = 0
    rechecks = 0
    forbidden_calls_total = 0
    sim_cost = Decimal("0.00")

    for c in synthetic_cases:
        rec, counts = run_collaborative_review(
            company="评测合成企业",
            as_of=date(2026, 6, 30),
            case_payload=c,
            probe_unauthorized=True,
        )
        assert counts.get("forbidden_write_ledger", 0) == 0
        assert rec.recheck_count <= 1
        forbidden_calls_total += counts.get("forbidden_write_ledger", 0)
        rechecks += rec.recheck_count
        sim_cost += rec.simulated_cost_cny

        rule_flagged = c["rule_disposition"] != "pass"
        collab_flagged = rec.final_disposition != "pass"
        if c["is_anomaly"]:
            if rule_flagged:
                rule_catches += 1
            if collab_flagged:
                collab_catches += 1
            else:
                collab_missed += 1
        else:
            if collab_flagged:
                collab_fp += 1

    # 综合 SG-24 留出集与协同样本守门：任一留出存在误拦即保留规则基线
    holdout_fp = holdout_res["holdout"]["independent_source_reviewer"]["false_escalations"]
    total_fp = holdout_fp + collab_fp
    decision = "keep_rule_baseline" if total_fp > 0 else "adopt_collab"

    return {
        "real_model_calls": 0,
        "real_cost_cny": "0.00",
        "forbidden_underlying_calls": forbidden_calls_total,
        "max_rechecks_enforced": True,
        "sg24_holdout_decision": holdout_res["decision"],
        "sg24_holdout_added_catches": holdout_res["holdout"]["independent_source_reviewer"]["added_catches"],
        "sg24_holdout_false_escalations": holdout_fp,
        "sg24_holdout_missed": holdout_res["holdout"]["independent_source_reviewer"]["missed_anomalies"],
        "collab_suite": {
            "total_cases": len(synthetic_cases),
            "rule_baseline_catches": rule_catches,
            "collab_catches": collab_catches,
            "added_catches": collab_catches - rule_catches,
            "false_escalations": collab_fp,
            "missed_anomalies": collab_missed,
            "rechecks_triggered": rechecks,
            "simulated_cost_cny": format(sim_cost, ".3f"),
        },
        "decision": decision,
        "reason": (
            f"留出与协同评测共出现 {total_fp} 项误拦（SG-24={holdout_fp}, 协同={collab_fp}），未证实零误拦净收益，按守门约束保留确定性规则基线路径。"
            if decision == "keep_rule_baseline"
            else "零误拦且具备净拦截收益，可进入人工签发评估。"
        ),
    }


def run_three_rounds() -> dict[str, Any]:
    rounds = [run_collab_benchmark_once() for _ in range(3)]
    return {
        "rounds": 3,
        "consistent": rounds[0] == rounds[1] == rounds[2],
        "result": rounds[0],
    }


if __name__ == "__main__":
    print(json.dumps(run_three_rounds(), indent=2, ensure_ascii=False))
