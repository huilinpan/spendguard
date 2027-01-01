"""A07 调查 HTTP 与 SSE 接口（返修版）。

- 仅企业账户；Cookie 每次请求/每批事件重验企业、登录与有效期；
- 创建/追问/补件/取消：客户端 Idempotency-Key + 请求指纹，错误请求零副作用；
- 补件先验原件，再在同一短事务写入底本、幂等登记、同轮入队与 queued 事件，HTTP 立即 202；
- 证据对外使用调查内稳定引用 `t<轮次>-e<内部号>`；历史答案、事件、抽屉共用同一标识；
- SSE 每批重验 Cookie，空批也检查当前活动轮次是否终态且游标追平；旧轮终态不截断新轮。
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import time
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from .workspace import Workspace, WorkspaceError

from ..investigation.service import InvestigationService
from ..investigation.source import (
    ContractAttachment,
    SourceError,
    SourceErrorCode,
    load_contract,
)
from ..investigation.store import Conflict, Expired, InvalidState, NotFound, StoreError
from ..investigation.usage import BudgetExceeded

COOKIE = "sg_workspace"
TERMINAL = {"completed", "degraded", "failed", "cancelled", "waiting_input"}
router = APIRouter(prefix="/api/investigations", tags=["企业调查"])


class SourceIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    filename: str = Field(min_length=1, max_length=120)
    content_b64: str = Field(min_length=1, max_length=21_000_000)


class CreateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    report_id: str = Field(min_length=1, max_length=64)
    question: str = Field(min_length=1, max_length=500)
    consent: StrictBool = False
    source: SourceIn | None = None


class TurnBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_turn: int = Field(ge=1)
    question: str = Field(min_length=1, max_length=500)
    consent: StrictBool = False


class SourceBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_turn: int = Field(ge=1)
    source: SourceIn
    consent: StrictBool = False


class CancelBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_turn: int = Field(ge=1)


def stable_ref(turn: int, ref: str) -> str:
    return f"t{turn}-{ref}"


def split_ref(ref: str) -> tuple[int | None, str]:
    if ref.startswith("t") and "-e" in ref:
        head, tail = ref[1:].split("-", 1)
        if head.isdigit() and tail.startswith("e") and tail[1:].isdigit():
            return int(head), tail
    return None, ref


def present_answer(turn: int, answer: dict[str, Any] | None) -> dict[str, Any] | None:
    if not answer:
        return None
    evidence = []
    mapping: dict[str, str] = {}
    for item in answer.get("evidence") or []:
        stable = stable_ref(turn, item["id"])
        mapping[item["id"]] = stable
        evidence.append({**item, "id": stable, "internal_id": item["id"]})
    claims = []
    for claim in answer.get("claims") or []:
        claims.append({**claim, "refs": [mapping.get(ref, ref) for ref in claim.get("refs") or []]})
    return {**answer, "turn": turn, "evidence": evidence, "claims": claims}


def present_events(events: list[dict[str, Any]]) -> list[tuple[int, str, dict[str, Any]]]:
    presented = []
    for event in events:
        payload = dict(event["payload"] or {})
        turn = int(event["turn_no"])
        if isinstance(payload.get("refs"), list):
            payload["refs"] = [stable_ref(turn, ref) for ref in payload["refs"]]
        if isinstance(payload.get("evidence_ids"), list):
            payload["evidence_ids"] = [stable_ref(turn, ref) for ref in payload["evidence_ids"]]
        payload.update({"turn": turn, "seq": event["seq"]})
        presented.append((int(event["seq"]), event["kind"], payload))
    return presented


def _space(request: Request) -> Workspace:
    token = request.cookies.get(COOKIE, "")
    if not token:
        raise WorkspaceError("请先登录企业账户", 401)
    space = request.app.state.database.resolve(token)
    if not space.company:
        if token.startswith("g."):
            raise WorkspaceError("访客不能使用调查功能", 403)
        raise WorkspaceError("登录已过期，请刷新页面重新登录", 401)
    if space.access and not space.access.enterprise:
        raise WorkspaceError("完整调查记录需要全企业授权", 403)
    return space


def _service(request: Request) -> InvestigationService:
    service = getattr(request.app.state, "investigation_service", None)
    if service is None:
        raise WorkspaceError("调查服务未启用", 503)
    return service


def _key(request: Request) -> str:
    key = (request.headers.get("Idempotency-Key") or "").strip()
    if not key or len(key) > 128:
        raise WorkspaceError("缺少有效的 Idempotency-Key", 400)
    return key


def _attachment(body: SourceIn) -> ContractAttachment:
    try:
        data = base64.b64decode(body.content_b64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise WorkspaceError("附件编码格式错误", 400) from exc
    if not data:
        raise WorkspaceError("附件为空", 400)
    if len(data) > 15 * 1024 * 1024:
        raise WorkspaceError("附件超过 15 MiB", 413)
    return ContractAttachment(data=data, filename=body.filename)


def _owned(service: InvestigationService, space: Workspace, run_id: str) -> Any:
    run = service.store.get_run(space.owner, run_id)
    company, _scope = service.store.run_scope(space.owner, run_id)
    if company != space.company:
        raise NotFound(run_id)
    return run


def _status_of(service: InvestigationService, owner: str, run_id: str) -> dict[str, Any]:
    turns = service.store.list_turns(owner, run_id)
    active = turns[-1] if turns else None
    return {
        "turn": active["turn"] if active else 0,
        "status": active["status"] if active else "queued",
        "turns": turns,
    }


def _budget_ok(service: InvestigationService, owner: str) -> None:
    limits = service.usage_limits
    snap = service.usage.snapshot(owner)
    if limits.global_calls <= 0 or limits.company_calls <= 0 or limits.global_tokens <= 0 or limits.company_tokens <= 0:
        raise WorkspaceError("预算不足", 429)
    for name in ("global", "company"):
        calls = snap[name]["calls"]
        reserved = snap[name]["reserved_tokens"]
        reported = snap[name]["reported_tokens"]
        call_limit = limits.global_calls if name == "global" else limits.company_calls
        token_limit = limits.global_tokens if name == "global" else limits.company_tokens
        if calls + 1 > call_limit or reserved + reported + service.config.model_tokens > token_limit:
            raise WorkspaceError("预算不足", 429)


def _source_document(service: InvestigationService, space: Workspace, run: Any, attachment: ContractAttachment):
    company = service.store.run_scope(space.owner, run.id)[0]
    raw = Workspace(service.db, space.owner, company).read_report(run.report_id)
    contract = ((raw.get("sources") or {}).get("contract") or {})
    source_type = contract.get("type") if isinstance(contract, dict) else None
    return load_contract(
        attachment.data, attachment.filename, expected_sha256=run.source_hash, source_type=source_type,
    )


@router.post("", status_code=202)
def create_investigation(body: CreateBody, request: Request):
    space = _space(request)
    service = _service(request)
    key = _key(request)
    if body.consent is not True:
        raise WorkspaceError("需要明确同意发送范围", 400)
    attachment = _attachment(body.source) if body.source is not None else None
    try:
        workspace = Workspace(service.db, space.owner, space.company)
        report = workspace.read_report(body.report_id)
    except WorkspaceError as exc:
        raise NotFound(body.report_id) from exc
    request_hash = hashlib.sha256(
        json.dumps({
            "owner": space.owner, "company": space.company, "report": body.report_id,
            "question": body.question,
            "source": hashlib.sha256(attachment.data).hexdigest() if attachment else "",
        }, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()

    def replay_create():
        existing = service.store.get_request(space.owner, f"client:{key}")
        if not existing:
            return None
        if existing["request_hash"] != request_hash:
            raise WorkspaceError("幂等键已用于不同请求", 409)
        run_id = existing["run_id"]
        run = _owned(service, space, run_id)
        state = _status_of(service, space.owner, run_id)
        return JSONResponse(
            {"id": run_id, "turn": state["turn"] or 1, "status": state["status"],
             "expires": run.expires, "reused": True},
            status_code=202,
        )

    replayed = replay_create()
    if replayed is not None:
        return replayed
    try:
        _budget_ok(service, space.owner)
    except WorkspaceError:
        # 并发同键重试：预检失败后再次确认是否为已登记请求
        replayed = replay_create()
        if replayed is not None:
            return replayed
        raise
    try:
        created = service.create_run(
            space.owner, space.company, report, body.question,
            contract_attachment=attachment, idempotency_key=key,
            client_request_hash=request_hash, emit_queued=True,
        )
    except SourceError as exc:
        if exc.code is SourceErrorCode.TOO_LARGE:
            raise WorkspaceError("附件超过 15 MiB", 413) from exc
        raise WorkspaceError("合同原件与归档不一致", 409) from exc
    except Conflict as exc:
        raise WorkspaceError("幂等键已用于不同请求", 409) from exc
    except BudgetExceeded as exc:
        raise WorkspaceError("预算不足", 429) from exc
    except StoreError as exc:
        raise WorkspaceError("当前无法创建调查", 409) from exc
    run_id = created["run_id"]
    run = service.store.get_run(space.owner, run_id)
    state = _status_of(service, space.owner, run_id)
    if state["status"] == "queued":
        service.wake()
    return JSONResponse(
        {"id": run_id, "turn": state["turn"] or 1, "status": state["status"], "expires": run.expires},
        status_code=202,
    )


@router.get("")
def list_investigations(request: Request, report_id: str):
    space = _space(request)
    service = _service(request)
    try:
        Workspace(service.db, space.owner, space.company).read_report(report_id)
    except WorkspaceError as exc:
        raise NotFound(report_id) from exc
    return {"runs": service.store.list_runs(space.owner, report_id)}


@router.get("/{run_id}")
def get_investigation(run_id: str, request: Request):
    space = _space(request)
    service = _service(request)
    run = _owned(service, space, run_id)
    state = _status_of(service, space.owner, run_id)
    turns = state["turns"]
    history = []
    for turn in turns:
        raw = service.store.get_answer(space.owner, run_id, turn["turn"])
        if raw:
            history.append(present_answer(turn["turn"], raw))
    # 先读轮次/答案，再读 run 序号：避免"状态已终态、latest_seq 仍是旧值"的撕裂
    run = service.store.get_run(space.owner, run_id)
    report_meta: dict[str, Any] = {}
    try:
        raw = Workspace(service.db, space.owner, space.company).read_report(run.report_id)
        ledger = raw.get("ledger") if isinstance(raw.get("ledger"), dict) else {}
        report_meta = {
            "case_id": raw.get("case_id") or raw.get("report_id") or "",
            "as_of": raw.get("as_of") or "",
            "mode": raw.get("mode") or "",
            "ledger_version": ledger.get("version") if ledger.get("available") else None,
        }
    except WorkspaceError:
        report_meta = {}
    contract = service.store.get_contract_document(space.owner, run_id) is not None
    active = turns[-1] if turns else None
    actions = {
        "can_ask": bool(active and active["status"] in ("completed", "degraded", "failed")
                        and len(turns) < 4),
        "can_cancel": bool(active and active["status"] in ("queued", "running")),
        "can_resume": bool(active and active["status"] == "waiting_input"),
        "can_attach_contract": bool(not contract and active and active["status"] == "waiting_input"),
    }
    snapshot = service.usage.snapshot(space.owner)
    investigation_usage = {
        "model_calls": sum(int(turn["model_calls"] or 0) for turn in turns),
        "tool_calls": sum(int(turn["tool_calls"] or 0) for turn in turns),
        "reported_tokens": sum(int(turn.get("reported_tokens") or 0) for turn in turns),
    }
    return {
        "id": run_id, "report_id": run.report_id, "status": state["status"], "turn": state["turn"],
        "turns": turns, "latest_seq": run.next_seq - 1,
        "answers": history, "history": history,
        "latest_answer": history[-1] if history else None,
        "usage": {"company": snapshot["company"], "global": snapshot["global"],
                  "investigation": investigation_usage},
        "actions": actions, "expires": run.expires, "created": run.created,
        "report": report_meta,
    }


@router.post("/{run_id}/turns", status_code=202)
def create_turn(run_id: str, body: TurnBody, request: Request):
    space = _space(request)
    service = _service(request)
    key = _key(request)
    if body.consent is not True:
        raise WorkspaceError("需要明确同意发送范围", 400)
    _owned(service, space, run_id)
    request_hash = hashlib.sha256(
        f"{space.owner}|{run_id}|{body.expected_turn}|{body.question}".encode("utf-8")
    ).hexdigest()

    def replay_turn():
        existing = service.store.get_request(space.owner, f"turn:{key}")
        if not existing:
            return None
        if existing["request_hash"] != request_hash or existing["run_id"] != run_id:
            raise WorkspaceError("幂等键已用于不同请求", 409)
        turn_no = existing["turn_no"]
        turn_row = next((t for t in service.store.list_turns(space.owner, run_id) if t["turn"] == turn_no), None)
        return JSONResponse(
            {"id": run_id, "turn": turn_no,
             "status": turn_row["status"] if turn_row else "queued", "reused": True},
            status_code=202,
        )

    replayed = replay_turn()
    if replayed is not None:
        return replayed
    try:
        _budget_ok(service, space.owner)
    except WorkspaceError:
        replayed = replay_turn()
        if replayed is not None:
            return replayed
        raise
    try:
        result = service.store.begin_turn(
            space.owner, run_id, body.expected_turn, key=f"turn:{key}",
            request_hash=request_hash, question=body.question,
        )
    except Conflict as exc:
        raise WorkspaceError("期望轮次与当前状态不一致", 409) from exc
    except (InvalidState, NotFound) as exc:
        raise WorkspaceError("当前无法创建追问", 409) from exc
    if not result["reused"]:
        service.wake()
    return JSONResponse({"id": run_id, "turn": result["turn"], "status": result["status"]}, status_code=202)


@router.post("/{run_id}/source", status_code=202)
def submit_source(run_id: str, body: SourceBody, request: Request):
    space = _space(request)
    service = _service(request)
    key = _key(request)
    if body.consent is not True:
        raise WorkspaceError("需要明确同意上传与解析范围", 400)
    run = _owned(service, space, run_id)
    attachment = _attachment(body.source)
    # 先校验同源原件与归档类型：失败时不登记请求、不写事件、不入队
    try:
        document = _source_document(service, space, run, attachment)
    except SourceError as exc:
        if exc.code is SourceErrorCode.TOO_LARGE:
            raise WorkspaceError("附件超过 15 MiB", 413) from exc
        raise WorkspaceError("合同原件与归档不一致", 409) from exc
    request_hash = hashlib.sha256(
        f"{space.owner}|{run_id}|{body.expected_turn}|"
        f"{hashlib.sha256(attachment.data).hexdigest()}".encode("utf-8")
    ).hexdigest()
    try:
        result = service.store.enqueue_source(
            space.owner, run_id, body.expected_turn, key=f"source:{key}",
            request_hash=request_hash, document=document,
        )
    except (Conflict, InvalidState, NotFound) as exc:
        raise WorkspaceError("当前状态不能提交补件", 409) from exc
    if not result["reused"]:
        service.wake()
    return JSONResponse(
        {"id": run_id, "turn": body.expected_turn, "status": result["status"],
         "accepted": True, "reused": result["reused"]},
        status_code=202,
    )


@router.post("/{run_id}/cancel")
def cancel_investigation(run_id: str, body: CancelBody, request: Request):
    space = _space(request)
    service = _service(request)
    key = _key(request)
    _owned(service, space, run_id)
    request_hash = hashlib.sha256(
        f"{space.owner}|{run_id}|{body.expected_turn}|cancel".encode("utf-8")
    ).hexdigest()
    try:
        result = service.store.cancel_turn(
            space.owner, run_id, body.expected_turn, key=f"cancel:{key}", request_hash=request_hash,
        )
    except Conflict as exc:
        raise WorkspaceError("期望轮次与当前状态不一致", 409) from exc
    except NotFound as exc:
        raise WorkspaceError("调查不存在", 404) from exc
    if not result["reused"]:
        service.wake()
    return {"id": run_id, "turn": body.expected_turn, "status": result["status"]}


@router.get("/{run_id}/events")
async def stream_events(run_id: str, request: Request, after: int = 0):
    space = _space(request)
    service = _service(request)
    await asyncio.to_thread(_owned, service, space, run_id)
    try:
        last_id = int(request.headers.get("last-event-id", "0") or 0)
    except ValueError:
        last_id = 0
    cursor = max(int(after or 0), last_id)
    owner, company = space.owner, space.company

    async def generate():
        nonlocal cursor
        idle = 0.0
        while True:
            if await request.is_disconnected():
                return
            token = request.cookies.get(COOKIE, "")
            current = await asyncio.to_thread(request.app.state.database.resolve, token)
            if (not current.company or current.owner != owner or current.company != company
                    or current.actor != space.actor or current.member_version != space.member_version
                    or current.access != space.access):
                return
            try:
                run = await asyncio.to_thread(service.store.get_run, owner, run_id)
                turns = await asyncio.to_thread(service.store.list_turns, owner, run_id)
            except (Expired, NotFound, StoreError):
                return
            events = await asyncio.to_thread(service.store.list_events, owner, run_id, after=cursor)
            for seq, kind, payload in present_events(events):
                cursor = seq
                yield f"id: {seq}\nevent: {kind}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
            # 空批也检查：仅当当前活动轮次已终态且游标追平最新序号时关闭
            active = turns[-1] if turns else None
            latest_seq = run.next_seq - 1
            if active and active["status"] in TERMINAL and cursor >= latest_seq:
                return
            await asyncio.sleep(0.1)
            idle += 0.1
            if idle >= 15:
                idle = 0.0
                yield ": keepalive\n\n"

    return StreamingResponse(
        generate(), media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@router.get("/{run_id}/evidence/{ref}")
def get_evidence(run_id: str, ref: str, request: Request):
    space = _space(request)
    service = _service(request)
    _owned(service, space, run_id)
    target_turn, internal = split_ref(ref)
    turns = service.store.list_turns(space.owner, run_id)
    if target_turn is not None:
        turns = [turn for turn in turns if turn["turn"] == target_turn]
    found: dict[str, Any] | None = None
    answer: dict[str, Any] | None = None
    turn_no = 0
    for turn in reversed(turns):
        raw = service.store.get_answer(space.owner, run_id, turn["turn"])
        if not raw:
            continue
        for item in raw.get("evidence") or []:
            if item.get("id") == internal:
                found = item
                answer = raw
                turn_no = turn["turn"]
                break
        if found:
            break
    if not found:
        raise NotFound(ref)
    result = {
        "id": stable_ref(turn_no, found["id"]), "ref": stable_ref(turn_no, found["id"]),
        "kind": found["kind"], "locator": found["locator"], "digest": found.get("digest"),
        "turn": turn_no, "evidence_id": found["id"],
    }
    locator = str(found.get("locator") or "")
    if locator.startswith("contract/"):
        document = service.store.get_contract_document(space.owner, run_id)
        if document:
            chunk_id = locator.split("/", 1)[1]
            chunk = next((c for c in document.get("chunks") or [] if c.get("chunk_id") == chunk_id), None)
            if chunk:
                result["excerpt"] = chunk["text"][:1200]
                result["location"] = {"page": chunk.get("page"), "line_range": chunk.get("line_range")}
    elif answer:
        # 授权后的局部事实：仅引用该证据的已核验主张，不返回完整账本
        claims = [
            claim.get("display") for claim in (answer.get("claims") or [])
            if internal in (claim.get("refs") or [])
        ]
        result["claims"] = [claim for claim in claims if claim]
        result["gaps"] = answer.get("gaps") or []
    return result


__all__ = ["router", "stable_ref", "split_ref"]
