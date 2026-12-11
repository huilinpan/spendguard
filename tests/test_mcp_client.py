"""客户端与工具循环测试：协议往返、schema 转换、决策与执行。"""

from __future__ import annotations

import json

import pytest

from spendguard.mcp.client import InProcessTransport, MCPClient, MCPClientError
from spendguard.mcp.server import MCPServer
from spendguard.mcp.toolagent import AgentLoop, ModelReply, ScriptedModel, ToolCall, to_openai_tools


def _client() -> MCPClient:
    return MCPClient(InProcessTransport(MCPServer()))


# ---------------------------------------------------------------- 协议往返


def test_initialize_handshake() -> None:
    client = _client()
    info = client.initialize()
    assert info["serverInfo"]["name"] == "spendguard"
    assert "tools" in info["capabilities"]


def test_list_tools_roundtrip() -> None:
    client = _client()
    client.initialize()
    tools = client.list_tools()
    assert len(tools) == 4
    assert {t["name"] for t in tools} == {
        "review_document_set",
        "cite_clause",
        "list_anomaly_codes",
        "normalize_money",
    }


def test_call_tool_returns_structured() -> None:
    client = _client()
    client.initialize()
    result = client.call_tool("review_document_set", {"case_id": "W3-N001"})
    assert result["structuredContent"]["can_pay"] is True


def test_protocol_error_raises_client_error() -> None:
    client = _client()
    client.initialize()
    with pytest.raises(MCPClientError) as exc:
        client.call_tool("nope", {})
    assert exc.value.code == -32602


def test_read_resource_and_prompt() -> None:
    client = _client()
    client.initialize()
    assert "code" in client.read_resource("spendguard://matrix")
    assert "W3-M002" in client.get_prompt("review_document_set", {"case_id": "W3-M002"})


# ---------------------------------------------------------------- schema 转换


def test_to_openai_tools_shape() -> None:
    client = _client()
    client.initialize()
    converted = to_openai_tools(client.list_tools())
    assert len(converted) == 4
    first = converted[0]
    assert first["type"] == "function"
    assert set(first["function"]) == {"name", "description", "parameters"}
    assert first["function"]["parameters"]["type"] == "object"


# ---------------------------------------------------------------- 循环


def test_decide_returns_tool_call() -> None:
    client = _client()
    client.initialize()
    model = ScriptedModel([ModelReply(tool_calls=(ToolCall("review_document_set", {"case_id": "W3-N001"}),))])
    reply = AgentLoop(client=client, model=model).decide("W3-N001 能付吗")
    assert reply.tool_calls[0].name == "review_document_set"


def test_ask_executes_tool_then_answers() -> None:
    client = _client()
    client.initialize()
    model = ScriptedModel(
        [
            ModelReply(tool_calls=(ToolCall("review_document_set", {"case_id": "W3-M002"}),)),
            ModelReply(text="不能付，有 6 项问题。"),
        ]
    )
    out = AgentLoop(client=client, model=model).ask("W3-M002 能付吗")
    assert out["answer"].startswith("不能付")
    assert out["trace"][0]["tool"] == "review_document_set"
    assert out["steps"] == 1


def test_tool_errors_are_fed_back_not_raised() -> None:
    """工具报错要回填给模型（isError），而不是让循环崩掉。"""
    client = _client()
    client.initialize()
    model = ScriptedModel(
        [
            ModelReply(tool_calls=(ToolCall("review_document_set", {"case_id": "NOPE"}),)),
            ModelReply(text="案件不存在，请确认编号。"),
        ]
    )
    out = AgentLoop(client=client, model=model).ask("NOPE 能付吗")
    assert out["trace"][0]["is_error"] is True
    assert "不存在" in out["answer"]


def test_max_steps_guard() -> None:
    client = _client()
    client.initialize()
    loop_reply = ModelReply(tool_calls=(ToolCall("review_document_set", {"case_id": "W3-N001"}),))
    model = ScriptedModel([loop_reply] * 5)
    out = AgentLoop(client=client, model=model, max_steps=2).ask("一直调工具")
    assert "最大步数" in out["answer"]


def test_client_is_reusable_across_calls() -> None:
    client = _client()
    client.initialize()
    for _ in range(3):
        assert client.call_tool("normalize_money", {"text": "1,200元"})["structuredContent"]["amount"] == "1200.00"


# ---------------------------------------------------------------- 模型配置


def test_providers_are_openai_compatible() -> None:
    from spendguard.mcp.toolagent import PROVIDERS

    for name, cfg in PROVIDERS.items():
        assert cfg.name == name
        assert cfg.base_url.startswith("https://")
        assert not cfg.base_url.endswith("/chat/completions"), "base_url 只到版本前缀"
        assert cfg.model and cfg.key_envs


def test_build_model_reads_env(monkeypatch) -> None:
    from spendguard.mcp.toolagent import build_model

    monkeypatch.setenv("ZHIPU_API_KEY", "fake-key")
    model = build_model("glm")
    assert model.available() is True
    assert model.name == "glm-5.4"


def test_build_model_without_key_is_unavailable(monkeypatch) -> None:
    from spendguard.mcp.toolagent import PROVIDERS, build_model

    for env in PROVIDERS["glm"].key_envs:
        monkeypatch.delenv(env, raising=False)
    assert build_model("glm").available() is False


def test_unknown_provider_raises() -> None:
    import pytest

    from spendguard.mcp.toolagent import build_model

    with pytest.raises(ValueError):
        build_model("nope")