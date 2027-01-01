"""Governor：多角色的治理层（Harness 2.0）。

和 `harness.py` 的分工：
- `Harness` 管**一次任务内**的调用（白名单 / 预算 / 幂等 / 审计），单角色；
- `Governor` 管**多个角色之间**的调用（能力令牌 / 共享预算 / 人工干预 / 回放），多角色。

为什么另起一个模块而不是改 Harness：
已有 700 条测试依赖 Harness 的行为，改它会引入回归风险；而 2.0 的语义（谁在调、池子共享、
可以暂停/接管/回滚）也不是"加两个字段"能表达的。

四个能力：

1. **能力令牌**：每个角色一个令牌，令牌绑定"能用哪些工具"。伪造的令牌（不是本 Governor 签发的）直接拒绝。
2. **共享预算池**：所有角色共用一个池子（调用次数 / token / 金额），任何角色花掉的都从同一个池扣；
   同时按角色记账，供事后分析（谁花的钱）。
3. **干预**：`pause / resume / takeover / release`。暂停时调用被拒；人工接管后所有调用被拒，
   直到释放——这是给"人发现问题、把机器按停"用的。
4. **回放**：每次调用记录 `(角色, 工具, 参数, 结果哈希)`，可以离线重放并**逐条比对**结果。
   重放不一致 = 系统行为变了，且是可定位到具体那一步的。
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from threading import RLock
from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from pydantic import BaseModel, ConfigDict, Field

from .harness import ToolRegistry


# ---------------------------------------------------------------- 错误


class CapabilityDenied(PermissionError):
    """角色无权调用该工具，或令牌不可信。"""


class PoolExhausted(RuntimeError):
    """共享预算耗尽。"""


class Paused(RuntimeError):
    """流程被暂停。"""


class ManualTakeover(RuntimeError):
    """已由人工接管，机器调用被拒。"""


# ---------------------------------------------------------------- 能力


@dataclass(frozen=True)
class Capability:
    """一个角色能做什么。tools 为空表示"只能看，不能调工具"。"""

    role: str
    tools: frozenset[str] = frozenset()

    def allows(self, tool: str) -> bool:
        return tool in self.tools


class CapabilitySet:
    def __init__(self, capabilities: Iterable[Capability]) -> None:
        self._caps: dict[str, Capability] = {}
        for cap in capabilities:
            if cap.role in self._caps:
                raise ValueError(f"角色重复定义：{cap.role}")
            self._caps[cap.role] = cap

    def roles(self) -> tuple[str, ...]:
        return tuple(self._caps)

    def get(self, role: str) -> Capability:
        if role not in self._caps:
            raise CapabilityDenied(f"未定义的角色：{role}")
        return self._caps[role]

    def authorize(self, role: str, tool: str) -> Capability:
        cap = self.get(role)
        if not cap.allows(tool):
            raise CapabilityDenied(f"角色 {role} 无权调用工具 {tool}")
        return cap


@dataclass(frozen=True)
class CapabilityToken:
    """能力令牌：由 Governor 签发，绑定一个角色。"""

    token_id: str
    role: str
    issued_at: str


# ---------------------------------------------------------------- 预算


D0 = Decimal("0")


@dataclass
class PoolBudget:
    """共享预算池。所有角色共用一个池子，但按角色分别记账。"""

    max_calls: int = 24
    max_tokens: int = 20_000
    max_cost_cny: Decimal = Decimal("0.50")
    calls: int = 0
    tokens: int = 0
    cost_cny: Decimal = D0
    by_role: dict[str, dict[str, Any]] = field(default_factory=dict)

    def remaining(self) -> dict[str, Any]:
        return {
            "calls": max(0, self.max_calls - self.calls),
            "tokens": max(0, self.max_tokens - self.tokens),
            "cost_cny": str(max(D0, self.max_cost_cny - self.cost_cny)),
        }

    def charge(self, role: str, *, calls: int = 1, tokens: int = 0, cost_cny: Decimal = D0) -> None:
        if calls < 0 or tokens < 0 or cost_cny < 0:
            raise ValueError("预算消耗不能为负")

        if self.calls + calls > self.max_calls:
            raise PoolExhausted(f"调用次数不足，剩余 {self.remaining()['calls']} 次")
        if self.tokens + tokens > self.max_tokens:
            raise PoolExhausted(f"token 预算不足，剩余 {self.remaining()['tokens']}")
        if self.cost_cny + cost_cny > self.max_cost_cny:
            raise PoolExhausted(f"金额预算不足，剩余 {self.remaining()['cost_cny']}")

        self.calls += calls
        self.tokens += tokens
        self.cost_cny += cost_cny

        slot = self.by_role.setdefault(role, {"calls": 0, "tokens": 0, "cost_cny": str(D0)})
        slot["calls"] += calls
        slot["tokens"] += tokens
        slot["cost_cny"] = str(Decimal(slot["cost_cny"]) + cost_cny)

    def snapshot(self) -> dict[str, Any]:
        return {
            "calls": self.calls,
            "tokens": self.tokens,
            "cost_cny": str(self.cost_cny),
            "by_role": json.loads(json.dumps(self.by_role, default=str)),
        }

    def restore(self, snap: Mapping[str, Any]) -> None:
        self.calls = int(snap["calls"])
        self.tokens = int(snap["tokens"])
        self.cost_cny = Decimal(str(snap["cost_cny"]))
        self.by_role = json.loads(json.dumps(snap["by_role"]))


# ---------------------------------------------------------------- 记录


class StepRecord(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    seq: int = Field(ge=1)
    role: str
    tool: str
    args: dict[str, Any]
    args_hash: str = Field(min_length=8)
    result_hash: str | None = None
    ok: bool
    cached: bool = False
    elapsed_ms: float = 0.0
    error: str | None = None


class CostEvent(BaseModel):
    """不可变追加费用事件（SG-14）：真实已发生的调用与费用绝不随决策检查点回滚而消失。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    seq: int = Field(ge=1)
    role: str
    tool: str
    calls: int = Field(ge=1)
    tokens: int = Field(ge=0)
    cost_cny: Decimal = Field(ge=D0)
    epoch: int = Field(ge=0)
    ok: bool = True
    recorded_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds"))


def hash_of(value: Any) -> str:
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


class Recorder:
    """调用记录：既在内存里，也能落成 JSONL 供离线回放。"""

    def __init__(self) -> None:
        self.records: list[StepRecord] = []

    def append(self, record: StepRecord) -> None:
        self.records.append(record)

    def truncate(self, length: int) -> None:
        del self.records[length:]

    def write_jsonl(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8") as fh:
            for rec in self.records:
                fh.write(json.dumps(rec.model_dump(), ensure_ascii=False) + "\n")

    @staticmethod
    def read_jsonl(path: Path) -> list[StepRecord]:
        return [
            StepRecord.model_validate(json.loads(line))
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]


# ---------------------------------------------------------------- 状态


class State(str, Enum):
    RUNNING = "running"
    PAUSED = "paused"
    TAKEN_OVER = "taken_over"


@dataclass(frozen=True)
class Checkpoint:
    label: str
    budget: dict[str, Any]
    records_len: int
    cache_keys: frozenset[str]


# ---------------------------------------------------------------- 主类


@dataclass
class Governor:
    """多角色的唯一调用入口。"""

    registry: ToolRegistry
    capabilities: CapabilitySet
    budget: PoolBudget = field(default_factory=PoolBudget)
    recorder: Recorder = field(default_factory=Recorder)
    state: State = State.RUNNING
    events: list[dict[str, Any]] = field(default_factory=list)
    cost_events: list[CostEvent] = field(default_factory=list)
    epoch: int = 0
    latest_snapshot: Any = None
    _tokens: dict[str, CapabilityToken] = field(default_factory=dict)
    _cache: dict[str, Any] = field(default_factory=dict)
    # 工作流检查点可以还原运行状态，人工持有的派发权只能显式 release。
    cache_enabled: bool = True
    _state_lock: RLock = field(default_factory=RLock, repr=False, compare=False)
    _manual_control: bool = field(default=False, init=False)

    @property
    def manual_control(self) -> bool:
        return self._manual_control or self.state is State.TAKEN_OVER

    # -------------------------------------------------- 令牌
    def issue(self, role: str) -> CapabilityToken:
        self.capabilities.get(role)  # 未定义角色直接报错
        token = CapabilityToken(
            token_id=f"{role}-{len(self._tokens) + 1}",
            role=role,
            issued_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        )
        self._tokens[token.token_id] = token
        self.events.append({"event": "issue", "role": role, "token": token.token_id})
        return token

    # -------------------------------------------------- 干预
    def pause(self, reason: str = "") -> None:
        self.state = State.PAUSED
        self.events.append({"event": "pause", "reason": reason})

    def resume(self) -> None:
        self.state = State.RUNNING
        self.events.append({"event": "resume"})

    def takeover(self, operator: str) -> None:
        self._manual_control = True
        self.state = State.TAKEN_OVER
        self.epoch += 1
        self.events.append({"event": "takeover", "operator": operator, "epoch": self.epoch})

    def release(self, operator: str = "") -> None:
        self._manual_control = False
        self.state = State.RUNNING
        self.epoch += 1
        self.events.append({"event": "release", "operator": operator, "epoch": self.epoch})

    def commit_snapshot(self, snapshot_epoch: int, payload: Any) -> bool:
        """提交快照前校验代次与接管状态：人工接管后的过期在途响应绝不得覆盖新快照。"""
        if self.manual_control or snapshot_epoch != self.epoch:
            self.events.append({
                "event": "stale_response_dropped",
                "snapshot_epoch": snapshot_epoch,
                "current_epoch": self.epoch,
                "state": self.state.value,
            })
            return False
        self.latest_snapshot = payload
        return True

    # -------------------------------------------------- 检查点
    def checkpoint(self, label: str = "") -> Checkpoint:
        return Checkpoint(
            label=label,
            budget=self.budget.snapshot(),
            records_len=len(self.recorder.records),
            cache_keys=frozenset(self._cache),
        )

    def rollback(self, cp: Checkpoint) -> None:
        """回滚决策检查点：计划预算、记录与缓存退回；已发生的追加费用事件 cost_events 永久保留。"""
        self.budget.restore(cp.budget)
        self.recorder.truncate(cp.records_len)
        for key in list(self._cache):
            if key not in cp.cache_keys:
                del self._cache[key]
        self.state = State.RUNNING
        self.events.append({"event": "rollback", "label": cp.label})

    # -------------------------------------------------- 调用
    def call(
        self,
        token: CapabilityToken,
        tool: str,
        handler: Callable[..., Any] | None = None,
        *,
        tokens: int = 0,
        cost_cny: Decimal = D0,
        **kwargs: Any,
    ) -> Any:
        with self._state_lock:
            epoch = self.epoch
            if self.state is State.PAUSED:
                raise Paused("流程已暂停")
            if self.manual_control:
                raise ManualTakeover("已由人工接管，机器调用被拒")

            seq = len(self.recorder.records) + 1
            started = time.perf_counter()
            args_hash = hash_of(kwargs)

            issued = self._tokens.get(token.token_id)
            if issued is not token:
                self._record(seq, token.role, tool, kwargs, args_hash, None, False, started, error="token")
                raise CapabilityDenied(f"令牌不可信：{token.token_id}")

            try:
                self.capabilities.authorize(issued.role, tool)
            except CapabilityDenied:
                self._record(seq, issued.role, tool, kwargs, args_hash, None, False, started, error="capability")
                raise

            key = f"{self.epoch}:{issued.role}:{tool}:{args_hash}"

            if self.cache_enabled and key in self._cache:
                self._record(seq, issued.role, tool, kwargs, args_hash, self._cache[key], True, started)
                return self._cache[key]

            try:
                self.budget.charge(issued.role, calls=1, tokens=tokens, cost_cny=cost_cny)
            except PoolExhausted as exc:
                self._record(seq, issued.role, tool, kwargs, args_hash, None, False, started, error="budget")
                raise exc

            fn = handler or self.registry.fn(tool)
        # 只在扣减预算和记录结果时持锁，工具执行期间允许人工接管。
        error = None
        value = None
        try:
            value = fn(**kwargs)
        except Exception as exc:
            error = str(exc)
            raise
        finally:
            with self._state_lock:
                self.cost_events.append(CostEvent(
                    seq=len(self.cost_events) + 1, role=issued.role, tool=tool,
                    calls=1, tokens=tokens, cost_cny=cost_cny, epoch=epoch, ok=error is None,
                ))
                if self.cache_enabled and error is None and epoch == self.epoch:
                    self._cache[key] = value
                self._record(len(self.recorder.records) + 1, issued.role, tool, kwargs, args_hash,
                             value, False, started, error=error)
        return value

    def _record(
        self,
        seq: int,
        role: str,
        tool: str,
        args: dict[str, Any],
        args_hash: str,
        value: Any,
        cached: bool,
        started: float,
        error: str | None = None,
    ) -> None:
        self.recorder.append(
            StepRecord(
                seq=seq,
                role=role,
                tool=tool,
                args=dict(args),
                args_hash=args_hash,
                result_hash=None if value is None else hash_of(value),
                ok=error is None,
                cached=cached,
                elapsed_ms=round((time.perf_counter() - started) * 1000, 3),
                error=error,
            )
        )

    # -------------------------------------------------- 统计
    def incurred_cost(self) -> dict[str, Any]:
        """按不可变追加费用事件汇总真实已发生消耗（不受 rollback 影响）。"""
        total_calls = sum(e.calls for e in self.cost_events)
        total_tokens = sum(e.tokens for e in self.cost_events)
        total_cny = sum((e.cost_cny for e in self.cost_events), D0)
        by_role: dict[str, dict[str, Any]] = {}
        for ev in self.cost_events:
            slot = by_role.setdefault(ev.role, {"calls": 0, "tokens": 0, "cost_cny": D0})
            slot["calls"] += ev.calls
            slot["tokens"] += ev.tokens
            slot["cost_cny"] += ev.cost_cny
        return {
            "events": len(self.cost_events),
            "calls": total_calls,
            "tokens": total_tokens,
            "cost_cny": str(total_cny),
            "by_role": {
                r: {"calls": v["calls"], "tokens": v["tokens"], "cost_cny": str(v["cost_cny"])}
                for r, v in by_role.items()
            },
        }

    def usage(self) -> dict[str, Any]:
        return {
            "remaining": self.budget.remaining(),
            "by_role": self.budget.by_role,
            "state": self.state.value,
            "manual_control": self.manual_control,
            "epoch": self.epoch,
            "incurred_cost": self.incurred_cost(),
        }


def sanitize_public_trace(gov: Governor) -> dict[str, Any]:
    """生成可供公开报告展示的脱敏治理轨迹：剔除能力令牌、原始参数、客户原文与账户明细。"""
    return {
        "state": gov.state.value,
        "manual_control": gov.manual_control,
        "epoch": gov.epoch,
        "incurred_cost": gov.incurred_cost(),
        "steps": [
            {
                "seq": rec.seq,
                "role": rec.role,
                "tool": rec.tool,
                "args_hash": rec.args_hash,
                "result_hash": rec.result_hash,
                "ok": rec.ok,
                "cached": rec.cached,
                "error": rec.error if rec.error in (None, "token", "capability", "budget") else "tool_error",
            }
            for rec in gov.recorder.records
        ],
        "interventions": [
            {"event": ev["event"], **{k: v for k, v in ev.items() if k in {"role", "epoch", "snapshot_epoch", "current_epoch"}}}
            for ev in gov.events
            if ev.get("event") != "issue"
        ],
    }


# ---------------------------------------------------------------- 回放


@dataclass(frozen=True)
class ReplayReport:
    total: int
    matched: int
    mismatched: tuple[int, ...]

    @property
    def consistent(self) -> bool:
        return not self.mismatched

    @property
    def consistency(self) -> float:
        return 1.0 if self.total == 0 else self.matched / self.total


def replay(records: Iterable[StepRecord], *, registry: ToolRegistry, capabilities: CapabilitySet) -> ReplayReport:
    """按记录重放：同一套 handler、同一批参数，结果哈希必须逐条一致。"""
    gov = Governor(registry=registry, capabilities=capabilities)
    token_by_role = {role: gov.issue(role) for role in capabilities.roles()}

    matched = 0
    mismatched: list[int] = []
    total = 0
    for rec in records:
        if not rec.ok or rec.result_hash is None:
            continue  # 失败步骤不复演（它的价值是审计，不是结果）
        total += 1
        value = gov.call(token_by_role[rec.role], rec.tool, **rec.args)
        if hash_of(value) == rec.result_hash:
            matched += 1
        else:
            mismatched.append(rec.seq)
    return ReplayReport(total=total, matched=matched, mismatched=tuple(mismatched))


__all__ = [
    "Capability",
    "CapabilityDenied",
    "CapabilitySet",
    "CapabilityToken",
    "Checkpoint",
    "CostEvent",
    "Governor",
    "ManualTakeover",
    "Paused",
    "PoolBudget",
    "PoolExhausted",
    "Recorder",
    "ReplayReport",
    "State",
    "StepRecord",
    "hash_of",
    "replay",
    "sanitize_public_trace",
]
