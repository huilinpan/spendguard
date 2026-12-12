"""生成并冻结难取证数据集。

    python scripts/build_hard_cases.py            # 生成 + manifest（含 sha256）
    python scripts/build_hard_cases.py --check    # 校验是否被改过
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from spendguard.cases.hard_contracts import as_record, build_hard_cases, verify  # noqa: E402

OUT = ROOT / "data" / "eval" / "hard_cases.jsonl"
MANIFEST = ROOT / "data" / "eval" / "hard_cases.manifest.json"
VERSION = "2026.12.1"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)

    if args.check:
        if not OUT.exists():
            print("数据不存在，先跑一次不带 --check 的")
            return 2
        manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
        actual = hashlib.sha256(OUT.read_bytes()).hexdigest()
        ok = actual == manifest["sha256"]
        print(f"count={manifest['count']}  sha256={actual}")
        print("OK" if ok else "MISMATCH：数据集被改过")
        return 0 if ok else 1

    cases = build_hard_cases()
    verify(cases)  # 每条都必须真的触发目标异常

    rows = [as_record(c) for c in cases]
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")

    manifest = {
        "version": VERSION,
        "count": len(rows),
        "sha256": hashlib.sha256(OUT.read_bytes()).hexdigest(),
        "by_code": {code: sum(1 for r in rows if r["codes"] == [code]) for code in {r["codes"][0] for r in rows}},
    }
    MANIFEST.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {OUT}")
    print(f"count={manifest['count']}  sha256={manifest['sha256']}")
    print(f"by_code={manifest['by_code']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
