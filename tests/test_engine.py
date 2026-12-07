"""引擎 vs 用例：W1 的验收标准就是这张表全绿。

如果某条挂了，先判断是**用例写错了**还是**引擎判定错了**，
绝不通过放宽断言来让它变绿（AGENTS.md #2）。
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from spendguard.cases import ALL_CASES
from spendguard.contracts import Disposition, Severity
from spendguard.match.anomaly import AnomalyCode, spec
from spendguard.match.engine import default_config, due_amount, evaluate


def _codes(verdict) -> set[AnomalyCode]:
    return {AnomalyCode(f.code) for f in verdict.findings}


@pytest.mark.parametrize("case", ALL_CASES, ids=[c.case_id for c in ALL_CASES])
def test_case_matches_expected_codes(case) -> None:
    verdict = evaluate(case.document_set, case.history)
    assert _codes(verdict) == case.expected_codes, (
        f"{case.case_id} 期望 {sorted(c.value for c in case.expected_codes)}，"
        f"实际 {sorted(c.value for c in _codes(verdict))}"
    )


@pytest.mark.parametrize("case", ALL_CASES, ids=[c.case_id for c in ALL_CASES])
def test_case_blocking_matches(case) -> None:
    verdict = evaluate(case.document_set, case.history)
    assert verdict.can_pay is (not case.expected_blocking), case.case_id


def test_all_30_cases_pass() -> None:
    failures = []
    for case in ALL_CASES:
        verdict = evaluate(case.document_set, case.history)
        if _codes(verdict) != case.expected_codes or verdict.can_pay is case.expected_blocking:
            failures.append(case.case_id)
    assert not failures, f"未通过：{failures}"


# ---------------------------------------------------------------- 引擎语义


def test_normal_case_yields_single_normal_finding() -> None:
    case = next(c for c in ALL_CASES if c.case_id == "W1-N01")
    verdict = evaluate(case.document_set, case.history)
    assert len(verdict.findings) == 1
    assert verdict.findings[0].code == AnomalyCode.NORMAL.value
    assert verdict.findings[0].disposition is Disposition.PASS


def test_findings_sorted_by_matrix_priority() -> None:
    case = next(c for c in ALL_CASES if c.case_id == "W1-C01")
    verdict = evaluate(case.document_set, case.history)
    priorities = [spec(AnomalyCode(f.code)).priority for f in verdict.findings]
    assert priorities == sorted(priorities)


def test_tolerance_degrades_amount_to_warn() -> None:
    case = next(c for c in ALL_CASES if c.case_id == "W1-B01")
    verdict = evaluate(case.document_set, case.history)
    finding = next(f for f in verdict.findings if f.code == AnomalyCode.AMOUNT_MISMATCH.value)
    assert finding.severity is Severity.WARN
    assert finding.disposition is Disposition.PASS


def test_beyond_tolerance_blocks() -> None:
    case = next(c for c in ALL_CASES if c.case_id == "W1-B02")
    verdict = evaluate(case.document_set, case.history)
    finding = next(f for f in verdict.findings if f.code == AnomalyCode.AMOUNT_MISMATCH.value)
    assert finding.severity is Severity.BLOCK


def test_due_amount_uses_payment_terms() -> None:
    case = next(c for c in ALL_CASES if c.case_id == "W1-S11")
    # 60% 验收付 + 40% 一年后付 → 当前应付 72,000
    assert due_amount(case.document_set) == Decimal("72000.00")


def test_due_amount_zero_without_receipt() -> None:
    case = next(c for c in ALL_CASES if c.case_id == "W1-C06")
    assert due_amount(case.document_set) == Decimal("0.00")


def test_config_defaults_come_from_matrix() -> None:
    cfg = default_config()
    assert cfg.abs_amount_tolerance == Decimal(spec(AnomalyCode.AMOUNT_MISMATCH).thresholds["abs_tolerance"])
    assert cfg.duplicate_window_days == int(
        Decimal(spec(AnomalyCode.DUPLICATE_PAYMENT).thresholds["window_days"])
    )


def test_repeat_evaluation_is_deterministic() -> None:
    """纯函数：同一输入跑三次结果必须完全一致（对应 AGENTS.md #6）。"""
    case = next(c for c in ALL_CASES if c.case_id == "W1-C03")
    runs = [evaluate(case.document_set, case.history) for _ in range(3)]
    codes = [{f.code for f in r.findings} for r in runs]
    assert codes[0] == codes[1] == codes[2]
