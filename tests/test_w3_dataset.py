"""W3 冻结数据集 + 迁移测试（holdout）。

三层：
1. **数据集完整性**：条数、分布、sha256 与 manifest 对得上；
2. **自洽性**：引擎在冻结集上全部复现 ground truth（回归护栏）；
3. **迁移性**：换税率、换金额（都没参与过开发）后仍然只报该报的那一条。
"""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal

import pytest

from spendguard.cases.generator import build_cases, profile, summary
from spendguard.cases.inject import SINGLE_INJECTORS
from spendguard.cases.generator import _apply
from spendguard.contracts import DocumentSet, History
from spendguard.match.anomaly import EXCEPTION_CODES, AnomalyCode
from spendguard.match.engine import evaluate

DATA = __import__("pathlib").Path(__file__).resolve().parents[1] / "data" / "eval" / "w3_cases.jsonl"
MANIFEST = DATA.parent / "w3_manifest.json"


def _load() -> list[dict]:
    return [json.loads(line) for line in DATA.read_text(encoding="utf-8").splitlines() if line.strip()]


RECORDS = _load()
MANIFEST_DATA = json.loads(MANIFEST.read_text(encoding="utf-8"))


# ---------------------------------------------------------------- 数据集完整性


def test_dataset_has_150_cases() -> None:
    assert len(RECORDS) == 150


def test_dataset_sha256_matches_manifest() -> None:
    digest = hashlib.sha256(DATA.read_bytes()).hexdigest()
    assert digest == MANIFEST_DATA["sha256"], "数据集被改过，评测数字不可比"


def test_distribution_matches_manifest() -> None:
    from collections import Counter

    assert dict(Counter(r["group"] for r in RECORDS)) == MANIFEST_DATA["by_group"]
    assert dict(Counter(r["difficulty"] for r in RECORDS)) == MANIFEST_DATA["by_difficulty"]


def test_normals_are_45_and_anomalies_105() -> None:
    assert MANIFEST_DATA["by_group"] == {"normal": 45, "anomaly": 105}


def test_every_exception_code_covered() -> None:
    covered = {c for r in RECORDS for c in r["codes"]}
    assert set(EXCEPTION_CODES) <= covered


def test_generator_is_deterministic() -> None:
    a, b = build_cases(), build_cases()
    assert [c.case_id for c in a] == [c.case_id for c in b]
    assert [c.ds.model_dump(mode="json") for c in a] == [c.ds.model_dump(mode="json") for c in b]
    assert summary(a) == summary(b)


# ---------------------------------------------------------------- 自洽性回归


@pytest.mark.parametrize("rec", RECORDS, ids=[r["case_id"] for r in RECORDS])
def test_engine_reproduces_ground_truth(rec) -> None:
    ds = DocumentSet.model_validate(rec["document_set"])
    hist = History.model_validate(rec["history"])
    got = {f.code for f in evaluate(ds, hist).findings}
    got.discard("normal")
    assert got == set(rec["codes"]), rec["case_id"]


def test_normal_group_has_zero_false_positives() -> None:
    bad = []
    for rec in RECORDS:
        if rec["group"] != "normal":
            continue
        ds = DocumentSet.model_validate(rec["document_set"])
        hist = History.model_validate(rec["history"])
        found = {f.code for f in evaluate(ds, hist).findings} - {"normal"}
        if found:
            bad.append((rec["case_id"], sorted(found)))
    assert not bad, bad


# ---------------------------------------------------------------- 迁移（holdout）


@pytest.mark.parametrize("rate", ["0.03", "0.06", "0.09", "0.13"])
def test_holdout_tax_rates(rate: str) -> None:
    """税率从 3% 到 13% 都没参与开发，注入后仍应只报该报的那一条。"""
    bad = []
    for code in SINGLE_INJECTORS:
        ds, hist = profile("12000.00", "10", tax_rate=rate, case_id="HX")
        ds, hist = _apply(ds, hist, (code,))
        got = {f.code for f in evaluate(ds, hist).findings}
        if got != {code.value}:
            bad.append((code.value, sorted(got)))
    assert not bad, f"税率 {rate} 下异常：{bad}"


@pytest.mark.parametrize("unit,qty", [("1.01", "1"), ("3333.33", "3"), ("999.99", "7")])
def test_holdout_odd_amounts(unit: str, qty: str) -> None:
    """单价除不尽、数量为 1 等边界，注入后仍应只报一条。"""
    bad = []
    for code in SINGLE_INJECTORS:
        ds, hist = profile(unit, qty, case_id="HX")
        if code is AnomalyCode.SPLIT_PAYMENT and ds.contract.total_amount.amount < Decimal("4000"):
            # 合同总额都不到审批线，拆分无从谈起，属"不适用"而非"失败"
            continue
        ds, hist = _apply(ds, hist, (code,))
        got = {f.code for f in evaluate(ds, hist).findings}
        if got != {code.value}:
            bad.append((code.value, sorted(got)))
    assert not bad, f"{unit}x{qty} 下异常：{bad}"
