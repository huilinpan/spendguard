"""MCP 工具实现：全部绑到 SpendGuard 的真实引擎，不再有演示用假数据。

设计原则（与 SpendKit 时期一致，但现在对象是真的）：
1. 描述写"什么时候用 / 什么时候不要用"，因为模型只能靠描述选工具；
2. 业务错误用 isError 返回，让模型自己纠正；参数错误才走 JSON-RPC error；
3. 全部只读——没有下单、付款、改数据。
"""

from __future__ import annotations

import re
import unicodedata
from decimal import Decimal
from typing import Any

from ..app import api
from ..match.anomaly import AnomalyCode, by_priority, spec
from .protocol import RPCError

D = Decimal
CENT = D("0.01")

_CN_NUM = {
    "零": 0, "壹": 1, "贰": 2, "叁": 3, "肆": 4, "伍": 5, "陆": 6, "柒": 7, "捌": 8, "玖": 9,
    "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
_CN_UNIT = {"拾": 10, "十": 10, "佰": 100, "百": 100, "仟": 1000, "千": 1000}


def _parse_cn(text: str) -> Decimal:
    """解析中文大写金额，如「壹万贰仟叁佰肆拾伍元陆角柒分」。"""
    integer_part = Decimal("0")
    section = Decimal("0")
    number = Decimal("0")
    fraction = Decimal("0")
    in_fraction = False

    for ch in text:
        if ch in _CN_NUM:
            number = D(_CN_NUM[ch])
        elif ch in _CN_UNIT:
            if number == 0:
                number = D("1")
            section += number * _CN_UNIT[ch]
            number = D("0")
        elif ch == "万":
            section += number
            integer_part += section * 10000
            section, number = D("0"), D("0")
        elif ch == "亿":
            section += number
            integer_part = (integer_part + section) * 100000000
            section, number = D("0"), D("0")
        elif ch in "元圆":
            section += number
            integer_part += section
            section, number = D("0"), D("0")
            in_fraction = True
        elif ch == "角" and in_fraction:
            fraction += number * D("0.1")
            number = D("0")
        elif ch == "分" and in_fraction:
            fraction += number * D("0.01")
            number = D("0")
    if not in_fraction:
        section += number
        integer_part += section
    return (integer_part + fraction).quantize(CENT)


def normalize_money(raw: str) -> Decimal:
    """把各种写法的金额归一成 Decimal（全角 / 千分位 / 万元 / 中文大写）。"""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("金额为空")
    text = unicodedata.normalize("NFKC", raw.strip())

    if any(ch in text for ch in "壹贰叁肆伍陆柒捌玖"):
        return _parse_cn(text)

    scale = D("1")
    if "亿元" in text or re.search(r"亿\s*$", text):
        scale = D("100000000")
    elif "万元" in text or re.search(r"万\s*$", text):
        scale = D("10000")

    cleaned = re.sub(r"[^0-9.]", "", text)
    if not cleaned:
        raise ValueError(f"无法从 {raw!r} 中提取数字")
    return (D(cleaned) * scale).quantize(CENT)


# ---------------------------------------------------------------- 工具


def tool_review_document_set(case_id: str) -> dict[str, Any]:
    """跑完整审核链路，返回能否付款、处置建议、逐条问题与依据。"""
    try:
        case = api.get_case(case_id)
    except KeyError as exc:
        raise RPCError(
            -32002,
            f"未找到用例 {case_id}",
            {"hint": "用例 ID 形如 W3-M002 / W3-N001，可先读资源 spendguard://cases"},
        ) from exc

    findings = [f for f in case["findings"] if f["code"] != AnomalyCode.NORMAL.value]
    return {
        "case_id": case["case_id"],
        "can_pay": case["can_pay"],
        "disposition": case["disposition"],
        "amount": case["amount"],
        "as_of": case["as_of"],
        "findings": [
            {
                "code": f["code"],
                "severity": f["severity"],
                "field": f["field"],
                "expected": f["expected"],
                "actual": f["actual"],
                "clause_no": f["clause_no"],
                "message": f["message"],
            }
            for f in findings
        ],
        "evidence": case["evidence"],
        "steps": case["steps"],
        "report": case["report"],
    }


def tool_cite_clause(case_id: str, clause_no: str) -> dict[str, Any]:
    """取合同条款原文与页码。"""
    try:
        ds, _history = api.load_documents(case_id)
    except KeyError as exc:
        raise RPCError(-32002, f"未找到用例 {case_id}") from exc

    clauses = ds.contract.clauses
    target = next((c for c in clauses if c.clause_no == clause_no), None)
    if target is None:
        raise RPCError(
            -32002,
            f"{case_id} 没有条款 {clause_no}",
            {"available_clauses": [c.clause_no for c in clauses]},
        )
    return {
        "case_id": case_id,
        "contract_no": ds.contract.contract_no,
        "clause_no": target.clause_no,
        "title": target.title,
        "text": target.text,
        "page": target.page,
        "kind": target.kind.value,
    }


def tool_list_anomaly_codes(only_blocking: bool = False) -> dict[str, Any]:
    """列出异常矩阵（码、优先级、严重度、规则），用于解释"会检查什么"。"""
    items = []
    for s in by_priority():
        if s.code.value == "normal":
            continue
        if only_blocking and s.default_severity.value != "block":
            continue
        items.append(
            {
                "code": s.code.value,
                "title": s.title,
                "priority": s.priority,
                "severity": s.default_severity.value,
                "disposition": s.disposition.value,
                "rule": s.rule,
            }
        )
    return {"total": len(items), "codes": items}


def tool_normalize_money(text: str) -> dict[str, Any]:
    try:
        amount = normalize_money(text)
    except ValueError as exc:
        raise RPCError(-32602, f"无法解析金额：{exc}", {"input": text}) from exc
    return {"input": text, "amount": str(amount), "currency": "CNY"}


# ---------------------------------------------------------------- 资源


def load_cases_resource(uri: str) -> str:
    import json

    return json.dumps(api.list_cases(), ensure_ascii=False, indent=2)


def load_case_resource(uri: str) -> str:
    import json

    case_id = uri.rsplit("/", 1)[-1]
    try:
        return json.dumps(api.get_case(case_id), ensure_ascii=False, indent=2)
    except KeyError as exc:
        raise KeyError(case_id) from exc


def load_matrix_resource(uri: str) -> str:
    import json

    return json.dumps(tool_list_anomaly_codes(), ensure_ascii=False, indent=2)


def build_prompt(case_id: str) -> str:
    return (
        f"请审核用例 {case_id}，判断这笔款能不能付。\n"
        "要求：\n"
        "1. 先调 review_document_set 拿到问题清单；\n"
        "2. 每条阻断项用 cite_clause 找到条款与页码，写清依据；\n"
        "3. 只使用工具返回的事实，不要推测金额或日期；\n"
        "4. 输出三段：结论、原因、建议。"
    )


__all__ = [
    "normalize_money",
    "tool_review_document_set",
    "tool_cite_clause",
    "tool_list_anomaly_codes",
    "tool_normalize_money",
    "load_cases_resource",
    "load_case_resource",
    "load_matrix_resource",
    "build_prompt",
    "spec",
]
