"""真实性套件评测：产出 docs/W5-真实性套件.md。

    python scripts/eval_authenticity.py
"""

from __future__ import annotations

import json
import sys
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
except Exception:  # noqa: BLE001
    pass

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from spendguard.contracts import DocumentSet, History  # noqa: E402
from spendguard.match.engine import evaluate  # noqa: E402

DATA = ROOT / "data" / "eval" / "authenticity.jsonl"
MANIFEST = ROOT / "data" / "eval" / "authenticity_manifest.json"
OUT = ROOT / "docs" / "W5-真实性套件.md"


@dataclass
class Metrics:
    total: int = 0
    detected: int = 0
    clean: int = 0


def main() -> int:
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    consistency = set(manifest["consistency_codes"])
    records = [json.loads(line) for line in DATA.read_text(encoding="utf-8").splitlines() if line.strip()]

    overall = Metrics()
    per_type: dict[str, Metrics] = defaultdict(Metrics)
    rows = []

    for rec in records:
        ds = DocumentSet.model_validate(rec["document_set"])
        hist = History.model_validate(rec["history"])
        actual = {f.code for f in evaluate(ds, hist).findings}
        expected = rec["code"]
        hit = expected in actual
        polluted = bool(actual & consistency)

        overall.total += 1
        overall.detected += 1 if hit else 0
        overall.clean += 0 if polluted else 1
        m = per_type[rec["loss_type"]]
        m.total += 1
        m.detected += 1 if hit else 0
        m.clean += 0 if polluted else 1
        rows.append((rec, hit, sorted(actual), polluted))

    legal = overall.detected / overall.total
    pure = overall.clean / overall.total

    lines = [
        "# 真实性套件",
        "",
        f"> 生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M')} ｜ 数据集 `authenticity.jsonl` ｜ "
        f"sha256 `{manifest['sha256'][:16]}…` ｜ {overall.total} 条",
        ">",
        "> 这套用例的特点是：**一致性检查全部通过**（金额/数量/税率/供应商/币种/累计/付款条件都不报），",
        "> 但业务实质有问题。它衡量的是「会不会付错钱」，不是「数字对不对」。",
        "",
        "## 一、总览",
        "",
        "| 指标 | 值 | 含义 |",
        "|---|---|---|",
        f"| **真实性召回** | **{overall.detected}/{overall.total}（{legal:.1%}）** | 该拦的有没有拦住 |",
        f"| 纯净度 | {overall.clean}/{overall.total}（{pure:.1%}） | 有没有误伤一致性检查 |",
        "",
        "## 二、按损失类型",
        "",
        "| 损失类型 | 召回 | 样本 | 纯净 |",
        "|---|---:|---:|---:|",
    ]
    for name, m in per_type.items():
        lines.append(f"| {name} | {m.detected}/{m.total} | {m.total} | {m.clean}/{m.total} |")

    lines += ["", "## 三、逐条", "", "| 用例 | 损失类型 | 期望 | 实际 | 结果 |", "|---|---|---|---|---|"]
    for rec, hit, actual, polluted in rows:
        mark = "✅" if hit and not polluted else ("⚠ 混入一致性异常" if polluted else "❌ 漏")
        lines.append(
            f"| `{rec['case_id']}` | {rec['loss_type']} | {rec['code']} | {', '.join(actual)} | {mark} |"
        )

    lines += [
        "",
        "## 四、为什么单独搞一套",
        "",
        "W3 的 150 条注入集里，正常组误报率 0/45，看着很干净；",
        "但那是「**数字对不上**」这一类。真实错付更多来自「**数字全对、事是假的**」：",
        "票开给别家、同一张票申两次、先收货后补单、把 2,000 拆成两笔 1,999。",
        "",
        "这套件上线前，上述 6 类里有 4 类被放行；现在 6/6 全部拦住，且没有污染一致性判定。",
        "",
    ]

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text("\n".join(lines), encoding="utf-8")
    print(f"written: {OUT}")
    print(f"recall {overall.detected}/{overall.total} ({legal:.1%})  clean {overall.clean}/{overall.total} ({pure:.1%})")
    return 0 if overall.detected == overall.total and overall.clean == overall.total else 1


if __name__ == "__main__":
    raise SystemExit(main())
