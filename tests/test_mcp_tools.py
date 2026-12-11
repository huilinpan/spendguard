"""MCP 工具语义测试：确认工具真的调的是 SpendGuard 引擎，而不是另起一套逻辑。

这组测试是合并的验收标准：如果哪天有人把工具改成用假数据，这里会先红。
"""

from __future__ import annotations

import json

import pytest

from spendguard.mcp.protocol import RPCError
from spendguard.mcp.server import MCPServer
from spendguard.mcp.tools import (
    normalize_money,
    tool_cite_clause,
    tool_list_anomaly_codes,
    tool_normalize_money,
    tool_review_document_set,
)


# ---------------------------------------------------------------- 审核工具


def test_review_returns_real_engine_result() -> None:
    data = tool_review_document_set("W3-M002")
    assert data["can_pay"] is False
    codes = {f["code"] for f in data["findings"]}
    assert "supplier_mismatch" in codes
    assert "amount_mismatch" in codes
    # 引擎给出的依据必须带页码（这是 SpendGuard 与演示版的核心差别）
    assert data["evidence"], "阻断项应当带合同依据"
    assert any(e.get("page") for e in data["evidence"])


def test_review_clean_case_passes() -> None:
    data = tool_review_document_set("W3-N001")
    assert data["can_pay"] is True
    assert data["findings"] == []


def test_review_unknown_case_raises_rpc() -> None:
    with pytest.raises(RPCError) as exc:
        tool_review_document_set("W3-NOPE")
    assert exc.value.code == -32002


def test_review_matches_api_layer() -> None:
    """工具输出必须与审核台 API 一致——两条路径不能漂移。"""
    from spendguard.app import api

    case = api.get_case("W3-M002")
    data = tool_review_document_set("W3-M002")
    assert data["can_pay"] == case["can_pay"]
    assert {f["code"] for f in data["findings"]} == {f["code"] for f in case["findings"] if f["code"] != "normal"}


# ---------------------------------------------------------------- 条款


def test_cite_clause_has_page() -> None:
    data = tool_cite_clause("W3-M002", "3.2")
    assert data["page"] == 4
    assert "付款" in data["text"]
    assert data["kind"] == "payment"


def test_cite_unknown_clause_lists_available() -> None:
    with pytest.raises(RPCError) as exc:
        tool_cite_clause("W3-M002", "9.9")
    assert exc.value.data["available_clauses"]


# ---------------------------------------------------------------- 矩阵


def test_anomaly_codes_cover_matrix() -> None:
    all_codes = tool_list_anomaly_codes()
    blocking = tool_list_anomaly_codes(only_blocking=True)
    assert all_codes["total"] >= 15
    assert blocking["total"] <= all_codes["total"]
    assert all(c["code"] != "normal" for c in all_codes["codes"])
    assert [c["priority"] for c in all_codes["codes"]] == sorted(c["priority"] for c in all_codes["codes"])


# ---------------------------------------------------------------- 金额


@pytest.mark.parametrize(
    "text,expected",
    [
        ("壹万贰仟叁佰肆拾伍元陆角柒分", "12345.67"),
        ("¥1,200.00", "1200.00"),
        ("1.2万元", "12000.00"),
        ("１２３４", "1234.00"),
    ],
)
def test_normalize_money(text: str, expected: str) -> None:
    assert str(normalize_money(text)) == expected


def test_normalize_money_tool_error() -> None:
    with pytest.raises(RPCError):
        tool_normalize_money("不是金额")


# ---------------------------------------------------------------- 协议层


def test_tools_are_read_only() -> None:
    server = MCPServer()
    tools = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
    for tool in tools:
        assert tool["annotations"]["readOnlyHint"] is True


def test_resources_are_served_from_real_data() -> None:
    server = MCPServer()
    case = server.handle(
        {"jsonrpc": "2.0", "id": 1, "method": "resources/read", "params": {"uri": "spendguard://cases/W3-M002"}}
    )
    payload = json.loads(case["result"]["contents"][0]["text"])
    assert payload["case_id"] == "W3-M002"

    listing = server.handle(
        {"jsonrpc": "2.0", "id": 2, "method": "resources/read", "params": {"uri": "spendguard://cases"}}
    )
    rows = json.loads(listing["result"]["contents"][0]["text"])
    assert len(rows) == 150


def test_tool_error_surfaces_as_is_error() -> None:
    server = MCPServer()
    resp = server.handle(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "review_document_set", "arguments": {"case_id": "W3-NOPE"}},
        }
    )
    assert resp["result"]["isError"] is True
    assert "未找到用例" in resp["result"]["content"][0]["text"]
