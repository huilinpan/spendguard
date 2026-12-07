"""生成并冻结 W3 评测集（150 条）。

    python scripts/build_w3.py

产出：
    data/eval/w3_cases.jsonl     150 条，含 ground truth
    data/eval/w3_manifest.json   条数、分布、sha256（用于复现校验）

**冻结的意义**：之后改引擎不能改数据集；数据集变了 sha256 就会变，评测数字不可比。
"""

from __future__ import annotations

import hashlib
import json
import sys
from collections import Counter
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
except Exception:  # noqa: BLE001
    pass

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from spendguard.cases.generator import EvalCase, build_cases  # noqa: E402
from spendguard.match.engine import evaluate  # noqa: E402

OUT = ROOT / "data" / "eval"


def to_record(c: EvalCase) -> dict:
    return {
        "case_id": c.case_id,
        "group": c.group,
        "difficulty": c.difficulty,
        "label": c.label,
        "codes": [x.value for x in c.codes],
        "expected_blocking": c.expected_blocking,
        "expected_disposition": c.expected_disposition.value,
        "document_set": c.ds.model_dump(mode="json"),
        "history": c.history.model_dump(mode="json"),
    }


def main() -> int:
    cases = build_cases()
    if len(cases) != 150:
        print(f"条数不是 150：{len(cases)}")
        return 1

    # 生成期自检：注入意图 vs 引擎结论，不一致说明注入器写歪了
    mismatch = []
    for c in cases:
        actual = {f.code for f in evaluate(c.ds, c.history).findings}
        expected = {x.value for x in c.codes} or {"normal"}
        if actual != expected:
            mismatch.append((c.case_id, sorted(expected), sorted(actual)))
    if mismatch:
        print(f"注入意图与引擎不一致 {len(mismatch)} 条，先修注入器：{mismatch[:5]}")
        return 1

    OUT.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(to_record(c), ensure_ascii=False, sort_keys=True) for c in cases]
    payload = "\n".join(lines) + "\n"
    path = OUT / "w3_cases.jsonl"
    # 必须写字节：Windows 文本模式会把 \n 变成 \r\n，导致文件哈希与 manifest 对不上
    path.write_bytes(payload.encode("utf-8"))

    manifest = {
        "count": len(cases),
        "sha256": hashlib.sha256(payload.encode("utf-8")).hexdigest(),
        "by_group": dict(Counter(c.group for c in cases)),
        "by_difficulty": dict(Counter(c.difficulty for c in cases)),
        "by_group_difficulty": dict(Counter(f"{c.group}/{c.difficulty}" for c in cases)),
        "by_code": dict(Counter(x.value for c in cases for x in c.codes)),
    }
    (OUT / "w3_manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"written: {path}  ({len(cases)} cases)")
    print(f"sha256 : {manifest['sha256']}")
    print(f"group  : {manifest['by_group']}")
    print(f"diff   : {manifest['by_difficulty']}")
    print(f"codes  : {len(manifest['by_code'])} 类被覆盖")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
