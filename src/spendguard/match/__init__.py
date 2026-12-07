"""匹配与判定层：纯函数、Decimal、不调用模型。"""

from .anomaly import (
    ANOMALY_CODES,
    ANOMALY_SPECS,
    EXCEPTION_CODES,
    MATRIX_VERSION,
    AnomalyCode,
    AnomalySpec,
    blocking_codes,
    by_priority,
    spec,
)

__all__ = [
    "ANOMALY_CODES",
    "ANOMALY_SPECS",
    "EXCEPTION_CODES",
    "MATRIX_VERSION",
    "AnomalyCode",
    "AnomalySpec",
    "blocking_codes",
    "by_priority",
    "spec",
]
