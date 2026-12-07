"""审查结论（Finding）：匹配层的输出单位。

一条 Finding = 一处不一致 + 它的证据 + 它的处置建议。
前端、评测集、处置决策都以 Finding 为最小单位，不要用自由文本。
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from .enums import Disposition, Severity


class Finding(BaseModel):
    """一处不一致。`field_path` 用点号路径，方便前端定位到字段。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    code: str = Field(min_length=1, description="异常码，见 match/anomaly.py")
    severity: Severity
    disposition: Disposition
    field_path: str = Field(min_length=1, description="如 invoice.amount_incl_tax")
    expected: str | None = None
    actual: str | None = None
    delta: str | None = None
    clause_no: str | None = Field(default=None, description="依据的合同条款号")
    evidence: tuple[str, ...] = Field(default=(), description="相关单据 doc_id")
    message: str = Field(min_length=1)

    def key(self) -> str:
        """去重键：同一字段同一码只保留一条。"""
        return f"{self.code}@{self.field_path}"


class Verdict(BaseModel):
    """一次审核的最终结论。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    case_id: str
    findings: tuple[Finding, ...] = ()

    @property
    def blocking(self) -> tuple[Finding, ...]:
        return tuple(f for f in self.findings if f.severity is Severity.BLOCK)

    @property
    def can_pay(self) -> bool:
        return not self.blocking

    @property
    def top_disposition(self) -> Disposition:
        if any(f.disposition is Disposition.REJECT for f in self.findings):
            return Disposition.REJECT
        if self.blocking:
            if all(f.disposition is Disposition.REMEDIATE for f in self.blocking):
                return Disposition.REMEDIATE
            return Disposition.MANUAL
        return Disposition.PASS

    def by_severity(self) -> dict[Severity, int]:
        out = {s: 0 for s in Severity}
        for f in self.findings:
            out[f.severity] += 1
        return out
