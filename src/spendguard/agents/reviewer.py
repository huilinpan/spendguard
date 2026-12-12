"""Reviewer：对抗复核。

它只能做两件事：**同意** 或 **加严**（转人工）。不能放宽、不能翻转结论。

为什么这么设计：
- 财务场景里"多拦一笔"的代价远小于"放过一笔"，所以单向加严是对的；
- 如果能双向改，两个角色会互相说服，结论取决于谁话多；
- 类型上就把它限死（`ReviewVerdict.decision` 只有 agree/escalate），写不出"放宽"。

信息隔离也是刻意的：Reviewer 只看到 `AuditReport`（findings + 引用条款），
看不到原始单据——否则它会和 Auditor 一起被同样的数据带偏。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Protocol

from .contracts import HIGH_RISK_CODES, AuditReport, ReviewVerdict


class ReviewerPolicy(Protocol):
    name: str

    def review(self, report: AuditReport) -> ReviewVerdict: ...


@dataclass(frozen=True)
class RuleReviewer:
    """基线：两个条件触发加严——高风险问题、或"结论说可付但存在阻断项"。"""

    name: str = "rule"

    def review(self, report: AuditReport) -> ReviewVerdict:
        codes = {f.code for f in report.findings}
        reasons: list[str] = []

        risky = codes & HIGH_RISK_CODES
        if risky:
            reasons.append(f"存在高风险问题：{','.join(sorted(risky))}")

        blocking = [f for f in report.findings if f.severity == "block"]
        if report.can_pay and blocking:
            reasons.append(f"结论为可付款，但存在 {len(blocking)} 条阻断项")

        if reasons:
            return ReviewVerdict(decision="escalate", reasons=tuple(reasons), source="rule")
        return ReviewVerdict(decision="agree", reasons=(), source="rule")


REVIEWER_GUIDE = """\
你是独立复核人。审核员已经给出结论，你只能做两件事之一：

- "agree"：同意
- "escalate"：加严，转人工

你不能放宽结论，也不能自己改结论。只有下面两种情况才加严：
1. findings 里出现高风险问题：payee_mismatch（收款账户不符）、split_payment（拆分避审）、duplicate_payment（重复付款）；
2. 结论是"可付款"，但 findings 里明明有阻断级问题——前后矛盾。

只输出 JSON：{"decision": "agree" | "escalate", "reasons": ["..."]}
"""


@dataclass
class ModelReviewer:
    model: Any
    fallback: ReviewerPolicy = RuleReviewer()
    name: str = "model"

    def review(self, report: AuditReport) -> ReviewVerdict:
        payload = {
            "can_pay": report.can_pay,
            "disposition": report.disposition,
            "findings": [f.model_dump() for f in report.findings],
            "cited_clauses": list(report.cited_clauses),
        }
        try:
            reply = self.model.complete(
                [
                    {"role": "system", "content": REVIEWER_GUIDE},
                    {"role": "user", "content": json.dumps(payload, ensure_ascii=False, indent=2)},
                ]
            )
            data = _extract_json(getattr(reply, "text", "") or "")
            decision = str(data["decision"]).strip().lower()
            if decision not in {"agree", "escalate"}:
                raise ValueError(f"非法 decision：{decision}")
            reasons = tuple(str(r)[:120] for r in data.get("reasons", []) if str(r).strip())
            return ReviewVerdict(decision=decision, reasons=reasons, source="model")  # type: ignore[arg-type]
        except Exception:  # noqa: BLE001
            fallback = self.fallback.review(report)
            # 必须标成 fallback：否则统计"模型失败率"时会被当成规则判断，缺陷被掩盖
            return fallback.model_copy(update={"source": "fallback"})


def _extract_json(text: str) -> dict[str, Any]:
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("没有 JSON")
    return json.loads(text[start : end + 1])


__all__ = ["ModelReviewer", "REVIEWER_GUIDE", "ReviewerPolicy", "RuleReviewer"]
