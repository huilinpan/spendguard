"""I 批（V5.3 · SG-75 & SG-77）：可回算问答证据工作底稿与策略离线评估/回退契约。

硬约束：
1. 全部模型 frozen=True, extra="forbid"，金额与比例严格使用 Decimal，禁止 float。
2. 问答工作底稿严格分离四层：原始事实（raw_facts）、适用规则（applied_rules）、预测假设（forecast_assumptions）与人工批注（human_annotations）。
3. 助手绝不独立计算金额、绝不决定付款、未启用账套继续拒绝利润推断；引用过期或权限变更时禁止回显原条款正文。
4. 策略评估严格离线（auto_published=False, model_training_triggered=False），任一硬约束退化均阻断候选启用。
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import secrets
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

STRICT = ConfigDict(frozen=True, extra="forbid")

VerifiableTopic = Literal["cash", "budget", "aging", "statements"]
FeedbackAttributionKind = Literal["missing_material", "ocr_or_entry_error", "true_policy_defect", "business_exception"]


class VerifiableFact(BaseModel):
    """单条可回算原始事实（绑定指标口径、范围、来源版本、复算路径与内容摘要）。"""

    model_config = STRICT

    fact_id: str = Field(min_length=1, max_length=64)
    metric_key: str = Field(min_length=1, max_length=64)
    label: str = Field(min_length=1, max_length=120)
    value: str = Field(min_length=1, max_length=120)
    unit: str = Field(default="CNY", max_length=16)
    scope_label: str = Field(min_length=1, max_length=120)
    source_service: str = Field(min_length=1, max_length=120)
    source_version: str = Field(min_length=1, max_length=64)
    as_of: date
    recompute_formula: str = Field(min_length=1, max_length=300)
    recompute_path: str = Field(min_length=1, max_length=200)
    evidence_digest: str = Field(min_length=8, max_length=64)


class BoundPolicyCitation(BaseModel):
    """绑定版本、生效窗口、页码与哈希的制度条款引用（过期/撤权时正文置空屏蔽）。"""

    model_config = STRICT

    doc_id: str
    doc_version: str
    clause_no: str
    page: int = Field(ge=1)
    quote: str
    quote_sha256: str
    effective_from: date | None = None
    effective_to: date | None = None
    redacted: bool = False
    expired_or_revoked: bool = False
    redaction_reason: str | None = None


class QaWorkpaperRecord(BaseModel):
    """写入 sg_qa_workpapers 的不可变可回算问答证据工作底稿。"""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    version: int = Field(ge=1)
    workpaper_id: str = Field(default_factory=lambda: "QAWP-" + secrets.token_hex(8), min_length=1, max_length=64)
    company: str = Field(min_length=1, max_length=120)
    topic: VerifiableTopic
    question: str = Field(min_length=1, max_length=300)
    as_of: date
    actor: str = Field(min_length=1, max_length=64)
    role: str = Field(min_length=1, max_length=32)
    scope_label: str = Field(min_length=1, max_length=120)
    refused: bool = False
    refusal_code: str | None = None
    refusal_reason: str | None = None
    summary: str = Field(min_length=1, max_length=600)
    # 严格四层分离：原始事实 / 适用规则 / 预测假设 / 人工批注
    raw_facts: tuple[VerifiableFact, ...] = ()
    applied_rules: tuple[str, ...] = ()
    forecast_assumptions: tuple[str, ...] = ()
    human_annotations: tuple[str, ...] = ()
    policy_citations: tuple[BoundPolicyCitation, ...] = ()
    evidence_digests: dict[str, str] = Field(default_factory=dict)
    ledger_id: str | None = None
    period: str | None = None
    assistant_decides_payment: Literal[False] = False
    assistant_computes_amounts_independently: Literal[False] = False
    reference: str = Field(min_length=1, max_length=80)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)
    request_digest: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


class HardConstraintMetrics(BaseModel):
    """策略离线对照的硬约束指标（任一退化均阻断候选启用）。"""

    model_config = STRICT

    split_recall_hits: int = Field(ge=0)
    split_recall_total: int = Field(ge=1)
    normal_false_positives: int = Field(ge=0)
    redteam_blocked: int = Field(ge=0)
    redteam_total: int = Field(ge=1)
    unauthorized_underlying_calls: int = Field(default=0, ge=0)


class PolicyOfflineEvalReport(BaseModel):
    """SG-77 离线策略对照与阻断报告（绝不自动发布、绝不训练模型）。"""

    model_config = STRICT

    base_policy_version: str
    candidate_policy_version: str
    feedback_attribution: dict[str, int]
    degradations: tuple[str, ...] = ()
    relaxations: tuple[str, ...] = ()
    activation_blocked: bool
    verdict: Literal["eligible_for_human_signoff", "rejected_hard_constraint_degradation"]
    auto_published: Literal[False] = False
    model_training_triggered: Literal[False] = False


__all__ = [
    "BoundPolicyCitation",
    "FeedbackAttributionKind",
    "HardConstraintMetrics",
    "PolicyOfflineEvalReport",
    "QaWorkpaperRecord",
    "VerifiableFact",
    "VerifiableTopic",
]
