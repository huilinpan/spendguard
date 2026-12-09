"""人工复核留痕：谁、什么时候、依据哪几条、做了什么决定。

只追加不修改——审计要的是"当时是怎么定的"，不是"现在看起来应该怎么定"。
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from .enums import Disposition


class Approval(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    decided_by: str = Field(min_length=1, max_length=64)
    decided_at: datetime
    decision: Disposition
    finding_keys: tuple[str, ...] = Field(
        default=(), description="本次决定所依据的 finding 去重键（code@field_path）"
    )
    note: str = ""

    def summary(self) -> str:
        keys = "、".join(self.finding_keys[:3]) or "无"
        return f"{self.decided_by} @ {self.decided_at:%Y-%m-%d %H:%M} → {self.decision.value}（依据：{keys}）"


class ApprovalLog(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    case_id: str
    approvals: tuple[Approval, ...] = ()

    def append(self, approval: Approval) -> "ApprovalLog":
        """返回新日志，不改原对象。"""
        return ApprovalLog(case_id=self.case_id, approvals=(*self.approvals, approval))

    def latest(self) -> Approval | None:
        return self.approvals[-1] if self.approvals else None

    @property
    def count(self) -> int:
        return len(self.approvals)
