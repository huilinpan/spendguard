"""A03 校验器：只接受有证据支持的主张，展示文案由服务端生成。

三条规则（docs/agent-upgrade/01 第 5–6 条）：
1. 引用必须属于**本次调查**已产生的证据号（跨轮 e9 一律拒绝）；
2. 主张类型必须与证据类型匹配（付款状态必须有账本证据，缺口必须有缺口证据……）；
3. 金额、编号、引文只从证据对象取值——模型输出里没有数值可编。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable, Mapping, Sequence

from .types import Claim, ClaimKind, Evidence, EvidenceKind, GapKind

# 主张类型 → 可接受的证据类型（至少命中一种）
KIND_EVIDENCE: dict[ClaimKind, frozenset[EvidenceKind]] = {
    ClaimKind.FINDING: frozenset({EvidenceKind.FINDING}),
    ClaimKind.PAYMENT_STATUS: frozenset({EvidenceKind.PAYMENT}),
    ClaimKind.BALANCE: frozenset({EvidenceKind.QUOTA}),
    ClaimKind.CONTRACT_QUOTE: frozenset({EvidenceKind.CONTRACT}),
    ClaimKind.COVERAGE_GAP: frozenset({EvidenceKind.GAP}),
}

_MAX_ANSWER = 600


@dataclass(frozen=True)
class VerifiedClaim:
    kind: ClaimKind
    refs: tuple[str, ...]
    evidence: tuple[Evidence, ...]
    # 仅 v3：展示去重后的同一主张文案；引用/证据对象/审计顺序均保持原样。
    display_override: str | None = None

    def display(self) -> str:
        if self.display_override is not None:
            return self.display_override
        return "；".join(item.display_value for item in self.evidence)


@dataclass(frozen=True)
class VerifyResult:
    ok: bool
    claims: tuple[VerifiedClaim, ...] = ()
    gaps: tuple[GapKind, ...] = ()
    answer: str = ""
    abstain: bool = False
    reason: str = ""
    rejected: tuple[str, ...] = field(default_factory=tuple)


def _index(evidence: Iterable[Evidence]) -> dict[str, Evidence]:
    return {item.id: item for item in evidence}


_PAYMENT_LOCATOR = re.compile(r"^ledger/v(\d+)/([^/]+)(?:/status)?$")


def _display_dedupe_identity(item: Evidence) -> tuple[str, ...] | None:
    """可去重的“同一事实”身份。

    - GAP：同材料/范围/缺口（原 R2 规则）。
    - PAYMENT：同 ledger 版本、同别名、同 scope 且同展示事实。lookup 的
      ``ledger/v2/p1`` 与 trace 的 ``ledger/v2/p1/status`` 是同一付款 p1；
      p1 与 p2 即使金额相同也绝不合并。这里从不按金额文本去重。
    """
    if item.kind is EvidenceKind.GAP:
        return ("gap", item.scope_key, item.locator, item.digest, item.display_value)
    if item.kind is EvidenceKind.PAYMENT:
        match = _PAYMENT_LOCATOR.fullmatch(item.locator)
        if match is None:
            return None
        return ("payment", item.scope_key, match.group(1), match.group(2), item.display_value)
    return None


def verify_finish(
    *,
    claims: Sequence[Claim] | tuple[Claim, ...],
    missing: tuple[GapKind, ...],
    evidence: Mapping[str, Evidence] | Iterable[Evidence],
    dedupe_displays: bool = False,
    explain_gaps: bool = False,
) -> VerifyResult:
    index = dict(evidence) if isinstance(evidence, Mapping) else _index(evidence)

    if len(claims) > 5:
        return VerifyResult(ok=False, reason="主张数量超过上限")

    rejected: list[str] = []
    verified: list[VerifiedClaim] = []

    for claim in claims:
        items: list[Evidence] = []
        allowed = KIND_EVIDENCE[claim.kind]
        for ref in claim.refs:
            item = index.get(ref)
            if item is None:
                rejected.append(f"{ref} 不属于本次调查证据")
                break
            if item.kind not in allowed:
                rejected.append(f"{ref} 的用途（{item.kind.value}）不支持 {claim.kind.value} 主张")
                break
            items.append(item)
        else:
            display_override = None
            if dedupe_displays:
                parts: list[str] = []
                seen_fact_ids: set[tuple[str, ...]] = set()
                for item in items:
                    fact_identity = _display_dedupe_identity(item)
                    if fact_identity is not None:
                        if fact_identity in seen_fact_ids:
                            continue
                        seen_fact_ids.add(fact_identity)
                    # 不同付款身份/其他非缺口证据按记录引用逐条展示，即使文案/金额相同。
                    parts.append(item.display_value)
                display_override = "；".join(parts)
            verified.append(VerifiedClaim(
                kind=claim.kind, refs=claim.refs, evidence=tuple(items),
                display_override=display_override,
            ))

    if rejected:
        return VerifyResult(ok=False, reason="；".join(rejected), rejected=tuple(rejected))

    if not verified:
        answer = "无法给出有依据的结论。" if not missing else "缺少必要材料，暂不能给出有依据的结论。"
        gaps = tuple(dict.fromkeys(missing))
        if explain_gaps and gaps:
            answer = answer_for_gaps(gaps)
        return VerifyResult(ok=True, abstain=True, gaps=gaps, answer=answer)

    refs = sorted({ref for claim in verified for ref in claim.refs})
    if dedupe_displays:
        kept_lines: list[str] = []
        # P0-01 C2：按单个事实维护全局已展示集合。主张A={p1,p2}、主张B={p1/status}
        # 时仅 p1 第一次展示，p2 仍展示；全部 refs/claims/evidence 审计对象保留。
        # 只对 _display_dedupe_identity 可证同事实的 GAP/PAYMENT 生效；绝不按金额文本。
        seen_fact_identities: set[tuple[str, ...]] = set()
        for claim in verified:
            parts: list[str] = []
            for item in claim.evidence:
                identity = _display_dedupe_identity(item)
                if identity is not None:
                    if identity in seen_fact_identities:
                        continue
                    seen_fact_identities.add(identity)
                parts.append(item.display_value)
            if parts:
                kept_lines.append("；".join(parts))
        lines = kept_lines
    else:
        # 旧协议保持历史渲染语义，确保旧轨迹回放/校验逐字一致。
        lines = list(dict.fromkeys(claim.display() for claim in verified))
    answer = "；".join(lines)
    if missing:
        answer += "；仍缺少：" + "、".join(gap.value for gap in dict.fromkeys(missing))
    answer += "（依据：" + "、".join(refs) + "）"
    return VerifyResult(
        ok=True,
        claims=tuple(verified),
        gaps=tuple(dict.fromkeys(missing)),
        answer=answer[:_MAX_ANSWER],
    )


def answer_for_gaps(gaps: tuple[GapKind, ...]) -> str:
    if not gaps:
        return "需要补充材料后继续。"
    labels = {
        GapKind.CONTRACT_SOURCE: "缺少合同原文",
        GapKind.UNREADABLE: "材料无法读取",
        GapKind.LEDGER_UNAVAILABLE: "账本不可用",
        GapKind.OUT_OF_SCOPE: "超出可调查范围",
        GapKind.NOT_FOUND: "已查但未找到",
    }
    return "需要补充：" + "、".join(labels.get(gap, gap.value) for gap in gaps)


__all__ = ["KIND_EVIDENCE", "VerifiedClaim", "VerifyResult", "answer_for_gaps", "verify_finish"]
