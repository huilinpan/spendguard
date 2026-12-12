"""审核台 API 层：纯函数，不依赖任何 Web 框架。

这样做的原因很实际：**当前环境没有 uvicorn**（pip 被沙箱拦），
所以 HTTP 用 stdlib 起；业务函数抽出来，将来换 FastAPI 只需加一层路由。

函数约定：
    list_cases() -> list[dict]
    get_case(case_id) -> dict          # 含 verdict / findings / evidence / audit / report
    run_narrative(case_id) -> dict     # 可选：走模型措辞层
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..agent import narrate, run_case
from ..contracts import DocumentSet, History
from ..match.anomaly import AnomalyCode, spec
from ..match.engine import evaluate

def _project_root() -> Path:
    """向上找 `data/eval/w3_cases.jsonl`，兼容本地与云平台两种布局。"""
    here = Path(__file__).resolve()
    for base in here.parents:
        if (base / "data" / "eval" / "w3_cases.jsonl").exists():
            return base
    return here.parents[3]


ROOT = _project_root()
CASES = ROOT / "data" / "eval" / "w3_cases.jsonl"


def _load() -> list[dict[str, Any]]:
    return [json.loads(line) for line in CASES.read_text(encoding="utf-8").splitlines() if line.strip()]


_CACHE: list[dict[str, Any]] | None = None


def list_cases() -> list[dict[str, Any]]:
    """列表页只给摘要，不跑引擎（150 条也要快）。"""
    global _CACHE
    if _CACHE is None:
        out = []
        for rec in _load():
            ds = DocumentSet.model_validate(rec["document_set"])
            expected = set(rec["codes"])
            out.append(
                {
                    "case_id": rec["case_id"],
                    "group": rec["group"],
                    "difficulty": rec["difficulty"],
                    "label": rec["label"],
                    "expected": sorted(expected) or ["normal"],
                    "blocking": rec["expected_blocking"],
                    "amount": str(ds.contract.total_amount.amount),
                }
            )
        _CACHE = out
    return _CACHE


HARD_CASES = ROOT / "data" / "eval" / "hard_cases.jsonl"


def _load_hard() -> list[dict[str, Any]]:
    if not HARD_CASES.exists():
        return []
    return [json.loads(line) for line in HARD_CASES.read_text(encoding="utf-8").splitlines() if line.strip()]


def _record(case_id: str) -> dict[str, Any]:
    for rec in _load():
        if rec["case_id"] == case_id:
            return rec
    # 难取证数据集（HC-*）单独存放，避免改动已冻结的 W3
    for rec in _load_hard():
        if rec["case_id"] == case_id:
            return rec
    raise KeyError(case_id)


def get_case(case_id: str) -> dict[str, Any]:
    rec = _record(case_id)
    ds = DocumentSet.model_validate(rec["document_set"])
    hist = History.model_validate(rec["history"])
    result = run_case(ds, hist)
    verdict = evaluate(ds, hist)

    actual = sorted({f.code for f in result.findings})
    expected = sorted(set(rec["codes"])) or ["normal"]
    return {
        "case_id": rec["case_id"],
        "group": rec["group"],
        "difficulty": rec["difficulty"],
        "label": rec["label"],
        "expected": expected,
        "actual": actual,
        "match": actual == expected,
        "can_pay": result.can_pay,
        "disposition": result.disposition.value,
        "amount": str(ds.contract.total_amount.amount),
        "as_of": str(ds.as_of),
        "steps": list(result.steps),
        "findings": [
            {
                "code": f.code,
                "severity": f.severity.value,
                "disposition": f.disposition.value,
                "field": f.field_path,
                "expected": f.expected,
                "actual": f.actual,
                "clause_no": f.clause_no,
                "priority": spec(AnomalyCode(f.code)).priority,
                "message": f.message,
            }
            for f in result.findings
        ],
        "evidence": [
            {"ref": e.ref, "kind": e.kind, "page": e.page, "text": e.text} for e in result.evidence
        ],
        "audit": list(result.audit),
        "report": result.report,
        "engine_findings": len(verdict.findings),
    }


def load_documents(case_id: str) -> tuple[DocumentSet, History]:
    """按 case_id 取出契约化的单据与历史账本。

    供 MCP 层等外部消费者使用（工具需要读合同条款原文，而 list/get_case 只给判定结果）。
    """
    rec = _record(case_id)
    return DocumentSet.model_validate(rec["document_set"]), History.model_validate(rec["history"])

def run_narrative(case_id: str) -> dict[str, Any]:
    rec = _record(case_id)
    ds = DocumentSet.model_validate(rec["document_set"])
    hist = History.model_validate(rec["history"])
    result = run_case(ds, hist)
    n = narrate(result)
    return {"text": n.text, "status": n.status, "reason": n.reason, "model": n.model, "tokens": n.tokens}


def stats() -> dict[str, Any]:
    cases = list_cases()
    by_group: dict[str, int] = {}
    for c in cases:
        by_group[c["group"]] = by_group.get(c["group"], 0) + 1
    return {"total": len(cases), "by_group": by_group}
