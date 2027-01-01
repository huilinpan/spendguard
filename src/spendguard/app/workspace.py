"""企业工作区。DATABASE_URL 未设置时只提供进程内访客演示。"""
from __future__ import annotations

from ..sensitive import private_fields

import hashlib
import json
import os
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from decimal import Decimal

from ..ingest.session import DraftSession, SessionNotFound, revised
from ..ingest.types import DocType, Extraction, FieldCandidate
from ..ingest.verify import verify_against_source

COOKIE_TTL = 8 * 3600
DRAFT_TTL = 1800
_PASSWORD_SLOTS = threading.BoundedSemaphore(2)

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS sg_accounts (
        id TEXT PRIMARY KEY, login TEXT UNIQUE NOT NULL, company TEXT NOT NULL,
        salt TEXT NOT NULL, verifier TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS sg_logins (
        digest TEXT PRIMARY KEY, account TEXT NOT NULL REFERENCES sg_accounts(id),
        expires BIGINT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS sg_drafts (
        owner TEXT NOT NULL, sid TEXT NOT NULL, revision INTEGER NOT NULL,
        expires BIGINT NOT NULL, body TEXT NOT NULL, PRIMARY KEY(owner, sid))""",
    "CREATE INDEX IF NOT EXISTS sg_drafts_expiry ON sg_drafts(expires)",
    """CREATE TABLE IF NOT EXISTS sg_usage (
        bucket TEXT NOT NULL, day TEXT NOT NULL, pages INTEGER NOT NULL,
        PRIMARY KEY(bucket, day))""",
    """CREATE TABLE IF NOT EXISTS sg_reports (
        account TEXT NOT NULL REFERENCES sg_accounts(id), id TEXT NOT NULL, created BIGINT NOT NULL,
        case_id TEXT NOT NULL, mode TEXT NOT NULL, body TEXT NOT NULL, PRIMARY KEY(account, id))""",
    "CREATE INDEX IF NOT EXISTS sg_reports_recent ON sg_reports(account, created DESC)",
)


class WorkspaceError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def _verifier(password, salt):
    with _PASSWORD_SLOTS:
        return hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=2**15, r=8, p=3,
                              maxmem=64 * 1024**2).hex()


def _pack(draft):
    record = asdict(draft)
    if private_fields(record):
        raise WorkspaceError("草稿包含疑似凭据或完整账号，请脱敏后重试",400)
    return json.dumps(record, default=str, ensure_ascii=False)


def _unpack(body):
    data = json.loads(body)
    data["doc_type"] = DocType(data["doc_type"])
    data["changes"] = tuple(data["changes"])
    raw = data["extraction"]
    raw["doc_type"] = data["doc_type"]
    raw["cost_cny"] = Decimal(raw["cost_cny"])
    raw["notes"] = tuple(raw["notes"])
    raw["fields"] = {k: FieldCandidate(**v) for k, v in raw["fields"].items()}
    data["extraction"] = Extraction(**raw)
    return DraftSession(**data)


class Database:
    def __init__(self, url=None, *, signup="", guest_pages=50, company_pages=100):
        self.url = url
        self.signup = signup if url else ""
        self.guest_pages = max(0, guest_pages)
        self.company_pages = max(0, company_pages)
        if not url:
            self._lock = threading.Lock()
            self._memory = sqlite3.connect(":memory:", check_same_thread=False)
        from .budgets import DDL as budget_sql
        from .cashflow import DDL as cashflow_sql
        from .jobs import DDL
        from .ledger import DDL as ledger_sql
        from .obligations import DDL as obligation_sql
        from .payees import DDL as payee_sql
        from .receivables import DDL as ar_sql
        from .reconciliation import DDL as recon_sql
        from .scheduling import DDL as policy_sql
        from . import (
            accounting,
            alerts,
            approvals,
            assistant_v53,
            collab_review,
            cross_close,
            executive_brief,
            expenses,
            fx,
            gl_reporting,
            invoices,
            intake,
            policy_kb,
            settlements,
            supplier_risk,
            team,
            treasury,
            treasury_plan,
            treasury_v52,
            scopes,
            workpaper,
        )
        with self.transaction() as query:
            for sql in _SCHEMA + DDL + recon_sql + ar_sql + cashflow_sql + policy_sql + (ledger_sql, payee_sql, obligation_sql, budget_sql):
                query(sql)
            for sql in team.DDL + scopes.DDL + intake.DDL:
                query(sql)
            team.migrate(query)
            team.migrate_audit(query, bool(self.url))
            approvals.migrate(query)
            for sql in (
                (invoices.DDL, expenses.DDL, supplier_risk.DDL)
                + treasury.DDL + fx.DDL + workpaper.DDL
                + policy_kb.DDL + executive_brief.DDL + alerts.DDL + treasury_plan.DDL + collab_review.DDL
                + settlements.DDL + cross_close.DDL + accounting.DDL + gl_reporting.DDL + treasury_v52.DDL + assistant_v53.DDL
            ):
                query(sql)

    def close(self):
        if not self.url:
            self._memory.close()

    @classmethod
    def from_env(cls):
        return cls(os.getenv("DATABASE_URL", "").strip(), signup=os.getenv("SG_SIGNUP_CODE", "").strip(),
                   guest_pages=int(os.getenv("SG_GUEST_OCR_PAGES", "50")),
                   company_pages=int(os.getenv("SG_COMPANY_OCR_PAGES", "100")))

    @contextmanager
    def transaction(self):
        if self.url:
            import psycopg

            with psycopg.connect(self.url, connect_timeout=5) as conn:
                yield lambda sql, args=(): conn.execute(sql.replace("?", "%s"), args)
        else:
            with self._lock, self._memory as conn:
                yield conn.execute

    def authenticate(self, fields, *, create=False):
        if not self.url:
            raise WorkspaceError("演示实例未启用企业账户", 403)
        login = str(fields.get("login") or "").strip().casefold()
        password = fields.get("password")
        if not 3 <= len(login) <= 80 or not isinstance(password, str) or not 12 <= len(password) <= 128:
            raise WorkspaceError("账号需 3–80 个字符，密码需 12–128 个字符")
        if create:
            company = str(fields.get("company") or "").strip()
            if not self.signup or not secrets.compare_digest(
                    self.signup.encode(), str(fields.get("invite", "")).encode()):
                raise WorkspaceError("注册未开放或邀请码不正确", 403)
            if not 1 <= len(company) <= 80:
                raise WorkspaceError("请填写企业名称，最多 80 个字符")
            account, salt = secrets.token_hex(16), secrets.token_hex(16)
            verifier = _verifier(password, salt)
        else:
            with self.transaction() as query:
                row = query("SELECT id,salt,verifier FROM sg_accounts WHERE login=?", (login,)).fetchone()
            candidate = _verifier(password, row[1] if row else secrets.token_hex(16))
            if not row or not secrets.compare_digest(candidate, row[2]):
                raise WorkspaceError("账号或密码不正确", 401)
            account = row[0]

        token = secrets.token_urlsafe(32)
        with self.transaction() as query:
            if create:
                inserted = query("INSERT INTO sg_accounts(id,login,company,salt,verifier) VALUES (?,?,?,?,?) "
                                 "ON CONFLICT(login) DO NOTHING", (account, login, company, salt, verifier))
                if not inserted.rowcount:
                    raise WorkspaceError("账号已被使用", 409)
                query("INSERT INTO sg_members(actor,owner,role,version,active) VALUES (?,?,'solo',1,1)",
                      (account, account))
            elif not query("SELECT 1 FROM sg_members WHERE actor=? AND active=1 FOR SHARE", (account,)).fetchone():
                raise WorkspaceError("成员资格已停用", 403)
            query("DELETE FROM sg_logins WHERE expires<=?", (int(time.time()),))
            query("INSERT INTO sg_logins(digest,account,expires) VALUES (?,?,?)",
                  (_digest(token), account, int(time.time()) + COOKIE_TTL))
        return token

    def logout(self, token):
        with self.transaction() as query:
            query("DELETE FROM sg_logins WHERE digest=?", (_digest(token),))

    def resolve(self, token):
        if token and self.url:
            with self.transaction() as query:
                row = query("SELECT m.owner,a.company,m.actor,m.role,m.version FROM sg_logins l "
                            "JOIN sg_members m ON l.account=m.actor JOIN sg_accounts a ON a.id=m.owner "
                            "WHERE l.digest=? AND l.expires>? AND m.active=1",
                            (_digest(token), int(time.time()))).fetchone()
                if row:
                    from .scopes import access, policy
                    rights = access(policy(query, row[0]), row[2], row[4])
                    return Workspace(self, row[0], row[1], actor=row[2], role=row[3], member_version=row[4],
                                     access=rights)
        return Workspace(self, "guest-" + _digest(token or secrets.token_urlsafe(32)))


@dataclass(frozen=True)
class Workspace:
    db: Database
    owner: str
    company: str = ""
    actor: str = field(default="", kw_only=True)
    role: str = field(default="solo", kw_only=True)
    member_version: int = field(default=1, kw_only=True)
    access: object | None = field(default=None, kw_only=True)

    def _budget(self):
        bucket = self.owner if self.company else "guests"
        limit = self.db.company_pages if self.company else self.db.guest_pages
        return bucket, datetime.now(timezone.utc).date().isoformat(), limit

    def status(self):
        bucket, day, limit = self._budget()
        with self.db.transaction() as query:
            row = query("SELECT pages FROM sg_usage WHERE bucket=? AND day=?", (bucket, day)).fetchone()
        return {"company": self.company, "accounts": bool(self.db.url), "signup": bool(self.db.signup),
                "limit": limit, "remaining": max(0, limit - (row[0] if row else 0)), "day": day}

    def reserve(self, pages):
        # 单条写入完成检查与占用。按整份文档预留，外部请求失败不自动返还。
        with self.db.transaction() as query:
            self.reserve_in(query, pages)

    def reserve_in(self, query, pages):
        bucket, day, limit = self._budget()
        if 0 < pages <= limit:
            row = query("INSERT INTO sg_usage(bucket,day,pages) VALUES (?,?,?) "
                        "ON CONFLICT(bucket,day) DO UPDATE SET pages=sg_usage.pages+excluded.pages "
                        "WHERE sg_usage.pages+excluded.pages<=? RETURNING pages",
                        (bucket, day, pages, limit)).fetchone()
            if row:
                return
        raise WorkspaceError("本日识别额度不足，请切换到手工录入并重新选择文件。", 429)

    def recognize(self, provider, document, kind):
        self.reserve(len(document.images) + len(document.texts))
        try:
            raw = provider.extract(document, kind)
            return verify_against_source(raw, document.texts)[0]
        except Exception as exc:
            raise WorkspaceError("外部识别未完成，可切换到手工录入并重新选择文件。", 502) from exc

    def create(self, *, doc_type, filename, source_hash, extraction, source_preview=""):
        draft = DraftSession(secrets.token_urlsafe(16), doc_type, filename, source_hash, extraction,
                             source_preview=source_preview[:4000])
        self.save_drafts([draft])
        return draft

    def save_drafts(self, drafts):
        """Reserve capacity and publish all staged drafts in the same transaction."""
        with self.db.transaction() as query:
            self._save_drafts_in(query, drafts, int(time.time()))

    def _save_drafts_in(self, query, drafts, now):
        query("DELETE FROM sg_drafts WHERE expires<=?", (now,))
        if not self.company:
            count = query("SELECT COUNT(*) FROM sg_drafts WHERE substr(owner,1,6)='guest-'").fetchone()[0]
            if count + len(drafts) > 500:
                raise WorkspaceError("访客草稿已满，请稍后重试", 429)
        for draft in drafts:
            query("INSERT INTO sg_drafts(owner,sid,revision,expires,body) VALUES (?,?,?,?,?)",
                  (self.owner, draft.sid, 0, now + DRAFT_TTL, _pack(draft)))

    def get(self, sid):
        with self.db.transaction() as query:
            if self.actor:
                from . import scopes
                scopes.current(query,self,"session")
            row = query("SELECT body FROM sg_drafts WHERE owner=? AND sid=? AND expires>?",
                        (self.owner, sid, int(time.time()))).fetchone()
        if not row:
            raise SessionNotFound(sid)
        return _unpack(row[0])

    def confirm(self, sid, values, *, revision):
        draft = self.get(sid)
        if draft.revision != revision:
            raise ValueError("单据已更新")
        updated = revised(draft, values)
        with self.db.transaction() as query:
            result = query("UPDATE sg_drafts SET body=?,revision=? WHERE owner=? AND sid=? "
                           "AND revision=? AND expires>?",
                           (_pack(updated), updated.revision, self.owner, sid, revision, int(time.time())))
            if not result.rowcount:
                raise ValueError("单据已更新或过期")
            if self.company:
                query("UPDATE sg_payment_sources SET stale=1 WHERE owner=? AND sid=? AND revision<>?",
                      (self.owner, sid, updated.revision))
        return updated

    def archive(self, report, *, sessions=None):
        if not self.company:
            return None
        body = json.dumps(report, ensure_ascii=False, sort_keys=True)
        key = _digest(body)
        with self.db.transaction() as query:
            query("INSERT INTO sg_reports(account,id,created,case_id,mode,body) VALUES (?,?,?,?,?,?) "
                  "ON CONFLICT(account,id) DO NOTHING",
                  (self.owner, key, time.time_ns() // 1000, report["case_id"], report["mode"], body))
            if sessions:
                from .approvals import bind_sources
                bind_sources(query, self.owner, key, report, sessions)
        return key

    def recent(self):
        if not self.company:
            return []
        with self.db.transaction() as query:
            if self.actor:
                from . import scopes
                if not scopes.current(query,self)[1].enterprise:
                    return []
            rows = query("SELECT id,created,case_id,mode,body FROM sg_reports WHERE account=? "
                         "ORDER BY created DESC LIMIT 20", (self.owner,)).fetchall()
        result = []
        for key, created, case, mode, body in rows:
            try:
                as_of = json.loads(body).get("as_of") or ""
            except Exception:  # noqa: BLE001 - 旧坏数据不影响列表
                as_of = ""
            result.append({"id": key, "created": created // 1000, "case_id": case, "mode": mode,
                           "as_of": as_of})
        return result

    def read_report(self, key):
        with self.db.transaction() as query:
            if self.actor:
                from . import scopes
                scopes.current(query,self,"report")
            row = query("SELECT body FROM sg_reports WHERE account=? AND id=?", (self.owner, key)).fetchone()
        if not row:
            raise WorkspaceError("未找到审核记录", 404)
        return json.loads(row[0])
