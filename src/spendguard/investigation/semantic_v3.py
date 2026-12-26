"""Opt-in v4 exclusive finish grammar, feedback and independent scope screen."""
import re

from pydantic import BaseModel

from .semantic_v2 import _TERM, parse_d2, terms
from .types import ClaimKind, ErrorCode, InvestigationError

PROMPT = (
    "结束只返回一个严格 JSON 对象。三种 finish 互斥，只选一行的格式，不加字段、推理或代码块。"
    "下列尖括号内容请换成本片段工具返回的真实证据号或原文。\n"
    '完整支持：{"type":"finish","support":[{"kind":"contract_quote","refs":["<证据号>"]}]}\n'
    '证据不足：{"type":"finish","uncertain":{"missing":["not_found"],"context_refs":["<证据号>"]}}\n'
    '明确相反：{"type":"finish","conflict":{"ref":"<证据号>","asked":"<问题期限>",'
    '"stated":"<摘录期限>","same_scope":true}}\n'
    "区分合同约定、实际履行与未来可能性。逐项核对对象、阶段、触发条件、时间单位、前提与例外。"
    "直接支持所有关键条件才用 support，依证据用途选择 kind，最多五条，每条最多三个引用，不重复。"
    "同一范围且两项约定不能同时成立才用 conflict。仅支持问题与核实的单条原文各有一个固定期限、"
    "单位相同但数值不同，asked 和 stated 逐字摘出数字与单位。same_scope 表示对象和起算条件一致。"
    "缺文、截断、条件不同、仅有搜索结果、证据冲突无优先级或可能并存都用 uncertain。"
    "未提及不等于排除。context_refs 可省略，只能列出已回查合同引用作背景。"
    "missing 列出实际缺口 contract_source、unreadable、ledger_unavailable、out_of_scope，"
    "资料完整但未查到所问依据用 not_found。"
    '需要补件可用 {"type":"need_input","missing":["contract_source"]}。'
)


def invalid():
    return InvestigationError(ErrorCode.INVALID_OUTPUT,
                              "finish 只允许互斥的 support、uncertain、conflict 之一，请检查分支结构与字段")


def unique_keys(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise invalid()
    return obj


def parse_d3(data):
    if isinstance(data, BaseModel):
        data = data.model_dump(mode="json")
    if not isinstance(data, dict) or data.get("type") != "finish":
        return parse_d2(data)
    if len(data) != 2:
        raise invalid()
    proof, gap = data.get("conflict"), data.get("uncertain")
    if isinstance(proof, dict):
        fields = dict(sufficiency="contradicted", contrast=proof,
                      claims=[dict(kind="contract_quote", refs=[proof.get("ref")])])
    elif isinstance(gap, dict) and gap.get("missing") and not gap.keys() - {"missing", "context_refs"}:
        fields = dict(sufficiency="insufficient", claims=[], **gap)
    elif data.get("support"):
        fields = dict(sufficiency="sufficient", claims=data["support"])
    else:
        raise invalid()
    try:
        return parse_d2(dict(type="finish", **fields))
    except InvestigationError:
        raise invalid() from None


def feedback(issue, exclusive):
    if issue == "unverified_scope" and exclusive:
        return "请检查 support 或 conflict 的引用是否为本片段完整回查的合同证据。"
    if issue == "unexpected_contrast":
        return "contrast 与 sufficiency 不一致，请重新核对所选判断与所附字段，删除不适用字段。"
    if issue == "unbound_conflict":
        field = "conflict" if exclusive else "contrast"
        return field + " 须绑定同范围单一合同引用，核对两处期限原文、单位、差异和作用域。"
    if issue in {"scope_mismatch", "range_ambiguous", "unsupported_duration", "ambiguous_duration"}:
        return "请复核同一条款能否支持所问对象、触发条件与期限，注意区间和相互冲突的依据。"
    if issue in {"invented_gap", "lost_gap", "invalid_background", "no_checked_basis"}:
        return "请检查实际工具缺口和本段已核验背景引用，不得推测未检索的内容。"
    return "请检查引用的唯一性、用途、完整性及与所选判断的一致性。"


_BOUND = re.compile(r"以内|至多|最多|至少|不晚于|不早于|不少于|不超过|不低于|以上|以下|[日天周月年时钟]\s*内")


def bigrams(text):
    words = re.findall(r"[\w]+", re.sub(r"是否|是不是|有无", "", _TERM.sub(" ", text)))
    return {w[j:j+2] for w in words for j in range(len(w)-1)}


def scope_issue(action, question, bodies):
    """Experimental veto only. Lexical overlap does not establish entailment."""
    quotes = [bodies[r] for c in action.claims if c.kind == ClaimKind.CONTRACT_QUOTE for r in c.refs]
    if not quotes:
        return None
    conflict = action.sufficiency == "contradicted"
    if conflict and any(_BOUND.search(s) for s in [question, *quotes]):
        return "range_ambiguous"
    if len({t[1:] for s in quotes for t in terms(s)}) > 1:
        return "ambiguous_duration"
    needed = {t[1:] for t in terms(question)}
    if not needed and not re.search(r"是否|是不是|有无|吗|能否", question):
        return None
    keys = bigrams(question)
    for body in quotes:
        if not conflict and not needed.issubset({t[1:] for t in terms(body)}):
            continue
        # A long unmatched subject prefix can be hidden by a shared boilerplate tail.
        prefix = re.match(r"[\u3400-\u9fff]{4}", question)
        if prefix and not bigrams(prefix[0]).intersection(bigrams(body)):
            continue
        if keys and 5 * len(keys & bigrams(body)) >= 3 * len(keys):
            return None
    return "scope_mismatch"
