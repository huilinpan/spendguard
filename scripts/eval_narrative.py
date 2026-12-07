"""措辞层批测：30 条用例各跑一次真实模型，统计回退率与产出特征。

    $env:LLM_API_KEY = "<your-key>"
    python scripts/eval_narrative.py

没有 key 时直接退出，不伪造数据。

关注三个数：
1. **回退率**：守卫拦下多少（数字/结论/形态）——这是措辞层的主要风险指标；
2. **字数**：模板版 vs 模型版，看是否真的"更像人话"；
3. **tokens**：单次说明的成本。
"""

from __future__ import annotations

import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
except Exception:  # noqa: BLE001
    pass

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from spendguard.agent import default_client, narrate, render_narrative, run_case  # noqa: E402
from spendguard.cases import ALL_CASES  # noqa: E402

OUT = ROOT / "docs" / "措辞层批测.md"


def main() -> int:
    client = default_client()
    if client.name == "null":
        print("未配置 LLM_API_KEY，跳过。")
        return 2

    rows = []
    reasons: Counter[str] = Counter()
    for case in ALL_CASES:
        result = run_case(case.document_set, case.history)
        template = render_narrative(
            case_id=result.case_id,
            findings=result.findings,
            evidence=result.evidence,
            disposition=result.disposition,
        )
        n = narrate(result, client)
        rows.append((case, template, n))
        if n.status != "ok":
            reasons[(n.reason or "未知").split("：")[0]] += 1

    ok = sum(1 for _, _, n in rows if n.status == "ok")
    total_tokens = sum(n.tokens for _, _, n in rows)
    t_chars = sum(len(t) for _, t, _ in rows) / len(rows)
    m_chars = sum(len(n.text) for _, _, n in rows) / len(rows)
    cost = total_tokens / 1_000_000 * 0.218  # 按历史混合单价估算，非账单

    lines = [
        "# 措辞层批测",
        "",
        f"> 生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M')} ｜ 模型：`{client.name}` ｜ 用例 {len(rows)} 条",
        "",
        "## 一、汇总",
        "",
        "| 指标 | 值 |",
        "|---|---|",
        f"| 模型改写成功 | **{ok}/{len(rows)}** |",
        f"| 回退模板 | {len(rows) - ok} |",
        f"| 回退率 | {(len(rows) - ok) / len(rows):.1%} |",
        f"| 平均字数（模板） | {t_chars:.0f} |",
        f"| 平均字数（模型） | {m_chars:.0f} |",
        f"| 总 tokens | {total_tokens} |",
        f"| 估算成本 | ¥{cost:.4f}（按 ¥0.218/百万 token，非账单） |",
        "",
    ]

    if reasons:
        lines += ["### 回退原因分布", "", "| 原因 | 条数 |", "|---|---:|"]
        for reason, count in reasons.most_common():
            lines.append(f"| {reason} | {count} |")
        lines.append("")

    lines += ["## 二、逐条", "", "| 用例 | 结论 | 状态 | 模板字数 | 模型字数 | tokens | 备注 |", "|---|---|---|---:|---:|---:|---|"]
    for case, template, n in rows:
        verdict = "通过" if not case.expected_blocking else "阻断"
        mark = "ok" if n.status == "ok" else "fallback"
        note = n.reason or "—"
        lines.append(
            f"| `{case.case_id}` | {verdict} | {mark} | {len(template)} | {len(n.text)} | {n.tokens} | {note} |"
        )

    lines.append("")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text("\n".join(lines), encoding="utf-8")
    print(f"written: {OUT}")
    print(f"ok {ok}/{len(rows)}  fallback {len(rows) - ok}  tokens {total_tokens}  cost ¥{cost:.4f}")
    if reasons:
        print("reasons:", dict(reasons))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
