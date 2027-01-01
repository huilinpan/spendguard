"""H 批（V5.2 · SG-70 至 SG-72）：滚动预算审批版本、外币敞口估值与 13 周滚动预测持久化服务。

硬约束：
1. 三张新增不可变追加表：sg_budget_revisions、sg_fx_exposures、sg_rolling_forecasts。
2. 金额与汇率严格使用 Decimal，禁止 float；全部接口按企业 owner 隔离。
3. SG-70：未审批提案绝不改写 sg_budgets；调剂审批在同一事务内原子写入两笔 allocate 并校余额与版本，禁止父子叠加与跨范围调剂，禁止提案人自批。
4. SG-71：外币确认、结算、期末估值分离，期末估值永不改写确认日原值，显式校验币种最小单位（如 JPY=0），不自动结售汇与过账。
5. SG-72：13 周预测按 forecast_as_of 冻结全部单据快照，历史预测永不被当前状态覆盖，无后验样本仅输出情景差额，不承诺生产准确率。
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import hashlib
from decimal import Decimal, InvalidOperation
import json
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from ..contracts.budgets import BudgetEvent, BudgetLine
from ..contracts.fx import FxRateSnapshot, q6, q8
from ..contracts.history import History
from ..contracts.money import Money, fx_precision, q2
from ..contracts.treasury_v52 import (
    CURRENCY_MINOR_UNITS,
    BudgetRevisionEvent,
    BudgetRevisionKind,
    FrozenWeeklyForecast,
    FxExposureDirection,
    FxExposureEvent,
    quantize_currency,
)
from ..match.calendar import build_payment_calendar
from ..match.treasury import build_multi_account_balances
from ..match.treasury_v52 import (
    allocate_fx_book,
    replay_fx_book,
    project_weeks,
    backtest_weekly_forecast,
    build_13_week_forecast,
    build_rolling_budget_summary,
    replay_budget_revisions,
    valuate_fx_exposures,
)
from . import (
    budgets as budget_app,
    cashflow as cf_app,
    fx as fx_app,
    obligations as ob_app,
    payees as payee_app,
    receivables as ar_app,
    reconciliation as recon_app,
    treasury as tr_app,
    scopes,
    team,
)
from .report_snapshot import consistent_report
from .workspace import WorkspaceError

DDL = (
    """CREATE TABLE IF NOT EXISTS sg_budget_revisions (
        owner TEXT NOT NULL REFERENCES sg_accounts(id),
        version INTEGER NOT NULL,
        body TEXT NOT NULL,
        PRIMARY KEY(owner, version))""",
    """CREATE TABLE IF NOT EXISTS sg_fx_exposures (
        owner TEXT NOT NULL REFERENCES sg_accounts(id),
        version INTEGER NOT NULL,
        body TEXT NOT NULL,
        PRIMARY KEY(owner, version))""",
    """CREATE TABLE IF NOT EXISTS sg_rolling_forecasts (
        owner TEXT NOT NULL REFERENCES sg_accounts(id),
        version INTEGER NOT NULL,
        body TEXT NOT NULL,
        PRIMARY KEY(owner, version))""",
)

D0 = Decimal("0.00")
IdStr = Annotated[str, Field(min_length=1, max_length=64)]
RefStr = Annotated[str, Field(min_length=1, max_length=80)]
PosAmountStr = Annotated[str, Field(pattern=r"^[0-9]{1,16}(?:\.[0-9]{1,2})?$")]
SignedFxStr = Annotated[str, Field(pattern=r"^-?[0-9]{1,16}(?:\.[0-9]{1,4})?$")]


# ---------------------------------------------------------------------------
# Strict Request Models
# ---------------------------------------------------------------------------

class BudgetRevisionProposeRequest(BaseModel):
    """SG-70：提交年度目标、月度滚动修订或同级预算调剂提案（审批前不生效）。"""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    revision_version: int = Field(ge=0, strict=True)
    expected_budget_version: int = Field(ge=1, strict=True)
    proposal_id: IdStr
    kind: BudgetRevisionKind
    effective_on: date
    from_budget_id: IdStr | None = None
    to_budget_id: IdStr | None = None
    target_budget_id: IdStr | None = None
    amount: PosAmountStr | None = None
    new_limit: PosAmountStr | None = None
    operator: str = Field(default="operator", min_length=1, max_length=64)
    reference: RefStr
    reason: str = Field(default="", max_length=300)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


class BudgetRevisionDecideRequest(BaseModel):
    """SG-70：审批或驳回滚动预算/调剂提案（禁止自批，批准时原子生效并校验余额与版本）。"""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    revision_version: int = Field(ge=1, strict=True)
    expected_budget_version: int = Field(ge=1, strict=True)
    proposal_id: IdStr
    action: Literal["approve", "reject"]
    reviewer: str = Field(default="approver", min_length=1, max_length=64)
    reference: RefStr
    reason: str = Field(default="", max_length=300)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


class FxExposureRecognizeRequest(BaseModel):
    """SG-71：登记外币未结敞口确认日原值（原币与折算本位币永久不可改写）。"""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    version: int = Field(ge=0, strict=True)
    exposure_id: IdStr
    direction: FxExposureDirection
    source_ref: str = Field(min_length=1, max_length=128)
    counterparty: str = Field(min_length=1, max_length=120)
    currency: str = Field(min_length=3, max_length=8)
    foreign_amount: SignedFxStr
    recognized_on: date
    pin_rate_id: str | None = Field(default=None, min_length=1, max_length=64)
    operator: str = Field(default="cashier", min_length=1, max_length=64)
    reference: RefStr
    note: str = Field(default="", max_length=300)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


class FxExposureSettleRequest(BaseModel):
    """SG-71：登记外币敞口部分或全额结算（独立记录已实现汇兑损益，不改写确认日原值）。"""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    version: int = Field(ge=1, strict=True)
    exposure_id: IdStr
    settled_foreign_amount: SignedFxStr
    settled_on: date
    pin_rate_id: str | None = Field(default=None, min_length=1, max_length=64)
    operator: str = Field(default="cashier", min_length=1, max_length=64)
    reference: RefStr
    note: str = Field(default="", max_length=300)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


class WeeklyForecastCreateRequest(BaseModel):
    """SG-72：冻结 forecast_as_of 当日可知信息，生成不可变 13 周滚动现金预测快照。"""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    version: int = Field(ge=0, strict=True)
    forecast_as_of: date
    horizon_weeks: int = Field(default=13, ge=1, le=26, strict=True)
    mode: Literal["as_known", "restated"] = "as_known"
    operator: str = Field(default="cashier", min_length=1, max_length=64)
    reference: RefStr
    note: str = Field(default="", max_length=300)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


class WeeklyForecastBacktestRequest(BaseModel):
    """SG-72：回测指定版本冻结 13 周预测（无后验样本仅报情景差额，不承诺生产准确率）。"""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    forecast_version: int = Field(ge=1, strict=True)
    scenario: Literal["confirmed", "expected", "stress"] = "expected"
    actual_weekly_endings: dict[str, SignedFxStr] | None = None
    derive_from_bank_as_of: date | None = None


# ---------------------------------------------------------------------------
# Internal Helpers
# ---------------------------------------------------------------------------

def _company(space, label: str = "本功能") -> None:
    if not space.company:
        raise WorkspaceError(f"{label}仅限已登录企业使用", 403)


def _lock(q, space) -> None:
    if space.db.url:
        q("SELECT id FROM sg_accounts WHERE id=? FOR UPDATE", (space.owner,)).fetchone()


def _actor(space, fallback: str) -> str:
    if space.actor and space.role != "solo":
        return space.actor
    return fallback or space.actor or space.owner


def _load_revisions(q, owner: str) -> list[BudgetRevisionEvent]:
    rows = q(
        "SELECT version,body FROM sg_budget_revisions WHERE owner=? ORDER BY version",
        (owner,),
    ).fetchall()
    return [BudgetRevisionEvent.model_validate_json(b) for _, b in rows]


def _load_exposures(q, owner: str) -> list[FxExposureEvent]:
    rows = q(
        "SELECT version,body FROM sg_fx_exposures WHERE owner=? ORDER BY version",
        (owner,),
    ).fetchall()
    return [FxExposureEvent.model_validate_json(b) for _, b in rows]


def _load_forecasts(q, owner: str) -> list[FrozenWeeklyForecast]:
    rows = q(
        "SELECT version,body FROM sg_rolling_forecasts WHERE owner=? ORDER BY version",
        (owner,),
    ).fetchall()
    return [FrozenWeeklyForecast.model_validate_json(b) for _, b in rows]


def _parse_currency_amount(raw: str, currency: str) -> tuple[Decimal, int]:
    places = CURRENCY_MINOR_UNITS.get(currency)
    if places is None:
        raise WorkspaceError(f"未定义币种 {currency} 的最小记账单位，拒绝静默折算", 400)
    try:
        val = Decimal(raw.strip())
    except InvalidOperation as exc:
        raise WorkspaceError(f"外币金额格式无效：{raw}", 400) from exc
    if not val.is_finite():
        raise WorkspaceError("外币金额须为有限数值", 400)
    q_val = quantize_currency(val, currency)
    if val != q_val:
        raise WorkspaceError(f"币种 {currency} 最小记账单位为 {places} 位小数，金额 {raw} 超出精度要求", 400)
    if q_val == Decimal("0"):
        raise WorkspaceError("外币敞口或结算金额不能为零", 400)
    return q_val, places


def _pick_rate(rate_book, currency: str, day: date, pin_rate_id: str | None) -> FxRateSnapshot:
    if currency == "CNY":
        raise WorkspaceError("外币敞口仅接受非人民币外币（CNY 为本位币）", 400)
    if pin_rate_id:
        matches = [r for r in rate_book.rates if r.rate_id == pin_rate_id and r.base_currency == currency and r.rate_date <= day]
        if not matches:
            raise WorkspaceError(f"未找到截至 {day} 的指定 {currency} 汇率快照 {pin_rate_id}", 409)
        return matches[-1]
    snap = rate_book.lookup(currency, day)
    if snap is None:
        raise WorkspaceError(f"缺少 {currency} 截至 {day} 的有效合成汇率快照，拒绝静默折算", 409)
    return snap


# ---------------------------------------------------------------------------
# SG-70: Rolling Budgets & Versioned Transfer Approval
# ---------------------------------------------------------------------------

def _revision_window(book, day, *ids):
    """Never rebase a proposal on later allocations or utilization."""
    for bid in ids:
        line = book.lines().get(bid)
        if line is None:
            raise WorkspaceError("预算行不存在", 404)
        if not line.covers_day(day):
            raise WorkspaceError("预算生效日超出所属期间", 400)
        if any(e.budget_id == bid and e.occurred_on > day for e in book.events):
            raise WorkspaceError("生效日早于该预算已有变动，请重新核对日期", 409)


def _same_proposal(prev, body, actor):
    if (prev.action, prev.actor, prev.proposal_id, prev.kind, prev.effective_on, prev.reference,
            prev.reason, prev.expected_budget_version) != (
            "propose", actor, body.proposal_id, body.kind, body.effective_on, body.reference,
            body.reason, body.expected_budget_version):
        return False
    if body.kind == "transfer":
        return (prev.from_budget_id == body.from_budget_id and prev.to_budget_id == body.to_budget_id
                and body.amount is not None and prev.amount.amount == Decimal(body.amount))
    return (prev.target_budget_id == body.target_budget_id and body.new_limit is not None
            and prev.new_limit is not None and prev.new_limit.amount == Decimal(body.new_limit))


@consistent_report
def get_rolling_budgets(space, *, as_of: date | None = None) -> dict[str, Any]:
    """按截止日分别展示原预算、在用预算、已执行、可用额度与待审批提案（禁父子叠加）。"""
    _company(space, "滚动预算管理")
    day = as_of or date.today()
    with space.db.transaction() as q:
        if space.actor:
            _current_treasury_access(q, space, "get_rolling_budgets")
        b_book = budget_app._load(q, space.owner)
        revs = _load_revisions(q, space.owner)
    summary = build_rolling_budget_summary(b_book, revs, as_of=day)
    summary["company"] = space.company
    summary["revision_version"] = len(revs)
    return summary


def propose_budget_revision(space, body: BudgetRevisionProposeRequest) -> dict[str, Any]:
    """提交滚动预算修订或同级调剂提案（审批前不改动 sg_budgets，拒绝跨范围与超可用额度提案）。"""
    _company(space, "滚动预算提案")
    if space.role not in ("operator", "solo"):
        raise WorkspaceError("仅经办岗可提交预算修订或调剂提案", 403)
    actor = space.actor or _actor(space, body.operator)

    with space.db.transaction() as q:
        _lock(q, space)
        if space.actor:
            _current_treasury_access(q, space, "post_budget_revision")
        b_book = budget_app._load(q, space.owner)
        revs = _load_revisions(q, space.owner)
        if body.idempotency_key:
            prev = next((e for e in revs if e.idempotency_key == body.idempotency_key), None)
            if prev is not None:
                if _same_proposal(prev, body, actor):
                    return {
                        "company": space.company,
                        "revision_version": len(revs),
                        "budget_version": b_book.version,
                        "duplicate": True,
                        "effective": False,
                        "event": prev.model_dump(mode="json"),
                    }
                raise WorkspaceError("幂等键已绑定其他预算修订提案", 409)
        if len(revs) != body.revision_version:
            raise WorkspaceError(f"预算修订台账版本已更新为 v{len(revs)}，请刷新后重试", 409)
        if b_book.version != body.expected_budget_version:
            raise WorkspaceError(f"预算台账版本已更新为 v{b_book.version}，请刷新后再提交提案", 409)
        if any(e.proposal_id == body.proposal_id for e in revs):
            raise WorkspaceError(f"提案编号 {body.proposal_id} 已存在，请使用唯一编号", 409)

        lines = b_book.lines()
        if body.kind == "transfer":
            if not body.from_budget_id or not body.to_budget_id or body.amount is None:
                raise WorkspaceError("预算调剂必须提供转出预算、转入预算与正数调剂金额", 400)
            if body.from_budget_id == body.to_budget_id:
                raise WorkspaceError("转出预算与转入预算不能相同", 400)
            if body.from_budget_id not in lines or body.to_budget_id not in lines:
                raise WorkspaceError("转出预算或转入预算不存在", 404)
            _revision_window(b_book, body.effective_on, body.from_budget_id, body.to_budget_id)
            src_line = lines[body.from_budget_id]
            dst_line = lines[body.to_budget_id]
            if src_line.scope_kind != dst_line.scope_kind:
                raise WorkspaceError(
                    f"禁止跨范围调剂（{src_line.scope_kind} -> {dst_line.scope_kind}），仅允许同级预算互调", 400
                )
            if src_line.scope_kind == "company":
                raise WorkspaceError("禁止对全企业总预算执行跨主体调剂，请使用年度/月度滚动修订", 400)
            if src_line.period != dst_line.period:
                raise WorkspaceError("禁止跨会计期间调剂预算", 400)
            if src_line.limit_amount.currency != dst_line.limit_amount.currency:
                raise WorkspaceError("禁止跨币种调剂预算", 400)
            amt = q2(Decimal(body.amount))
            if amt <= D0:
                raise WorkspaceError("调剂金额须为正数", 400)
            src_bal = b_book.balance(body.from_budget_id)
            if amt > src_bal.available_amount.amount:
                raise WorkspaceError(
                    f"调出金额 {amt:.2f} 超过源预算可用余额 {src_bal.available_amount.amount:.2f}", 409
                )
            if q2(src_bal.limit_amount.amount - amt) <= D0:
                raise WorkspaceError("调出后源预算总额不能为零或负数", 409)
            cur = src_line.limit_amount.currency
            ev = BudgetRevisionEvent(
                version=len(revs) + 1,
                proposal_id=body.proposal_id,
                kind="transfer",
                action="propose",
                effective_on=body.effective_on,
                expected_budget_version=body.expected_budget_version,
                from_budget_id=body.from_budget_id,
                to_budget_id=body.to_budget_id,
                amount=Money(amount=amt, currency=cur),
                actor=actor,
                reference=body.reference,
                reason=body.reason,
                idempotency_key=body.idempotency_key,
            )
        else:
            if not body.target_budget_id or body.new_limit is None:
                raise WorkspaceError("年度目标或月度滚动修订必须提供 target_budget_id 与 new_limit", 400)
            if body.target_budget_id not in lines:
                raise WorkspaceError(f"未找到目标预算 {body.target_budget_id}", 404)
            _revision_window(b_book, body.effective_on, body.target_budget_id)
            tgt_line = lines[body.target_budget_id]
            tgt_bal = b_book.balance(body.target_budget_id)
            new_lim = q2(Decimal(body.new_limit))
            if new_lim <= D0:
                raise WorkspaceError("新预算总额须为正数", 400)
            if new_lim < tgt_bal.utilized_amount.amount:
                raise WorkspaceError(
                    f"修订后总额 {new_lim:.2f} 低于当前已执行/预占额 {tgt_bal.utilized_amount.amount:.2f}", 409
                )
            cur = tgt_line.limit_amount.currency
            delta = q2(abs(new_lim - tgt_bal.limit_amount.amount))
            ev = BudgetRevisionEvent(
                version=len(revs) + 1,
                proposal_id=body.proposal_id,
                kind=body.kind,
                action="propose",
                effective_on=body.effective_on,
                expected_budget_version=body.expected_budget_version,
                target_budget_id=body.target_budget_id,
                amount=Money(amount=delta, currency=cur),
                new_limit=Money(amount=new_lim, currency=cur),
                actor=actor,
                reference=body.reference,
                reason=body.reason,
                idempotency_key=body.idempotency_key,
            )

        added = q(
            "INSERT INTO sg_budget_revisions(owner,version,body) VALUES (?,?,?) ON CONFLICT(owner,version) DO NOTHING",
            (space.owner, ev.version, ev.model_dump_json()),
        )
        if not added.rowcount:
            raise WorkspaceError("预算修订提案并发冲突，请刷新后重试", 409)

    return {
        "company": space.company,
        "revision_version": ev.version,
        "budget_version": b_book.version,
        "duplicate": False,
        "effective": False,
        "event": ev.model_dump(mode="json"),
    }


def decide_budget_revision(space, body: BudgetRevisionDecideRequest) -> dict[str, Any]:
    """审批或驳回滚动预算/调剂提案（禁止提案人自批；批准时在同一事务内原子写入 sg_budgets）。"""
    _company(space, "滚动预算审批")
    if space.role not in ("approver", "solo"):
        raise WorkspaceError("仅审批岗可审批或驳回预算修订提案", 403)
    actor = space.actor or _actor(space, body.reviewer)

    with space.db.transaction() as q:
        _lock(q, space)
        if space.actor:
            _current_treasury_access(q, space, "post_budget_revision_decide")
        b_book = budget_app._load(q, space.owner)
        revs = _load_revisions(q, space.owner)
        if body.idempotency_key:
            prev = next((e for e in revs if e.idempotency_key == body.idempotency_key), None)
            if prev is not None:
                if (prev.proposal_id == body.proposal_id and prev.action == body.action
                        and prev.actor == actor and prev.reference == body.reference
                        and prev.reason == body.reason and prev.expected_budget_version == body.expected_budget_version):
                    return {
                        "company": space.company,
                        "revision_version": len(revs),
                        "budget_version": b_book.version,
                        "duplicate": True,
                        "effective": prev.action == "approve",
                        "event": prev.model_dump(mode="json"),
                    }
                raise WorkspaceError("幂等键已绑定其他预算审批记录", 409)
        if len(revs) != body.revision_version:
            raise WorkspaceError(f"预算修订台账版本已更新为 v{len(revs)}，请刷新后重试", 409)

        state = replay_budget_revisions(revs)
        prop = state["by_id"].get(body.proposal_id)
        if prop is None:
            raise WorkspaceError(f"未找到预算修订提案 {body.proposal_id}", 404)
        if prop["status"] != "pending":
            raise WorkspaceError(f"提案 {body.proposal_id} 当前已处于 {prop['status']} 状态，禁止重复审批", 409)
        if actor == prop["proposer"]:
            raise WorkspaceError("提案人不得自批本人提交的预算修订/调剂提案", 403)

        orig_ev = next(e for e in revs if e.proposal_id == body.proposal_id and e.action == "propose")
        next_budget_ver = b_book.version

        if body.action == "approve":
            if b_book.version != body.expected_budget_version:
                raise WorkspaceError(
                    f"预算台账已更新为 v{b_book.version}（审批预期 v{body.expected_budget_version}），旧版本审批被拒绝",
                    409,
                )
            if orig_ev.expected_budget_version != b_book.version:
                raise WorkspaceError("提案所依据的预算版本已变化，请驳回后重新提交", 409)
            _revision_window(b_book, orig_ev.effective_on, *(
                (orig_ev.from_budget_id, orig_ev.to_budget_id) if orig_ev.kind == "transfer"
                else (orig_ev.target_budget_id,)))
            lines = b_book.lines()
            if orig_ev.kind == "transfer":
                assert orig_ev.from_budget_id and orig_ev.to_budget_id
                src_line = lines.get(orig_ev.from_budget_id)
                dst_line = lines.get(orig_ev.to_budget_id)
                if src_line is None or dst_line is None:
                    raise WorkspaceError("源预算或目标预算不存在", 404)
                src_bal = b_book.balance(orig_ev.from_budget_id)
                dst_bal = b_book.balance(orig_ev.to_budget_id)
                amt = orig_ev.amount.amount
                if amt > src_bal.available_amount.amount:
                    raise WorkspaceError(
                        f"审批复核失败：源预算可用余额 {src_bal.available_amount.amount:.2f} 不足调出 {amt:.2f}",
                        409,
                    )
                new_src_lim = q2(src_bal.limit_amount.amount - amt)
                new_dst_lim = q2(dst_bal.limit_amount.amount + amt)
                if new_src_lim <= D0:
                    raise WorkspaceError("调出后源预算总额不能为零或负数", 409)
                cur = src_line.limit_amount.currency
                new_src_line = src_line.model_copy(update={"limit_amount": Money(amount=new_src_lim, currency=cur)})
                new_dst_line = dst_line.model_copy(update={"limit_amount": Money(amount=new_dst_lim, currency=cur)})
                ev_out = BudgetEvent(
                    version=next_budget_ver + 1,
                    action="allocate",
                    budget_id=src_line.budget_id,
                    amount=new_src_line.limit_amount,
                    occurred_on=orig_ev.effective_on,
                    operator=actor,
                    reference=body.reference,
                    reason=f"批准调剂转出至 {dst_line.budget_id}（提案 {orig_ev.proposal_id}）",
                    source_budget_id=src_line.budget_id,
                    budget_line=new_src_line,
                )
                ev_in = BudgetEvent(
                    version=next_budget_ver + 2,
                    action="allocate",
                    budget_id=dst_line.budget_id,
                    amount=new_dst_line.limit_amount,
                    occurred_on=orig_ev.effective_on,
                    operator=actor,
                    reference=body.reference,
                    reason=f"批准调剂转入自 {src_line.budget_id}（提案 {orig_ev.proposal_id}）",
                    source_budget_id=src_line.budget_id,
                    budget_line=new_dst_line,
                )
                for bev in (ev_out, ev_in):
                    added_b = q(
                        "INSERT INTO sg_budgets(owner,version,body) VALUES (?,?,?) ON CONFLICT(owner,version) DO NOTHING",
                        (space.owner, bev.version, bev.model_dump_json()),
                    )
                    if not added_b.rowcount:
                        raise WorkspaceError("预算调剂生效并发冲突，请刷新后重试", 409)
                next_budget_ver += 2
            else:
                assert orig_ev.target_budget_id and orig_ev.new_limit is not None
                tgt_line = lines.get(orig_ev.target_budget_id)
                if tgt_line is None:
                    raise WorkspaceError(f"目标预算 {orig_ev.target_budget_id} 不存在", 404)
                tgt_bal = b_book.balance(orig_ev.target_budget_id)
                if orig_ev.new_limit.amount < tgt_bal.utilized_amount.amount:
                    raise WorkspaceError(
                        f"审批复核失败：修订总额 {orig_ev.new_limit.amount:.2f} 低于当前已占用 {tgt_bal.utilized_amount.amount:.2f}",
                        409,
                    )
                new_line = tgt_line.model_copy(update={"limit_amount": orig_ev.new_limit})
                bev = BudgetEvent(
                    version=next_budget_ver + 1,
                    action="allocate",
                    budget_id=tgt_line.budget_id,
                    amount=orig_ev.new_limit,
                    occurred_on=orig_ev.effective_on,
                    operator=actor,
                    reference=body.reference,
                    reason=f"批准预算滚动修订（{orig_ev.kind} · 提案 {orig_ev.proposal_id}）",
                    budget_line=new_line,
                )
                added_b = q(
                    "INSERT INTO sg_budgets(owner,version,body) VALUES (?,?,?) ON CONFLICT(owner,version) DO NOTHING",
                    (space.owner, bev.version, bev.model_dump_json()),
                )
                if not added_b.rowcount:
                    raise WorkspaceError("预算修订生效并发冲突，请刷新后重试", 409)
                next_budget_ver += 1

        dec_ev = BudgetRevisionEvent(
            version=len(revs) + 1,
            proposal_id=orig_ev.proposal_id,
            kind=orig_ev.kind,
            action=body.action,
            effective_on=orig_ev.effective_on,
            expected_budget_version=body.expected_budget_version,
            from_budget_id=orig_ev.from_budget_id,
            to_budget_id=orig_ev.to_budget_id,
            target_budget_id=orig_ev.target_budget_id,
            amount=orig_ev.amount,
            new_limit=orig_ev.new_limit,
            actor=actor,
            reference=body.reference,
            reason=body.reason,
            idempotency_key=body.idempotency_key,
        )
        added_r = q(
            "INSERT INTO sg_budget_revisions(owner,version,body) VALUES (?,?,?) ON CONFLICT(owner,version) DO NOTHING",
            (space.owner, dec_ev.version, dec_ev.model_dump_json()),
        )
        if not added_r.rowcount:
            raise WorkspaceError("预算审批并发冲突，请刷新后重试", 409)

    return {
        "company": space.company,
        "revision_version": dec_ev.version,
        "budget_version": next_budget_ver,
        "duplicate": False,
        "effective": body.action == "approve",
        "event": dec_ev.model_dump(mode="json"),
    }


# ---------------------------------------------------------------------------
# SG-71: Foreign Currency Open Exposure Recognition, Settlement & Valuation
# ---------------------------------------------------------------------------

def _current_treasury_access(q, space, operation: str) -> None:
    team.current(q, space)
    scopes.current(q, space, operation)


def _same_fx_request(prev: FxExposureEvent, body, actor: str) -> bool:
    if (prev.actor, prev.reference, prev.note) != (actor, body.reference, body.note):
        return False
    if "requested_rate_id" not in prev.model_fields_set:
        return body.pin_rate_id in (None, prev.applied_rate_id)
    return prev.requested_rate_id == body.pin_rate_id


@fx_precision()
def recognize_fx_exposure(space, body: FxExposureRecognizeRequest) -> dict[str, Any]:
    """登记外币未结敞口确认日原值（不可变保存，缺少有效汇率立即拦截）。"""
    _company(space, "外币敞口确认")
    if space.role not in ("cashier", "solo"):
        raise WorkspaceError("仅出纳岗可登记外币敞口确认", 403)
    f_amt, minor_units = _parse_currency_amount(body.foreign_amount, body.currency)
    actor = _actor(space, body.operator)

    with space.db.transaction() as q:
        _lock(q, space)
        _current_treasury_access(q, space, "post_fx_exposure")
        events = _load_exposures(q, space.owner)
        if body.idempotency_key:
            prev = next((e for e in events if e.idempotency_key == body.idempotency_key), None)
            if prev is not None:
                if (
                    prev.action == "recognize"
                    and prev.exposure_id == body.exposure_id
                    and prev.currency == body.currency
                    and prev.foreign_amount == f_amt
                    and prev.event_date == body.recognized_on
                    and prev.direction == body.direction
                    and prev.source_ref == body.source_ref
                    and prev.counterparty == body.counterparty
                    and _same_fx_request(prev, body, actor)
                ):
                    return {
                        "company": space.company,
                        "version": len(events),
                        "duplicate": True,
                        "auto_fx_settlement_triggered": False,
                        "auto_posted_to_gl": False,
                        "event": prev.model_dump(mode="json"),
                    }
                raise WorkspaceError("幂等键已绑定其他外币敞口事件", 409)
        if len(events) != body.version:
            raise WorkspaceError(f"外币敞口台账版本已更新为 v{len(events)}，请刷新后重试", 409)
        if any(e.exposure_id == body.exposure_id and e.action == "recognize" for e in events):
            raise WorkspaceError(f"外币敞口编号 {body.exposure_id} 已存在，禁止重复确认", 409)

        rate_book = fx_app._load_rates(q, space.owner)
        snap = _pick_rate(rate_book, body.currency, body.recognized_on, body.pin_rate_id)
        raw_exact = f_amt * snap.rate
        exact_8 = q8(raw_exact)
        cny_amt = q2(raw_exact)
        round_diff = q8(exact_8 - cny_amt)

        ev = FxExposureEvent(
            version=len(events) + 1,
            exposure_id=body.exposure_id,
            action="recognize",
            direction=body.direction,
            source_ref=body.source_ref,
            counterparty=body.counterparty,
            currency=body.currency,
            minor_units=minor_units,
            foreign_amount=f_amt,
            event_date=body.recognized_on,
            requested_rate_id=body.pin_rate_id,
            applied_rate_id=snap.rate_id,
            applied_rate=q6(snap.rate),
            rate_date=snap.rate_date,
            rate_source=snap.source,
            rate_source_version=snap.source_version,
            exact_cny=exact_8,
            cny_amount=cny_amt,
            rounding_diff_cny=round_diff,
            realized_fx_diff_cny=D0,
            actor=actor,
            reference=body.reference,
            note=body.note,
            idempotency_key=body.idempotency_key,
        )
        added = q(
            "INSERT INTO sg_fx_exposures(owner,version,body) VALUES (?,?,?) ON CONFLICT(owner,version) DO NOTHING",
            (space.owner, ev.version, ev.model_dump_json()),
        )
        if not added.rowcount:
            raise WorkspaceError("外币敞口登记并发冲突，请刷新后重试", 409)

    return {
        "company": space.company,
        "version": ev.version,
        "duplicate": False,
        "auto_fx_settlement_triggered": False,
        "auto_posted_to_gl": False,
        "event": ev.model_dump(mode="json"),
    }


@fx_precision()
def settle_fx_exposure(space, body: FxExposureSettleRequest) -> dict[str, Any]:
    """登记外币敞口部分或全额结算，计算已实现汇兑差额并永久保留原确认记录。"""
    _company(space, "外币敞口结算")
    if space.role not in ("cashier", "solo"):
        raise WorkspaceError("仅出纳岗可登记外币敞口结算", 403)
    actor = _actor(space, body.operator)

    with space.db.transaction() as q:
        _lock(q, space)
        _current_treasury_access(q, space, "post_fx_exposure_settle")
        events = _load_exposures(q, space.owner)
        rec = next((e for e in events if e.exposure_id == body.exposure_id and e.action == "recognize"), None)
        if rec is None:
            raise WorkspaceError(f"未找到外币敞口 {body.exposure_id}", 404)
        s_amt, minor_units = _parse_currency_amount(body.settled_foreign_amount, rec.currency)

        if body.idempotency_key:
            prev = next((e for e in events if e.idempotency_key == body.idempotency_key), None)
            if prev is not None:
                if (prev.action == "settle" and prev.exposure_id == body.exposure_id
                        and prev.foreign_amount == s_amt and prev.event_date == body.settled_on
                        and _same_fx_request(prev, body, actor)):
                    return {
                        "company": space.company,
                        "version": len(events),
                        "duplicate": True,
                        "auto_fx_settlement_triggered": False,
                        "auto_posted_to_gl": False,
                        "event": prev.model_dump(mode="json"),
                    }
                raise WorkspaceError("幂等键已绑定其他外币结算事件", 409)
        if len(events) != body.version:
            raise WorkspaceError(f"外币敞口台账版本已更新为 v{len(events)}，请刷新后重试", 409)
        if body.settled_on < rec.event_date:
            raise WorkspaceError(f"结算日期 {body.settled_on} 不能早于原敞口确认日 {rec.event_date}", 400)

        history = [e for e in events if e.exposure_id == rec.exposure_id and e.action == "settle"]
        remaining = rec.foreign_amount
        try:
            for ev, part, _ in replay_fx_book(rec, history):
                if body.settled_on < ev.event_date:
                    raise WorkspaceError("结算日期早于已入账结算，不能改写原分摊", 409)
                remaining = part.remaining_foreign
        except ValueError as exc:
            raise WorkspaceError(str(exc), 409) from exc
        if remaining == Decimal("0"):
            raise WorkspaceError(f"外币敞口 {body.exposure_id} 已全部结清", 409)
        if (remaining > 0 and s_amt < 0) or (remaining < 0 and s_amt > 0):
            raise WorkspaceError("结算金额符号必须与原未结敞口方向一致", 400)
        if abs(s_amt) > abs(remaining):
            raise WorkspaceError(f"结算外币额 {s_amt} 超过当前未结余额 {remaining}", 409)

        rate_book = fx_app._load_rates(q, space.owner)
        snap = _pick_rate(rate_book, rec.currency, body.settled_on, body.pin_rate_id)
        raw_exact = s_amt * snap.rate
        exact_8 = q8(raw_exact)
        settled_cny = q2(raw_exact)
        round_diff = q8(exact_8 - settled_cny)
        allocation = allocate_fx_book(remaining, s_amt, rec.currency, rec.applied_rate, settled_cny)

        ev = FxExposureEvent(
            version=len(events) + 1,
            exposure_id=rec.exposure_id,
            action="settle",
            direction=rec.direction,
            source_ref=rec.source_ref,
            counterparty=rec.counterparty,
            currency=rec.currency,
            minor_units=minor_units,
            foreign_amount=s_amt,
            event_date=body.settled_on,
            applied_rate_id=snap.rate_id,
            applied_rate=q6(snap.rate),
            rate_date=snap.rate_date,
            rate_source=snap.source,
            rate_source_version=snap.source_version,
            exact_cny=exact_8,
            cny_amount=settled_cny,
            rounding_diff_cny=round_diff,
            requested_rate_id=body.pin_rate_id,
            allocated_book_cny=allocation.allocated,
            book_rounding_adjustment_cny=allocation.adjustment,
            remaining_book_cny=allocation.remaining_book,
            realized_fx_diff_cny=allocation.realized,
            actor=actor,
            reference=body.reference,
            note=body.note,
            idempotency_key=body.idempotency_key,
        )
        added = q(
            "INSERT INTO sg_fx_exposures(owner,version,body) VALUES (?,?,?) ON CONFLICT(owner,version) DO NOTHING",
            (space.owner, ev.version, ev.model_dump_json()),
        )
        if not added.rowcount:
            raise WorkspaceError("外币敞口结算并发冲突，请刷新后重试", 409)

    return {
        "company": space.company,
        "version": ev.version,
        "duplicate": False,
        "auto_fx_settlement_triggered": False,
        "auto_posted_to_gl": False,
        "event": ev.model_dump(mode="json"),
    }


@consistent_report
def get_fx_exposures(
    space,
    *,
    as_of: date | None = None,
    pin_rate_ids: dict[str, str] | None = None,
) -> dict[str, Any]:
    """按截止日计算外币未结敞口期末估值与未实现汇兑变动（永不改写原确认值）。"""
    _company(space, "外币敞口估值")
    day = as_of or date.today()
    with space.db.transaction() as q:
        events = _load_exposures(q, space.owner)
        rate_book = fx_app._load_rates(q, space.owner)
    try:
        res = valuate_fx_exposures(
            company=space.company, as_of=day, events=events,
            rate_book=rate_book, pin_rate_ids=pin_rate_ids,
        )
    except ValueError as exc:
        raise WorkspaceError(str(exc), 409) from exc
    res["version"] = len(events)
    res["currency_minor_units"] = dict(CURRENCY_MINOR_UNITS)
    return res


# ---------------------------------------------------------------------------
# SG-72: 13-Week Rolling Cash Forecast & Historical Backtest
# ---------------------------------------------------------------------------

def _load_held_requests_in_tx(q, owner: str, as_of: date, upcoming_days: int):
    lrows = q("SELECT version,as_of,body FROM sg_ledgers WHERE owner=? ORDER BY version", (owner,)).fetchall()
    lhist = History(available=False)
    for _, row_day, body in lrows:
        if date.fromisoformat(row_day) <= as_of:
            lhist = History.model_validate_json(body)
    contracts = [
        r[0]
        for r in q("SELECT DISTINCT contract_no FROM sg_obligations WHERE owner=? ORDER BY contract_no", (owner,)).fetchall()
    ]
    ob_books = tuple(ob_app._load(q, owner, cno)[0] for cno in contracts)
    suppliers = [
        r[0]
        for r in q("SELECT DISTINCT supplier FROM sg_payees WHERE owner=? ORDER BY supplier", (owner,)).fetchall()
    ]
    p_books = tuple(payee_app._load(q, owner, sup) for sup in suppliers)
    b_book = budget_app._load(q, owner)
    reps: list[dict[str, Any]] = []
    for key, body in q(
        "SELECT id,body FROM sg_reports WHERE account=? AND mode='uploaded' ORDER BY created ASC,id ASC",
        (owner,),
    ).fetchall():
        try:
            data = json.loads(body)
        except Exception:  # noqa: BLE001
            continue
        # 严禁晚到审核报告渗入早期预测
        rep_day = data.get("as_of")
        if not rep_day or date.fromisoformat(rep_day) > as_of:
            continue
        data["report_id"] = key
        reps.append(data)
    cal = build_payment_calendar(
        as_of=as_of,
        upcoming_days=upcoming_days,
        ledger_history=lhist,
        obligation_books=ob_books,
        payee_books=p_books,
        budget_book=b_book if b_book.version > 0 else None,
        reports=reps,
    )
    return cal.held_requests


def _forecast_output(snapshot: FrozenWeeklyForecast):
    # 内部投影可能包含超出用户请求周数的单据引用。
    return snapshot.model_dump(mode="json", exclude={"frozen_projection"})


def _freeze_forecast(q, space, body, version, actor, anchor):
    """企业锁内首次读取。重放不再访问任何当前业务台账或报告。"""
    if anchor is None:
        day = body.forecast_as_of
        held = _load_held_requests_in_tx(q, space.owner, day, 13 * 7)
        source = build_13_week_forecast(
            version=version, forecast_as_of=day, horizon_weeks=13,
            account_book=tr_app._load_accounts(q, space.owner),
            transfer_book=tr_app._load_transfers(q, space.owner),
            cash_book=cf_app._load_book(q, space.owner),
            open_book=recon_app._load_open_items(q, space.owner),
            bank_book=recon_app._load_bank_entries(q, space.owner),
            alloc_book=recon_app._load_allocations(q, space.owner),
            ar_book=ar_app._load_book(q, space.owner),
            held_requests=held, company=space.company, actor=actor, reference=body.reference,
            note=body.note, idempotency_key=body.idempotency_key,
        )
        stamp = datetime.now(timezone.utc)
        basis = "captured" if day == stamp.astimezone().date() else "simulation"
        digest = hashlib.sha256(json.dumps(
            [h.model_dump(mode="json") for h in held], sort_keys=True, separators=(",", ":")
        ).encode()).hexdigest()
        source = source.model_copy(update={
            "knowledge_basis": "restated" if body.mode == "restated" else basis,
            "knowledge_version": version,
            "captured_at": stamp,
            "held_snapshot_sha256": digest,
        })
    else:
        source = anchor
    try:
        scenarios = project_weeks(source, body.horizon_weeks)
    except ValueError as exc:
        raise WorkspaceError(str(exc), 409) from exc
    keep_full = anchor is None and body.mode == "as_known" and body.horizon_weeks < 13
    return FrozenWeeklyForecast(
        version=version, forecast_as_of=body.forecast_as_of, horizon_weeks=body.horizon_weeks,
        opening_balance_cny=source.opening_balance_cny,
        frozen_disputed_ar_cny=source.frozen_disputed_ar_cny,
        frozen_held_requests_cny=source.frozen_held_requests_cny,
        frozen_source_versions=source.frozen_source_versions,
        knowledge_basis=source.knowledge_basis, knowledge_version=source.knowledge_version,
        captured_at=source.captured_at, held_snapshot_sha256=source.held_snapshot_sha256,
        scenarios=scenarios, frozen_projection=source.scenarios if keep_full else None,
        actor=actor, reference=body.reference, note=body.note, idempotency_key=body.idempotency_key,
    )


def create_weekly_forecast(space, body: WeeklyForecastCreateRequest) -> dict[str, Any]:
    """按 forecast_as_of 冻结全部可知信息并不可变保存 13 周预测快照。"""
    _company(space, "13周滚动现金预测")
    if space.role not in ("cashier", "solo"):
        raise WorkspaceError("仅出纳岗可生成并冻结 13 周滚动现金预测快照", 403)
    actor = _actor(space, body.operator)

    with space.db.transaction() as q:
        _lock(q, space)
        _current_treasury_access(q, space, "post_weekly_forecast")
        if body.horizon_weeks > 13 or body.forecast_as_of > date.max - timedelta(days=90):
            raise WorkspaceError("预测期限须为 1 至 13 周，起始日须能覆盖完整 13 周", 400)
        existing = _load_forecasts(q, space.owner)
        if body.idempotency_key:
            prev = next((f for f in existing if f.idempotency_key == body.idempotency_key), None)
            if prev is not None:
                if (prev.forecast_as_of == body.forecast_as_of and prev.horizon_weeks == body.horizon_weeks
                        and (prev.knowledge_basis == "restated") == (body.mode == "restated")
                        and (prev.actor, prev.note, prev.reference) == (actor, body.note, body.reference)):
                    return {
                        "company": space.company,
                        "version": len(existing),
                        "duplicate": True,
                        "forecast": _forecast_output(prev),
                    }
                raise WorkspaceError("幂等键已绑定其他滚动现金预测快照", 409)
        if len(existing) != body.version:
            raise WorkspaceError(f"滚动预测台账版本已更新为 v{len(existing)}，请刷新后重试", 409)

        anchor = None
        if body.mode == "as_known":
            anchor = next((f for f in existing if f.forecast_as_of == body.forecast_as_of
                           and f.knowledge_basis != "restated"), None)
        snap = _freeze_forecast(q, space, body, len(existing) + 1, actor, anchor)
        added = q(
            "INSERT INTO sg_rolling_forecasts(owner,version,body) VALUES (?,?,?) ON CONFLICT(owner,version) DO NOTHING",
            (space.owner, snap.version, snap.model_dump_json()),
        )
        if not added.rowcount:
            raise WorkspaceError("滚动预测快照并发冲突，请刷新后重试", 409)

    return {
        "company": space.company,
        "version": snap.version,
        "duplicate": False,
        "forecast": _forecast_output(snap),
    }


@consistent_report
def list_weekly_forecasts(space, *, version: int | None = None) -> dict[str, Any]:
    """查询不可变历史冻结的 13 周滚动预测快照（历史版本永不被当前状态覆盖）。"""
    _company(space, "13周滚动现金预测")
    with space.db.transaction() as q:
        items = _load_forecasts(q, space.owner)
    if version is not None:
        hit = next((f for f in items if f.version == version), None)
        if hit is None:
            raise WorkspaceError(f"未找到滚动现金预测版本 v{version}", 404)
        return {
            "company": space.company,
            "version": len(items),
            "forecast": _forecast_output(hit),
        }
    return {
        "company": space.company,
        "version": len(items),
        "forecasts": [_forecast_output(f) for f in items],
    }


@consistent_report
def backtest_weekly_forecast_view(space, body: WeeklyForecastBacktestRequest) -> dict[str, Any]:
    """对历史冻结预测执行只读回测：有后验样本报按周误差与缺口漏/误报，无后验样本仅报情景差额。"""
    _company(space, "滚动现金预测回测")
    with space.db.transaction() as q:
        items = _load_forecasts(q, space.owner)
        hit = next((f for f in items if f.version == body.forecast_version), None)
        if hit is None:
            raise WorkspaceError(f"未找到滚动现金预测版本 v{body.forecast_version}", 404)

        actuals: dict[int, Decimal] = {}
        if body.actual_weekly_endings and body.derive_from_bank_as_of is not None:
            raise WorkspaceError("回测实际余额与按流水推算只能选一项", 400)
        if body.actual_weekly_endings:
            for k, v in body.actual_weekly_endings.items():
                try:
                    wk = int(k)
                    amt = Decimal(v)
                    if str(wk) != k or amt != q2(amt):
                        raise ValueError("回测周次或人民币精度无效")
                except (ValueError, InvalidOperation) as exc:
                    raise WorkspaceError(f"回测实际余额参数无效：{k}={v}", 400) from exc
                if not 1 <= wk <= hit.horizon_weeks:
                    raise WorkspaceError(f"回测周次 {wk} 超出预测期 1..{hit.horizon_weeks}", 400)
                actuals[wk] = q2(amt)
        elif (body.derive_from_bank_as_of is not None
              and hit.knowledge_basis in ("captured", "simulation")):
            a_book = tr_app._load_accounts(q, space.owner)
            t_book = tr_app._load_transfers(q, space.owner)
            c_book = cf_app._load_book(q, space.owner)
            b_book = recon_app._load_bank_entries(q, space.owner)
            exp_weeks = hit.scenarios["expected"].weeks
            through = min(body.derive_from_bank_as_of, date.today())
            # 没有新增有效人民币流水的周，沿用期初余额不能充当后验观测。
            days = {e.booked_on for e in b_book.matchable_entries()
                    if e.amount.currency == "CNY" and hit.forecast_as_of < e.booked_on <= through}
            for b in exp_weeks:
                if b.week_end <= through and any(b.week_start <= day <= b.week_end for day in days):
                    bal = build_multi_account_balances(
                        company=space.company,
                        as_of=b.week_end,
                        account_book=a_book,
                        transfer_book=t_book.through(b.week_end),
                        cash_book=c_book,
                        bank_book=b_book.through(b.week_end),
                    )
                    actuals[b.week_index] = bal.cny_only_total_balance

    res = backtest_weekly_forecast(hit, scenario=body.scenario, actual_weekly_endings=actuals or None)
    res["company"] = space.company
    return res


__all__ = [
    "BudgetRevisionDecideRequest",
    "BudgetRevisionProposeRequest",
    "DDL",
    "FxExposureRecognizeRequest",
    "FxExposureSettleRequest",
    "WeeklyForecastBacktestRequest",
    "WeeklyForecastCreateRequest",
    "backtest_weekly_forecast_view",
    "create_weekly_forecast",
    "decide_budget_revision",
    "get_fx_exposures",
    "get_rolling_budgets",
    "list_weekly_forecasts",
    "propose_budget_revision",
    "recognize_fx_exposure",
    "settle_fx_exposure",
]
