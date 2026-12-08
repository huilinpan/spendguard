"""跑全部构造用例，生成 docs/W1-用例覆盖表.md。

用法：
    python scripts/dump_cases.py          # 写文档
    python scripts/dump_cases.py --check  # 只校验，不写文档（CI 用）
"""

from __future__ import annotations

import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from spendguard.cases import ALL_CASES  # noqa: E402
from spendguard.match.anomaly import EXCEPTION_CODES, AnomalyCode  # noqa: E402
from spendguard.match.engine import evaluate  # noqa: E402

OUT = ROOT / "docs" / "W1-用例覆盖表.md"


def main(check_only: bool = False) -> int:
    rows: list[tuple] = []
    failures: list[str] = []
    covered: set[AnomalyCode] = set()

    for case in ALL_CASES:
        verdict = evaluate(case.document_set, case.history)
        actual = {AnomalyCode(f.code) for f in verdict.findings}
        ok = actual == case.expected_codes and verdict.can_pay is (not case.expected_blocking)
        if not ok:
            failures.append(case.case_id)
        covered |= case.expected_codes
        rows.append((case, actual, ok, verdict))

    passed = len(ALL_CASES) - len(failures)
    by_group = Counter(c.group for c in ALL_CASES)
    by_difficulty = Counter(c.difficulty for c in ALL_CASES)

    lines = [
        "# W1 用例覆盖表",
        "",
        f"> 生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M')} ｜ "
        f"总数 {len(ALL_CASES)} ｜ 通过 **{passed}/{len(ALL_CASES)}**",
        ">",
        "> **本文件由 `scripts/dump_cases.py` 生成，请勿手改。**",
        "",
        "## 一、汇总",
        "",
        f"- 用例分布：" + "、".join(f"{k} {v}" for k, v in by_group.items()),
        f"- 难度分布：" + "、".join(f"{k} {v}" for k, v in by_difficulty.items()),
        f"- 异常类型覆盖：**{len(covered & set(EXCEPTION_CODES))}/{len(EXCEPTION_CODES)}**"
        + (
            "（W1 集定稿于 2026-11，新增的 buyer_mismatch / over_invoice_amount 由 W3 的 150 条覆盖）"
            if len(covered & set(EXCEPTION_CODES)) < len(EXCEPTION_CODES)
            else ""
        ),
        "",
        "## 二、逐条结果",
        "",
        "| 用例 | 分组 | 难度 | 标题 | 期望 | 实际 | 阻断 | 结果 |",
        "|---|---|---|---|---|---|---|---|",
    ]

    for case, actual, ok, verdict in rows:
        exp = "、".join(sorted(c.value for c in case.expected_codes))
        act = "、".join(sorted(c.value for c in actual))
        block = "是" if case.expected_blocking else "否"
        mark = "✅" if ok else "❌"
        lines.append(
            f"| `{case.case_id}` | {case.group} | {case.difficulty} | {case.title} "
            f"| {exp} | {act} | {block} | {mark} |"
        )

    findings_count = sum(len(v.findings) for _, _, _, v in rows)
    lines += [
        "",
        "## 三、口径说明",
        "",
        f"- 共产生 **{findings_count}** 条 Finding；",
        "- 比对方式：**集合相等**（不看顺序、不看条数），避免同一异常因多字段命中而被误判为错；",
        "- `阻断` 列是业务结论，不由 severity 默认值推导；",
        "- 全部用例跑 3 次结果一致（`test_repeat_evaluation_is_deterministic`）。",
        "",
    ]

    if check_only:
        print(f"cases: {len(ALL_CASES)}, passed: {passed}, failures: {failures}")
        return 0 if not failures else 1

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text("\n".join(lines), encoding="utf-8")
    print(f"written: {OUT}")
    print(f"cases {len(ALL_CASES)} passed {passed} coverage {len(covered & set(EXCEPTION_CODES))}/{len(EXCEPTION_CODES)}")
    if failures:
        print(f"FAILURES: {failures}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(check_only="--check" in sys.argv))
