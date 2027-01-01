"""统一企业 API 入口。按会话识别操作者，路由授权优先于业务执行。"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
import json
import secrets

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute

from ..contracts.money import CurrencyScopeError
from ..ingest.loader import IngestError
from . import team, scopes
from .workspace import _digest


class CheckedDatabase:
    """在业务事务内复核当前成员版本，防止撤权与旧请求交错。"""

    def __init__(self, space, write, operation=None):
        self.operation = operation
        self.space = space
        self.write = write

    def __getattr__(self, name):
        return getattr(self.space.db, name)

    @contextmanager
    def transaction(self):
        with self.space.db.transaction() as q:
            if self.write:
                team._lock(q, self.space.db, self.space.owner)
            elif self.space.db.url:
                # Serialize policy activation with reads before taking the membership lock.
                q("SELECT id FROM sg_accounts WHERE id=? FOR SHARE", (self.space.owner,)).fetchone()
            team.current(q, self.space, lock=True)
            scopes.current(q, self.space, self.operation)
            yield q


def _record(space, name, status, ref, version, request_id, reason):
    with space.db.transaction() as q:
        team.log(q, space, name, status, ref, version, request_id=request_id, reason=reason)


class EnterpriseRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def audited(request: Request):
            request.state.trace_id = secrets.token_hex(16)
            status, result = 500, {}
            try:
                response = await handler(request)
                status = response.status_code
                if (getattr(request.state, "audit_space", None) and request.method == "POST"
                        and response.media_type == "application/json"):
                    data = json.loads(response.body)
                    if isinstance(data, dict):
                        result = data
                return response
            except (RequestValidationError, IngestError, CurrencyScopeError):
                status = 400
                raise
            except KeyError:
                status = 404
                raise
            except Exception as exc:
                status = getattr(exc, "status", getattr(exc, "status_code", 500))
                raise
            finally:
                space = getattr(request.state, "audit_space", None)
                if space:
                    data = {}
                    if self.body_field and request.headers.get("content-type", "").startswith("application/json"):
                        raw = await request.body()
                        if raw:
                            try:
                                parsed = await request.json()
                            except (ValueError, UnicodeError):
                                parsed = None
                            if isinstance(parsed, dict):
                                data = parsed
                    # 按允许清单选对象键，只记摘要。登录、注册和加入不经该依赖。
                    keys = ("actor", "report_id", "session_id", "key", "contract_no", "request_no",
                            "invoice_no", "claim_no", "case_id", "account_label", "transfer_id", "period",
                            "budget_id", "proposal_id", "supplier", "allocation_id", "as_of", "metric_id",
                            "batch_key", "group_id", "alert_id", "idempotency_key", "doc_id", "doc_version", "plan_id", "review_id", "case_ref", "reference")
                    values = {k: src[k] for src in (data, request.query_params, request.path_params, result)
                              for k in keys if k in src and isinstance(src[k], str)}
                    ref = _digest(json.dumps(values, sort_keys=True)) if values else self.name
                    version = next((src[k] for src in (result, data) for k in ("version", "revision")
                                    if type(src.get(k)) is int and 0 <= src[k] <= 2**31-1), None)
                    requested = request.query_params.get("version","")
                    if version is None and requested.isascii() and requested.isdigit() and len(requested) <= 9:
                        version = int(requested)
                    reason = getattr(request.state, "denial", "") or {
                        400:"invalid_input", 401:"session_expired", 403:"access_denied", 404:"not_visible",
                        409:"state_conflict", 429:"quota", 500:"internal_error",
                    }.get(status, "allowed" if 200 <= status < 300 else "rejected")
                    await asyncio.to_thread(_record, space, self.name, status, ref, version,
                                            request.state.trace_id, reason)
        return audited
