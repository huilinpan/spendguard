"""企业自选的持久化识别任务。事务中不调用外部服务。"""
import hashlib
import json
import logging
import secrets
import threading
import time
from dataclasses import dataclass, field

from . import ingest_api
from .workspace import DRAFT_TTL, Workspace, WorkspaceError

LEASE = 600
TTL = DRAFT_TTL
DDL = (
    """CREATE TABLE IF NOT EXISTS sg_ocr_jobs (
        id TEXT PRIMARY KEY, owner TEXT NOT NULL, fingerprint TEXT NOT NULL,
        filename TEXT NOT NULL, kind TEXT NOT NULL, payload TEXT, result TEXT,
        state TEXT NOT NULL, created BIGINT NOT NULL, expires BIGINT NOT NULL,
        lease BIGINT DEFAULT 0, attempts INTEGER DEFAULT 0, charged INTEGER DEFAULT 0,
        message TEXT DEFAULT '', UNIQUE(owner,fingerprint))""",
    "CREATE INDEX IF NOT EXISTS sg_jobs_due ON sg_ocr_jobs(state,created)",
    "CREATE INDEX IF NOT EXISTS sg_jobs_expiry ON sg_ocr_jobs(expires)",
)


def require_company(space):
    if not space.company:
        raise WorkspaceError("请先登录企业账户", 403)


def maintain(q, now, owner=None):
    # The worker may sweep all queues. A user submission only touches its own company.
    where = " AND owner=?" if owner is not None else ""
    params = (now, owner) if owner is not None else (now,)
    q("DELETE FROM sg_ocr_jobs WHERE expires<=?" + where, params)
    q("UPDATE sg_ocr_jobs SET state='queued' WHERE state='running' AND lease<=? AND charged=0 "
      "AND attempts<2" + where, params)
    q("UPDATE sg_ocr_jobs SET state='failed',message='任务中断，请核实后重试或手工录入',"
      "payload=CASE WHEN attempts>=2 THEN NULL ELSE payload END "
      "WHERE state='running' AND lease<=?" + where, params)


def submit(space, body):
    require_company(space)
    if body.manual or ingest_api._provider() is None:
        raise WorkspaceError("后台识别需要选择自动识别并配置模型")
    content = ingest_api._decode(body.content_b64)
    if not content or len(content) > 15 * 1024**2 or not 0 < len(body.filename) <= 255:
        raise WorkspaceError("请上传非空且不超过 15 MB 的文件，并检查文件名")
    from ..sensitive import private_text
    if private_text(body.filename):
        raise WorkspaceError("请移除文件名中的敏感信息",400)
    kind = body.doc_type.value
    digest = hashlib.sha256(kind.encode() + b":" + content).hexdigest()
    now = int(time.time())
    with space.db.transaction() as q:
        if space.db.url:
            q("SELECT id FROM sg_accounts WHERE id=? FOR UPDATE", (space.owner,))
        maintain(q, now, space.owner)
        row = q("SELECT id FROM sg_ocr_jobs WHERE owner=? AND fingerprint=?",
                (space.owner, digest)).fetchone()
        if row:
            return {"id": row[0], "duplicate": True}
        count, pending = q("SELECT COUNT(*),COUNT(payload) FROM sg_ocr_jobs WHERE owner=?",
                           (space.owner,)).fetchone()
        if count >= 30 or pending >= 5:
            raise WorkspaceError("后台任务已满，请稍后重试或手工录入", 429)
        key = secrets.token_hex(16)
        q("INSERT INTO sg_ocr_jobs(id,owner,fingerprint,filename,kind,payload,state,created,expires) "
          "VALUES(?,?,?,?,?,?,'queued',?,?)",
          (key, space.owner, digest, body.filename, kind, body.content_b64, time.time_ns() // 1000, now + TTL))
    return {"id": key, "duplicate": False}


def recent(space):
    require_company(space)
    with space.db.transaction() as q:
        rows = q("SELECT id,filename,kind,state,message,charged,attempts,expires,payload IS NOT NULL "
                 "FROM sg_ocr_jobs WHERE owner=? AND expires>? ORDER BY created DESC",
                 (space.owner, int(time.time()))).fetchall()
    return [dict(id=k, filename=f, doc_type=d, state=s, message=m, pages=p, attempts=a,
                 expires=e, retryable=bool(present and s == "failed" and a < 2))
            for k, f, d, s, m, p, a, e, present in rows]


def result(space, key):
    require_company(space)
    with space.db.transaction() as q:
        row = q("SELECT result FROM sg_ocr_jobs WHERE id=? AND owner=? AND expires>? AND state='done'",
                (key, space.owner, int(time.time()))).fetchone()
    if not row:
        raise WorkspaceError("任务未完成或已过期", 404)
    data = json.loads(row[0])
    draft = space.get(data["session_id"])
    data["revision"] = draft.revision
    data["payment_terms"] = (draft.confirmed or {}).get("payment_terms", "")
    for field in data["draft"]["fields"]:
        if draft.confirmed and field["name"] in draft.confirmed:
            field["value"] = draft.confirmed[field["name"]]
    return data


def retry(space, key):
    require_company(space)
    with space.db.transaction() as q:
        changed = q("UPDATE sg_ocr_jobs SET state='queued',message='' WHERE id=? AND owner=? "
                    "AND state='failed' AND attempts<2 AND payload IS NOT NULL AND expires>?",
                    (key, space.owner, int(time.time())))
        if not changed.rowcount:
            raise WorkspaceError("任务已过期或不可重试", 409)
    return {"id": key}


@dataclass(frozen=True)
class JobSpace(Workspace):
    key: str = ""
    attempt: int = 0
    _staged: list = field(default_factory=list, init=False, repr=False, compare=False)

    def save_drafts(self, drafts):
        # The recognizer can finish after takeover. Keep drafts private until the
        # attempt has won publication in the same transaction as its result.
        self._staged.extend(drafts)

    def reserve(self, pages):
        with self.db.transaction() as q:
            now = int(time.time())
            row = q("UPDATE sg_ocr_jobs SET lease=? WHERE id=? AND owner=? AND state='running' AND attempts=? "
                    "AND expires>? AND lease>? RETURNING charged",
                    (now + LEASE, self.key, self.owner, self.attempt, now, now)).fetchone()
            if not row:
                raise WorkspaceError("任务已失效")
            if not row[0]:
                self.reserve_in(q, pages)
                q("UPDATE sg_ocr_jobs SET charged=? WHERE id=?", (pages, self.key))


def process_one(db):
    now = int(time.time())
    with db.transaction() as q:
        maintain(q, now)
        row = q("SELECT id,owner,filename,payload,kind,attempts FROM sg_ocr_jobs "
                "WHERE state='queued' ORDER BY created LIMIT 1" +
                (" FOR UPDATE SKIP LOCKED" if db.url else "")).fetchone()
        if not row:
            return False
        key, owner, filename, payload, kind, previous = row
        q("UPDATE sg_ocr_jobs SET state='running',lease=?,attempts=attempts+1 WHERE id=?",
          (now + LEASE, key))
    space = JobSpace(db, owner, "企业", key, previous + 1)
    output, message, can_retry = None, "", False
    try:
        data = ingest_api.extract_document(filename, payload, kind, store=space)
        if data["provider"] == "manual":
            raise WorkspaceError("模型配置不可用，请手工录入")
        output = json.dumps(data, ensure_ascii=False)
    except WorkspaceError as exc:
        can_retry = exc.status == 502 and not previous
        message = ("本日识别额度不足，请手工录入" if exc.status == 429 else
                   "外部识别未完成" if can_retry else "任务未完成，请核实后手工录入")
    except ingest_api.IngestError:
        message = "文件无法解析，请检查格式或手工录入"
    except Exception:
        message = "处理失败，请手工录入"
        logging.warning("OCR job processing failed")
    with db.transaction() as q:
        now = int(time.time())
        published = q("UPDATE sg_ocr_jobs SET state=?,message=?,payload=?,result=? "
                      "WHERE id=? AND owner=? AND state='running' AND attempts=? AND expires>? AND lease>?",
                      ("done" if output else "failed", message, payload if can_retry else None,
                       output, key, owner, previous + 1, now, now))
        if published.rowcount and output and space._staged:
            space._save_drafts_in(q, space._staged, now)
    return True


class Worker:
    def __init__(self, db):
        self.db = db
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True, name="sg-ocr")

    def run(self):
        while not self.stop.is_set():
            self.wake.clear()
            try:
                if process_one(self.db):
                    continue
            except Exception:
                logging.warning("OCR queue unavailable, retrying later")
            self.wake.wait(15)


def retention(space):
    """Preview only. No client-supplied owner, cutoff or execution flag."""
    from . import scopes, team
    if space.role not in ("admin", "solo"):
        raise WorkspaceError("仅管理员可预演",403)
    with space.db.transaction() as q:
        team.current(q,space)
        scopes.current(q,space,"retention_preview")
        return dict(dry_run=True, expired=_expired(q,space.owner,int(time.time())),
                    ocr_ttl_seconds=TTL, draft_ttl_seconds=DRAFT_TTL, export_cached=False)


def _expired(q, owner, now):
    return {table:q(f"SELECT COUNT(*) FROM {table} WHERE owner=? AND expires<=?",(owner,now)).fetchone()[0]
            for table in ("sg_drafts","sg_ocr_jobs")}
