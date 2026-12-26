"""调查后台服务（A06 二次返修）：账户隔离、统一派发、补件恢复与原子落盘。

- create_run：先校验同源原件/归档类型，再原子创建调查、首问与幂等记录；失败不留下任务；
- run_once / resume：只处理目标 owner/run/turn，绝不跨企业取任务；resume 支持真正缺件补件；
- 每次模型调用走统一的预算/意图/租约/超时逻辑，timeout/remaining_ms 原样下传；
- 答案、事件、状态与终态在同一事务提交（finalize_turn），过期调查不可读。
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import date
from typing import Any, Callable

from ..app.workspace import Workspace, WorkspaceError
from .loop import Investigator, Limits
from .mcp_bridge import InvestigationMCP
from .model import ChatModel
from .native_v4 import V4, V4Options
from .source import ContractDocument, Chunk, load_contract
from .store import Conflict, Expired, InvestigationStore, InvalidState, NotFound, StoreError
from .tools import WorkspaceSource
from .types import Scope, ToolName
from .usage import BudgetExceeded, Limits as UsageLimits, UsageLedger
from .history import format_history_context
from .worker import UnknownOutcome


class UsageMismatch(RuntimeError):
    pass


class SettlementFailed(RuntimeError):
    pass


class StaleResult(RuntimeError):
    pass


class CancelledResult(RuntimeError):
    pass


@dataclass
class ServiceConfig:
    lease_seconds: int = 60
    model_tokens: int = 100
    poll_seconds: float = 0.5
    max_model_calls: int = 6
    max_tool_calls: int = 5
    max_ms: int = 45_000
    contract_review: bool = False


def review_options():
    return V4Options(sufficiency=True, sufficiency_prompt_v2=True, semantic_guard_v2=True,
                     exclusive_finish=True, targeted_feedback=True, related_review=True,
                     explain_abstention=True)


def investigation_model(transport, *, context="", contract_review=False):
    options = dict(protocol_version=V4, v4=review_options()) if contract_review else {}
    return ChatModel(transport=transport, context=context, enabled=True, **options)


def review_summary(result):
    checks = [event.payload for event in result.events if event.kind == "related_review"]
    last = checks[-1] if checks else {}
    return {"corrections": result.corrections, "abstain": result.abstain,
            "returned": last.get("indexed", 0), "checked": last.get("checked", 0),
            "cited": last.get("cited", 0) if result.claims else 0,
            "pending": last.get("unread", 0)}


class InvestigationService:
    def __init__(
        self, db: Any, transport: Callable[..., dict[str, Any]], *,
        limits: UsageLimits | None = None, config: ServiceConfig | None = None,
    ) -> None:
        self.db = db
        self.transport = transport
        self.usage_limits = limits or UsageLimits(
            global_calls=1000, company_calls=1000, global_tokens=10_000_000, company_tokens=10_000_000
        )
        self.config = config or ServiceConfig()
        self.store = InvestigationStore(db)
        self.usage = UsageLedger(db)
        self.stop_event = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._call_counter: dict[tuple[str, str, int], int] = {}
        self._token_totals: dict[tuple[str, str, int], int] = {}
        self.transport_calls = 0

    # ---------------------------------------------------------------- 生命周期
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self.stop_event.clear()
        self._thread = threading.Thread(target=self.loop, name="investigation-service", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout=5)

    def wake(self) -> None:
        self._wake.set()

    def loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                self.store.cleanup()
                self.recover_expired()
                self.run_once()
            except Exception:  # noqa: BLE001 - 单个任务异常不得终止消费者
                pass
            self._wake.wait(self.config.poll_seconds)
            self._wake.clear()

    def recover_expired(self, *, now: int | None = None) -> list[dict[str, Any]]:
        recovered = self.store.recover_expired_turns(now=now)
        # 已知实耗但结算未完成：重连后补账一次（不再调用模型）
        self.usage.reconcile()
        return recovered

    # ---------------------------------------------------------------- 建调查
    def create_run(
        self, owner: str, company: str, report: dict[str, Any], question: str, *,
        contract_attachment: Any | None = None, now: int | None = None,
        idempotency_key: str | None = None, emit_queued: bool = False,
        client_request_hash: str | None = None,
    ) -> dict[str, str]:
        contract = ((report.get("sources") or {}).get("contract") or {})
        contract_hash = contract.get("sha256") if isinstance(contract, dict) else None
        contract_type = contract.get("type") if isinstance(contract, dict) else None
        document: ContractDocument | None = None
        if contract_attachment is not None:
            if not contract_hash:
                raise InvalidState("归档缺少合同摘要，禁止上传取证")
            document = load_contract(
                contract_attachment.data, contract_attachment.filename,
                expected_sha256=contract_hash, source_type=contract_type,
            )
            contract_attachment = None  # 解析后不保留原始字节
        workspace = Workspace(self.db, owner, company)
        report_key = workspace.archive(report)
        ledger = report.get("ledger") or {}
        available = bool(ledger.get("available"))
        version = int(ledger.get("version") or 0) if available else None
        run_id = uuid.uuid4().hex[:16]
        request_hash = hashlib.sha256(
            f"{owner}|{company}|{report_key}|{question}|{contract_hash or ''}".encode("utf-8")
        ).hexdigest()
        if client_request_hash:
            request_hash = client_request_hash
        scope = {
            "run_id": run_id, "owner": owner, "company": company, "report_key": report_key,
            "report_as_of": str(report.get("as_of") or date.today().isoformat()),
            "ledger_version": version, "ledger_available": available,
            "contract_hash": contract_hash, "allowed_tools": [tool.value for tool in ToolName],
        }
        actual_run = self.store.begin_create_run(
            owner, key=(f"client:{idempotency_key}" if idempotency_key else f"create:{request_hash}"),
            operation="create", request_hash=request_hash,
            run_id=run_id, report_id=report_key, ledger_version=version or 0,
            source_hash=str(contract_hash or ""), mode="uploaded", question=question,
            company=company, scope=scope, contract_document=document,
            emit_queued=emit_queued, now=now,
        )
        return {"run_id": actual_run, "report_id": report_key, "turn_no": "1"}

    # ---------------------------------------------------------------- 执行
    def run_once(self, *, now: int | None = None) -> dict[str, Any]:
        claim = self.store.claim_next_turn(now=now, lease_seconds=self.config.lease_seconds)
        if claim is None:
            return {"status": "idle"}
        return self._run_turn(claim, now=now)

    def _archived_contract_type(self, owner: str, company: str, report_id: str) -> str | None:
        raw = Workspace(self.db, owner, company).read_report(report_id)
        contract = ((raw.get("sources") or {}).get("contract") or {})
        value = contract.get("type") if isinstance(contract, dict) else None
        return str(value) if value else None

    def resume(
        self, owner: str, run_id: str, turn_no: int, *,
        contract_attachment: Any | None = None, now: int | None = None,
    ) -> dict[str, Any]:
        run = self.store.get_run(owner, run_id, now=now)
        turn = self.store.get_turn(owner, run_id, turn_no, now=now)
        if turn.status not in ("waiting_input",):
            raise InvalidState("只有等待补件的轮次可恢复")
        if contract_attachment is not None:
            if not run.source_hash:
                raise InvalidState("调查缺少合同摘要，禁止补件")
            company = self.store.run_scope(owner, run_id)[0]
            source_type = self._archived_contract_type(owner, company, run.report_id)
            document = load_contract(
                contract_attachment.data, contract_attachment.filename,
                expected_sha256=run.source_hash, source_type=source_type,
            )
            self.store.save_contract_document(owner, run_id, document, now=now)
        elif self.store.get_contract_document(owner, run_id) is None:
            raise InvalidState("缺少合同原件，不能空补件")
        claim = self.store.resume_and_claim(
            owner, run_id, turn_no, now=now, lease_seconds=self.config.lease_seconds
        )
        return self._run_turn(claim, now=now)

    def _history_context(self, owner: str, run_id: str) -> str:
        """只传结构化主张/证据号/缺口，不传展示文案、答案原文或合同摘录。"""
        return format_history_context(self.store.recent_answers(owner, run_id, limit=2))

    def _build_contract(self, owner: str, run_id: str) -> ContractDocument | None:
        data = self.store.get_contract_document(owner, run_id)
        if not data:
            return None
        chunks = tuple(
            Chunk(chunk_id=c["chunk_id"], page=c["page"],
                  line_range=tuple(c["line_range"]) if c["line_range"] else None,
                  start=c["start"], end=c["end"], text_hash=c["text_hash"], text=c["text"])
            for c in data["chunks"]
        )
        return ContractDocument(
            doc_hash=data["doc_hash"], filename=data["filename"], kind=data["kind"],
            parser_version=data["parser_version"], total_pages=data["total_pages"],
            pages_read=data["pages_read"], chunks=chunks, text=data["text"],
            empty_pages=tuple(data["empty_pages"]), partial=data["partial"],
            line_count=data["line_count"], truncated_chars=data["truncated_chars"],
            truncated_chunks=data["truncated_chunks"], indexed_line_end=data["indexed_line_end"],
        )

    def _run_turn(self, claim: dict[str, Any], *, now: int | None = None) -> dict[str, Any]:
        owner, run_id = claim["owner"], claim["run_id"]
        turn_no, fence = claim["turn_no"], int(claim["fence"])
        started = time.monotonic()
        ts = int(now if now is not None else time.time())
        turn = self.store.get_turn(owner, run_id, turn_no, now=ts)
        if turn.cancel_requested:
            self.store.finalize_turn(owner, run_id, turn_no, fence, "cancelled", now=ts)
            return {"status": "cancelled", "model_calls": 0}
        company, scope_json = self.store.run_scope(owner, run_id)
        try:
            scope = Scope(**scope_json)
        except Exception:  # noqa: BLE001
            self.store.finalize_turn(owner, run_id, turn_no, fence, "failed", now=ts)
            return {"status": "bad_scope", "model_calls": 0}
        used_models = int(turn.state.get("model_calls_total", 0))
        used_tools = int(turn.state.get("tool_calls_total", 0))
        used_ms = int(turn.state.get("elapsed_ms", 0))
        token_key = (owner, run_id, turn_no)
        self._token_totals[token_key] = int(turn.state.get("reported_tokens_total", 0))
        try:
            self.store.append_event(owner, run_id, turn_no, "started",
                                    {"turn": turn_no, "status": "running"}, now=int(time.time()))
        except StoreError:
            pass
        remaining_ms = self.config.max_ms - used_ms
        remaining_models = self.config.max_model_calls - used_models
        remaining_tools = self.config.max_tool_calls - used_tools
        if remaining_models <= 0 or remaining_ms <= 0:
            self.store.finalize_turn(
                owner, run_id, turn_no, fence, "degraded",
                state={"model_calls_total": used_models, "tool_calls_total": used_tools,
                       "elapsed_ms": used_ms,
                       "reported_tokens_total": self._token_totals.get(token_key, 0)},
                event={"kind": "budget_exhausted", "payload": {
                    "model_calls_total": used_models, "tool_calls_total": used_tools,
                    "elapsed_ms": used_ms}},
                now=int(time.time()),
            )
            return {"status": "budget_exhausted", "model_calls": 0}
        mcp = InvestigationMCP(
            scope=scope, source=WorkspaceSource(Workspace(self.db, owner, company)),
            contract_document=self._build_contract(owner, run_id),
            **({"protocol_version": V4} if self.config.contract_review else {}),
            observer=lambda kind, payload: self._observe_tool(owner, run_id, turn_no, kind, payload),
        )
        model = investigation_model(
            transport=lambda messages, tools, **kw: self._dispatch_model_call(
                claim, messages, tools, **kw
            ),
            contract_review=self.config.contract_review, context=self._history_context(owner, run_id),
        )
        try:
            result = Investigator(
                question=turn.question, mcp=mcp, model=model,
                limits=Limits(
                    max_model_calls=remaining_models,
                    max_tool_calls=remaining_tools,
                    max_ms=remaining_ms,
                ),
            ).run()
        except (TimeoutError, UnknownOutcome):
            return self._finish_turn(owner, run_id, turn_no, fence, "degraded", model.calls)
        except (UsageMismatch, SettlementFailed):
            return self._finish_turn(owner, run_id, turn_no, fence, "degraded", model.calls)
        except StaleResult:
            return self._finish_turn(owner, run_id, turn_no, fence, "degraded", model.calls)
        except CancelledResult:
            return self._finish_turn(owner, run_id, turn_no, fence, "cancelled", model.calls)
        except Exception:  # noqa: BLE001 - 断连/未知异常：状态落盘，不自动重发
            return self._finish_turn(owner, run_id, turn_no, fence, "degraded", model.calls)
        finally:
            mcp.close()
        status = "completed" if result.completed else (
            "waiting_input" if "input" in result.stop_reason.value else "degraded"
        )
        evidence = [
            {"id": item.id, "kind": item.kind.value, "locator": item.locator, "digest": item.digest}
            for item in result.state.evidence
        ]
        claims = [
            {"kind": claim_item.kind.value, "refs": list(claim_item.refs), "display": claim_item.display()}
            for claim_item in result.claims
        ]
        answer = {
            "question": turn.question, "answer": result.answer, "claims": claims,
            "evidence": evidence, "gaps": [gap.value for gap in result.gaps],
        }
        if self.config.contract_review and result.completed:
            answer["review"] = review_summary(result)
        state = {
            "step": used_models + result.model_calls,
            "model_calls_total": used_models + result.model_calls,
            "tool_calls_total": used_tools + result.tool_calls,
            "elapsed_ms": used_ms + int((time.monotonic() - started) * 1000),
            "reported_tokens_total": self._token_totals.get(token_key, 0),
            "last_status": status,
        }
        finalized = self.store.finalize_turn(
            owner, run_id, turn_no, fence, status, answer=answer, state=state,
            event={"kind": "answer", "payload": {
                "model_calls": result.model_calls,
                "tool_calls": result.tool_calls, "evidence_ids": [item["id"] for item in evidence],
            }},
            now=int(time.time()),
        )
        actual = self.store.get_turn(owner, run_id, turn_no).status
        if not finalized:
            return {"status": actual, "model_calls": model.calls}
        return {"status": actual, "model_calls": model.calls, "answer": result.answer}

    def _finish_turn(
        self, owner: str, run_id: str, turn_no: int, fence: int, status: str, model_calls: int,
    ) -> dict[str, Any]:
        """以当前时间原子结束轮次：状态/事件/终态一致，过期或旧 fence 不写任何内容。"""
        try:
            current = self.store.get_turn(owner, run_id, turn_no)
            state = dict(current.state)
        except StoreError:
            state = {}
        state["reported_tokens_total"] = self._token_totals.get((owner, run_id, turn_no), 0)
        finalized = self.store.finalize_turn(
            owner, run_id, turn_no, fence, status, state=state,
            event={"kind": "turn_end", "payload": {"model_calls": model_calls}},
            now=int(time.time()),
        )
        try:
            actual = self.store.get_turn(owner, run_id, turn_no).status
        except StoreError:
            actual = status
        return {"status": actual, "model_calls": model_calls, "finalized": finalized}

    # ---------------------------------------------------------------- 统一派发
    def _observe_tool(self, owner: str, run_id: str, turn_no: int, kind: str, payload: dict[str, Any]) -> None:
        """工具执行/模型进度事件：只写脱敏字段（工具名、状态、证据号、耗时）。"""
        if kind not in ("tool_started", "tool_finished"):
            return
        event = {"turn": turn_no, **payload}
        if kind == "tool_started":
            event["status"] = "running"
        try:
            self.store.append_event(owner, run_id, turn_no, kind, event, now=int(time.time()))
        except StoreError:
            pass

    def _dispatch_model_call(self, claim, messages, tools, **kwargs):  # noqa: ANN001
        owner, run_id = claim["owner"], claim["run_id"]
        turn_no, fence = claim["turn_no"], int(claim["fence"])
        ts = int(time.time())
        key = (owner, run_id, turn_no)
        n = self._call_counter.get(key, 0) + 1
        self._call_counter[key] = n
        charge_key = f"svc:{run_id}:{turn_no}:{fence}:{n}"
        try:
            if not self.store.renew_lease(owner, run_id, turn_no, fence, now=ts,
                                          lease_seconds=self.config.lease_seconds):
                raise StaleResult("租约已失效")
            reservation = self.usage.reserve_request(
                owner, charge_key=charge_key, calls=1, tokens=self.config.model_tokens,
                limits=self.usage_limits, now=ts,
            )
            registration = self.store.record_intent(
                owner, run_id, turn_no, intent_id=charge_key, call_id=charge_key, tool="model",
                args_hash=f"call-{n}", charge_key=reservation.charge_key,
                reserved_tokens=reservation.tokens, fence=fence, now=ts,
            )
            if not registration["registered"]:
                raise Conflict("重复派发请求被拒绝")
            if not self.store.mark_intent(owner, run_id, charge_key, "dispatched", fence=fence, now=ts):
                raise Conflict("派发资格已被占用")
        except StoreError as exc:
            raise StaleResult(str(exc)) from exc
        self.transport_calls += 1
        try:
            try:
                import inspect

                parameters = inspect.signature(self.transport).parameters
                accepts = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters.values()) or any(
                    name in parameters for name in ("timeout", "remaining_ms")
                )
            except (TypeError, ValueError):
                accepts = False
            response = self.transport(messages, tools, **kwargs) if accepts else self.transport(messages, tools)
        except Exception:
            # 断连/超时/非法回复：结果未知，标记 unknown 并保留预扣，不自动重发
            try:
                self.store.mark_intent(owner, run_id, charge_key, "unknown", fence=fence, now=ts)
            except StoreError:
                pass
            raise
        after = int(time.time())
        try:
            latest = self.store.get_turn(owner, run_id, turn_no, now=after)
        except StoreError as exc:
            raise StaleResult(str(exc)) from exc
        usage = response.get("usage") if isinstance(response, dict) else None
        tokens = usage.get("total_tokens") if isinstance(usage, dict) else None
        known = int(tokens) if tokens is not None else None
        token_key = (owner, run_id, turn_no)
        if known is not None and known > reservation.tokens:
            try:
                self.store.mark_intent(owner, run_id, charge_key, "unknown", fence=fence, now=after)
            except StoreError:
                pass
            self.store.append_event(
                owner, run_id, turn_no, "usage_mismatch",
                {"reserved": reservation.tokens, "reported": known, "intent_id": charge_key}, now=after,
            )
            raise UsageMismatch(f"实际用量 {known} 超过预留 {reservation.tokens}")
        if known is not None:
            # 记录已知实耗：即使随后取消/迟到/结算失败，重连对账也能补记一次
            self._token_totals[token_key] = self._token_totals.get(token_key, 0) + known
            try:
                self.usage.mark_actual(owner, charge_key, tokens=known, now=after)
            except Exception:  # noqa: BLE001
                pass
        stale = (latest.status != "running" or latest.fence != fence or latest.lease_until <= after)
        if latest.cancel_requested or stale:
            if known is not None:
                try:
                    self.usage.settle(reservation, tokens=known, now=after)
                except Exception:  # noqa: BLE001 - 留给恢复对账
                    pass
            try:
                self.store.mark_intent(owner, run_id, charge_key, "unknown", fence=fence, now=after)
            except StoreError:
                pass
            if latest.cancel_requested:
                raise CancelledResult("取消后回包")
            raise StaleResult("迟到回包")
        if known is None:
            try:
                self.store.mark_intent(owner, run_id, charge_key, "unknown", fence=fence, now=after)
            except StoreError:
                pass
            return response
        try:
            self.usage.settle(reservation, tokens=known, now=after)
        except Exception as exc:  # noqa: BLE001 - 结算失败不得标记 consumed
            try:
                self.store.mark_intent(owner, run_id, charge_key, "unknown", fence=fence, now=after)
            except StoreError:
                pass
            raise SettlementFailed(str(exc)) from exc
        try:
            self.store.mark_intent(owner, run_id, charge_key, "consumed", fence=fence, now=after)
        except StoreError:
            pass
        return response

    # ---------------------------------------------------------------- 追问 / 答案
    def ask_followup(self, owner: str, run_id: str, question: str, *, now: int | None = None) -> int:
        return self.store.create_turn(owner, run_id, question, now=now)

    def answer(self, owner: str, run_id: str, turn_no: int, *, now: int | None = None) -> dict[str, Any] | None:
        return self.store.get_answer(owner, run_id, turn_no, now=now)


__all__ = ["CancelledResult", "InvestigationService", "ServiceConfig", "StaleResult", "UsageMismatch"]
