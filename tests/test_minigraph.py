"""最小状态图引擎的测试：节点顺序、条件边、死循环、检查点。"""

from __future__ import annotations

import pytest

from spendguard.agent.minigraph import END, GraphError, StateGraph


def _linear() -> StateGraph:
    g = StateGraph()
    g.add_node("a", lambda s: {"trace": [*s.get("trace", []), "a"]})
    g.add_node("b", lambda s: {"trace": [*s.get("trace", []), "b"]})
    g.set_entry_point("a")
    g.add_edge("a", "b")
    g.add_edge("b", END)
    return g


def test_linear_graph_runs_in_order() -> None:
    out = _linear().compile().invoke({"trace": []})
    assert out["trace"] == ["a", "b"]


def test_state_is_merged_not_replaced() -> None:
    g = StateGraph()
    g.add_node("a", lambda s: {"x": 1})
    g.add_node("b", lambda s: {"y": 2})
    g.set_entry_point("a")
    g.add_edge("a", "b")
    out = g.compile().invoke({"keep": True})
    assert out["x"] == 1 and out["y"] == 2 and out["keep"] is True


def test_conditional_edges_route_by_key() -> None:
    g = StateGraph()
    g.add_node("start", lambda s: s)
    g.add_node("left", lambda s: {"picked": "left"})
    g.add_node("right", lambda s: {"picked": "right"})
    g.set_entry_point("start")
    g.add_conditional_edges("start", lambda s: s["branch"], {"l": "left", "r": "right"})
    g.add_edge("left", END)
    g.add_edge("right", END)
    assert g.compile().invoke({"branch": "r"})["picked"] == "right"


def test_unmapped_route_raises() -> None:
    g = StateGraph()
    g.add_node("start", lambda s: s)
    g.add_node("only", lambda s: s)
    g.set_entry_point("start")
    g.add_conditional_edges("start", lambda s: "nope", {"x": "only"})
    with pytest.raises(GraphError, match="未映射"):
        g.compile().invoke({})


def test_self_loop_hits_max_steps() -> None:
    g = StateGraph()
    g.add_node("loop", lambda s: s)
    g.set_entry_point("loop")
    g.add_edge("loop", "loop")
    with pytest.raises(GraphError, match="最大步数"):
        g.compile(max_steps=3).invoke({})


def test_checkpointer_sees_each_node() -> None:
    seen: list[tuple[int, str]] = []
    _linear().compile(checkpointer=lambda step, node, st: seen.append((step, node))).invoke({})
    assert seen == [(1, "a"), (2, "b")]


def test_node_must_return_dict() -> None:
    g = StateGraph()
    g.add_node("bad", lambda s: "oops")
    g.set_entry_point("bad")
    with pytest.raises(GraphError, match="必须返回 dict"):
        g.compile().invoke({})


def test_duplicate_node_rejected() -> None:
    g = StateGraph()
    g.add_node("a", lambda s: s)
    with pytest.raises(GraphError, match="重复"):
        g.add_node("a", lambda s: s)


def test_missing_entry_point_rejected() -> None:
    with pytest.raises(GraphError, match="入口"):
        StateGraph().compile()
