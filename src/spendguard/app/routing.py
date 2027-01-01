"""企业路由共享同一会话、岗位、数据范围和事务检查。"""
from __future__ import annotations

import secrets
from dataclasses import replace
from typing import Annotated

from fastapi import Depends, Request

from . import scopes, team
from .team_access import CheckedDatabase
from .workspace import Workspace, WorkspaceError

COOKIE = "sg_workspace"


def _guest(request: Request) -> str:
    token = "g." + secrets.token_urlsafe(32)
    request.state.new_token = token
    return token


def _workspace(request: Request) -> Workspace:
    token = request.cookies.get(COOKIE) or _guest(request)
    space = request.app.state.database.resolve(token)
    if not space.company and not token.startswith("g."):
        request.state.new_token = ""
        raise WorkspaceError("登录已过期，请刷新页面重新登录", 401)
    name = request.scope["route"].name
    if space.company:
        request.state.audit_space = space
        context = request.headers.get("X-SG-Context")
        link_context = request.query_params.get("context") if name == "expense_export" else None
        if any(v is not None and v != scopes.context_id(space) for v in (context,link_context)):
            request.state.denial = "context_changed"
            raise WorkspaceError("工作区授权已变更，请刷新",403)
        if not team.allowed(space.role, name, request.method):
            request.state.denial = "role_denied"
            raise WorkspaceError("当前岗位无此操作权限", 403)
        if space.access and not space.access.enterprise and name not in scopes.PARTITIONED:
            request.state.denial = "scope_denied"
            raise WorkspaceError("该操作涉及企业整体数据", 403)
        if space.actor and name not in {"invite_member", "change_member", "leave_team"}:
            space = replace(space, db=CheckedDatabase(space, request.method == "POST", name))
    elif name in {"review_procurement_lines", "review_monthly_plan", "get_exchange_schema", "intake_preview", "intake_stage", "intake_page", "retention_preview", "scope_info", "preview_scope", "activate_scope", "expense_detail", "expense_summary",
                  "expense_export", "expense_assistant", "expense_batch", "team_members", "team_audit", "change_member", "invite_member", "leave_team",
                  "check_history", "export_history", "approval_queue", "approval_policy",
                  "submit_payment", "decide_payment", "withdraw_payment"}:
        raise WorkspaceError("请先登录企业账户", 403)
    return space


Space = Annotated[Workspace, Depends(_workspace)]
