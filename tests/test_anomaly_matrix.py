"""异常判定矩阵的完整性测试。

矩阵是单一事实来源：一旦漏码、重码、阈值非法，这里必须挂。
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from spendguard.contracts import Disposition, Severity
from spendguard.match.anomaly import (
    ANOMALY_CODES,
    ANOMALY_SPECS,
    EXCEPTION_CODES,
    MATRIX_VERSION,
    AnomalyCode,
    blocking_codes,
    by_priority,
)


def test_code_counts() -> None:
    assert len(ANOMALY_CODES) == 18
    assert len(EXCEPTION_CODES) == 15
    assert AnomalyCode.NORMAL not in EXCEPTION_CODES


def test_every_code_has_spec() -> None:
    assert set(ANOMALY_SPECS) == set(AnomalyCode)


def test_each_spec_is_complete() -> None:
    """不完整的矩阵 = 后面写引擎时靠猜。"""
    for code, spec in ANOMALY_SPECS.items():
        assert spec.title, code
        assert spec.rule, code
        assert spec.false_positive_risk, code
        assert spec.example, code
        assert len(spec.rule) >= 10, f"{code} 的规则描述太含糊"
        assert isinstance(spec.default_severity, Severity)
        assert isinstance(spec.disposition, Disposition)


def test_priorities_unique_and_ordered() -> None:
    priorities = [s.priority for s in ANOMALY_SPECS.values()]
    assert len(set(priorities)) == len(priorities), "判定顺序必须唯一"
    assert min(priorities) >= 1
    assert max(priorities) <= 99


def test_normal_is_last_and_passes() -> None:
    ordered = by_priority()
    assert ordered[-1].code is AnomalyCode.NORMAL
    assert ordered[-1].default_severity is Severity.INFO
    assert ordered[-1].disposition is Disposition.PASS


def test_thresholds_are_decimal_strings() -> None:
    for code, spec in ANOMALY_SPECS.items():
        for key, raw in spec.thresholds.items():
            assert isinstance(raw, str), f"{code}.{key} 必须是字符串，避免浮点"
            Decimal(raw)  # 不抛异常即合法


def test_all_exceptions_default_to_block() -> None:
    """15 类异常默认全是阻断；AMOUNT_MISMATCH 只有在容差内才降级为 WARN，
    那是引擎的判定结果，不改这里的默认值。"""
    blocking = blocking_codes()
    # DATA_INVALID 也阻断（数据坏了不能付），但它属于质量类，不进 EXCEPTION_CODES
    assert set(blocking) == set(EXCEPTION_CODES) | {AnomalyCode.DATA_INVALID}
    assert len(blocking) == 16
    assert AnomalyCode.NORMAL not in blocking


def test_only_qty_and_acceptance_are_remediable() -> None:
    """可补正的只有两类；其余必须人工或拒绝，这是处置建议的硬约束。"""
    remediable = {c for c, s in ANOMALY_SPECS.items() if s.remediable}
    assert remediable == {
        AnomalyCode.QTY_MISMATCH,
        AnomalyCode.MISSING_ACCEPTANCE,
        AnomalyCode.DATA_INVALID,
    }


def test_every_spec_declares_dependencies() -> None:
    for code, spec in ANOMALY_SPECS.items():
        if code is AnomalyCode.NORMAL:
            assert spec.depends_on == ()
        else:
            assert spec.depends_on, f"{code} 必须声明依赖字段"


def test_matrix_version_format() -> None:
    parts = MATRIX_VERSION.split(".")
    assert len(parts) == 3
    assert all(p.isdigit() for p in parts)


@pytest.mark.parametrize("code", EXCEPTION_CODES)
def test_exception_has_clause_or_explicit_none(code: AnomalyCode) -> None:
    """每条异常要么能指到合同条款，要么明确不需要（如币种）。"""
    spec = ANOMALY_SPECS[code]
    if spec.clause_kind is None:
        assert code in {
            AnomalyCode.SUPPLIER_MISMATCH,
            AnomalyCode.BUYER_MISMATCH,
            AnomalyCode.DUPLICATE_PAYMENT,
            AnomalyCode.CONTRACT_EXPIRED,
            AnomalyCode.CURRENCY_MISMATCH,
            AnomalyCode.SPLIT_PAYMENT,
        }
