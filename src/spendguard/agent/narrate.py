"""把结构化结论改写成"人话"，并且**只允许改写**。

三层防护（模型说了不算，代码说了算）：

1. **数字守卫**：正文里出现的每个数字，必须能在证据/结论里找到出处；
2. **结论守卫**：不可付款时不许说"可以付款"，反之亦然；
3. **形态守卫**：长度上下限，防止一句话糊弄或写小作文。

任一不通过 → 丢弃模型输出，回退模板，并把原因记进 `Narrative.reason`。
**模型的输出永远不会改变 Findings、处置建议或金额**——它只是字符串。
"""

from __future__ import annotations

import json
import re

from pydantic import BaseModel, ConfigDict, Field

from ..contracts import Severity
from .llm import LLMClient, LLMResponse
from ..match.coverage import limited
from .report import render_narrative
from .state import AgentResult

_NUM = re.compile(r"\d+(?:\.\d+)?")
_MIN_CHARS = 80
_MAX_CHARS = 1500

_AFFIRMATIVE = (
    "可以付款", "建议付款", "同意付款", "准予支付", "审核通过",
    "可予支付", "建议放行", "同意支付", "准予放行", "可以放行",
)
_NEGATIVE = (
    "不可付款", "拒绝付款", "不同意支付", "驳回",
    "不予支付", "暂缓付款", "退回补正", "不能付款",
)
_NEG_PREFIX = ("不", "无", "非", "未", "禁", "勿", "别", "不予")


def _unnegated(text: str, phrases: tuple[str, ...]) -> str | None:
    """找出没有被否定的措辞。

    "不可以付款" / "不建议付款" 里的 "可以付款" / "建议付款" 不算违规——
    只看前两字是否是否定词。
    """
    for phrase in phrases:
        start = 0
        while True:
            idx = text.find(phrase, start)
            if idx < 0:
                break
            prefix = text[max(0, idx - 2) : idx]
            if not any(prefix.endswith(neg) for neg in _NEG_PREFIX):
                return phrase
            start = idx + len(phrase)
    return None


class Narrative(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    case_id: str
    text: str
    status: str = Field(description="ok / fallback")
    reason: str | None = None
    model: str = ""
    tokens: int = 0

    @property
    def is_model_generated(self) -> bool:
        return self.status == "ok"


def _allowed_numbers(result: AgentResult) -> set[str]:
    blob = [result.case_id]
    for f in result.findings:
        blob += [f.expected or "", f.actual or "", f.delta or "", f.message, f.field_path]
    for e in result.evidence:
        if e.kind == "history":
            continue  # 合同号、申请号中的数字不能充当金额依据。
        blob += [e.text, e.ref]  # 条款号也是合法引用
        if e.page is not None:
            blob.append(str(e.page))  # 页码同理
    allowed = set(_NUM.findall(" ".join(blob)))
    # 结构性数量也放行：命中 N 类、阻断 M 条
    allowed |= {str(len(result.findings)), str(sum(1 for f in result.findings if f.severity is Severity.BLOCK))}
    allowed |= {"0", "1", "2", "3"}  # 常见序数/枚举，不构成"编数字"
    return allowed


def check_text(result: AgentResult, text: str) -> tuple[bool, str | None]:
    """返回 (是否通过, 不通过原因)。"""
    body = text.strip()
    if not body:
        return False, "模型返回空文本"
    if len(body) < _MIN_CHARS:
        return False, f"正文过短（{len(body)} < {_MIN_CHARS}）"
    if len(body) > _MAX_CHARS:
        return False, f"正文过长（{len(body)} > {_MAX_CHARS}）"

    allowed = _allowed_numbers(result)
    # 千分位逗号先去掉，否则 "120,000.00" 会被切成 "120" 与 "000.00"
    scanned = body.replace(",", "")
    extra = sorted({n for n in _NUM.findall(scanned) if n not in allowed})
    if extra:
        return False, f"出现无出处的数字：{extra}"

    if not result.can_pay and _unnegated(body, _AFFIRMATIVE):
        return False, f"结论为不可付款，但正文出现肯定措辞：{_unnegated(body, _AFFIRMATIVE)}"
    if result.can_pay and _unnegated(body, _NEGATIVE):
        return False, f"结论为可付款，但正文出现否定措辞：{_unnegated(body, _NEGATIVE)}"

    return True, None


def build_prompt(result: AgentResult) -> tuple[str, str]:
    """构造提示词：只给结构化事实，不给原始文档。"""
    system = (
        "你是财务共享中心的审核助手。你的唯一任务是把结构化结论改写成人能读懂的说明。\n"
        "硬性规则：\n"
        "1. 只能改写，不能新增事实、不能猜测原因、不能给出新的金额或日期；\n"
        "2. 只能使用给出的字段值，不得改写数字；\n"
        "3. 结论必须与给定结论一致，不得反转；\n"
        "4. limits 非空时，提醒补齐资料，不得称全部通过。输出三段：结论、原因、建议；不要用 Markdown 表格；总长度 100-500 字。"
    )
    payload = {
        "case_id": result.case_id,
        "can_pay": result.can_pay,
        "limits": [c.reason for c in result.coverage if c.status in ("partial", "needs_data", "not_run")],
        "disposition": result.disposition.value,
        "findings": [
            {
                "code": f.code,
                "severity": f.severity.value,
                "field": f.field_path,
                "expected": f.expected,
                "actual": f.actual,
                "message": f.message,
            }
            for f in result.findings
        ],
        # 拆单汇总已在 finding 中，账本明细仅供本地审核。
        "evidence": [{"ref": e.ref, "page": e.page, "text": e.text}
                     for e in result.evidence if e.kind != "history"],
    }
    user = "以下是本次审核的结构化结论，请改写成说明：\n" + json.dumps(payload, ensure_ascii=False, indent=2)
    return system, user


def narrate(result: AgentResult, client: LLMClient | None = None) -> Narrative:
    """生成人话版说明。失败或越界一律回退模板。"""
    fallback = render_narrative(
        case_id=result.case_id,
        findings=result.findings,
        evidence=result.evidence,
        disposition=result.disposition,
        coverage=result.coverage,
    )

    if client is None or client.name == "null":
        return Narrative(case_id=result.case_id, text=fallback, status="fallback", reason="未配置模型", model="null")

    system, user = build_prompt(result)
    try:
        resp: LLMResponse = client.complete(system, user)
    except Exception as exc:  # noqa: BLE001
        return Narrative(
            case_id=result.case_id,
            text=fallback,
            status="fallback",
            reason=f"模型调用失败：{exc}",
            model=client.name,
        )

    ok, reason = check_text(result, resp.text)
    if not ok:
        return Narrative(
            case_id=result.case_id,
            text=fallback,
            status="fallback",
            reason=reason,
            model=client.name,
            tokens=resp.tokens,
        )
    if limited(result.coverage) and any(phrase in resp.text for phrase in ("全部检查通过", "所有检查均通过", "全部规则通过")):
        return Narrative(case_id=result.case_id, text=fallback, status="fallback",
                         reason="检查范围不完整，保留补资料提示", model=client.name, tokens=resp.tokens)
    return Narrative(case_id=result.case_id, text=resp.text.strip(), status="ok", model=client.name, tokens=resp.tokens)
