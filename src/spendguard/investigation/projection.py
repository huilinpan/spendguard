"""模型观察投影：脚本模型与供应商适配器共用同一份受限观察（R4）。

原则：
- 证据只给 ID 与类型，展示文案/内部定位保留在服务端（授权界面用）；
- 单据编号、主体名称、金额等敏感值映射为稳定别名，原值不出模型边界；
- 保留决策必需的结构化事实：状态枚举、是否同合同、是否窗口内、异常码、页码/改动标记、缺口、别名、截断；
- `scripted` 与 `ChatModel` 接收同一投影，避免两条路径看到的东西不一样。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from .model import NATIVE_PROMPT_VERSION_V2, NATIVE_PROMPT_VERSION_V3
from .types import Evidence, Observation, ToolName
from .native_v4 import V4, MAX_EXCERPT, redact

_MONEY_KEYS = frozenset({"amount", "paid", "in_flight", "remaining", "projected", "requested", "total"})
_V4_KEYS = frozenset({"version", "source_version", "paid_on", "as_of"}) | _MONEY_KEYS

_SENSITIVE_STRING = re.compile(
    r"(公司|中心|局|院|大学|学院|厂|银行|集团|事务所|医院|学校)"  # 主体名称
    r"|^[A-Z]{2,}[A-Z0-9]*-[A-Z0-9-]+$"                        # 单据编号（HT-INV-001）
    r"|^[A-Z0-9]{8,}$"                                         # 长编号
    r"|^\d+\.\d{2}$"                                           # 金额字符串
    r"|[¥￥]"                                                  # 货币符号
    r"|^\d{6,}$"                                               # 长数字
)

# 可保留的事实键（白名单）：状态、枚举、计数、标记；其余键丢弃
FACT_KEYS = frozenset(
    {
        "ref",
        "state",
        "same_contract",
        "in_window",
        "code",
        "severity",
        "disposition",
        "field",
        "clause_no",
        "changed",
        "page",
        "value",
        "doc",
        "can_pay",
        "findings",
        "matches",
        "out_of_window",
        "quota",
        "missing_checks",
        "ledger",
        "evidence",
        "abstain",
        "truncated",
        "requested",
        "count",
        "available",
        "quota_evidence",
        "verdict_evidence",
    }
)

# v3 才公开的工具反馈/覆盖语义字段；旧 v1/v2 投影保持原白名单。
V3_FACT_KEYS = frozenset({
    "error_code", "allowed_fields", "archived_fields", "hint", "coverage_state",
})


@dataclass
class ModelProjector:
    """稳定别名映射：同一实体在整轮调查中保持同一个别名。"""

    _aliases: dict[str, str] = field(default_factory=dict)
    _seq: int = 0
    include_evidence_meta: bool = False
    protocol_version: str = NATIVE_PROMPT_VERSION_V2
    generic_roles_v2: bool = False

    def alias_for(self, value: str) -> str:
        if value not in self._aliases:
            self._seq += 1
            self._aliases[value] = f"aliased-{self._seq}"
        return self._aliases[value]

    def project_value(self, value: Any) -> Any:
        if isinstance(value, str) and _SENSITIVE_STRING.search(value):
            return self.alias_for(value)
        if isinstance(value, list):
            return [self.project_value(item) for item in value]
        if isinstance(value, dict):
            if self.protocol_version == V4:
                return {
                    key: self.alias_for(str(item)) if key in _MONEY_KEYS and item is not None
                    else self.project_value(item)
                    for key, item in value.items()
                    if key in FACT_KEYS or key in V3_FACT_KEYS or key in _V4_KEYS
                }
            return {
                key: self.project_value(item)
                for key, item in value.items()
                if key in FACT_KEYS
                or (self.protocol_version == NATIVE_PROMPT_VERSION_V3 and key in V3_FACT_KEYS)
                or not isinstance(item, (str, int, float, list, dict))
            }
        return value

    def project_facts(self, facts: tuple[dict[str, Any], ...]) -> tuple[dict[str, Any], ...]:
        return tuple(self.project_value(dict(item)) for item in facts)

    def _projected_facts(self, observation: Observation) -> tuple[dict[str, Any], ...]:
        # R4/A04：两个合同工具有独立的模型可见结构；其余工具用通用白名单
        if observation.tool is ToolName.SEARCH_CONTRACT:
            return self._project_search(observation.facts)
        if observation.tool is ToolName.FETCH_CLAUSE:
            return self._project_fetch(observation.facts)
        return self.project_facts(observation.facts)

    def project_observation(self, observation: Observation) -> Observation:
        evidence = tuple(
            item.model_copy(update={"display_value": "已核验证据", "scope_key": "internal"})
            for item in observation.evidence
        )
        facts = self._projected_facts(observation)
        update = {"facts": facts, "evidence": evidence}
        if self.protocol_version == V4 and any(x.get("truncated") for x in facts):
            update["truncated"] = True
        return observation.model_copy(update=update)

    def _project_search(self, facts: tuple[dict[str, Any], ...]) -> tuple[dict[str, Any], ...]:
        """只给候选编号/排名/位置/覆盖范围；不发 preview、合同全文或内部路径。"""
        output: list[dict[str, Any]] = []
        for item in facts:
            visible_keys = ("kind", "read_scope", "unread_pages", "empty_pages", "partial", "coverage_state")
            if self.protocol_version in (NATIVE_PROMPT_VERSION_V3, V4):
                visible_keys += ("blocked", "query")
            projected: dict[str, Any] = {
                key: self.project_value(item[key])
                for key in visible_keys
                if key in item
            }
            hits = []
            for hit in item.get("hits") or []:
                hits.append(
                    {
                        key: hit[key]
                        for key in ("ref", "rank", "score", "label", "page", "line_range")
                        if key in hit
                    }
                )
            projected["hits"] = hits
            output.append(projected)
        return tuple(output)

    def _project_fetch(self, facts: tuple[dict[str, Any], ...]) -> tuple[dict[str, Any], ...]:
        """Only v4 can disclose a bounded, verified, redacted excerpt."""
        output: list[dict[str, Any]] = []
        for item in facts:
            output.append(
                {
                    key: self.project_value(item[key])
                    for key in (
                        "citation_id",
                        "evidence",
                        "kind",
                        "locator",
                        "page",
                        "line_range",
                        "verified",
                        "truncated",
                        "read_scope",
                    )
                    if key in item
                }
            )
            if self.protocol_version == V4 and item.get("verified") is True:
                excerpt = item.get("clause_excerpt")
                if isinstance(excerpt, str) and excerpt:
                    safe = redact(excerpt, generic_roles=self.generic_roles_v2)
                    output[-1]["clause_excerpt"] = safe[:MAX_EXCERPT]
                    output[-1]["truncated"] = bool(item.get("truncated") or len(safe) > MAX_EXCERPT)
        return tuple(output)

    def tool_payload(self, observation: Observation) -> dict[str, Any]:
        """回填给 transport 的 tool 消息内容：受限事实 + 可引用证据号。"""
        payload: dict[str, Any] = {
            "status": observation.status.value,
            "facts": list(self._projected_facts(observation)),
            "evidence": [item.id for item in observation.evidence],
            "aliases": list(observation.aliases),
            "gap": observation.gap.value if observation.gap else None,
            "truncated": observation.truncated,
        }
        if self.protocol_version in (NATIVE_PROMPT_VERSION_V3, V4):
            if self.protocol_version == V4 and any(x.get("truncated") for x in payload["facts"]):
                payload["truncated"] = True
            # v3 工具消息也显式给模型工具作者写好的安全提示（不含展示原文）。
            payload["message"] = observation.message
        if self.include_evidence_meta:
            # 仅协议 v2 工具回填携带用途元数据；v1 保持旧结构，避免新旧实验输入混入新字段。
            payload["evidence_meta"] = [
                {"id": item.id, "kind": item.kind.value} for item in observation.evidence
            ]
        return payload

    def alias_map(self) -> dict[str, str]:
        return dict(self._aliases)


def evidence_ids(observations: tuple[Observation, ...]) -> list[str]:
    ids: list[str] = []
    for observation in observations:
        for item in observation.evidence:
            if item.id not in ids:
                ids.append(item.id)
    return ids


__all__ = ["FACT_KEYS", "V3_FACT_KEYS", "ModelProjector", "evidence_ids"]
