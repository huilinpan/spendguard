"""调查层（investigation）：在归档报告之后启动的只读调查。

第一版（A01–A03）只包含：类型契约、合成开发样本、进程内 MCP 只读工具、
带预算的单步决策循环。不接网页、不落库、不调用真实模型。
"""

from __future__ import annotations

from .types import (
    Action,
    CallAction,
    Claim,
    ClaimKind,
    DocKind,
    ErrorCode,
    Evidence,
    EvidenceKind,
    FinishAction,
    GapKind,
    InvestigationError,
    LedgerRecord,
    MoneyView,
    NeedInputAction,
    Observation,
    ObservationStatus,
    PendingEffect,
    RunEvent,
    RunState,
    RunStatus,
    Scope,
    StopReason,
    ToolName,
    Transition,
    parse_action,
)

__all__ = [
    "Action",
    "CallAction",
    "Claim",
    "ClaimKind",
    "DocKind",
    "ErrorCode",
    "Evidence",
    "EvidenceKind",
    "FinishAction",
    "GapKind",
    "InvestigationError",
    "LedgerRecord",
    "MoneyView",
    "NeedInputAction",
    "Observation",
    "ObservationStatus",
    "PendingEffect",
    "RunEvent",
    "RunState",
    "RunStatus",
    "Scope",
    "StopReason",
    "ToolName",
    "Transition",
    "parse_action",
]
