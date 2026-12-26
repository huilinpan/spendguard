"""Harness：所有工具调用的唯一入口。

它管四件事（对应 AGENTS.md 的治理要求）：
1. **白名单**：未注册、或不在本流程允许列表里的工具，直接拒绝；
2. **预算**：调用次数 / token 上限，超了抛 `BudgetExceeded`，不是静默降级；
3. **幂等**：同一工具 + 同一参数，在本任务内只真正执行一次；
4. **审计**：每次调用（含被拒、含命中缓存）都留一条记录，事后可追溯。

模型不直接持有工具句柄——它只能拿到 `Harness.call`。
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from pydantic import BaseModel, ConfigDict, Field


class ToolDenied(PermissionError):
    """越权或未注册。"""


class BudgetExceeded(RuntimeError):
    """预算耗尽。"""


class ToolFailed(RuntimeError):
    """工具执行失败。"""


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    read_only: bool = True
    token_cost: int = 0


@dataclass
class Budget:
    max_calls: int = 12
    max_tokens: int = 4000
    calls: int = 0
    tokens: int = 0

    def remaining_calls(self) -> int:
        return max(0, self.max_calls - self.calls)

    def remaining_tokens(self) -> int:
        return max(0, self.max_tokens - self.tokens)


class AuditRecord(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    seq: int = Field(ge=1)
    tool: str
    args_hash: str = Field(min_length=8)
    ok: bool
    cached: bool
    elapsed_ms: float
    error: str | None = None


class ToolRegistry:
    def __init__(self) -> None:
        self._specs: dict[str, ToolSpec] = {}
        self._fns: dict[str, Callable[..., Any]] = {}

    def register(self, spec: ToolSpec, fn: Callable[..., Any]) -> None:
        if spec.name in self._specs:
            raise ValueError(f"工具重复注册：{spec.name}")
        self._specs[spec.name] = spec
        self._fns[spec.name] = fn

    def spec(self, name: str) -> ToolSpec:
        if name not in self._specs:
            raise ToolDenied(f"工具未注册：{name}")
        return self._specs[name]

    def fn(self, name: str) -> Callable[..., Any]:
        if name not in self._fns:
            raise ToolDenied(f"工具未注册：{name}")
        return self._fns[name]

    def names(self) -> tuple[str, ...]:
        return tuple(self._specs)


def _hash_args(kwargs: Mapping[str, Any]) -> str:
    raw = json.dumps(kwargs, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


@dataclass
class Harness:
    registry: ToolRegistry
    allowed: frozenset[str]
    budget: Budget = field(default_factory=Budget)
    records: list[AuditRecord] = field(default_factory=list)
    _cache: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        unknown = set(self.allowed) - set(self.registry.names())
        if unknown:
            raise ToolDenied(f"白名单里有未注册的工具：{sorted(unknown)}")

    def call(self, name: str, *, use_cache: bool = True, **kwargs: Any) -> Any:
        seq = len(self.records) + 1
        started = time.perf_counter()
        args_hash = _hash_args(kwargs)
        key = f"{name}:{args_hash}"

        # 1) 白名单
        if name not in self.allowed:
            self._audit(seq, name, args_hash, ok=False, cached=False, started=started, error="denied")
            raise ToolDenied(f"流程无权调用工具：{name}")
        spec = self.registry.spec(name)

        # 2) 幂等（可定向禁用：状态会变化的工具不能缓存拒绝）
        if use_cache and key in self._cache:
            self._audit(seq, name, args_hash, ok=True, cached=True, started=started)
            return self._cache[key]

        # 3) 预算
        if self.budget.remaining_calls() <= 0:
            self._audit(seq, name, args_hash, ok=False, cached=False, started=started, error="budget")
            raise BudgetExceeded(f"调用次数已达上限 {self.budget.max_calls}")
        if self.budget.remaining_tokens() < spec.token_cost:
            self._audit(seq, name, args_hash, ok=False, cached=False, started=started, error="budget")
            raise BudgetExceeded(f"token 预算不足，需要 {spec.token_cost}")

        # 4) 执行
        self.budget.calls += 1
        self.budget.tokens += spec.token_cost
        try:
            value = self.registry.fn(name)(**kwargs)
        except Exception as exc:  # noqa: BLE001
            self._audit(seq, name, args_hash, ok=False, cached=False, started=started, error=str(exc))
            raise ToolFailed(f"{name} 执行失败：{exc}") from exc

        if use_cache:
            self._cache[key] = value
        self._audit(seq, name, args_hash, ok=True, cached=False, started=started)
        return value

    def _audit(
        self,
        seq: int,
        tool: str,
        args_hash: str,
        *,
        ok: bool,
        cached: bool,
        started: float,
        error: str | None = None,
    ) -> None:
        self.records.append(
            AuditRecord(
                seq=seq,
                tool=tool,
                args_hash=args_hash,
                ok=ok,
                cached=cached,
                elapsed_ms=round((time.perf_counter() - started) * 1000, 3),
                error=error,
            )
        )
