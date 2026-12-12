"""Planner：分诊角色。

输入只有 `CaseMeta`（金额档位、单据是否齐、供应商名、引擎发现的问题类型），
输出三选一的处置路径。

两个实现并存，是为了做对照：
- `RulePlanner`：直接套用策略函数，作为**基线**；
- `ModelPlanner`：把 meta 交给模型判断，输出不合法时回退到规则。

为什么要测"模型能不能按策略路由"：这是一个**可验证的决策点**——
不像"回答得好不好"，它对错一目了然，正好用来证明 agent 真的在做决策。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Protocol

from .contracts import CaseMeta, PlanDecision, Route, route_for

ROUTE_GUIDE = """\
你要决定一份付款单据该怎么处置，只能三选一：

- "need_docs"：材料不全（缺字段、缺单据）。**优先级最高**，先要材料再谈别的。
- "manual"：出现高风险信号——收款账户不一致、把一笔拆成多笔规避审批、同一张发票重复申请。
- "audit"：以上都不是，走正常审核流程。

判断规则（按顺序）：
1. finding_codes 里有 data_incomplete → need_docs
2. finding_codes 里有 payee_mismatch / split_payment / duplicate_payment → manual
3. 其余 → audit
"""


class ModelLike(Protocol):
    def complete(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None) -> Any: ...


class PlannerPolicy(Protocol):
    name: str

    def decide(self, meta: CaseMeta) -> PlanDecision: ...


@dataclass(frozen=True)
class RulePlanner:
    """基线：直接套策略函数。理论上 100% 正确——这正好用来证明"策略是确定的"。"""

    name: str = "rule"

    def decide(self, meta: CaseMeta) -> PlanDecision:
        route = route_for(meta.finding_codes)
        return PlanDecision(route=route, reason=f"rule:{route.value}", source="rule")


def build_planner_messages(meta: CaseMeta) -> list[dict[str, Any]]:
    payload = json.dumps(meta.model_dump(mode="json"), ensure_ascii=False, indent=2)
    return [
        {"role": "system", "content": ROUTE_GUIDE + '\n只输出 JSON：{"route": "...", "reason": "..."}'},
        {"role": "user", "content": f"单据元信息：\n{payload}"},
    ]


@dataclass
class ModelPlanner:
    """模型决策；任何异常（网络、JSON 坏、route 不合法）都回退到规则。"""

    model: ModelLike
    fallback: PlannerPolicy = RulePlanner()
    name: str = "model"

    def decide(self, meta: CaseMeta) -> PlanDecision:
        try:
            reply = self.model.complete(build_planner_messages(meta))
            text = getattr(reply, "text", "") or ""
            data = _extract_json(text)
            route = Route(str(data["route"]).strip().lower())
            reason = str(data.get("reason", ""))[:200] or f"model:{route.value}"
            return PlanDecision(route=route, reason=reason, source="model")
        except Exception:  # noqa: BLE001 —— 模型不可靠是前提，不是意外
            decision = self.fallback.decide(meta)
            return decision.model_copy(update={"source": "fallback"})


def _extract_json(text: str) -> dict[str, Any]:
    """容忍模型在 JSON 前后加解释。"""
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("没有 JSON")
    return json.loads(text[start : end + 1])


__all__ = ["ModelLike", "ModelPlanner", "PlannerPolicy", "ROUTE_GUIDE", "RulePlanner", "build_planner_messages"]
