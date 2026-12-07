"""在冻结的 W3 数据集上跑基线，产出 docs/W3-基线.md。

    python scripts/eval_w3.py            # 引擎基线
    python scripts/eval_w3.py --agent    # 走完整状态图（含 harness/审计）

指标定义：
- **case_exact**：整条用例的异常集合与 ground truth 完全一致；
- **code_recall / code_precision**：按异常码计的召回与精确；
- **误报率**：正常组里被判出任何非 normal 的比例；
- **处置准确率**：最终处置建议与期望一致。
"""

from __future__ import annotations

import json
import sys
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
except Exception:  # noqa: BLE001
    pass

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from spendguard.contracts import Disposition, DocumentSet, History  # noqa: E402
from spendguard.match.engine import evaluate  # noqa: E402

DATA = ROOT / "data" / "eval" / "w3_cases.jsonl"
MANIFEST = ROOT / "data" / "eval" / "w3_manifest.json"
OUT = ROOT / "docs" / "W3-基线.md"


def load() -> list[dict]:
    return [json.loads(line) for line in DATA.read_text(encoding="utf-8").splitlines() if line.strip()]


def run_engine(rec: dict) -> tuple[set[str], object, float]:
    ds = DocumentSet.model_validate(rec["document_set"])
    hist = History.model_validate(rec["history"])
    started = time.perf_counter()
    verdict = evaluate(ds, hist)
    elapsed = (time.perf_counter() - started) * 1000
    return {f.code for f in verdict.findings}, verdict, elapsed


def main(use_agent: bool = False) -> int:
    records = load()
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))

    rows = []
    per_code = defaultdict(lambda: {"tp": 0, "expected": 0, "found": 0})
    exact = 0
    disp_ok = 0
    elapsed_ms: list[float] = []

    for rec in records:
        if use_agent:
            from spendguard.agent import run_case

            ds = DocumentSet.model_validate(rec["document_set"])
            hist = History.model_validate(rec["history"])
            started = time.perf_counter()
            result = run_case(ds, hist)
            elapsed_ms.append((time.perf_counter() - started) * 1000)
            actual = set(result.codes)
            actual.discard("normal")
            disposition = result.disposition
        else:
            actual, verdict, ms = run_engine(rec)
            elapsed_ms.append(ms)
            actual.discard("normal")
            disposition = verdict.top_disposition

        expected = set(rec["codes"])
        hit = actual & expected
        for code in expected:
            per_code[code]["expected"] += 1
            per_code[code]["tp"] += 1 if code in actual else 0
        for code in actual - expected:
            per_code[code]["found"] += 1
        exact += 1 if actual == expected else 0
        disp_ok += 1 if disposition.value == rec["expected_disposition"] else 0
        if actual != expected:
            rows.append((rec, sorted(expected), sorted(actual)))

    n = len(records)
    anomalies = [r for r in records if r["group"] == "anomaly"]
    normals = [r for r in records if r["group"] == "normal"]
    fp = sum(1 for r in normals if run_engine(r)[0] - {"normal"})
    tp_total = sum(v["tp"] for v in per_code.values())
    exp_total = sum(v["expected"] for v in per_code.values())
    found_total = sum(v["found"] for v in per_code.values())

    recall = tp_total / exp_total if exp_total else 0
    precision = tp_total / (tp_total + found_total) if (tp_total + found_total) else 0
    avg_ms = sum(elapsed_ms) / len(elapsed_ms)

    by_diff: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for rec in records:
        if rec["group"] != "anomaly":
            continue
        actual = run_engine(rec)[0] - {"normal"}
        by_diff[rec["difficulty"]][1] += 1
        by_diff[rec["difficulty"]][0] += 1 if actual == set(rec["codes"]) else 0

    lines = [
        "# W3 基线",
        "",
        f"> 生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M')} ｜ 数据集 `w3_cases.jsonl` ｜ "
        f"sha256 `{manifest['sha256'][:16]}…` ｜ {n} 条",
        f"> 运行模式：{'完整状态图（agent）' if use_agent else '引擎直跑'}",
        "",
        "## 一、总览",
        "",
        "| 指标 | 值 |",
        "|---|---|",
        f"| 用例全部正确（case_exact） | **{exact}/{n}（{exact / n:.1%}）** |",
        f"| 异常码召回（code_recall） | {recall:.3f} |",
        f"| 异常码精确（code_precision） | {precision:.3f} |",
        f"| 正常组误报率 | **{fp}/{len(normals)}（{fp / len(normals):.1%}）** |",
        f"| 处置建议准确率 | {disp_ok}/{n}（{disp_ok / n:.1%}） |",
        f"| 单条耗时（均值） | {avg_ms:.2f} ms |",
        "",
        "## 二、按难度",
        "",
        "| 难度 | 全对 | 合计 | 准确率 |",
        "|---|---:|---:|---:|",
    ]
    for diff in ("easy", "medium", "hard"):
        ok, total = by_diff.get(diff, [0, 0])
        lines.append(f"| {diff} | {ok} | {total} | {ok / total:.1%} |" if total else f"| {diff} | 0 | 0 | — |")

    lines += ["", "## 三、按异常类型", "", "| 码 | 召回 | 样本数 | 多报次数 |", "|---|---:|---:|---:|"]
    for code, v in sorted(per_code.items(), key=lambda kv: -kv[1]["expected"]):
        r = v["tp"] / v["expected"] if v["expected"] else 0
        lines.append(f"| `{code}` | {r:.0%} | {v['expected']} | {v['found']} |")

    if rows:
        lines += ["", "## 四、不一致明细", "", "| 用例 | 分组 | 期望 | 实际 |", "|---|---|---|---|"]
        for rec, exp, act in rows[:40]:
            lines.append(f"| `{rec['case_id']}` | {rec['group']}/{rec['difficulty']} | {', '.join(exp)} | {', '.join(act)} |")
        if len(rows) > 40:
            lines.append(f"| … | 仅显示前 40 条，共 {len(rows)} 条 | | |")
    else:
        lines += ["", "## 四、不一致明细", "", "无。", ""]

    lines += [
        "",
        "## 五、口径说明（重要）",
        "",
        "- 数据集由注入器生成，ground truth 来自**注入意图**，不来自引擎；",
        "- 但生成器在开发阶段与引擎做过一致性校验，**这条 100% 属于“自洽性基线”，不是泛化能力**；",
        "- 真正的外部验证要等真实单据（建议用 ContractGuard 里的公开 PDF 改造），届时另设 holdout；",
        "- 正常组误报率是更有价值的指标：它衡量“会不会把没事的单子拦下来”。",
        "",
    ]

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text("\n".join(lines), encoding="utf-8")
    print(f"written: {OUT}")
    print(f"exact {exact}/{n}  recall {recall:.3f}  precision {precision:.3f}  fp {fp}/{len(normals)}  avg {avg_ms:.2f}ms")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(use_agent="--agent" in sys.argv))
