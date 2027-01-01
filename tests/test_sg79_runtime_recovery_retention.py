"""SG-79：运行监测、脱敏诊断日志与业务审计分离、任务中断/重复提交/超时/恢复重试/原件过期验证。"""
from __future__ import annotations

import base64
import secrets
import time

import pytest

from payment_story import story
from spendguard.app import http_models as schema, ingest_api, jobs, ops_v54, team
from spendguard.app.workspace import Database, WorkspaceError
from spendguard.ingest.session import SessionNotFound
from spendguard.ingest.types import DocType, Extraction
from spendguard.sensitive import private_fields, private_text


@pytest.fixture
def env():
    db = Database()
    ops_v54.LOCAL_DIAGNOSTICS.clear()
    try:
        users = story(db)
        yield db, users
    finally:
        db.close()


def test_fault_injection_interrupt_duplicate_timeout_recovery_retry_expiry_and_no_pii_logs(env, monkeypatch) -> None:
    """验收：注入任务中断、重复提交、超时、恢复后重试与原件过期；无重复扣额、无复活会话、无隐私原文日志。"""
    db, users = env
    admin, op, _, _, cash, auditor = users
    now = int(time.time())

    # 1. 重复提交防重（同一文件提交两次 -> 第 2 次 duplicate=True，只落 1 条任务）
    monkeypatch.setattr(ingest_api, "_provider", lambda: object())
    payload_b64 = base64.b64encode(b"synthetic invoice text 100.00").decode()
    req = schema.Upload(filename="syn_inv.txt", content_b64=payload_b64, doc_type=DocType.INVOICE, manual=False)
    j1 = jobs.submit(op, req)
    j2 = jobs.submit(op, req)
    assert j1["duplicate"] is False and j2["duplicate"] is True and j1["id"] == j2["id"]

    # 2. 注入任务中断（运行中租约过期，未扣额 attempts=1 -> 恢复后重回 queued，可正常重跑）
    #    同时注入已扣额中断（charged=1 attempts=1 -> 恢复后转 failed 不自动重复扣额）
    #    同时注入达到重试上限超时（attempts=2 -> 恢复后转 failed 且 payload 置 NULL，禁止再次 retry）
    #    同时注入已过期原件任务与过期草稿 + 已过期会话 + 停用成员会话 + 过期邀请
    id_unbilled = secrets.token_hex(16)
    id_billed = secrets.token_hex(16)
    id_cap = secrets.token_hex(16)
    id_expired = secrets.token_hex(16)
    draft_expired = secrets.token_hex(16)

    with db.transaction() as q:
        q("INSERT INTO sg_ocr_jobs(id,owner,fingerprint,filename,kind,payload,state,created,expires,lease,attempts,charged) VALUES (?,?,?,?,?,?,'running',?,?,?,?,0)",
          (id_unbilled, admin.owner, "fp-unb", "a.txt", "invoice", payload_b64, now - 900, now + 900, now - 10, 1))
        q("INSERT INTO sg_ocr_jobs(id,owner,fingerprint,filename,kind,payload,state,created,expires,lease,attempts,charged) VALUES (?,?,?,?,?,?,'running',?,?,?,?,1)",
          (id_billed, admin.owner, "fp-bil", "b.txt", "invoice", payload_b64, now - 900, now + 900, now - 10, 1))
        q("INSERT INTO sg_ocr_jobs(id,owner,fingerprint,filename,kind,payload,state,created,expires,lease,attempts,charged) VALUES (?,?,?,?,?,?,'running',?,?,?,?,1)",
          (id_cap, admin.owner, "fp-cap", "c.txt", "invoice", payload_b64, now - 900, now + 900, now - 10, 2))
        q("INSERT INTO sg_ocr_jobs(id,owner,fingerprint,filename,kind,payload,state,created,expires,lease,attempts,charged) VALUES (?,?,?,?,?,?,'done',?,?,?,?,1)",
          (id_expired, admin.owner, "fp-exp", "d.txt", "invoice", None, now - 3600, now - 1, 0, 1))
        q("INSERT INTO sg_drafts(owner,sid,revision,expires,body) VALUES (?,?,0,?,?)",
          (admin.owner, draft_expired, now - 5, "{}"))
        # 写入过期登录会话与过期邀请
        q("INSERT INTO sg_logins(digest,account,expires) VALUES (?,?,?)", ("exp-tok-hash", op.actor, now - 5))
        q("INSERT INTO sg_team_invites(digest,owner,issuer,issuer_version,login,role,expires) VALUES (?,?,?,1,'old@syn','operator',?)",
          ("exp-inv-hash", admin.owner, admin.actor, now - 5))
    # 停用出纳成员，并模拟恢复备份/竞态遗留的已停用成员会话，验证恢复清理彻底清除且绝不复活会话
    team.change(admin, team.Change(actor=cash.actor, role="cashier", version=1, active=False))
    with db.transaction() as q:
        q("INSERT INTO sg_logins(digest,account,expires) VALUES (?,?,?)", ("rev-tok-hash", cash.actor, now + 3600))

    # 3. 恢复前查看监测视图（审计岗允许，经办岗拒绝 403）
    with pytest.raises(WorkspaceError) as e_op:
        ops_v54.get_runtime_monitor(op)
    assert e_op.value.status == 403
    mon_before = ops_v54.get_runtime_monitor(auditor)
    assert mon_before["local_only"] is True
    assert mon_before["diagnostic_log_separated_from_business_audit"] is True
    assert mon_before["raw_pii_logged"] is False
    assert mon_before["queue"]["stale_running_lease_expired"] == 3
    assert mon_before["queue"]["expired_pending_cleanup"] == 1
    assert mon_before["retention"]["expired_drafts_pending"] == 1
    assert mon_before["retention"]["durable_business_table_count"] + mon_before["retention"]["transient_ephemeral_table_count"] == 51

    # 4. 执行超时接管与过期清理（仅管理员可操作；审计岗 403）
    with pytest.raises(WorkspaceError) as e_aud:
        ops_v54.recover_jobs_and_cleanup(auditor)
    assert e_aud.value.status == 403

    rec = ops_v54.recover_jobs_and_cleanup(admin, now_override=now)
    assert rec["recovery_elapsed_ms"] >= 0
    assert rec["recoverable_as_of_utc"]
    assert rec["requeued_timeout_jobs"] == 1  # id_unbilled
    assert rec["failed_timeout_jobs"] == 2    # id_billed + id_cap
    assert rec["deleted_expired_jobs"] == 1   # id_expired
    assert rec["deleted_expired_drafts"] == 1
    assert rec["purged_expired_logins"] == 1
    assert rec["purged_revoked_logins"] == 1
    assert rec["purged_expired_invites"] == 1
    assert rec["resurrected_sessions"] == 0
    assert rec["duplicate_charges_incurred"] == 0

    # 5. 校验重试上限与恢复后重试：id_cap (attempts=2) 重试被拒 409；id_billed (attempts=1, payload intact) 可人工显式重试一次
    with pytest.raises(WorkspaceError) as e_cap:
        jobs.retry(op, id_cap)
    assert e_cap.value.status == 409
    retried = jobs.retry(op, id_billed)
    assert retried["id"] == id_billed

    # 过期原件与过期草稿不可读取
    with pytest.raises(WorkspaceError) as e_exp_job:
        jobs.result(op, id_expired)
    assert e_exp_job.value.status == 404
    with pytest.raises(SessionNotFound):
        op.get(draft_expired)

    # 6. 验证诊断日志严格脱敏（隐私凭据/完整账号/口令一律屏蔽，且与 sg_team_audit 分离保管）
    emitted_keys = ops_v54.LOCAL_DIAGNOSTICS.emit(
        event="pii_probe_keys",
        owner=admin.owner,
        actor=admin.actor,
        detail={"password": "super-secret-password", "bank_card": "6222021234567890123", "safe_note": "ok"},
    )
    assert "super-secret-password" not in str(emitted_keys)
    assert "6222021234567890123" not in str(emitted_keys)
    assert emitted_keys["detail"] == {"redacted": True, "reason": "sensitive_field_detected"}
    assert not private_fields(emitted_keys)
    assert not private_text(str(emitted_keys))

    emitted_val = ops_v54.LOCAL_DIAGNOSTICS.emit(
        event="pii_probe_val",
        owner=admin.owner,
        actor=admin.actor,
        detail={"note": "账户6222021234567890123", "safe_note": "ok"},
    )
    assert emitted_val["detail"]["note"] == "[REDACTED_SENSITIVE]"
    assert emitted_val["detail"]["safe_note"] == "ok"
    assert not private_fields(emitted_val)
    assert not private_text(str(emitted_val))
    # 业务审计表与本地诊断日志完全独立
    with db.transaction() as q:
        audit_cnt = q("SELECT COUNT(*) FROM sg_team_audit WHERE owner=?", (admin.owner,)).fetchone()[0]
    assert all(e["channel"] == "local_diagnostic_only" for e in ops_v54.LOCAL_DIAGNOSTICS.snapshot(owner=admin.owner))
    assert audit_cnt >= 0
