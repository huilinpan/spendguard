"""难取证数据集评测：取证命中的是"gold 条款"，还是"同类型的某一条"。

    python scripts/eval_hard_evidence.py --policy rule
    ZHIPU_API_KEY=... python scripts/eval_hard_evidence.py --policy model

两套指标：
- **精确命中**：引用了 gold 条款（真正要的那一条）；
- **类型覆盖**：引用到了正确类型（宽松口径，W3 上用的就是它）。

两者差距就是"选对条款"的难度。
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

from spendguard.agents.auditor import ModelAuditor, RuleAuditor, list_clauses  # noqa: E402
from spendguard.agents.pipeline import Pipeline  # noqa: E402
from spendguard.agents.planner import ModelPlanner, RulePlanner  # noqa: E402
from spendguard.agents.reviewer import ModelReviewer, RuleReviewer  # noqa: E402

HARD = ROOT / "data" / "eval" / "hard_cases.jsonl"
OUT_DIR = ROOT / "data" / "eval"


def load_hard() -> list[dict[str, Any]]:
    return [json.loads(line) for line in HARD.read_text(encoding="utf-8").splitlines() if line.strip()]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--policy", choices=["rule", "model"], default="rule")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--model-name", default="glm-5.4")
    args = parser.parse_args(argv)

    rows = load_hard()
    if args.limit:
        rows = rows[: args.limit]

    if args.policy == "model":
        from spendguard.mcp.toolagent import OpenAICompatModel

        key = os.environ.get("ZHIPU_API_KEY") or os.environ.get("GLM_API_KEY") or ""
        if not key:
            print("缺少 ZHIPU_API_KEY")
            return 2
        model = OpenAICompatModel("https://open.bigmodel.cn/api/paas/v4", args.model_name, key)
        pipeline = Pipeline(planner=ModelPlanner(model), auditor=ModelAuditor(model), reviewer=ModelReviewer(model))
    else:
        pipeline = Pipeline(planner=RulePlanner(), auditor=RuleAuditor(), reviewer=RuleReviewer())

    exact_hits = 0
    kind_hits = 0
    invalid = 0
    cited_total = 0
    steps: list[int] = []
    escalate = 0
    misses: list[dict[str, Any]] = []
    by_code: dict[str, list[int]] = {}

    for row in rows:
        case_id = row["case_id"]
        gold = row["gold_clause"]
        result = pipeline.run(case_id)
        report = result.report
        if report is None:
            misses.append({"case_id": case_id, "reason": "未进入审核", "cited": [], "gold": gold})
            continue
        kinds = {o.clause_no: o.kind for o in list_clauses(case_id)}
        gold_kind = kinds.get(gold)
        cited = list(report.cited_clauses)
        exact = gold in cited
        kind_ok = gold_kind in {kinds.get(no) for no in cited}
        exact_hits += 1 if exact else 0
        kind_hits += 1 if kind_ok else 0
        invalid += len(report.invalid_citations)
        cited_total += len(cited)
        steps.append(report.steps_used)
        escalate += 1 if result.escalated else 0

        slot = by_code.setdefault(row["codes"][0], [0, 0])
        slot[1] += 1
        slot[0] += 1 if exact else 0

        if not exact:
            misses.append({"case_id": case_id, "gold": gold, "gold_kind": gold_kind, "cited": cited,
                           "cited_kinds": [kinds.get(n) for n in cited]})

    n = len([r for r in rows if r])
    payload = {
        "policy": args.policy,
        "model": args.model_name if args.policy == "model" else "rule",
        "cases": n,
        "exact_gold_hit": round(exact_hits / n, 4) if n else 0.0,
        "kind_coverage": round(kind_hits / n, 4) if n else 0.0,
        "invalid_citations": invalid,
        "avg_cited": round(cited_total / n, 2) if n else 0.0,
        "avg_steps": round(sum(steps) / len(steps), 2) if steps else 0.0,
        "escalate": escalate,
        "by_code": {k: {"hit": v[0], "total": v[1]} for k, v in by_code.items()},
        "misses": misses,
    }

    out = OUT_DIR / f"hard_evidence_{args.policy}.json"
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(f"policy={args.policy} cases={n}")
    print(f"精确命中 gold 条款：{payload['exact_gold_hit']:.1%}")
    print(f"类型覆盖（宽松）：{payload['kind_coverage']:.1%}")
    print(f"无效引用 {invalid} ｜ 平均引用 {payload['avg_cited']} 条 ｜ 平均 {payload['avg_steps']} 步")
    print(f"按异常类型：{ {k: f'{v[0]}/{v[1]}' for k, v in by_code.items()} }")
    print(f"结果写入 {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
