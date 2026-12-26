"""A03 决策循环：单步执行器 + 有界停止（R3/R5 审查后修订）。

修订要点：
- 模型请求**先计数再发送**：失败、纠正、缓存命中都占用尝试次数（R3）；
- 默认单调时钟（time.monotonic），测试可注入假时钟；每次回包后复核截止与取消；
- 单次超时与总剩余时间取较小值传给 transport；超时不隐式重发，保留已验证事实；
- 事件只记录受限原因码，不保存模型原文；
- 同一用户轮次维护规范化调用键与证据索引：A-B-A 缓存命中复用同一证据号（R5）；
- 用户轮次与工具步数分列，纠正次数独立记录、不会被合法工具调用清零。
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import Any

from .mcp_bridge import InvestigationMCP
from .model import (
    NATIVE_PROMPT_VERSION_V2,
    NATIVE_PROMPT_VERSION_V3,
    BudgetAwareModelRequest,
    Model,
    ModelDisabled,
    ModelError,
    ModelRequest,
    action_from_reply,
)
from .projection import ModelProjector
from .tools import FetchArgs, InspectArgs, LookupArgs, ReadFieldArgs, SearchArgs, TraceArgs
from .types import (
    CallAction,
    EffectKind,
    ErrorCode,
    Evidence,
    FinishAction,
    GapKind,
    InvestigationError,
    NeedInputAction,
    Observation,
    ObservationStatus,
    PendingEffect,
    RunEvent,
    RunState,
    RunStatus,
    StopReason,
    ToolName,
    Transition,
)
from .verify import VerifiedClaim, answer_for_gaps, verify_finish
from .native_v4 import V4, V4Options, incomplete


# 停止文案的单一可信来源：用户可见答案只由受限 cause + 严格受限参数确定性生成；
# 自由文本（异常消息、模型输出、供应商返回）只允许作为受限诊断码，不进入用户可见答案。
STOP_BODY_BY_CAUSE: dict[str, str] = {
    "cancelled": "调查已取消",
    "deadline_elapsed": "超过本轮时间上限",
    "budget_model_calls": "模型请求次数已达上限",
    "budget_tool_calls": "工具调用次数已达上限",
    "deadline_model_timeout": "模型请求超时，已停止且不重发",
    "deadline_model_reply": "模型回包时已超过本轮时间上限",
    "repeated_call": "同一工具与参数重复调用，已给过一次纠正机会",
    "budget_provider": "供应商预算/费用上限已阻断，停止后续发送",
    "model_identity_mismatch": "模型身份未通过核验，已停止后续发送",
}


def _model_protocol_version(model: Any) -> str | None:
    """解析模型可见协议版本（GuardedLiveModel 包装时取 inner）；未知/legacy 返回 None。"""
    seen: set[int] = set()
    current: Any = model
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        version = getattr(current, "protocol_version", None)
        if isinstance(version, str) and version:
            return version
        current = getattr(current, "inner", None)
    return None
DYNAMIC_STOP_CAUSES = frozenset({
    "invalid_output", "denied_live_model", "denied_tool_scope", "unverified_claim",
})
MODEL_ERROR_TYPES = frozenset({
    "RuntimeError", "ModelError", "ModelDisabled", "TimeoutError", "ValueError", "TypeError",
    "KeyError", "OSError", "ConnectionError", "InvestigationError", "Exception", "UnknownError",
})
INVALID_OUTPUT_CODES = frozenset({
    "multiple_tool_calls", "missing_call_id", "duplicate_call_id", "unknown_tool", "invalid_json",
    "text_tool_call", "invalid_action", "unexpected_action", "reserved_argument",
    "invalid_arguments", "call_id_mismatch", "route_violation", "other",
    # v3：DeepSeek 协议适配层的脱敏诊断码（均源自受限常量，不是供应商原文）。
    "protocol_unknown_field", "protocol_invalid_index", "protocol_multiple_calls",
    "protocol_incomplete_call", "final_answer_tool_call",
})
DENIED_LIVE_CODES = frozenset({
    "not_authorized", "not_configured", "local_standin_denied", "provider_unavailable", "unknown",
})
TOOL_NAMES = frozenset(tool.value for tool in ToolName)
_DIAGNOSTIC_RE = re.compile(r"^[a-z0-9_.-]{1,64}$")


def _normalize_stop_param(cause: str, param: dict[str, Any] | None, *,
                          error_type: str | None = None,
                          dynamic_message: str | None = None) -> dict[str, Any]:
    """校验并规范化停止参数；拒绝未知/缺失/多余/越界参数。"""
    if cause in STOP_BODY_BY_CAUSE:
        if param not in (None, {}):
            raise ValueError(f"停止原因 {cause} 不接受参数")
        if error_type is not None or dynamic_message is not None:
            raise ValueError(f"停止原因 {cause} 不接受额外文本")
        return {}
    if cause == "model_error":
        if param is None:
            param = {"error_type": error_type if error_type in MODEL_ERROR_TYPES else "UnknownError"}
        if dynamic_message is not None:
            raise ValueError("model_error 不接受自由文本")
        if not isinstance(param, dict) or set(param) != {"error_type"}:
            raise ValueError("model_error 只接受 error_type 参数")
        value = param.get("error_type")
        if not isinstance(value, str) or value not in MODEL_ERROR_TYPES:
            raise ValueError(f"model_error.error_type 非法：{value!r}")
        return {"error_type": value}
    if cause == "invalid_output":
        if not isinstance(param, dict) or set(param) != {"reason_code"}:
            raise ValueError("invalid_output 只接受 reason_code 参数")
        value = param.get("reason_code")
        if not isinstance(value, str) or value not in INVALID_OUTPUT_CODES:
            raise ValueError(f"invalid_output.reason_code 非法：{value!r}")
        if dynamic_message is not None:
            raise ValueError("invalid_output 不接受自由文本")
        return {"reason_code": value}
    if cause == "denied_live_model":
        if not isinstance(param, dict) or set(param) != {"reason_code"}:
            raise ValueError("denied_live_model 只接受 reason_code 参数")
        value = param.get("reason_code")
        if not isinstance(value, str) or value not in DENIED_LIVE_CODES:
            raise ValueError(f"denied_live_model.reason_code 非法：{value!r}")
        if dynamic_message is not None:
            raise ValueError("denied_live_model 不接受自由文本")
        return {"reason_code": value}
    if cause == "denied_tool_scope":
        if not isinstance(param, dict) or set(param) != {"tool"}:
            raise ValueError("denied_tool_scope 只接受 tool 参数")
        value = param.get("tool")
        if not isinstance(value, str) or value not in TOOL_NAMES:
            raise ValueError(f"denied_tool_scope.tool 非法：{value!r}")
        if dynamic_message is not None:
            raise ValueError("denied_tool_scope 不接受自由文本")
        return {"tool": value}
    if cause == "unverified_claim":
        if param not in (None, {}):
            raise ValueError("unverified_claim 不接受参数")
        if dynamic_message is not None:
            raise ValueError("unverified_claim 不接受自由文本")
        return {}
    raise ValueError(f"未知停止原因：{cause}")


def stop_body(cause: str, *, param: dict[str, Any] | None = None,
              error_type: str | None = None, dynamic_message: str | None = None) -> str:
    """返回停止答案中“调查已停止：”之后的生产端正文（仅由受限参数生成）。"""
    normalized = _normalize_stop_param(cause, param, error_type=error_type,
                                       dynamic_message=dynamic_message)
    if cause in STOP_BODY_BY_CAUSE:
        return STOP_BODY_BY_CAUSE[cause]
    if cause == "model_error":
        return f"模型请求失败：{normalized['error_type']}"
    if cause == "invalid_output":
        return "模型输出不合法，无法继续调查"
    if cause == "denied_live_model":
        return "live 模型不可用，未发送或未获授权"
    if cause == "denied_tool_scope":
        return f"工具不在本次范围：{normalized['tool']}"
    if cause == "unverified_claim":
        return "主张无法通过证据核验，未生成结论"
    raise ValueError(f"未知停止原因：{cause}")


def stop_answer(cause: str, *, param: dict[str, Any] | None = None,
                error_type: str | None = None, dynamic_message: str | None = None) -> str:
    return "调查已停止：" + stop_body(cause, param=param, error_type=error_type,
                                   dynamic_message=dynamic_message)


def stop_diagnostic(value: Any) -> str | None:
    """仅接受短诊断码；拒绝把业务自由文本写入诊断字段。"""
    if value is None:
        return None
    if isinstance(value, str) and _DIAGNOSTIC_RE.fullmatch(value):
        return value
    raise ValueError("停止诊断字段只允许短诊断码")


normalize_stop_param = _normalize_stop_param


_ARG_MODELS = {
    "inspect_report": InspectArgs, "read_field": ReadFieldArgs, "lookup_ledger": LookupArgs,
    "trace_payment": TraceArgs, "search_contract": SearchArgs, "fetch_clause": FetchArgs,
}


def _arguments_error(tool: str, arguments: Any) -> str | None:
    model = _ARG_MODELS.get(tool)
    if model is None or not isinstance(arguments, dict):
        return "工具参数必须是对象"
    try:
        model(**arguments)
    except Exception:  # noqa: BLE001 - 参数错误统一转为受限输出
        return "参数不符合工具契约"
    return None


@dataclass(frozen=True)
class Limits:
    max_model_calls: int = 6
    max_tool_calls: int = 5
    max_ms: int = 45_000
    model_timeout_ms: int = 12_000


@dataclass
class Clock:
    """可注入时钟：默认单调计时；`advance()` 仅供测试模拟耗时。"""

    started: float = field(default_factory=time.monotonic)
    manual_ms: int = 0
    use_performance: bool = False

    @classmethod
    def performance(cls):
        return cls(started=time.perf_counter(), use_performance=True)

    def advance(self, milliseconds: int) -> None:
        self.manual_ms += max(0, int(milliseconds))

    def elapsed_ms(self) -> float:
        now = time.perf_counter() if self.use_performance else time.monotonic()
        real = (now - self.started) * 1000.0
        return max(real, float(self.manual_ms))


@dataclass(frozen=True)
class InvestigationResult:
    state: RunState
    events: tuple[RunEvent, ...]
    answer: str
    claims: tuple[VerifiedClaim, ...]
    gaps: tuple[GapKind, ...]
    stop_reason: StopReason
    abstain: bool
    transcript: tuple[dict[str, Any], ...]
    model_calls: int
    tool_calls: int
    provider: str
    corrections: int = 0

    @property
    def completed(self) -> bool:
        return self.state.status is RunStatus.COMPLETED


class Investigator:
    def __init__(
        self,
        *,
        question: str,
        mcp: InvestigationMCP,
        model: Model,
        limits: Limits | None = None,
        clock: Clock | None = None,
    ) -> None:
        self.question = question
        self.mcp = mcp
        self.model = model
        self.limits = limits or Limits()
        self.clock = clock or Clock()
        self.state = RunState(run_id=mcp.scope.run_id, question=question)
        self.events: list[RunEvent] = []
        self.answer = ""
        self.claims: tuple[VerifiedClaim, ...] = ()
        self.gaps: tuple[GapKind, ...] = ()
        self.stop_reason: StopReason | None = None
        self.abstain = False
        self.model_calls = 0
        self.tool_calls = 0
        self.corrections = 0
        self.correction: str | None = None
        self._correction_used = False
        self.provider = getattr(model, "provider", "unknown")
        self._protocol_version = _model_protocol_version(model)
        self._v4 = self._protocol_version == V4
        if self._v4 and clock is None:
            self.clock = Clock.performance()
        inner = getattr(model, "inner", model)
        self._policy = getattr(inner, "v4", V4Options()) if self._v4 else V4Options()
        self._gate = self._policy.phase_gate and getattr(inner, "resume_context", None) is None
        self._v3 = self._protocol_version in (NATIVE_PROMPT_VERSION_V3, V4)
        if self._v4 and hasattr(mcp, "ctx"):
            mcp.ctx.generic_roles_v2 = self._policy.generic_roles_v2
        self.projector = ModelProjector(
            generic_roles_v2=self._policy.generic_roles_v2,
            include_evidence_meta=(self._protocol_version in {
                NATIVE_PROMPT_VERSION_V2, NATIVE_PROMPT_VERSION_V3, V4}),
            protocol_version=self._protocol_version or NATIVE_PROMPT_VERSION_V2,
        )
        self._cancelled = False
        self._last_key: str | None = None
        self._repeat = 0
        self._seen_call_ids: set[str] = set()
        self._fatal_stop: tuple[StopReason, str, dict[str, Any], str | None] | None = None
        # 仅 v3 使用：记录当前请求是否为最后作答机会、是否声明了工具。
        self._last_request_final = False
        self._last_request_tools_enabled = True

    # ---------------------------------------------------------------- 外部控制

    def cancel(self) -> None:
        self._cancelled = True

    def remaining_ms(self) -> int:
        return max(0, int(self.limits.max_ms - self.clock.elapsed_ms()))

    # ---------------------------------------------------------------- 单步

    def step(self, observation: Observation | None = None) -> Transition:
        if self._cancelled:
            return self._stop(StopReason.CANCELLED, cause="cancelled")
        if self.clock.elapsed_ms() >= self.limits.max_ms:
            return self._stop(StopReason.DEADLINE, cause="deadline_elapsed")
        if self.model_calls >= self.limits.max_model_calls:
            return self._stop(StopReason.BUDGET, cause="budget_model_calls")

        remaining = self.remaining_ms()
        remaining_model_calls = max(0, self.limits.max_model_calls - self.model_calls)
        remaining_tool_calls = max(0, self.limits.max_tool_calls - self.tool_calls)
        final_opportunity = self._v3 and remaining_model_calls == 1
        tools_enabled = (not final_opportunity) and remaining_tool_calls > 0
        if self._v3:
            allowed_tools = tuple(self.mcp.openai_tools) if tools_enabled else ()
            if self._gate:
                allowed_tools = tuple(t for t in allowed_tools if t["function"]["name"] == "inspect_report")
            request: ModelRequest = BudgetAwareModelRequest(
                question=self.question,
                turn=len(self.state.observations),
                observations=self._model_observations(),
                allowed_tools=allowed_tools,
                correction=self.correction,
                timeout_ms=min(self.limits.model_timeout_ms, remaining),
                remaining_ms=remaining,
                remaining_model_calls=remaining_model_calls,
                remaining_tool_calls=remaining_tool_calls,
                final_answer_opportunity=final_opportunity,
            )
        else:
            allowed_tools = tuple(self.mcp.openai_tools)
            tools_enabled = True
            request = ModelRequest(
                question=self.question,
                turn=len(self.state.observations),
                observations=self._model_observations(),
                allowed_tools=allowed_tools,
                correction=self.correction,
                timeout_ms=min(self.limits.model_timeout_ms, remaining),
                remaining_ms=remaining,
            )
        self._last_request_final = final_opportunity
        self._last_request_tools_enabled = tools_enabled
        # 先计数再发送：失败与超时都占用一次尝试（R3）
        self.model_calls += 1
        self._event(
            "model_attempt",
            {"attempt": self.model_calls, "remaining_ms": remaining, "correction": bool(self.correction),
             **({"remaining_model_calls": remaining_model_calls,
                 "remaining_tool_calls": remaining_tool_calls,
                 "final_answer_opportunity": final_opportunity,
                 "tools_enabled": tools_enabled} if self._v3 else {})},
        )
        try:
            reply = self.model.act(request)
        except TimeoutError:
            return self._stop(StopReason.DEADLINE, cause="deadline_model_timeout")
        except ModelDisabled as exc:
            reason_code = getattr(exc, "reason_code", "not_authorized")
            if reason_code not in DENIED_LIVE_CODES:
                reason_code = "unknown"
            return self._stop(StopReason.DENIED, cause="denied_live_model",
                              param={"reason_code": reason_code})
        except Exception as exc:  # noqa: BLE001 - 未知异常只回传受限原因码
            stop_cause = getattr(exc, "stop_cause", None)
            if stop_cause == "budget_provider":
                diagnostic = getattr(exc, "diagnostic", None) or "budget_provider"
                return self._stop(StopReason.BUDGET, cause="budget_provider",
                                  diagnostic=diagnostic)
            if stop_cause == "model_identity_mismatch":
                diagnostic = getattr(exc, "status", None) or "model_identity"
                return self._stop(StopReason.DENIED, cause="model_identity_mismatch",
                                  diagnostic=diagnostic)
            if self._v3 and getattr(exc, "provider_protocol_error", False):
                # R2/B3：协议错误立即以受限码停机，不再给“纠正后再发一次”的隐式重试。
                diagnostic = getattr(exc, "diagnostic", None)
                reason_code = diagnostic if diagnostic in INVALID_OUTPUT_CODES else "other"
                self._event("invalid_output", {"reason_code": reason_code})
                return self._stop(
                    StopReason.INVALID_OUTPUT, cause="invalid_output",
                    param={"reason_code": reason_code}, diagnostic=reason_code,
                )
            if isinstance(exc, (ModelError, InvestigationError)):
                return self._invalid(
                    str(exc), code=getattr(exc, "code", None),
                    diagnostic=getattr(exc, "diagnostic", None),
                )
            error_type = type(exc).__name__
            if error_type not in MODEL_ERROR_TYPES:
                error_type = "UnknownError"
            return self._stop(StopReason.MODEL_ERROR, cause="model_error",
                              param={"error_type": error_type})

        if self._cancelled:
            return self._stop(StopReason.CANCELLED, cause="cancelled")
        if self.clock.elapsed_ms() >= self.limits.max_ms:
            return self._stop(StopReason.DEADLINE, cause="deadline_model_reply")

        try:
            action = action_from_reply(reply, allow_sufficiency=self._policy.sufficiency,
                                       d2=self._policy.sufficiency_prompt_v2,
                                       d3=self._policy.exclusive_finish)
        except InvestigationError as exc:
            return self._invalid(str(exc), code=getattr(exc, "code", None))

        if self._gate and self._last_request_tools_enabled and (
                not isinstance(action, CallAction) or action.name != ToolName.INSPECT_REPORT):
            return self._invalid("应先读取报告", diagnostic="route_violation")
        if isinstance(action, CallAction):
            return self._plan_tool(action)
        if isinstance(action, FinishAction):
            return self._plan_finish(action)
        if isinstance(action, NeedInputAction):
            self.correction = None
            self.gaps = action.missing
            self.answer = answer_for_gaps(action.missing)
            self.stop_reason = StopReason.WAITING_INPUT
            next_state = self._synced().model_copy(
                update={"status": RunStatus.WAITING_INPUT, "stop_reason": StopReason.WAITING_INPUT}
            )
            self._event("need_input", {"missing": [gap.value for gap in action.missing]})
            return Transition(
                next_state=next_state,
                events=tuple(self.events),
                pending_effect=PendingEffect(kind=EffectKind.PERSIST_ANSWER),
            )
        return self._invalid("未知动作类型", code=ErrorCode.INVALID_ACTION)

    # ---------------------------------------------------------------- 计划

    def _plan_tool(self, action: CallAction) -> Transition:
        if self._v3 and self._last_request_final:
            self._event("invalid_output", {"reason_code": "final_answer_tool_call"})
            return self._stop(
                StopReason.INVALID_OUTPUT, cause="invalid_output",
                param={"reason_code": "final_answer_tool_call"},
                diagnostic="final_answer_tool_call",
            )
        if self._v3 and not self._last_request_tools_enabled:
            return self._stop(StopReason.BUDGET, cause="budget_tool_calls")
        allowed = getattr(self.mcp.harness, "allowed", frozenset())
        if action.name.value not in allowed:
            return self._stop(StopReason.DENIED, cause="denied_tool_scope",
                              param={"tool": action.name.value})
        key = f"{action.name.value}:{json.dumps(action.arguments, sort_keys=True, ensure_ascii=False)}"
        if key == self._last_key:
            self._repeat += 1
            if self._repeat >= 2:
                return self._stop(StopReason.REPEATED_CALL, cause="repeated_call")
            # 重复工具提示有独立语义，不消耗用户轮次的纠正配额（R3 复审）
            if self._v4:
                if self._correction_used:
                    return self._stop(StopReason.REPEATED_CALL, cause="repeated_call")
                self._record_correction("刚才已经查过相同内容，请换一个方向或直接结束")
            else:
                self.correction = "刚才已经查过相同内容，请换一个方向或直接结束"
            self._event("duplicate_call_hint", {"tool": action.name.value})
            return self._transition(EffectKind.REQUEST_MODEL)
        call_id = action.call_id
        if not isinstance(call_id, str) or not call_id.strip():
            return self._invalid("原生工具调用缺少 call_id", code=ErrorCode.INVALID_OUTPUT)
        if call_id in self._seen_call_ids:
            return self._invalid("原生工具调用 call_id 重复，不能复用", code=ErrorCode.DUPLICATE_CALL)
        arg_error = _arguments_error(action.name.value, action.arguments)
        if arg_error:
            return self._invalid(f"工具参数不合法：{arg_error}", code=ErrorCode.BAD_ARGUMENT)

        if self.tool_calls >= self.limits.max_tool_calls:
            return self._stop(StopReason.BUDGET, cause="budget_tool_calls")

        self.correction = None
        self._last_key = key
        self._seen_call_ids.add(call_id)
        try:
            self.model.record_call(action)
        except InvestigationError as exc:
            self._seen_call_ids.discard(call_id)
            return self._invalid(str(exc), code=getattr(exc, "code", None))
        self._event("tool_call", {"tool": action.name.value, "call_id": action.call_id})
        effect = PendingEffect(
            kind=EffectKind.EXECUTE_TOOL,
            tool=action.name,
            arguments=action.arguments,
            call_id=action.call_id,
        )
        return Transition(next_state=self._synced(), events=tuple(self.events), pending_effect=effect)

    def _plan_finish(self, action: FinishAction) -> Transition:
        if "sufficiency" in action.model_fields_set and not self._policy.sufficiency:
            return self._invalid("结构化输出不合法")
        insufficient = action.sufficiency == "insufficient"
        contradicted = action.sufficiency == "contradicted"
        if self._policy.sufficiency_prompt_v2:
            from .semantic_v2 import check_finish, excerpts
            visible = self._model_observations()
            bodies = excerpts(visible)
            issue = check_finish(action, self.question, visible, bodies, self._policy.semantic_guard_v2)
            if not issue and self._policy.scope_guard:
                from .semantic_v3 import scope_issue
                issue = scope_issue(action, self.question, bodies)
            review = None
            if not issue and self._policy.related_review:
                from .related import assess
                review = assess(action, visible, bodies, getattr(self.mcp, "ctx", None))
                if review.indexed:
                    self._event("related_review", review.counts())
                issue = review.issue
            self._event("assessment_check", {
                "explicit": "sufficiency" in action.model_fields_set,
                "decision": action.sufficiency if "sufficiency" in action.model_fields_set else None,
                "issue": issue, "background_count": len(action.context_refs),
            })
            if issue:
                if review and review.issue:
                    return self._invalid(review.hint(
                        self.limits.max_model_calls - self.model_calls,
                        self.limits.max_tool_calls - self.tool_calls,
                    ))
                if self._policy.targeted_feedback:
                    from .semantic_v3 import feedback
                    return self._invalid(feedback(issue, self._policy.exclusive_finish))
                return self._invalid("请核对判断字段、证据范围、缺口与主张是否一致，不能依据缺失信息推断")
        if insufficient:
            if any(c.kind.value != "coverage_gap" for c in action.claims):
                return self._invalid("证据不足时不得提交肯定主张，请报告缺口")
            observed = self.state.observations
            gaps = tuple(dict.fromkeys(o.gap for o in observed if o.gap))
            only_summary = observed and all(o.tool == ToolName.INSPECT_REPORT for o in observed)
            if GapKind.NOT_FOUND in action.missing and (
                    not observed or only_summary or (gaps and GapKind.NOT_FOUND not in gaps)):
                return self._invalid("材料缺失或不可用不能当作已查空，请核对实际缺口")
            if not action.missing and observed and (gaps or not only_summary):
                action = action.model_copy(update={"missing": gaps or (GapKind.NOT_FOUND,)})
        if contradicted and (action.missing or not action.claims or
                             any(c.kind.value != "contract_quote" for c in action.claims)):
            return self._invalid("反证须引用本片段的合同原文，不能同时声明缺口")
        result = verify_finish(
            claims=action.claims,
            missing=action.missing,
            evidence=self._evidence_index(),
            dedupe_displays=self._v3,
            explain_gaps=self._v4,
        )
        if not result.ok:
            if self._v3 and self._last_request_final:
                self._event("claim_rejected", {"reason": result.reason[:120]})
                return self._stop(StopReason.UNVERIFIED_CLAIM, cause="unverified_claim")
            if not self._correction_used:
                self._record_correction(f"主张不成立：{result.reason}。请只引用本次调查产生的证据号")
                self._event("claim_rejected", {"reason": result.reason[:120]})
                return self._transition(EffectKind.REQUEST_MODEL)
            return self._stop(StopReason.UNVERIFIED_CLAIM, cause="unverified_claim")

        if self._policy.correct_incomplete and incomplete(action, self.state.observations):
            return self._invalid("请补充已有证据支持的同域阻断发现或覆盖缺口，不要推断未核实的事实")
        self.correction = None
        self.answer = result.answer
        if self._policy.sufficiency:
            self._event("sufficiency", {"decision": action.sufficiency})
            if contradicted:
                self.answer = ("所问条件与条款不符。" + self.answer)[:600]
            elif insufficient and not action.claims:
                self.answer = "现有证据不足以确认所问条件。" + self.answer
        if self._policy.explain_abstention and insufficient:
            from .related import explain
            self.answer = explain(action, result.gaps, bodies, self.question, review)
        elif self._policy.abstention_render_v2 and insufficient:
            from .semantic_v2 import render_abstention
            self.answer = render_abstention(action, result.gaps, bodies)
        self.claims = result.claims
        self.gaps = result.gaps
        self.abstain = result.abstain or insufficient
        self.stop_reason = StopReason.COMPLETED
        self._event(
            "finish",
            {"claims": [claim.kind.value for claim in result.claims], "abstain": self.abstain},
        )
        next_state = self._synced().model_copy(
            update={"status": RunStatus.COMPLETED, "stop_reason": StopReason.COMPLETED}
        )
        return Transition(
            next_state=next_state,
            events=tuple(self.events),
            pending_effect=PendingEffect(kind=EffectKind.PERSIST_ANSWER),
        )

    # ---------------------------------------------------------------- 执行

    def execute(self, effect: PendingEffect) -> Observation | None:
        """执行 pending_effect；派发前检查取消/截止，失败转成带状态的观察。"""
        if effect.kind is not EffectKind.EXECUTE_TOOL or effect.tool is None:
            return None
        if self._cancelled:
            self.stop_reason = self.stop_reason or StopReason.CANCELLED
            return None
        if self.clock.elapsed_ms() >= self.limits.max_ms:
            self.stop_reason = self.stop_reason or StopReason.DEADLINE
            return None
        self.tool_calls += 1
        observation: Observation
        try:
            observation = self.mcp.call(effect.tool.value, **effect.arguments)
        except TimeoutError:
            observation = Observation(tool=effect.tool, status=ObservationStatus.ERROR, message="工具调用超时，未重试")
        except Exception as exc:  # noqa: BLE001 - 工具失败要有界降级
            observation = Observation(
                tool=effect.tool,
                status=ObservationStatus.ERROR,
                message=f"工具调用失败：{type(exc).__name__}",
            )
        self._append_observation(observation)
        if self._gate and observation.tool == ToolName.INSPECT_REPORT and observation.status == ObservationStatus.OK:
            self._gate = False
        payload = self.projector.tool_payload(observation)
        if self._v3:
            payload["turn_budget"] = self._turn_budget_snapshot()
        try:
            self.model.note_tool_result(effect.call_id or "", payload)
        except InvestigationError:
            self._fatal_stop = (
                StopReason.INVALID_OUTPUT, "invalid_output",
                {"reason_code": "call_id_mismatch"}, "call_id_mismatch",
            )
        self._event("tool_result", {"tool": effect.tool.value, "status": observation.status.value})
        return observation

    def _append_observation(self, observation: Observation) -> None:
        """同一用户轮次内按证据号去重：缓存命中复用相同 ID（R5）。"""
        known_evidence = {item.id for item in self.state.evidence}
        new_evidence = tuple(item for item in observation.evidence if item.id not in known_evidence)
        known_aliases = set(self.state.aliases)
        new_aliases = tuple(alias for alias in observation.aliases if alias not in known_aliases)
        self.state = self.state.model_copy(
            update={
                "observations": self.state.observations + (observation,),
                "evidence": self.state.evidence + new_evidence,
                "aliases": self.state.aliases + new_aliases,
                "tool_steps": self.state.tool_steps + 1,
            }
        )

    def _evidence_index(self) -> dict[str, Evidence]:
        return {item.id: item for item in self.state.evidence}

    def _model_observations(self) -> tuple[Observation, ...]:
        """脚本模型与供应商适配器接收**同一份**受限观察（R4）。"""
        return tuple(self.projector.project_observation(observation) for observation in self.state.observations)

    def _turn_budget_snapshot(self) -> dict[str, Any]:
        """给工具回填的“下一次决策”预算快照；仅由服务端计数生成。"""
        remaining_model_calls = max(0, self.limits.max_model_calls - self.model_calls)
        remaining_tool_calls = max(0, self.limits.max_tool_calls - self.tool_calls)
        final_opportunity = remaining_model_calls == 1
        return {
            "remaining_model_calls": remaining_model_calls,
            "remaining_tool_calls": remaining_tool_calls,
            "final_answer_opportunity": final_opportunity,
            "tools_enabled": (not final_opportunity) and remaining_tool_calls > 0,
            "note": "remaining_model_calls 含即将到来的下一次请求",
        }

    # ---------------------------------------------------------------- 驱动

    def run(self) -> InvestigationResult:
        observation: Observation | None = None
        while True:
            transition = self.step(observation)
            kind = transition.pending_effect.kind
            if kind is EffectKind.EXECUTE_TOOL:
                observation = self.execute(transition.pending_effect)
                if self._fatal_stop is not None:
                    reason, cause, param, diagnostic = self._fatal_stop
                    return self._result(self._stop(reason, cause=cause, param=param,
                                                   diagnostic=diagnostic))
                continue
            if kind is EffectKind.REQUEST_MODEL:
                observation = None
                continue
            return self._result(transition)

    def _result(self, transition: Transition) -> InvestigationResult:
        state = transition.next_state
        if state.status is RunStatus.RUNNING:
            state = self._synced().model_copy(
                update={"status": RunStatus.STOPPED, "stop_reason": self.stop_reason or StopReason.INVALID_ACTION}
            )
        return InvestigationResult(
            state=state,
            events=tuple(self.events),
            answer=self.answer,
            claims=self.claims,
            gaps=self.gaps,
            stop_reason=self.stop_reason or StopReason.COMPLETED,
            abstain=self.abstain,
            transcript=tuple(getattr(self.model, "messages", ())),
            model_calls=self.model_calls,
            tool_calls=self.tool_calls,
            provider=self.provider,
            corrections=self.corrections,
        )

    # ---------------------------------------------------------------- 帮助

    def _record_correction(self, message: str) -> None:
        self.correction = message
        self.corrections += 1
        self._correction_used = True

    def _synced(self) -> RunState:
        return self.state.model_copy(
            update={
                "corrections": self.corrections,
                "tool_steps": self.state.tool_steps,
                "attempts": self.model_calls,
            }
        )

    def _transition(self, kind: EffectKind) -> Transition:
        return Transition(
            next_state=self._synced(),
            events=tuple(self.events),
            pending_effect=PendingEffect(kind=kind),
        )

    def _invalid(self, message: str, *, code: ErrorCode | None = None,
                 diagnostic: str | None = None) -> Transition:
        reason_code = self._invalid_reason_code(message, code)
        if diagnostic in INVALID_OUTPUT_CODES:
            reason_code = diagnostic
        if self._v3 and self._last_request_final:
            self._event("invalid_output", {"reason_code": reason_code})
            return self._stop(StopReason.INVALID_OUTPUT, cause="invalid_output",
                              param={"reason_code": reason_code}, diagnostic=reason_code)
        if not self._correction_used:
            self._record_correction(
                f"输出不合法：{message}。只能返回一个原生工具调用，或严格 JSON finish / need_input；纠正机会仅一次"
            )
            self._event("invalid_output", {"reason_code": reason_code})
            return self._transition(EffectKind.REQUEST_MODEL)
        return self._stop(StopReason.INVALID_OUTPUT, cause="invalid_output",
                          param={"reason_code": reason_code}, diagnostic=reason_code)

    @staticmethod
    def _invalid_reason_code(message: str, code: ErrorCode | None) -> str:
        """把内部固定错误分类为受限原因码；不把任意自由文本传入答案或参数。"""
        if code is ErrorCode.UNKNOWN_TOOL:
            return "unknown_tool"
        if "固定路线" in message:
            return "route_violation"
        if code is ErrorCode.DUPLICATE_CALL or "call_id 重复" in message or "重复" in message and "调用" in message:
            return "duplicate_call_id"
        if code is ErrorCode.BAD_ARGUMENT or "参数" in message and ("不合法" in message or "受限" in message):
            return "reserved_argument" if "受限" in message else "invalid_arguments"
        if "缺少 call_id" in message:
            return "missing_call_id"
        if "一次只允许一个原生工具调用" in message or "一次只能一个" in message:
            return "multiple_tool_calls"
        if "普通文本不得触发工具调用" in message:
            return "text_tool_call"
        if "JSON" in message:
            return "invalid_json"
        if "未知动作" in message or "不支持的动作" in message:
            return "unexpected_action"
        if "模型输出不合法" in message or "原生工具调用" in message:
            return "invalid_action"
        return "other"

    def _stop(self, reason: StopReason, *, cause: str, param: dict[str, Any] | None = None,
              diagnostic: str | None = None) -> Transition:
        normalized = _normalize_stop_param(cause, param)
        message = stop_body(cause, param=normalized)
        diagnostic_code = stop_diagnostic(diagnostic)
        self.stop_reason = reason
        self.answer = self.answer or f"调查已停止：{message}"
        payload: dict[str, Any] = {
            "reason": reason.value, "message": message[:200], "cause": cause,
            "param": normalized, "diagnostic": diagnostic_code,
        }
        self._event("stop", payload)
        next_state = self._synced().model_copy(update={"status": RunStatus.STOPPED, "stop_reason": reason})
        return Transition(
            next_state=next_state,
            events=tuple(self.events),
            pending_effect=PendingEffect(kind=EffectKind.NONE),
        )

    def _event(self, kind: str, payload: dict[str, Any]) -> None:
        self.events.append(
            RunEvent(
                run_id=self.state.run_id,
                turn=self.state.turn,
                seq=len(self.events) + 1,
                kind=kind,
                payload=payload,
            )
        )


def run_investigation(
    *,
    question: str,
    mcp: InvestigationMCP,
    model: Model,
    limits: Limits | None = None,
    clock: Clock | None = None,
) -> InvestigationResult:
    return Investigator(question=question, mcp=mcp, model=model, limits=limits, clock=clock).run()


__all__ = [
    "Clock",
    "InvestigationResult",
    "Investigator",
    "Limits",
    "run_investigation",
]
