"""上传会话：抽取结果暂存在内存里，等人确认后再落成单据。

为什么要有会话：抽取是"候选值"，确认是人的动作，两者之间必须有个地方搁着。
内存存储的取舍：demo 够用、重启即丢；生产要换 Redis/数据库（写进局限）。
"""

from __future__ import annotations

import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from .types import DocType, Extraction


class SessionNotFound(KeyError):
    """会话不存在或已过期。"""


@dataclass
class DraftSession:
    sid: str
    doc_type: DocType
    filename: str
    source_hash: str
    extraction: Extraction
    source_preview: str = ""
    created_at: float = field(default_factory=time.time)
    confirmed: dict[str, str] | None = None
    built: dict[str, Any] | None = None


class SessionStore:
    def __init__(self, *, ttl_seconds: int = 1800, max_items: int = 50) -> None:
        self._items: dict[str, DraftSession] = {}
        self._lock = threading.Lock()
        self.ttl = ttl_seconds
        self.max_items = max_items

    def create(self, *, doc_type: DocType, filename: str, source_hash: str, extraction: Extraction,
               source_preview: str = "") -> DraftSession:
        sid = secrets.token_urlsafe(12)
        session = DraftSession(
            sid=sid,
            doc_type=doc_type,
            filename=filename,
            source_hash=source_hash,
            extraction=extraction,
            source_preview=source_preview[:4000],
        )
        with self._lock:
            self._gc()
            if len(self._items) >= self.max_items:
                oldest = min(self._items, key=lambda k: self._items[k].created_at)
                del self._items[oldest]
            self._items[sid] = session
        return session

    def get(self, sid: str) -> DraftSession:
        with self._lock:
            self._gc()
            session = self._items.get(sid)
        if session is None:
            raise SessionNotFound(sid)
        return session

    def confirm(self, sid: str, values: dict[str, str]) -> DraftSession:
        session = self.get(sid)
        session.confirmed = dict(values)
        return session

    def attach(self, sid: str, payload: dict[str, Any]) -> DraftSession:
        session = self.get(sid)
        session.built = payload
        return session

    def _gc(self) -> None:
        now = time.time()
        expired = [k for k, v in self._items.items() if now - v.created_at > self.ttl]
        for key in expired:
            del self._items[key]

    def __len__(self) -> int:
        return len(self._items)


STORE = SessionStore()


__all__ = ["DraftSession", "STORE", "SessionNotFound", "SessionStore"]
