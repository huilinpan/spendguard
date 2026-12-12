"""M3 决策点指标跑批（对应 v2 规划 §13）。

    python scripts/eval_decisions.py --policy rule              # 离线，秒级
    python scripts/eval_decisions.py --policy model --limit 20  # 调模型，需 ZHIPU_API_KEY

指标：
    1. 路由平衡准确率 + manual 召回（不用普通准确率，见规划 §13 的说明）
    2. 取证覆盖率（要求的所有条款类型都引用到）
    3. 无效引用数（引用不存在的条款，必须为 0）
    4. 循环深度（平均步骤）
    5. Reviewer 加严率（观察项）

结果写 `data/eval/m3_decisions.json`，供报告与面试引用。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from spendguard.agents.auditor import (  # noqa: E402
    ModelAuditor,
    RuleAuditor,
    evidence_targets,
    fetch_clause,
    list_clauses,
)
from spendguard.agents.contracts import Route  # noqa: E402
from spendguard.agents.pipeline import Pipeline  # noqa: E402
from spendguard.agents.planner import ModelPlanner, RulePlanner  # noqa: E402
from spendguard.agents.reviewer import ModelReviewer, RuleReviewer  # noqa: E402
from spendguard.agents.route_gold import load_gold  # noqa: E402

OUT_DIR = ROOT / "data" / "eval"


def _class_recall(gold: list[str], pred: list[str], label: str) -> float:
    idx = [i for i, g in enumerate(gold) if g == label]
    if not idx:
        return 0.0
    return sum(1 for i in idx if pred[i] == label) / len(idx)


def route_metrics(case_ids: list[str], predicted: list[str]) -> dict[str, Any]:
    gold_map = load_gold()
    gold = [gold_map[c]["route"] for c in case_ids]
    present = [label for label in ("audit", "manual", "need_docs") if label in set(gold)]
    recalls = {label: _class_recall(gold, predicted, label) for label in present}
    balanced = sum(recalls.values()) / len(recalls) if recalls else 0.0
    plain = sum(1 for g, p in zip(gold, predicted) if g == p) / len(gold) if gold else 0.0
    return {
        "n": len(gold),
        "accuracy_plain": round(plain, 4),
        "balanced_accuracy": round(balanced, 4),
        "per_class_recall": {k: round(v, 4) for k, v in recalls.items()},
        "manual_recall": round(recalls.get("manual", 0.0), 4),
        "pred_distribution": dict(Counter(predicted)),
        "gold_distribution": dict(Counter(gold)),
    }


def evidence_metrics(case_ids: list[str], results: list[Any], kind_by_clause: dict[str, dict[str, str]]) -> dict[str, Any]:
    with_targets = 0
    covered = 0
    partial = 0
    invalid = 0
    cited_total = 0
    no_target_cases = 0

    skipped_by_route = 0
    for case_id, result in zip(case_ids, results):
        report = result.report
        targets = evidence_targets(case_id)
        if not targets:
            no_target_cases += 1
            continue
        if report is None:
            # 路由到 manual / need_docs 的用例根本没跑审核，
            # 不能算进取证分母——否则指标会被路由决策污染。
            skipped_by_route += 1
            continue
        with_targets += 1
        kinds = {kind_by_clause.get(case_id, {}).get(no) for no in report.cited_clauses}
        kinds.discard(None)
        hit = sum(1 for t in targets if t in kinds)
        if hit == len(targets):
            covered += 1
        if hit > 0:
            partial += 1
        invalid += len(report.invalid_citations)
        cited_total += len(report.cited_clauses)

    return {
        "cases_with_targets": with_targets,
        "cases_without_targets": no_target_cases,
        "skipped_by_route": skipped_by_route,
        "coverage": round(covered / with_targets, 4) if with_targets else 0.0,
        "partial": round(partial / with_targets, 4) if with_targets else 0.0,
        "invalid_citations": invalid,
        "avg_cited": round(cited_total / with_targets, 2) if with_targets else 0.0,
    }


def loop_depth(results: list[Any]) -> dict[str, Any]:
    steps = [r.report.steps_used for r in results if r.report is not None]
    return {
        "n": len(steps),
        "avg_steps": round(sum(steps) / len(steps), 2) if steps else 0.0,
        "max_steps": max(steps) if steps else 0,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--policy", choices=["rule", "model"], default="rule")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--model-name", default="glm-5.4")
    args = parser.parse_args(argv)

    case_ids = sorted(load_gold())
    if args.limit:
        case_ids = case_ids[: args.limit]

    if args.policy == "model":
        from spendguard.mcp.toolagent import OpenAICompatModel

        key = os.environ.get("ZHIPU_API_KEY") or os.environ.get("GLM_API_KEY") or ""
        if not key:
            print("缺少 ZHIPU_API_KEY，无法跑 model 策略")
            return 2
        model = OpenAICompatModel("https://open.bigmodel.cn/api/paas/v4", args.model_name, key)
        pipeline = Pipeline(
            planner=ModelPlanner(model),
            auditor=ModelAuditor(model),
            reviewer=ModelReviewer(model),
        )
    else:
        pipeline = Pipeline(planner=RulePlanner(), auditor=RuleAuditor(), reviewer=RuleReviewer())

    # 引用条款 → 类型 的映射（用于判断取证是否命中）
    kind_by_clause: dict[str, dict[str, str]] = {}
    for case_id in case_ids:
        kind_by_clause[case_id] = {o.clause_no: o.kind for o in list_clauses(case_id)}

    results = [pipeline.run(case_id) for case_id in case_ids]
    predicted = [r.decision.route.value for r in results]

    route = route_metrics(case_ids, predicted)
    evidence = evidence_metrics(case_ids, results, kind_by_clause)
    depth = loop_depth(results)

    escalated = sum(1 for r in results if r.escalated)
    fallbacks = sum(
        1
        for r in results
        if (r.decision.source == "fallback")
        or (r.report and r.verdict is None)
        or (r.verdict and r.verdict.source == "fallback")
    )

    payload = {
        "policy": args.policy,
        "model": args.model_name if args.policy == "model" else "rule",
        "cases": len(case_ids),
        "route": route,
        "evidence": evidence,
        "loop": depth,
        "reviewer": {
            "escalated": escalated,
            "escalate_rate": round(escalated / len(case_ids), 4) if case_ids else 0.0,
        },
        "fallback_signals": fallbacks,
    }

    out_path = OUT_DIR / f"m3_decisions_{args.policy}.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(f"policy={args.policy} cases={len(case_ids)}")
    print(f"路由：普通准确率 {route['accuracy_plain']:.1%} ｜ 平衡准确率 {route['balanced_accuracy']:.1%} ｜ manual 召回 {route['manual_recall']:.1%}")
    print(f"取证：覆盖 {evidence['coverage']:.1%} ｜ 部分 {evidence['partial']:.1%} ｜ 无效引用 {evidence['invalid_citations']} ｜ 平均引用 {evidence['avg_cited']} 条")
    print(f"循环：平均 {depth['avg_steps']} 步，最多 {depth['max_steps']} 步")
    print(f"复核：加严 {escalated} 条（{payload['reviewer']['escalate_rate']:.1%}）")
    print(f"结果已写入 {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
