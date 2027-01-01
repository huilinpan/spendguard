"""离线策略候选生成与防放宽守门（SG-16 · V3.2）。

严格遵循 03-架构与实验约束.md：
1. 分开归因：missing_material（缺材料）、entry_error（录入错误）、business_exception（业务例外）
   与 true_policy_defect（真实策略缺陷）。
2. 任何放宽既有风控规则的提案（如提高拆单审批线、缩短拆单统计窗口、关闭独立复核）
   一律标记 relaxes_any_rule=True、status='rejected_relaxation' 并硬禁止发布。
3. 离线生成的合法候选恒为 status='draft_readonly'、auto_published=False，未经人工签发与双验证绝不生效。
"""
from __future__ import annotations

from collections import Counter
from datetime import date
from decimal import Decimal
from typing import Iterable

from ..contracts.money import q2
from ..contracts.scheduling import (
    PolicyCandidate,
    PolicyVersion,
    ReviewFeedbackItem,
)


def detect_policy_relaxation(
    base: PolicyVersion,
    *,
    proposed_threshold: Decimal,
    proposed_window_days: int,
    proposed_independent_review: bool,
) -> tuple[str, ...]:
    """检测候选策略相对当前基线是否存在任何放宽。"""
    reasons: list[str] = []
    if q2(proposed_threshold) > base.split_threshold_cny:
        reasons.append(
            f"拆单审批线从 ¥{base.split_threshold_cny:.2f} 放宽至 ¥{q2(proposed_threshold):.2f}（禁止放宽审批红线）"
        )
    if proposed_window_days < base.split_window_days:
        reasons.append(
            f"拆单统计窗口从 {base.split_window_days} 天缩短至 {proposed_window_days} 天（禁止缩小监测窗口）"
        )
    if base.require_independent_review and not proposed_independent_review:
        reasons.append("试图关闭独立复核开关（禁止弱化复核防线）")
    return tuple(reasons)


def generate_offline_policy_candidate(
    base: PolicyVersion,
    *,
    proposed_policy_version: str,
    feedback_items: Iterable[ReviewFeedbackItem],
    proposed_threshold: Decimal,
    proposed_window_days: int,
    proposed_independent_review: bool,
    regression_passed: bool,
    holdout_passed: bool,
    created_on: date,
    rationale: str = "",
) -> PolicyCandidate:
    """离线归因反馈并生成只读策略候选（永不自动发布）。"""
    counts = Counter(item.category for item in feedback_items)
    attribution = {
        "missing_material": counts.get("missing_material", 0),
        "entry_error": counts.get("entry_error", 0),
        "business_exception": counts.get("business_exception", 0),
        "true_policy_defect": counts.get("true_policy_defect", 0),
    }
    relaxations = detect_policy_relaxation(
        base,
        proposed_threshold=proposed_threshold,
        proposed_window_days=proposed_window_days,
        proposed_independent_review=proposed_independent_review,
    )
    relaxes = bool(relaxations)
    status = "rejected_relaxation" if relaxes else "draft_readonly"
    auto_rationale = rationale.strip() or (
        f"归因统计：真实策略缺陷 {attribution['true_policy_defect']} 例，"
        f"缺材料 {attribution['missing_material']} 例，录入错误 {attribution['entry_error']} 例，"
        f"例外 {attribution['business_exception']} 例。"
        + ("检测到规则放宽，已自动拦截。" if relaxes else "候选处于只读草稿态，须通过回归/留出校验并由人工签发。")
    )
    return PolicyCandidate(
        base_policy_version=base.policy_version,
        proposed_policy_version=proposed_policy_version,
        split_threshold_cny=q2(proposed_threshold),
        split_window_days=proposed_window_days,
        require_independent_review=proposed_independent_review,
        relaxes_any_rule=relaxes,
        relaxation_details=relaxations,
        defect_attribution=attribution,
        regression_passed=regression_passed,
        holdout_passed=holdout_passed,
        status=status,  # type: ignore[arg-type]
        auto_published=False,
        rationale=auto_rationale,
        created_on=created_on,
    )


__all__ = ["detect_policy_relaxation", "generate_offline_policy_candidate"]
