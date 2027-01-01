"""多账户资金调度建议比较与人工确认留痕服务（SG-40 · P2）。

硬约束：
1. 比较原计划与候选计划纯只读计算，绝不改写任何账户/调拨/账本。
2. 人工确认仅保存只读确认记录至 `sg_treasury_plans`（`auto_transfer_triggered=False`），绝不触发真实或内部转账写入。
3. 严禁确认不可行方案（feasible=False 返回 400）；严禁移动锁定项（payroll/tax/negotiable=False）。
"""
from __future__ import annotations

from decimal import Decimal
from hashlib import sha256
import json
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from ..contracts.treasury_plan import TreasuryPlanConfirmation
from ..match.treasury_plan import (
    PlanInflow,
    PlanObligation,
    benchmark_greedy_vs_exhaustive,
    compare_treasury_plans,
)
from . import http_models as schema
from .workspace import WorkspaceError

DDL = (
    """CREATE TABLE IF NOT EXISTS sg_treasury_plans (
        owner TEXT NOT NULL REFERENCES sg_accounts(id),
        version INTEGER NOT NULL,
        body TEXT NOT NULL,
        PRIMARY KEY(owner, version))""",
)


def _company(space) -> None:
    if not space.company:
        raise WorkspaceError("资金调度方案比较仅限已登录企业使用", 403)


def _lock(q, space) -> None:
    if space.db.url:
        q("SELECT id FROM sg_accounts WHERE id=? FOR UPDATE", (space.owner,)).fetchone()


def _load_confirmations(q, owner: str) -> list[TreasuryPlanConfirmation]:
    rows = q(
        "SELECT version,body FROM sg_treasury_plans WHERE owner=? ORDER BY version",
        (owner,),
    ).fetchall()
    return [TreasuryPlanConfirmation.model_validate_json(b) for _, b in rows]


def _scenario_digest(scenario) -> str:
    return sha256(json.dumps(scenario.model_dump(mode="json"), sort_keys=True).encode()).hexdigest()


def _parse_scenario(body):
    opening = {k: Decimal(v) for k, v in body.account_opening_balances.items()}
    obligations = [
        PlanObligation(
            obligation_id=o.obligation_id,
            label=o.label,
            account_label=o.account_label,
            category=o.category,
            amount=Decimal(o.amount),
            original_due_on=o.original_due_on,
            negotiable=o.negotiable,
            latest_allowed_on=o.latest_allowed_on,
            daily_late_fee_rate=Decimal(o.daily_late_fee_rate),
            forfeited_discount=Decimal(o.forfeited_discount or "0.00"),
        )
        for o in body.obligations
    ]
    inflows = [
        PlanInflow(
            inflow_id=i.inflow_id,
            label=i.label,
            account_label=i.account_label,
            amount=Decimal(i.amount),
            expected_on=i.expected_on,
            certainty=i.certainty,
        )
        for i in body.inflows
    ]
    return opening, obligations, inflows


def _run_compare(space, body):
    opening, obligations, inflows = _parse_scenario(body)
    try:
        return compare_treasury_plans(
            company=space.company,
            as_of=body.as_of,
            horizon_end=body.horizon_end,
            account_opening_balances=opening,
            min_account_buffer=Decimal(body.min_account_buffer),
            obligations=obligations,
            inflows=inflows,
            transfer_fee_per_tx=Decimal(body.transfer_fee_per_tx),
        )
    except ValueError as exc:
        raise WorkspaceError(str(exc), 400) from exc


class TreasuryPlanBenchmarkRequest(BaseModel):
    """SG-73：在小规模有上限样本上运行贪心与穷举参考方案对照（只读，不自动转账）。"""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    scenario: schema.TreasuryPlanCompareRequest
    max_states: int = Field(default=4096, ge=1, le=20000, strict=True)


class TreasuryPlanVerifyConfirmationRequest(BaseModel):
    """SG-73：校验历史人工确认在当前输入参数下是否仍然有效（参数变更须使旧确认失效）。"""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    confirmation_version: int = Field(ge=1, strict=True)
    scenario: schema.TreasuryPlanCompareRequest


def compare_plans_view(space, body) -> dict[str, Any]:
    _company(space)
    return _run_compare(space, body).model_dump(mode="json")


def list_confirmations(space) -> dict[str, Any]:
    _company(space)
    with space.db.transaction() as q:
        items = _load_confirmations(q, space.owner)
    return {
        "company": space.company,
        "version": len(items),
        "auto_transfer_triggered": False,
        "confirmations": [c.model_dump(mode="json") for c in items],
    }


def confirm_plan(space, body) -> dict[str, Any]:
    """记录人工确认资金调度方案（重算校验所选方案可行，绝不触发任何自动转账或写入调拨表）。"""
    _company(space)
    payload = body.model_dump(mode="json", exclude={"version", "idempotency_key"})
    payload["actor"] = space.actor
    digest = sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    comp = _run_compare(space, body.scenario)
    all_plans = {p.plan_id: p for p in (comp.baseline,) + comp.candidates}
    chosen = all_plans.get(body.plan_id)
    if chosen is None:
        raise WorkspaceError(f"未找到候选方案 {body.plan_id}", 404)
    if not chosen.feasible:
        raise WorkspaceError("所选调度方案存在未解冲突（不可行），禁止确认执行", 400)

    with space.db.transaction() as q:
        _lock(q, space)
        if space.actor:
            from . import scopes, team
            team.current(q,space)
            scopes.current(q,space,"post_treasury_plan_confirm")
            if space.role not in {"solo","approver"}:
                raise WorkspaceError("仅审批岗可确认调度建议",403)
        existing = _load_confirmations(q, space.owner)
        if body.idempotency_key:
            for prev in existing:
                if prev.idempotency_key == body.idempotency_key:
                    if prev.confirmed_plan_summary.get("request_digest") == digest:
                        return {"company": space.company, "version": len(existing), "duplicate": True, "confirmation": prev.model_dump(mode="json")}
                    raise WorkspaceError("幂等键已绑定其他资金调度确认记录", 409)
        if body.version != len(existing):
            raise WorkspaceError(f"调度确认台账已更新为 v{len(existing)}，请刷新后重试", 409)
        if any(p.reference == body.reference for p in existing):
            raise WorkspaceError("确认凭据号已存在，请填写唯一凭据号", 409)

        conf = TreasuryPlanConfirmation(
            plan_id=chosen.plan_id,
            as_of=comp.as_of,
            horizon_end=comp.horizon_end,
            reviewer=body.reviewer,
            reference=body.reference,
            note=body.note,
            confirmed_plan_summary={
                "request_digest": digest,
                "scenario_digest": _scenario_digest(body.scenario),
                "name": chosen.name,
                "ending_balance": str(chosen.ending_balance.amount),
                "min_account_balance": str(chosen.min_account_balance.amount),
                "total_cost": str(chosen.total_cost.amount),
                "transfer_count": len(chosen.transfer_suggestions),
                "schedule_move_count": len(chosen.schedule_moves),
                "locked_items_moved": chosen.locked_items_moved,
            },
            idempotency_key=body.idempotency_key,
            auto_transfer_triggered=False,
        )
        next_ver = len(existing) + 1
        added = q(
            "INSERT INTO sg_treasury_plans(owner,version,body) VALUES (?,?,?) ON CONFLICT(owner,version) DO NOTHING",
            (space.owner, next_ver, conf.model_dump_json()),
        )
        if not added.rowcount:
            raise WorkspaceError("调度方案确认并发冲突，请刷新后重试", 409)
    return {
        "company": space.company,
        "version": next_ver,
        "duplicate": False,
        "auto_transfer_triggered": False,
        "confirmation": conf.model_dump(mode="json"),
    }


def benchmark_plans_view(space, body: TreasuryPlanBenchmarkRequest) -> dict[str, Any]:
    """SG-73：只读运行贪心调度与小规模有上限穷举参考方案对照。"""
    _company(space)
    opening, obligations, inflows = _parse_scenario(body.scenario)
    try:
        return benchmark_greedy_vs_exhaustive(
            company=space.company,
            as_of=body.scenario.as_of,
            horizon_end=body.scenario.horizon_end,
            account_opening_balances=opening,
            min_account_buffer=Decimal(body.scenario.min_account_buffer),
            obligations=obligations,
            inflows=inflows,
            transfer_fee_per_tx=Decimal(body.scenario.transfer_fee_per_tx),
            max_states=body.max_states,
        )
    except ValueError as exc:
        raise WorkspaceError(str(exc), 400) from exc


def verify_confirmation_validity(space, body: TreasuryPlanVerifyConfirmationRequest) -> dict[str, Any]:
    """SG-73：校验已确认方案在最新输入参数下是否仍然有效（任何参数改变均立即使旧确认失效）。"""
    _company(space)
    with space.db.transaction() as q:
        items = _load_confirmations(q, space.owner)
    if body.confirmation_version > len(items):
        raise WorkspaceError(f"未找到调度方案确认版本 v{body.confirmation_version}", 404)
    conf = items[body.confirmation_version - 1]
    stored_digest = conf.confirmed_plan_summary.get("scenario_digest")
    current_digest = _scenario_digest(body.scenario)
    valid = bool(stored_digest and stored_digest == current_digest)
    reason = None if valid else "调度输入参数（余额、底线、手续费、应付义务或回款预期）已变更，旧确认记录已失效，须重新测算并人工确认。"
    return {
        "company": space.company,
        "confirmation_version": body.confirmation_version,
        "plan_id": conf.plan_id,
        "reference": conf.reference,
        "valid": valid,
        "invalidated_reason": reason,
        "stored_scenario_digest": stored_digest,
        "current_scenario_digest": current_digest,
        "auto_transfer_triggered": False,
    }


__all__ = [
    "DDL",
    "TreasuryPlanBenchmarkRequest",
    "TreasuryPlanVerifyConfirmationRequest",
    "benchmark_plans_view",
    "compare_plans_view",
    "confirm_plan",
    "list_confirmations",
    "verify_confirmation_validity",
]
