"""取证 Agent：状态图 + 工具治理（W2）。"""

from .graph import build_graph, run_case
from .harness import (
    AuditRecord,
    Budget,
    BudgetExceeded,
    Harness,
    ToolDenied,
    ToolFailed,
    ToolRegistry,
    ToolSpec,
)
from .llm import DeepSeekLLM, LLMClient, LLMResponse, NullLLM, ScriptedLLM, default_client
from .minigraph import END, CompiledGraph, StateGraph
from .narrate import Narrative, build_prompt, check_text, narrate
from .report import render_narrative
from .state import AgentResult, AgentState, Evidence
from .tools import AUDIT_FLOW_TOOLS, build_registry

__all__ = [
    "AUDIT_FLOW_TOOLS",
    "AgentResult",
    "AgentState",
    "AuditRecord",
    "Budget",
    "BudgetExceeded",
    "CompiledGraph",
    "DeepSeekLLM",
    "END",
    "Evidence",
    "Harness",
    "LLMClient",
    "LLMResponse",
    "Narrative",
    "NullLLM",
    "ScriptedLLM",
    "StateGraph",
    "ToolDenied",
    "ToolFailed",
    "ToolRegistry",
    "ToolSpec",
    "build_graph",
    "build_prompt",
    "build_registry",
    "check_text",
    "default_client",
    "narrate",
    "render_narrative",
    "run_case",
]
