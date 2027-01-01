"""Local-only interview routes. These are never installed by the enterprise application."""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from contextlib import asynccontextmanager, closing, contextmanager
import json
from pathlib import Path
import secrets
import sqlite3
from threading import RLock
from typing import Literal

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import FileResponse
from starlette.requests import ClientDisconnect
from pydantic import BaseModel, ConfigDict, Field

from . import studio_assistant, studio_import, studio_workflow
from . import studio_data as book, studio_delivery as delivery
from .contract_review import is_local, _model
from .pages import STATIC
from .web import create_app
from .workspace import Database, WorkspaceError

MARKER = delivery.FORMAT
COOKIE = "sg_interview_tab"
ROLES = {"admin":"演示管理员", "operator":"经办人", "approver":"审批人",
         "cashier":"出纳", "auditor":"审计员"}


class Input(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")


class Revision(Input):
    revision: int = Field(ge=1)


class Payment(Revision):
    contract: str = Field(max_length=20)
    invoice: str = Field(max_length=10)
    first: str = Field(max_length=10)
    second: str = Field(max_length=10)
    third: str = Field(max_length=10)


class Reset(Revision):
    confirm: bool


class Role(Input):
    role: Literal["admin","operator","approver","cashier","auditor"]


class Store:
    """Only input deltas are persisted. A generation survives reset, reload and process races."""
    SCHEMA = ("CREATE TABLE interview_v1 (id INTEGER PRIMARY KEY CHECK(id=1),"
              "version INTEGER NOT NULL, changes TEXT NOT NULL)")

    def __init__(self, path: Path, *, readonly=False):
        self.path = Path(path).absolute()
        self.lock = RLock()
        self.cached = None
        self.readonly = readonly
        self._check_path()
        create = not self.path.exists() and not readonly
        with self._connection(create=create) as conn:
            if create:
                conn.execute("BEGIN IMMEDIATE")
                if not conn.execute("SELECT 1 FROM sqlite_master").fetchone():
                    conn.execute(self.SCHEMA)
                    conn.execute("INSERT INTO interview_v1 VALUES (1,1,'[]')")
            if conn.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise WorkspaceError("演示文件未通过完整性检查，已停止。")
            self._load(conn)

    def _check_path(self):
        if self.path.resolve() != self.path or self.path.is_symlink():
            raise WorkspaceError("演示目录或文件包含重定向，已停止。")
        if self.path.exists():
            stat = self.path.stat()
            if not self.path.is_file() or not stat.st_size or stat.st_nlink != 1:
                raise WorkspaceError("演示文件为空或路径异常，已保留原文件。")

    @contextmanager
    def _connection(self, *, create=False):
        self._check_path()
        mode = "ro" if self.readonly else "rwc" if create else "rw"
        try:
            with closing(sqlite3.connect(self.path.as_uri()+"?mode="+mode, uri=True)) as conn, conn:
                conn.execute("PRAGMA trusted_schema=OFF")
                yield conn
        except sqlite3.Error:
            self.cached = None
            raise WorkspaceError("无法核验本机演示文件，请检查文件完整性、占用或权限。", 409) from None

    def _load(self, conn):
        if conn.execute("SELECT sql FROM sqlite_master").fetchall() != [(self.SCHEMA,)]:
            raise WorkspaceError("不是独立演示数据文件，已停止。")
        rows = conn.execute("SELECT version, changes FROM interview_v1 WHERE id=1").fetchall()
        if len(rows) != 1:
            raise WorkspaceError("演示文件缺少有效版本，已停止。")
        row = rows[0]
        if self.cached and row == self.cached[0]:
            return self.cached
        try:
            if (type(row[0]) is not int or not 1 <= row[0] <= delivery.MAX_VERSION
                    or not isinstance(row[1],str) or len(row[1].encode()) > delivery.MAX_BYTES):
                raise ValueError
            changes = json.loads(row[1], object_pairs_hook=delivery.unique_fields)
            if not isinstance(changes,list) or len(changes)>70:
                raise ValueError
            prior = 1
            for change in changes:
                item = Payment.model_validate(change)
                if not prior <= item.revision < row[0]:
                    raise ValueError
                prior = item.revision
            data = book.build(changes)
        except (ValueError, RecursionError, WorkspaceError):
            raise WorkspaceError("演示数据无效，未覆盖原文件。",409) from None
        if not all(book.checks(data).values()):
            raise WorkspaceError("本机数据未通过核对，请保留原文件。",409)
        self.cached = row,changes,data
        return self.cached

    def _current(self, conn, expected):
        row, changes, data = self._load(conn)
        if expected is not None and expected != row[0]:
            raise WorkspaceError("记录已更新，请刷新后重试。",409)
        return row[0], changes, data

    def snapshot(self, expected=None):
        with self.lock, self._connection() as conn:
            version, _, data = self._current(conn, expected)
            return version, data

    def backup(self, expected):
        with self.lock, self._connection() as conn:
            version, changes, _ = self._current(conn, expected)
            return delivery.backup(version, changes)

    def _write(self, conn, version, changes):
        if version >= delivery.MAX_VERSION:
            raise WorkspaceError("本机演示版本已达上限。",409)
        conn.execute("UPDATE interview_v1 SET version=?,changes=? WHERE id=1",
                     (version+1,json.dumps(changes,sort_keys=True)))
        self._load(conn)  # Rebuild and reconcile before commit.
        return version+1

    def restore(self, body, secret):
        with self.lock, self._connection() as conn:
            if body.confirm:
                conn.execute("BEGIN IMMEDIATE")
            version, _, data = self._current(conn, body.revision)
            changes, preview = delivery.plan(body, secret, data)
            if not body.confirm:
                return preview
            return dict(revision=self._write(conn,version,changes), restored=len(changes))

    def save(self, payload):
        with self.lock, self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            version, changes, data = self._current(conn, payload["revision"])
            if "confirm" in payload:
                if not Reset.model_validate(payload).confirm:
                    raise WorkspaceError("需确认恢复演示数据。")
                new, result = [], {}
            else:
                change = Payment.model_validate(payload).model_dump()
                result = book.exercise(data,change)
                new = [*changes,change]
            return dict(revision=self._write(conn,version,new),**result)


async def discard_rejected_body(request: Request):
    """Avoid resetting Windows short connections before the 403 can be received."""
    if request.method!="POST" or request.headers.get("expect","").lower()=="100-continue":
        return
    remaining=64*1024
    try:
        async with asyncio.timeout(0.25):
            async for chunk in request.stream():
                remaining-=len(chunk)
                if remaining<=0:
                    break
    except (TimeoutError,ClientDisconnect):
        return


def application(path):
    store = Store(path)
    isolated = Database(guest_pages=0,company_pages=0)
    app = create_app(isolated)
    original = app.router.lifespan_context

    @asynccontextmanager
    async def lifetime(instance):
        try:
            async with original(instance):
                yield
        finally:
            isolated.close()
    app.router.lifespan_context = lifetime

    @app.middleware("http")
    async def local(request, call_next):
        if (not is_local(request) or any(key.lower().startswith("x-forwarded-") for key in request.headers)
                or request.url.path.startswith("/api/studio") and
                request.headers.get("sec-fetch-site") not in (None, "same-origin", "none")):
            await discard_rejected_body(request)
            response = Response('{"error":"loopback only"}',403,media_type="application/json")
        else:
            response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
        response.headers["X-Frame-Options"] = "DENY"
        return response

    @app.get("/interview",include_in_schema=False)
    def homepage():
        return FileResponse(STATIC/"studio.html")

    @app.get("/interview/{name}",include_in_schema=False)
    def asset(name:str):
        if name not in delivery.PUBLIC:
            raise WorkspaceError("未找到本地资源。",404)
        return FileResponse(STATIC/name)

    sandboxes = {}
    confirmations = {}
    conversations = {}
    sessions = OrderedDict()
    lock = RLock()

    def forget(key):
        sessions.pop(key,None)
        conversations.pop(key,None)
        confirmations.pop(key,None)
        sandboxes.pop(key,None)

    @contextmanager
    def active(request,current):
        with lock:
            key=request.cookies.get(COOKIE)
            if not key or sessions.get(key)!=current:
                raise WorkspaceError("演示岗位或会话已改变，请刷新。",409)
            yield key

    def session(request: Request):
        if request.method=="POST" and request.headers.get("X-Studio")!="1":
            raise WorkspaceError("请在演示中心操作。",403)
        key = request.cookies.get(COOKIE)
        with lock:
            if key not in sessions:
                raise WorkspaceError("本机演示会话已结束，请刷新。",403)
            return sessions[key]

    def conversation(request,current,reset=False):
        key=request.cookies.get(COOKIE)
        with lock:
            if not key or sessions.get(key)!=current:
                raise WorkspaceError("请刷新演示会话。",403)
            if reset or key not in conversations:
                conversations[key]=studio_assistant.Conversation()
            return conversations[key]

    def session_key(request,current):
        key=request.cookies.get(COOKIE)
        with lock:
            if not key or sessions.get(key)!=current:
                raise WorkspaceError("请刷新演示会话。",403)
            return confirmations[key]

    @contextmanager
    def workflow(request,current):
        key=request.cookies.get(COOKIE)
        # Serialize the role and revision check with the append. No I/O to a payment service.
        with lock,store.lock:
            if not key or sessions.get(key)!=current:
                raise WorkspaceError("演示岗位或会话已改变，请刷新。",409)
            version,data=store.snapshot()
            if key not in sandboxes or sandboxes[key].revision!=version:
                sandboxes[key]=studio_workflow.Sandbox(version)
            yield sandboxes[key],data

    router = APIRouter(prefix="/api/studio",include_in_schema=False)
    studio_workflow.install(router,session,workflow,ROLES)
    studio_import.install(router,store,session,session_key)
    studio_assistant.install(router,store,session,conversation,
                             lambda req,current: conversation(req,current,reset=True))

    @router.get("/health")
    def health():
        version, data = store.snapshot()
        return dict(marker=MARKER, assistant=True, inspection=True, workflow=True, delivery=True,
                    assets_ready=all(delivery.assets(STATIC).values()),revision=version, checks=book.checks(data),
                    local_model_configured=bool(_model()), connected_ledger=False)

    @router.get("")
    def overview(request: Request, response: Response, dept: str=""):
        version, data = store.snapshot()
        key = request.cookies.get(COOKIE)
        with lock:
            if key not in sessions:
                key = secrets.token_urlsafe(32)
                sessions[key] = "admin"
                confirmations[key]=secrets.token_bytes(32)
                if len(sessions)>128:
                    forget(next(iter(sessions)))
                response.set_cookie(COOKIE,key,httponly=True,samesite="strict",path="/api/studio")
            role = sessions[key]
        return dict(**book.dashboard(data,dept), checks=book.checks(data),
                    revision=version, role=role, roles=ROLES, saved=len(data["invoices"])-1000,
                    model_configured=bool(_model()), can_save=role in ("admin","operator"),
                    can_reset=role=="admin")

    @router.post("/role")
    def change_role(request: Request, body: Role, current=Depends(session)):
        with lock:
            key=request.cookies[COOKIE]
            if sessions.get(key)!=current:
                raise WorkspaceError("会话已失效，请刷新。",403)
            sessions[key] = body.role
            if key in sandboxes:
                sandboxes[key].rotate()
            confirmations[key]=secrets.token_bytes(32)
            conversations.pop(key,None)
        return dict(role=body.role)

    @router.get("/delivery")
    def readiness(request: Request, current=Depends(session)):
        with active(request,current):
            version, data = store.snapshot()
            checks = delivery.assets(STATIC) | book.checks(data)
            return dict(ready=all(checks.values()), checks=checks, revision=version,
                        saved=len(data["invoices"])-1000, payments=len(data["payments"]),
                        can_manage=current=="admin", model_configured=bool(_model()),
                        role=current, connected_ledger=False)

    @router.post("/delivery/backup")
    def backup(request: Request, body: Revision, current=Depends(session)):
        with active(request,current):
            if current!="admin":
                raise WorkspaceError("只有演示管理员可以备份。",403)
            return store.backup(body.revision)

    @router.post("/delivery/restore")
    def restore(request: Request, body: delivery.Restore, current=Depends(session)):
        with active(request,current) as key:
            if current!="admin":
                raise WorkspaceError("只有演示管理员可以恢复。",403)
            result=store.restore(body,confirmations[key])
            if body.confirm:
                # All windows share one demo book. Forget references to the old version.
                conversations.clear()
                sandboxes.clear()
            return result

    @router.post("/delivery/end")
    def end(request: Request, response: Response, body: Reset, current=Depends(session)):
        with active(request,current) as key:
            if not body.confirm:
                raise WorkspaceError("请先确认结束本次演示。")
            store.snapshot(body.revision)
            forget(key)
            response.delete_cookie(COOKIE,path="/api/studio",httponly=True,samesite="strict")
            return dict(ended=True)

    @router.post("/preview")
    def preview(body: Payment, current=Depends(session)):
        _, data = store.snapshot(body.revision)
        return book.exercise(data,body.model_dump())

    @router.post("/save")
    def save(request: Request, body: Payment, current=Depends(session)):
        with active(request,current):
            if current not in ("admin","operator"):
                raise WorkspaceError("当前演示岗位仅可试算，不能新增。",403)
            return store.save(body.model_dump())

    @router.post("/reset")
    def reset(request: Request, body: Reset, current=Depends(session)):
        with active(request,current):
            if current!="admin":
                raise WorkspaceError("只有演示管理员可以恢复样本。",403)
            result=store.save(body.model_dump())
            sandboxes.clear()
            conversations.clear()
            return result

    @router.get("/rows")
    def rows(kind:str,revision:int,dept:str="",category:str="",month:str="",query:str="",page:int=1,
             current=Depends(session)):
        _, data = store.snapshot(revision)
        if (kind not in data or kind=="available" or not 1<=page<=500 or len(query)>60
                or category and (kind!="risks" or category not in ("excess","large","split"))
                or month and (kind!="flows" or month not in {f"{i:02}" for i in range(1,13)})):
            raise WorkspaceError("无效的记录类型或筛选条件。")
        pool = book.scoped(data,dept)[kind]
        found = [r for r in pool if (not category or r.category==category)
                 and (not month or r.day[5:7]==month)
                 and query.strip().casefold() in " ".join((r.ref,r.party,r.status,*r.links)).casefold()]
        start = (page-1)*25
        total = sum((r.amount for r in found),book.ZERO)
        return dict(count=len(found), page=page, rows=[r.public() for r in found[start:start+25]],
                    total=str(len(found)) if kind=="risks" else book.money(total))

    @router.get("/row/{ref}")
    def detail(ref:str, revision:int,current=Depends(session)):
        _, data = store.snapshot(revision)
        for k in book.SOURCES:
            for row in data[k]:
                if row.ref==ref:
                    return row.public()
        raise WorkspaceError("演示单据不存在。",404)

    app.include_router(router)
    return app
