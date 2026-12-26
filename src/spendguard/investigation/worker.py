"""调查工作线程（A06）：领取轮次、单次派发、计费预扣/结算、故障恢复。

设计依据 docs/agent-upgrade/05、08：
- 只领取 queued 轮次，一次只允许一个消费者得到 fence；领取用短事务 + SKIP LOCKED（PG）；
- 派发前先落调用意图并预扣预算；只有 pending → dispatched 的实际更新者调用模型；
- 每次外部请求一个独立预扣；成功按实际 usage 结算，未知结果保留预留并标记 unknown；
- 租约过期不自动重发：轮次转 degraded、未决意图恢复为 unknown，等待显式新轮；
- 用户取消在发送前阻止调用；已发出的结果丢弃但仍按已知 usage 结算；
- 假 transport 用于测试并统计真实调用次数；不在此模块调用真实供应商。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable

from .store import InvestigationStore, StoreError, TERMINAL
from .usage import BudgetExceeded, Limits, UsageLedger


class UnknownOutcome(Exception):
    """模型请求已发出但结果未知（超时/断连），费用状态未知。"""


@dataclass(frozen=True)
class ModelRequest:
    owner: str
    run_id: str
    turn_no: int
    question: str
    state: dict[str, Any]
    intent_id: str
    charge_key: str


@dataclass(frozen=True)
class ModelOutcome:
    content: str = ""
    tokens: int | None = 0  # None = 供应商未返回 usage（未知，不是零）
    status: str = "completed"


Transport = Callable[[ModelRequest], ModelOutcome]


@dataclass
class WorkerConfig:
    lease_seconds: int = 60
    model_tokens: int = 100
    max_steps: int = 4


@dataclass
class InvestigationWorker:
    store: InvestigationStore
    usage: UsageLedger
    limits: Limits
    transport: Transport
    config: WorkerConfig = field(default_factory=WorkerConfig)
    model_calls: int = 0

    def _now(self, now: int | None) -> int:
        return int(now if now is not None else time.time())

    def run_once(self, *, now: int | None = None) -> dict[str, Any]:
        ts = self._now(now)
        claim = self.store.claim_next_turn(now=ts, lease_seconds=self.config.lease_seconds)
        if claim is None:
            return {"status": "idle"}
        return self.process(claim, now=now)

    def process(self, claim: dict[str, Any], *, now: int | None = None) -> dict[str, Any]:
        explicit_time = now is not None
        ts = self._now(now)
        owner, run_id, turn_no, fence = (
            claim["owner"], claim["run_id"], claim["turn_no"], int(claim["fence"]),
        )
        try:
            turn = self.store.get_turn(owner, run_id, turn_no, now=ts)
        except StoreError as exc:
            return {"status": "missing", "error": type(exc).__name__}
        if turn.cancel_requested:
            self._finish(owner, run_id, turn_no, fence, "cancelled", ts)
            return {"status": "cancelled", "model_calls": 0}
        if turn.status != "running":
            return {"status": "not_running", "model_calls": 0}
        if int(turn.state.get("step", 0)) >= self.config.max_steps:
            self._finish(owner, run_id, turn_no, fence, "degraded", ts)
            return {"status": "step_limit", "model_calls": 0}

        step = int(turn.state.get("step", 0)) + 1
        charge_key = f"call:{run_id}:{turn_no}:{fence}:{step}"
        try:
            reservation = self.usage.reserve_request(
                owner, charge_key=charge_key, calls=1, tokens=self.config.model_tokens,
                limits=self.limits, now=ts,
            )
        except (BudgetExceeded, ValueError, StoreError) as exc:
            self._finish(owner, run_id, turn_no, fence, "degraded", ts)
            return {"status": "budget_blocked", "error": type(exc).__name__, "model_calls": 0}

        intent_id = f"intent:{run_id}:{turn_no}:{fence}:{step}"
        try:
            registration = self.store.record_intent(
                owner, run_id, turn_no, intent_id=intent_id, call_id=charge_key, tool="model",
                args_hash=f"step-{step}", charge_key=reservation.charge_key,
                reserved_tokens=reservation.tokens, fence=fence, now=ts,
            )
        except StoreError:
            # 只有"本次新预扣且未绑定任何意图"才允许释放；旧 claim 重放不得动已发请求的预留
            if self.store.intent_status(owner, run_id, intent_id) is None:
                self.usage.release(reservation, now=ts)
                return {"status": "lease_lost", "model_calls": 0}
            return {"status": "replay_in_flight", "model_calls": 0}
        if not registration["registered"]:
            # 重复登记不是新请求：不释放、不调用
            return {"status": "duplicate", "model_calls": 0}

        if not self.store.mark_intent(owner, run_id, intent_id, "dispatched", fence=fence, now=ts):
            self.store.mark_intent(owner, run_id, intent_id, "unknown", fence=fence, now=ts)
            return {"status": "not_authorized", "model_calls": 0}

        # 取消可能在派发后、发送前到达：未发送则释放预留
        current = self.store.get_turn(owner, run_id, turn_no, now=ts)
        if current.cancel_requested:
            self.store.mark_intent(owner, run_id, intent_id, "unknown", fence=fence, now=ts)
            self.usage.release(reservation, now=ts)
            finished = self._finish(owner, run_id, turn_no, fence, "cancelled", ts)
            return {"status": "cancelled", "model_calls": 0, "finished": finished}

        if not self.store.renew_lease(
            owner, run_id, turn_no, fence, now=ts, lease_seconds=self.config.lease_seconds
        ):
            refreshed = self.store.get_turn(owner, run_id, turn_no, now=ts)
            if refreshed.cancel_requested:
                self.store.mark_intent(owner, run_id, intent_id, "unknown", fence=fence, now=ts)
                self.usage.release(reservation, now=ts)
                finished = self._finish(owner, run_id, turn_no, fence, "cancelled", ts)
                return {"status": "cancelled", "model_calls": 0, "finished": finished}
            # 续租失败：不得调用模型；本次尚未发送，可安全释放一次
            try:
                self.store.mark_intent(owner, run_id, intent_id, "unknown", fence=fence, now=ts)
            except StoreError:
                pass
            self.usage.release(reservation, now=ts)
            return {"status": "lease_lost", "model_calls": 0}

        request = ModelRequest(
            owner=owner, run_id=run_id, turn_no=turn_no, question=turn.question,
            state=dict(turn.state), intent_id=intent_id, charge_key=charge_key,
        )
        self.model_calls += 1
        try:
            outcome = self.transport(request)
        except UnknownOutcome:
            self._mark_unknown(owner, run_id, intent_id, fence, ts)
            finished = self._finish(owner, run_id, turn_no, fence, "degraded", ts)
            return {"status": "unknown", "model_calls": 1, "finished": finished}
        except Exception as exc:  # noqa: BLE001 - 供应商错误视为结果未知
            self._mark_unknown(owner, run_id, intent_id, fence, ts)
            finished = self._finish(owner, run_id, turn_no, fence, "degraded", ts)
            return {"status": "unknown", "error": type(exc).__name__, "model_calls": 1, "finished": finished}

        # 回包后重新核验当前时间、租约、fence、取消：迟到结果不得进入答案
        after = ts if explicit_time else self._now(None)
        latest = self.store.get_turn(owner, run_id, turn_no, now=after)
        lease_ok = (
            latest.status == "running"
            and latest.fence == fence
            and latest.lease_until > after
            and not latest.cancel_requested
        )
        if not lease_ok:
            self._settle_known_usage(reservation, outcome.tokens)
            recorded = self._persist_late_reply(owner, run_id, turn_no, intent_id, fence, after, outcome)
            if latest.cancel_requested:
                finished = self._finish(owner, run_id, turn_no, fence, "cancelled", after)
                return {"status": "cancelled_after_send", "model_calls": 1,
                        "tokens": outcome.tokens, "finished": finished, "late": recorded}
            return {"status": "stale_reply", "model_calls": 1, "tokens": outcome.tokens, "late": recorded}

        if outcome.tokens is None:
            self._mark_unknown(owner, run_id, intent_id, fence, after)
            finished = self._finish(owner, run_id, turn_no, fence, "degraded", after)
            return {"status": "unknown_usage", "model_calls": 1, "finished": finished}
        if int(outcome.tokens) > reservation.tokens:
            self._mark_unknown(owner, run_id, intent_id, fence, after)
            self.store.append_event(
                owner, run_id, turn_no, "usage_mismatch",
                {"reserved": reservation.tokens, "reported": int(outcome.tokens), "intent_id": intent_id},
                now=after,
            )
            finished = self._finish(owner, run_id, turn_no, fence, "degraded", after)
            return {"status": "usage_exceeds_reservation", "model_calls": 1,
                    "tokens": int(outcome.tokens), "finished": finished}

        actual_tokens = int(outcome.tokens)
        try:
            # 先结算、后 consumed：结算写失败时意图仍是 dispatched，恢复为 unknown/reserved
            self.usage.settle(reservation, tokens=actual_tokens, now=after)
        except Exception:
            finished = self._finish(owner, run_id, turn_no, fence, "degraded", after)
            return {"status": "settle_failed", "model_calls": 1, "finished": finished}
        try:
            self.store.mark_intent(owner, run_id, intent_id, "consumed", fence=fence, now=after)
        except StoreError:
            # 已被恢复为 unknown/consumed：以数据库状态为准，不重发
            pass
        self.store.append_event(
            owner, run_id, turn_no, "model_reply",
            {"status": outcome.status, "tokens": actual_tokens, "intent_id": intent_id}, now=after,
        )
        self.store.save_state(
            owner, run_id, turn_no, fence,
            {**turn.state, "step": step, "last_status": outcome.status}, now=after,
        )
        finished = self._finish(
            owner, run_id, turn_no, fence,
            outcome.status if outcome.status in TERMINAL else "completed", after,
        )
        return {"status": outcome.status, "model_calls": 1, "tokens": actual_tokens, "finished": finished}

    def _mark_unknown(self, owner: str, run_id: str, intent_id: str, fence: int, ts: int) -> None:
        try:
            self.store.mark_intent(owner, run_id, intent_id, "unknown", fence=fence, now=ts)
        except StoreError:
            pass

    def _settle_known_usage(self, reservation, tokens: int | None) -> None:  # noqa: ANN001
        if tokens is None:
            return
        try:
            self.usage.settle(reservation, tokens=max(0, min(int(tokens), reservation.tokens)),
                              now=self._now(None))
        except Exception:  # noqa: BLE001 - 迟到/未知场景保留原状
            pass

    def _persist_late_reply(
        self, owner: str, run_id: str, turn_no: int, intent_id: str, fence: int, ts: int, outcome: ModelOutcome,
    ) -> bool:
        try:
            self.store.mark_intent(owner, run_id, intent_id, "unknown", fence=fence, now=ts)
        except StoreError:
            pass
        try:
            self.store.append_event(
                owner, run_id, turn_no, "late_reply",
                {"tokens": outcome.tokens, "status": outcome.status, "intent_id": intent_id}, now=ts,
            )
            return True
        except StoreError:
            return False

    def recover_expired(self, *, now: int | None = None) -> list[dict[str, Any]]:
        """租约过期：轮次 degraded、意图 unknown；不重发、预算预留保留。"""
        return self.store.recover_expired_turns(now=self._now(now))

    def _finish(self, owner: str, run_id: str, turn_no: int, fence: int, status: str, ts: int) -> bool:
        try:
            self.store.complete_turn(owner, run_id, turn_no, fence, status, now=ts)
            return True
        except StoreError:
            return False


__all__ = [
    "InvestigationWorker",
    "ModelOutcome",
    "ModelRequest",
    "Transport",
    "UnknownOutcome",
    "WorkerConfig",
]
