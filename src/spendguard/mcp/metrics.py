"""企业只读财务指标与受控问答 MCP 工具注册表（SG-13 · V3.0）。

设计边界：
1. 独立于默认公开五单演示 MCPServer()（保持原有 4 个工具不变，零回归风险）。
2. 强绑定已登录企业 Workspace（访客调用直接返回 RPCError 拒绝）。
3. 全部工具标记 readOnlyHint=True，无任何付款、过账、外发或修改制度入口。
"""
from __future__ import annotations

from datetime import date
from typing import Any

from ..app import metrics as metrics_app
from ..app.workspace import WorkspaceError
from .protocol import RPCError
from .registry import Registry, ToolSpec


def _parse_optional_day(raw: str | None) -> date | None:
    if raw is None or raw == "":
        return None
    try:
        parsed = date.fromisoformat(raw)
        if parsed.isoformat() != raw:
            raise ValueError
        return parsed
    except ValueError as exc:
        raise RPCError(-32602, "as_of 须为 YYYY-MM-DD 格式") from exc


def build_enterprise_metrics_registry(space) -> Registry:
    """为已认证企业工作区构建只读财务指标与受控问答 MCP 注册表。"""
    if not getattr(space, "company", ""):
        raise WorkspaceError("企业只读财务 MCP 服务仅限已登录企业", 403)

    reg = Registry()

    def _run_guarded(fn):
        try:
            return fn()
        except WorkspaceError as exc:
            raise RPCError(-32001 if exc.status == 403 else -32002, str(exc)) from exc

    def tool_list_metric_definitions() -> dict[str, Any]:
        return _run_guarded(lambda: metrics_app.list_catalog(space))

    def tool_query_financial_metric(
        metric_id: str,
        as_of: str | None = None,
        horizon_days: int = 7,
        scenario_mode: str = "delayed",
        match_branch: str = "matched",
        partial_ar_amount: str | None = None,
    ) -> dict[str, Any]:
        day = _parse_optional_day(as_of)
        return _run_guarded(
            lambda: metrics_app.query_metric_view(
                space,
                metric_id=metric_id,  # type: ignore[arg-type]
                as_of=day,
                horizon_days=horizon_days,
                scenario_mode=scenario_mode,
                match_branch=match_branch,
                partial_ar_amount=partial_ar_amount,
            )
        )

    def tool_ask_financial_question(
        question: str,
        as_of: str | None = None,
        horizon_days: int = 7,
        scenario_mode: str = "delayed",
        match_branch: str = "matched",
    ) -> dict[str, Any]:
        day = _parse_optional_day(as_of)
        return _run_guarded(
            lambda: metrics_app.ask_controlled_question(
                space,
                question=question,
                as_of=day,
                horizon_days=horizon_days,
                scenario_mode=scenario_mode,
                match_branch=match_branch,
            )
        )

    reg.add_tool(
        ToolSpec(
            name="list_metric_definitions",
            title="只读财务指标目录",
            description="列出当前企业已授权的只读财务指标定义、公式与口径边界。",
            input_schema={"type": "object", "properties": {}, "required": [], "additionalProperties": False},
            handler=tool_list_metric_definitions,
        )
    )
    reg.add_tool(
        ToolSpec(
            name="query_financial_metric",
            title="查询只读财务指标",
            description="按企业权限、截止日期和窗口查询单条只读财务指标，返回账本版本戳及可逐项重算明细。",
            input_schema={
                "type": "object",
                "properties": {
                    "metric_id": {
                        "type": "string",
                        "enum": [m.metric_id for m in metrics_app.METRIC_CATALOG],
                    },
                    "as_of": {"type": "string", "description": "截止日期 YYYY-MM-DD"},
                    "horizon_days": {"type": "integer", "minimum": 1, "maximum": 90},
                    "scenario_mode": {"type": "string", "enum": ["full", "partial", "delayed"]},
                    "match_branch": {"type": "string", "enum": ["matched", "unrelated"]},
                    "partial_ar_amount": {"type": "string", "description": "部分回款假设金额字符串"},
                },
                "required": ["metric_id"],
                "additionalProperties": False,
            },
            handler=tool_query_financial_metric,
        )
    )
    reg.add_tool(
        ToolSpec(
            name="ask_financial_question",
            title="受控只读财务问答",
            description="将自然语言问题按规则路由到只读财务指标层，返回逐项重算后的解释与版本戳；拒绝写操作与无依据利润推算。",
            input_schema={
                "type": "object",
                "properties": {
                    "question": {"type": "string", "minLength": 1, "maxLength": 500},
                    "as_of": {"type": "string", "description": "截止日期 YYYY-MM-DD"},
                    "horizon_days": {"type": "integer", "minimum": 1, "maximum": 90},
                    "scenario_mode": {"type": "string", "enum": ["full", "partial", "delayed"]},
                    "match_branch": {"type": "string", "enum": ["matched", "unrelated"]},
                },
                "required": ["question"],
                "additionalProperties": False,
            },
            handler=tool_ask_financial_question,
        )
    )
    return reg


__all__ = ["build_enterprise_metrics_registry"]
