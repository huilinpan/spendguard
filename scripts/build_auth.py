"""冻结真实性套件（24 条）。

    python scripts/build_auth.py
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

from spendguard.cases.authenticity import AUTH_CASES, CONSISTENCY_CODES, LOSS_TYPES  # noqa: E402
from spendguard.match.engine import evaluate  # noqa: E402

OUT = ROOT / "data" / "eval"


def to_record(c) -> dict:
    return {
        "case_id": c.case_id,
        "code": c.code.value,
        "loss_type": c.loss_type,
        "title": c.title,
        "document_set": c.document_set.model_dump(mode="json"),
        "history": c.history.model_dump(mode="json"),
    }


def main() -> int:
    # 生成期自检：必须只命中目标码，且不出现任何一致性异常
    bad = []
    for c in AUTH_CASES:
        actual = {f.code for f in evaluate(c.document_set, c.history).findings}
        if actual != {c.code.value}:
            bad.append((c.case_id, c.code.value, sorted(actual)))
        if actual & {x.value for x in CONSISTENCY_CODES}:
            bad.append((c.case_id, "混入一致性异常", sorted(actual)))
    if bad:
        print(f"用例不纯，先修注入器：{bad[:5]}")
        return 1

    OUT.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(to_record(c), ensure_ascii=False, sort_keys=True) for c in AUTH_CASES]
    payload = "\n".join(lines) + "\n"
    path = OUT / "authenticity.jsonl"
    path.write_bytes(payload.encode("utf-8"))

    manifest = {
        "count": len(AUTH_CASES),
        "sha256": hashlib.sha256(payload.encode("utf-8")).hexdigest(),
        "by_loss_type": dict(Counter(c.loss_type for c in AUTH_CASES)),
        "consistency_codes": sorted(x.value for x in CONSISTENCY_CODES),
    }
    (OUT / "authenticity_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    print(f"written: {path} ({len(AUTH_CASES)} cases)")
    print(f"sha256 : {manifest['sha256']}")
    print(f"loss   : {len(manifest['by_loss_type'])} 类 × {len(AUTH_CASES) // len(LOSS_TYPES)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
