"""DeepSeek 非流式 Chat Completions 的隔离协议适配（默认不联网）。

只处理真实实验已经观察到、且不改变语义的供应商附加元数据：

* 单个合法函数调用上的整数 ``index=0``（位置元数据，不是调用内容）；
* ``reasoning_content``（不进入轨迹，不留副本）。

核心 ``_native_action`` 仍然严格拒绝 index/未知字段；只有经过本适配器、确认结构完整
后才归一化。多调用、非零/非整数 index、未知字段、缺失/重复 ID、错误参数、自然语言与
工具调用混写均显式拒绝。这里不保存原始供应商响应、不读取密钥、不发起网络。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from .types import ErrorCode, InvestigationError

_ALLOWED_RESPONSE_KEYS = frozenset({
    "id", "object", "created", "model", "choices", "usage", "system_fingerprint",
})
_ALLOWED_CHOICE_KEYS = frozenset({"index", "message", "finish_reason", "logprobs"})
_ALLOWED_MESSAGE_KEYS = frozenset({"role", "content", "tool_calls", "reasoning_content"})
_ALLOWED_CALL_KEYS = frozenset({"id", "type", "function", "index"})
_ALLOWED_FUNCTION_KEYS = frozenset({"name", "arguments"})


class DeepSeekProtocolError(InvestigationError):
    """DeepSeek 响应结构错误；诊断只带受限短码，不含原始响应内容。"""

    def __init__(self, message: str, *, diagnostic: str = "invalid_action") -> None:
        super().__init__(ErrorCode.INVALID_OUTPUT, message, diagnostic=diagnostic)


def _err(message: str, diagnostic: str) -> DeepSeekProtocolError:
    return DeepSeekProtocolError(message, diagnostic=diagnostic)


def validated_usage_tokens(usage: Any) -> tuple[int, int] | None:
    """独立于 choices/tool_calls 校验用量；缺失、布尔、负数或 total 矛盾均不接受。"""
    if not isinstance(usage, dict):
        return None
    raw_in = usage.get("prompt_tokens", usage.get("input_tokens"))
    raw_out = usage.get("completion_tokens", usage.get("output_tokens"))
    if (isinstance(raw_in, bool) or not isinstance(raw_in, int) or raw_in < 0
            or isinstance(raw_out, bool) or not isinstance(raw_out, int) or raw_out < 0):
        return None
    total = usage.get("total_tokens")
    if total is not None and (isinstance(total, bool) or not isinstance(total, int)
                              or total != raw_in + raw_out):
        return None
    return raw_in, raw_out


def normalized_usage_dict(tokens: tuple[int, int]) -> dict[str, int]:
    raw_in, raw_out = tokens
    return {"prompt_tokens": raw_in, "completion_tokens": raw_out,
            "total_tokens": raw_in + raw_out}


def _complete_call_shape(call: dict[str, Any]) -> bool:
    call_id = call.get("id")
    function = call.get("function")
    return (
        isinstance(call_id, str) and bool(call_id.strip())
        and call.get("type") == "function"
        and isinstance(function, dict)
        and set(function) == _ALLOWED_FUNCTION_KEYS
        and isinstance(function.get("name"), str) and bool(function["name"].strip())
        and isinstance(function.get("arguments"), str)
    )


def _normalize_with_meta(response: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    if not isinstance(response, dict):
        raise _err("DeepSeek 响应必须是对象", "invalid_action")
    if set(response) - _ALLOWED_RESPONSE_KEYS:
        raise _err("DeepSeek 响应顶层包含未知字段", "protocol_unknown_field")
    choices = response.get("choices")
    if not isinstance(choices, list) or len(choices) != 1:
        raise _err("DeepSeek 响应 choices 必须恰好一项", "invalid_action")
    choice = choices[0]
    if not isinstance(choice, dict):
        raise _err("DeepSeek 响应 choice 结构非法", "invalid_action")
    if set(choice) - _ALLOWED_CHOICE_KEYS:
        raise _err("DeepSeek 响应 choice 包含未知字段", "protocol_unknown_field")
    message = choice.get("message")
    if not isinstance(message, dict):
        raise _err("DeepSeek 响应缺少消息对象", "invalid_action")
    if set(message) - _ALLOWED_MESSAGE_KEYS:
        raise _err("DeepSeek 响应消息包含未知字段", "protocol_unknown_field")

    cleaned_message = dict(message)
    removed_index = 0
    dropped_reasoning = 0
    if "reasoning_content" in cleaned_message:
        reasoning = cleaned_message["reasoning_content"]
        if reasoning is not None and not isinstance(reasoning, str):
            raise _err("DeepSeek reasoning_content 类型非法", "protocol_unknown_field")
        # 只丢内容，不保留副本、长度、摘要或日志。
        del cleaned_message["reasoning_content"]
        dropped_reasoning = 1

    if "tool_calls" in cleaned_message:
        calls = cleaned_message["tool_calls"]
        if not isinstance(calls, list) or len(calls) != 1:
            raise _err("一次只允许一个原生工具调用", "protocol_multiple_calls")
        call = calls[0]
        if not isinstance(call, dict):
            raise _err("DeepSeek 工具调用结构非法", "protocol_incomplete_call")
        if set(call) - _ALLOWED_CALL_KEYS:
            raise _err("DeepSeek 工具调用包含未知字段", "protocol_unknown_field")
        if "index" in call:
            index = call.get("index")
            if isinstance(index, bool) or not isinstance(index, int) or index != 0:
                raise _err("DeepSeek 单工具调用 index 只能为整数 0", "protocol_invalid_index")
            if not _complete_call_shape(call):
                raise _err("DeepSeek 工具调用结构不完整，拒绝去除 index", "protocol_incomplete_call")
            normalized_call = {key: value for key, value in call.items() if key != "index"}
            cleaned_message["tool_calls"] = [normalized_call]
            removed_index = 1
        else:
            # 无 index 的合法消息保持原样交给核心；结构是否完整仍由核心严格校验。
            cleaned_message["tool_calls"] = list(calls)

    cleaned_choice = dict(choice)
    cleaned_choice["message"] = cleaned_message
    cleaned_response = dict(response)
    cleaned_response["choices"] = [cleaned_choice]
    return cleaned_response, {
        "removed_index_metadata": removed_index,
        "dropped_reasoning_fields": dropped_reasoning,
    }


def normalize_deepseek_response(response: Any) -> dict[str, Any]:
    """返回归一化副本；不修改原对象、不保存原文，只剥离已观察的非语义元数据。"""
    return _normalize_with_meta(response)[0]


@dataclass
class DeepSeekResponseAdapter:
    """包装已有 transport，在 ChatModel 解析之前运行 DeepSeek 归一化。

    这是纯进程内包装器，不创建连接、不读密钥、不重试、不打日志；调用方只能注入
    假 transport 或已显式授权的真实 transport。
    """

    inner: Callable[..., dict[str, Any]]
    removed_index_metadata: int = 0
    dropped_reasoning_fields: int = 0
    normalized_responses: int = 0

    def __call__(self, messages: Any, tools: Any, **kwargs: Any) -> dict[str, Any]:
        raw = self.inner(messages, tools, **kwargs)
        try:
            normalized, meta = _normalize_with_meta(raw)
        except DeepSeekProtocolError as exc:
            # 先于严格动作解析独立提取 usage；合法用量即便动作非法也必须可结算。
            tokens = validated_usage_tokens(raw.get("usage") if isinstance(raw, dict) else None)
            if tokens is not None:
                exc.usage = normalized_usage_dict(tokens)
            if isinstance(raw, dict) and isinstance(raw.get("model"), str) and raw["model"].strip():
                exc.declared_model = raw["model"]
            exc.provider_protocol_error = True
            raise
        self.normalized_responses += 1
        self.removed_index_metadata += int(meta["removed_index_metadata"])
        self.dropped_reasoning_fields += int(meta["dropped_reasoning_fields"])
        return normalized


__all__ = [
    "DeepSeekProtocolError",
    "DeepSeekResponseAdapter",
    "normalize_deepseek_response",
    "validated_usage_tokens",
    "normalized_usage_dict",
]
