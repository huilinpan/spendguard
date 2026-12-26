"""Opt-in D3 review of related payment terms. Never use an index hit as evidence."""
from dataclasses import dataclass
import re

from .semantic_v2 import terms
from .types import ClaimKind, GapKind, ObservationStatus, ToolName
from .verify import answer_for_gaps

_SUBJECT = re.compile(r"预付款|进度款|尾款|余款|首款|质保金|保证金|结算款|货款|服务费|租金")
_CHANGE = re.compile(r"取代|替代|变更为|调整为|修订为|废止|补充协议|优先适用")
_SUCCESSOR = re.compile(r"取代|替代|变更为|调整为|修订为|优先适用")
_EFFECT = re.compile(r"已生效|签署生效|签订生效|现已执行|即日起生效")
_PENDING = re.compile(r"(?:签署|签订|生效|签认|审批)(?:状态|情况)?(?:未知|未明|不明|不详|待定|待确认)|待签署|有待批准")
_DRAFT = re.compile(r"未签署|未签订|未生效|不生效|草案|草稿|征求意见稿")
_BOUND = re.compile(r"至少|最多|不超过|不晚于|不早于|不少于|至多|以内|以上|以下|[日天时周月年钟]内")
_START = re.compile(r"(?:自|从)([^，。；\n]{2,20}?)起")
_DOMAIN = re.compile(r"([\u3400-\u9fff]{2,14}(?:服务|工程|项目|阶段|标段))(?=的?(?:尾款|余款|货款|预付款))")
_PENALTY = re.compile(r"违约金|滞纳金|赔偿金|罚息")


def distinct(pattern, a, b):
    left, right = set(pattern.findall(a)), set(pattern.findall(b))
    return bool(left and right and left.isdisjoint(right))


def linked(a, b):
    """Routing heuristic only. Use local candidate text solely to request a cross-check."""
    if not set(_SUBJECT.findall(a)).intersection(_SUBJECT.findall(b)):
        return False
    if bool(_PENALTY.search(a)) != bool(_PENALTY.search(b)) or distinct(_DOMAIN, a, b):
        return False
    left, right = terms(a), terms(b)
    if _CHANGE.search(a) or _CHANGE.search(b):
        return bool((left or right) and all(re.search(r"期|支付|付款|清偿", s) for s in (a, b)))
    return (len(left) == len(right) == 1 and left[0][2] == right[0][2] and left[0][1] != right[0][1]
            and not _BOUND.search(a) and not _BOUND.search(b) and not distinct(_START, a, b))


def priority(a, b):
    """Veto only, using two checked excerpts. Never choose a replacement claim."""
    if _PENDING.search(a) or _PENDING.search(b):
        return "priority_unclear"
    if _DRAFT.search(a):
        return "superseded_basis"
    if _DRAFT.search(b):
        return None
    current_a = bool(_SUCCESSOR.search(a) and _EFFECT.search(a))
    current_b = bool(_SUCCESSOR.search(b) and _EFFECT.search(b))
    if current_a != current_b:
        return None if current_a else "superseded_basis"
    return "priority_unclear"


@dataclass(frozen=True)
class Review:
    indexed: int
    checked: int
    cited: int
    pending: tuple[str, ...]
    issue: str | None

    def counts(self):
        return dict(indexed=self.indexed, checked=self.checked, cited=self.cited,
                    unread=len(self.pending), issue=self.issue)

    def hint(self, decisions, tools):
        if self.pending:
            if decisions > len(self.pending) and tools >= len(self.pending):
                return ("同一事项可能有相关条款。请用 fetch_clause 回查候选 "
                        + "、".join(self.pending) + "，核对适用范围和效力后再判断。")
            return "剩余步骤不足以查全关联条款，请保留不确定性并按实际情况报告缺口。"
        if self.issue == "superseded_basis":
            return "请核对引用是否来自草稿或已被替代的条款，无法确认效力时保留不确定性。"
        return "已查条款的适用范围或优先顺序尚不明确，请保留不确定性。"


def assess(action, observations, bodies, ctx):
    # Only candidates actually returned in this segment, with an intact local binding.
    issued = {hit["ref"] for o in observations if o.tool == ToolName.SEARCH_CONTRACT
              and o.status == ObservationStatus.OK for f in o.facts for hit in f.get("hits", ())
              if re.fullmatch(r"c[1-9]\d{0,8}", str(hit.get("ref", "")))}
    cited = {r for c in action.claims if c.kind == ClaimKind.CONTRACT_QUOTE for r in c.refs}
    checked = {f["citation_id"]: f["evidence"] for o in observations if o.tool == ToolName.FETCH_CLAUSE
               for f in o.facts if f.get("evidence") in bodies and f.get("citation_id") in issued
               and f.get("verified") is True and not f.get("truncated")
               and f.get("locator") == "contract/" + f["citation_id"]}
    doc = getattr(ctx, "contract_document", None)
    pending = set()
    issue = None
    anchors = cited if cited else set(bodies) if action.sufficiency == "insufficient" else set()
    candidates = {}
    if anchors and doc:
        for chunk in doc.chunks:
            key = chunk.chunk_id
            if key not in issued:
                continue
            bound = ctx.issued_candidates.get(key, {})
            if (bound.get("report_key") == ctx.scope.report_key and bound.get("doc_hash") == doc.doc_hash
                    and bound.get("parser_version") == doc.parser_version
                    and bound.get("text_hash") == chunk.text_hash):
                candidates[key] = chunk.text
    for key, ref in sorted(checked.items()):
        if ref not in anchors:
            continue
        for other, text in candidates.items():
            if other == key:
                continue
            peer = checked.get(other)
            if peer is None:
                if linked(bodies[ref], text):
                    pending.add(other)
            elif cited and linked(bodies[ref], bodies[peer]):
                issue = issue or priority(bodies[ref], bodies[peer])
    if pending and cited:
        issue = "related_unread"
    return Review(len(issued), len(checked), len(cited), tuple(sorted(pending)), issue)


def duration_gap(question, backgrounds):
    """Describe textual differences as checks, not authoritative legal conclusions."""
    if len(backgrounds) == 1:
        body = backgrounds[0]
        if distinct(_START, question, body):
            return "问题与摘录写明的起算事件不同，需核实两者是否适用同一付款期。"
        asked, stated = terms(question), terms(body)
        if len(asked) == len(stated) == 1 and asked[0][2] != stated[0][2]:
            return "期限的计量单位不同，需核实计时口径。"
        if not stated:
            return "摘录中没有可直接比对的数字期限，请补充明确期限的依据。"
    return "请核对所问期限的起算事件、适用对象、单位和例外条件。"


def explain(action, gaps, bodies, question, review):
    """Only bounded display text, no change to the classification, claims or tool messages."""
    specific = tuple(g for g in gaps if g != GapKind.NOT_FOUND)
    refs = action.context_refs
    text = "现有证据无法确认所问条件。"
    if specific:
        text += answer_for_gaps(specific) + "。"
    if review and review.pending:
        text += "有关联候选尚未回查，需核对原文及适用顺序。"
    elif any(_PENDING.search(bodies[r]) for r in refs):
        text += "需补充签署或生效记录，确认适用的条款版本。"
    elif refs and terms(question):
        text += duration_gap(question, [bodies[r] for r in refs])
    elif refs:
        text += "请补充能直接确认所问条件的依据。"
    elif not specific:
        text += "本次未提供可直接核对的背景引用，请补充对应依据。"
    for idx, ref in enumerate(refs):
        line = f"\n背景摘录（{ref}，仅供参考）：" + bodies[ref].strip()
        if len(text) + len(line) > (580 if idx + 1 < len(refs) else 600):
            text += "\n其余背景请回查原文。"
            break
        text += line
    return text
