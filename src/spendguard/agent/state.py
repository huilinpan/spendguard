"""审计状态与运行结果的数据结构。"""

from __future__ import annotations

from typing import Any, TypedDict

from pydantic import BaseModel, ConfigDict, Field

from ..match.coverage import RuleCheck
from ..contracts import Disposition, DocumentSet, Finding, History, Severity, Verdict


class Evidence(BaseModel):
    """一条取证结果：来自哪个工具、指向哪份材料。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: str = Field(description="clause / document / history")
    ref: str = Field(description="条款号或单据类型")
    text: str
    page: int | None = None


class AgentState(TypedDict, total=False):
    """图里流转的状态（dict 形式，便于与 LangGraph 对齐）。"""

    case_id: str
    document_set: DocumentSet
    history: History
    coverage: tuple[RuleCheck, ...]
    findings: list[dict[str, Any]]
    evidence: list[Evidence]
    disposition: Disposition
    report: str
    steps: list[str]
    errors: list[str]


class AgentResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    case_id: str
    findings: tuple[Finding, ...]
    evidence: tuple[Evidence, ...]
    disposition: Disposition
    report: str
    steps: tuple[str, ...]
    audit: tuple[dict[str, Any], ...]
    budget_calls: int
    budget_tokens: int
    coverage: tuple[RuleCheck, ...] = ()
    quality: tuple[Finding, ...] = Field(
        default=(), description="数据质量提示（INFO）：哪些检查因缺字段被跳过"
    )

    @property
    def codes(self) -> set[str]:
        return {f.code for f in self.findings}

    @property
    def can_pay(self) -> bool:
        return not any(f.severity is Severity.BLOCK for f in self.findings)

    def verdict(self) -> Verdict:
        return Verdict(case_id=self.case_id, findings=self.findings)
