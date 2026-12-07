"""最小状态图引擎：API 与 LangGraph 对齐，便于将来无缝切换。

为什么自己写：
- 当前环境装不上 langgraph（pip 被沙箱拦、AGENTS #7 要求新增依赖先获批）；
- W2 的目标是**先证明链路和治理**，不是证明会调框架。

对齐的部分：`StateGraph` / `add_node` / `add_edge` / `add_conditional_edges` /
`set_entry_point` / `compile` / `invoke`，节点签名 `(state: dict) -> dict`（返回增量合并）。

不做的部分：并行 Send、子图、人在环 interrupt —— W2 用不到，等换真 LangGraph 时再开。
"""

from __future__ import annotations

from typing import Any, Callable, Protocol

END = "__end__"
START = "__start__"

NodeFn = Callable[[dict[str, Any]], dict[str, Any]]
RouterFn = Callable[[dict[str, Any]], str]


class Checkpointer(Protocol):
    def __call__(self, step: int, node: str, state: dict[str, Any]) -> None: ...


class GraphError(RuntimeError):
    pass


class StateGraph:
    def __init__(self) -> None:
        self._nodes: dict[str, NodeFn] = {}
        self._edges: dict[str, str] = {}
        self._conditional: dict[str, tuple[RouterFn, dict[str, str] | None]] = {}
        self._entry: str | None = None

    def add_node(self, name: str, fn: NodeFn) -> None:
        if name in {START, END}:
            raise GraphError(f"节点名 {name} 是保留字")
        if name in self._nodes:
            raise GraphError(f"节点重复注册：{name}")
        self._nodes[name] = fn

    def add_edge(self, src: str, dst: str) -> None:
        self._edges[src] = dst

    def add_conditional_edges(self, src: str, router: RouterFn, mapping: dict[str, str] | None = None) -> None:
        self._conditional[src] = (router, mapping)

    def set_entry_point(self, name: str) -> None:
        if name not in self._nodes:
            raise GraphError(f"入口节点未注册：{name}")
        self._entry = name

    def compile(self, checkpointer: Checkpointer | None = None, max_steps: int = 50) -> "CompiledGraph":
        if self._entry is None:
            raise GraphError("未设置入口节点")
        return CompiledGraph(self, checkpointer, max_steps)


class CompiledGraph:
    def __init__(self, g: StateGraph, checkpointer: Checkpointer | None, max_steps: int) -> None:
        self._g = g
        self._checkpointer = checkpointer
        self._max_steps = max_steps

    def invoke(self, state: dict[str, Any]) -> dict[str, Any]:
        current = self._g._entry
        out: dict[str, Any] = dict(state)
        for step in range(1, self._max_steps + 1):
            if current is None or current == END:
                return out
            fn = self._g._nodes.get(current)
            if fn is None:
                raise GraphError(f"未知节点：{current}")
            update = fn(out) or {}
            if not isinstance(update, dict):
                raise GraphError(f"节点 {current} 必须返回 dict，收到 {type(update).__name__}")
            out = {**out, **update}
            out.setdefault("steps", [])
            if self._checkpointer is not None:
                self._checkpointer(step, current, out)
            current = self._next(current, out)
        raise GraphError(f"超过最大步数 {self._max_steps}，疑似死循环")

    def _next(self, node: str, state: dict[str, Any]) -> str | None:
        if node in self._g._conditional:
            router, mapping = self._g._conditional[node]
            key = router(state)
            if mapping:
                if key not in mapping:
                    raise GraphError(f"路由 {node} 返回未映射的分支：{key}")
                return mapping[key]
            return key
        return self._g._edges.get(node, END)
