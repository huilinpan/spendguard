"""Opt-in v4 D2 contract assessment. No dataset, scenario, or answer-key access."""
from __future__ import annotations

import re
from decimal import Decimal
from pydantic import BaseModel, Field, ValidationError

from .types import (STRICT, ClaimKind, ErrorCode, EvidenceId, FinishAction, GapKind,
                    InvestigationError, ObservationStatus, ToolName, parse_action)
from .verify import answer_for_gaps

PROMPT = (
    "本轮 finish 必填 sufficiency。分别核对用户问的是已约定的条款、实际履行还是未来可能性。"
    "逐项核对同一对象、范围、阶段、触发条件、时间单位、必要前提及例外。"
    "只有经回查的完整证据直接支持全部关键条件才选 sufficient 并给出有效主张。"
    "相似或局部匹配、对象或起算条件不同、资料遗漏、条件待定、证据互相冲突且无法确定优先级，"
    "均不能证明命题或其反面。选 insufficient，claims 留空，missing 反映实际缺口。"
    "资料完整但找不到所问依据用 not_found。可用 context_refs 数组附本段核验过的合同证据号，"
    "仅作背景，不作为主张。不要把未写明当作明确排除。"
    "contradicted 只用于同一适用范围内明确且不能同时成立的约定。"
    "本版仅支持可逐字核对的单一固定期限冲突，须同时提交唯一合同引用和 contrast 对象，"
    "其中 ref 是该引用号，asked 是问题中的期限原文，stated 是摘录中的期限原文，均只取数字和单位，"
    "same_scope 为 true 表示已确认适用对象、范围和触发条件一致。"
    "无法核实、截断、仅有检索候选、可能并存或单位不可直接比较时，保留不确定性。"
    "只提交结构化字段，不输出推理过程。"
)


class Contrast(BaseModel):
    model_config = STRICT
    ref: EvidenceId
    asked: str = Field(min_length=2, max_length=32)
    stated: str = Field(min_length=2, max_length=32)
    same_scope: bool = Field(strict=True)


class D2Finish(FinishAction):
    context_refs: tuple[EvidenceId, ...] = Field(default=(), max_length=3)
    contrast: Contrast | None = None


def parse_d2(payload):
    if isinstance(payload, BaseModel):
        payload = payload.model_dump(mode="json")
    if not isinstance(payload, dict) or payload.get("type") != "finish":
        return parse_action(payload)
    try:
        return D2Finish.model_validate(payload)
    except ValidationError:
        raise InvestigationError(ErrorCode.INVALID_OUTPUT, "判断字段结构不合法") from None


# Narrow grammar for explicit numeric durations. Never infer ordering or convert calendars.
_TERM = re.compile(r"(?<![\d.,])(\d{1,8}(?:\.\d{1,4})?)\s*个?\s*(工作日|自然日|日|天|周|月|年|小时|分钟)")
_CALENDAR = re.compile(r"\d{2,4}\s*年\s*\d{1,2}\s*月|\d{1,2}\s*月\s*\d{1,2}\s*日")


def terms(text):
    if _CALENDAR.search(text):
        return []
    return [(m.group(), Decimal(m[1]), m[2]) for m in _TERM.finditer(text)]


def excerpts(observations):
    """Only complete and verified excerpts exposed to this model in this segment."""
    result = {}
    for obs in observations:
        if (obs.tool != ToolName.FETCH_CLAUSE or obs.status != ObservationStatus.OK
                or obs.truncated or obs.gap):
            continue
        for fact in obs.facts:
            ref = fact.get("evidence")
            body = fact.get("clause_excerpt")
            if (not ref or fact.get("verified") is not True or fact.get("truncated")
                    or not isinstance(body, str) or not body.strip()):
                continue
            if any(e.id == ref and e.kind.value == "contract" for e in obs.evidence):
                result[ref] = body
    return result


def conflict_matches(proof, refs, question, bodies):
    if not proof or not proof.same_scope or refs != [proof.ref] or proof.ref not in bodies:
        return False
    asked, stated = terms(question), terms(bodies[proof.ref])
    if len(asked) != 1 or len(stated) != 1:
        return False
    a, b = asked[0], stated[0]
    return a[0] == proof.asked and b[0] == proof.stated and a[2] == b[2] and a[1] != b[1]


def check_finish(action, question, observations, bodies, enforce):
    """Return a stable diagnostic only. No model-supplied text in feedback or events."""
    status = action.sufficiency
    refs = [r for c in action.claims for r in c.refs]
    quotes = [r for c in action.claims if c.kind == ClaimKind.CONTRACT_QUOTE for r in c.refs]
    background = action.context_refs
    if background and (status != "insufficient" or len(set(background)) != len(background)
                       or any(r not in bodies or r in refs for r in background)):
        return "invalid_background"
    if action.contrast is not None and status != "contradicted":
        return "unexpected_contrast"
    if not enforce:
        return None
    if "sufficiency" not in action.model_fields_set:
        return "missing_decision"
    if len(set(refs)) != len(refs):
        return "duplicate_evidence"
    if any(r not in bodies for r in quotes):
        return "unverified_scope"
    gaps = {o.gap for o in observations if o.gap and o.gap != GapKind.NOT_FOUND}
    partial = any(o.tool == ToolName.SEARCH_CONTRACT and any(
        f.get("partial") or f.get("unread_pages") or f.get("empty_pages") for f in o.facts)
        for o in observations)
    if status == "insufficient":
        # Summary can bind an explicitly reported gap. Never infer a payment
        # question for an unrelated contract just because its ledger is absent.
        if GapKind.LEDGER_UNAVAILABLE in action.missing and any(
            o.tool == ToolName.INSPECT_REPORT and any(
                (f.get("ledger") or {}).get("available") is False for f in o.facts
            ) for o in observations
        ):
            gaps.add(GapKind.LEDGER_UNAVAILABLE)
        if any(c.kind != ClaimKind.COVERAGE_GAP for c in action.claims):
            return "affirmative_abstention"
        if gaps and action.missing and not gaps.issubset(action.missing):
            return "lost_gap"
        if any(g != GapKind.NOT_FOUND and g not in gaps for g in action.missing):
            return "invented_gap"
        if not gaps and not any(o.gap == GapKind.NOT_FOUND for o in observations) and not bodies:
            return "no_checked_basis"
        return None
    if not refs or action.missing or all(c.kind == ClaimKind.COVERAGE_GAP for c in action.claims):
        return "incomplete_claim"
    if quotes and (partial or gaps.intersection({GapKind.UNREADABLE, GapKind.CONTRACT_SOURCE})):
        return "incomplete_scope"
    if status == "contradicted":
        if refs != quotes or not conflict_matches(action.contrast, quotes, question, bodies):
            return "unbound_conflict"
    elif quotes:
        required = {v[1:] for v in terms(question)}
        present = {v[1:] for ref in quotes for v in terms(bodies[ref])}
        if not required.issubset(present):
            return "unsupported_duration"
    return None


def render_abstention(action, gaps, bodies):
    specific = tuple(g for g in gaps if g != GapKind.NOT_FOUND)
    answer = "现有证据无法确认所问条件。"
    if specific:
        answer += answer_for_gaps(specific)
    for ref in action.context_refs:
        line = f"\n背景摘录（{ref}，仅供参考）：" + bodies[ref].strip()
        if len(answer) + len(line) > 600:
            break
        answer += line
    return answer
