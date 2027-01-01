"""主动风险提醒与站内跟进待办契约（SG-39 · P2）。

硬约束：
1. 全部模型 frozen=True, extra="forbid"，金额严格使用 Money / Decimal。
2. 仅限站内待办（delivery_mode="in_app_only", external_message_sent=False），绝不外发邮件/短信/IM。
3. 同一 dedup_key 在未关闭状态下重复扫描绝不重复派单；认领、关闭、重开均追加不可变审计事件并要求依据。
"""
from __future__ import annotations

from datetime import date
import secrets
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .money import Money

STRICT = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

AlertCategory = Literal[
    "due_payable",
    "overdue_receivable",
    "low_cash_gap",
    "account_risk",
    "in_transit_transfer",
    "supplier_risk",
]
AlertSeverity = Literal["high", "medium"]
AlertStatus = Literal["open", "claimed", "closed"]
AlertAction = Literal["create", "claim", "close", "reopen"]


class AlertTodoEvent(BaseModel):
    model_config = STRICT

    event_id: str = Field(default_factory=lambda: "ALV-" + secrets.token_hex(6), min_length=1, max_length=64)
    alert_id: str = Field(min_length=1, max_length=64)
    dedup_key: str = Field(min_length=1, max_length=160)
    category: AlertCategory
    severity: AlertSeverity
    title: str = Field(min_length=1, max_length=160)
    summary: str = Field(min_length=1, max_length=400)
    amount: Money | None = None
    as_of: date
    evidence_ref: str = Field(min_length=1, max_length=160)
    status: AlertStatus
    assignee: str | None = Field(default=None, max_length=64)
    action: AlertAction
    actor: str = Field(min_length=1, max_length=64)
    evidence_note: str = Field(default="", max_length=400)
    reference: str = Field(min_length=1, max_length=64)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)
    delivery_mode: Literal["in_app_only"] = "in_app_only"
    external_message_sent: Literal[False] = False

    @model_validator(mode="after")
    def _check_evidence(self) -> "AlertTodoEvent":
        if self.action in ("close", "reopen") and not self.evidence_note.strip():
            raise ValueError("关闭或重开风险待办必须填写处理依据（evidence_note）")
        return self


class AlertTodoSummary(BaseModel):
    model_config = STRICT

    alert_id: str
    dedup_key: str
    category: AlertCategory
    severity: AlertSeverity
    title: str
    summary: str
    amount: Money | None = None
    as_of: date
    evidence_ref: str
    status: AlertStatus
    assignee: str | None = None
    latest_actor: str
    latest_note: str
    event_count: int = Field(ge=1)
    delivery_mode: Literal["in_app_only"] = "in_app_only"
    external_message_sent: Literal[False] = False
    history: tuple[AlertTodoEvent, ...] = ()


class AlertTodoBook(BaseModel):
    model_config = STRICT

    version: int = Field(ge=0)
    events: tuple[AlertTodoEvent, ...] = ()

    def by_idem(self) -> dict[str, AlertTodoEvent]:
        return {e.idempotency_key: e for e in self.events if e.idempotency_key}

    def current_alerts(self) -> tuple[AlertTodoSummary, ...]:
        grouped: dict[str, list[AlertTodoEvent]] = {}
        order: list[str] = []
        for ev in self.events:
            if ev.alert_id not in grouped:
                grouped[ev.alert_id] = []
                order.append(ev.alert_id)
            grouped[ev.alert_id].append(ev)
        out: list[AlertTodoSummary] = []
        for aid in order:
            hist = grouped[aid]
            first, last = hist[0], hist[-1]
            out.append(
                AlertTodoSummary(
                    alert_id=aid,
                    dedup_key=first.dedup_key,
                    category=first.category,
                    severity=last.severity,
                    title=first.title,
                    summary=first.summary,
                    amount=first.amount,
                    as_of=first.as_of,
                    evidence_ref=first.evidence_ref,
                    status=last.status,
                    assignee=last.assignee,
                    latest_actor=last.actor,
                    latest_note=last.evidence_note,
                    event_count=len(hist),
                    history=tuple(hist),
                )
            )
        return tuple(out)

    def active_dedup_keys(self) -> set[str]:
        return {a.dedup_key for a in self.current_alerts() if a.status in ("open", "claimed")}


__all__ = [
    "AlertAction",
    "AlertCategory",
    "AlertSeverity",
    "AlertStatus",
    "AlertTodoBook",
    "AlertTodoEvent",
    "AlertTodoSummary",
]
