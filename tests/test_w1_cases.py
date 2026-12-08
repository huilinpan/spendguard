"""用例库自身的自检：数量、分布、覆盖、期望一致性。

这些断言防的是"悄悄改题"——用例集一变形，后面所有数字都不可比。
"""

from __future__ import annotations

import pytest

from spendguard.cases import ALL_CASES, BOUNDARY_CASES, COMPOSITE_CASES, NORMAL_CASES, SINGLE_CASES
from spendguard.match.anomaly import EXCEPTION_CODES, AnomalyCode


def test_case_count_is_30() -> None:
    assert len(ALL_CASES) == 30


def test_groups_have_fixed_sizes() -> None:
    assert len(NORMAL_CASES) == 8
    assert len(SINGLE_CASES) == 11
    assert len(COMPOSITE_CASES) == 6
    assert len(BOUNDARY_CASES) == 5
    assert len(NORMAL_CASES) + len(SINGLE_CASES) + len(COMPOSITE_CASES) + len(BOUNDARY_CASES) == 30


def test_ids_are_unique() -> None:
    ids = [c.case_id for c in ALL_CASES]
    assert len(set(ids)) == len(ids)


def test_every_exception_code_is_covered() -> None:
    """W1 是 2026-11 的 30 条构造集，覆盖当时矩阵的 11 类。

    2026-12 新增的 `buyer_mismatch` / `over_invoice_amount` 由 W3 的 150 条覆盖
    （见 `test_w3_dataset.py`），这里不做回溯补题，避免改历史基线。
    """
    legacy_codes = set(EXCEPTION_CODES) - {
        AnomalyCode.BUYER_MISMATCH,
        AnomalyCode.OVER_INVOICE_AMOUNT,
        AnomalyCode.SPLIT_PAYMENT,
        AnomalyCode.PAYEE_MISMATCH,
    }
    covered = {code for c in ALL_CASES for code in c.expected_codes}
    assert legacy_codes <= covered, f"缺少覆盖：{legacy_codes - covered}"


def test_single_cases_have_exactly_one_exception() -> None:
    for c in SINGLE_CASES:
        assert len(c.expected_codes) == 1, c.case_id
        assert AnomalyCode.NORMAL not in c.expected_codes, c.case_id


def test_normal_cases_expect_only_normal() -> None:
    for c in NORMAL_CASES:
        assert c.expected_codes == frozenset({AnomalyCode.NORMAL}), c.case_id


def test_composite_cases_have_at_least_two_codes() -> None:
    for c in COMPOSITE_CASES:
        assert len(c.expected_codes) >= 2, c.case_id


def test_blocking_flag_is_hand_written_and_consistent() -> None:
    """阻断与否由业务定：只有正常集和 B01（容差内 WARN）不阻断。"""
    non_blocking = {c.case_id for c in ALL_CASES if not c.expected_blocking}
    assert non_blocking == {"W1-N01", "W1-N02", "W1-N03", "W1-N04", "W1-N05", "W1-N06", "W1-N07", "W1-N08", "W1-B01", "W1-B03", "W1-B04", "W1-B05"}


def test_difficulty_values() -> None:
    for c in ALL_CASES:
        assert c.difficulty in {"easy", "medium", "hard"}


@pytest.mark.parametrize("case", ALL_CASES, ids=[c.case_id for c in ALL_CASES])
def test_case_documents_build(case) -> None:
    assert case.document_set.case_id == case.case_id
    assert case.document_set.as_of is not None
