"""Harness 测试：白名单、预算、幂等、审计。

这四条是 W2 的"治理"验收点——模型能不能被约束住，全看这里。
"""

from __future__ import annotations

import pytest

from spendguard.agent.harness import (
    Budget,
    BudgetExceeded,
    Harness,
    ToolDenied,
    ToolFailed,
    ToolRegistry,
    ToolSpec,
)


def _registry() -> ToolRegistry:
    reg = ToolRegistry()
    calls = {"n": 0}

    def echo(value: str) -> str:
        calls["n"] += 1
        return f"echo:{value}"

    def boom() -> str:
        raise RuntimeError("外部服务挂了")

    reg.register(ToolSpec("echo", "回显"), echo)
    reg.register(ToolSpec("boom", "必失败"), boom)
    reg.register(ToolSpec("secret", "高权限工具", read_only=False), lambda: "classified")
    return reg


def test_allowed_tool_executes_and_is_audited() -> None:
    h = Harness(_registry(), allowed=frozenset({"echo"}))
    assert h.call("echo", value="a") == "echo:a"
    assert len(h.records) == 1
    assert h.records[0].ok and not h.records[0].cached
    assert h.budget.calls == 1


def test_tool_not_in_whitelist_denied_before_registry_lookup() -> None:
    """白名单先于注册表：对未授权工具不泄漏"是否注册"这一信息。"""
    h = Harness(_registry(), allowed=frozenset({"echo"}))
    with pytest.raises(ToolDenied, match="无权"):
        h.call("nope")


def test_tool_outside_whitelist_denied_and_audited() -> None:
    h = Harness(_registry(), allowed=frozenset({"echo"}))
    with pytest.raises(ToolDenied, match="无权"):
        h.call("secret")
    assert len(h.records) == 1
    assert h.records[0].ok is False
    assert h.records[0].error == "denied"


def test_whitelist_with_unknown_tool_rejected_at_construction() -> None:
    with pytest.raises(ToolDenied, match="未注册"):
        Harness(_registry(), allowed=frozenset({"echo", "ghost"}))


def test_budget_exhausted_raises_and_audits() -> None:
    h = Harness(_registry(), allowed=frozenset({"echo"}), budget=Budget(max_calls=1))
    h.call("echo", value="a")
    with pytest.raises(BudgetExceeded, match="上限"):
        h.call("echo", value="b")
    assert h.records[-1].error == "budget"
    assert h.budget.calls == 1


def test_idempotent_same_args_hits_cache() -> None:
    h = Harness(_registry(), allowed=frozenset({"echo"}))
    a = h.call("echo", value="x")
    b = h.call("echo", value="x")
    assert a == b
    assert h.budget.calls == 1, "同参调用只应真正执行一次"
    assert h.records[-1].cached is True


def test_different_args_not_cached() -> None:
    h = Harness(_registry(), allowed=frozenset({"echo"}))
    h.call("echo", value="x")
    h.call("echo", value="y")
    assert h.budget.calls == 2


def test_tool_failure_wrapped_and_audited() -> None:
    h = Harness(_registry(), allowed=frozenset({"boom"}))
    with pytest.raises(ToolFailed, match="执行失败"):
        h.call("boom")
    assert h.records[-1].ok is False
    assert "外部服务挂了" in (h.records[-1].error or "")


def test_audit_sequence_is_monotonic() -> None:
    h = Harness(_registry(), allowed=frozenset({"echo"}))
    for i in range(3):
        h.call("echo", value=str(i))
    assert [r.seq for r in h.records] == [1, 2, 3]
