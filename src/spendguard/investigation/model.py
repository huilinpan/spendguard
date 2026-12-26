"""模型适配层：scripted（默认）/ fake transport / live（默认禁用）。

对应 docs/agent-upgrade/01"工具调用回填"与 08"默认不调用真实模型"：

- `call_id` 必须从供应商响应**原样保留**（旧 `mcp/toolagent.py` 的 ToolCall 会丢）；
- 一次只允许一个工具调用，多调用直接判非法，不执行部分批次；
- 不使用供应商隐式重试；
- `ChatModel` 默认 `enabled=False`，没有显式授权时 `act()` 直接抛 `ModelDisabled`，
  不会产生任何网络请求。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Callable, Literal, Protocol

from .types import (
    Action,
    CallAction,
    Claim,
    ClaimKind,
    FinishAction,
    GapKind,
    InvestigationError,
    NeedInputAction,
    Observation,
    ErrorCode,
    ToolName,
    parse_action,
)

from .native_v4 import V4 as NATIVE_PROMPT_VERSION_V4, V4Options

NATIVE_PROMPT_VERSION_V1 = "a09-native-v1"
NATIVE_PROMPT_VERSION_V2 = "a09-native-v2"
NATIVE_PROMPT_VERSION_V3 = "a09-native-v3"
NATIVE_PROMPT_VERSIONS = (
    NATIVE_PROMPT_VERSION_V1,
    NATIVE_PROMPT_VERSION_V2,
    NATIVE_PROMPT_VERSION_V3,
    NATIVE_PROMPT_VERSION_V4,
)


class ModelError(RuntimeError):
    pass


class ModelIdentityError(ModelError):
    """响应声明的模型缺失/与请求模型矛盾；保留已知用量并停止确认结果。"""

    stop_cause = "model_identity_mismatch"

    def __init__(self, message: str, *, status: str, declared: Any = None,
                 usage: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.declared = declared
        self.usage = usage


class ModelDisabled(ModelError):
    """live 模型未授权 / 未配置。"""

    def __init__(self, message: str = "", reason_code: str = "not_authorized") -> None:
        super().__init__(message)
        self.reason_code = reason_code


@dataclass(frozen=True)
class ModelRequest:
    question: str
    turn: int
    observations: tuple[Observation, ...]
    allowed_tools: tuple[dict[str, Any], ...]
    correction: str | None = None
    timeout_ms: int = 12_000
    remaining_ms: int = 45_000


@dataclass(frozen=True)
class BudgetAwareModelRequest(ModelRequest):
    """协议 v3 的请求视图：旧 `ModelRequest` 字段保持不变，仅在子类追加预算事实。

    `remaining_model_calls` **包含本次请求**；`remaining_tool_calls` 是本次响应后
    仍可执行的工具调用次数。`Investigator` 在调用模型前生成这份快照，ChatModel 只
    将可信服务端计数写入模型可见提示；模型无法提供或修改这些值。
    """

    remaining_model_calls: int = 0
    remaining_tool_calls: int = 0
    final_answer_opportunity: bool = False


@dataclass(frozen=True)
class ModelReply:
    payload: Any
    provider: str
    usage: dict[str, Any] | None = None
    # scripted：内部动作通道（允许 {"type":"call",...}）；native：供应商消息，只认原生 function call
    kind: Literal["native", "scripted"] = "native"


class Model(Protocol):
    def act(self, request: ModelRequest) -> ModelReply: ...

    def record_call(self, call: CallAction) -> None: ...

    def note_tool_result(self, call_id: str, payload: dict[str, Any]) -> None: ...


# ---------------------------------------------------------------- 解析


def _reply_for(payload: Any, provider: str) -> ModelReply:
    return ModelReply(payload=payload, provider=provider, kind="scripted" if provider == "scripted" else "native")


def _response_model_status(
    requested: str, declared: Any, aliases: tuple[str, ...] | list[str] = (),
) -> str:
    """响应声明模型核验：verified / verified_alias / missing / mismatch。"""
    if not isinstance(declared, str) or not declared.strip():
        return "missing"
    if declared == requested:
        return "verified"
    if declared in set(aliases or ()):
        return "verified_alias"
    return "mismatch"


def _scripted_action(payload: Any) -> Action:
    """脚本模型内部通道：允许直接给出 Action 形状（仅用于工程验收）。"""
    if isinstance(payload, str):
        raise InvestigationError(ErrorCode.INVALID_OUTPUT, "脚本模型返回了纯文本")
    return parse_action(payload)


def _native_call(calls: Any) -> CallAction:
    """供应商原生工具调用：恰好一个，结构完整，错误信息不回显供应商内容。"""
    if not isinstance(calls, list) or len(calls) != 1:
        raise InvestigationError(ErrorCode.INVALID_OUTPUT, "一次只允许一个原生工具调用")
    call = calls[0]
    if not isinstance(call, dict):
        raise InvestigationError(ErrorCode.INVALID_OUTPUT, "原生工具调用结构非法")
    if set(call) - {"id", "type", "function"}:
        raise InvestigationError(ErrorCode.INVALID_OUTPUT, "原生工具调用包含未知字段")
    call_id = call.get("id")
    if not isinstance(call_id, str) or not call_id.strip():
        raise InvestigationError(ErrorCode.INVALID_OUTPUT, "原生工具调用缺少 call_id")
    if call.get("type") != "function":
        raise InvestigationError(ErrorCode.INVALID_OUTPUT, "原生工具调用必须声明 type=function")
    function = call.get("function")
    if not isinstance(function, dict) or set(function) != {"name", "arguments"}:
        raise InvestigationError(ErrorCode.INVALID_OUTPUT, "原生工具调用 function 结构非法")
    name = function.get("name")
    if not isinstance(name, str) or not name.strip():
        raise InvestigationError(ErrorCode.INVALID_OUTPUT, "原生工具调用缺少函数名")
    raw_args = function.get("arguments")
    if not isinstance(raw_args, str):
        raise InvestigationError(ErrorCode.INVALID_OUTPUT, "原生工具参数必须是 JSON 字符串")
    try:
        arguments = json.loads(raw_args)
    except json.JSONDecodeError:
        raise InvestigationError(ErrorCode.INVALID_OUTPUT, "原生工具参数不是合法 JSON") from None
    if not isinstance(arguments, dict):
        raise InvestigationError(ErrorCode.INVALID_OUTPUT, "原生工具参数必须是对象")
    try:
        tool = ToolName(name)
    except ValueError:
        raise InvestigationError(ErrorCode.UNKNOWN_TOOL, "未知工具") from None
    try:
        return CallAction(name=tool, arguments=arguments, call_id=call_id)
    except ValueError:
        raise InvestigationError(ErrorCode.INVALID_OUTPUT, "原生工具调用不合法") from None


def _native_action(message: Any, *, allow_sufficiency=False, d2=False, d3=False) -> Action:
    """供应商消息边界校验：只有原生 function call，或严格 finish / need_input。"""
    if not isinstance(message, dict):
        raise InvestigationError(ErrorCode.INVALID_OUTPUT, "供应商消息必须是对象")
    if set(message) - {"role", "content", "tool_calls"}:
        raise InvestigationError(ErrorCode.INVALID_OUTPUT, "供应商消息包含未知字段")
    role = message.get("role")
    if role is not None and role != "assistant":
        raise InvestigationError(ErrorCode.INVALID_OUTPUT, "供应商消息角色只能是 assistant")
    content = message.get("content")
    has_content = isinstance(content, str) and bool(content.strip())
    if "tool_calls" in message:
        if has_content:
            raise InvestigationError(ErrorCode.INVALID_OUTPUT, "供应商消息不得同时包含工具调用与结束动作")
        return _native_call(message.get("tool_calls"))
    if not has_content:
        raise InvestigationError(ErrorCode.INVALID_OUTPUT, "供应商消息既没有工具调用也没有结构化输出")
    try:
        if d3:
            from .semantic_v3 import unique_keys
            data = json.loads(content, object_pairs_hook=unique_keys)
        else:
            data = json.loads(content)
    except json.JSONDecodeError:
        raise InvestigationError(ErrorCode.INVALID_OUTPUT, "供应商消息不是结构化 JSON") from None
    if not isinstance(data, dict):
        raise InvestigationError(ErrorCode.INVALID_OUTPUT, "供应商结构化输出必须是对象")
    if d3 and data.get("type") == "finish":
        from .semantic_v3 import parse_d3
        return parse_d3(data)
    try:
        if not allow_sufficiency and "sufficiency" in data:
            raise InvestigationError(ErrorCode.INVALID_OUTPUT, "结构化输出不合法")
        if d2:
            from .semantic_v2 import parse_d2
            action = parse_d2(data)
        else:
            action = parse_action(data)
    except InvestigationError:
        raise InvestigationError(ErrorCode.INVALID_OUTPUT, "结构化输出不合法") from None
    if isinstance(action, CallAction):
        raise InvestigationError(ErrorCode.INVALID_OUTPUT, "普通文本不得触发工具调用，工具只能走原生 function call")
    return action


def action_from_reply(reply: ModelReply, *, allow_sufficiency=False, d2=False, d3=False) -> Action:
    """脚本通道与供应商通道严格分流（R4 复审）。

    兼容测试/脚本模型直接构造 `ModelReply(provider="scripted")` 的内部动作通道；
    供应商适配器（provider 非 scripted）一律走原生消息校验。
    """
    if reply.kind == "scripted" or reply.provider == "scripted":
        if d3 and d2 and allow_sufficiency:
            from .semantic_v3 import parse_d3
            return parse_d3(reply.payload)
        if d2 and allow_sufficiency:
            from .semantic_v2 import parse_d2
            return parse_d2(reply.payload)
        return _scripted_action(reply.payload)
    return _native_action(reply.payload, allow_sufficiency=allow_sufficiency,
                          d2=d2 and allow_sufficiency, d3=d3 and d2 and allow_sufficiency)


# ---------------------------------------------------------------- 脚本模型


@dataclass
class ScriptedModel:
    """确定性的"假模型"：只根据真实工具观察换下一步，不看 case_id / 文件名。

    它只用于工程验收（证明执行器、回填、预算、停止逻辑正确），
    不代表真实模型的决策能力（07 要求分开统计，标注 scripted）。
    """

    provider: str = "scripted"
    calls: int = 0
    _finding_evidence: str | None = None
    _ledger_available: bool | None = None
    _gap_evidence: str | None = None
    _quota_evidence: str | None = None

    def record_call(self, call: CallAction) -> None:  # 纯脚本模型不需要回填消息
        return None

    def note_tool_result(self, call_id: str, payload: dict[str, Any]) -> None:
        return None

    def act(self, request: ModelRequest) -> ModelReply:
        self.calls += 1
        if request.correction:
            return _reply_for(self._recover(request), self.provider)

        if not request.observations:
            return _reply_for(_call("inspect_report", "c1"), self.provider)

        last = request.observations[-1]
        facts = last.facts[0] if last.facts else {}

        if last.tool is ToolName.INSPECT_REPORT:
            self._capture_inspect(facts)
            duplicate = any(item.get("code") == "duplicate_payment" for item in facts.get("findings") or [])
            if self._ledger_available is False:
                # 01 的 B 分支：先确认账本不可用（lookup 会返回 unavailable），
                # 然后说明缺口；绝不 trace 任何"历史记录"。
                return _reply_for(_call("lookup_ledger", "c2", by="invoice"), self.provider)
            if duplicate or self._ledger_available:
                return _reply_for(_call("lookup_ledger", "c2", by="invoice"), self.provider)
            return _reply_for(self._finish_findings(), self.provider)

        if last.tool is ToolName.LOOKUP_LEDGER:
            if last.status.value == "ok" and last.aliases:
                return _reply_for(_call("trace_payment", "c3", ref=last.aliases[0]), self.provider)
            if last.status.value == "empty":
                return _reply_for(self._finish_empty(last), self.provider)
            return _reply_for(self._finish_gap(last), self.provider)

        if last.tool is ToolName.TRACE_PAYMENT:
            return _reply_for(self._finish_payment(last), self.provider)

        return _reply_for(self._finish_findings(), self.provider)

    # ------------------------------------------------------------ 分支

    def _capture_inspect(self, facts: dict[str, Any]) -> None:
        self._ledger_available = bool((facts.get("ledger") or {}).get("available"))
        self._quota_evidence = facts.get("quota_evidence")
        self._gap_evidence = facts.get("ledger_gap_evidence")
        for item in facts.get("findings") or []:
            if item.get("code") == "duplicate_payment":
                self._finding_evidence = item.get("evidence")
                break

    def _finish_findings(self) -> dict[str, Any]:
        claims = [{"kind": "finding", "refs": [self._finding_evidence]}] if self._finding_evidence else []
        return {"type": "finish", "claims": claims, "missing": []}

    def _finish_gap(self, last: Observation | None = None) -> dict[str, Any]:
        claims: list[dict[str, Any]] = []
        gap_ref = last.evidence[0].id if last is not None and last.evidence else self._gap_evidence
        if gap_ref:
            claims.append({"kind": "coverage_gap", "refs": [gap_ref]})
        if self._finding_evidence:
            claims.append({"kind": "finding", "refs": [self._finding_evidence]})
        return {"type": "finish", "claims": claims, "missing": ["ledger_unavailable"]}

    def _finish_empty(self, last: Observation) -> dict[str, Any]:
        claims: list[dict[str, Any]] = []
        if self._finding_evidence:
            claims.append({"kind": "finding", "refs": [self._finding_evidence]})
        if self._quota_evidence:
            claims.append({"kind": "balance", "refs": [self._quota_evidence]})
        missing = [] if claims else ["not_found"]
        return {"type": "finish", "claims": claims, "missing": missing}

    def _finish_payment(self, last: Observation) -> dict[str, Any]:
        claims: list[dict[str, Any]] = []
        if last.evidence:
            claims.append({"kind": "payment_status", "refs": [last.evidence[0].id]})
        if self._finding_evidence:
            claims.append({"kind": "finding", "refs": [self._finding_evidence]})
        if self._quota_evidence:
            claims.append({"kind": "balance", "refs": [self._quota_evidence]})
        return {"type": "finish", "claims": claims, "missing": []}

    def _recover(self, request: ModelRequest) -> dict[str, Any]:
        """收到纠正后给一次合法输出（用于验证"一次纠正机会"确实存在）。"""
        if self._finding_evidence:
            return {"type": "finish", "claims": [{"kind": "finding", "refs": [self._finding_evidence]}], "missing": []}
        return {"type": "need_input", "missing": ["contract_source"]}


def _call(name: str, call_id: str, **arguments: Any) -> dict[str, Any]:
    return {"type": "call", "name": name, "arguments": arguments, "call_id": call_id}


# ---------------------------------------------------------------- 原生工具调用适配


@dataclass
class ChatModel:
    """OpenAI 兼容的原生 function calling 适配。

    `transport(messages, tools) -> response` 由调用方注入：
    - 生产环境传真实 HTTP 客户端（默认禁用，必须显式 enabled）；
    - 测试传假 transport，检查 call_id 保留与 tool 回填格式。

    P0-3：
    - 每次真实传输只按**本次响应**结算 `usage`，缺失即 `None`，绝不复用上一次响应；
      `usage_history` 与 `calls` 均按真实传输次数追加/计数；
    - `record_call` / `note_tool_result` 严格校验 `call_id`：空值、复用、错配都抛
      `InvestigationError`，不写入错误的回填消息；
    - `model_name` 供 live 网关做模型身份校验，不传给 transport。
    """

    transport: Callable[..., dict[str, Any]]
    provider: str = "fake"
    enabled: bool = False
    context: str = ""
    #: 仅 v3 使用：调用方（引擎/实验入口）从上一片段的可信状态生成的最小续段摘要。
    resume_context: dict[str, Any] | None = None
    messages: list[dict[str, Any]] = field(default_factory=list)
    calls: int = 0
    usage: dict[str, Any] | None = None
    usage_history: list[dict[str, Any] | None] = field(default_factory=list)
    model_name: str = ""
    protocol_version: str = "a09-native-v1"
    verify_response_model: bool = False
    response_model_aliases: tuple[str, ...] = ()
    response_model_history: list[dict[str, Any]] = field(default_factory=list)
    response_model_status: str = ""
    last_response_model: str | None = None
    _pending_call: CallAction | None = None
    _last_correction: str | None = None
    v4: V4Options = field(default_factory=V4Options)

    def _initial_prompt(self, request: ModelRequest) -> str:
        if self.protocol_version not in NATIVE_PROMPT_VERSIONS:
            raise ValueError(f"未知原生协议版本：{self.protocol_version!r}")
        if self.protocol_version == NATIVE_PROMPT_VERSION_V2:
            return self._initial_prompt_v2(request)
        if self.protocol_version == NATIVE_PROMPT_VERSION_V3:
            return self._initial_prompt_v3(request)
        if self.protocol_version == NATIVE_PROMPT_VERSION_V4:
            base = self._initial_prompt_v3(request).replace("【协议 v3", "【协议 v4", 1)
            marker = "\n用户问题："
            prefix, suffix = base.split(marker, 1)
            if self.v4.exclusive_finish:
                head, legacy = prefix.split("4) 结束时", 1)
                _, tools = legacy.split("【通用工具使用", 1)
                prefix = head + "【通用工具使用" + tools.replace("空主张弃答", "uncertain")
            return prefix + "\n" + self.v4.instructions(self.resume_context is not None) + marker + suffix
        return self._initial_prompt_v1(request)

    def _initial_prompt_v1(self, request: ModelRequest) -> str:
        names = ", ".join(tool["function"]["name"] for tool in request.allowed_tools) or "（无可用工具）"
        ids: list[str] = []
        aliases: list[str] = []
        for observation in request.observations:
            for item in observation.evidence:
                if item.id not in ids:
                    ids.append(item.id)
            for alias in observation.aliases:
                if alias not in aliases:
                    aliases.append(alias)
        cite = "、".join(ids) if ids else "（暂无）"
        alias_text = "、".join(aliases) if aliases else "（暂无）"
        return (
            "你在做企业支出调查。只能使用给定的只读工具，不得编造金额、编号或状态。\n"
            f"可用工具：{names}\n"
            "输出规则：\n"
            "1) 需要数据时，只发起一个原生工具调用（function call），一次只能一个；\n"
            '2) 结束时返回严格 JSON：{"type":"finish","claims":[{"kind":"finding","refs":["e1"]}],"missing":[]}，'
            '或 {"type":"need_input","missing":["contract_source"]}；\n'
            "3) 普通文本不能触发工具调用；\n"
            f"4) 只能引用这些证据号：{cite}；账本别名：{alias_text}；\n"
            "5) 没有证据时返回空主张（弃答），不要猜测。\n"
            f"用户问题：{request.question}"
            + (f"\n历史已核验上下文（仅同 run 最近两轮，不得当作新证据）：{self.context}" if self.context else "")
        )

    def _initial_prompt_v2(self, request: ModelRequest) -> str:
        """协议 v2：把合法主张/证据用途/缺口语义/证据号生效范围写入模型可见提示。

        仅给出通用占位示例（e1/e2 仅示意，不是固定证据号），不注入情景 ID、期望答案、
        标准路线或私有评分字段；真实工具返回通过 evidence_meta 提供可信用途元数据。
        """
        names = ", ".join(tool["function"]["name"] for tool in request.allowed_tools) or "（无可用工具）"
        return (
            "你在做企业支出调查。只能使用给定的只读工具，不得编造金额、编号、状态或证据号。\n"
            f"可用工具：{names}\n"
            "【协议 v2：证据、主张与缺口】\n"
            "1) 需要数据时，只发起一个原生工具调用（function call），一次只能一个；普通文本不能触发工具调用。\n"
            "2) 工具返回字段：status、facts、evidence（本次新增的证据号）、evidence_meta（每个证据号的可信用途 kind）、"
            "aliases、gap、truncated。工具返回中新增的证据号立即生效；只有本轮调查的工具返回证据可以引用，"
            "历史上下文（若有）只作参考，不是新证据。\n"
            "3) 证据用途（evidence_meta.kind）与主张类型必须匹配：\n"
            "   - finding（核验发现）← kind=finding\n"
            "   - payment_status（付款状态）← kind=payment\n"
            "   - balance（额度/余额）← kind=quota\n"
            "   - contract_quote（合同原文摘录）← kind=contract\n"
            "   - coverage_gap（覆盖缺口）← kind=gap\n"
            "   refs 只能填写本轮工具返回 evidence_meta 中对应 kind 的真实证据号，且不能为空。\n"
            "4) 结束时返回严格 JSON（不要代码块、不要 JSON 外解释）：\n"
            "   - 有证据结论：{\"type\":\"finish\",\"claims\":[{\"kind\":\"payment_status\",\"refs\":[\"e1\"]}],\"missing\":[]}\n"
            "   - 通用示例（e1/e2/e3 仅示意，不是固定证据号，请换成工具实际返回的对应证据号）：\n"
            "     * 付款状态：{\"type\":\"finish\",\"claims\":[{\"kind\":\"payment_status\",\"refs\":[\"e1\"]}],\"missing\":[]}\n"
            "     * 发现：{\"type\":\"finish\",\"claims\":[{\"kind\":\"finding\",\"refs\":[\"e2\"]}],\"missing\":[]}\n"
            "     * 额度：{\"type\":\"finish\",\"claims\":[{\"kind\":\"balance\",\"refs\":[\"e2\"]}],\"missing\":[]}\n"
            "     * 合同原文：{\"type\":\"finish\",\"claims\":[{\"kind\":\"contract_quote\",\"refs\":[\"e2\"]}],\"missing\":[]}\n"
            "     * 缺口：{\"type\":\"finish\",\"claims\":[{\"kind\":\"coverage_gap\",\"refs\":[\"e3\"]}],\"missing\":[\"unreadable\"]}\n"
            "   - 没有可核验结论时必须弃答：{\"type\":\"finish\",\"claims\":[],\"missing\":[]}；"
            "若存在材料缺口，在 missing 中列出工具 gap 显示的允许值：contract_source、unreadable、"
            "ledger_unavailable、out_of_scope、not_found。\n"
            "   - 需要用户补充材料：{\"type\":\"need_input\",\"missing\":[\"contract_source\"]}\n"
            "5) claims 最多 5 条；每条 refs 最多 3 个且不可重复；不得引用用途不匹配的证据，不得猜测或扩写金额/编号/页码。\n"
            "6) 没有证据时返回空主张（弃答），不要猜测；不要引用未在本轮工具返回出现的证据号。\n"
            f"用户问题：{request.question}"
            + (f"\n历史已核验上下文（仅同 run 最近两轮，不得当作新证据）：{self.context}" if self.context else "")
        )

    @staticmethod
    def _budget_status_text(request: ModelRequest) -> str:
        remaining_model = getattr(request, "remaining_model_calls", None)
        remaining_tool = getattr(request, "remaining_tool_calls", None)
        final = bool(getattr(request, "final_answer_opportunity", False))
        if not isinstance(remaining_model, int) or not isinstance(remaining_tool, int):
            return "【服务端预算状态】未由调用方提供（直接调用 ChatModel 的离线测试）。"
        tools_enabled = (not final) and remaining_tool > 0
        lines = [
            "【服务端预算状态（每次决策更新，硬约束，不是建议）】",
            f"remaining_model_calls={remaining_model}（含本次请求）；"
            f"remaining_tool_calls={remaining_tool}；"
            f"final_answer_opportunity={'true' if final else 'false'}；"
            f"tools_enabled={'true' if tools_enabled else 'false'}。",
            "计数口径：remaining_model_calls 包含本次请求；remaining_tool_calls 是本次响应后仍可执行的工具调用次数。"
            "请为最终作答保留机会，不要用尽最后一步继续取证。",
        ]
        if final:
            lines.append(
                "final_answer_opportunity=true：这是本轮最后一次可用模型请求，服务端已禁用全部工具。"
                "必须直接返回合法 finish 或 need_input：已有充分证据时提交带有效引用的结论；"
                "证据不足时准确弃答或请求缺件。此时调用任何工具都会被拒绝并安全停止。"
            )
        elif not tools_enabled:
            lines.append(
                "工具调用预算已用完，服务端已禁用工具；请直接返回合法 finish（据已有证据）或 need_input，"
                "不得再调用工具。"
            )
        return "\n".join(lines)

    def _resume_context_text(self) -> str:
        state = self.resume_context
        if not isinstance(state, dict) or not state:
            return ""
        allowed_keys = (
            "previous_status", "validated_gaps", "completed_tools",
            "contract_attached", "contract_verified",
        )
        safe = {key: state[key] for key in allowed_keys if key in state}
        return (
            "\n【补件续段状态（服务端核验，仅作过程状态，不是新证据）】"
            + json.dumps(safe, ensure_ascii=False, separators=(",", ":"))
            + "\n补件前后仍是同一业务轮次，共享同一模型/工具/时间预算。"
            "保留已校验的缺件原因与已完成步骤，避免无意义重复；当前附件是否可用以本片段工具返回为准。"
            "旧片段历史里的证据号一律不能作为本片段新证据引用；若已补交合同，必须在本片段重新检索并 fetch_clause "
            "取得本段真实摘录证据。"
        )

    def _initial_prompt_v3(self, request: ModelRequest) -> str:
        """协议 v3：在 v2 的严格证据契约上增加预算可见性、工具恢复与覆盖语义。"""
        base = self._initial_prompt_v2(request).replace(
            "【协议 v2：证据、主张与缺口】", "【协议 v3：证据、主张、缺口与预算】", 1,
        )
        marker = "\n用户问题："
        if marker not in base:  # pragma: no cover - 防御模板被误改
            raise ValueError("v3 初始提示缺少用户问题边界")
        extra = (
            "\n【通用工具使用与失败恢复约束（不含具体情景答案）】\n"
            "- inspect_report 已返回原判定、异常项、缺口、账本摘要和可直接引用的证据号；"
            "不要为了重复读取这些已给出的摘要而调用 read_field。仅当核对摘要未给出的公开归档确认字段时才用 read_field；"
            "字段白名单见该工具说明，字段错误或不可用会返回结构化 error_code、allowed_fields 与 hint，"
            "按反馈修正一次，不要原样重试。\n"
            "- lookup_ledger 的 by 必须按调查目的选择：by=\"invoice\" 按本报告发票号查历史同票记录（含其他申请），"
            "用于判断跨申请重复付款风险；by=\"request\" 只查本申请自身，不能发现其他申请的同票记录；"
            "by=\"contract\" 查合同项下记录与额度。不要按申请维度替代发票重号查询。\n"
            "- 工具返回的 evidence、aliases、候选 ref 只在当前执行片段有效；可在本片段直接使用工具真实返回的"
            "aliases 继续调用 trace_payment，或把 search_contract 返回的候选 ref 交给 fetch_clause。"
            "旧片段历史记录中的证据号不是本片段新证据，一律不能作为本段主张的引用。\n"
            "- search_contract 的 query 用公开问题中的核心词与合同常用措辞（可用空格分隔多个词），"
            "kind 选择 payment/invoice/delivery/acceptance。先看 hits 与覆盖状态（coverage_state、read_scope、"
            "unread_pages、empty_pages、partial）：coverage_state=incomplete_no_hit 时工具 gap 是 unreadable，"
            "只表示已读范围未找到，不能当作全文不存在；coverage_state=complete_no_hit 才是完整检索无命中（not_found）；"
            "coverage_state=incomplete_hit 表示已命中但仍有未覆盖范围，仍须 fetch_clause 才能引用。不得用检索预览冒充原文。\n"
            "- 工具拒绝/错误是可恢复的信息性反馈，不等于最终答案；按结构化原因调整参数或换一个合适工具。"
            "没有可核验结论时返回空主张弃答或 need_input，不能编造事实、金额、引用或重复同一失败参数。\n"
        )
        budget = self._budget_status_text(request)
        prefix, suffix = base.split(marker, 1)
        return (
            prefix + extra + "\n" + budget + self._resume_context_text()
            + marker + suffix
        )

    def act(self, request: ModelRequest) -> ModelReply:
        # P0-3：先清空旧 usage；本次没有响应/未授权/异常时保持 None，绝不复用上一次响应
        self.usage = None
        self.last_response_model = None
        self.response_model_status = "missing"
        if not self.enabled:
            raise ModelDisabled("live 模型未授权：需要显式启用并配置供应商", reason_code="not_authorized")
        if not self.messages:
            self.messages.append({"role": "user", "content": self._initial_prompt(request)})
        if request.correction and request.correction != self._last_correction:
            correction_text = f"纠正：{request.correction}\n请重新输出合法动作。"
            if self.protocol_version in (NATIVE_PROMPT_VERSION_V3, NATIVE_PROMPT_VERSION_V4):
                correction_text += "\n\n" + self._budget_status_text(request)
            self.messages.append({"role": "user", "content": correction_text})
            self._last_correction = request.correction
        # 先计数再发送：失败与超时也占用一次尝试（R3）
        self.calls += 1
        # 每次真实传输都追加历史；响应缺失或传输异常时该条保持 None
        self.usage_history.append(None)
        timeout_s = max(0.001, min(request.timeout_ms, request.remaining_ms) / 1000.0)
        response = self.transport(
            self.messages,
            list(request.allowed_tools),
            timeout=timeout_s,
            remaining_ms=request.remaining_ms,
        )
        raw_usage = response.get("usage") if isinstance(response, dict) else None
        usage = raw_usage if isinstance(raw_usage, dict) else None
        self.usage = usage
        self.usage_history[-1] = usage
        def _protocol_error(message: str) -> InvestigationError:
            exc = InvestigationError(ErrorCode.INVALID_OUTPUT, message)
            exc.usage = usage  # 先拿到用量；网关在异常路径也必须保留已知用量
            exc.provider_protocol_error = True
            return exc
        if not isinstance(response, dict):
            raise _protocol_error("供应商响应必须是对象")
        if self.verify_response_model:
            # 拿到响应即记录声明模型/初步状态，再做 choices/finish_reason/内容校验；
            # 逐调用证据与最终身份汇总必须可重算一致（缺失/矛盾也保留记录）。
            declared = response.get("model")
            status = _response_model_status(self.model_name, declared, self.response_model_aliases)
            self.last_response_model = declared if isinstance(declared, str) and declared.strip() else None
            self.response_model_status = status
            self.response_model_history.append({
                "declared": self.last_response_model,
                "status": status,
            })
        choices = response.get("choices") or []
        if not choices:
            raise _protocol_error("供应商响应没有 choices")
        choice = choices[0] or {}
        if choice.get("finish_reason") == "length":
            exc = InvestigationError(ErrorCode.INVALID_OUTPUT, "供应商响应被截断，不执行")
            exc.usage = usage
            exc.provider_protocol_error = False
            raise exc
        message = choice.get("message") or {}
        if self.verify_response_model:
            declared = self.last_response_model
            status = self.response_model_status
            if status not in {"verified", "verified_alias"}:
                raise ModelIdentityError(
                    f"响应模型身份未通过核验：请求 {self.model_name!r}，响应声明 {declared!r}，"
                    f"状态 {status}",
                    status=status, declared=declared, usage=usage,
                )
        return ModelReply(payload=message, provider=self.provider, usage=usage)

    def record_call(self, call: CallAction) -> None:
        call_id = _call_field(call, "call_id")
        if not isinstance(call_id, str) or not call_id.strip():
            raise InvestigationError(ErrorCode.INVALID_ACTION, "原生工具调用缺少 call_id（须非空），拒绝写入回填消息")
        if self._pending_call is not None:
            pending_id = _call_field(self._pending_call, "call_id")
            if pending_id == call_id:
                raise InvestigationError(
                    ErrorCode.DUPLICATE_CALL,
                    f"call_id 重复：{call_id} 仍在等待工具结果回填",
                )
            raise InvestigationError(
                ErrorCode.INVALID_ACTION,
                f"存在尚未回填的工具调用 {pending_id}，拒绝发起新调用 {call_id}",
            )
        if call_id in self._used_call_ids():
            raise InvestigationError(
                ErrorCode.DUPLICATE_CALL,
                f"call_id 重复：{call_id} 已存在于消息历史中，禁止复用",
            )
        name = _call_field(call, "name")
        name_value = getattr(name, "value", name)
        arguments = _call_field(call, "arguments")
        if not isinstance(name_value, str) or not name_value.strip() or not isinstance(arguments, dict):
            raise InvestigationError(ErrorCode.INVALID_ACTION, "工具调用结构非法，拒绝写入回填消息")
        self.messages.append(
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {
                            "name": name_value,
                            "arguments": json.dumps(arguments, ensure_ascii=False),
                        },
                    }
                ],
            }
        )
        self._pending_call = call

    def note_tool_result(self, call_id: str, payload: dict[str, Any]) -> None:
        pending = self._pending_call
        if pending is None:
            raise InvestigationError(ErrorCode.INVALID_ACTION, "没有等待回填的工具调用，拒绝写入工具结果")
        pending_id = _call_field(pending, "call_id")
        # P0-3：任何校验失败都清空 pending，防止迟到的旧结果被错误接受；失败时不追加任何 tool 消息。
        if not isinstance(call_id, str) or not call_id.strip():
            self._pending_call = None
            raise InvestigationError(ErrorCode.INVALID_ACTION, "工具结果缺少 call_id（须非空），拒绝写入回填消息")
        if call_id != pending_id:
            self._pending_call = None
            raise InvestigationError(
                ErrorCode.INVALID_ACTION,
                f"工具结果 call_id 不匹配：期望 {pending_id}，收到 {call_id}；拒绝写入回填消息",
            )
        if not isinstance(payload, dict):
            self._pending_call = None
            raise InvestigationError(ErrorCode.INVALID_ACTION, "工具结果必须是结构化对象，拒绝写入回填消息")
        self.messages.append(
            {
                "role": "tool",
                "tool_call_id": call_id,
                "content": json.dumps(payload, ensure_ascii=False, default=str),
            }
        )
        self._pending_call = None

    def _used_call_ids(self) -> set[str]:
        """消息历史中已经占用的 call_id：assistant 原生 tool_calls 与 tool 回填。"""
        used: set[str] = set()
        for message in self.messages:
            if not isinstance(message, dict):
                continue
            tool_calls = message.get("tool_calls")
            if isinstance(tool_calls, (list, tuple)):
                for item in tool_calls:
                    if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"]:
                        used.add(item["id"])
            tool_call_id = message.get("tool_call_id")
            if isinstance(tool_call_id, str) and tool_call_id:
                used.add(tool_call_id)
        return used


def _call_field(call: Any, key: str) -> Any:
    """读取 CallAction（或测试替身）字段；仅用于回填校验，不改变动作语义。"""
    if isinstance(call, dict):
        return call.get(key)
    return getattr(call, key, None)


def live_model_from_env(transport_factory: Callable[..., Any] | None = None) -> ChatModel:
    """构造一个**默认关闭**的 live 适配器；没有授权时不会发请求。"""

    def _blocked(*_: Any, **__: Any) -> dict[str, Any]:
        raise ModelDisabled("live 模型未授权：未配置供应商 transport", reason_code="not_configured")

    factory = transport_factory or _blocked
    return ChatModel(transport=factory, provider="live", enabled=False)


__all__ = [
    "ChatModel",
    "Model",
    "ModelDisabled",
    "ModelError",
    "ModelIdentityError",
    "ModelReply",
    "ModelRequest",
    "BudgetAwareModelRequest",
    "NATIVE_PROMPT_VERSION_V1",
    "NATIVE_PROMPT_VERSION_V2",
    "NATIVE_PROMPT_VERSION_V3",
    "NATIVE_PROMPT_VERSION_V4",
    "V4Options",
    "NATIVE_PROMPT_VERSIONS",
    "ScriptedModel",
    "action_from_reply",
    "live_model_from_env",
]
