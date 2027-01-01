"""多智能体协同复核与人工接管持久化契约（SG-41 · P2）。

硬约束：
1. 调查员（investigator）、独立复核员（reviewer）与解释员（explainer）各持最小权限工具集。
2. 受控补查最多一次（max_rechecks=1, recheck_count <= 1）。
3. 人工接管后进入不可覆盖状态，任何迟到智能体结果绝不可覆盖人工最终决定（overwritten=False）。
4. 离线基线对照如未证实净收益，默认保留确定性规则基线路径。
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import secrets
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

STRICT = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

CollabStatus = Literal["machine_completed", "escalated_manual", "human_taken_over"]
CollabRole = Literal["investigator", "reviewer", "explainer", "human"]


class CollabRoleTrace(BaseModel):
    model_config = STRICT

    role: CollabRole
    allowed_tools: tuple[str, ...]
    tools_invoked: tuple[str, ...] = ()
    denied_attempts: tuple[str, ...] = ()
    summary: str
    evidence_refs: tuple[str, ...] = ()


class LateResultAttempt(BaseModel):
    model_config = STRICT

    attempt_id: str = Field(default_factory=lambda: "LATE-" + secrets.token_hex(4))
    role: CollabRole
    proposed_disposition: str
    rejected: Literal[True] = True
    overwritten: Literal[False] = False
    reason: str


class CollabReviewRecord(BaseModel):
    model_config = STRICT

    review_id: str = Field(default_factory=lambda: "CRV-" + secrets.token_hex(6), min_length=1, max_length=64)
    company: str
    case_ref: str = Field(min_length=1, max_length=64)
    as_of: date
    version: int = Field(ge=1)
    status: CollabStatus
    request_digest: str | None = None
    rule_baseline_disposition: str
    machine_disposition: str
    final_disposition: str
    recheck_count: int = Field(ge=0, le=1, strict=True)
    max_rechecks: Literal[1] = 1
    human_taken_over: bool = False
    human_reviewer: str | None = None
    human_reference: str | None = None
    human_note: str = ""
    role_traces: tuple[CollabRoleTrace, ...] = ()
    late_attempts_blocked: tuple[LateResultAttempt, ...] = ()
    simulated_cost_cny: Decimal = Decimal("0.00")
    real_model_calls: Literal[0] = 0
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)

    @model_validator(mode="after")
    def _check_takeover(self) -> "CollabReviewRecord":
        if self.human_taken_over and (not self.human_reviewer or not self.human_reference):
            raise ValueError("人工接管记录必须包含复核人与审批凭据号")
        return self


__all__ = [
    "CollabReviewRecord",
    "CollabRole",
    "CollabRoleTrace",
    "CollabStatus",
    "LateResultAttempt",
]
