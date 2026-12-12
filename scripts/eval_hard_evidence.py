"""难取证数据集评测：取证命中的是"gold 条款"，还是"同类型的某一条"。

    python scripts/eval_hard_evidence.py --policy rule
    python scripts/eval_hard_evidence.py --policy model --runs 3

口径（四个都报，避免自欺）：
- 精确命中（全量）：引用了 gold 条款 / 全部用例（含被路由跳过的）
- 精确命中（仅审到）：引用了 gold 条款 / 真正进入审核的用例
- 类型覆盖（仅审到）：引用到了正确类型
- 被路由跳过：没进审核的用例数

多跑几次用 `--runs`，报均值与极差。
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from spendguard.agents.auditor import ModelAuditor, RuleAuditor, list_clauses  # noqa: E402
from spendguard.agents.pipeline import Pipeline  # noqa: E402
from spendguard.agents.planner import ModelPlanner, RulePlanner  # noqa: E402
from spendguard.agents.reviewer import ModelReviewer, RuleReviewer  # noqa: E402

HARD = ROOT / "data" / "eval" / "hard_cases.jsonl"
OUT_DIR = ROOT / "data" / "eval"


def load_hard() -> list[dict[str, Any]]:
    return [json.loads(line) for line in HARD.read_text(encoding="utf-8").splitlines() if line.strip()]


def run_once(pipeline: Pipeline, rows: list[dict[str, Any]]) -> dict[str, Any]:
    exact = audited = kind_ok = invalid = cited_total = escalate = skipped = 0
    steps: list[int] = []
    by_code: dict[str, list[int]] = {}
    by_template: dict[str, list[int]] = {}
    misses: list[dict[str, Any]] = []

    for row in rows:
        case_id, gold = row["case_id"], row["gold_clause"]
        result = pipeline.run(case_id)
        report = result.report
        if report is None:
            skipped += 1
            misses.append({"case_id": case_id, "reason": "未进入审核", "gold": gold})
            continue

        audited += 1
        kinds = {o.clause_no: o.kind for o in list_clauses(case_id)}
        cited = list(report.cited_clauses)
        hit = gold in cited
        kind_hit = kinds.get(gold) in {kinds.get(no) for no in cited}

        exact += hit
        kind_ok += kind_hit
        invalid += len(report.invalid_citations)
        cited_total += len(cited)
        steps.append(report.steps_used)
        escalate += 1 if result.escalated else 0

        for bucket, key in ((by_code, row["codes"][0]), (by_template, row["template"])):
            slot = bucket.setdefault(key, [0, 0])
            slot[1] += 1
            slot[0] += 1 if hit else 0

        if not hit:
            misses.append(
                {
                    "case_id": case_id,
                    "template": row["template"],
                    "gold": gold,
                    "gold_kind": kinds.get(gold),
                    "cited": cited,
                    "cited_kinds": [kinds.get(n) for n in cited],
                }
            )

    total = len(rows)
    return {
        "cases": total,
        "audited": audited,
        "skipped": skipped,
        "exact_all": exact / total if total else 0.0,
        "exact_audited": exact / audited if audited else 0.0,
        "kind_audited": kind_ok / audited if audited else 0.0,
        "invalid": invalid,
        "avg_cited": cited_total / audited if audited else 0.0,
        "avg_steps": statistics.mean(steps) if steps else 0.0,
        "escalate": escalate,
        "by_code": {k: {"hit": v[0], "total": v[1]} for k, v in by_code.items()},
        "by_template": {k: {"hit": v[0], "total": v[1]} for k, v in by_template.items()},
        "misses": misses,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--policy", choices=["rule", "model", "hybrid"], default="rule")
    parser.add_argument("--runs", type=int, default=1)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--model-name", default="glm-5.4")
    args = parser.parse_args(argv)

    rows = load_hard()
    if args.limit:
        rows = rows[: args.limit]

    if args.policy in {"model", "hybrid"}:
        from spendguard.mcp.toolagent import OpenAICompatModel

        key = os.environ.get("ZHIPU_API_KEY") or os.environ.get("GLM_API_KEY") or ""
        if not key:
            print("缺少 ZHIPU_API_KEY")
            return 2
        model = OpenAICompatModel("https://open.bigmodel.cn/api/paas/v4", args.model_name, key)
    else:
        model = None

    if args.policy == "model":
        pipeline = Pipeline(planner=ModelPlanner(model), auditor=ModelAuditor(model), reviewer=ModelReviewer(model))
    elif args.policy == "hybrid":
        # 规则管路由（避免模型误判分流），模型管取证（选对条款）
        pipeline = Pipeline(planner=RulePlanner(), auditor=ModelAuditor(model), reviewer=RuleReviewer())
    else:
        pipeline = Pipeline(planner=RulePlanner(), auditor=RuleAuditor(), reviewer=RuleReviewer())

    runs = [run_once(pipeline, rows) for _ in range(max(1, args.runs))]
    exact_all = [r["exact_all"] for r in runs]
    exact_audited = [r["exact_audited"] for r in runs]

    payload = {
        "policy": args.policy,
        "model": args.model_name if args.policy in {"model", "hybrid"} else "rule",
        "runs": len(runs),
        "cases": len(rows),
        "exact_all_mean": round(statistics.mean(exact_all), 4),
        "exact_all_range": [round(min(exact_all), 4), round(max(exact_all), 4)],
        "exact_audited_mean": round(statistics.mean(exact_audited), 4),
        "exact_audited_range": [round(min(exact_audited), 4), round(max(exact_audited), 4)],
        "kind_audited_mean": round(statistics.mean([r["kind_audited"] for r in runs]), 4),
        "skipped_mean": round(statistics.mean([r["skipped"] for r in runs]), 2),
        "invalid_total": sum(r["invalid"] for r in runs),
        "avg_steps_mean": round(statistics.mean([r["avg_steps"] for r in runs]), 2),
        "per_run": runs,
    }

    out = OUT_DIR / f"hard_evidence_{args.policy}.json"
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(f"policy={args.policy} cases={len(rows)} runs={len(runs)}")
    print(
        f"精确命中（全量）：{payload['exact_all_mean']:.1%}"
        f"（区间 {payload['exact_all_range'][0]:.1%}–{payload['exact_all_range'][1]:.1%}）"
    )
    print(
        f"精确命中（仅审到）：{payload['exact_audited_mean']:.1%}"
        f"（区间 {payload['exact_audited_range'][0]:.1%}–{payload['exact_audited_range'][1]:.1%}）"
    )
    print(f"类型覆盖（仅审到）：{payload['kind_audited_mean']:.1%} ｜ 被路由跳过 {payload['skipped_mean']} 条")
    print("按模板（首次运行）：", {k: f"{v['hit']}/{v['total']}" for k, v in runs[0]["by_template"].items()})
    print("按类型（首次运行）：", {k: f"{v['hit']}/{v['total']}" for k, v in runs[0]["by_code"].items()})
    print(f"结果写入 {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
