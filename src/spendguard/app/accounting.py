"""F 批（SG-62 至 SG-65）：独立合成账套、科目、期间、期初、凭证与冲销持久化服务。

硬约束：
1. 严格按企业 owner 隔离；新增 3 张不可变追加表 sg_gl_ledgers / sg_gl_openings / sg_gl_vouchers。
2. 合成账套默认关闭（enabled=False），与旧付款台账/月结底稿彻底分离。
3. 核算能力（prepare_voucher / review_voucher / post_voucher / close_period / confirm_opening）
   必须经显式授权，绝不复用五岗审批角色或付款批准授权；无核算授权的管理员不得过账。
4. 全程使用单事务内 PostgreSQL FOR UPDATE 串行化写入，无 SQLite 嵌套锁死，支持幂等与乐观锁。
"""
from __future__ import annotations

from datetime import date
from hashlib import sha256
from decimal import Decimal, InvalidOperation
import secrets
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from ..contracts.accounting import (
    AccountCategory,
    AccountingCapability,
    AccountingDim,
    GLAccount,
    GLActorGrant,
    GLLedgerEvent,
    GLLedgerState,
    GLOpeningEvent,
    GLOpeningLine,
    GLPeriod,
    GLVoucherEvent,
    GLVoucherLine,
    GLVoucherRecord,
    NormalSide,
    PeriodStatus,
    VoucherCorrectionKind,
)
from ..contracts.money import Money, q2
from ..match.accounting import (
    bind_reversal_lines,
    build_ledger_replay,
    build_trial_balance,
    detect_account_cycle,
    find_overlapping_period,
    replay_ledger_state,
    replay_openings,
    replay_vouchers,
    validate_opening_lines,
    validate_voucher_lines,
)
from . import scopes, team
from .report_snapshot import consistent_report
from .workspace import WorkspaceError

DDL = (
    """CREATE TABLE IF NOT EXISTS sg_gl_ledgers (
        owner TEXT NOT NULL REFERENCES sg_accounts(id),
        ledger_id TEXT NOT NULL,
        version INTEGER NOT NULL,
        body TEXT NOT NULL,
        PRIMARY KEY(owner, ledger_id, version))""",
    """CREATE TABLE IF NOT EXISTS sg_gl_openings (
        owner TEXT NOT NULL REFERENCES sg_accounts(id),
        ledger_id TEXT NOT NULL,
        version INTEGER NOT NULL,
        body TEXT NOT NULL,
        PRIMARY KEY(owner, ledger_id, version))""",
    """CREATE TABLE IF NOT EXISTS sg_gl_vouchers (
        owner TEXT NOT NULL REFERENCES sg_accounts(id),
        ledger_id TEXT NOT NULL,
        version INTEGER NOT NULL,
        body TEXT NOT NULL,
        PRIMARY KEY(owner, ledger_id, version))""",
)

IdStr = Annotated[str, Field(min_length=1, max_length=64)]
RefStr = Annotated[str, Field(min_length=1, max_length=80)]
PeriodStr = Annotated[str, Field(pattern=r"^\d{4}-\d{2}$")]
CodeStr = Annotated[str, Field(pattern=r"^[0-9]{4,16}(?:\.[0-9]{2,6})*$")]
AmountStr = Annotated[str, Field(pattern=r"^[0-9]{1,16}(?:\.[0-9]{1,2})?$")]
D0 = Decimal("0.00")


# ---------------------------------------------------------------------------
# Request Models (strict, extra="forbid", zero float)
# ---------------------------------------------------------------------------

class LedgerCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    ledger_id: IdStr
    name: str = Field(min_length=1, max_length=120)
    base_currency: Literal["CNY"] = "CNY"
    enabled: bool = False
    reference: RefStr
    note: str = Field(default="", max_length=300)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


class LedgerToggleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    ledger_id: IdStr
    version: int = Field(ge=1, strict=True)
    enabled: bool
    reference: RefStr
    note: str = Field(default="", max_length=300)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


class AccountUpsertRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    ledger_id: IdStr
    version: int = Field(ge=1, strict=True)
    code: CodeStr
    name: str = Field(min_length=1, max_length=100)
    category: AccountCategory
    normal_side: NormalSide
    parent_code: CodeStr | None = None
    required_dims: tuple[AccountingDim, ...] = ()
    active: bool = True
    is_update: bool = False
    reference: RefStr
    note: str = Field(default="", max_length=300)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


class PeriodAddRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    ledger_id: IdStr
    version: int = Field(ge=1, strict=True)
    period: PeriodStr
    start_date: date
    end_date: date
    reference: RefStr
    note: str = Field(default="", max_length=300)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


class PeriodStatusRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    ledger_id: IdStr
    version: int = Field(ge=1, strict=True)
    period: PeriodStr
    status: PeriodStatus
    reference: RefStr
    note: str = Field(default="", max_length=300)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


class AccountingGrantRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    ledger_id: IdStr
    version: int = Field(ge=1, strict=True)
    actor: IdStr
    capabilities: tuple[AccountingCapability, ...] = ()
    active: bool = True
    reference: RefStr
    note: str = Field(default="", max_length=300)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


class OpeningLineInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    account_code: CodeStr
    side: NormalSide
    amount: AmountStr
    counterparty: str | None = Field(default=None, min_length=1, max_length=120)
    department: str | None = Field(default=None, min_length=1, max_length=80)
    project: str | None = Field(default=None, min_length=1, max_length=80)
    note: str = Field(default="", max_length=200)


class OpeningPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    ledger_id: IdStr
    period: PeriodStr
    as_of: date
    lines: tuple[OpeningLineInput, ...] = Field(min_length=1, max_length=500)


class OpeningSubmitRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    ledger_id: IdStr
    opening_version: int = Field(ge=0, strict=True)
    period: PeriodStr
    as_of: date
    batch_id: RefStr
    lines: tuple[OpeningLineInput, ...] = Field(min_length=1, max_length=500)
    reference: RefStr
    note: str = Field(default="", max_length=300)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


class OpeningConfirmRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    ledger_id: IdStr
    opening_version: int = Field(ge=1, strict=True)
    opening_id: IdStr
    expected_digest: str = Field(min_length=16, max_length=64)
    reference: RefStr
    note: str = Field(default="", max_length=300)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


class VoucherLineInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    line_no: int = Field(ge=1, le=500, strict=True)
    original_line_no: int | None = Field(default=None, ge=1, le=500, strict=True)
    account_code: CodeStr
    debit: AmountStr = "0.00"
    credit: AmountStr = "0.00"
    counterparty: str | None = Field(default=None, min_length=1, max_length=120)
    department: str | None = Field(default=None, min_length=1, max_length=80)
    project: str | None = Field(default=None, min_length=1, max_length=80)
    summary: str = Field(min_length=1, max_length=200)


class VoucherDraftRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    ledger_id: IdStr
    voucher_version: int = Field(ge=0, strict=True)
    coa_version: int = Field(ge=1, strict=True)
    period: PeriodStr
    voucher_date: date
    source_event_key: str = Field(min_length=1, max_length=128)
    source_version: str = Field(min_length=1, max_length=128)
    lines: tuple[VoucherLineInput, ...] = Field(min_length=2, max_length=200)
    reference: RefStr
    note: str = Field(default="", max_length=400)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


class VoucherReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    ledger_id: IdStr
    voucher_version: int = Field(ge=1, strict=True)
    voucher_id: IdStr
    action: Literal["approve", "reject"]
    reference: RefStr
    note: str = Field(default="", max_length=400)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


class VoucherPostRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    ledger_id: IdStr
    voucher_version: int = Field(ge=1, strict=True)
    voucher_id: IdStr
    reference: RefStr
    note: str = Field(default="", max_length=400)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


class VoucherReverseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    ledger_id: IdStr
    voucher_version: int = Field(ge=1, strict=True)
    coa_version: int = Field(ge=1, strict=True)
    reverses_voucher_id: IdStr
    correction_kind: Literal["reversal", "partial_reversal", "replacement"] = "reversal"
    period: PeriodStr
    voucher_date: date
    source_event_key: str = Field(min_length=1, max_length=128)
    source_version: str = Field(min_length=1, max_length=128)
    lines: tuple[VoucherLineInput, ...] | None = None
    reference: RefStr
    note: str = Field(min_length=1, max_length=400)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


# ---------------------------------------------------------------------------
# Internal Helpers
# ---------------------------------------------------------------------------

def _company(space) -> None:
    if not space.company:
        raise WorkspaceError("合成账套与总账凭证功能仅限已登录企业", 403)


def _actor(space) -> str:
    return space.actor or space.owner


def _lock(q, space) -> None:
    if space.db.url:
        q("SELECT id FROM sg_accounts WHERE id=? FOR UPDATE", (space.owner,)).fetchone()


def _load_ledger_events(q, owner: str, ledger_id: str) -> list[GLLedgerEvent]:
    rows = q(
        "SELECT version,body FROM sg_gl_ledgers WHERE owner=? AND ledger_id=? ORDER BY version",
        (owner, ledger_id),
    ).fetchall()
    return [GLLedgerEvent.model_validate_json(b) for _, b in rows]


def _require_ledger(q, owner: str, ledger_id: str) -> tuple[GLLedgerState, list[GLLedgerEvent]]:
    events = _load_ledger_events(q, owner, ledger_id)
    state = replay_ledger_state(events)
    if state is None:
        raise WorkspaceError(f"未找到合成账套 {ledger_id}", 404)
    return state, events


def _load_opening_events(q, owner: str, ledger_id: str) -> list[GLOpeningEvent]:
    rows = q(
        "SELECT version,body FROM sg_gl_openings WHERE owner=? AND ledger_id=? ORDER BY version",
        (owner, ledger_id),
    ).fetchall()
    return [GLOpeningEvent.model_validate_json(b) for _, b in rows]


def _load_voucher_events(q, owner: str, ledger_id: str) -> list[GLVoucherEvent]:
    rows = q(
        "SELECT version,body FROM sg_gl_vouchers WHERE owner=? AND ledger_id=? ORDER BY version",
        (owner, ledger_id),
    ).fetchall()
    return [GLVoucherEvent.model_validate_json(b) for _, b in rows]


def _require_capability(q, state: GLLedgerState, space, *caps: AccountingCapability,
                        signer: str | None = None) -> None:
    """Apply the same membership, scope and grant version checks to every accounting action."""
    actor = signer if signer is not None else _actor(space)
    cap = next((c for c in caps if state.has_capability(actor, c)), None)
    if cap is None:
        raise WorkspaceError(f"成员缺少账套 {state.ledger_id} 的核算专项授权（{' / '.join(caps)}）", 403)
    _require_voucher_actor(q, space, state, cap, signer=signer)


def _require_voucher_actor(q, space, state: GLLedgerState, capability: AccountingCapability,
                           *, signer: str | None = None) -> None:
    """在同一企业事务内复核本次操作者或先前签署人，兼顾直接服务调用。"""
    actor = _actor(space) if signer is None else signer
    if not state.has_capability(actor, capability):
        raise WorkspaceError(f"成员缺少账套 {state.ledger_id} 的核算专项授权（{capability}）", 403)
    row = q("SELECT role,version FROM sg_members WHERE owner=? AND actor=? AND active=1",
            (space.owner, actor)).fetchone()
    if not row or (signer is None and row != (space.role, space.member_version)):
        raise WorkspaceError("凭证参与人已停用或身份变更，请重新核对授权", 403)
    role, version = row
    grant = state.grants[actor]
    # 旧授权无成员版本时，只能沿用从未变更的初始成员身份。
    if (grant.member_version or 1) != version:
        raise WorkspaceError("成员版本已变更，须由管理员重新授予核算能力", 403)
    if role == "solo" and capability in ("review_voucher", "post_voucher"):
        raise WorkspaceError("独立账号仅可制单，复核与过账须由独立成员执行", 403)
    rights = scopes.access(scopes.policy(q, space.owner), actor, version)
    if not rights.enterprise or (signer is None and space.access is not None and rights != space.access):
        raise WorkspaceError("凭证参与人的企业数据权限已变更或不足", 403)


def _parse_opening_lines(raw_lines: tuple[OpeningLineInput, ...]) -> tuple[GLOpeningLine, ...]:
    out: list[GLOpeningLine] = []
    for ln in raw_lines:
        try:
            amt = q2(Decimal(ln.amount))
            out.append(
                GLOpeningLine(
                    account_code=ln.account_code,
                    side=ln.side,
                    amount=Money(amount=amt, currency="CNY"),
                    counterparty=ln.counterparty,
                    department=ln.department,
                    project=ln.project,
                    note=ln.note,
                )
            )
        except (ValueError, InvalidOperation) as exc:
            raise WorkspaceError(f"期初行参数无效：{exc}", 400) from exc
    return tuple(out)


def _parse_voucher_lines(raw_lines: tuple[VoucherLineInput, ...]) -> tuple[GLVoucherLine, ...]:
    out: list[GLVoucherLine] = []
    for ln in raw_lines:
        try:
            out.append(
                GLVoucherLine(
                    line_no=ln.line_no,
                    original_line_no=ln.original_line_no,
                    account_code=ln.account_code,
                    debit=Decimal(ln.debit),
                    credit=Decimal(ln.credit),
                    currency="CNY",
                    counterparty=ln.counterparty,
                    department=ln.department,
                    project=ln.project,
                    summary=ln.summary,
                )
            )
        except (ValueError, InvalidOperation) as exc:
            raise WorkspaceError(f"凭证分录无效：{exc}", 400) from exc
    return tuple(out)


def _insert_ledger_event(q, owner: str, ev: GLLedgerEvent) -> None:
    added = q(
        "INSERT INTO sg_gl_ledgers(owner,ledger_id,version,body) VALUES (?,?,?,?) "
        "ON CONFLICT(owner,ledger_id,version) DO NOTHING",
        (owner, ev.ledger_id, ev.version, ev.model_dump_json()),
    )
    if not added.rowcount:
        raise WorkspaceError("账套配置并发冲突，请刷新后重试", 409)


def _insert_opening_event(q, owner: str, ev: GLOpeningEvent) -> None:
    added = q(
        "INSERT INTO sg_gl_openings(owner,ledger_id,version,body) VALUES (?,?,?,?) "
        "ON CONFLICT(owner,ledger_id,version) DO NOTHING",
        (owner, ev.ledger_id, ev.version, ev.model_dump_json()),
    )
    if not added.rowcount:
        raise WorkspaceError("期初余额并发冲突，请刷新后重试", 409)


def _insert_voucher_event(q, owner: str, ev: GLVoucherEvent) -> None:
    added = q(
        "INSERT INTO sg_gl_vouchers(owner,ledger_id,version,body) VALUES (?,?,?,?) "
        "ON CONFLICT(owner,ledger_id,version) DO NOTHING",
        (owner, ev.ledger_id, ev.version, ev.model_dump_json()),
    )
    if not added.rowcount:
        raise WorkspaceError("凭证台账并发冲突，请刷新后重试", 409)


# ---------------------------------------------------------------------------
# SG-62: Ledgers, Chart of Accounts, Periods, Accounting Grants
# ---------------------------------------------------------------------------

def list_ledgers(space, *, ledger_id: str | None = None) -> dict[str, Any]:
    """查看本企业全部合成账套状态（默认无任何自动建账，与旧付款台账隔离）。"""
    _company(space)
    with space.db.transaction() as q:
        if space.actor:
            team.current(q, space)
        scopes.current(q, space, "get_gl_ledgers")
        if ledger_id:
            ids = [ledger_id]
        else:
            ids = [
                r[0]
                for r in q(
                    "SELECT DISTINCT ledger_id FROM sg_gl_ledgers WHERE owner=? ORDER BY ledger_id",
                    (space.owner,),
                ).fetchall()
            ]
        items: list[dict[str, Any]] = []
        for lid in ids:
            evs = _load_ledger_events(q, space.owner, lid)
            st = replay_ledger_state(evs)
            if st is not None:
                item = st.model_dump(mode="json")
                grant = st.grants.get(_actor(space))
                caps = grant.capabilities if (grant and grant.active and
                        (grant.member_version or 1) == space.member_version) else ()
                item["current_capabilities"] = list(caps)
                if ledger_id and {"prepare_voucher", "confirm_opening", "review_voucher"}.intersection(caps):
                    events = _load_opening_events(q, space.owner, lid)
                    view = replay_openings(events)
                    confirmed = view["confirmed"] is not None
                    item["opening_review"] = {
                        "version": events[-1].version if events else 0,
                        "confirmed": confirmed,
                        "pending": [] if confirmed else [
                            e.model_dump(mode="json", exclude={"idempotency_key", "event_id"})
                            for e in view["pending"].values()
                        ],
                    }
                items.append(item)
    if ledger_id and not items:
        raise WorkspaceError(f"未找到合成账套 {ledger_id}", 404)
    return {
        "company": space.company,
        "synthetic_accounting_default_enabled": False,
        "ledgers": items,
    }


def create_ledger(space, body: LedgerCreateRequest) -> dict[str, Any]:
    """创建独立合成账套（默认关闭 enabled=False，仅管理员可建账）。"""
    _company(space)
    if space.role not in ("admin", "solo"):
        raise WorkspaceError("仅管理员可创建合成账套", 403)
    with space.db.transaction() as q:
        _lock(q, space)
        existing = _load_ledger_events(q, space.owner, body.ledger_id)
        if body.idempotency_key:
            prev = next((e for e in existing if e.idempotency_key == body.idempotency_key), None)
            if prev is not None:
                if prev.action == "create_ledger" and prev.name == body.name and prev.reference == body.reference:
                    return {"duplicate": True, "ledger": replay_ledger_state(existing).model_dump(mode="json")}
                raise WorkspaceError("幂等键已绑定其他账套创建操作", 409)
        if existing:
            raise WorkspaceError(f"合成账套 {body.ledger_id} 已存在", 409)
        ev = GLLedgerEvent(
            version=1,
            ledger_id=body.ledger_id,
            action="create_ledger",
            name=body.name,
            base_currency=body.base_currency,
            enabled=body.enabled,
            operator=_actor(space),
            reference=body.reference,
            note=body.note or "创建独立合成账套（默认关闭，不自动同步旧台账）",
            idempotency_key=body.idempotency_key,
        )
        _insert_ledger_event(q, space.owner, ev)
        state = replay_ledger_state([ev])
    return {"duplicate": False, "ledger": state.model_dump(mode="json")}


def toggle_ledger(space, body: LedgerToggleRequest) -> dict[str, Any]:
    """显式启用或关闭合成账套过账入口（关闭后保留已过账记录与只读查询，便于随时回退）。"""
    _company(space)
    if space.role not in ("admin", "solo"):
        raise WorkspaceError("仅管理员可启停合成账套", 403)
    with space.db.transaction() as q:
        _lock(q, space)
        state, events = _require_ledger(q, space.owner, body.ledger_id)
        if body.idempotency_key:
            prev = next((e for e in events if e.idempotency_key == body.idempotency_key), None)
            if prev is not None:
                if prev.action == "set_enabled" and prev.enabled == body.enabled and prev.reference == body.reference:
                    return {"duplicate": True, "ledger": state.model_dump(mode="json")}
                raise WorkspaceError("幂等键已绑定其他账套启停操作", 409)
        if state.version != body.version:
            raise WorkspaceError("账套版本已更新，请刷新后重试", 409)
        ev = GLLedgerEvent(
            version=state.version + 1,
            ledger_id=body.ledger_id,
            action="set_enabled",
            enabled=body.enabled,
            operator=_actor(space),
            reference=body.reference,
            note=body.note,
            idempotency_key=body.idempotency_key,
        )
        _insert_ledger_event(q, space.owner, ev)
        new_state = replay_ledger_state([*events, ev])
    return {"duplicate": False, "ledger": new_state.model_dump(mode="json")}


def upsert_account(space, body: AccountUpsertRequest) -> dict[str, Any]:
    """新增或更新科目：严格拒绝重复编码、跨账套父级引用、科目层级循环及擅改方向。"""
    _company(space)
    if space.role not in ("admin", "solo"):
        raise WorkspaceError("仅管理员可维护合成账套科目表", 403)
    with space.db.transaction() as q:
        _lock(q, space)
        state, events = _require_ledger(q, space.owner, body.ledger_id)
        if body.idempotency_key:
            prev = next((e for e in events if e.idempotency_key == body.idempotency_key), None)
            if prev is not None:
                if prev.action == "upsert_account" and prev.account and prev.account.code == body.code and prev.reference == body.reference:
                    return {"duplicate": True, "ledger": state.model_dump(mode="json")}
                raise WorkspaceError("幂等键已绑定其他科目维护操作", 409)
        if state.version != body.version:
            raise WorkspaceError("账套版本已更新，请刷新后重试", 409)
        existing_acc = state.accounts.get(body.code)
        if not body.is_update and existing_acc is not None:
            raise WorkspaceError(f"科目编码 {body.code} 已存在，禁止重复创建", 409)
        if body.is_update and existing_acc is None:
            raise WorkspaceError(f"科目编码 {body.code} 不存在，无法更新", 404)
        if existing_acc is not None:
            if existing_acc.category != body.category or existing_acc.normal_side != body.normal_side:
                raise WorkspaceError("已有科目禁止修改类别或余额方向", 409)
        if body.parent_code is not None:
            if body.parent_code == body.code:
                raise WorkspaceError("科目上级编码不能指向自身（科目循环）", 400)
            if body.parent_code not in state.accounts:
                raise WorkspaceError(f"上级科目 {body.parent_code} 不属于本账套 {body.ledger_id}（禁止跨账套引用）", 404)
            if detect_account_cycle(state.accounts, body.code, body.parent_code):
                raise WorkspaceError(f"科目 {body.code} -> {body.parent_code} 构成科目层级循环，已拒绝", 400)

        acc_ver = (existing_acc.version + 1) if existing_acc else 1
        acc = GLAccount(
            code=body.code,
            name=body.name,
            category=body.category,
            normal_side=body.normal_side,
            parent_code=body.parent_code,
            required_dims=tuple(dict.fromkeys(body.required_dims)),
            active=body.active,
            version=acc_ver,
        )
        ev = GLLedgerEvent(
            version=state.version + 1,
            ledger_id=body.ledger_id,
            action="upsert_account",
            account=acc,
            operator=_actor(space),
            reference=body.reference,
            note=body.note,
            idempotency_key=body.idempotency_key,
        )
        _insert_ledger_event(q, space.owner, ev)
        new_state = replay_ledger_state([*events, ev])
    return {"duplicate": False, "ledger": new_state.model_dump(mode="json")}


def add_period(space, body: PeriodAddRequest) -> dict[str, Any]:
    """登记会计期间，严格拒绝重复期间与任何日期交叠。"""
    _company(space)
    if space.role not in ("admin", "solo"):
        raise WorkspaceError("仅管理员可维护会计期间", 403)
    try:
        per = GLPeriod(period=body.period, start_date=body.start_date, end_date=body.end_date, status="open")
    except ValueError as exc:
        raise WorkspaceError(str(exc), 400) from exc
    with space.db.transaction() as q:
        _lock(q, space)
        state, events = _require_ledger(q, space.owner, body.ledger_id)
        if body.idempotency_key:
            prev = next((e for e in events if e.idempotency_key == body.idempotency_key), None)
            if prev is not None:
                if prev.action == "add_period" and prev.period and prev.period.period == body.period and prev.reference == body.reference:
                    return {"duplicate": True, "ledger": state.model_dump(mode="json")}
                raise WorkspaceError("幂等键已绑定其他期间创建操作", 409)
        if state.version != body.version:
            raise WorkspaceError("账套版本已更新，请刷新后重试", 409)
        overlap = find_overlapping_period(state.periods, per)
        if overlap is not None:
            raise WorkspaceError(
                f"期间 {per.period}（{per.start_date}..{per.end_date}）与已有期间 "
                f"{overlap.period}（{overlap.start_date}..{overlap.end_date}）存在重名或日期交叠",
                409,
            )
        ev = GLLedgerEvent(
            version=state.version + 1,
            ledger_id=body.ledger_id,
            action="add_period",
            period=per,
            operator=_actor(space),
            reference=body.reference,
            note=body.note,
            idempotency_key=body.idempotency_key,
        )
        _insert_ledger_event(q, space.owner, ev)
        new_state = replay_ledger_state([*events, ev])
    return {"duplicate": False, "ledger": new_state.model_dump(mode="json")}


def set_period_status(space, body: PeriodStatusRequest) -> dict[str, Any]:
    """开启或关闭会计期间（强制要求显式 close_period 核算授权）。"""
    _company(space)
    with space.db.transaction() as q:
        _lock(q, space)
        state, events = _require_ledger(q, space.owner, body.ledger_id)
        _require_capability(q, state, space, "close_period")
        # 兼容入口与正式关期使用同一条不可变事件链。
        from dataclasses import replace
        from . import gl_reporting
        from .report_snapshot import _BoundTransaction

        history = gl_reporting._load_lock_events(q, space.owner, body.ledger_id)
        if body.idempotency_key:
            prior = next((e for e in history if e.idempotency_key == body.idempotency_key), None)
            if prior is not None:
                expected = "lock" if body.status == "closed" else "reopen"
                if (prior.action == expected and prior.period == body.period
                        and prior.actor == _actor(space) and prior.reference == body.reference
                        and (prior.reason == body.note or (expected == "lock" and not body.note))):
                    return {"duplicate": True, "ledger": state.model_dump(mode="json")}
                raise WorkspaceError("幂等键已绑定其他期间操作", 409)
            prev = next((e for e in events if e.idempotency_key == body.idempotency_key), None)
            if prev is not None:
                if prev.action == "set_period_status" and prev.period_key == body.period and prev.period_status == body.status:
                    return {"duplicate": True, "ledger": state.model_dump(mode="json")}
                raise WorkspaceError("幂等键已绑定其他期间状态变更", 409)
        if state.version != body.version:
            raise WorkspaceError("账套版本已更新，请刷新后重试", 409)
        if body.period not in state.periods:
            raise WorkspaceError(f"账套 {body.ledger_id} 不存在会计期间 {body.period}", 404)
        if state.periods[body.period].status == body.status:
            raise WorkspaceError("会计期间已处于目标状态", 409)
        if body.status == "open" and not body.note.strip():
            raise WorkspaceError("重开须由独立复核人填写明确原因", 409)
        request = gl_reporting.PeriodCloseActionRequest(
            ledger_id=body.ledger_id, period=body.period, reference=body.reference, reason=body.note,
            lock_book_version=history[-1].version if history else 0, idempotency_key=body.idempotency_key,
        )
        transition = gl_reporting.lock_period if body.status == "closed" else gl_reporting.reopen_period
        transition(replace(space, db=_BoundTransaction(space.db, q)), request)
        new_state, _ = _require_ledger(q, space.owner, body.ledger_id)
    return {"duplicate": False, "ledger": new_state.model_dump(mode="json")}


def set_grant(space, body: AccountingGrantRequest) -> dict[str, Any]:
    """为本企业成员显式配置或收回核算专项能力（独立于五岗与付款审批）。"""
    _company(space)
    if space.role not in ("admin", "solo"):
        raise WorkspaceError("仅管理员可配置核算专项授权", 403)
    with space.db.transaction() as q:
        _lock(q, space)
        team.current(q, space)
        scopes.current(q, space, "post_gl_grant")
        caps = tuple(dict.fromkeys(body.capabilities))
        state, events = _require_ledger(q, space.owner, body.ledger_id)
        if body.idempotency_key:
            prev = next((e for e in events if e.idempotency_key == body.idempotency_key), None)
            if prev is not None:
                if (prev.action == "set_grant" and prev.grant and prev.grant.actor == body.actor
                        and prev.operator == _actor(space) and prev.reference == body.reference
                        and prev.grant.capabilities == caps and prev.grant.active == body.active and prev.note == body.note):
                    return {"duplicate": True, "ledger": state.model_dump(mode="json")}
                raise WorkspaceError("幂等键已绑定其他授权操作", 409)
        if state.version != body.version:
            raise WorkspaceError("账套版本已更新，请刷新后重试", 409)
        member = q(
            "SELECT role,version FROM sg_members WHERE owner=? AND actor=? AND active=1",
            (space.owner, body.actor),
        ).fetchone()
        if not member:
            raise WorkspaceError("目标成员不属于当前企业或已停用，禁止跨企业授权", 404)
        if body.active and member[0] == "solo" and {"review_voucher", "post_voucher"}.intersection(caps):
            raise WorkspaceError("独立账号不得获授凭证复核或过账能力", 403)
        grant = GLActorGrant(
            actor=body.actor,
            capabilities=caps,
            member_version=member[1],
            active=body.active,
            granted_by=_actor(space),
            reference=body.reference,
        )
        ev = GLLedgerEvent(
            version=state.version + 1,
            ledger_id=body.ledger_id,
            action="set_grant",
            grant=grant,
            operator=_actor(space),
            reference=body.reference,
            note=body.note,
            idempotency_key=body.idempotency_key,
        )
        _insert_ledger_event(q, space.owner, ev)
        new_state = replay_ledger_state([*events, ev])
    return {"duplicate": False, "ledger": new_state.model_dump(mode="json")}


# ---------------------------------------------------------------------------
# SG-63: Opening Balance Preflight, Dual-Confirmation, and Trial Balance
# ---------------------------------------------------------------------------

def preview_opening(space, body: OpeningPreviewRequest) -> dict[str, Any]:
    """只读预检合成期初余额（零落账，输出差额、维度缺失与校验摘要）。"""
    _company(space)
    lines = _parse_opening_lines(body.lines)
    with space.db.transaction() as q:
        state, _ = _require_ledger(q, space.owner, body.ledger_id)
        op_state = replay_openings(_load_opening_events(q, space.owner, body.ledger_id))
    res = validate_opening_lines(
        state,
        period=body.period,
        as_of=body.as_of,
        lines=lines,
        has_confirmed_opening=(op_state["confirmed"] is not None),
    )
    return {"ledger_id": body.ledger_id, "ledger_version": state.version, **res}


def submit_opening(space, body: OpeningSubmitRequest) -> dict[str, Any]:
    """提交合成期初批次（第一人核验），整批原子落账，差 0.01/缺维度/重复均拒绝且不留半批。"""
    _company(space)
    lines = _parse_opening_lines(body.lines)
    with space.db.transaction() as q:
        _lock(q, space)
        state, _ = _require_ledger(q, space.owner, body.ledger_id)
        _require_capability(q, state, space, "prepare_voucher", "confirm_opening")
        op_events = _load_opening_events(q, space.owner, body.ledger_id)
        cur_ver = op_events[-1].version if op_events else 0
        if body.idempotency_key:
            prev = next((e for e in op_events if e.idempotency_key == body.idempotency_key), None)
            if prev is not None:
                check_dup = validate_opening_lines(state, period=body.period, as_of=body.as_of, lines=lines)
                if (prev.action == "submit" and prev.actor == _actor(space) and prev.batch_id == body.batch_id
                        and prev.reference == body.reference and prev.digest == check_dup["digest"]):
                    return {"duplicate": True, "opening_version": cur_ver, "event": prev.model_dump(mode="json")}
                raise WorkspaceError("幂等键已绑定其他期初提交批次", 409)
        if cur_ver != body.opening_version:
            raise WorkspaceError("期初版本已更新，请刷新后重试", 409)
        op_state = replay_openings(op_events)
        if any(e.batch_id == body.batch_id for e in op_events if e.action == "submit"):
            raise WorkspaceError(f"期初批次 {body.batch_id} 已存在，禁止重复导入", 409)
        check = validate_opening_lines(
            state,
            period=body.period,
            as_of=body.as_of,
            lines=lines,
            has_confirmed_opening=(op_state["confirmed"] is not None),
        )
        if not check["ok"]:
            status = 409 if (op_state["confirmed"] is not None or not state.enabled) else 400
            raise WorkspaceError("期初预检未通过：" + "；".join(check["issues"]), status)

        ev = GLOpeningEvent(
            version=cur_ver + 1,
            ledger_id=body.ledger_id,
            opening_id="OP-" + secrets.token_hex(8),
            action="submit",
            period=body.period,
            as_of=body.as_of,
            batch_id=body.batch_id,
            ledger_version=state.version,
            lines=lines,
            total_debit=Money.of(check["total_debit"]),
            total_credit=Money.of(check["total_credit"]),
            digest=check["digest"],
            actor=_actor(space),
            reference=body.reference,
            note=body.note,
            idempotency_key=body.idempotency_key,
        )
        _insert_opening_event(q, space.owner, ev)
    return {"duplicate": False, "opening_version": ev.version, "status": "pending_second_confirm", "event": ev.model_dump(mode="json")}


def confirm_opening(space, body: OpeningConfirmRequest) -> dict[str, Any]:
    """第二人独立复核并确认合成期初余额（启用后不可篡改或重复导入，后续仅通过调整凭证更正）。"""
    _company(space)
    with space.db.transaction() as q:
        _lock(q, space)
        state, _ = _require_ledger(q, space.owner, body.ledger_id)
        _require_capability(q, state, space, "confirm_opening", "review_voucher")
        op_events = _load_opening_events(q, space.owner, body.ledger_id)
        cur_ver = op_events[-1].version if op_events else 0
        if body.idempotency_key:
            prev = next((e for e in op_events if e.idempotency_key == body.idempotency_key), None)
            if prev is not None:
                if (prev.action == "confirm" and prev.actor == _actor(space) and prev.opening_id == body.opening_id
                        and prev.reference == body.reference and prev.digest == body.expected_digest):
                    return {"duplicate": True, "opening_version": cur_ver, "event": prev.model_dump(mode="json")}
                raise WorkspaceError("幂等键已绑定其他期初确认操作", 409)
        if cur_ver != body.opening_version:
            raise WorkspaceError("期初版本已更新，请刷新后重试", 409)
        op_state = replay_openings(op_events)
        if op_state["confirmed"] is not None:
            raise WorkspaceError("账套期初余额已确认启用，禁止重复确认，后续请通过调整凭证更正", 409)
        pending: GLOpeningEvent | None = op_state["pending"].get(body.opening_id)
        if pending is None:
            raise WorkspaceError(f"未找到待确认期初批次 {body.opening_id}", 404)
        if _actor(space) == pending.actor:
            raise WorkspaceError("期初余额须由双人独立确认，提交人不得自审自批", 403)
        _require_capability(q, state, space, "prepare_voucher", "confirm_opening", signer=pending.actor)
        if pending.digest != body.expected_digest:
            raise WorkspaceError("期初校验摘要不匹配，请重新核对预检结果", 409)
        recheck = validate_opening_lines(
            state,
            period=pending.period,
            as_of=pending.as_of,
            lines=pending.lines,
            has_confirmed_opening=False,
        )
        if not recheck["ok"]:
            raise WorkspaceError("期初二次复核未通过：" + "；".join(recheck["issues"]), 409)

        ev = GLOpeningEvent(
            version=cur_ver + 1,
            ledger_id=body.ledger_id,
            opening_id=pending.opening_id,
            action="confirm",
            period=pending.period,
            as_of=pending.as_of,
            batch_id=pending.batch_id,
            ledger_version=state.version,
            lines=pending.lines,
            total_debit=pending.total_debit,
            total_credit=pending.total_credit,
            digest=pending.digest,
            actor=_actor(space),
            reference=body.reference,
            note=body.note or "双人独立确认期初余额生效",
            idempotency_key=body.idempotency_key,
        )
        _insert_opening_event(q, space.owner, ev)
    return {"duplicate": False, "opening_version": ev.version, "status": "confirmed", "event": ev.model_dump(mode="json")}


@consistent_report
def get_trial_balance(
    space,
    *,
    ledger_id: str,
    period: str | None = None,
    as_of: date | None = None,
) -> dict[str, Any]:
    """查询指定合成账套的科目余额表与试算平衡（草稿及未双人确认期初绝不进入余额）。"""
    _company(space)
    with space.db.transaction() as q:
        state, _ = _require_ledger(q, space.owner, ledger_id)
        if period and period not in state.periods:
            raise WorkspaceError(f"账套 {ledger_id} 不存在会计期间 {period}", 404)
        opening = replay_openings(_load_opening_events(q, space.owner, ledger_id))["confirmed"]
        vouchers = replay_vouchers(_load_voucher_events(q, space.owner, ledger_id))
    return build_trial_balance(state, opening, vouchers, period=period, as_of=as_of)


# ---------------------------------------------------------------------------
# SG-64 & SG-65: Voucher Drafts, Review, Atomic Posting, Reversals & Replay
# ---------------------------------------------------------------------------

def list_vouchers(space, *, ledger_id: str, period: str | None = None, status: str | None = None) -> dict[str, Any]:
    """列出指定合成账套的凭证与版本状态。"""
    _company(space)
    with space.db.transaction() as q:
        state, _ = _require_ledger(q, space.owner, ledger_id)
        events = _load_voucher_events(q, space.owner, ledger_id)
        vouchers = replay_vouchers(events)
    cur_ver = events[-1].version if events else 0
    rows = [
        v.model_dump(mode="json")
        for v in sorted(vouchers.values(), key=lambda x: (x.period, x.voucher_date, x.voucher_id))
        if (not period or v.period == period) and (not status or v.status == status)
    ]
    return {"ledger_id": ledger_id, "coa_version": state.version, "voucher_version": cur_ver, "vouchers": rows}


def create_draft(space, body: VoucherDraftRequest) -> dict[str, Any]:
    """制单创建凭证草稿（需 prepare_voucher 授权；草稿不改余额；校验借贷平衡、单边、科目启停、维度与期间）。"""
    _company(space)
    lines = _parse_voucher_lines(body.lines)
    with space.db.transaction() as q:
        _lock(q, space)
        state, _ = _require_ledger(q, space.owner, body.ledger_id)
        _require_voucher_actor(q, space, state, "prepare_voucher")
        if any(ln.original_line_no is not None for ln in lines):
            raise WorkspaceError("普通凭证不得指定冲销原分录", 400)
        v_events = _load_voucher_events(q, space.owner, body.ledger_id)
        cur_ver = v_events[-1].version if v_events else 0
        if body.idempotency_key:
            prev = next((e for e in v_events if e.idempotency_key == body.idempotency_key), None)
            if prev is not None:
                if (
                    prev.action == "create_draft" and prev.correction_kind == "normal"
                    and prev.actor == _actor(space) and prev.coa_version == body.coa_version
                    and prev.period == body.period and prev.voucher_date == body.voucher_date
                    and prev.source_event_key == body.source_event_key and prev.source_version == body.source_version
                    and prev.reference == body.reference and prev.note == body.note
                    and prev.lines == lines
                ):
                    vouchers = replay_vouchers(v_events)
                    return {"duplicate": True, "voucher_version": cur_ver, "voucher": vouchers[prev.voucher_id].model_dump(mode="json")}
                raise WorkspaceError("幂等键已绑定其他凭证草稿", 409)
        if cur_ver != body.voucher_version:
            raise WorkspaceError("凭证版本已更新，请刷新后重试", 409)
        if state.version != body.coa_version:
            raise WorkspaceError("科目或期间版本已变更，请使用最新账套版本制单", 409)
        issues, total = validate_voucher_lines(state, period=body.period, voucher_date=body.voucher_date, lines=lines)
        if issues:
            status = 409 if (not state.enabled or any("已停用" in x or "已关闭" in x for x in issues)) else 400
            raise WorkspaceError("凭证草稿校验失败：" + "；".join(issues), status)
        vouchers = replay_vouchers(v_events)
        if any(v.status == "posted" and v.source_event_key == body.source_event_key for v in vouchers.values()):
            raise WorkspaceError(f"业务来源事件 {body.source_event_key} 已过账，禁止重复制单", 409)

        ev = GLVoucherEvent(
            version=cur_ver + 1,
            ledger_id=body.ledger_id,
            voucher_id="VD-" + secrets.token_hex(8),
            action="create_draft",
            period=body.period,
            voucher_date=body.voucher_date,
            coa_version=body.coa_version,
            source_event_key=body.source_event_key,
            source_version=body.source_version,
            correction_kind="normal",
            lines=lines,
            total_amount=Money.of(total),
            actor=_actor(space),
            reference=body.reference,
            note=body.note,
            idempotency_key=body.idempotency_key,
        )
        _insert_voucher_event(q, space.owner, ev)
        after = replay_vouchers([*v_events, ev])
    return {"duplicate": False, "voucher_version": ev.version, "voucher": after[ev.voucher_id].model_dump(mode="json")}


def _verified_correction(
    vouchers: dict[str, GLVoucherRecord], *, ledger_id: str, kind: VoucherCorrectionKind,
    reverses: str | None, replaces: str | None, period: str, day: date,
    lines: tuple[GLVoucherLine, ...], total: Decimal,
) -> tuple[GLVoucherLine, ...]:
    """制单、复核通过和过账三处都从不可变原单及已入账分录重新核对。"""
    if kind == "normal":
        if reverses or replaces or any(ln.original_line_no is not None for ln in lines):
            raise WorkspaceError("普通凭证不得指定更正关系", 409)
        return lines
    is_replacement = kind == "replacement"
    if (is_replacement and reverses) or (not is_replacement and replaces):
        raise WorkspaceError("凭证更正类型与原凭证关系不符", 409)
    orig = vouchers.get(replaces if is_replacement else reverses)
    if orig is None or orig.ledger_id != ledger_id or orig.status != "posted":
        raise WorkspaceError("关联原凭证不存在或未过账", 409)
    if period < orig.period or day < orig.voucher_date:
        raise WorkspaceError("更正期间和日期不得早于原凭证", 409)
    if is_replacement:
        if any(ln.original_line_no is not None for ln in lines):
            raise WorkspaceError("替代凭证不得占用冲销原分录", 409)
        return lines
    if orig.reverses_voucher_id:
        raise WorkspaceError("不得再冲销反向凭证，请核对原单及更正记录", 409)
    if total > orig.net_amount.amount:
        raise WorkspaceError(f"冲销金额 {total:.2f} 超过原凭证剩余可冲净额 {orig.net_amount.amount:.2f}", 409)
    try:
        return bind_reversal_lines(orig, vouchers, lines, full=kind == "reversal")
    except ValueError as exc:
        raise WorkspaceError(str(exc), 409) from exc


def _checked_lines(state: GLLedgerState, vouchers: dict[str, GLVoucherRecord],
                   rec: GLVoucherRecord) -> tuple[GLVoucherLine, ...]:
    issues, total = validate_voucher_lines(
        state, period=rec.period, voucher_date=rec.voucher_date, lines=rec.lines,
    )
    if issues:
        raise WorkspaceError("凭证校验未通过：" + "；".join(issues), 409)
    if rec.total_amount != Money.of(total):
        raise WorkspaceError("凭证合计与分录金额不一致", 409)
    return _verified_correction(
        vouchers, ledger_id=state.ledger_id, kind=rec.correction_kind, reverses=rec.reverses_voucher_id,
        replaces=rec.replaces_voucher_id, period=rec.period, day=rec.voucher_date, lines=rec.lines, total=total,
    )


def review_voucher(space, body: VoucherReviewRequest) -> dict[str, Any]:
    """独立复核凭证草稿（需 review_voucher 授权，严禁制单人自审，校验乐观锁与绑定科目版本）。"""
    _company(space)
    with space.db.transaction() as q:
        _lock(q, space)
        state, _ = _require_ledger(q, space.owner, body.ledger_id)
        _require_voucher_actor(q, space, state, "review_voucher")
        v_events = _load_voucher_events(q, space.owner, body.ledger_id)
        cur_ver = v_events[-1].version if v_events else 0
        target_action = "review_approve" if body.action == "approve" else "review_reject"
        if body.idempotency_key:
            prev = next((e for e in v_events if e.idempotency_key == body.idempotency_key), None)
            if prev is not None:
                if (prev.action == target_action and prev.voucher_id == body.voucher_id
                        and prev.actor == _actor(space) and prev.reference == body.reference and prev.note == body.note):
                    vouchers = replay_vouchers(v_events)
                    return {"duplicate": True, "voucher_version": cur_ver, "voucher": vouchers[body.voucher_id].model_dump(mode="json")}
                raise WorkspaceError("幂等键已绑定其他复核操作", 409)
        if cur_ver != body.voucher_version:
            raise WorkspaceError("凭证版本已更新，请刷新后重试", 409)
        vouchers = replay_vouchers(v_events)
        rec = vouchers.get(body.voucher_id)
        if rec is None:
            raise WorkspaceError(f"未找到凭证 {body.voucher_id}", 404)
        from . import gl_reporting
        stale = gl_reporting.is_voucher_stale(q, space.owner, body.ledger_id, rec.voucher_id)
        outdated = stale is not None or rec.coa_version != state.version
        if rec.status == "reviewed" and body.action == "reject" and outdated:
            if not body.note:
                raise WorkspaceError("撤回已复核的失效草稿须提供原因", 400)
        elif rec.status != "draft":
            raise WorkspaceError(f"凭证 {body.voucher_id} 当前状态为 {rec.status}，无法复核", 409)
        if _actor(space) == rec.preparer:
            raise WorkspaceError("制单人不得自审本人凭证草稿", 403)
        lines = rec.lines
        if body.action == "approve":
            if stale:
                raise WorkspaceError("来源已更正，请驳回后重新制单", 409)
            _require_voucher_actor(q, space, state, "prepare_voucher", signer=rec.preparer)
            if rec.coa_version != state.version:
                raise WorkspaceError("账套科目或期间版本已更新，原草稿版本过期，请重新制单", 409)
            lines = _checked_lines(state, vouchers, rec)

        ev = GLVoucherEvent(
            version=cur_ver + 1,
            ledger_id=body.ledger_id,
            voucher_id=rec.voucher_id,
            action=target_action,  # type: ignore[arg-type]
            period=rec.period,
            voucher_date=rec.voucher_date,
            coa_version=rec.coa_version,
            source_event_key=rec.source_event_key,
            source_version=rec.source_version,
            correction_kind=rec.correction_kind,
            reverses_voucher_id=rec.reverses_voucher_id,
            replaces_voucher_id=rec.replaces_voucher_id,
            lines=lines,
            total_amount=rec.total_amount,
            actor=_actor(space),
            reference=body.reference,
            note=body.note,
            idempotency_key=body.idempotency_key,
        )
        _insert_voucher_event(q, space.owner, ev)
        after = replay_vouchers([*v_events, ev])
    return {"duplicate": False, "voucher_version": ev.version, "voucher": after[rec.voucher_id].model_dump(mode="json")}


def post_voucher(space, body: VoucherPostRequest) -> dict[str, Any]:
    """人工过账已复核凭证（强制要求独立 post_voucher 授权；同来源并发仅成功一次，失败零残留）。"""
    _company(space)
    with space.db.transaction() as q:
        _lock(q, space)
        state, _ = _require_ledger(q, space.owner, body.ledger_id)
        _require_voucher_actor(q, space, state, "post_voucher")
        if not state.enabled:
            raise WorkspaceError("合成账套过账入口已关闭，禁止过账", 409)
        v_events = _load_voucher_events(q, space.owner, body.ledger_id)
        cur_ver = v_events[-1].version if v_events else 0
        if body.idempotency_key:
            prev = next((e for e in v_events if e.idempotency_key == body.idempotency_key), None)
            if prev is not None:
                if (prev.action == "post" and prev.voucher_id == body.voucher_id
                        and prev.actor == _actor(space) and prev.reference == body.reference and prev.note == body.note):
                    vouchers = replay_vouchers(v_events)
                    return {"duplicate": True, "voucher_version": cur_ver, "voucher": vouchers[body.voucher_id].model_dump(mode="json")}
                raise WorkspaceError("幂等键已绑定其他过账操作", 409)
        if cur_ver != body.voucher_version:
            raise WorkspaceError("凭证版本已更新，请刷新后重试", 409)
        vouchers = replay_vouchers(v_events)
        rec = vouchers.get(body.voucher_id)
        if rec is None:
            raise WorkspaceError(f"未找到凭证 {body.voucher_id}", 404)
        if rec.status != "reviewed":
            raise WorkspaceError(f"仅已复核（reviewed）凭证允许人工过账，当前状态为 {rec.status}", 409)
        if not rec.reviewer or len({rec.preparer, rec.reviewer, _actor(space)}) != 3:
            raise WorkspaceError("同一凭证的制单人、复核人、过账人必须为三位不同成员", 403)
        _require_voucher_actor(q, space, state, "prepare_voucher", signer=rec.preparer)
        _require_voucher_actor(q, space, state, "review_voucher", signer=rec.reviewer)
        from . import gl_reporting
        stale_info = gl_reporting.is_voucher_stale(q, space.owner, body.ledger_id, rec.voucher_id)
        if stale_info is not None:
            raise WorkspaceError(
                f"来源单据已更正至版本 {stale_info.get('new_source_version')}，该未过账草稿已置为待复核，禁止直接过账",
                409,
            )
        gl_reporting.check_posting_source(q, space.owner, rec)
        if rec.coa_version != state.version:
            raise WorkspaceError("账套科目或期间版本已变更，原草稿版本过期，禁止过账", 409)
        lines = _checked_lines(state, vouchers, rec)
        # 唯一业务事件并发防护：同一 source_event_key 只能成功过账一次
        if any(v.status == "posted" and v.source_event_key == rec.source_event_key for v in vouchers.values()):
            raise WorkspaceError(f"业务来源事件 {rec.source_event_key} 已过账，禁止重复过账", 409)
        seq = sum(1 for v in vouchers.values() if v.status == "posted" and v.period == rec.period) + 1
        voucher_no = f"V-{rec.period}-{seq:04d}"
        ev = GLVoucherEvent(
            version=cur_ver + 1,
            ledger_id=body.ledger_id,
            voucher_id=rec.voucher_id,
            voucher_no=voucher_no,
            action="post",
            period=rec.period,
            voucher_date=rec.voucher_date,
            coa_version=rec.coa_version,
            source_event_key=rec.source_event_key,
            source_version=rec.source_version,
            correction_kind=rec.correction_kind,
            reverses_voucher_id=rec.reverses_voucher_id,
            replaces_voucher_id=rec.replaces_voucher_id,
            lines=lines,
            total_amount=rec.total_amount,
            actor=_actor(space),
            reference=body.reference,
            note=body.note,
            idempotency_key=body.idempotency_key,
        )
        _insert_voucher_event(q, space.owner, ev)
        after = replay_vouchers([*v_events, ev])
    return {"duplicate": False, "voucher_version": ev.version, "voucher": after[rec.voucher_id].model_dump(mode="json")}


def create_reversal_draft(space, body: VoucherReverseRequest) -> dict[str, Any]:
    """创建不可变更正草稿，已过账冲销才占用原分录余额。"""
    _company(space)
    # 乐观锁版本允许在重试时刷新，其他字段（含原行、金额和更正类型）必须保持一致。
    digest = sha256(body.model_dump_json(exclude={"voucher_version"}).encode()).hexdigest()
    with space.db.transaction() as q:
        _lock(q, space)
        state, _ = _require_ledger(q, space.owner, body.ledger_id)
        _require_voucher_actor(q, space, state, "prepare_voucher")
        v_events = _load_voucher_events(q, space.owner, body.ledger_id)
        cur_ver = v_events[-1].version if v_events else 0
        if body.idempotency_key:
            prev = next((e for e in v_events if e.idempotency_key == body.idempotency_key), None)
            if prev is not None:
                if (prev.action == "create_draft" and prev.actor == _actor(space)
                        and prev.correction_request_digest == digest):
                    vouchers = replay_vouchers(v_events)
                    return {"duplicate": True, "voucher_version": cur_ver, "voucher": vouchers[prev.voucher_id].model_dump(mode="json")}
                raise WorkspaceError("幂等键已绑定其他更正草稿或原请求无法核实", 409)
        if cur_ver != body.voucher_version:
            raise WorkspaceError("凭证版本已更新，请刷新后重试", 409)
        if state.version != body.coa_version:
            raise WorkspaceError("账套科目或期间版本已变更，请使用最新版本制作更正草稿", 409)
        vouchers = replay_vouchers(v_events)
        orig = vouchers.get(body.reverses_voucher_id)
        if orig is None:
            raise WorkspaceError(f"未找到原凭证 {body.reverses_voucher_id}", 404)
        if orig.status != "posted":
            raise WorkspaceError("仅允许对已过账凭证制作冲销或替代更正草稿", 409)
        if body.period < orig.period:
            raise WorkspaceError(f"更正期间 {body.period} 不得早于原凭证期间 {orig.period}", 400)
        if any(v.status == "posted" and v.source_event_key == body.source_event_key for v in vouchers.values()):
            raise WorkspaceError(f"业务来源事件 {body.source_event_key} 已过账，禁止重复制单", 409)

        replacement = body.correction_kind == "replacement"
        reverses_id = None if replacement else orig.voucher_id
        replaces_id = orig.voucher_id if replacement else None
        if body.correction_kind == "reversal" and body.lines is None:
            lines = tuple(
                ln.model_copy(update={
                    "original_line_no": ln.line_no, "debit": ln.credit, "credit": ln.debit,
                    "summary": f"全额冲销 {orig.voucher_no}：{ln.summary}"[:200],
                })
                for ln in orig.lines
            )
        else:
            if not body.lines:
                raise WorkspaceError("更正凭证必须提供平衡的分录明细", 400)
            lines = _parse_voucher_lines(body.lines)

        issues, total = validate_voucher_lines(state, period=body.period, voucher_date=body.voucher_date, lines=lines)
        if issues:
            status = 409 if (not state.enabled or any("已停用" in x or "已关闭" in x for x in issues)) else 400
            raise WorkspaceError("更正凭证校验失败：" + "；".join(issues), status)

        lines = _verified_correction(
            vouchers, ledger_id=body.ledger_id, kind=body.correction_kind,
            reverses=reverses_id, replaces=replaces_id, period=body.period,
            day=body.voucher_date, lines=lines, total=total,
        )

        ev = GLVoucherEvent(
            version=cur_ver + 1,
            ledger_id=body.ledger_id,
            voucher_id="VR-" + secrets.token_hex(8),
            action="create_draft",
            period=body.period,
            voucher_date=body.voucher_date,
            coa_version=body.coa_version,
            source_event_key=body.source_event_key,
            source_version=body.source_version,
            correction_kind=body.correction_kind,
            correction_request_digest=digest,
            reverses_voucher_id=reverses_id,
            replaces_voucher_id=replaces_id,
            lines=lines,
            total_amount=Money.of(total),
            actor=_actor(space),
            reference=body.reference,
            note=body.note,
            idempotency_key=body.idempotency_key,
        )
        _insert_voucher_event(q, space.owner, ev)
        after = replay_vouchers([*v_events, ev])
    return {"duplicate": False, "voucher_version": ev.version, "voucher": after[ev.voucher_id].model_dump(mode="json")}


@consistent_report
def query_ledger_replay(
    space,
    *,
    ledger_id: str,
    period: str | None = None,
    as_of: date | None = None,
    account_code: str | None = None,
    source_event_key: str | None = None,
    voucher_no: str | None = None,
) -> dict[str, Any]:
    """按科目、来源、凭证号及期间回放合成总账明细、凭证历史与试算平衡（即使关闭过账后仍可读）。"""
    _company(space)
    with space.db.transaction() as q:
        state, _ = _require_ledger(q, space.owner, ledger_id)
        if period and period not in state.periods:
            raise WorkspaceError(f"账套 {ledger_id} 不存在会计期间 {period}", 404)
        opening = replay_openings(_load_opening_events(q, space.owner, ledger_id))["confirmed"]
        events = _load_voucher_events(q, space.owner, ledger_id)
        cutoff = as_of
        if period:
            period_end = state.periods[period].end_date
            cutoff = min(as_of, period_end) if as_of else period_end
        # 先裁剪事件再汇总原单净额，避免未来期间的冲销穿透历史明细。
        vouchers = replay_vouchers(ev for ev in events if cutoff is None or ev.voucher_date <= cutoff)
    return build_ledger_replay(
        state,
        opening,
        vouchers,
        period=period,
        as_of=as_of,
        account_code=account_code,
        source_event_key=source_event_key,
        voucher_no=voucher_no,
    )


__all__ = [
    "AccountUpsertRequest",
    "AccountingGrantRequest",
    "DDL",
    "LedgerCreateRequest",
    "LedgerToggleRequest",
    "OpeningConfirmRequest",
    "OpeningLineInput",
    "OpeningPreviewRequest",
    "OpeningSubmitRequest",
    "PeriodAddRequest",
    "PeriodStatusRequest",
    "VoucherDraftRequest",
    "VoucherLineInput",
    "VoucherPostRequest",
    "VoucherReverseRequest",
    "VoucherReviewRequest",
    "add_period",
    "confirm_opening",
    "create_draft",
    "create_ledger",
    "create_reversal_draft",
    "get_trial_balance",
    "list_ledgers",
    "list_vouchers",
    "post_voucher",
    "preview_opening",
    "query_ledger_replay",
    "review_voucher",
    "set_grant",
    "set_period_status",
    "submit_opening",
    "toggle_ledger",
    "upsert_account",
]
