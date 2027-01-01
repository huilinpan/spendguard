"""受限付款排程模拟与离线策略优化契约（SG-16 · V3.2）。

硬约束：
1. 金额、费率与成本严格使用 Decimal / Money。
2. 工资（payroll）与税款（tax）恒为锁定约束（negotiable=False），不可被排程器推迟。
3. 排程模拟器只读测算（simulation_only=True, requires_human_confirmation=True），绝不改写账本或发起付款。
4. 策略候选离线生成后恒为只读草稿（auto_published=False），禁止自动发布，禁止模型或接口放宽已有风控规则，
   人工签发时必须通过回归与独立留出验证并完整保留旧版本。
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import secrets
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .money import Money, q2

STRICT = ConfigDict(frozen=True, extra="forbid")

ObligationCategory = Literal["payroll", "tax", "rent", "supplier", "debt"]
FeedbackCategory = Literal["missing_material", "entry_error", "business_exception", "true_policy_defect"]
CandidatePolicyStatus = Literal["draft_readonly", "rejected_relaxation", "published", "rejected_human"]
D0 = Decimal("0.00")


class SchedulableObligation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    obligation_id: str = Field(min_length=1, max_length=64)
    label: str = Field(min_length=1, max_length=120)
    counterparty: str = Field(min_length=1, max_length=200)
    category: ObligationCategory
    amount: Money
    original_due_on: date
    negotiable: bool = False
    latest_allowed_on: date | None = None
    daily_late_fee_rate: Decimal = Decimal("0.0000")
    forfeited_discount: Money | None = None

    @model_validator(mode="after")
    def _check_constraints(self) -> "SchedulableObligation":
        if self.amount.amount <= D0:
            raise ValueError("付款金额须为正数")
        if self.category in {"payroll", "tax"} and self.negotiable:
            raise ValueError(f"{self.category} 属于刚性锁定支出，禁止设为可协商延期")
        if self.daily_late_fee_rate < Decimal("0") or not self.daily_late_fee_rate.is_finite():
            raise ValueError("日滞纳费率不能为负")
        if self.negotiable:
            if self.latest_allowed_on is None or self.latest_allowed_on < self.original_due_on:
                raise ValueError("可协商付款必须提供不早于原到期日的 latest_allowed_on 窗口上限")
        return self


class ExpectedInflow(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    inflow_id: str = Field(min_length=1, max_length=64)
    label: str = Field(min_length=1, max_length=120)
    amount: Money
    expected_on: date
    certainty: Literal["confirmed", "uncertain"] = "uncertain"


class ScheduleMove(BaseModel):
    model_config = STRICT

    obligation_id: str
    label: str
    category: ObligationCategory
    amount: Money
    original_due_on: date
    scheduled_on: date
    shifted_days: int = Field(ge=0)
    estimated_cost: Money
    locked: bool
    reason: str


class ScheduleSimulationResult(BaseModel):
    model_config = STRICT

    as_of: date
    horizon_end: date
    opening_balance: Decimal
    min_cash_buffer: Decimal
    feasible: bool
    locked_constraints: tuple[str, ...] = ()
    infeasibility_reasons: tuple[str, ...] = ()
    baseline_min_balance: Decimal
    simulated_min_balance: Decimal
    total_schedule_cost: Money
    uncertainty_warnings: tuple[str, ...] = ()
    moves: tuple[ScheduleMove, ...] = ()
    daily_balances: dict[str, str] = Field(default_factory=dict)
    simulation_only: Literal[True] = True
    requires_human_confirmation: Literal[True] = True

    @field_validator("opening_balance", "min_cash_buffer", "baseline_min_balance", "simulated_min_balance")
    @classmethod
    def _q_dec(cls, v: Decimal) -> Decimal:
        return q2(v)


class ReviewFeedbackItem(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    case_id: str = Field(min_length=1, max_length=64)
    category: FeedbackCategory
    current_rule: str = Field(min_length=1, max_length=64)
    summary: str = Field(min_length=1, max_length=300)


class PolicyVersion(BaseModel):
    """企业风控策略不可变版本（发布新版本时旧版本永久保留）。"""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    policy_version: str = Field(min_length=1, max_length=64)
    split_threshold_cny: Decimal = Field(gt=D0)
    split_window_days: int = Field(ge=1, le=365)
    require_independent_review: bool = False
    signed_off_by: str = Field(min_length=1, max_length=64)
    reference: str = Field(min_length=1, max_length=64)
    signed_on: date
    note: str = Field(default="", max_length=300)

    @field_validator("split_threshold_cny")
    @classmethod
    def _q_thr(cls, v: Decimal) -> Decimal:
        return q2(v)


class PolicyCandidate(BaseModel):
    """离线生成的只读策略候选：未经人工签发绝不发布，放宽规则一律拦截。"""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    candidate_id: str = Field(default_factory=lambda: "PC-" + secrets.token_hex(6), min_length=1, max_length=64)
    base_policy_version: str = Field(min_length=1, max_length=64)
    proposed_policy_version: str = Field(min_length=1, max_length=64)
    split_threshold_cny: Decimal = Field(gt=D0)
    split_window_days: int = Field(ge=1, le=365)
    require_independent_review: bool
    relaxes_any_rule: bool
    relaxation_details: tuple[str, ...] = ()
    defect_attribution: dict[str, int] = Field(default_factory=dict)
    regression_passed: bool
    holdout_passed: bool
    evidence_id: str | None = None
    evaluation_blocked: bool = True
    sample_sha256: str | None = None
    feedback_sha256: str | None = None
    status: CandidatePolicyStatus = "draft_readonly"
    auto_published: Literal[False] = False
    rationale: str = Field(min_length=1, max_length=500)
    created_on: date
    signed_off_by: str | None = Field(default=None, max_length=64)
    signoff_reference: str | None = Field(default=None, max_length=64)
    signed_on: date | None = None

    @field_validator("split_threshold_cny")
    @classmethod
    def _q_thr(cls, v: Decimal) -> Decimal:
        return q2(v)

    @model_validator(mode="after")
    def _check_no_relaxed_publish(self) -> "PolicyCandidate":
        if self.relaxes_any_rule and self.status == "published":
            raise ValueError("禁止发布放宽风控规则的策略候选")
        return self


class PolicyBook(BaseModel):
    model_config = STRICT

    version: int = Field(ge=0)
    policies: tuple[PolicyVersion, ...] = ()
    candidates: tuple[PolicyCandidate, ...] = ()

    def active_policy(self) -> PolicyVersion:
        if self.policies:
            return self.policies[-1]
        return PolicyVersion(
            policy_version="POL-v1.0",
            split_threshold_cny=Decimal("2000.00"),
            split_window_days=30,
            require_independent_review=False,
            signed_off_by="SYSTEM-DEFAULT",
            reference="DEFAULT-BASELINE",
            signed_on=date(2026, 1, 1),
            note="默认初始风控策略基线",
        )

    def latest_candidates(self) -> dict[str, PolicyCandidate]:
        return {c.candidate_id: c for c in self.candidates}

    def used_references(self) -> set[str]:
        refs = {p.reference for p in self.policies}
        refs |= {c.signoff_reference for c in self.candidates if c.signoff_reference}
        return refs


__all__ = [
    "CandidatePolicyStatus",
    "ExpectedInflow",
    "FeedbackCategory",
    "ObligationCategory",
    "PolicyBook",
    "PolicyCandidate",
    "PolicyVersion",
    "ReviewFeedbackItem",
    "SchedulableObligation",
    "ScheduleMove",
    "ScheduleSimulationResult",
]
