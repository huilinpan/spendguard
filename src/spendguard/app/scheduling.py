"""企业受限付款排程模拟与离线策略候选治理服务（SG-16 · V3.2）。

硬约束：
1. 严格企业隔离，访客返回 403。
2. 排程模拟完全只读，不修改账本或未结项。
3. 策略候选离线创建恒为 draft_readonly（或 rejected_relaxation），绝不自动发布；
   人工签发发布新版本时强制检查非放宽、regression_passed、holdout_passed 与唯一凭据号，并完整保留旧版本。
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
from decimal import Decimal
from typing import Any

from ..cases.policy_gate import compare_split_policies, digest
from ..contracts.money import Money, q2
from ..contracts.scheduling import (
    ExpectedInflow,
    PolicyBook,
    PolicyCandidate,
    PolicyVersion,
    ReviewFeedbackItem,
    SchedulableObligation,
)
from ..match.policy_opt import detect_policy_relaxation, generate_offline_policy_candidate
from ..match.scheduling import simulate_constrained_schedule
from . import scopes, team
from .cashflow import _parse_pos_money, _parse_signed_decimal
from .workspace import WorkspaceError

DDL = (
    """CREATE TABLE IF NOT EXISTS sg_policies (
        owner TEXT NOT NULL REFERENCES sg_accounts(id),
        version INTEGER NOT NULL,
        kind TEXT NOT NULL,
        body TEXT NOT NULL,
        PRIMARY KEY(owner, version))""",
)


def _company(space) -> None:
    if not space.company:
        raise WorkspaceError("受限付款排程与策略治理仅限已登录企业", 403)


def _lock(q, space) -> None:
    if space.db.url:
        q("SELECT id FROM sg_accounts WHERE id=? FOR UPDATE", (space.owner,)).fetchone()


def _authorize(q, space, operation: str) -> None:
    if not team.allowed(space.role, operation, "POST"):
        raise WorkspaceError("当前岗位无权执行策略操作", 403)
    if space.actor:
        team.current(q, space)
        scopes.current(q, space, operation)


def _append(q, owner: str, kind: str, body: str) -> None:
    # 评估与决定用同一企业锁及物理序号。原 API 的乐观版本只计候选和生效决定。
    seq = q("SELECT COALESCE(MAX(version),0) FROM sg_policies WHERE owner=?", (owner,)).fetchone()[0] + 1
    added = q("INSERT INTO sg_policies(owner,version,kind,body) VALUES (?,?,?,?) "
              "ON CONFLICT(owner,version) DO NOTHING", (owner, seq, kind, body))
    if not added.rowcount:
        raise WorkspaceError("策略台账并发冲突，请刷新后重试", 409)


def _feedback_digest(pairs) -> str:
    # 两个入口对识别差错的类别名不同。自由文本说明不充当样本标识。
    return digest(sorted((key, "entry_error" if category == "ocr_or_entry_error" else category)
                         for key, category in pairs))


def _policy_check(base, tag, threshold, window, independent, feedback_hash):
    sample, baseline, candidate = compare_split_policies(base, threshold, window)
    blocked = any(score["hits"] != score["total"] or score["false_positives"]
                  for score in candidate.values())
    return {
        "base_sha256": digest(base.model_dump(mode="json")),
        "base_policy_version": base.policy_version,
        "candidate_policy_version": tag,
        "configuration_sha256": digest([format(threshold, ".2f"), window, independent]),
        "feedback_sha256": feedback_hash,
        "sample_sha256": sample,
        "local_baseline": baseline,
        "local_candidate": candidate,
        "local_blocked": blocked,
    }


def _now():
    return datetime.now(timezone.utc)


def _save_evaluation(q, space, check, *, blocked, reported=None):
    stamp = _now()
    evidence = {
        "check": check,
        "reported": reported,
        "activation_blocked": blocked or check["local_blocked"],
        "evaluated_at": stamp.isoformat(),
        "expires_at": (stamp + timedelta(hours=24)).isoformat(),
        "actor": space.actor or space.owner,
    }
    record = dict(evidence, evidence_id=digest([space.owner, evidence]))
    _append(q, space.owner, "evaluation", json.dumps(record, ensure_ascii=False, sort_keys=True))
    return record


def _evaluations(q, owner, tag):
    rows = q("SELECT body FROM sg_policies WHERE owner=? AND kind='evaluation' ORDER BY version",
             (owner,)).fetchall()
    matches = []
    for (body,) in rows:
        try:
            record = json.loads(body)
            key = record.pop("evidence_id")
            if digest([owner, record]) != key:
                raise ValueError
            if record["check"]["candidate_policy_version"] == tag:
                matches.append(dict(record, evidence_id=key))
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise WorkspaceError("策略评估证据不完整或企业不符", 409) from exc
    return matches


def _usable(records, check):
    if not records or check["local_blocked"]:
        return False
    # 同一候选版本不可换配置、换样本或覆盖失败结果。
    if any(r["activation_blocked"] or r["check"] != check for r in records):
        return False
    latest = records[-1]
    return datetime.fromisoformat(latest["evaluated_at"]) <= _now() < datetime.fromisoformat(latest["expires_at"])


def _candidate_check(base, cand):
    return _policy_check(base, cand.proposed_policy_version, cand.split_threshold_cny, cand.split_window_days,
                         cand.require_independent_review, cand.feedback_sha256)


def _verify_evidence(q, space, active, cand):
    if not cand.evidence_id or cand.evaluation_blocked or cand.base_policy_version != active.policy_version:
        raise WorkspaceError("候选缺少有效证据、评估被拦截或基准已变更", 409)
    records = _evaluations(q, space.owner, cand.proposed_policy_version)
    check = _candidate_check(active, cand)
    if (not _usable(records, check) or cand.evidence_id != records[-1]["evidence_id"]
            or cand.sample_sha256 != check["sample_sha256"]):
        raise WorkspaceError("离线评估已变更、失效或与候选不符，请重新评估并提交", 409)


def _load_book(q, owner: str) -> PolicyBook:
    rows = q(
        "SELECT version,kind,body FROM sg_policies WHERE owner=? AND kind IN ('candidate','policy') ORDER BY version",
        (owner,),
    ).fetchall()
    policies: list[PolicyVersion] = []
    candidates: list[PolicyCandidate] = []
    for _, kind, body in rows:
        if kind == "policy":
            policies.append(PolicyVersion.model_validate_json(body))
        elif kind == "candidate":
            candidates.append(PolicyCandidate.model_validate_json(body))
    return PolicyBook(
        version=len(policies) + len(candidates),
        policies=tuple(policies),
        candidates=tuple(candidates),
    )


def _view_policies(book: PolicyBook, *, last_record: dict[str, Any] | None = None) -> dict[str, Any]:
    active = book.active_policy()
    latest_cands = list(book.latest_candidates().values())
    return {
        "version": book.version,
        "active_policy": active.model_dump(mode="json"),
        "policy_history": [p.model_dump(mode="json") for p in book.policies],
        "candidates": [c.model_dump(mode="json") for c in latest_cands],
        "last_record": last_record,
    }


def simulate_schedule(space, body) -> dict[str, Any]:
    """只读运行受限付款排程模拟器。"""
    _company(space)
    if any(item.currency != "CNY" for item in [*body.obligations, *body.inflows]):
        raise WorkspaceError("排程仅支持人民币，请核实付款与回款币种")
    opening = _parse_signed_decimal(body.opening_balance, "期初余额")
    buf = _parse_signed_decimal(body.min_cash_buffer, "安全现金底线")
    obs: list[SchedulableObligation] = []
    for idx, item in enumerate(body.obligations, start=1):
        try:
            obs.append(
                SchedulableObligation(
                    obligation_id=item.obligation_id,
                    label=item.label,
                    counterparty=item.counterparty,
                    category=item.category,
                    amount=_parse_pos_money(item.amount, item.currency, f"第 {idx} 笔付款"),
                    original_due_on=item.original_due_on,
                    negotiable=item.negotiable,
                    latest_allowed_on=item.latest_allowed_on,
                    daily_late_fee_rate=Decimal(item.daily_late_fee_rate),
                    forfeited_discount=(
                        _parse_pos_money(item.forfeited_discount, item.currency, f"第 {idx} 笔放弃折扣")
                        if item.forfeited_discount else None
                    ),
                )
            )
        except ValueError as exc:
            raise WorkspaceError(f"第 {idx} 笔付款约束无效：{exc}", 400) from exc

    infs: list[ExpectedInflow] = []
    for idx, inf in enumerate(body.inflows, start=1):
        infs.append(
            ExpectedInflow(
                inflow_id=inf.inflow_id,
                label=inf.label,
                amount=_parse_pos_money(inf.amount, inf.currency, f"第 {idx} 笔预计回款"),
                expected_on=inf.expected_on,
                certainty=inf.certainty,
            )
        )

    try:
        res = simulate_constrained_schedule(
            as_of=body.as_of,
            horizon_end=body.horizon_end,
            opening_balance=opening,
            obligations=obs,
            inflows=infs,
            min_cash_buffer=buf,
        )
    except ValueError as exc:
        raise WorkspaceError(str(exc), 400) from exc
    return res.model_dump(mode="json")


def list_policies(space) -> dict[str, Any]:
    _company(space)
    with space.db.transaction() as q:
        return _view_policies(_load_book(q, space.owner))


def propose_policy_candidate(space, body) -> dict[str, Any]:
    """离线生成只读策略候选（永不自动发布，放宽规则立即标记拦截）。"""
    _company(space)
    thr = _parse_pos_money(body.split_threshold_cny, "CNY", "拆单审批线").amount
    fb_items = [
        ReviewFeedbackItem(
            case_id=f.case_id, category=f.category, current_rule=f.current_rule, summary=f.summary
        )
        for f in body.feedback_items
    ]
    with space.db.transaction() as q:
        _lock(q, space)
        _authorize(q, space, "post_policy_candidate")
        book = _load_book(q, space.owner)
        if book.version != body.version:
            raise WorkspaceError("策略台账版本已更新，请刷新后重试", 409)
        base = book.active_policy()
        if body.proposed_policy_version in {"POL-v1.0", *(p.policy_version for p in book.policies)}:
            raise WorkspaceError("已发布的策略版本名称不可复用", 409)
        cand = generate_offline_policy_candidate(
            base,
            proposed_policy_version=body.proposed_policy_version,
            feedback_items=fb_items,
            proposed_threshold=thr,
            proposed_window_days=body.split_window_days,
            proposed_independent_review=body.require_independent_review,
            regression_passed=body.regression_passed,
            holdout_passed=body.holdout_passed,
            created_on=body.created_on or date.today(),
            rationale=body.rationale,
        )
        feedback = _feedback_digest((f.case_id, f.category) for f in fb_items)
        cand = cand.model_copy(update={"feedback_sha256": feedback})
        check = _candidate_check(base, cand)
        records = _evaluations(q, space.owner, cand.proposed_policy_version)
        if not records:
            # 兼容直接提交的旧入口，同样须在服务端生成并保存实际样本对照。
            records.append(_save_evaluation(q, space, check, blocked=cand.relaxes_any_rule))
        verified_defect = any(f.category == "true_policy_defect" and f.current_rule == "split_payment"
                              for f in fb_items)
        blocked = not (_usable(records, check) and verified_defect and cand.regression_passed
                       and cand.holdout_passed and not cand.relaxes_any_rule)
        cand = cand.model_copy(update={
            "evidence_id": records[-1]["evidence_id"],
            "evaluation_blocked": blocked,
            "sample_sha256": check["sample_sha256"],
        })
        _append(q, space.owner, "candidate", cand.model_dump_json())
        updated = _load_book(q, space.owner)
        return _view_policies(updated, last_record=cand.model_dump(mode="json"))


def signoff_policy_candidate(space, body) -> dict[str, Any]:
    """人工签发或驳回只读策略候选；发布时保留全部旧版本，禁止放宽规则与未过回归/留出的候选生效。"""
    _company(space)
    signed_on = body.signed_on or date.today()
    with space.db.transaction() as q:
        _lock(q, space)
        _authorize(q, space, "post_policy_signoff")
        reviewer = space.actor or body.reviewer
        book = _load_book(q, space.owner)
        if book.version != body.version:
            raise WorkspaceError("策略台账版本已更新，请刷新后重试", 409)
        if body.reference in book.used_references():
            raise WorkspaceError("审批凭据号已存在，请填写唯一凭据号", 409)

        cand = book.latest_candidates().get(body.candidate_id)
        if cand is None:
            raise WorkspaceError("未找到指定策略候选", 404)
        if cand.status in {"published", "rejected_human"}:
            raise WorkspaceError("该策略候选已完成签发或驳回，不可重复处理", 409)

        if body.action == "reject":
            updated_cand = cand.model_copy(update={
                "status": "rejected_human",
                "signed_off_by": reviewer,
                "signoff_reference": body.reference,
                "signed_on": signed_on,
            })
            _append(q, space.owner, "candidate", updated_cand.model_dump_json())
            return _view_policies(_load_book(q, space.owner), last_record=updated_cand.model_dump(mode="json"))

        # action == "publish"：硬守门检查
        active = book.active_policy()
        relaxations = detect_policy_relaxation(
            active,
            proposed_threshold=cand.split_threshold_cny,
            proposed_window_days=cand.split_window_days,
            proposed_independent_review=cand.require_independent_review,
        )
        if cand.relaxes_any_rule or relaxations:
            raise WorkspaceError("禁止签发并发布放宽已有风控规则的策略候选：" + "；".join(relaxations or cand.relaxation_details), 409)
        if not cand.regression_passed or not cand.holdout_passed:
            raise WorkspaceError("策略候选未同时通过全量回归与独立留出集验证，禁止发布生效", 409)
        if cand.defect_attribution.get("true_policy_defect", 0) <= 0:
            raise WorkspaceError("仅有缺材料/录入错误/例外而无真实策略缺陷（true_policy_defect=0），禁止变更规则", 409)

        _verify_evidence(q, space, active, cand)
        new_policy = PolicyVersion(
            policy_version=cand.proposed_policy_version,
            split_threshold_cny=cand.split_threshold_cny,
            split_window_days=cand.split_window_days,
            require_independent_review=cand.require_independent_review,
            signed_off_by=reviewer,
            reference=body.reference,
            signed_on=signed_on,
            note=body.note or cand.rationale[:300],
        )
        published_cand = cand.model_copy(update={
            "status": "published",
            "signed_off_by": reviewer,
            "signoff_reference": body.reference,
            "signed_on": signed_on,
        })
        _append(q, space.owner, "candidate", published_cand.model_dump_json())
        _append(q, space.owner, "policy", new_policy.model_dump_json())
        return _view_policies(_load_book(q, space.owner), last_record=new_policy.model_dump(mode="json"))


__all__ = ["DDL", "list_policies", "propose_policy_candidate", "signoff_policy_candidate", "simulate_schedule"]
