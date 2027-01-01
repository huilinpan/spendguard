"""调查任务持久化（A05 返修）：run / turn / event / source / request / intent。

设计依据 docs/agent-upgrade/05、08 与 A05 返修单：
- 所有表以 owner 为前缀复合键；复合外键指向 sg_reports 与父表，级联清理；
- run 冻结归档版本（report_id / ledger_version / source_hash），创建时校验本账户归档；
- 事件序号在同一事务内锁 run 行后分配，全调查单调；
- 幂等请求：同 owner+key 同内容返回原结果，不同内容 Conflict；建任务与登记请求原子化；
- 模型意图先落库（pending）并绑定唯一计费键；恢复时 pending/dispatched → unknown，
  调用方禁止自动重发；
- 到期任务不可读、不再领取，后台 cleanup 按 (owner,id) 复合条件物理清理；
- 状态写入/事件/完成均在同一事务核验租约、fence、状态、取消、到期；
- SQLite 仅用于离线快测；并发结论以 PostgreSQL 独立测试库为准。
"""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable

_DDL = """
CREATE TABLE IF NOT EXISTS sg_inv_runs (
    owner TEXT NOT NULL,
    id TEXT NOT NULL,
    report_id TEXT NOT NULL,
    ledger_version INTEGER NOT NULL,
    source_hash TEXT NOT NULL,
    mode TEXT NOT NULL,
    consent_version INTEGER NOT NULL DEFAULT 1,
    revision INTEGER NOT NULL DEFAULT 1,
    company TEXT NOT NULL DEFAULT '',
    scope_json TEXT NOT NULL DEFAULT '{}',
    created INTEGER NOT NULL,
    expires INTEGER NOT NULL,
    active_turn INTEGER NOT NULL DEFAULT 0,
    next_seq INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (owner, id),
    FOREIGN KEY (owner, report_id) REFERENCES sg_reports(account, id)
);
CREATE INDEX IF NOT EXISTS sg_inv_runs_report ON sg_inv_runs(owner, report_id, created);
CREATE TABLE IF NOT EXISTS sg_inv_turns (
    owner TEXT NOT NULL,
    run_id TEXT NOT NULL,
    n INTEGER NOT NULL,
    question TEXT NOT NULL,
    status TEXT NOT NULL,
    state_json TEXT NOT NULL,
    attempt INTEGER NOT NULL DEFAULT 0,
    lease_until INTEGER NOT NULL DEFAULT 0,
    fence INTEGER NOT NULL DEFAULT 0,
    deadline INTEGER NOT NULL DEFAULT 0,
    model_calls INTEGER NOT NULL DEFAULT 0,
    tool_attempts INTEGER NOT NULL DEFAULT 0,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    created INTEGER NOT NULL,
    PRIMARY KEY (owner, run_id, n),
    FOREIGN KEY (owner, run_id) REFERENCES sg_inv_runs(owner, id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS sg_inv_turns_claim ON sg_inv_turns(status, lease_until);
CREATE TABLE IF NOT EXISTS sg_inv_events (
    owner TEXT NOT NULL,
    run_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    turn_no INTEGER NOT NULL,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL,
    created INTEGER NOT NULL,
    PRIMARY KEY (owner, run_id, seq),
    FOREIGN KEY (owner, run_id) REFERENCES sg_inv_runs(owner, id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS sg_inv_sources (
    owner TEXT NOT NULL,
    run_id TEXT NOT NULL,
    hash TEXT NOT NULL,
    scope_json TEXT NOT NULL,
    chunks_json TEXT NOT NULL,
    document_json TEXT NOT NULL DEFAULT '',
    expires INTEGER NOT NULL,
    PRIMARY KEY (owner, run_id),
    FOREIGN KEY (owner, run_id) REFERENCES sg_inv_runs(owner, id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS sg_inv_requests (
    owner TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    operation TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    run_id TEXT NOT NULL,
    turn_no INTEGER NOT NULL,
    expires INTEGER NOT NULL,
    PRIMARY KEY (owner, idempotency_key),
    FOREIGN KEY (owner, run_id) REFERENCES sg_inv_runs(owner, id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS sg_inv_intents (
    owner TEXT NOT NULL,
    run_id TEXT NOT NULL,
    turn_no INTEGER NOT NULL,
    intent_id TEXT NOT NULL,
    call_id TEXT NOT NULL,
    tool TEXT NOT NULL,
    args_hash TEXT NOT NULL,
    charge_key TEXT,
    status TEXT NOT NULL,
    reserved_calls INTEGER NOT NULL DEFAULT 0,
    reserved_tokens INTEGER NOT NULL DEFAULT 0,
    created INTEGER NOT NULL,
    updated INTEGER NOT NULL,
    PRIMARY KEY (owner, run_id, intent_id),
    FOREIGN KEY (owner, run_id) REFERENCES sg_inv_runs(owner, id) ON DELETE CASCADE
);
DROP INDEX IF EXISTS sg_inv_intents_charge;
CREATE UNIQUE INDEX IF NOT EXISTS sg_inv_intents_charge_v2 ON sg_inv_intents(owner, charge_key) WHERE charge_key IS NOT NULL;
CREATE TABLE IF NOT EXISTS sg_inv_usage (
    bucket TEXT NOT NULL,
    utc_day TEXT NOT NULL,
    calls INTEGER NOT NULL DEFAULT 0,
    reserved_tokens INTEGER NOT NULL DEFAULT 0,
    reported_tokens INTEGER NOT NULL DEFAULT 0,
    updated INTEGER NOT NULL,
    PRIMARY KEY (bucket, utc_day)
);
CREATE TABLE IF NOT EXISTS sg_inv_charges (
    owner TEXT NOT NULL,
    charge_key TEXT NOT NULL,
    request_hash TEXT NOT NULL DEFAULT '',
    utc_day TEXT NOT NULL,
    calls INTEGER NOT NULL DEFAULT 0,
    tokens INTEGER NOT NULL DEFAULT 0,
    created INTEGER NOT NULL,
    PRIMARY KEY (owner, charge_key)
);
CREATE TABLE IF NOT EXISTS sg_inv_settlements (
    owner TEXT NOT NULL,
    charge_key TEXT NOT NULL,
    utc_day TEXT NOT NULL,
    reserved_tokens INTEGER NOT NULL DEFAULT 0,
    settled_tokens INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    updated INTEGER NOT NULL,
    PRIMARY KEY (owner, charge_key)
);
CREATE TABLE IF NOT EXISTS sg_inv_answers (
    owner TEXT NOT NULL,
    run_id TEXT NOT NULL,
    turn_no INTEGER NOT NULL,
    question TEXT NOT NULL,
    answer TEXT NOT NULL,
    claims_json TEXT NOT NULL,
    evidence_json TEXT NOT NULL,
    gaps_json TEXT NOT NULL,
    status TEXT NOT NULL,
    created INTEGER NOT NULL,
    PRIMARY KEY (owner, run_id, turn_no),
    FOREIGN KEY (owner, run_id) REFERENCES sg_inv_runs(owner, id) ON DELETE CASCADE
);
"""

DDL = tuple(statement.strip() for statement in _DDL.split(";") if statement.strip())

TERMINAL = frozenset({"completed", "degraded", "failed", "cancelled", "waiting_input"})
INTENT_STATUS = frozenset({"pending", "dispatched", "consumed", "unknown"})
INTENT_TRANSITIONS = {
    "pending": frozenset({"dispatched", "unknown"}),
    "dispatched": frozenset({"consumed", "unknown"}),
    "unknown": frozenset({"consumed"}),
    "consumed": frozenset(),
}
_FORBIDDEN_KEYS = frozenset({
    "attachment", "attachments", "bytes", "raw", "raw_bytes", "file_bytes",
    "messages", "prompt", "prompts", "completion", "model_output", "model_outputs",
    "raw_response", "provider_response", "private_content",
})


class StoreError(Exception):
    pass


class NotFound(StoreError):
    pass


class Conflict(StoreError):
    pass


class Expired(StoreError):
    pass


class StaleFence(StoreError):
    pass


class InvalidState(StoreError):
    pass


def _now(now: int | None) -> int:
    return int(now if now is not None else time.time())


def _day(now: int) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(now))


def _unique_violation(exc: BaseException) -> bool:
    return type(exc).__name__ in {"UniqueViolation", "IntegrityError"} or "duplicate key" in str(exc).lower()


def _check_payload(payload: dict[str, Any], *, where: str) -> None:
    if not isinstance(payload, dict):
        raise InvalidState(f"{where} 必须是对象")
    from ..sensitive import private_fields
    if private_fields(payload):
        raise InvalidState("工具记录包含受限字段")
    stack = [payload]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            for key, value in item.items():
                if str(key).lower() in _FORBIDDEN_KEYS:
                    raise InvalidState(f"{where} 不能保存原始附件或私有模型内容：{key}")
                stack.append(value)
        elif isinstance(item, (list, tuple)):
            stack.extend(item)


def _archive_ledger_version(body: dict[str, Any]) -> int | None:
    """归档的账本版本：网站归档写在 body["ledger"]["version"]，旧合成归档可能用顶层字段。"""
    ledger = body.get("ledger")
    if isinstance(ledger, dict):
        if ledger.get("available") is False:
            return None
        version = ledger.get("version")
        if version is not None:
            try:
                return int(version)
            except (TypeError, ValueError):
                return None
    version = body.get("ledger_version")
    if version is not None:
        try:
            return int(version)
        except (TypeError, ValueError):
            return None
    return None


def _archive_contract_hash(body: dict[str, Any]) -> str | None:
    sources = body.get("sources")
    if not isinstance(sources, dict):
        return None
    contract = sources.get("contract")
    if not isinstance(contract, dict):
        return None
    value = contract.get("sha256")
    return str(value) if value else None


def _validate_archive(body: dict[str, Any], *, ledger_version: int, source_hash: str) -> None:
    """共用归档解析：模式、固定账本版本、合同摘要；无账本/无原件保留合法缺口。"""
    if body.get("mode") != "uploaded":
        raise InvalidState("归档报告模式不是 uploaded")
    archived_version = _archive_ledger_version(body)
    if archived_version is not None and archived_version != int(ledger_version):
        raise Conflict("账本版本与归档不一致")
    archived_hash = _archive_contract_hash(body)
    if archived_hash and archived_hash != source_hash:
        raise Conflict("合同摘要与归档不一致")


@dataclass(frozen=True)
class RunRecord:
    owner: str
    id: str
    report_id: str
    ledger_version: int
    source_hash: str
    mode: str
    created: int
    expires: int
    active_turn: int
    next_seq: int


@dataclass(frozen=True)
class TurnRecord:
    owner: str
    run_id: str
    n: int
    question: str
    status: str
    state: dict[str, Any]
    fence: int
    cancel_requested: bool
    lease_until: int


@dataclass(frozen=True)
class IntentRecord:
    owner: str
    run_id: str
    turn_no: int
    intent_id: str
    call_id: str
    tool: str
    args_hash: str
    charge_key: str | None
    status: str
    reserved_calls: int
    reserved_tokens: int


def _document_payload(document: Any) -> dict[str, Any]:
    return {
        "doc_hash": document.doc_hash, "filename": document.filename, "kind": document.kind,
        "parser_version": document.parser_version, "total_pages": document.total_pages,
        "pages_read": document.pages_read, "text": document.text,
        "empty_pages": list(document.empty_pages), "partial": document.partial,
        "line_count": document.line_count, "truncated_chars": document.truncated_chars,
        "truncated_chunks": document.truncated_chunks, "indexed_line_end": document.indexed_line_end,
        "chunks": [
            {"chunk_id": c.chunk_id, "page": c.page,
             "line_range": list(c.line_range) if c.line_range else None,
             "start": c.start, "end": c.end, "text_hash": c.text_hash, "text": c.text}
            for c in document.chunks
        ],
    }


class InvestigationStore:
    def __init__(self, db: Any, *, ttl_seconds: int = 1800, max_turns: int = 4) -> None:
        self.db = db
        self.ttl = ttl_seconds
        self.max_turns = max_turns

    def _lock(self, sql: str) -> str:
        """PostgreSQL 行锁；SQLite 由事务锁串行化。"""
        return sql + " FOR UPDATE" if getattr(self.db, "url", None) else sql

    # ---------------------------------------------------------------- run
    def create_run(
        self,
        owner: str,
        *,
        run_id: str,
        report_id: str,
        ledger_version: int,
        source_hash: str,
        mode: str,
        consent_version: int = 1,
        now: int | None = None,
    ) -> RunRecord:
        if not owner or not run_id or not report_id:
            raise InvalidState("owner/run/report 不能为空")
        if mode != "uploaded":
            raise InvalidState("只允许 uploaded 报告创建调查")
        ts = _now(now)
        with self.db.transaction() as query:
            row = query("SELECT mode,body FROM sg_reports WHERE account=? AND id=?", (owner, report_id)).fetchone()
            if not row:
                raise InvalidState("本账户归档中不存在该报告")
            if row[0] != "uploaded":
                raise InvalidState("只允许 uploaded 报告创建调查")
            body = json.loads(row[1])
            _validate_archive(body, ledger_version=ledger_version, source_hash=source_hash)
            query(
                "INSERT INTO sg_inv_runs(owner,id,report_id,ledger_version,source_hash,mode,"
                "consent_version,revision,created,expires,active_turn,next_seq) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (owner, run_id, report_id, ledger_version, source_hash, mode, consent_version, 1,
                 ts, ts + self.ttl, 0, 1),
            )
        return self.get_run(owner, run_id, now=ts)

    def get_run(self, owner: str, run_id: str, *, now: int | None = None) -> RunRecord:
        ts = _now(now)
        with self.db.transaction() as query:
            row = query(
                "SELECT id,report_id,ledger_version,source_hash,mode,created,expires,active_turn,next_seq "
                "FROM sg_inv_runs WHERE owner=? AND id=?",
                (owner, run_id),
            ).fetchone()
        if not row:
            raise NotFound(run_id)
        if row[6] <= ts:
            raise Expired(run_id)
        return RunRecord(
            owner=owner, id=row[0], report_id=row[1], ledger_version=row[2], source_hash=row[3],
            mode=row[4], created=row[5], expires=row[6], active_turn=row[7], next_seq=row[8],
        )

    def run_versions(self, owner: str, run_id: str) -> tuple[int, str, str]:
        run = self.get_run(owner, run_id)
        return run.ledger_version, run.source_hash, run.report_id

    # ---------------------------------------------------------------- turn
    def create_turn(self, owner: str, run_id: str, question: str, *, now: int | None = None) -> int:
        if not question or len(question) > 500:
            raise InvalidState("问题长度必须在 1–500 字")
        ts = _now(now)
        self.get_run(owner, run_id, now=ts)
        with self.db.transaction() as query:
            run = query(self._lock("SELECT active_turn FROM sg_inv_runs WHERE owner=? AND id=?"),
                        (owner, run_id)).fetchone()
            if not run:
                raise NotFound(run_id)
            if run[0]:
                current = query("SELECT status FROM sg_inv_turns WHERE owner=? AND run_id=? AND n=?",
                                (owner, run_id, run[0])).fetchone()
                if current and current[0] not in TERMINAL:
                    raise InvalidState("同一 run 一次只允许一轮活动")
            live = query(
                "SELECT n FROM sg_inv_turns WHERE owner=? AND run_id=? AND status IN ('queued','running')",
                (owner, run_id),
            ).fetchone()
            if live:
                raise InvalidState("同一 run 一次只允许一轮活动")
            count = query("SELECT COUNT(*) FROM sg_inv_turns WHERE owner=? AND run_id=?", (owner, run_id)).fetchone()[0]
            if count >= self.max_turns:
                raise InvalidState("超过最多 4 轮")
            n = count + 1
            query(
                "INSERT INTO sg_inv_turns(owner,run_id,n,question,status,state_json,created) VALUES (?,?,?,?,?,?,?)",
                (owner, run_id, n, question, "queued", "{}", ts),
            )
            query("UPDATE sg_inv_runs SET active_turn=? WHERE owner=? AND id=?", (n, owner, run_id))
        return n

    def _turn_row(self, query: Any, owner: str, run_id: str, turn_no: int) -> Any:
        return query(
            self._lock("SELECT status,lease_until,fence,cancel_requested,state_json FROM sg_inv_turns "
                       "WHERE owner=? AND run_id=? AND n=?"),
            (owner, run_id, turn_no),
        ).fetchone()

    def claim_turn(self, owner: str, run_id: str, turn_no: int, *, now: int | None = None) -> int:
        ts = _now(now)
        self.get_run(owner, run_id, now=ts)
        with self.db.transaction() as query:
            active = query(
                self._lock("SELECT active_turn FROM sg_inv_runs WHERE owner=? AND id=?"), (owner, run_id)
            ).fetchone()
            if not active or int(active[0]) != int(turn_no):
                raise InvalidState("只能领取当前活动轮次")
            row = query(
                "SELECT status,lease_until,cancel_requested FROM sg_inv_turns WHERE owner=? AND run_id=? AND n=?",
                (owner, run_id, turn_no),
            ).fetchone()
            if not row:
                raise NotFound(f"{run_id}:{turn_no}")
            if row[2] or row[0] in TERMINAL:
                raise InvalidState("取消或终态轮次不可领取")
            if row[0] == "waiting_input":
                raise InvalidState("等待补件的轮次必须显式恢复")
            cur = query(
                "UPDATE sg_inv_turns SET status='running',fence=fence+1,lease_until=?,attempt=attempt+1 "
                "WHERE owner=? AND run_id=? AND n=? AND status IN ('queued','running') "
                "AND lease_until<=? AND cancel_requested=0",
                (ts + 60, owner, run_id, turn_no, ts),
            )
            if cur.rowcount != 1:
                raise Conflict("轮次已被领取或不可领取")
            fence = query("SELECT fence FROM sg_inv_turns WHERE owner=? AND run_id=? AND n=?",
                          (owner, run_id, turn_no)).fetchone()[0]
        return int(fence)

    def resume_turn(self, owner: str, run_id: str, turn_no: int, *, now: int | None = None) -> None:
        """等待补件只能显式恢复当前活动轮次；不能与追问并发，也不会出现两个活动轮次。"""
        ts = _now(now)
        self.get_run(owner, run_id, now=ts)
        with self.db.transaction() as query:
            run = query(
                self._lock("SELECT active_turn FROM sg_inv_runs WHERE owner=? AND id=?"), (owner, run_id)
            ).fetchone()
            if not run:
                raise NotFound(run_id)
            if int(run[0]) != int(turn_no):
                raise InvalidState("只能恢复当前活动轮次")
            live = query(
                "SELECT n FROM sg_inv_turns WHERE owner=? AND run_id=? AND status IN ('queued','running')",
                (owner, run_id),
            ).fetchone()
            if live:
                raise InvalidState("已存在活动轮次，不能恢复旧轮次")
            turn = query("SELECT status,attempt FROM sg_inv_turns WHERE owner=? AND run_id=? AND n=?",
                         (owner, run_id, turn_no)).fetchone()
            if not turn:
                raise NotFound(f"{run_id}:{turn_no}")
            if turn[0] == "queued":
                return
            if turn[0] != "waiting_input" or turn[1] > 1:
                raise InvalidState("该轮次不可恢复")
            query("UPDATE sg_inv_turns SET status='queued' WHERE owner=? AND run_id=? AND n=?",
                  (owner, run_id, turn_no))

    def _require_running(self, turn: Any, fence: int, ts: int, action: str, *, allow_cancelled: bool = False) -> None:
        if not turn:
            raise NotFound("turn")
        status, lease_until, current_fence, cancelled = turn[0], turn[1], turn[2], turn[3]
        if cancelled and not allow_cancelled:
            raise InvalidState("取消后不允许继续写入")
        if status != "running":
            raise InvalidState(f"当前状态不可{action}：{status}")
        if current_fence != fence:
            raise StaleFence("过期租约不能写入")
        if lease_until <= ts:
            raise StaleFence("租约已过期")

    def save_state(
        self,
        owner: str,
        run_id: str,
        turn_no: int,
        fence: int,
        state: dict[str, Any],
        *,
        model_calls: int | None = None,
        tool_attempts: int | None = None,
        now: int | None = None,
    ) -> None:
        ts = _now(now)
        self.get_run(owner, run_id, now=ts)
        _check_payload(state, where="state")
        body = json.dumps(state, ensure_ascii=False, sort_keys=True)
        with self.db.transaction() as query:
            self._require_running(self._turn_row(query, owner, run_id, turn_no), fence, ts, "写入状态")
            query(
                "UPDATE sg_inv_turns SET state_json=?, model_calls=COALESCE(?,model_calls), "
                "tool_attempts=COALESCE(?,tool_attempts) WHERE owner=? AND run_id=? AND n=?",
                (body, model_calls, tool_attempts, owner, run_id, turn_no),
            )

    def complete_turn(
        self, owner: str, run_id: str, turn_no: int, fence: int, status: str, *, now: int | None = None
    ) -> None:
        if status not in TERMINAL:
            raise InvalidState(f"非法终态：{status}")
        ts = _now(now)
        self.get_run(owner, run_id, now=ts)
        with self.db.transaction() as query:
            self._require_running(
                self._turn_row(query, owner, run_id, turn_no), fence, ts, "完成", allow_cancelled=True
            )
            cur = query(
                "UPDATE sg_inv_turns SET status=?,lease_until=0 "
                "WHERE owner=? AND run_id=? AND n=? AND status='running' AND fence=?",
                (status, owner, run_id, turn_no, fence),
            )
            if cur.rowcount != 1:
                raise InvalidState("终态不可改写")

    def request_cancel(self, owner: str, run_id: str, turn_no: int) -> None:
        with self.db.transaction() as query:
            turn = query("SELECT n FROM sg_inv_turns WHERE owner=? AND run_id=? AND n=?",
                         (owner, run_id, turn_no)).fetchone()
            if not turn:
                raise NotFound(f"{run_id}:{turn_no}")
            query("UPDATE sg_inv_turns SET cancel_requested=1 WHERE owner=? AND run_id=? AND n=?",
                  (owner, run_id, turn_no))

    def get_turn(self, owner: str, run_id: str, turn_no: int, *, now: int | None = None) -> TurnRecord:
        ts = _now(now)
        self.get_run(owner, run_id, now=ts)
        with self.db.transaction() as query:
            row = query(
                "SELECT question,status,state_json,fence,cancel_requested,lease_until "
                "FROM sg_inv_turns WHERE owner=? AND run_id=? AND n=?",
                (owner, run_id, turn_no),
            ).fetchone()
        if not row:
            raise NotFound(f"{run_id}:{turn_no}")
        return TurnRecord(
            owner=owner, run_id=run_id, n=turn_no, question=row[0], status=row[1],
            state=json.loads(row[2]), fence=row[3], cancel_requested=bool(row[4]), lease_until=row[5],
        )

    # ---------------------------------------------------------------- events
    def append_event(
        self,
        owner: str,
        run_id: str,
        turn_no: int,
        kind: str,
        payload: dict[str, Any],
        *,
        now: int | None = None,
    ) -> int:
        ts = _now(now)
        self.get_run(owner, run_id, now=ts)
        _check_payload(payload, where="event")
        body = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        with self.db.transaction() as query:
            row = query(
                self._lock("SELECT next_seq FROM sg_inv_runs WHERE owner=? AND id=?"), (owner, run_id)
            ).fetchone()
            if not row:
                raise NotFound(run_id)
            seq = int(row[0])
            query("UPDATE sg_inv_runs SET next_seq=? WHERE owner=? AND id=?", (seq + 1, owner, run_id))
            query(
                "INSERT INTO sg_inv_events(owner,run_id,seq,turn_no,kind,payload,created) VALUES (?,?,?,?,?,?,?)",
                (owner, run_id, seq, turn_no, kind, body, ts),
            )
        return seq

    def list_events(self, owner: str, run_id: str, *, after: int = 0) -> list[dict[str, Any]]:
        self.get_run(owner, run_id)
        with self.db.transaction() as query:
            rows = query(
                "SELECT seq,turn_no,kind,payload,created FROM sg_inv_events "
                "WHERE owner=? AND run_id=? AND seq>? ORDER BY seq",
                (owner, run_id, after),
            ).fetchall()
        return [
            {"seq": row[0], "turn_no": row[1], "kind": row[2], "payload": json.loads(row[3]), "created": row[4]}
            for row in rows
        ]

    # ---------------------------------------------------------------- sources
    def save_source(
        self,
        owner: str,
        run_id: str,
        *,
        hash_value: str,
        scope: dict[str, Any],
        chunks: list[dict[str, Any]],
        now: int | None = None,
    ) -> None:
        """只允许首次合法写入；内容一致的幂等重放返回；改写一律拒绝。"""
        ts = _now(now)
        run = self.get_run(owner, run_id, now=ts)
        if hash_value != run.source_hash:
            raise InvalidState("源摘要与 run 冻结版本不一致")
        _check_payload(scope, where="source")
        allowed = {"chunk_id", "doc_hash", "parser_version", "text_hash", "start", "end", "page", "line_range"}
        for chunk in chunks:
            if not isinstance(chunk, dict):
                raise InvalidState("分块记录必须是对象")
            _check_payload(chunk, where="source")
            if set(chunk) & allowed and not allowed <= set(chunk):
                raise InvalidState("分块记录缺少必要字段")
            if allowed <= set(chunk) and not (0 <= int(chunk["start"]) < int(chunk["end"])):
                raise InvalidState("分块区间非法")
        scope_body = json.dumps(scope, ensure_ascii=False, sort_keys=True)
        chunks_body = json.dumps(chunks, ensure_ascii=False, sort_keys=True)
        with self.db.transaction() as query:
            row = query(
                "SELECT hash,scope_json,chunks_json FROM sg_inv_sources WHERE owner=? AND run_id=?",
                (owner, run_id),
            ).fetchone()
            if row:
                same = row[0] == hash_value and row[1] == scope_body and row[2] == chunks_body
                if same:
                    return
                raise Conflict("已保存的合同来源不可改写")
            query(
                "INSERT INTO sg_inv_sources(owner,run_id,hash,scope_json,chunks_json,expires) VALUES (?,?,?,?,?,?)",
                (owner, run_id, hash_value, scope_body, chunks_body, run.expires),
            )

    def get_source(self, owner: str, run_id: str, *, now: int | None = None) -> dict[str, Any]:
        ts = _now(now)
        self.get_run(owner, run_id, now=ts)
        with self.db.transaction() as query:
            row = query(
                "SELECT hash,scope_json,chunks_json,expires FROM sg_inv_sources WHERE owner=? AND run_id=?",
                (owner, run_id),
            ).fetchone()
        if not row or row[3] <= ts:
            raise NotFound("source")
        return {"hash": row[0], "scope": json.loads(row[1]), "chunks": json.loads(row[2])}

    # ---------------------------------------------------------------- idempotency
    def _find_request(self, query: Any, owner: str, key: str) -> Any:
        return query(
            "SELECT request_hash,run_id FROM sg_inv_requests WHERE owner=? AND idempotency_key=?",
            (owner, key),
        ).fetchone()

    def _register_request(
        self, query: Any, owner: str, key: str, operation: str, request_hash: str, run_id: str, turn_no: int,
        expires: int,
    ) -> str:
        row = self._find_request(query, owner, key)
        if row:
            if row[0] != request_hash:
                raise Conflict("相同幂等键但请求内容不同")
            return str(row[1])
        cur = query(
            "INSERT INTO sg_inv_requests(owner,idempotency_key,operation,request_hash,run_id,turn_no,expires) "
            "VALUES (?,?,?,?,?,?,?)",
            (owner, key, operation, request_hash, run_id, turn_no, expires),
        )
        if cur.rowcount != 1:
            row = self._find_request(query, owner, key)
            if not row:
                raise Conflict("幂等请求竞争失败")
            if row[0] != request_hash:
                raise Conflict("相同幂等键但请求内容不同")
            return str(row[1])
        return run_id

    def begin_request(
        self,
        owner: str,
        *,
        key: str,
        operation: str,
        request_hash: str,
        run_id: str,
        turn_no: int,
        now: int | None = None,
    ) -> str:
        if not key or not request_hash:
            raise InvalidState("幂等键与请求摘要不能为空")
        ts = _now(now)
        run = self.get_run(owner, run_id, now=ts)
        try:
            with self.db.transaction() as query:
                return self._register_request(
                    query, owner, key, operation, request_hash, run_id, turn_no, run.expires
                )
        except Exception as exc:  # 唯一键竞争：重开事务读取已提交结果
            if not _unique_violation(exc):
                raise
        with self.db.transaction() as query:
            return self._register_request(
                query, owner, key, operation, request_hash, run_id, turn_no, run.expires
            )

    def begin_create_run(
        self,
        owner: str,
        *,
        key: str,
        operation: str,
        request_hash: str,
        run_id: str,
        report_id: str,
        ledger_version: int,
        source_hash: str,
        mode: str = "uploaded",
        question: str | None = None,
        company: str = "",
        scope: dict[str, Any] | None = None,
        contract_document: Any | None = None,
        emit_queued: bool = False,
        now: int | None = None,
    ) -> str:
        """请求登记与任务创建原子化：同键同内容只创建一个任务。

        可选 `question` 会在同一事务内创建首轮并把 active_turn 指向它，避免重试拿到"没有任务的 run"。
        """
        if not key or not request_hash:
            raise InvalidState("幂等键与请求摘要不能为空")
        if question is not None and (not question or len(question) > 500):
            raise InvalidState("问题长度必须在 1–500 字")
        ts = _now(now)
        try:
            with self.db.transaction() as query:
                existing = self._find_request(query, owner, key)
                if existing:
                    if existing[0] != request_hash:
                        raise Conflict("相同幂等键但请求内容不同")
                    return str(existing[1])
                row = query("SELECT mode,body FROM sg_reports WHERE account=? AND id=?",
                            (owner, report_id)).fetchone()
                if not row or row[0] != "uploaded":
                    raise InvalidState("本账户归档中不存在可用的 uploaded 报告")
                _validate_archive(json.loads(row[1]), ledger_version=ledger_version, source_hash=source_hash)
                query(
                    "INSERT INTO sg_inv_runs(owner,id,report_id,ledger_version,source_hash,mode,"
                    "consent_version,revision,company,scope_json,created,expires,active_turn,next_seq) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (owner, run_id, report_id, ledger_version, source_hash, mode, 1, 1, company,
                     json.dumps(scope or {}, ensure_ascii=False, sort_keys=True), ts, ts + self.ttl, 0, 1),
                )
                if contract_document is not None:
                    if contract_document.doc_hash != source_hash:
                        raise InvalidState("合同底本摘要与 run 冻结版本不一致")
                    query(
                        "INSERT INTO sg_inv_sources(owner,run_id,hash,scope_json,chunks_json,document_json,expires) "
                        "VALUES (?,?,?,?,?,?,?)",
                        (owner, run_id, source_hash, "{}",
                         json.dumps([c.chunk_id for c in contract_document.chunks]),
                         json.dumps(_document_payload(contract_document), ensure_ascii=False, sort_keys=True),
                         ts + self.ttl),
                    )
                if question is not None:
                    query(
                        "INSERT INTO sg_inv_turns(owner,run_id,n,question,status,state_json,created) "
                        "VALUES (?,?,?,?,?,?,?)",
                        (owner, run_id, 1, question, "queued", "{}", ts),
                    )
                    query("UPDATE sg_inv_runs SET active_turn=1 WHERE owner=? AND id=?", (owner, run_id))
                result = self._register_request(
                    query, owner, key, operation, request_hash, run_id, 1, ts + self.ttl
                )
                if emit_queued and result == run_id:
                    row_seq = query("SELECT next_seq FROM sg_inv_runs WHERE owner=? AND id=?", (owner, run_id)).fetchone()
                    seq = int(row_seq[0])
                    query("UPDATE sg_inv_runs SET next_seq=? WHERE owner=? AND id=?", (seq + 1, owner, run_id))
                    query(
                        "INSERT INTO sg_inv_events(owner,run_id,seq,turn_no,kind,payload,created) "
                        "VALUES (?,?,?,?,?,?,?)",
                        (owner, run_id, seq, 1, "queued",
                         json.dumps({"turn": 1, "status": "queued"}), ts),
                    )
                return result
        except Exception as exc:
            if not _unique_violation(exc):
                raise
        with self.db.transaction() as query:
            row = self._find_request(query, owner, key)
            if not row:
                raise Conflict("幂等建任务竞争失败")
            if row[0] != request_hash:
                raise Conflict("相同幂等键但请求内容不同")
            return str(row[1])

    # ---------------------------------------------------------------- intents
    def _intent_row(self, query: Any, owner: str, run_id: str, intent_id: str) -> Any:
        return query(
            "SELECT turn_no,call_id,tool,args_hash,charge_key,status,reserved_calls,reserved_tokens "
            "FROM sg_inv_intents WHERE owner=? AND run_id=? AND intent_id=?",
            (owner, run_id, intent_id),
        ).fetchone()

    @staticmethod
    def _check_intent_match(
        row: Any, *, turn_no: int, call_id: str, tool: str, args_hash: str,
        charge_key: str | None, reserved_calls: int, reserved_tokens: int,
    ) -> None:
        if (row[0], row[1], row[2], row[3], row[4], row[6], row[7]) != (
            turn_no, call_id, tool, args_hash, charge_key, reserved_calls, reserved_tokens,
        ):
            raise Conflict("重复意图与首次登记不一致")

    def record_intent(
        self,
        owner: str,
        run_id: str,
        turn_no: int,
        *,
        intent_id: str,
        call_id: str,
        tool: str,
        args_hash: str,
        charge_key: str | None = None,
        reserved_calls: int = 1,
        reserved_tokens: int = 0,
        fence: int | None = None,
        now: int | None = None,
    ) -> dict[str, Any]:
        """登记发送意图。running 轮次必须有有效租约；有效 fence 才授予派发资格。"""
        ts = _now(now)
        self.get_run(owner, run_id, now=ts)
        try:
            with self.db.transaction() as query:
                turn = query(
                    "SELECT status,lease_until,fence,cancel_requested FROM sg_inv_turns "
                    "WHERE owner=? AND run_id=? AND n=?",
                    (owner, run_id, turn_no),
                ).fetchone()
                if not turn:
                    raise NotFound(f"{run_id}:{turn_no}")
                status, lease_until, turn_fence, cancelled = turn
                if status in TERMINAL or cancelled:
                    raise InvalidState("该轮次不可登记模型请求")
                if status == "running":
                    if int(lease_until) <= ts:
                        raise StaleFence("租约已过期，禁止登记新的发送意图")
                    if fence is not None and int(turn_fence) != int(fence):
                        raise StaleFence("fence 与当前租约不一致")
                elif fence is not None:
                    raise InvalidState("未领取的轮次不能携带 fence 登记派发意图")
                active = query("SELECT active_turn FROM sg_inv_runs WHERE owner=? AND id=?",
                               (owner, run_id)).fetchone()
                if not active or int(active[0]) != int(turn_no):
                    raise InvalidState("只能登记当前活动轮次")
                cur = query(
                    "INSERT INTO sg_inv_intents(owner,run_id,turn_no,intent_id,call_id,tool,args_hash,charge_key,"
                    "status,reserved_calls,reserved_tokens,created,updated) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(owner,run_id,intent_id) DO NOTHING",
                    (owner, run_id, turn_no, intent_id, call_id, tool, args_hash, charge_key, "pending",
                     reserved_calls, reserved_tokens, ts, ts),
                )
                inserted = int(cur.rowcount or 0) == 1
                row = self._intent_row(query, owner, run_id, intent_id)
                if row is None:
                    raise Conflict("意图登记失败")
                self._check_intent_match(
                    row, turn_no=turn_no, call_id=call_id, tool=tool, args_hash=args_hash,
                    charge_key=charge_key, reserved_calls=reserved_calls, reserved_tokens=reserved_tokens,
                )
                return {
                    "intent_id": intent_id, "status": row[5], "registered": inserted,
                    "charge_key": row[4],
                }
        except Exception as exc:
            if not _unique_violation(exc):
                raise
        with self.db.transaction() as query:
            row = self._intent_row(query, owner, run_id, intent_id)
            if row is None:
                raise Conflict("计费键已绑定其他意图")
            self._check_intent_match(
                row, turn_no=turn_no, call_id=call_id, tool=tool, args_hash=args_hash,
                charge_key=charge_key, reserved_calls=reserved_calls, reserved_tokens=reserved_tokens,
            )
            return {"intent_id": intent_id, "status": row[5], "registered": False, "charge_key": row[4]}

    def mark_intent(
        self,
        owner: str,
        run_id: str,
        intent_id: str,
        status: str,
        *,
        fence: int | None = None,
        now: int | None = None,
    ) -> bool:
        """原子校验并更新意图状态；只有实际更新的调用方取得该状态转换的资格。"""
        if status not in INTENT_STATUS:
            raise InvalidState(f"非法意图状态：{status}")
        ts = _now(now)
        self.get_run(owner, run_id, now=ts)
        with self.db.transaction() as query:
            row = query(
                self._lock(
                    "SELECT i.status,i.turn_no,t.status,t.lease_until,t.fence,t.cancel_requested "
                    "FROM sg_inv_intents i JOIN sg_inv_turns t "
                    "ON t.owner=i.owner AND t.run_id=i.run_id AND t.n=i.turn_no "
                    "WHERE i.owner=? AND i.run_id=? AND i.intent_id=?"
                ),
                (owner, run_id, intent_id),
            ).fetchone()
            if not row:
                raise NotFound(intent_id)
            old, turn_no, turn_status, lease_until, turn_fence, cancelled = row
            if turn_status not in ("queued", "running"):
                raise InvalidState("非活动轮次不能变更派发状态")
            if fence is not None:
                if turn_status != "running" or int(turn_fence) != int(fence):
                    raise StaleFence("fence 与当前租约不一致")
                if int(lease_until) <= ts:
                    raise StaleFence("租约已过期")
            elif turn_status == "running" and int(lease_until) <= ts:
                raise StaleFence("租约已过期，需先恢复")
            if cancelled and status not in ("unknown",):
                raise InvalidState("取消后只能标记 unknown")
            if status == old:
                return False
            if status not in INTENT_TRANSITIONS.get(old, frozenset()):
                raise InvalidState(f"非法意图状态转换：{old} → {status}")
            cur = query(
                "UPDATE sg_inv_intents SET status=?,updated=? "
                "WHERE owner=? AND run_id=? AND intent_id=? AND status=?",
                (status, ts, owner, run_id, intent_id, old),
            )
            return int(cur.rowcount or 0) == 1

    def recover_intents(
        self, owner: str, run_id: str, *, turn_no: int | None = None, now: int | None = None
    ) -> list[dict[str, Any]]:
        """崩溃恢复：仅 pending/dispatched → unknown；有效租约中的轮次不允许恢复。"""
        ts = _now(now)
        self.get_run(owner, run_id, now=ts)
        scope = "i.owner=? AND i.run_id=?"
        args: list[Any] = [owner, run_id]
        if turn_no is not None:
            scope += " AND i.turn_no=?"
            args.append(turn_no)
        with self.db.transaction() as query:
            rows = query(
                "SELECT i.intent_id,i.turn_no,i.status,i.call_id,i.tool,i.args_hash,i.charge_key,"
                "i.reserved_calls,i.reserved_tokens,t.status,t.lease_until "
                "FROM sg_inv_intents i JOIN sg_inv_turns t "
                "ON t.owner=i.owner AND t.run_id=i.run_id AND t.n=i.turn_no "
                f"WHERE {scope} AND i.status IN ('pending','dispatched') ORDER BY i.created",
                tuple(args),
            ).fetchall()
            active = [row for row in rows if row[9] == "running" and int(row[10]) > ts]
            if active:
                raise InvalidState("轮次仍在有效租约中，禁止恢复")
            recovered: list[dict[str, Any]] = []
            for row in rows:
                intent_id, turn_no, old, call_id, tool, args_hash, charge_key, rcalls, rtokens, _s, _l = row
                # 锁并重验轮次，防止与重新领取竞争
                turn = query(
                    self._lock("SELECT status,lease_until FROM sg_inv_turns WHERE owner=? AND run_id=? AND n=?"),
                    (owner, run_id, turn_no),
                ).fetchone()
                if not turn or (turn[0] == "running" and int(turn[1]) > ts):
                    continue
                cur = query(
                    "UPDATE sg_inv_intents SET status='unknown',updated=? "
                    "WHERE owner=? AND run_id=? AND intent_id=? AND status IN ('pending','dispatched')",
                    (ts, owner, run_id, intent_id),
                )
                if int(cur.rowcount or 0) != 1:
                    continue
                recovered.append({
                    "intent_id": intent_id, "call_id": call_id, "tool": tool,
                    "args_hash": args_hash, "charge_key": charge_key, "status": "unknown",
                    "reserved_calls": rcalls, "reserved_tokens": rtokens, "turn_no": turn_no,
                })
        return recovered

    # ---------------------------------------------------------------- worker（A06）
    def claim_next_turn(self, *, now: int | None = None, lease_seconds: int = 60) -> dict[str, Any] | None:
        """跨调查领取下一条排队轮次；PostgreSQL 用 SKIP LOCKED，SQLite 用事务锁。"""
        ts = _now(now)
        with self.db.transaction() as query:
            for _ in range(20):
                sql = "SELECT owner,run_id,n FROM sg_inv_turns WHERE status='queued' ORDER BY created LIMIT 1"
                if getattr(self.db, "url", None):
                    sql += " FOR UPDATE SKIP LOCKED"
                row = query(sql).fetchone()
                if not row:
                    return None
                owner, run_id, turn_no = row
                run = query("SELECT active_turn,expires FROM sg_inv_runs WHERE owner=? AND id=?",
                            (owner, run_id)).fetchone()
                if (
                    not run
                    or int(run[1]) <= ts
                    or int(run[0]) != int(turn_no)
                ):
                    query(
                        "UPDATE sg_inv_turns SET status='failed',lease_until=0 "
                        "WHERE owner=? AND run_id=? AND n=? AND status='queued'",
                        (owner, run_id, turn_no),
                    )
                    continue
                cur = query(
                    "UPDATE sg_inv_turns SET status='running',fence=fence+1,lease_until=?,attempt=attempt+1 "
                    "WHERE owner=? AND run_id=? AND n=? AND status='queued'",
                    (ts + lease_seconds, owner, run_id, turn_no),
                )
                if int(cur.rowcount or 0) != 1:
                    continue
                fence = query("SELECT fence FROM sg_inv_turns WHERE owner=? AND run_id=? AND n=?",
                              (owner, run_id, turn_no)).fetchone()[0]
                return {"owner": owner, "run_id": run_id, "turn_no": turn_no, "fence": int(fence)}
        return None

    def renew_lease(
        self, owner: str, run_id: str, turn_no: int, fence: int, *, now: int | None = None,
        lease_seconds: int = 60,
    ) -> bool:
        ts = _now(now)
        with self.db.transaction() as query:
            cur = query(
                "UPDATE sg_inv_turns SET lease_until=? WHERE owner=? AND run_id=? AND n=? "
                "AND status='running' AND fence=? AND cancel_requested=0 AND lease_until>?",
                (ts + lease_seconds, owner, run_id, turn_no, fence, ts),
            )
            return int(cur.rowcount or 0) == 1

    def intent_status(self, owner: str, run_id: str, intent_id: str) -> str | None:
        with self.db.transaction() as query:
            row = query(
                "SELECT status FROM sg_inv_intents WHERE owner=? AND run_id=? AND intent_id=?",
                (owner, run_id, intent_id),
            ).fetchone()
        return str(row[0]) if row else None

    def recover_expired_turns(self, *, now: int | None = None) -> list[dict[str, Any]]:
        """租约过期的 running 轮次 → degraded；已结算意图 reconciled 为 consumed，
        其余未决意图 → unknown；预算预留保留。"""
        ts = _now(now)
        with self.db.transaction() as query:
            rows = query(
                "SELECT owner,run_id,n,fence FROM sg_inv_turns WHERE status='running' AND lease_until<=?",
                (ts,),
            ).fetchall()
        recovered: list[dict[str, Any]] = []
        for owner, run_id, turn_no, fence in rows:
            with self.db.transaction() as query:
                cur = query(
                    "UPDATE sg_inv_turns SET status='degraded',lease_until=0 "
                    "WHERE owner=? AND run_id=? AND n=? AND status='running' AND fence=? AND lease_until<=?",
                    (owner, run_id, turn_no, fence, ts),
                )
                if int(cur.rowcount or 0) != 1:
                    continue
                # 结算已提交、意图尚未 consumed 的边界：按已结算完成，不重发
                intents = query(
                    "SELECT intent_id,charge_key FROM sg_inv_intents "
                    "WHERE owner=? AND run_id=? AND turn_no=? AND status IN ('pending','dispatched')",
                    (owner, run_id, turn_no),
                ).fetchall()
                for intent_id, charge_key in intents:
                    if not charge_key:
                        continue
                    settled = query(
                        "SELECT status FROM sg_inv_settlements WHERE owner=? AND charge_key=?",
                        (owner, charge_key),
                    ).fetchone()
                    if settled and settled[0] == "settled":
                        query(
                            "UPDATE sg_inv_intents SET status='consumed',updated=? "
                            "WHERE owner=? AND run_id=? AND intent_id=? AND status IN ('pending','dispatched')",
                            (ts, owner, run_id, intent_id),
                        )
            intents = self.recover_intents(owner, run_id, turn_no=turn_no, now=ts)
            recovered.append(
                {"owner": owner, "run_id": run_id, "turn_no": turn_no, "fence": fence, "intents": intents}
            )
        return recovered

    # ---------------------------------------------------------------- 调查答案 / 合同底本（A06）
    def run_scope(self, owner: str, run_id: str) -> tuple[str, dict[str, Any]]:
        with self.db.transaction() as query:
            row = query("SELECT company,scope_json FROM sg_inv_runs WHERE owner=? AND id=?",
                        (owner, run_id)).fetchone()
        if not row:
            raise NotFound(run_id)
        return str(row[0]), json.loads(row[1])

    def save_contract_document(self, owner: str, run_id: str, document: Any, *, now: int | None = None) -> None:
        ts = _now(now)
        run = self.get_run(owner, run_id, now=ts)
        if document.doc_hash != run.source_hash:
            raise InvalidState("合同底本摘要与 run 冻结版本不一致")
        payload = {
            "doc_hash": document.doc_hash, "filename": document.filename, "kind": document.kind,
            "parser_version": document.parser_version, "total_pages": document.total_pages,
            "pages_read": document.pages_read, "text": document.text,
            "empty_pages": list(document.empty_pages), "partial": document.partial,
            "line_count": document.line_count, "truncated_chars": document.truncated_chars,
            "truncated_chunks": document.truncated_chunks, "indexed_line_end": document.indexed_line_end,
            "chunks": [
                {"chunk_id": c.chunk_id, "page": c.page,
                 "line_range": list(c.line_range) if c.line_range else None,
                 "start": c.start, "end": c.end, "text_hash": c.text_hash, "text": c.text}
                for c in document.chunks
            ],
        }
        with self.db.transaction() as query:
            query(
                "INSERT INTO sg_inv_sources(owner,run_id,hash,scope_json,chunks_json,document_json,expires) "
                "VALUES (?,?,?,?,?,?,?) ON CONFLICT(owner,run_id) DO NOTHING",
                (owner, run_id, run.source_hash, "{}",
                 json.dumps([c.chunk_id for c in document.chunks]), json.dumps(payload, ensure_ascii=False, sort_keys=True),
                 run.expires),
            )

    def get_contract_document(self, owner: str, run_id: str, *, now: int | None = None) -> dict[str, Any] | None:
        ts = _now(now)
        self.get_run(owner, run_id, now=ts)
        with self.db.transaction() as query:
            row = query("SELECT document_json,expires FROM sg_inv_sources WHERE owner=? AND run_id=?",
                        (owner, run_id)).fetchone()
        if not row or not row[0] or int(row[1]) <= ts:
            return None
        return json.loads(row[0])

    def save_answer(
        self, owner: str, run_id: str, turn_no: int, *, question: str, answer: str,
        claims: list[dict[str, Any]], evidence: list[dict[str, Any]], gaps: list[str],
        status: str, now: int | None = None,
    ) -> None:
        ts = _now(now)
        _check_payload({"claims": claims, "evidence": evidence}, where="answer")
        with self.db.transaction() as query:
            query(
                "INSERT INTO sg_inv_answers(owner,run_id,turn_no,question,answer,claims_json,evidence_json,"
                "gaps_json,status,created) VALUES (?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(owner,run_id,turn_no) DO UPDATE SET answer=excluded.answer,"
                "claims_json=excluded.claims_json,evidence_json=excluded.evidence_json,"
                "gaps_json=excluded.gaps_json,status=excluded.status",
                (owner, run_id, turn_no, question, answer,
                 json.dumps(claims, ensure_ascii=False, sort_keys=True),
                 json.dumps(evidence, ensure_ascii=False, sort_keys=True),
                 json.dumps(gaps, ensure_ascii=False), status, ts),
            )

    def claim_specific_turn(
        self, owner: str, run_id: str, turn_no: int, *, now: int | None = None, lease_seconds: int = 60,
    ) -> dict[str, Any]:
        """只领取 owner/run/turn 明确指定的排队轮次，绝不跨调查选择。"""
        ts = _now(now)
        self.get_run(owner, run_id, now=ts)
        with self.db.transaction() as query:
            run = query("SELECT active_turn FROM sg_inv_runs WHERE owner=? AND id=?", (owner, run_id)).fetchone()
            if not run or int(run[0]) != int(turn_no):
                raise InvalidState("只能领取当前活动轮次")
            cur = query(
                "UPDATE sg_inv_turns SET status='running',fence=fence+1,lease_until=?,attempt=attempt+1 "
                "WHERE owner=? AND run_id=? AND n=? AND status='queued' AND cancel_requested=0",
                (ts + lease_seconds, owner, run_id, turn_no),
            )
            if int(cur.rowcount or 0) != 1:
                raise Conflict("目标轮次不可领取")
            fence = query("SELECT fence FROM sg_inv_turns WHERE owner=? AND run_id=? AND n=?",
                          (owner, run_id, turn_no)).fetchone()[0]
        return {"owner": owner, "run_id": run_id, "turn_no": turn_no, "fence": int(fence)}

    def finalize_turn(
        self, owner: str, run_id: str, turn_no: int, fence: int, status: str, *,
        answer: dict[str, Any] | None = None,
        state: dict[str, Any] | None = None,
        event: dict[str, Any] | None = None,
        now: int | None = None,
    ) -> bool:
        """同一事务完成答案/事件/状态/终态；无效租约或取消时不写答案。"""
        if status not in TERMINAL:
            raise InvalidState(f"非法终态：{status}")
        ts = _now(now)
        self.get_run(owner, run_id, now=ts)
        if answer is not None:
            _check_payload(answer, where="answer")
        if event is not None:
            _check_payload(event.get("payload") or {}, where="event")
        with self.db.transaction() as query:
            row = self._turn_row(query, owner, run_id, turn_no)
            if not row:
                raise NotFound(f"{run_id}:{turn_no}")
            turn_status, lease_until, current_fence, cancelled, state_json = (
                row[0], row[1], row[2], row[3], row[4],
            )
            # 先验证当前轮次、状态、fence、租约；无效消费者不得写任何内容
            if turn_status != "running" or int(current_fence) != int(fence) or int(lease_until) <= ts:
                return False
            final_status = "cancelled" if cancelled else status
            merged_state = json.loads(state_json or "{}")
            if state:
                merged_state.update(state)
            merged_state["last_status"] = final_status
            saved_answer = answer is not None and final_status in ("completed", "waiting_input")
            if saved_answer:
                query(
                    "INSERT INTO sg_inv_answers(owner,run_id,turn_no,question,answer,claims_json,evidence_json,"
                    "gaps_json,status,created) VALUES (?,?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(owner,run_id,turn_no) DO UPDATE SET answer=excluded.answer,"
                    "claims_json=excluded.claims_json,evidence_json=excluded.evidence_json,"
                    "gaps_json=excluded.gaps_json,status=excluded.status",
                    (owner, run_id, turn_no, answer.get("question", ""), answer.get("answer", ""),
                     json.dumps(answer.get("claims") or [], ensure_ascii=False, sort_keys=True),
                     json.dumps(answer.get("evidence") or [], ensure_ascii=False, sort_keys=True),
                     json.dumps(answer.get("gaps") or [], ensure_ascii=False), final_status, ts),
                )
            else:
                # 终止（取消/降级/失败/预算耗尽）时撤销失效的等待答案，避免继续提示上传
                query("DELETE FROM sg_inv_answers WHERE owner=? AND run_id=? AND turn_no=?",
                      (owner, run_id, turn_no))
            event_payload = dict((event or {}).get("payload") or {})
            event_payload["status"] = final_status
            row_seq = query(self._lock("SELECT next_seq FROM sg_inv_runs WHERE owner=? AND id=?"),
                            (owner, run_id)).fetchone()
            seq = int(row_seq[0])
            query("UPDATE sg_inv_runs SET next_seq=? WHERE owner=? AND id=?", (seq + 1, owner, run_id))
            query(
                "INSERT INTO sg_inv_events(owner,run_id,seq,turn_no,kind,payload,created) VALUES (?,?,?,?,?,?,?)",
                (owner, run_id, seq, turn_no, final_status,
                 json.dumps(event_payload, ensure_ascii=False, sort_keys=True), ts),
            )
            query("UPDATE sg_inv_turns SET state_json=? WHERE owner=? AND run_id=? AND n=?",
                  (json.dumps(merged_state, ensure_ascii=False, sort_keys=True), owner, run_id, turn_no))
            cur = query(
                "UPDATE sg_inv_turns SET status=?,lease_until=0 "
                "WHERE owner=? AND run_id=? AND n=? AND status='running' AND fence=?",
                (final_status, owner, run_id, turn_no, fence),
            )
            if int(cur.rowcount or 0) != 1:
                raise InvalidState("终态更新未命中，回滚关联写入")
        return True

    def resume_and_claim(
        self, owner: str, run_id: str, turn_no: int, *, now: int | None = None, lease_seconds: int = 60,
    ) -> dict[str, Any]:
        """同一事务恢复等待补件轮次并定向领取，避免全局消费者抢先领走目标。"""
        ts = _now(now)
        self.get_run(owner, run_id, now=ts)
        with self.db.transaction() as query:
            run = query(self._lock("SELECT active_turn FROM sg_inv_runs WHERE owner=? AND id=?"),
                        (owner, run_id)).fetchone()
            if not run or int(run[0]) != int(turn_no):
                raise InvalidState("只能恢复当前活动轮次")
            live = query(
                "SELECT n FROM sg_inv_turns WHERE owner=? AND run_id=? AND status IN ('queued','running')",
                (owner, run_id),
            ).fetchone()
            if live:
                raise InvalidState("已存在活动轮次")
            row = query("SELECT status,attempt FROM sg_inv_turns WHERE owner=? AND run_id=? AND n=?",
                        (owner, run_id, turn_no)).fetchone()
            if not row:
                raise NotFound(f"{run_id}:{turn_no}")
            if row[0] != "waiting_input" or int(row[1]) > 1:
                raise InvalidState("该轮次不可恢复")
            cur = query(
                "UPDATE sg_inv_turns SET status='running',fence=fence+1,lease_until=?,attempt=attempt+1 "
                "WHERE owner=? AND run_id=? AND n=? AND status='waiting_input' AND cancel_requested=0",
                (ts + lease_seconds, owner, run_id, turn_no),
            )
            if int(cur.rowcount or 0) != 1:
                raise Conflict("补件恢复竞争失败")
            fence = query("SELECT fence FROM sg_inv_turns WHERE owner=? AND run_id=? AND n=?",
                          (owner, run_id, turn_no)).fetchone()[0]
        return {"owner": owner, "run_id": run_id, "turn_no": turn_no, "fence": int(fence)}

    def list_turns(self, owner: str, run_id: str) -> list[dict[str, Any]]:
        with self.db.transaction() as query:
            rows = query(
                "SELECT n,question,status,attempt,model_calls,tool_attempts,state_json,created "
                "FROM sg_inv_turns WHERE owner=? AND run_id=? ORDER BY n",
                (owner, run_id),
            ).fetchall()
        result = []
        for row in rows:
            state = json.loads(row[6])
            result.append({
                "turn": row[0], "question": row[1], "status": row[2], "attempt": row[3],
                "model_calls": state.get("model_calls_total", row[4]),
                "tool_calls": state.get("tool_calls_total", row[5]),
                "reported_tokens": state.get("reported_tokens_total", 0),
                "state": state, "created": row[7],
            })
        return result

    def list_runs(self, owner: str, report_id: str, *, limit: int = 10, now: int | None = None) -> list[dict[str, Any]]:
        ts = _now(now)
        with self.db.transaction() as query:
            rows = query(
                "SELECT r.id,r.expires,r.active_turn,r.next_seq,t.status,r.created "
                "FROM sg_inv_runs r LEFT JOIN sg_inv_turns t ON t.owner=r.owner AND t.run_id=r.id AND t.n=r.active_turn "
                "WHERE r.owner=? AND r.report_id=? AND r.expires>? ORDER BY r.created DESC LIMIT ?",
                (owner, report_id, ts, limit),
            ).fetchall()
        return [
            {"id": row[0], "expires": row[1], "turn": row[2], "latest_seq": int(row[3]) - 1,
             "status": row[4] or "queued", "created": row[5]}
            for row in rows
        ]

    def get_request(self, owner: str, key: str) -> dict[str, Any] | None:
        with self.db.transaction() as query:
            row = query(
                "SELECT request_hash,run_id,turn_no FROM sg_inv_requests WHERE owner=? AND idempotency_key=?",
                (owner, key),
            ).fetchone()
        if not row:
            return None
        return {"request_hash": row[0], "run_id": row[1], "turn_no": int(row[2])}

    def begin_turn(
        self, owner: str, run_id: str, expected_turn: int, *, key: str, request_hash: str,
        question: str, now: int | None = None,
    ) -> dict[str, Any]:
        """幂等追问：expected_turn 与活动轮次一致；同键同内容复用同一轮次。"""
        if not key or not request_hash:
            raise InvalidState("幂等键与请求摘要不能为空")
        ts = _now(now)
        self.get_run(owner, run_id, now=ts)
        if not question or len(question) > 500:
            raise InvalidState("问题长度必须在 1–500 字")
        with self.db.transaction() as query:
            run = query(self._lock("SELECT active_turn FROM sg_inv_runs WHERE owner=? AND id=?"),
                        (owner, run_id)).fetchone()
            existing = self._find_request(query, owner, key)
            if existing:
                if existing[0] != request_hash:
                    raise Conflict("相同幂等键但请求内容不同")
                turn_no = query("SELECT turn_no FROM sg_inv_requests WHERE owner=? AND idempotency_key=?",
                                (owner, key)).fetchone()[0]
                turn_status = query("SELECT status FROM sg_inv_turns WHERE owner=? AND run_id=? AND n=?",
                                    (owner, run_id, turn_no)).fetchone()
                return {"turn": int(turn_no), "reused": True,
                        "status": turn_status[0] if turn_status else "queued"}
            if int(run[0]) != int(expected_turn):
                raise Conflict("期望轮次与当前轮次不一致")
            current = query("SELECT status FROM sg_inv_turns WHERE owner=? AND run_id=? AND n=?",
                            (owner, run_id, expected_turn)).fetchone()
            if current and current[0] not in ("completed", "degraded", "failed"):
                raise Conflict("当前轮次不允许开启追问")
            count = query("SELECT COUNT(*) FROM sg_inv_turns WHERE owner=? AND run_id=?", (owner, run_id)).fetchone()[0]
            if count >= self.max_turns:
                raise InvalidState("超过最多 4 轮")
            n = count + 1
            query(
                "INSERT INTO sg_inv_turns(owner,run_id,n,question,status,state_json,created) VALUES (?,?,?,?,?,?,?)",
                (owner, run_id, n, question, "queued", "{}", ts),
            )
            query("UPDATE sg_inv_runs SET active_turn=? WHERE owner=? AND id=?", (n, owner, run_id))
            query(
                "INSERT INTO sg_inv_requests(owner,idempotency_key,operation,request_hash,run_id,turn_no,expires) "
                "VALUES (?,?,?,?,?,?,?)",
                (owner, key, "turn", request_hash, run_id, n, ts + self.ttl),
            )
            row_seq = query(self._lock("SELECT next_seq FROM sg_inv_runs WHERE owner=? AND id=?"),
                            (owner, run_id)).fetchone()
            seq = int(row_seq[0])
            query("UPDATE sg_inv_runs SET next_seq=? WHERE owner=? AND id=?", (seq + 1, owner, run_id))
            query(
                "INSERT INTO sg_inv_events(owner,run_id,seq,turn_no,kind,payload,created) VALUES (?,?,?,?,?,?,?)",
                (owner, run_id, seq, n, "queued", json.dumps({"turn": n, "status": "queued"}), ts),
            )
        return {"turn": n, "reused": False, "status": "queued"}

    def enqueue_source(
        self, owner: str, run_id: str, turn_no: int, *, key: str, request_hash: str,
        document: Any, now: int | None = None,
    ) -> dict[str, Any]:
        """校验幂等与状态后，把底本、幂等登记、同轮恢复入队与 queued 事件放在同一事务。"""
        ts = _now(now)
        run = self.get_run(owner, run_id, now=ts)
        if document.doc_hash != run.source_hash:
            raise InvalidState("合同底本摘要与 run 冻结版本不一致")
        with self.db.transaction() as query:
            active = query(self._lock("SELECT active_turn FROM sg_inv_runs WHERE owner=? AND id=?"),
                           (owner, run_id)).fetchone()
            if not active or int(active[0]) != int(turn_no):
                raise Conflict("期望轮次与当前轮次不一致")
            existing = self._find_request(query, owner, key)
            if existing:
                if existing[0] != request_hash or existing[1] != run_id:
                    raise Conflict("相同幂等键但请求内容不同")
                turn_row = query("SELECT status FROM sg_inv_turns WHERE owner=? AND run_id=? AND n=?",
                                 (owner, run_id, turn_no)).fetchone()
                return {"reused": True, "turn": turn_no, "status": turn_row[0] if turn_row else "queued"}
            turn = query(self._lock("SELECT status,attempt FROM sg_inv_turns WHERE owner=? AND run_id=? AND n=?"),
                         (owner, run_id, turn_no)).fetchone()
            if not turn:
                raise NotFound(f"{run_id}:{turn_no}")
            if turn[0] != "waiting_input" or int(turn[1]) > 1:
                raise Conflict("当前轮次不可补件或已补件一次")
            live = query("SELECT n FROM sg_inv_turns WHERE owner=? AND run_id=? AND status IN ('queued','running')",
                         (owner, run_id)).fetchone()
            if live:
                raise Conflict("已存在活动轮次")
            query(
                "INSERT INTO sg_inv_sources(owner,run_id,hash,scope_json,chunks_json,document_json,expires) "
                "VALUES (?,?,?,?,?,?,?) ON CONFLICT(owner,run_id) DO NOTHING",
                (owner, run_id, run.source_hash, "{}",
                 json.dumps([c.chunk_id for c in document.chunks]),
                 json.dumps(_document_payload(document), ensure_ascii=False, sort_keys=True), run.expires),
            )
            query(
                "INSERT INTO sg_inv_requests(owner,idempotency_key,operation,request_hash,run_id,turn_no,expires) "
                "VALUES (?,?,?,?,?,?,?)",
                (owner, key, "source", request_hash, run_id, turn_no, run.expires),
            )
            query("UPDATE sg_inv_turns SET status='queued',lease_until=0 WHERE owner=? AND run_id=? AND n=?",
                  (owner, run_id, turn_no))
            row_seq = query(self._lock("SELECT next_seq FROM sg_inv_runs WHERE owner=? AND id=?"),
                            (owner, run_id)).fetchone()
            seq = int(row_seq[0])
            query("UPDATE sg_inv_runs SET next_seq=? WHERE owner=? AND id=?", (seq + 1, owner, run_id))
            query(
                "INSERT INTO sg_inv_events(owner,run_id,seq,turn_no,kind,payload,created) VALUES (?,?,?,?,?,?,?)",
                (owner, run_id, seq, turn_no, "queued",
                 json.dumps({"turn": turn_no, "status": "queued", "resumed": True}), ts),
            )
        return {"reused": False, "turn": turn_no, "status": "queued"}

    def cancel_turn(
        self, owner: str, run_id: str, turn_no: int, *, key: str, request_hash: str,
        now: int | None = None,
    ) -> dict[str, Any]:
        """幂等取消：同一事务裁决 expected_turn、幂等键与取消标记/事件。"""
        ts = _now(now)
        self.get_run(owner, run_id, now=ts)
        with self.db.transaction() as query:
            active = query(self._lock("SELECT active_turn FROM sg_inv_runs WHERE owner=? AND id=?"),
                           (owner, run_id)).fetchone()
            if not active or int(active[0]) != int(turn_no):
                raise Conflict("期望轮次与当前轮次不一致")
            existing = self._find_request(query, owner, key)
            if existing:
                if existing[0] != request_hash:
                    raise Conflict("相同幂等键但请求内容不同")
                turn_row = query("SELECT status FROM sg_inv_turns WHERE owner=? AND run_id=? AND n=?",
                                 (owner, run_id, turn_no)).fetchone()
                return {"reused": True, "turn": turn_no, "status": turn_row[0] if turn_row else "cancelled"}
            turn = query("SELECT status,cancel_requested FROM sg_inv_turns WHERE owner=? AND run_id=? AND n=?",
                         (owner, run_id, turn_no)).fetchone()
            if not turn:
                raise NotFound(f"{run_id}:{turn_no}")
            query(
                "INSERT INTO sg_inv_requests(owner,idempotency_key,operation,request_hash,run_id,turn_no,expires) "
                "VALUES (?,?,?,?,?,?,?)",
                (owner, key, "cancel", request_hash, run_id, turn_no, ts + self.ttl),
            )
            query("UPDATE sg_inv_turns SET cancel_requested=1 WHERE owner=? AND run_id=? AND n=?",
                  (owner, run_id, turn_no))
            if turn[0] in ("queued", "waiting_input"):
                query(
                    "UPDATE sg_inv_turns SET status='cancelled',lease_until=0,state_json=? "
                    "WHERE owner=? AND run_id=? AND n=? AND status IN ('queued','waiting_input')",
                    (json.dumps({"last_status": "cancelled"}, ensure_ascii=False), owner, run_id, turn_no),
                )
                query("DELETE FROM sg_inv_answers WHERE owner=? AND run_id=? AND turn_no=?",
                      (owner, run_id, turn_no))
                row_seq = query(self._lock("SELECT next_seq FROM sg_inv_runs WHERE owner=? AND id=?"),
                                (owner, run_id)).fetchone()
                seq = int(row_seq[0])
                query("UPDATE sg_inv_runs SET next_seq=? WHERE owner=? AND id=?", (seq + 1, owner, run_id))
                query(
                    "INSERT INTO sg_inv_events(owner,run_id,seq,turn_no,kind,payload,created) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (owner, run_id, seq, turn_no, "cancelled",
                     json.dumps({"turn": turn_no, "status": "cancelled"}), ts),
                )
                return {"reused": False, "turn": turn_no, "status": "cancelled"}
            return {"reused": False, "turn": turn_no, "status": turn[0]}

    def get_answer(self, owner: str, run_id: str, turn_no: int, *, now: int | None = None) -> dict[str, Any] | None:
        self.get_run(owner, run_id, now=now)  # 过期/越权一律拒绝
        with self.db.transaction() as query:
            row = query(
                "SELECT question,answer,claims_json,evidence_json,gaps_json,status,created "
                "FROM sg_inv_answers WHERE owner=? AND run_id=? AND turn_no=?",
                (owner, run_id, turn_no),
            ).fetchone()
        if not row:
            return None
        return {"question": row[0], "answer": row[1], "claims": json.loads(row[2]),
                "evidence": json.loads(row[3]), "gaps": json.loads(row[4]),
                "status": row[5], "created": row[6]}

    def recent_answers(self, owner: str, run_id: str, limit: int = 2) -> list[dict[str, Any]]:
        with self.db.transaction() as query:
            rows = query(
                "SELECT turn_no FROM sg_inv_answers WHERE owner=? AND run_id=? ORDER BY turn_no DESC LIMIT ?",
                (owner, run_id, limit),
            ).fetchall()
        return [self.get_answer(owner, run_id, row[0]) for row in rows if row]

    # ---------------------------------------------------------------- cleanup
    def cleanup(self, now: int | None = None) -> int:
        ts = _now(now)
        deleted = 0
        with self.db.transaction() as query:
            rows = query("SELECT owner,id FROM sg_inv_runs WHERE expires<=?", (ts,)).fetchall()
            for owner, run_id in rows:
                for table in ("sg_inv_intents", "sg_inv_requests", "sg_inv_events", "sg_inv_sources", "sg_inv_turns"):
                    query(f"DELETE FROM {table} WHERE owner=? AND run_id=?", (owner, run_id))
                cur = query("DELETE FROM sg_inv_runs WHERE owner=? AND id=? AND expires<=?", (owner, run_id, ts))
                deleted += max(0, int(cur.rowcount or 0))
        return deleted


__all__ = [
    "DDL",
    "Conflict",
    "Expired",
    "INTENT_STATUS",
    "IntentRecord",
    "InvalidState",
    "InvestigationStore",
    "NotFound",
    "RunRecord",
    "StaleFence",
    "StoreError",
    "TERMINAL",
    "TurnRecord",
    "_day",
]
