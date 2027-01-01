"""企业成员、岗位授权与工作区审计。企业键始终是原工作区 owner。"""
from __future__ import annotations

import secrets
import time
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, StrictBool

from .http_models import Login
from .workspace import COOKIE_TTL, Workspace, WorkspaceError, _digest, _verifier

DDL = (
    """CREATE TABLE IF NOT EXISTS sg_members (
        actor TEXT PRIMARY KEY REFERENCES sg_accounts(id), owner TEXT NOT NULL REFERENCES sg_accounts(id),
        role TEXT NOT NULL, version INTEGER NOT NULL, active INTEGER NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS sg_team_owner ON sg_members(owner)",
    """CREATE TABLE IF NOT EXISTS sg_team_invites (
        digest TEXT PRIMARY KEY, owner TEXT NOT NULL, issuer TEXT NOT NULL, issuer_version INTEGER NOT NULL,
        login TEXT NOT NULL, role TEXT NOT NULL, expires BIGINT NOT NULL, UNIQUE(owner, login))""",
    """CREATE TABLE IF NOT EXISTS sg_team_audit (
        id TEXT PRIMARY KEY, owner TEXT NOT NULL, actor TEXT NOT NULL, role TEXT NOT NULL,
        member_version INTEGER NOT NULL, operation TEXT NOT NULL, object_ref TEXT NOT NULL,
        object_version INTEGER, created BIGINT NOT NULL, status INTEGER NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS sg_team_recent ON sg_team_audit(owner,created DESC)",
)


def migrate(q):
    # 不改写业务数据。已有成员（含停用、退出成员）不得再次获得个人工作区。
    q("INSERT INTO sg_members(actor,owner,role,version,active) "
      "SELECT id,id,'solo',1,1 FROM sg_accounts WHERE NOT EXISTS "
      "(SELECT 1 FROM sg_members m WHERE m.actor=sg_accounts.id) ON CONFLICT(actor) DO NOTHING")


Role = Literal["admin", "operator", "approver", "cashier", "auditor"]


class Invitation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    login: str = Field(min_length=3, max_length=80)
    role: Role


class Join(Login, extra="forbid"):
    invite: SecretStr = Field(min_length=32, max_length=128)


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid")
    actor: str = Field(pattern="^[a-f0-9]{32}$")
    version: int = Field(ge=1, strict=True)
    role: Role
    active: StrictBool = True


# solo 是兼容的独立工作区。首次发邀请时永久切换为协作模式。
PERMISSIONS = {
    "admin": {"read", "manage", "audit", "export", "read_statements"},
    "operator": {"read", "submit", "archive_qa"},
    "approver": {"read", "approve", "read_statements", "archive_qa"},
    "cashier": {"read", "register"},
    "auditor": {"read", "audit", "export", "read_statements"},
}
PERMISSIONS["solo"] = set().union(*PERMISSIONS.values())
POST_ACCESS = {
    "review_procurement_lines": "read", "review_monthly_plan": "read",
    "post_qa_workpaper": "archive_qa",
    "post_gl_statements_archive": "read_statements",
    "intake_preview": "submit", "intake_stage": "submit",
    "preview_scope": "manage", "activate_scope": "manage",
    "expense_batch": "approve", "expense_assistant": "read",
    "record_invoice": "submit", "submit_expense": "submit", "withdraw_expense": "submit",
    "decide_expense": "approve", "register_expense": "register",
    "supplier_dispute": "submit", "supplier_follow": "approve",
    "invite_member": "manage", "change_member": "manage", "leave_team": "read",
    "approval_policy": "manage", "post_policy_doc": "manage",
    "post_gl_ledger": "manage", "post_gl_ledger_toggle": "manage",
    "post_gl_account": "manage", "post_gl_period": "manage", "post_gl_grant": "manage",
    "post_gl_mapping_rules": "manage",
    "post_ops_recover_jobs": "manage",
    "submit_payment": "submit", "withdraw_payment": "submit",
    "decide_payment": "approve", "preview_open_items": "submit", "preview_bank_entries": "register",
    **dict.fromkeys(("ask_financial_assistant", "post_executive_qa", "post_scheduling_simulate",
                     "post_treasury_plan_compare", "post_ingest_split_pages",
                     "post_analytics_price_clues", "preview_ledger",
                     "post_gl_period_status", "post_gl_opening_preview",
                     "post_gl_opening_submit", "post_gl_opening_confirm",
                     "post_gl_voucher_draft", "post_gl_voucher_review",
                     "post_gl_voucher_post", "post_gl_voucher_reverse",
                     "post_gl_mapping_generate", "post_gl_mapping_source_revision",
                     "post_gl_period_precheck", "post_gl_period_submit",
                     "post_gl_period_lock", "post_gl_period_reopen",
                     "post_weekly_forecast_backtest",
                     "post_treasury_plan_benchmark",
                     "post_treasury_plan_verify",
                     "post_verifiable_qa",
                     "post_policy_evaluate_candidate",
                     "post_exchange_preflight"), "read"),
    **dict.fromkeys(("propose_payee", "extract_obligations", "reserve_budget", "import_open_items",
                     "post_budget_revision",
                     "post_collab_recheck",
                     "post_receivables_promise", "post_receivables_dispute", "post_receivables_draft",
                     "post_receivables_source",
                     "post_policy_candidate", "post_executive_briefing", "post_alerts_scan",
                     "post_alerts_action", "post_collab_run", "post_collab_late_result",
                     "sample", "extract", "enqueue", "job_retry",
                     "confirm", "bundle", "audit"), "submit"),
    **dict.fromkeys(("decide_payee", "confirm_obligations", "allocate_budget",
                     "post_budget_revision_decide",
                     "post_policy_signoff", "post_policy_rollback", "post_treasury_plan_confirm",
                     "post_collab_takeover", "reattribute_budget",
                     "post_close_discrepancy_action", "post_close_formal"), "approve"),
    **dict.fromkeys(("commit_budget", "release_budget", "actualize_budget", "refund_budget",
                     "import_bank_entries",
                     "decide_reconciliation_candidate", "post_reconciliation_allocation",
                     "post_reconciliation_reversal", "post_opening_balance",
                     "post_cashflow_event", "save_ledger", "reserve_ledger",
                     "post_treasury_account", "post_internal_transfer",
                     "post_reverse_internal_transfer", "post_fx_rate", "post_fx_convert",
                     "post_fx_exposure", "post_fx_exposure_settle", "post_weekly_forecast",
                     "post_close_workpaper", "post_close_prepare",
                     "post_payment_settlement", "post_payment_settlement_reverse",
                     "post_exchange_import"), "register"),
}
GET_ACCESS = {
    "intake_page": "read", "retention_preview": "manage", "scope_info": "read", "expense_detail": "read", "expense_summary": "read", "expense_export": "export",
    "payable_statement": "read", "invoice_register": "read", "expense_queue": "read", "supplier_profile": "read",
    "get_payment_settlements": "read", "get_receivables_statement": "read", "get_budget_tiers": "read",
    "get_rolling_budgets": "read", "get_fx_exposures": "read", "get_weekly_forecasts": "read",
    "get_assistant_tools": "read", "get_qa_workpapers": "read", "get_policy_historical_explanation": "read",
    "get_ops_runtime": "audit", "get_exchange_schema": "read", "get_exchange_export": "export",
    "get_treasury_accounts": "read", "get_treasury_balances": "read",
    "get_internal_transfers": "read", "get_treasury_forecast": "read",
    "get_fx_rates": "read", "get_fx_summary": "read", "get_fx_conversions": "read",
    "get_cockpit_overview": "read", "get_close_workpapers": "read",
    "compare_close_workpapers": "read", "export_close_workpaper": "export",
    "get_close_cross_check": "read",
    "get_gl_ledgers": "read", "get_gl_trial_balance": "read",
    "get_gl_vouchers": "read", "get_gl_ledger_replay": "read",
    "get_gl_mappings": "read", "get_gl_reconcile": "read",
    "get_gl_period_close": "read", "get_gl_statements": "read_statements",
    "get_policy_docs": "read", "search_policy_docs": "read",
    "get_executive_briefings": "read", "get_alerts": "read",
    "get_treasury_plan_confirmations": "read", "get_collab_reviews": "read",
    "team_members": "audit", "team_audit": "audit", "export_history": "export", "approval_queue": "read",
    **dict.fromkeys(("workspace", "check_history", "get_payees", "get_obligations", "get_budgets",
                     "get_calendar", "get_open_items", "get_bank_entries", "get_reconciliation_candidates",
                     "get_reconciliation_allocations", "get_receivables_aging", "get_cashflow_events",
                     "get_cashflow_forecast", "get_metrics_catalog", "query_financial_metric",
                     "get_policy_candidates", "get_month_end_close", "get_budgets_variance", "get_ledger",
                     "report", "job_list", "job_result", "session"), "read"),
}


def attributed(space, body):
    """内部经办身份由登录会话确定。独立工作区保留原手工登记口径。"""
    if not space.actor or space.role == "solo":
        return body
    fields = {"reviewer", "operator", "author"} & type(body).model_fields.keys()
    return body.model_copy(update={key: space.actor for key in fields})


def allowed(role, operation, method):
    need = {"GET": GET_ACCESS, "POST": POST_ACCESS}.get(method, {}).get(operation)
    return need in PERMISSIONS.get(role, ())


def migrate_audit(q, postgres):
    if postgres:
        q("ALTER TABLE sg_team_audit ADD COLUMN IF NOT EXISTS reason TEXT NOT NULL DEFAULT ''")
        q("ALTER TABLE sg_team_audit ADD COLUMN IF NOT EXISTS scope_version INTEGER NOT NULL DEFAULT 0")
    else:
        columns = {row[1] for row in q("PRAGMA table_info(sg_team_audit)").fetchall()}
        if "reason" not in columns:
            q("ALTER TABLE sg_team_audit ADD COLUMN reason TEXT NOT NULL DEFAULT ''")
        if "scope_version" not in columns:
            q("ALTER TABLE sg_team_audit ADD COLUMN scope_version INTEGER NOT NULL DEFAULT 0")


def log(q, space, operation, status, ref="", version=None, *, request_id=None, reason=""):
    # 仅记录内部标识、对象摘要与版本，绝不写入请求体、登录名或凭据。
    q("INSERT INTO sg_team_audit(id,owner,actor,role,member_version,operation,object_ref,"
      "object_version,created,status,reason,scope_version) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
      (request_id or secrets.token_hex(16), space.owner, space.actor or space.owner, space.role, space.member_version,
       operation, ref, version, time.time_ns() // 1000, status, reason, getattr(space.access,"version",0)))


def recent(space):
    with space.db.transaction() as q:
        rows = q("SELECT owner,actor,role,member_version,operation,object_ref,object_version,created,status,id,reason,scope_version "
                 "FROM sg_team_audit WHERE owner=? ORDER BY created DESC LIMIT 100", (space.owner,)).fetchall()
    names = ("owner", "actor", "role", "member_version", "operation", "object_ref", "object_version",
             "created", "status", "request_id", "reason", "scope_version")
    return {"events": [dict(zip(names, row)) for row in rows]}


def members(space):
    with space.db.transaction() as q:
        rows = q("SELECT m.actor,a.login,m.role,m.version,m.active FROM sg_members m "
                 "JOIN sg_accounts a ON m.actor=a.id WHERE m.owner=? ORDER BY a.login", (space.owner,)).fetchall()
    return {"members": [dict(actor=a, login=l, role=r, version=v, active=bool(on)) for a, l, r, v, on in rows]}


def _lock(q, db, owner):
    if db.url:
        q("SELECT id FROM sg_accounts WHERE id=? FOR UPDATE", (owner,)).fetchone()


def current(q, space, *, lock=False):
    row = q("SELECT role,version FROM sg_members WHERE actor=? AND owner=? AND active=1" +
            (" FOR SHARE" if lock and space.db.url else ""), (space.actor, space.owner)).fetchone()
    if not row or row != (space.role, space.member_version):
        raise WorkspaceError("岗位已变更，请刷新工作区", 403)


def invite(space, body):
    login = body.login.strip().casefold()
    if not 3 <= len(login) <= 80 or not login.isprintable():
        raise WorkspaceError("请填写有效的成员账号")
    code = secrets.token_urlsafe(32)
    expires = int(time.time()) + 1800
    with space.db.transaction() as q:
        _lock(q, space.db, space.owner)
        current(q, space)
        from . import scopes
        scopes.current(q, space, "invite_member")
        if space.role not in ("admin", "solo"):
            raise WorkspaceError("仅管理员可邀请成员", 403)
        if q("SELECT 1 FROM sg_accounts WHERE login=?", (login,)).fetchone():
            raise WorkspaceError("请使用未注册的新账号", 409)
        version = space.member_version
        if space.role == "solo":
            q("UPDATE sg_members SET role='admin',version=version+1 WHERE actor=?", (space.actor,))
            version += 1
        q("DELETE FROM sg_team_invites WHERE expires<=? OR (owner=? AND login=?)",
          (int(time.time()), space.owner, login))
        q("INSERT INTO sg_team_invites(digest,owner,issuer,issuer_version,login,role,expires) "
          "VALUES (?,?,?,?,?,?,?)", (_digest(code), space.owner, space.actor, version, login, body.role, expires))
    return {"invite": code, "expires": expires, "role": body.role}


def join(db, body):
    if not db.url:
        raise WorkspaceError("当前实例未启用企业账户", 403)
    login, digest = body.login.strip().casefold(), _digest(body.invite.get_secret_value())
    invalid = WorkspaceError("邀请无效、已使用或已到期", 403)
    with db.transaction() as q:
        row = q("SELECT owner FROM sg_team_invites WHERE digest=? AND login=? AND expires>?",
                (digest, login, int(time.time()))).fetchone()
    if not row:
        raise invalid
    owner = row[0]
    actor, salt, token = secrets.token_hex(16), secrets.token_hex(16), secrets.token_urlsafe(32)
    verifier = _verifier(body.password.get_secret_value(), salt)
    with db.transaction() as q:
        _lock(q, db, owner)
        now = int(time.time())
        authorized = q("SELECT i.role,a.company,i.issuer,i.issuer_version FROM sg_team_invites i JOIN sg_members m ON "
                       "m.actor=i.issuer AND i.issuer_version=m.version AND m.owner=i.owner "
                       "JOIN sg_accounts a ON a.id=i.owner WHERE i.owner=? AND i.digest=? AND i.login=? "
                       "AND i.expires>? AND m.active=1 AND m.role='admin'", (owner, digest, login, now)).fetchone()
        if not authorized:
            raise invalid
        role, company, issuer, issuer_version = authorized
        from . import scopes
        if not scopes.access(scopes.policy(q, owner), issuer, issuer_version).can_delegate:
            raise invalid
        if not q("INSERT INTO sg_accounts(id,login,company,salt,verifier) VALUES (?,?,?,?,?) "
                 "ON CONFLICT(login) DO NOTHING", (actor, login, company, salt, verifier)).rowcount:
            raise WorkspaceError("账号已被使用", 409)
        q("DELETE FROM sg_team_invites WHERE digest=?", (digest,))
        q("INSERT INTO sg_members(actor,owner,role,version,active) VALUES (?,?,?,1,1)", (actor, owner, role))
        q("INSERT INTO sg_logins(digest,account,expires) VALUES (?,?,?)", (_digest(token), actor, now + COOKIE_TTL))
        log(q, Workspace(db, owner, company, actor=actor, role=role), "join_team", 200, actor, 1)
    return token


def change(space, body=None):
    leaving = body is None
    with space.db.transaction() as q:
        _lock(q, space.db, space.owner)
        current(q, space)
        from . import scopes
        policy, _ = scopes.current(q, space, "leave_team" if leaving else "change_member")
        if leaving:
            if space.role == "solo":
                raise WorkspaceError("独立工作区请使用退出登录", 409)
            actor, role, version, active = space.actor, space.role, space.member_version, False
        else:
            if space.role not in ("admin", "solo") or space.actor == body.actor:
                raise WorkspaceError("仅管理员可变更其他成员", 403)
            actor, role, version, active = body.actor, body.role, body.version, body.active
        row = q("SELECT version,role,active FROM sg_members WHERE owner=? AND actor=?",
                (space.owner, actor)).fetchone()
        if not row:
            raise WorkspaceError("未找到成员", 404)
        if row[0] != version:
            raise WorkspaceError("成员版本已更新，请刷新", 409)
        if row[1] == "admin" and row[2] and (not active or role != "admin"):
            if not q("SELECT 1 FROM sg_members WHERE owner=? AND actor<>? AND active=1 AND role='admin'",
                     (space.owner, actor)).fetchone():
                raise WorkspaceError("请保留至少一位有效管理员", 409)
        if policy and row[1] == "admin" and row[2]:
            admins = q("SELECT actor,version FROM sg_members WHERE owner=? AND actor<>? AND active=1 AND role='admin'",
                       (space.owner,actor)).fetchall()
            if not any(scopes.access(policy, a, v).can_delegate for a, v in admins):
                raise WorkspaceError("请保留具有长期全企业权限的管理员",409)
        q("UPDATE sg_members SET role=?,active=?,version=version+1 WHERE owner=? AND actor=?",
          (role, int(active), space.owner, actor))
        q("DELETE FROM sg_team_invites WHERE issuer=?", (actor,))
        if not active:
            q("DELETE FROM sg_logins WHERE account=?", (actor,))
        log(q, space, "member_" + role + ("_enabled" if active else "_disabled"), 200, actor, version+1)
    return {"ok": True, "version": version+1}
