"""SpendGuard 的 MCP 服务层：把审核能力发布给任何 MCP 客户端。

合并自独立项目 SpendKit（2026.12），合并原因：SpendKit 的业务判定是 SpendGuard 的精简复刻，
两套逻辑并存会带来"口径漂移"风险。现在工具直接调用真引擎（15 类异常 + 三套评测）。
"""

from .catalog import DESCRIPTIONS_V0, DESCRIPTIONS_V1, DESCRIPTIONS_V2, build_registry
from .metrics import build_enterprise_metrics_registry
from .protocol import MCP_PROTOCOL_VERSION, RPCError
from .registry import PromptSpec, Registry, ResourceSpec, ToolSpec
from .server import MCPServer

__version__ = "0.2.0"

__all__ = [
    "MCPServer",
    "MCP_PROTOCOL_VERSION",
    "RPCError",
    "Registry",
    "ToolSpec",
    "ResourceSpec",
    "PromptSpec",
    "build_enterprise_metrics_registry",
    "build_registry",
    "DESCRIPTIONS_V0",
    "DESCRIPTIONS_V1",
    "DESCRIPTIONS_V2",
    "__version__",
]
