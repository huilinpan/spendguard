"""同 run 追问/补件使用的授权历史上下文格式化（生产与离线评测共用）。

只传结构化主张类型/证据号/缺口，不传展示文案、答案原文、合同摘录或原件。
由 A09-A 返修拆分出来，保证离线评测与 InvestigationService 使用同一格式。
"""

from __future__ import annotations

import json
from typing import Any


def format_history_context(answers: list[dict[str, Any]]) -> str:
    """按最近优先顺序格式化历史答案（调用方保证最多取最近两轮）。"""
    parts: list[str] = []
    for answer in answers:
        if not answer:
            continue
        refs = [item["id"] for item in answer.get("evidence") or []]
        claims = [
            {"kind": claim.get("kind"), "refs": claim.get("refs")}
            for claim in answer.get("claims") or []
        ]
        parts.append(
            json.dumps(
                {"turn": answer.get("created", answer.get("turn")),
                 "claims": claims, "evidence": refs, "gaps": answer.get("gaps") or []},
                ensure_ascii=False,
            )
        )
    return "；".join(parts)


def parse_history_context(context: str) -> list[dict[str, Any]]:
    """解析历史上下文为结构化条目（仅用于评测策略与校验；生产不解析）。"""
    entries: list[dict[str, Any]] = []
    for part in (context or "").split("；"):
        part = part.strip()
        if not part:
            continue
        try:
            item = json.loads(part)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            entries.append(item)
    return entries


__all__ = ["format_history_context", "parse_history_context"]
