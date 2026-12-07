"""从 AnomalySpec 生成 docs/异常判定矩阵.md。

文档不手改：改矩阵请改 `src/spendguard/match/anomaly.py`，然后重跑本脚本。
用法：
    python scripts/dump_matrix.py
"""

from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from spendguard.match.anomaly import MATRIX_VERSION, by_priority  # noqa: E402

OUT = ROOT / "docs" / "异常判定矩阵.md"


def main() -> int:
    specs = by_priority()
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    lines: list[str] = [
        "# 异常判定矩阵",
        "",
        f"> 生成时间：{stamp} ｜ 矩阵版本：`{MATRIX_VERSION}` ｜ 来源：`src/spendguard/match/anomaly.py`",
        ">",
        "> **本文件由脚本生成，请勿手改。** 改矩阵请改代码，然后运行 `python scripts/dump_matrix.py`。",
        "",
        "## 一、总览",
        "",
        "| 优先级 | 码 | 名称 | 默认严重度 | 处置 | 可补正 | 依据条款类型 |",
        "|---:|---|---|---|---|---|---|",
    ]
    for s in specs:
        clause = s.clause_kind.value if s.clause_kind else "—"
        lines.append(
            f"| {s.priority} | `{s.code.value}` | {s.title} | {s.default_severity.value} "
            f"| {s.disposition.value} | {'是' if s.remediable else '否'} | {clause} |"
        )

    lines += [
        "",
        "## 二、判定顺序",
        "",
        "按优先级从小到大判定，**命中即记录，不短路**（一次审核可能同时命中多类，全部返回）：",
        "",
        "```",
        " → ".join(f"{s.priority}.{s.title}" for s in specs),
        "```",
        "",
        "## 三、逐条定义",
        "",
    ]

    for s in specs:
        lines += [
            f"### {s.priority}. `{s.code.value}` — {s.title}",
            "",
            f"- **默认严重度**：`{s.default_severity.value}`",
            f"- **处置建议**：`{s.disposition.value}`",
            f"- **能否补正**：{'能（补齐材料后可重审）' if s.remediable else '不能（需人工判定或拒绝）'}",
            f"- **依据条款类型**：`{s.clause_kind.value if s.clause_kind else '无需引用条款'}`",
            f"- **依赖字段**：{('、'.join(f'`{d}`' for d in s.depends_on)) if s.depends_on else '无'}",
            f"- **规则**：{s.rule}",
            f"- **阈值**：{('、'.join(f'`{k}={v}`' for k, v in s.thresholds.items())) if s.thresholds else '无'}",
            f"- **误报风险**：{s.false_positive_risk}",
            f"- **正例**：{s.example}",
            "",
        ]

    lines += [
        "## 四、严重度与处置的对应关系",
        "",
        "| 严重度 | 含义 | 是否阻止付款 |",
        "|---|---|---|",
        "| `block` | 阻断，必须先处理 | 是 |",
        "| `warn` | 提示，可继续但有风险 | 否 |",
        "| `info` | 仅记录（对照组用） | 否 |",
        "",
        "| 处置 | 含义 |",
        "|---|---|",
        "| `pass` | 直接通过 |",
        "| `remediate` | 补齐材料后可过 |",
        "| `manual` | 转人工复核 |",
        "| `reject` | 拒绝，不可补正 |",
        "",
    ]

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text("\n".join(lines), encoding="utf-8")
    print(f"written: {OUT} ({len(specs)} specs, matrix {MATRIX_VERSION})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
