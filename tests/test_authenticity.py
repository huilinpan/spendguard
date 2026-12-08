"""真实性套件测试：既要拦住，也不能污染一致性判定。"""

from __future__ import annotations

import hashlib
import json

import pytest

from spendguard.cases.authenticity import AUTH_CASES, BY_ID, CONSISTENCY_CODES, LOSS_TYPES
from spendguard.match.engine import evaluate

from pathlib import Path

DATA = Path(__file__).resolve().parents[1] / "data" / "eval" / "authenticity.jsonl"
MANIFEST = DATA.parent / "authenticity_manifest.json"


def test_case_count_and_types() -> None:
    assert len(AUTH_CASES) == 28
    assert len(LOSS_TYPES) == 7
    assert len({c.case_id for c in AUTH_CASES}) == 28


def test_dataset_sha_matches_manifest() -> None:
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    assert hashlib.sha256(DATA.read_bytes()).hexdigest() == manifest["sha256"]


@pytest.mark.parametrize("case", AUTH_CASES, ids=[c.case_id for c in AUTH_CASES])
def test_detected(case) -> None:
    actual = {f.code for f in evaluate(case.document_set, case.history).findings}
    assert case.code.value in actual, f"{case.case_id} 应命中 {case.code.value}，实际 {sorted(actual)}"


@pytest.mark.parametrize("case", AUTH_CASES, ids=[c.case_id for c in AUTH_CASES])
def test_no_consistency_pollution(case) -> None:
    """真实性用例必须"金额数量全对"，否则它就退化成普通一致性用例了。"""
    actual = {f.code for f in evaluate(case.document_set, case.history).findings}
    polluted = actual & {c.value for c in CONSISTENCY_CODES}
    assert not polluted, f"{case.case_id} 混入一致性异常：{sorted(polluted)}"


def test_each_loss_type_has_four_cases() -> None:
    from collections import Counter

    counts = Counter(c.loss_type for c in AUTH_CASES)
    assert set(counts.values()) == {4}
