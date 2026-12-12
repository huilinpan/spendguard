"""生成并冻结路由 gold。

    python scripts/build_route_gold.py            # 生成 + 写 manifest（含 sha256）
    python scripts/build_route_gold.py --check    # 只校验现有 gold 是否被改过

gold 一旦生成就不该再动：改了 sha 就会变，CI 会红。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from spendguard.agents.route_gold import (  # noqa: E402
    GOLD_PATH,
    MANIFEST_PATH,
    load_manifest,
    sha256_file,
    write_gold,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true", help="校验现有 gold 的 sha256")
    args = parser.parse_args(argv)

    if args.check:
        if not GOLD_PATH.exists():
            print("gold 不存在，先跑一次不带 --check 的")
            return 2
        manifest = load_manifest()
        actual = sha256_file(GOLD_PATH)
        ok = actual == manifest["sha256"]
        print(f"manifest sha256 = {manifest['sha256']}")
        print(f"actual   sha256 = {actual}")
        print(f"count = {manifest['count']}  by_route = {manifest['by_route']}")
        print("OK" if ok else "MISMATCH：gold 被改过")
        return 0 if ok else 1

    manifest = write_gold()
    print(f"wrote {GOLD_PATH}")
    print(f"wrote {MANIFEST_PATH}")
    print(f"count = {manifest['count']}")
    print(f"by_route = {manifest['by_route']}")
    print(f"sha256 = {manifest['sha256']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
