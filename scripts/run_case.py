"""跑单条用例或全部用例，打印报告与审计。

    python scripts/run_case.py W1-C01
    python scripts/run_case.py --all
    python scripts/run_case.py --check      # 只校验，CI 用
"""

from __future__ import annotations

import sys
from pathlib import Path

try:  # Windows 控制台默认 GBK，避免中文与符号打印崩溃
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
except Exception:  # noqa: BLE001
    pass

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from spendguard.agent import default_client, narrate, run_case  # noqa: E402
from spendguard.cases import ALL_CASES, BY_ID  # noqa: E402


def show(case_id: str, with_narrative: bool = False) -> bool:
    case = BY_ID[case_id]
    result = run_case(case.document_set, case.history)
    print(result.report)
    if with_narrative:
        n = narrate(result, default_client())
        print("## 人话说明")
        print()
        print(n.text)
        print()
        print(f"_来源：{n.model} ｜ 状态：{n.status} ｜ 原因：{n.reason or '—'} ｜ tokens：{n.tokens}_")
        print()
    print("## 审计")
    print()
    print("| # | 工具 | 参数哈希 | 缓存 | 耗时ms |")
    print("|---:|---|---|---|---:|")
    for row in result.audit:
        print(f"| {row['seq']} | `{row['tool']}` | `{row['args_hash']}` | {row['cached']} | {row['elapsed_ms']} |")
    print()
    ok = result.codes == {c.value for c in case.expected_codes}
    print(f"结论校验：{'[OK] 与期望一致' if ok else '[MISMATCH] 与期望不一致'}（{case.case_id}）")
    return ok


def check_all() -> int:
    failures = []
    for case in ALL_CASES:
        result = run_case(case.document_set, case.history)
        if result.codes != {c.value for c in case.expected_codes}:
            failures.append(case.case_id)
        if result.can_pay is case.expected_blocking:
            failures.append(f"{case.case_id}(blocking)")
        if not result.audit or not all(r["ok"] for r in result.audit):
            failures.append(f"{case.case_id}(audit)")
    print(f"cases {len(ALL_CASES)} passed {len(ALL_CASES) - len(set(failures))} failures {sorted(set(failures))}")
    return 0 if not failures else 1


def show_all() -> int:
    print("| 用例 | 分组 | 结论 | 异常 | 工具调用 |")
    print("|---|---|---|---|---:|")
    bad = 0
    for case in ALL_CASES:
        r = run_case(case.document_set, case.history)
        ok = r.codes == {c.value for c in case.expected_codes}
        bad += 0 if ok else 1
        verdict = "通过" if r.can_pay else "阻断"
        codes = "、".join(sorted(r.codes))
        print(f"| `{case.case_id}` | {case.group} | {verdict} | {codes} | {len(r.audit)} |")
    print(f"\n共 {len(ALL_CASES)} 条，异常 {bad} 条")
    return 0 if bad == 0 else 1


def main(argv: list[str]) -> int:
    args = [a for a in argv if not a.startswith("--")]
    if "--check" in argv:
        return check_all()
    if "--all" in argv:
        return show_all()
    if not args:
        print(__doc__)
        return 2
    return 0 if show(args[0], with_narrative="--narrate" in argv) else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
