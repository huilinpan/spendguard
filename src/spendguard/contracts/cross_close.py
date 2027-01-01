"""SG-61：收支与月结跨模块差异清单、责任人修正、关账准备与正式关账契约。

硬约束：
1. 全部模型 frozen=True, extra="forbid"，所有变更采用不可变追加事件，旧版本绝不覆盖。
2. 金额全程使用 Money / Decimal，禁止 float。
3. 关账准备（prepare）与正式关账（formal_close）严格分离；存在无法解释的阻断差异时阻止进入核算验收。
"""
from __future__ import annotations

from datetime import date
import secrets
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .money import Money

STRICT = ConfigDict(frozen=True, extra="forbid")

DiscrepancyCategory = Literal[
    "pending_identity_bank",
    "unmatched_bank_entry",
    "unconfirmed_candidate",
    "in_transit_internal_transfer",
    "missing_fx_rate",
    "settlement_budget_mismatch",
    "settlement_transfer_overlap",
    "held_payment_request",
    "open_dispute",
]
DiscrepancyStatus = Literal["open", "explained", "resolved"]
CrossCloseAction = Literal["assign", "explain", "resolve", "reopen", "prepare", "formal_close"]
TraceKind = Literal[
    "cross_month_in_transit_transfer",
    "opening_balance_reset",
    "reversal_and_reallocation",
    "month_end_backfill",
]


class CrossModuleDiscrepancy(BaseModel):
    """单条按截止日回放识别的跨模块差异项及其当前责任人与修正状态。"""

    model_config = STRICT

    discrepancy_id: str = Field(min_length=1, max_length=128)
    category: DiscrepancyCategory
    module: str = Field(min_length=1, max_length=64)
    blocking: bool
    as_of: date
    amount: Money
    description: str = Field(min_length=1, max_length=500)
    source_refs: tuple[str, ...] = ()
    owner_person: str = Field(min_length=1, max_length=80)
    status: DiscrepancyStatus = "open"
    correction_ref: str | None = Field(default=None, max_length=80)
    correction_note: str = Field(default="", max_length=400)
    history_count: int = Field(default=0, ge=0)


class CrossCloseTraceItem(BaseModel):
    """跨月未达调拨、期初重置、冲销后重配与月末补录的可追溯轨迹（旧版不变）。"""

    model_config = STRICT

    trace_kind: TraceKind
    event_date: date
    source_ref: str = Field(min_length=1, max_length=128)
    amount: Money
    prior_version_preserved: bool = True
    related_refs: tuple[str, ...] = ()
    detail: str = Field(min_length=1, max_length=500)


class CrossCloseEvent(BaseModel):
    """写入 sg_close_discrepancies 的不可变追加事件。"""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    version: int = Field(ge=1)
    event_id: str = Field(default_factory=lambda: secrets.token_hex(12), pattern=r"^[0-9a-f]{24}$")
    action: CrossCloseAction
    period: str = Field(pattern=r"^\d{4}-\d{2}$")
    as_of: date
    discrepancy_id: str | None = Field(default=None, min_length=1, max_length=128)
    owner_person: str | None = Field(default=None, min_length=1, max_length=80)
    correction_ref: str | None = Field(default=None, min_length=1, max_length=80)
    note: str = Field(default="", max_length=400)
    operator: str = Field(min_length=1, max_length=64)
    reference: str = Field(min_length=1, max_length=80)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)
    workpaper_version: int | None = Field(default=None, ge=0)
    unexplained_blocking_count: int = Field(default=0, ge=0)
    source_versions: dict[str, int] = Field(default_factory=dict)
    snapshot_digest: str | None = Field(default=None, max_length=64)

    @model_validator(mode="after")
    def _validate(self) -> "CrossCloseEvent":
        if self.action in ("assign", "explain", "resolve", "reopen") and not self.discrepancy_id:
            raise ValueError("差异处置事件必须指定 discrepancy_id")
        if self.action == "assign" and not self.owner_person:
            raise ValueError("指派责任人必须提供 owner_person")
        if self.action in ("explain", "resolve") and (not self.correction_ref or not self.note):
            raise ValueError("差异解释或修正必须提供 correction_ref 与说明 note")
        if self.action == "formal_close" and self.unexplained_blocking_count > 0:
            raise ValueError("存在无法解释的阻断差异时禁止生成正式关账记录")
        return self


class CrossCloseBook(BaseModel):
    """企业级不可变跨模块月结差异与关账阶段台账。"""

    model_config = STRICT

    version: int = Field(default=0, ge=0)
    events: tuple[CrossCloseEvent, ...] = ()

    def through(self, cutoff: date) -> "CrossCloseBook":
        kept = tuple(e for e in self.events if e.as_of <= cutoff)
        return CrossCloseBook(version=self.version, events=kept)

    def discrepancy_states(self, period: str, as_of: date | None = None) -> dict[str, dict[str, Any]]:
        states: dict[str, dict[str, Any]] = {}
        for ev in sorted(self.events, key=lambda x: x.version):
            if ev.period != period or ev.discrepancy_id is None:
                continue
            if as_of is not None and ev.as_of > as_of:
                continue
            if ev.action not in ("assign", "explain", "resolve", "reopen"):
                continue
            cur = states.setdefault(
                ev.discrepancy_id,
                {
                    "owner_person": None,
                    "status": "open",
                    "correction_ref": None,
                    "correction_note": "",
                    "history": [],
                },
            )
            if ev.owner_person:
                cur["owner_person"] = ev.owner_person
            if ev.action == "explain":
                cur["status"] = "explained"
                cur["correction_ref"] = ev.correction_ref
                cur["correction_note"] = ev.note
            elif ev.action == "resolve":
                cur["status"] = "resolved"
                cur["correction_ref"] = ev.correction_ref
                cur["correction_note"] = ev.note
            elif ev.action == "reopen":
                cur["status"] = "open"
                cur["correction_ref"] = None
                cur["correction_note"] = ev.note
            cur["history"].append(
                {
                    "version": ev.version,
                    "event_id": ev.event_id,
                    "action": ev.action,
                    "as_of": ev.as_of.isoformat(),
                    "operator": ev.operator,
                    "owner_person": ev.owner_person,
                    "correction_ref": ev.correction_ref,
                    "reference": ev.reference,
                    "note": ev.note,
                }
            )
        return states

    def stage_records(self, period: str, action: Literal["prepare", "formal_close"], as_of: date | None = None) -> tuple[CrossCloseEvent, ...]:
        return tuple(
            ev
            for ev in sorted(self.events, key=lambda x: x.version)
            if ev.period == period and ev.action == action and (as_of is None or ev.as_of <= as_of)
        )


class CrossCloseCheckSnapshot(BaseModel):
    """按截止日回放的跨模块收支与月结核对完整快照。"""

    model_config = STRICT

    company: str
    period: str
    period_start: date
    period_end: date
    as_of: date
    cutoff: date
    cross_close_version: int
    discrepancies: tuple[CrossModuleDiscrepancy, ...] = ()
    unexplained_blocking_count: int = 0
    explained_or_resolved_count: int = 0
    formal_close_allowed: bool = False
    accounting_acceptance_blocked: bool = True
    blocking_reasons: tuple[str, ...] = ()
    match_verification: dict[str, Any] = Field(default_factory=dict)
    cashflow_daily_replay: dict[str, Any] = Field(default_factory=dict)
    module_links: dict[str, Any] = Field(default_factory=dict)
    traces: tuple[CrossCloseTraceItem, ...] = ()
    prepare_records: tuple[dict[str, Any], ...] = ()
    formal_close_records: tuple[dict[str, Any], ...] = ()
    source_versions: dict[str, int] = Field(default_factory=dict)
    snapshot_digest: str = Field(min_length=16, max_length=64)
    notes: tuple[str, ...] = ()


__all__ = [
    "CrossCloseAction",
    "CrossCloseBook",
    "CrossCloseCheckSnapshot",
    "CrossCloseEvent",
    "CrossCloseTraceItem",
    "CrossModuleDiscrepancy",
    "DiscrepancyCategory",
    "DiscrepancyStatus",
    "TraceKind",
]
