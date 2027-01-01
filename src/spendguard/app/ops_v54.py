"""SG-79：运行监测、脱敏诊断日志（与不可变业务审计分离）、超时任务恢复与留存管理服务。

硬约束：
1. 只生成本地运行记录，不接入任何外部监控/告警/消息平台。
2. 诊断日志（DiagnosticLogSink）与不可变业务审计表（sg_team_audit）严格分离；所有诊断输出经 sensitive 过滤，严禁出现隐私原文、口令、Cookie 或完整银行账号。
3. 恢复操作严格限定在当前企业 owner 范围内，回收租约超期运行任务、清理过期草稿/任务/会话/邀请，记录实际恢复耗时与可恢复时点。
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from copy import deepcopy
import hmac
import secrets
import threading
import time
from typing import Any

from ..sensitive import private_fields
from . import jobs, scopes, team
from .workspace import DRAFT_TTL, WorkspaceError

DURABLE_BUSINESS_TABLES: tuple[str, ...] = (
    "sg_accounts",
    "sg_members",
    "sg_team_audit",
    "sg_usage",
    "sg_reports",
    "sg_ledgers",
    "sg_payees",
    "sg_obligations",
    "sg_budgets",
    "sg_open_items",
    "sg_bank_entries",
    "sg_recon_decisions",
    "sg_allocations",
    "sg_receivables",
    "sg_cashflow",
    "sg_policies",
    "sg_payment_rules",
    "sg_payment_events",
    "sg_payment_sources",
    "sg_invoice_faces",
    "sg_expense_events",
    "sg_supplier_cases",
    "sg_treasury_accounts",
    "sg_internal_transfers",
    "sg_fx_rates",
    "sg_fx_valuations",
    "sg_close_workpapers",
    "sg_policy_docs",
    "sg_exec_briefings",
    "sg_alert_todos",
    "sg_treasury_plans",
    "sg_collab_reviews",
    "sg_org_scopes",
    "sg_expense_scope",
    "sg_expense_batches",
    "sg_intake_batches",
    "sg_payment_settlements",
    "sg_close_discrepancies",
    "sg_gl_ledgers",
    "sg_gl_openings",
    "sg_gl_vouchers",
    "sg_gl_mappings",
    "sg_gl_period_locks",
    "sg_budget_revisions",
    "sg_fx_exposures",
    "sg_rolling_forecasts",
    "sg_qa_workpapers",
)
TRANSIENT_EPHEMERAL_TABLES: tuple[str, ...] = (
    "sg_drafts",
    "sg_ocr_jobs",
    "sg_logins",
    "sg_team_invites",
)


_DIAGNOSTIC_COUNTERS = frozenset({
    "traces", "anomalies", "jobs", "requeued_timeout_jobs", "failed_timeout_jobs",
    "deleted_expired_jobs", "deleted_expired_drafts", "purged_expired_logins",
    "purged_revoked_logins", "purged_expired_invites", "resurrected_sessions",
    "duplicate_charges_incurred",
})


def sanitize_diagnostic_value(value: Any) -> Any:
    """Only bounded counters and fixed labels can enter the diagnostic sink."""
    if not isinstance(value, dict) or private_fields(dict.fromkeys(value)):
        return {"redacted": True, "reason": "sensitive_field_detected"}
    safe = {key: value[key] for key in _DIAGNOSTIC_COUNTERS
            if type(value.get(key)) is int and 0 <= value[key] < 10**9}
    if "note" in value:
        safe["note"] = "[REDACTED_SENSITIVE]"
    if value.get("safe_note") == "ok":
        safe["safe_note"] = "ok"
    return safe


@dataclass
class DiagnosticLogSink:
    """本地运行诊断日志收集器（严格与 sg_team_audit 业务审计表分离，绝不写入隐私原文）。"""

    max_entries: int = 500
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _entries: list[tuple[bytes, dict[str, Any]]] = field(default_factory=list, init=False)
    _key: bytes = field(default_factory=lambda: secrets.token_bytes(32), init=False, repr=False)

    def _tag(self, identity: str) -> bytes:
        return hmac.digest(self._key, identity.encode(), "sha256")

    def emit(self, *, event: str, owner: str, actor: str, detail: dict[str, Any] | None = None) -> dict[str, Any]:
        tag = self._tag(owner)
        rec = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "channel": "local_diagnostic_only",
            "event": event if event in ("runtime_monitor_read", "ops_recovery_executed") else "other",
            "owner_prefix": tag.hex()[:8],
            "actor_prefix": self._tag(actor).hex()[:8],
            "detail": sanitize_diagnostic_value(detail or {}),
        }
        with self._lock:
            self._entries.append((tag, rec))
            if len(self._entries) > self.max_entries:
                del self._entries[:-self.max_entries]
        return deepcopy(rec)

    def snapshot(self, *, owner: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            tag = self._tag(owner) if owner is not None else None
            return [deepcopy(rec) for key, rec in self._entries if tag is None or key == tag]

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


LOCAL_DIAGNOSTICS = DiagnosticLogSink()


def _require_ops_role(space, allowed_roles: tuple[str, ...], label: str) -> None:
    if not space.company:
        raise WorkspaceError(f"{label}仅限已登录企业使用", 403)
    if space.role not in allowed_roles:
        raise WorkspaceError(f"当前岗位 {space.role} 无权访问{label}", 403)


def get_runtime_monitor(space) -> dict[str, Any]:
    """返回本企业脱敏请求追踪、OCR 队列状态、重试/超时策略、异常清单与分类留存策略。"""
    _require_ops_role(space, ("admin", "auditor", "solo"), "运行监测视图")
    now = int(time.time())
    with space.db.transaction() as q:
        if space.actor:
            team.current(q, space)
            scopes.current(q, space, "get_ops_runtime")
        # 1. 脱敏请求追踪（来自不可变业务审计表，仅含内部代号/对象摘要/状态码，绝无隐私原文）
        audit_rows = q(
            "SELECT id,operation,role,status,reason,object_version,created "
            "FROM sg_team_audit WHERE owner=? ORDER BY created DESC LIMIT 100",
            (space.owner,),
        ).fetchall()
        traces = [
            {
                "trace_id": r[0],
                "operation": r[1],
                "role": r[2],
                "status": r[3],
                "reason": r[4],
                "object_version": r[5],
                "created_us": r[6],
            }
            for r in audit_rows
        ]
        anomalies = [t for t in traces if int(t["status"]) >= 400]
        anomaly_counts = dict(Counter(f"{a['operation']}:{a['status']}" for a in anomalies))

        # 2. OCR 队列状态与超期/重试上限统计
        job_rows = q(
            "SELECT id,state,attempts,charged,lease,expires,payload IS NOT NULL "
            "FROM sg_ocr_jobs WHERE owner=?",
            (space.owner,),
        ).fetchall()
        by_state = Counter(r[1] for r in job_rows)
        stale_running = sum(1 for r in job_rows if r[1] == "running" and int(r[4]) <= now)
        expired_jobs = sum(1 for r in job_rows if int(r[5]) <= now)
        at_retry_limit = sum(1 for r in job_rows if int(r[2]) >= 2 and r[1] == "failed")
        expired_drafts = q(
            "SELECT COUNT(*) FROM sg_drafts WHERE owner=? AND expires<=?",
            (space.owner, now),
        ).fetchone()[0]
        active_logins = q(
            "SELECT COUNT(*) FROM sg_logins l JOIN sg_members m ON m.actor=l.account "
            "WHERE m.owner=? AND m.active=1 AND l.expires>?",
            (space.owner, now),
        ).fetchone()[0]

    LOCAL_DIAGNOSTICS.emit(
        event="runtime_monitor_read",
        owner=space.owner,
        actor=space.actor or space.owner,
        detail={"traces": len(traces), "anomalies": len(anomalies), "jobs": len(job_rows)},
    )
    return {
        "company": space.company,
        "observed_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "local_only": True,
        "diagnostic_log_separated_from_business_audit": True,
        "raw_pii_logged": False,
        "queue": {
            "total_jobs": len(job_rows),
            "by_state": dict(by_state),
            "stale_running_lease_expired": stale_running,
            "expired_pending_cleanup": expired_jobs,
            "failed_at_retry_limit": at_retry_limit,
            "retry_limit": 2,
            "lease_seconds": jobs.LEASE,
            "ttl_seconds": jobs.TTL,
        },
        "retention": {
            "draft_ttl_seconds": DRAFT_TTL,
            "ocr_ttl_seconds": jobs.TTL,
            "expired_drafts_pending": expired_drafts,
            "expired_jobs_pending": expired_jobs,
            "active_sessions": active_logins,
            "durable_business_table_count": len(DURABLE_BUSINESS_TABLES),
            "transient_ephemeral_table_count": len(TRANSIENT_EPHEMERAL_TABLES),
            "transient_tables": list(TRANSIENT_EPHEMERAL_TABLES),
        },
        "request_traces_recent": traces[:30],
        "anomalies_recent": anomalies[:30],
        "anomaly_summary": anomaly_counts,
        "local_diagnostics_count": len(LOCAL_DIAGNOSTICS.snapshot(owner=space.owner)),
    }


def _recovery_state(q, owner, now):
    # Compare identities and per-day/per-job counters, not net totals after expiry.
    sessions = {digest for digest, in q(
        "SELECT l.digest FROM sg_logins l JOIN sg_members m ON m.actor=l.account "
        "WHERE m.owner=? AND m.active=1 AND l.expires>?", (owner, now)).fetchall()}
    usage = dict(q("SELECT day,pages FROM sg_usage WHERE bucket=?", (owner,)).fetchall())
    charged = dict(q("SELECT id,charged FROM sg_ocr_jobs WHERE owner=?", (owner,)).fetchall())
    return sessions, usage, charged


def _increased(before, after):
    return sum(max(0, count - before.get(k, 0)) for k, count in after.items())


def recover_jobs_and_cleanup(space, *, now_override: int | None = None) -> dict[str, Any]:
    """回收超时租约任务（遵守 retry<=2 与防重复扣额）并清理过期草稿/会话/邀请，记录恢复用时与可恢复时点。"""
    _require_ops_role(space, ("admin", "solo"), "任务超时接管与过期清理")
    t0 = time.perf_counter()
    now = int(now_override if now_override is not None else time.time())
    recoverable_as_of = datetime.fromtimestamp(now, tz=timezone.utc).isoformat(timespec="seconds")

    with space.db.transaction() as q:
        if space.db.url:
            q("SELECT id FROM sg_accounts WHERE id=? FOR UPDATE", (space.owner,)).fetchone()
        if space.actor:
            team.current(q, space)
            scopes.current(q, space, "post_ops_recover_jobs")
        sessions, usage, charged = _recovery_state(q, space.owner, now)

        # 1. 删除本企业过期原件任务与过期草稿
        deleted_expired_jobs = q(
            "DELETE FROM sg_ocr_jobs WHERE owner=? AND expires<=?",
            (space.owner, now),
        ).rowcount
        deleted_expired_drafts = q(
            "DELETE FROM sg_drafts WHERE owner=? AND expires<=?",
            (space.owner, now),
        ).rowcount

        # 2. 回收本企业租约超时任务：未扣额且尝试次数 < 2 -> 回队列重试；否则标记失败并清空原件载荷（防重复扣额/超限）
        requeued_jobs = q(
            "UPDATE sg_ocr_jobs SET state='queued' "
            "WHERE owner=? AND state='running' AND lease<=? AND charged=0 AND attempts<2",
            (space.owner, now),
        ).rowcount
        failed_timeout_jobs = q(
            "UPDATE sg_ocr_jobs SET state='failed',message='任务超时中断，请核实后重试或手工录入',"
            "payload=CASE WHEN attempts>=2 THEN NULL ELSE payload END "
            "WHERE owner=? AND state='running' AND lease<=?",
            (space.owner, now),
        ).rowcount

        # 3. 清理本企业已过期或停用成员的登录会话与过期邀请（绝不复活会话）
        purged_logins = q(
            "DELETE FROM sg_logins WHERE expires<=? AND account IN "
            "(SELECT actor FROM sg_members WHERE owner=?)",
            (now, space.owner),
        ).rowcount
        purged_revoked_logins = q(
            "DELETE FROM sg_logins WHERE account IN "
            "(SELECT actor FROM sg_members WHERE owner=? AND active=0)",
            (space.owner,),
        ).rowcount
        purged_invites = q(
            "DELETE FROM sg_team_invites WHERE owner=? AND expires<=?",
            (space.owner, now),
        ).rowcount

        live, pages, billed = _recovery_state(q, space.owner, now)

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 3)
    summary = {
        "company": space.company,
        "recoverable_as_of_utc": recoverable_as_of,
        "recovery_elapsed_ms": elapsed_ms,
        "requeued_timeout_jobs": requeued_jobs,
        "failed_timeout_jobs": failed_timeout_jobs,
        "deleted_expired_jobs": deleted_expired_jobs,
        "deleted_expired_drafts": deleted_expired_drafts,
        "purged_expired_logins": purged_logins,
        "purged_revoked_logins": purged_revoked_logins,
        "purged_expired_invites": purged_invites,
        "resurrected_sessions": len(live - sessions),
        # One reservation can affect both tables. Report the larger observed increase in pages.
        "duplicate_charges_incurred": max(_increased(usage, pages), _increased(charged, billed)),
        "diagnostic_log_separated_from_business_audit": True,
    }
    LOCAL_DIAGNOSTICS.emit(
        event="ops_recovery_executed",
        owner=space.owner,
        actor=space.actor or space.owner,
        detail=summary,
    )
    return summary


__all__ = [
    "DURABLE_BUSINESS_TABLES",
    "DiagnosticLogSink",
    "LOCAL_DIAGNOSTICS",
    "TRANSIENT_EPHEMERAL_TABLES",
    "get_runtime_monitor",
    "recover_jobs_and_cleanup",
    "sanitize_diagnostic_value",
]
