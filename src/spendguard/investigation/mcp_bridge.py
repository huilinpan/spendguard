"""进程内 MCP 桥：把调查工具接到 Harness 的唯一执行链上。

链路（docs/agent-upgrade/02 原文）：

    选定调用 → 参数模型 → Harness.call → MCPClient.call_tool
             → tools/call → 绑定范围的 handler → structuredContent → Observation

这里刻意不做两件事：
1. 不直接调用 Python handler —— 测试断言必须看到 initialize / tools/list / tools/call；
2. 不把 Scope 交给模型 —— 工具闭包持有它，模型只看到脱敏观察。

旧 `mcp/catalog.py` 的四个工具保持原样，本模块不修改全局注册表。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable

from ..agent.harness import Budget, Harness, ToolDenied, ToolFailed
from ..agent.harness import ToolRegistry as HarnessToolRegistry
from ..agent.harness import ToolSpec as HarnessToolSpec
from ..mcp.client import InProcessTransport, MCPClient, Transport
from ..mcp.server import MCPServer
from ..mcp.toolagent import to_openai_tools
from .model import NATIVE_PROMPT_VERSION_V2
from .source import ContractAttachment, ContractDocument
from .tools import ReportSource, ToolContext, build_registry, describe_tools
from .types import ErrorCode, InvestigationError, Observation, Scope, ToolName


@dataclass
class RecordingTransport:
    """记录真实 JSON-RPC 往返，供测试断言"确实走了 MCP"。"""

    inner: Transport
    messages: list[dict[str, Any]] = field(default_factory=list)

    def send(self, message: dict[str, Any]) -> dict[str, Any]:
        self.messages.append(message)
        return self.inner.send(message)

    def close(self) -> None:
        self.inner.close()

    def methods(self) -> list[str]:
        return [message.get("method", "") for message in self.messages if message.get("method")]


@dataclass
class InvestigationMCP:
    """一次调查范围的 MCP 客户端 + Harness（两者一一对应）。"""

    scope: Scope
    source: ReportSource
    protocol_version: str = NATIVE_PROMPT_VERSION_V2
    evidence_seq_start: int = 0
    contract: ContractAttachment | None = None
    contract_document: ContractDocument | None = None
    observer: Any | None = None
    budget: Budget = field(default_factory=lambda: Budget(max_calls=5, max_tokens=2000))

    def __post_init__(self) -> None:
        if isinstance(self.evidence_seq_start, bool) or not isinstance(self.evidence_seq_start, int) \
                or self.evidence_seq_start < 0:
            raise ValueError("evidence_seq_start 必须是非负整数")
        self.ctx = ToolContext(
            scope=self.scope, source=self.source, contract_attachment=self.contract,
            contract_document=self.contract_document, protocol_version=self.protocol_version,
        )
        self.ctx.evidence_seq = self.evidence_seq_start
        self.registry = build_registry(self.ctx)
        self.server = MCPServer(
            registry=self.registry,
            name="spendguard-investigation",
            server_version="0.1.0",
            instructions="只读支出调查工具：报告、字段、固定版本账本。没有写操作。",
        )
        self.transport = RecordingTransport(InProcessTransport(self.server))
        self.client = MCPClient(self.transport)
        self.server_info = self.client.initialize()
        self.mcp_tools = self.client.list_tools()
        self.tool_names = tuple(tool["name"] for tool in self.mcp_tools)

        declared = {tool.value if hasattr(tool, "value") else str(tool) for tool in self.scope.allowed_tools}
        unknown = declared - set(self.tool_names)
        if unknown:
            raise InvestigationError(ErrorCode.UNKNOWN_TOOL, f"范围声明了未实现的工具：{sorted(unknown)}")
        # R6：显式空集合表示无权限，绝不展开为全部工具；授权必须由受信任的服务端显式传入。
        allowed = frozenset(declared)

        harness_registry = HarnessToolRegistry()
        for tool in self.mcp_tools:
            name = tool["name"]
            harness_registry.register(
                HarnessToolSpec(name=name, description=tool.get("description", ""), read_only=True),
                self._invoker(name),
            )
        self.harness = Harness(registry=harness_registry, allowed=allowed, budget=self.budget)
        # 工具发现 / 模型声明 / 执行入口使用同一交集
        self.openai_tools = [
            tool for tool in to_openai_tools(self.mcp_tools) if tool["function"]["name"] in allowed
        ]

    # ---------------------------------------------------------------- 执行

    def _invoker(self, name: str) -> Callable[..., Observation]:
        def invoke(**kwargs: Any) -> Observation:
            reply = self.client.call_tool(name, kwargs)
            if reply.get("isError"):
                detail = (reply.get("structuredContent") or {}).get("error") or "工具返回业务错误"
                raise ToolFailed(str(detail))
            structured = reply.get("structuredContent")
            if not isinstance(structured, dict):
                raise ToolFailed("工具未返回结构化结果")
            return Observation.model_validate(structured)

        return invoke

    def call(self, name: str, **arguments: Any) -> Observation:
        """唯一执行入口：Harness 负责白名单 / 预算 / 缓存 / 审计。

        fetch_clause 的状态会随检索签发变化，禁止缓存其结果（A04 复审）；
        附件解析完成后释放桥接对象持有的原始字节引用。
        """
        self.observe("tool_started", {"tool": name})
        started = time.perf_counter()
        try:
            observation = self.harness.call(name, use_cache=name != "fetch_clause", **arguments)
        except Exception:
            self.observe("tool_finished", {"tool": name, "status": "error", "refs": [],
                                           "elapsed_ms": int((time.perf_counter() - started) * 1000)})
            raise
        else:
            self.observe("tool_finished", {
                "tool": name, "status": observation.status.value,
                "refs": [item.id for item in observation.evidence],
                "elapsed_ms": int((time.perf_counter() - started) * 1000),
            })
            return observation
        finally:
            if self.ctx.contract_attachment is None and self.contract is not None:
                self.contract = None

    def observe(self, kind: str, payload: dict[str, Any]) -> None:
        if self.observer is not None:
            try:
                self.observer(kind, payload)
            except Exception:  # noqa: BLE001 - 观测不得影响工具执行
                pass

    def call_raw(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """绕过 Harness 的协议层调用，仅用于测试错误语义。"""
        return self.client.call_tool(name, arguments)

    def close(self) -> None:
        self.client.close()

    # ---------------------------------------------------------------- 视图

    def allowed_names(self) -> frozenset[str]:
        return frozenset(self.harness.allowed)

    def descriptions(self) -> dict[str, str]:
        return describe_tools()


__all__ = ["InvestigationMCP", "RecordingTransport", "ToolDenied", "ToolFailed"]
