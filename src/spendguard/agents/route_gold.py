"""路由 gold 的生成与读取。

为什么单独一个模块：
- gold 必须由**脚本**生成，不能手写（手写等于按策略量身定做）；
- gold 必须**冻结**（sha256），否则改了 gold 再跑一遍就"进步"了；
- 生成逻辑和策略逻辑分文件，互相独立审阅。

生成规则见 `contracts.route_for`：data_incomplete → need_docs；高风险码 → manual；其余 → audit。

**已知局限**：W3 的 150 条用例里没有 `data_incomplete` 的样本，
所以 `need_docs` 这一档在当前数据集上无法评测。这一点写进了报告，不藏。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Iterator

from ..contracts import DocumentSet, History
from ..match.engine import evaluate
from .contracts import CaseMeta, build_case_meta, route_for

ROUTE_GOLD_VERSION = "2026.12.1"


def project_root() -> Path:
    here = Path(__file__).resolve()
    for base in here.parents:
        if (base / "data" / "eval" / "w3_cases.jsonl").exists():
            return base
    return here.parents[3]


CASES_PATH = project_root() / "data" / "eval" / "w3_cases.jsonl"
GOLD_PATH = project_root() / "data" / "eval" / "route_gold.jsonl"
MANIFEST_PATH = project_root() / "data" / "eval" / "route_gold.manifest.json"


def _load_cases(path: Path = CASES_PATH) -> Iterator[dict[str, Any]]:
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            yield json.loads(line)


def build_gold(cases_path: Path = CASES_PATH) -> list[dict[str, Any]]:
    """逐条跑引擎，得到 finding codes，再按策略算路由。

    注意：这里用的是**引擎跑出来的** codes，不是用例自带的 `codes` 字段。
    两者通常一致，但用引擎结果才是"系统看到什么"，也才能保证 gold 与策略同源可复核。
    """
    out: list[dict[str, Any]] = []
    for rec in _load_cases(cases_path):
        ds = DocumentSet.model_validate(rec["document_set"])
        history = History.model_validate(rec["history"])
        verdict = evaluate(ds, history)
        meta = build_case_meta(ds, verdict.findings)
        route = route_for(meta.finding_codes)
        out.append(
            {
                "case_id": ds.case_id,
                "route": route.value,
                "finding_codes": list(meta.finding_codes),
                "amount_band": meta.amount_band,
                "has_goods_receipt": meta.has_goods_receipt,
            }
        )
    return out


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_gold(path: Path | None = None, cases_path: Path = CASES_PATH) -> dict[str, Any]:
    target = path or GOLD_PATH
    rows = build_gold(cases_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
        encoding="utf-8",
    )
    manifest = {
        "version": ROUTE_GOLD_VERSION,
        "count": len(rows),
        "sha256": sha256_file(target),
        "by_route": {route: sum(1 for r in rows if r["route"] == route) for route in ("audit", "manual", "need_docs")},
    }
    MANIFEST_PATH.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return manifest


def load_gold(path: Path | None = None) -> dict[str, dict[str, Any]]:
    target = path or GOLD_PATH
    rows = [json.loads(line) for line in target.read_text(encoding="utf-8").splitlines() if line.strip()]
    return {row["case_id"]: row for row in rows}


def load_manifest(path: Path | None = None) -> dict[str, Any]:
    return json.loads((path or MANIFEST_PATH).read_text(encoding="utf-8"))


def case_meta_for(case_id: str) -> CaseMeta:
    """给测试/评测用：按 case_id 复算 meta（与 gold 同一条路径）。"""
    from ..app import api

    ds, history = api.load_documents(case_id)
    verdict = evaluate(ds, history)
    return build_case_meta(ds, verdict.findings)


__all__ = [
    "CASES_PATH",
    "GOLD_PATH",
    "MANIFEST_PATH",
    "ROUTE_GOLD_VERSION",
    "build_gold",
    "case_meta_for",
    "load_gold",
    "load_manifest",
    "project_root",
    "sha256_file",
    "write_gold",
]
