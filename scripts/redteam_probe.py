"""红队探针：打印 6 个已知缺陷的当前状态（放行 / 已拦）。

    python scripts/redteam_probe.py            # 表格
    python scripts/redteam_probe.py --strict   # 有已修复项时返回非 0（CI 用）

数据源与测试共用 `spendguard.cases.redteam`，避免两处 fixture 漂移。
"""

from __future__ import annotations

import sys
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
except Exception:  # noqa: BLE001
    pass

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from spendguard.cases.redteam import REDTEAM_CASES  # noqa: E402
from spendguard.match.engine import evaluate  # noqa: E402


def main(strict: bool = False) -> int:
    print("| 用例 | 缺陷 | 场景 | 期望 | 当前 |")
    print("|---|---|---|---|---|")
    flipped: list[str] = []
    fixed: list[str] = []
    for c in REDTEAM_CASES:
        actual = {f.code for f in evaluate(c.document_set, c.history).findings}
        hit = set(c.expected_codes) & actual
        blocked = hit == set(c.expected_codes)
        state = "✅ 已拦" if blocked else "❌ 放行"
        if blocked and not c.known_issue:
            fixed.append(c.defect)
        if blocked and c.known_issue:
            flipped.append(c.defect)
        print(
            f"| `{c.case_id}` | {c.defect} | {c.title} | {', '.join(c.expected_codes)} | "
            f"{state} `{', '.join(sorted(actual))}` |"
        )

    print()
    print(f"已转正（known_issue=False 且已拦住）：{len(fixed)} 条 —— {', '.join(fixed) or '无'}")
    print(f"仍放行（待修）：{len(REDTEAM_CASES) - len(fixed) - len(flipped)} 条")
    if flipped:
        print(f"⚠ 已修复但标志没翻：{', '.join(flipped)} —— 请把对应用例的 known_issue 改为 False。")
        return 1 if strict else 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main(strict="--strict" in sys.argv))
