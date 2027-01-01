"""财务主管问答与可编辑经营分析草稿契约（SG-38 · P2）。

硬约束：
1. 全部模型 frozen=True, extra="forbid"；全部金额必须来自授权指标/驾驶舱/月结服务，逐项可回查。
2. 无法核验的结论（如无总账推算利润、保证未来营收、执行自动付款等）明确拒绝，不得编造。
3. 生成的简报草稿恒为 draft_editable、auto_sent=False、real_model_calls=0。
"""
from __future__ import annotations

from datetime import date
import secrets
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

STRICT = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

ExecutiveTopic = Literal[
    "cash_gap",
    "budget_variance",
    "receivable_anomaly",
    "policy_guidance",
    "overview",
    "refused",
]


class VerifiedMetricCitation(BaseModel):
    model_config = STRICT

    metric_key: str = Field(min_length=1, max_length=80)
    label: str = Field(min_length=1, max_length=120)
    value: str = Field(min_length=1, max_length=80)
    currency: str = Field(default="CNY", min_length=1, max_length=16)
    source_service: str = Field(min_length=1, max_length=80)
    as_of: date
    recomputable_ref: str = Field(min_length=1, max_length=200)
    verified: Literal[True] = True


class ExecutiveQaResponse(BaseModel):
    model_config = STRICT

    company: str
    as_of: date
    role: str
    question: str
    topic: ExecutiveTopic
    refused: bool
    refusal_reason: str = ""
    answer_summary: str
    findings: tuple[str, ...] = ()
    metric_citations: tuple[VerifiedMetricCitation, ...] = ()
    policy_citations: tuple[dict[str, Any], ...] = ()
    unverifiable_claims_blocked: tuple[str, ...] = ()
    real_model_calls: Literal[0] = 0


class BriefingSection(BaseModel):
    model_config = STRICT

    section_id: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=120)
    summary: str = Field(min_length=1, max_length=1000)
    bullets: tuple[str, ...] = ()
    metric_citations: tuple[VerifiedMetricCitation, ...] = ()
    editable: Literal[True] = True


class ExecutiveBriefingDraft(BaseModel):
    model_config = STRICT

    draft_id: str = Field(default_factory=lambda: "BRF-" + secrets.token_hex(6), min_length=1, max_length=64)
    company: str
    period: str = Field(pattern=r"^\d{4}-\d{2}$")
    as_of: date
    version: int = Field(ge=1)
    status: Literal["draft_editable"] = "draft_editable"
    auto_sent: Literal[False] = False
    author: str = Field(min_length=1, max_length=64)
    reference: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=160)
    sections: tuple[BriefingSection, ...] = Field(min_length=1)
    uncomputable_notices: tuple[str, ...] = ()
    policy_citations: tuple[dict[str, Any], ...] = ()
    editor_note: str = Field(default="", max_length=1000)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)
    real_model_calls: Literal[0] = 0


__all__ = [
    "BriefingSection",
    "ExecutiveBriefingDraft",
    "ExecutiveQaResponse",
    "ExecutiveTopic",
    "VerifiedMetricCitation",
]
