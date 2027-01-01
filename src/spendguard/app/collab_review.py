"""多智能体协同复核与人工接管持久化防覆盖服务（SG-41 · P2）。

硬约束：
1. 三角色最小权限工具执行由 `agents/collaborative_review.py` + `Governor` 强制约束，受控补查最多一次。
2. 人工接管（takeover）后追加不可变版本，锁定 `human_taken_over=True` 与 `final_disposition`。
3. 接管后任何迟到的智能体结果（`submit_late_result`）均被严格拦截并记入 `late_attempts_blocked`（`overwritten=False`），绝不覆盖人工最终决定。
"""
from __future__ import annotations

from datetime import date
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from ..agents.collaborative_review import run_collaborative_review
from ..contracts.collab_review import CollabReviewRecord, LateResultAttempt
from . import scopes, team
from .workspace import WorkspaceError, _digest

DDL = (
    """CREATE TABLE IF NOT EXISTS sg_collab_reviews (
        owner TEXT NOT NULL REFERENCES sg_accounts(id),
        review_id TEXT NOT NULL,
        version INTEGER NOT NULL,
        body TEXT NOT NULL,
        PRIMARY KEY(owner, review_id, version))""",
)


def _company(space) -> None:
    if not space.company:
        raise WorkspaceError("多智能体协同复核仅限已登录企业使用", 403)


def _lock(q, space) -> None:
    if space.db.url:
        q("SELECT id FROM sg_accounts WHERE id=? FOR UPDATE", (space.owner,)).fetchone()


def _authorize(q, space, operation):
    if not team.allowed(space.role, operation, "POST" if operation.startswith("post_") else "GET"):
        raise WorkspaceError("当前岗位无权执行该复核操作", 403)
    if space.actor:
        team.current(q, space)
        scopes.current(q, space, operation)


def _load_latest(q, owner: str, review_id: str) -> CollabReviewRecord | None:
    row = q(
        "SELECT body FROM sg_collab_reviews WHERE owner=? AND review_id=? ORDER BY version DESC LIMIT 1",
        (owner, review_id),
    ).fetchone()
    return CollabReviewRecord.model_validate_json(row[0]) if row else None


def list_reviews(space) -> dict[str, Any]:
    _company(space)
    with space.db.transaction() as q:
        _authorize(q, space, "get_collab_reviews")
        rows = q(
            "SELECT review_id,version,body FROM sg_collab_reviews WHERE owner=? ORDER BY review_id,version",
            (space.owner,),
        ).fetchall()
    latest: dict[str, CollabReviewRecord] = {}
    for rid, _, body in rows:
        latest[rid] = CollabReviewRecord.model_validate_json(body)
    items = [r.model_dump(mode="json") for r in latest.values()]
    return {"company": space.company, "count": len(items), "reviews": items}


def start_review(space, body) -> dict[str, Any]:
    """执行一次三角色最小权限离线协同复核并不可变归档 v1。"""
    _company(space)
    with space.db.transaction() as q:
        _authorize(q, space, "post_collab_run")
    day = body.as_of or date.today()
    payload = {
        "case_ref": body.case_ref,
        "rule_disposition": body.rule_disposition,
        "requested_amount": body.requested_amount,
        "rule_findings": list(body.rule_findings),
        "contract_clauses": list(body.contract_clauses),
        "source_discrepancy": body.source_discrepancy,
        "source_evidence_ref": body.source_evidence_ref,
        "needs_recheck": body.needs_recheck,
        "request_second_recheck": body.request_second_recheck,
    }
    digest = _digest(body.model_dump_json() + str(space.actor))
    rec, tool_counts = run_collaborative_review(
        company=space.company,
        as_of=day,
        case_payload=payload,
        probe_unauthorized=body.probe_unauthorized,
        idempotency_key=body.idempotency_key,
    )

    with space.db.transaction() as q:
        _lock(q, space)
        _authorize(q, space, "post_collab_run")
        rec = rec.model_copy(update={"request_digest": digest})
        if body.idempotency_key:
            rows = q("SELECT body FROM sg_collab_reviews WHERE owner=? AND version=1", (space.owner,)).fetchall()
            for (raw,) in rows:
                prev = CollabReviewRecord.model_validate_json(raw)
                if prev.idempotency_key == body.idempotency_key:
                    if prev.request_digest == digest:
                        prev = _load_latest(q, space.owner, prev.review_id)
                        return {
                            "company": space.company,
                            "duplicate": True,
                            "forbidden_underlying_calls": 0,
                            "review": prev.model_dump(mode="json"),
                        }
                    raise WorkspaceError("幂等键已绑定其他协同复核任务", 409)
        added = q(
            "INSERT INTO sg_collab_reviews(owner,review_id,version,body) VALUES (?,?,?,?) ON CONFLICT(owner,review_id,version) DO NOTHING",
            (space.owner, rec.review_id, 1, rec.model_dump_json()),
        )
        if not added.rowcount:
            raise WorkspaceError("协同复核写入冲突，请重试", 409)
    return {
        "company": space.company,
        "duplicate": False,
        "forbidden_underlying_calls": tool_counts.get("forbidden_write_ledger", 0),
        "review": rec.model_dump(mode="json"),
    }


def human_takeover(space, body) -> dict[str, Any]:
    """人工接管复核结论：追加不可变新版本并永久锁定，防止任何迟到智能体结果覆盖。"""
    _company(space)
    with space.db.transaction() as q:
        _lock(q, space)
        _authorize(q, space, "post_collab_takeover")
        body = team.attributed(space, body)
        cur = _load_latest(q, space.owner, body.review_id)
        if cur is None:
            raise WorkspaceError("未找到指定的协同复核任务", 404)
        if body.idempotency_key and cur.idempotency_key == body.idempotency_key and cur.human_taken_over:
            if (cur.human_reviewer, cur.human_reference, cur.human_note, cur.final_disposition) != (
                    body.reviewer, body.reference, body.note, body.final_disposition):
                raise WorkspaceError("幂等键所绑定的接管决定不一致", 409)
            return {"company": space.company, "duplicate": True, "review": cur.model_dump(mode="json")}
        if body.version != cur.version:
            raise WorkspaceError(f"协同复核已更新为 v{cur.version}，请刷新后重试", 409)
        if cur.human_taken_over:
            raise WorkspaceError("该协同复核已由人工接管锁定，不可重复接管覆盖", 409)

        updated = cur.model_copy(
            update={
                "version": cur.version + 1,
                "status": "human_taken_over",
                "human_taken_over": True,
                "human_reviewer": body.reviewer,
                "human_reference": body.reference,
                "human_note": body.note,
                "final_disposition": body.final_disposition,
                "idempotency_key": body.idempotency_key,
            }
        )
        added = q(
            "INSERT INTO sg_collab_reviews(owner,review_id,version,body) VALUES (?,?,?,?) ON CONFLICT(owner,review_id,version) DO NOTHING",
            (space.owner, updated.review_id, updated.version, updated.model_dump_json()),
        )
        if not added.rowcount:
            raise WorkspaceError("人工接管并发冲突，请刷新后重试", 409)
    return {"company": space.company, "duplicate": False, "review": updated.model_dump(mode="json")}


def submit_late_result(space, body) -> dict[str, Any]:
    """模拟/提交迟到的智能体结果：若已由人工接管，强制拒绝覆盖并留痕。"""
    _company(space)
    with space.db.transaction() as q:
        _lock(q, space)
        _authorize(q, space, "post_collab_late_result")
        cur = _load_latest(q, space.owner, body.review_id)
        if cur is None:
            raise WorkspaceError("未找到指定的协同复核任务", 404)
        if not cur.human_taken_over:
            raise WorkspaceError("当前任务尚未处于人工接管状态，请通过正常复核流程处理", 409)

        attempt = LateResultAttempt(
            role=body.role,
            proposed_disposition=body.proposed_disposition,
            reason=f"已由人工复核人 {cur.human_reviewer}（凭据 {cur.human_reference}）接管锁定为 {cur.final_disposition}，迟到智能体结果绝不可覆盖。",
        )
        updated = cur.model_copy(
            update={
                "version": cur.version + 1,
                "late_attempts_blocked": cur.late_attempts_blocked + (attempt,),
            }
        )
        added = q(
            "INSERT INTO sg_collab_reviews(owner,review_id,version,body) VALUES (?,?,?,?) ON CONFLICT(owner,review_id,version) DO NOTHING",
            (space.owner, updated.review_id, updated.version, updated.model_dump_json()),
        )
        if not added.rowcount:
            raise WorkspaceError("迟到结果审计写入冲突，请重试", 409)
    return {
        "company": space.company,
        "overwritten": False,
        "rejected": True,
        "final_disposition": updated.final_disposition,
        "attempt": attempt.model_dump(mode="json"),
        "review": updated.model_dump(mode="json"),
    }


class CollabRecheckRequest(BaseModel):
    """SG-77：对既有协同复核任务发起新补查（人工接管后严格拒绝，绝不覆盖人工裁决）。"""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    review_id: str = Field(min_length=1, max_length=64)
    reason: str = Field(default="请求补充取证", min_length=1, max_length=200)


def request_recheck_after_takeover(space, body: CollabRecheckRequest) -> dict[str, Any]:
    """发起新补查：若已由人工接管则强制拦截返回 409 并持久化留痕，若达补查上限（1 次）亦拦截。"""
    _company(space)
    blocked_by_takeover = False
    with space.db.transaction() as q:
        _lock(q, space)
        _authorize(q, space, "post_collab_recheck")
        cur = _load_latest(q, space.owner, body.review_id)
        if cur is None:
            raise WorkspaceError("未找到指定的协同复核任务", 404)
        if cur.human_taken_over:
            attempt = LateResultAttempt(
                role="reviewer",
                proposed_disposition="recheck_requested",
                reason=f"已由人工复核人 {cur.human_reviewer} 接管锁定为 {cur.final_disposition}，接管后禁止发起新补查（{body.reason}）。",
            )
            updated = cur.model_copy(
                update={
                    "version": cur.version + 1,
                    "late_attempts_blocked": cur.late_attempts_blocked + (attempt,),
                }
            )
            q(
                "INSERT INTO sg_collab_reviews(owner,review_id,version,body) VALUES (?,?,?,?) ON CONFLICT(owner,review_id,version) DO NOTHING",
                (space.owner, updated.review_id, updated.version, updated.model_dump_json()),
            )
            blocked_by_takeover = True
        else:
            if cur.recheck_count >= 1:
                raise WorkspaceError("受控补查已达单次上限（1/1），禁止再次发起补查", 409)
            updated = cur.model_copy(update={"version": cur.version + 1, "recheck_count": cur.recheck_count + 1})
            q(
                "INSERT INTO sg_collab_reviews(owner,review_id,version,body) VALUES (?,?,?,?) ON CONFLICT(owner,review_id,version) DO NOTHING",
                (space.owner, updated.review_id, updated.version, updated.model_dump_json()),
            )
    if blocked_by_takeover:
        raise WorkspaceError("协同复核已由人工接管锁定，接管后禁止发起新的机器补查", 409)
    return {"company": space.company, "recheck_accepted": True, "review": updated.model_dump(mode="json")}


__all__ = [
    "CollabRecheckRequest",
    "DDL",
    "human_takeover",
    "list_reviews",
    "request_recheck_after_takeover",
    "start_review",
    "submit_late_result",
]
