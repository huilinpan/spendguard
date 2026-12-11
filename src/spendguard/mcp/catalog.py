"""MCP 工具目录：三个只读工具 + 三个资源 + 一个提示词。

三档描述保留（v0 空 / v1 名词解释 / v2 使用说明），用于 `bench/mcp_eval` 的对照实验。
合并后工具从 6 个减到 3 个：删掉了原来的 `check_budget` 与 `verify_invoice`——
它们的底层是演示假数据，合并到真项目后没有真实数据源，留着反而会在面试里被问穿。
"""

from __future__ import annotations

import json
from typing import Any

from .registry import PromptSpec, Registry, ResourceSpec, ToolSpec
from .tools import (
    build_prompt,
    load_case_resource,
    load_cases_resource,
    load_matrix_resource,
    tool_cite_clause,
    tool_list_anomaly_codes,
    tool_normalize_money,
    tool_review_document_set,
)

DESCRIPTIONS_V0: dict[str, str] = {
    "review_document_set": "",
    "cite_clause": "",
    "list_anomaly_codes": "",
    "normalize_money": "",
}

DESCRIPTIONS_V1: dict[str, str] = {
    "review_document_set": "三方匹配审核工具，用于检查合同、订单、收货单、发票和付款申请。",
    "cite_clause": "条款引用工具，用于查询合同条款。",
    "list_anomaly_codes": "异常矩阵工具，用于查询异常码定义。",
    "normalize_money": "金额归一化工具，把金额转成数字。",
}

DESCRIPTIONS_V2: dict[str, str] = {
    "review_document_set": (
        "对一套已存在的五单（合同 / 采购订单 / 收货单 / 发票 / 付款申请）跑完整审核，"
        "返回能否付款、处置建议、逐条问题（异常码 / 级别 / 字段 / 期望 / 实际）以及合同依据。\n"
        "**什么时候用**：需要判断「这笔款能不能付」「哪里对不上」「依据哪一条」时，作为第一步调用。\n"
        "**什么时候不要用**：\n"
        "- 只想看某一条合同条款原文 → 用 cite_clause（更快）\n"
        "- 想知道系统一共会检查哪些异常 → 用 list_anomaly_codes\n"
        "**输入**：case_id，形如 W3-M002 / W3-N001；不确定时先读资源 spendguard://cases。\n"
        "**输出**：JSON，含 can_pay、disposition（pass/manual/reject）、findings 数组、evidence 数组。"
        "findings 为空即全部通过。用例不存在时返回 isError 并提示可用来源。"
    ),
    "cite_clause": (
        "按条款号取合同条款原文，并附页码，用于给审核结论提供可追溯的依据。\n"
        "**什么时候用**：已经知道要引用哪一条（如付款方式、验收），或需要把结论落到「第几条第几页」。\n"
        "**什么时候不要用**：还不知道该看哪条 → 先调 review_document_set 拿问题清单，"
        "它会告诉你哪条异常关联了哪个条款号。\n"
        "**输入**：case_id + clause_no（字符串，如 \"3.2\"）。\n"
        "**输出**：条款标题、原文、页码、类型。条款号不存在时返回 isError 并列出该合同全部可用条款号。"
    ),
    "list_anomaly_codes": (
        "列出系统内置的异常矩阵：每个异常码的优先级、严重度、处置方式与判定规则（人话描述）。\n"
        "**什么时候用**：需要解释「这套系统到底检查什么」、或确认某个现象对应哪个异常码时。\n"
        "**什么时候不要用**：要判断具体某一单 → 用 review_document_set。\n"
        "**输入**：only_blocking 可选（true 时只返回阻断级）。\n"
        "**输出**：异常码列表，按判定优先级排序。"
    ),
    "normalize_money": (
        "把各种写法的金额字符串归一成十进制数字，供后续比对。\n"
        "**什么时候用**：拿到「¥1,200.00」「1,200元」「壹万贰仟元整」「1.2万元」这类不一致写法时。\n"
        "**什么时候不要用**：金额已经是数字类型；或只是比较两个数大小。\n"
        "**输入**：text 为原始金额字符串。\n"
        "**输出**：amount（两位小数字符串）与 currency。无法解析时返回 isError，不会猜一个值。"
    ),
}


def _schema(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


TOOL_SPECS: dict[str, dict[str, Any]] = {
    "review_document_set": {
        "title": "五单审核",
        "handler": tool_review_document_set,
        "schema": _schema(
            {
                "case_id": {
                    "type": "string",
                    "description": "用例 ID，形如 W3-M002。不确定时先读资源 spendguard://cases",
                }
            },
            ["case_id"],
        ),
    },
    "cite_clause": {
        "title": "引用合同条款",
        "handler": tool_cite_clause,
        "schema": _schema(
            {
                "case_id": {"type": "string", "description": "用例 ID"},
                "clause_no": {"type": "string", "description": '条款号，如 "3.2"'},
            },
            ["case_id", "clause_no"],
        ),
    },
    "list_anomaly_codes": {
        "title": "异常矩阵",
        "handler": tool_list_anomaly_codes,
        "schema": _schema(
            {"only_blocking": {"type": "boolean", "description": "true 时只返回阻断级异常"}},
            [],
        ),
    },
    "normalize_money": {
        "title": "金额归一",
        "handler": tool_normalize_money,
        "schema": _schema(
            {"text": {"type": "string", "description": "原始金额字符串，如「壹万贰仟元整」"}},
            ["text"],
        ),
    },
}


def build_registry(version: str = "v2") -> Registry:
    """version ∈ {v0 无描述, v1 名词解释, v2 使用说明}；用于描述对照实验。"""
    if version not in {"v0", "v1", "v2"}:
        raise ValueError("version 只能是 v0 / v1 / v2")
    descriptions = {"v0": DESCRIPTIONS_V0, "v1": DESCRIPTIONS_V1, "v2": DESCRIPTIONS_V2}[version]

    reg = Registry()
    for name, spec in TOOL_SPECS.items():
        reg.add_tool(
            ToolSpec(
                name=name,
                title=spec["title"],
                description=descriptions[name],
                input_schema=spec["schema"],
                handler=spec["handler"],
            )
        )

    reg.add_resource(
        ResourceSpec(
            uri_template="spendguard://cases",
            name="用例列表",
            description="150 条评测用例的摘要（ID / 分组 / 难度 / 金额 / 是否阻断），用于确认 case_id",
            mime_type="application/json",
            loader=lambda uri: load_cases_resource(uri),
        )
    )
    reg.add_resource(
        ResourceSpec(
            uri_template="spendguard://cases/{case_id}",
            name="用例完整审核结果",
            description="按 case_id 读取完整审核结果（判定 / 问题 / 依据 / 审计 / 报告）",
            mime_type="application/json",
            loader=load_case_resource,
        )
    )
    reg.add_resource(
        ResourceSpec(
            uri_template="spendguard://matrix",
            name="异常判定矩阵",
            description="当前异常矩阵（码 / 优先级 / 严重度 / 规则），与 MATRIX_VERSION 对应",
            mime_type="application/json",
            loader=load_matrix_resource,
        )
    )

    reg.add_prompt(
        PromptSpec(
            name="review_document_set",
            description="审核一套单据的标准提示词：先审核、再取证、最后出三段结论",
            arguments=({"name": "case_id", "description": "用例 ID", "required": True},),
            builder=build_prompt,
        )
    )
    return reg


__all__ = ["build_registry", "DESCRIPTIONS_V0", "DESCRIPTIONS_V1", "DESCRIPTIONS_V2", "json"]
