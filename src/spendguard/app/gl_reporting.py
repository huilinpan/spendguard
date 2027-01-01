"""G 批（SG-66 至 SG-69）：业务来源到凭证草稿映射、总分对账、合成期间锁定与内部管理样表服务。

硬约束：
1. 严格按企业 owner 隔离；新增 2 张不可变追加表 sg_gl_mappings / sg_gl_period_locks。
2. 映射仅生成待核对草稿（status='draft'），严禁审批或预算承诺直接生成已付凭证，严禁同一经济事项同环节双计。
3. 锁期与过账共用企业行锁（SELECT id FROM sg_accounts WHERE id=? FOR UPDATE），并发下只产生一个确定结果；
   锁期仅锁定合成核算期间，绝不改写业务流水原日期，迟到事项进入差异队列。
4. 管理样表仅供合成核算验证（statutory_report=False），缺期初或分类显式不可计算，归档版本永不覆盖。
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import hashlib
import json
import secrets
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from ..contracts.accounting import GLLedgerEvent, GLVoucherEvent, GLVoucherLine
from ..contracts.gl_reporting import (
    CashflowCategory,
    GLAccountClassification,
    GLMappingEvent,
    GLMappingRule,
    GLPeriodLockEvent,
    MappingSourceKind,
    MappingStageGroup,
    StatementSection,
)
from ..contracts.money import Money, q2
from ..match.accounting import (
    build_trial_balance,
    replay_openings,
    replay_vouchers,
    validate_voucher_lines,
)
from ..match.gl_reporting import (
    build_gl_subledger_reconciliation,
    build_management_statements,
    replay_mapping_state,
    replay_period_lock_state,
)
from . import (
    accounting as gl_app,
    budgets as budget_app,
    cashflow as cf_app,
    expenses as exp_app,
    reconciliation as recon_app,
    settlements as set_app,
    treasury as tr_app,
)
from . import gl_sources
from .report_snapshot import consistent_report
from . import scopes, team
from .workspace import WorkspaceError

DDL = (
    """CREATE TABLE IF NOT EXISTS sg_gl_mappings (
        owner TEXT NOT NULL REFERENCES sg_accounts(id),
        ledger_id TEXT NOT NULL,
        version INTEGER NOT NULL,
        body TEXT NOT NULL,
        PRIMARY KEY(owner, ledger_id, version))""",
    """CREATE TABLE IF NOT EXISTS sg_gl_period_locks (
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

# ---------------------------------------------------------------------------
# Request Models (strict, extra="forbid", zero float)
# ---------------------------------------------------------------------------

class MappingRuleInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    source_kind: MappingSourceKind
    stage_group: MappingStageGroup
    debit_account: CodeStr
    credit_account: CodeStr
    summary_template: str = Field(min_length=1, max_length=120)
    active: bool = True


class AccountClassificationInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    account_code: CodeStr
    statement_section: StatementSection
    cashflow_category: CashflowCategory
    line_label: str = Field(min_length=1, max_length=100)


class SaveMappingRulesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    ledger_id: IdStr
    mapping_version: int = Field(ge=0, strict=True)
    rules: tuple[MappingRuleInput, ...] = ()
    classifications: tuple[AccountClassificationInput, ...] = ()
    reference: RefStr
    note: str = Field(default="", max_length=300)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


class MapSourceToDraftRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    ledger_id: IdStr
    mapping_version: int = Field(ge=1, strict=True)
    voucher_version: int = Field(ge=0, strict=True)
    coa_version: int = Field(ge=1, strict=True)
    period: PeriodStr
    voucher_date: date
    economic_event_id: str = Field(min_length=1, max_length=128)
    source_kind: MappingSourceKind
    business_stage: str = Field(default="confirmed_event", min_length=1, max_length=64)
    source_version: str = Field(min_length=1, max_length=128)
    amount: AmountStr
    counterparty: str | None = Field(default=None, min_length=1, max_length=120)
    department: str | None = Field(default=None, min_length=1, max_length=80)
    project: str | None = Field(default=None, min_length=1, max_length=80)
    reference: RefStr
    note: str = Field(default="", max_length=300)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


class SourceRevisionSyncRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    ledger_id: IdStr
    mapping_version: int = Field(ge=1, strict=True)
    source_event_key: str = Field(min_length=1, max_length=128)
    new_source_version: str = Field(min_length=1, max_length=128)
    reference: RefStr
    note: str = Field(min_length=1, max_length=300)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


class PeriodCloseActionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    ledger_id: IdStr
    lock_book_version: int = Field(ge=0, strict=True)
    period: PeriodStr
    as_of: date | None = None
    reference: RefStr
    reason: str = Field(default="", max_length=400)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


class StatementArchiveRequest(BaseModel):
    expected_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    ledger_id: IdStr
    lock_book_version: int = Field(ge=0, strict=True)
    period: PeriodStr
    as_of: date | None = None
    reference: RefStr
    note: str = Field(default="", max_length=300)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


# ---------------------------------------------------------------------------
# Internal Loaders & Helpers
# ---------------------------------------------------------------------------

def _load_mapping_events(q, owner: str, ledger_id: str) -> list[GLMappingEvent]:
    rows = q(
        "SELECT version,body FROM sg_gl_mappings WHERE owner=? AND ledger_id=? ORDER BY version",
        (owner, ledger_id),
    ).fetchall()
    return [GLMappingEvent.model_validate_json(b) for _, b in rows]


def _load_lock_events(q, owner: str, ledger_id: str) -> list[GLPeriodLockEvent]:
    rows = q(
        "SELECT version,body FROM sg_gl_period_locks WHERE owner=? AND ledger_id=? ORDER BY version",
        (owner, ledger_id),
    ).fetchall()
    return [GLPeriodLockEvent.model_validate_json(b) for _, b in rows]


def _insert_mapping_event(q, owner: str, ev: GLMappingEvent) -> None:
    added = q(
        "INSERT INTO sg_gl_mappings(owner,ledger_id,version,body) VALUES (?,?,?,?) "
        "ON CONFLICT(owner,ledger_id,version) DO NOTHING",
        (owner, ev.ledger_id, ev.version, ev.model_dump_json()),
    )
    if not added.rowcount:
        raise WorkspaceError("来源映射版本并发冲突，请刷新后重试", 409)


def _insert_lock_event(q, owner: str, ev: GLPeriodLockEvent) -> None:
    added = q(
        "INSERT INTO sg_gl_period_locks(owner,ledger_id,version,body) VALUES (?,?,?,?) "
        "ON CONFLICT(owner,ledger_id,version) DO NOTHING",
        (owner, ev.ledger_id, ev.version, ev.model_dump_json()),
    )
    if not added.rowcount:
        raise WorkspaceError("期间锁定期台账并发冲突，请刷新后重试", 409)


def is_voucher_stale(q, owner: str, ledger_id: str, voucher_id: str) -> dict[str, Any] | None:
    """供 accounting.post_voucher 调用：检查草稿是否因来源单据更正而被置为待复核。"""
    m_state = replay_mapping_state(_load_mapping_events(q, owner, ledger_id))
    return m_state["stale_vouchers"].get(voucher_id)


def _reconcile_in_tx(q, space, *, ledger_id: str, period: str, as_of: date | None = None):
    state, _ = gl_app._require_ledger(q, space.owner, ledger_id)
    if period not in state.periods:
        raise WorkspaceError(f"账套 {ledger_id} 不存在会计期间 {period}", 404)
    opening = replay_openings(gl_app._load_opening_events(q, space.owner, ledger_id))["confirmed"]
    vouchers = replay_vouchers(gl_app._load_voucher_events(q, space.owner, ledger_id))
    m_state = replay_mapping_state(_load_mapping_events(q, space.owner, ledger_id))
    l_state = replay_period_lock_state(_load_lock_events(q, space.owner, ledger_id), period)

    o_book = recon_app._load_open_items(q, space.owner)
    b_book = recon_app._load_bank_entries(q, space.owner)
    al_book = recon_app._load_allocations(q, space.owner)
    a_book = tr_app._load_accounts(q, space.owner)
    t_book = tr_app._load_transfers(q, space.owner)
    c_book = cf_app._load_book(q, space.owner)
    bud_book = budget_app._load(q, space.owner)
    set_book = set_app._load(q, space.owner)

    recon_res = build_gl_subledger_reconciliation(
        company=space.company,
        ledger=state,
        opening=opening,
        vouchers=vouchers,
        mapping_state=m_state,
        period=period,
        as_of=as_of,
        open_book=o_book,
        bank_book=b_book,
        alloc_book=al_book,
        account_book=a_book,
        transfer_book=t_book,
        cash_book=c_book,
        budget_book=bud_book,
        settlement_book=set_book,
        lock_state=l_state,
    )
    return state, opening, vouchers, m_state, l_state, o_book, b_book, recon_res


# ---------------------------------------------------------------------------
# SG-66: Mapping Rules, Draft Generation, Unmapped Discovery & Source Revisions
# ---------------------------------------------------------------------------

def save_mapping_rules(space, body: SaveMappingRulesRequest) -> dict[str, Any]:
    """保存版本化来源映射规则与报表/现金流科目分类（仅管理员）。"""
    gl_app._company(space)
    if space.role not in ("admin", "solo"):
        raise WorkspaceError("仅管理员可维护来源映射规则与报表分类", 403)
    with space.db.transaction() as q:
        gl_app._lock(q, space)
        state, _ = gl_app._require_ledger(q, space.owner, body.ledger_id)
        m_events = _load_mapping_events(q, space.owner, body.ledger_id)
        cur_ver = m_events[-1].version if m_events else 0
        if body.idempotency_key:
            prev = next((e for e in m_events if e.idempotency_key == body.idempotency_key), None)
            if prev is not None:
                if prev.action == "save_rules" and prev.reference == body.reference:
                    ms = replay_mapping_state(m_events)
                    return {"duplicate": True, "mapping_version": cur_ver, "rule_version": ms["rule_version"]}
                raise WorkspaceError("幂等键已绑定其他映射规则保存操作", 409)
        if cur_ver != body.mapping_version:
            raise WorkspaceError("映射台账版本已更新，请刷新后重试", 409)

        rules: list[GLMappingRule] = []
        seen_kinds: set[str] = set()
        for r in body.rules:
            if r.source_kind in seen_kinds:
                raise WorkspaceError(f"来源类型 {r.source_kind} 存在重复映射规则", 400)
            seen_kinds.add(r.source_kind)
            for code in (r.debit_account, r.credit_account):
                if code not in state.accounts:
                    raise WorkspaceError(f"映射规则引用的科目 {code} 不属于账套 {body.ledger_id}", 404)
                if not state.accounts[code].active:
                    raise WorkspaceError(f"映射规则引用的科目 {code} 已停用", 409)
            rules.append(GLMappingRule(**r.model_dump()))

        classifications: list[GLAccountClassification] = []
        seen_codes: set[str] = set()
        for c in body.classifications:
            if c.account_code in seen_codes:
                raise WorkspaceError(f"科目 {c.account_code} 存在重复报表分类", 400)
            seen_codes.add(c.account_code)
            if c.account_code not in state.accounts:
                raise WorkspaceError(f"分类引用的科目 {c.account_code} 不属于账套 {body.ledger_id}", 404)
            classifications.append(GLAccountClassification(**c.model_dump()))

        next_ver = cur_ver + 1
        ev = GLMappingEvent(
            version=next_ver,
            ledger_id=body.ledger_id,
            action="save_rules",
            rule_version=next_ver,
            rules=tuple(rules),
            classifications=tuple(classifications),
            actor=gl_app._actor(space),
            reference=body.reference,
            note=body.note,
            idempotency_key=body.idempotency_key,
        )
        _insert_mapping_event(q, space.owner, ev)
        ms = replay_mapping_state([*m_events, ev])
    return {
        "duplicate": False,
        "mapping_version": next_ver,
        "rule_version": ms["rule_version"],
        "rules": {k: v.model_dump(mode="json") for k, v in ms["rules"].items()},
        "classifications": {k: v.model_dump(mode="json") for k, v in ms["classifications"].items()},
    }


def generate_mapped_draft(space, body: MapSourceToDraftRequest) -> dict[str, Any]:
    """按版本化映射规则将单笔合成业务事件生成待核对草稿（拒绝审批/承诺直接生已付凭证及同环节双计）。"""
    gl_app._company(space)
    if body.business_stage.casefold() != "confirmed_event":
        raise WorkspaceError("审批和预算承诺不能直接生成已付凭证，仅已确认业务事项可生成草稿", 409)
    amt = q2(Decimal(body.amount))
    if amt <= Decimal("0.00"):
        raise WorkspaceError("映射金额须为正数", 400)

    with space.db.transaction() as q:
        gl_app._lock(q, space)
        state, _ = gl_app._require_ledger(q, space.owner, body.ledger_id)
        gl_app._require_voucher_actor(q, space, state, "prepare_voucher")
        m_events = _load_mapping_events(q, space.owner, body.ledger_id)
        m_ver = m_events[-1].version if m_events else 0
        v_events = gl_app._load_voucher_events(q, space.owner, body.ledger_id)
        v_ver = v_events[-1].version if v_events else 0

        if body.idempotency_key:
            prev = next((e for e in m_events if e.idempotency_key == body.idempotency_key), None)
            if prev is not None:
                if (
                    prev.action == "record_mapping" and prev.actor == gl_app._actor(space)
                    and prev.economic_event_id == body.economic_event_id
                    and prev.source_kind == body.source_kind
                    and prev.reference == body.reference
                ):
                    vouchers = replay_vouchers(v_events)
                    stored = vouchers[prev.voucher_id]
                    line = stored.lines[0]
                    if (prev.source_version != body.source_version or stored.total_amount.amount != amt
                            or stored.period != body.period or stored.voucher_date != body.voucher_date
                            or (line.counterparty, line.department, line.project) !=
                               (body.counterparty, body.department, body.project)):
                        raise WorkspaceError("重放的业务来源或凭证内容已变化", 409)
                    return {
                        "duplicate": True,
                        "mapping_version": m_ver,
                        "voucher_version": v_ver,
                        "voucher": vouchers[prev.voucher_id].model_dump(mode="json"),
                    }
                raise WorkspaceError("幂等键已绑定其他来源映射草稿", 409)
        if m_ver != body.mapping_version:
            raise WorkspaceError("映射版本已更新，请刷新后重试", 409)
        if v_ver != body.voucher_version:
            raise WorkspaceError("凭证版本已更新，请刷新后重试", 409)
        if state.version != body.coa_version:
            raise WorkspaceError("账套科目或期间版本已变更，请使用最新版本", 409)

        ms = replay_mapping_state(m_events)
        rule: GLMappingRule | None = ms["rules"].get(body.source_kind)
        if rule is None or not rule.active:
            raise WorkspaceError(f"账套 {body.ledger_id} 尚未配置启用的 {body.source_kind} 映射规则", 404)

        # 核心防双计：同一经济事项在同一阶段组（如 accrual / settlement）仅允许生成一张有效（非 rejected）草稿或已过账凭证
        vouchers = replay_vouchers(v_events)
        prior_same_stage = ms["by_event_stage"].get((body.economic_event_id, rule.stage_group), ())
        for rec in prior_same_stage:
            existing_v = vouchers.get(rec["voucher_id"])
            if existing_v is not None and existing_v.status != "rejected":
                raise WorkspaceError(
                    f"经济事项 {body.economic_event_id} 在 {rule.stage_group} 环节已存在凭证 "
                    f"{existing_v.voucher_id}（状态 {existing_v.status}），拒绝重复生成或双计",
                    409,
                )

        verified = gl_sources.verify(
            q, space.owner, kind=body.source_kind, stage=rule.stage_group, ref=body.economic_event_id,
            version=body.source_version, amount=amt, party=body.counterparty, day=body.voucher_date,
            department=body.department, project=body.project, allow_preview=True,
        )
        source_event_key = f"{rule.stage_group}:{body.source_kind}:{body.economic_event_id}"
        if any(v.status != "rejected" and v.source_event_key == source_event_key for v in vouchers.values()):
            raise WorkspaceError(f"业务来源事件 {source_event_key} 已有有效凭证，禁止重复映射", 409)

        summary = rule.summary_template.replace("{ref}", body.economic_event_id)
        dr_acc = state.accounts.get(rule.debit_account)
        cr_acc = state.accounts.get(rule.credit_account)
        if dr_acc is None or cr_acc is None:
            raise WorkspaceError("映射规则指向的科目不存在于当前账套", 404)

        lines = (
            GLVoucherLine(
                line_no=1,
                account_code=rule.debit_account,
                debit=amt,
                credit=Decimal("0.00"),
                counterparty=body.counterparty if "counterparty" in dr_acc.required_dims else body.counterparty,
                department=body.department if "department" in dr_acc.required_dims else body.department,
                project=body.project if "project" in dr_acc.required_dims else body.project,
                summary=summary,
            ),
            GLVoucherLine(
                line_no=2,
                account_code=rule.credit_account,
                debit=Decimal("0.00"),
                credit=amt,
                counterparty=body.counterparty if "counterparty" in cr_acc.required_dims else body.counterparty,
                department=body.department if "department" in cr_acc.required_dims else body.department,
                project=body.project if "project" in cr_acc.required_dims else body.project,
                summary=summary,
            ),
        )
        issues, total = validate_voucher_lines(state, period=body.period, voucher_date=body.voucher_date, lines=lines)
        if issues:
            status = 409 if (not state.enabled or any("已停用" in x or "已关闭" in x for x in issues)) else 400
            raise WorkspaceError("映射草稿校验失败：" + "；".join(issues), status)

        vid = "VM-" + secrets.token_hex(8)
        v_ev = GLVoucherEvent(
            version=v_ver + 1,
            ledger_id=body.ledger_id,
            voucher_id=vid,
            action="create_draft",
            period=body.period,
            voucher_date=body.voucher_date,
            coa_version=body.coa_version,
            source_event_key=source_event_key,
            source_version=body.source_version,
            correction_kind="normal",
            lines=lines,
            total_amount=Money.of(total),
            actor=gl_app._actor(space),
            reference=body.reference,
            note=body.note or f"由映射规则 v{ms['rule_version']} 自动生成待核对草稿（不自动过账）",
            idempotency_key=body.idempotency_key,
        )
        m_ev = GLMappingEvent(
            version=m_ver + 1,
            ledger_id=body.ledger_id,
            action="record_mapping",
            rule_version=ms["rule_version"],
            economic_event_id=body.economic_event_id,
            source_kind=body.source_kind,
            stage_group=rule.stage_group,
            source_event_key=source_event_key,
            source_version=body.source_version,
            voucher_id=vid,
            actor=gl_app._actor(space),
            reference=body.reference,
            note=body.note,
            idempotency_key=body.idempotency_key,
        )
        gl_app._insert_voucher_event(q, space.owner, v_ev)
        _insert_mapping_event(q, space.owner, m_ev)
        after = replay_vouchers([*v_events, v_ev])

    return {
        "duplicate": False,
        "mapping_version": m_ev.version,
        "source_verified": verified,
        "voucher_version": v_ev.version,
        "auto_posted": False,
        "voucher": after[vid].model_dump(mode="json"),
    }


def check_posting_source(q, owner, rec):
    """在过账事务内复核来源，包含修复前归档的映射草稿。"""
    events = _load_mapping_events(q, owner, rec.ledger_id)
    binding = next((ev for ev in events if ev.action == "record_mapping"
                    and ev.voucher_id == rec.voucher_id), None)
    if binding is None:
        if rec.voucher_id.startswith("VM-"):
            raise WorkspaceError("映射来源绑定缺失，禁止过账", 409)
        return
    line = rec.lines[0]
    if (binding.source_version != rec.source_version or binding.source_event_key != rec.source_event_key
            or binding.rule_version != replay_mapping_state(events)["rule_version"]):
        raise WorkspaceError("来源或映射规则已更新，须重新核对", 409)
    gl_sources.verify(
        q, owner, kind=binding.source_kind, stage=binding.stage_group, ref=binding.economic_event_id,
        version=rec.source_version, amount=rec.total_amount.amount, party=line.counterparty,
        day=rec.voucher_date, department=line.department, project=line.project,
    )


def record_source_revision(space, body: SourceRevisionSyncRequest) -> dict[str, Any]:
    """来源单据发生更正时：未过账草稿置为待复核（拦截直接过账），已过账凭证不可改写并指示走冲销。"""
    gl_app._company(space)
    with space.db.transaction() as q:
        gl_app._lock(q, space)
        state, _ = gl_app._require_ledger(q, space.owner, body.ledger_id)
        gl_app._require_capability(q, state, space, "prepare_voucher", "review_voucher")
        m_events = _load_mapping_events(q, space.owner, body.ledger_id)
        cur_ver = m_events[-1].version if m_events else 0
        if cur_ver != body.mapping_version:
            raise WorkspaceError("映射台账版本已更新，请刷新后重试", 409)
        vouchers = replay_vouchers(gl_app._load_voucher_events(q, space.owner, body.ledger_id))
        linked = [v for v in vouchers.values() if v.source_event_key == body.source_event_key]
        if not linked:
            raise WorkspaceError(f"未找到来源键 {body.source_event_key} 对应的凭证", 404)

        marked_stale: list[str] = []
        posted_need_reversal: list[str] = []
        next_ver = cur_ver
        for v in linked:
            if v.status == "posted":
                posted_need_reversal.append(v.voucher_id)
            elif v.status in ("draft", "reviewed") and v.source_version != body.new_source_version:
                next_ver += 1
                ev = GLMappingEvent(
                    version=next_ver,
                    ledger_id=body.ledger_id,
                    action="mark_stale",
                    source_event_key=body.source_event_key,
                    source_version=body.new_source_version,
                    voucher_id=v.voucher_id,
                    actor=gl_app._actor(space),
                    reference=f"{body.reference}-{v.voucher_id[-6:]}",
                    note=body.note,
                    idempotency_key=body.idempotency_key if len(linked) == 1 else None,
                )
                _insert_mapping_event(q, space.owner, ev)
                marked_stale.append(v.voucher_id)

    return {
        "mapping_version": next_ver,
        "source_event_key": body.source_event_key,
        "new_source_version": body.new_source_version,
        "marked_stale_draft_ids": marked_stale,
        "posted_reversal_required_ids": posted_need_reversal,
        "action_required": "reversal_required" if posted_need_reversal else ("re_review_required" if marked_stale else "none"),
    }


@consistent_report
def get_mapping_view(space, *, ledger_id: str, period: str | None = None) -> dict[str, Any]:
    """查看映射规则、分类、来源待复核草稿及当期尚未映射的合成业务来源清单。"""
    gl_app._company(space)
    with space.db.transaction() as q:
        state, _ = gl_app._require_ledger(q, space.owner, ledger_id)
        m_events = _load_mapping_events(q, space.owner, ledger_id)
        ms = replay_mapping_state(m_events)
        vouchers = replay_vouchers(gl_app._load_voucher_events(q, space.owner, ledger_id))
        o_book = recon_app._load_open_items(q, space.owner)
        set_book = set_app._load(q, space.owner)
        t_book = tr_app._load_transfers(q, space.owner)
        exp_rows = q("SELECT claim,body FROM sg_expense_events WHERE owner=?", (space.owner,)).fetchall()

    per = state.periods.get(period) if period else None
    mapped_event_ids = {(rec["source_kind"], rec["economic_event_id"])
                        for group in ms["by_event_stage"].values() for rec in group
                        if rec["voucher_id"] in vouchers and vouchers[rec["voucher_id"]].status != "rejected"}
    mapped_refs = {v.source_event_key for v in vouchers.values() if v.status != "rejected"}

    def missing(kind, ref):
        key = f"{gl_sources.STAGES[kind]}:{kind}:{ref}"
        return (kind, ref) not in mapped_event_ids and key not in mapped_refs

    unmapped: list[dict[str, Any]] = []
    for it in o_book.items:
        if per and not (per.start_date <= it.issued_on <= per.end_date):
            continue
        sk: MappingSourceKind = "receivable_invoice" if it.direction == "receivable" else "payable_invoice"
        if missing(sk, it.source_ref):
            unmapped.append({
                "source_kind": sk,
                "economic_event_id": it.source_ref,
                "business_date": it.issued_on.isoformat(),
                "amount": format(it.original_amount.amount, ".2f"),
                "counterparty": it.counterparty,
                "reason": "缺少映射规则" if sk not in ms["rules"] else "尚未生成凭证草稿",
            })
    for ev in set_book.events:
        if ev.kind != "settle" or ev.settlement_id in set_book.reversed_ids():
            continue
        if per and not (per.start_date <= ev.settled_on <= per.end_date):
            continue
        if missing("payment_settlement", ev.settlement_id):
            unmapped.append({
                "source_kind": "payment_settlement",
                "economic_event_id": ev.settlement_id,
                "business_date": ev.settled_on.isoformat(),
                "amount": format(ev.total_amount, ".2f"),
                "counterparty": "",
                "reason": "缺少映射规则" if "payment_settlement" not in ms["rules"] else "尚未生成结算凭证草稿",
            })
    for tr in t_book.active_transfers():
        if per and not (per.start_date <= tr.transfer_date <= per.end_date):
            continue
        if missing("internal_transfer", tr.transfer_id):
            unmapped.append({
                "source_kind": "internal_transfer",
                "economic_event_id": tr.transfer_id,
                "business_date": tr.transfer_date.isoformat(),
                "amount": format(tr.amount.amount, ".2f"),
                "counterparty": f"{tr.from_account_label}->{tr.to_account_label}",
                "reason": "缺少映射规则" if "internal_transfer" not in ms["rules"] else "尚未生成内部调拨草稿",
            })
    seen_claims: set[str] = set()
    for claim_no, _ in exp_rows:
        if claim_no in seen_claims:
            continue
        seen_claims.add(claim_no)
        if missing("expense_claim", claim_no):
            unmapped.append({
                "source_kind": "expense_claim",
                "economic_event_id": claim_no,
                "business_date": "",
                "amount": "",
                "counterparty": "",
                "reason": "缺少映射规则" if "expense_claim" not in ms["rules"] else "尚未生成费用报销草稿",
            })

    return {
        "ledger_id": ledger_id,
        "mapping_version": m_events[-1].version if m_events else 0,
        "rule_version": ms["rule_version"],
        "rules": {k: v.model_dump(mode="json") for k, v in ms["rules"].items()},
        "classifications": {k: v.model_dump(mode="json") for k, v in ms["classifications"].items()},
        "stale_vouchers": [item for vid, item in ms["stale_vouchers"].items()
                           if vid in vouchers and vouchers[vid].status in ("draft", "reviewed")],
        "unmapped_sources": unmapped,
    }


# ---------------------------------------------------------------------------
# SG-67: Read-Only GL vs Subledger & Bank Reconciliation
# ---------------------------------------------------------------------------

@consistent_report
def reconcile_gl(space, *, ledger_id: str, period: str, as_of: date | None = None) -> dict[str, Any]:
    """SG-67：只读按期间核对总账、应收应付子账、银行余额与预算执行（绝不修改余额，不抵消相反差异）。"""
    gl_app._company(space)
    with space.db.transaction() as q:
        _, _, _, _, _, _, _, recon_res = _reconcile_in_tx(q, space, ledger_id=ledger_id, period=period, as_of=as_of)
    return recon_res


# ---------------------------------------------------------------------------
# SG-68: Synthetic Period Lock & Reopen Control
# ---------------------------------------------------------------------------

@consistent_report
def get_period_close(space, *, ledger_id: str, period: str) -> dict[str, Any]:
    """查看指定会计期间的关期阶段、全部不可变锁期版本与重开审计历史。"""
    gl_app._company(space)
    with space.db.transaction() as q:
        state, _ = gl_app._require_ledger(q, space.owner, ledger_id)
        if period not in state.periods:
            raise WorkspaceError(f"账套 {ledger_id} 不存在会计期间 {period}", 404)
        all_events = _load_lock_events(q, space.owner, ledger_id)
        ls = replay_period_lock_state(all_events, period)
    return {
        "ledger_id": ledger_id,
        "period": period,
        "period_status": state.periods[period].status,
        "lock_book_version": all_events[-1].version if all_events else 0,
        "stage": ls["stage"],
        "current_lock_version": ls["current_lock_version"],
        "locks": [e.model_dump(mode="json") for e in ls["locks"]],
        "reopens": [e.model_dump(mode="json") for e in ls["reopens"]],
        "prechecks": [e.model_dump(mode="json") for e in ls["prechecks"]],
        "reviews": [e.model_dump(mode="json") for e in ls["reviews"]],
        "archived_statement_versions": [
            {
                "statement_version": e.statement_version,
                "as_of": e.as_of.isoformat(),
                "lock_version": e.lock_version,
                "reference": e.reference,
                "actor": e.actor,
                "snapshot_digest": e.snapshot_digest,
            }
            for e in ls["archived_statements"] if can_read_statements(space)
        ],
    }


def precheck_period(space, body: PeriodCloseActionRequest) -> dict[str, Any]:
    """SG-68 第 1 阶段：合成关期预检查（不锁期，完整记录试算平衡、总分阻断项、未过账草稿与迟到业务项）。"""
    gl_app._company(space)
    with space.db.transaction() as q:
        gl_app._lock(q, space)
        state, opening, vouchers, _, _, _, _, recon_res = _reconcile_in_tx(
            q, space, ledger_id=body.ledger_id, period=body.period, as_of=body.as_of
        )
        gl_app._require_capability(q, state, space, "prepare_voucher", "close_period")
        lock_events = _load_lock_events(q, space.owner, body.ledger_id)
        cur_ver = lock_events[-1].version if lock_events else 0
        if body.idempotency_key:
            prev = next((e for e in lock_events if e.idempotency_key == body.idempotency_key), None)
            if prev is not None:
                if prev.action == "precheck" and prev.period == body.period and prev.reference == body.reference:
                    return {"duplicate": True, "lock_book_version": cur_ver, "event": prev.model_dump(mode="json")}
                raise WorkspaceError("幂等键已绑定其他预检操作", 409)
        if cur_ver != body.lock_book_version:
            raise WorkspaceError("锁期台账版本已更新，请刷新后重试", 409)

        per = state.periods[body.period]
        cutoff = min(body.as_of, per.end_date) if body.as_of else per.end_date
        tb = build_trial_balance(state, opening, vouchers, period=body.period, as_of=cutoff)
        blocking = recon_res["blocking_discrepancy_count"] + recon_res["unposted_draft_count"]
        posted_ids = tuple(sorted(v.voucher_id for v in vouchers.values() if v.status == "posted" and v.period == body.period))
        payload = {"trial_balance": tb, "reconciliation": recon_res}
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()

        ev = GLPeriodLockEvent(
            version=cur_ver + 1,
            ledger_id=body.ledger_id,
            period=body.period,
            action="precheck",
            as_of=cutoff,
            balanced=tb["balanced"],
            blocking_count=blocking,
            posted_voucher_ids=posted_ids,
            snapshot_digest=digest,
            snapshot_payload=payload,
            actor=gl_app._actor(space),
            reference=body.reference,
            reason=body.reason or "合成关期预检查",
            idempotency_key=body.idempotency_key,
        )
        _insert_lock_event(q, space.owner, ev)
    return {"duplicate": False, "lock_book_version": ev.version, "ready_for_lock": (tb["balanced"] and blocking == 0), "event": ev.model_dump(mode="json")}


def _review_basis(state, per, o_book, b_book):
    return {
        "ledger_version": state.version,
        "bank_entry_ids": sorted(e.entry_id for e in b_book.through(per.end_date).entries
                                 if per.start_date <= e.booked_on),
        "open_item_ids": sorted(i.item_id for i in o_book.through(per.end_date).items
                                if per.start_date <= i.issued_on),
    }


def submit_period_close(space, body: PeriodCloseActionRequest) -> dict[str, Any]:
    """SG-68 第 2 阶段：提交关期待复核（仅平衡且无阻断项允许提交待复核）。"""
    gl_app._company(space)
    with space.db.transaction() as q:
        gl_app._lock(q, space)
        state, opening, vouchers, _, ls, o_book, b_book, recon_res = _reconcile_in_tx(
            q, space, ledger_id=body.ledger_id, period=body.period, as_of=body.as_of
        )
        gl_app._require_capability(q, state, space, "prepare_voucher", "close_period")
        lock_events = _load_lock_events(q, space.owner, body.ledger_id)
        cur_ver = lock_events[-1].version if lock_events else 0
        if cur_ver != body.lock_book_version:
            raise WorkspaceError("锁期台账版本已更新，请刷新后重试", 409)
        per = state.periods[body.period]
        if per.status != "open":
            raise WorkspaceError(f"期间 {body.period} 已锁定，无需重复送审", 409)
        if body.as_of and body.as_of < per.end_date:
            raise WorkspaceError("关期送审必须覆盖整个会计期间", 409)
        cutoff = min(body.as_of, per.end_date) if body.as_of else per.end_date
        tb = build_trial_balance(state, opening, vouchers, period=body.period, as_of=cutoff)
        blocking = recon_res["blocking_discrepancy_count"] + recon_res["unposted_draft_count"]
        if not tb["balanced"] or blocking > 0:
            raise WorkspaceError(f"存在未平衡或 {blocking} 项阻断差异，禁止提交关期复核", 409)

        posted_ids = tuple(sorted(v.voucher_id for v in vouchers.values() if v.status == "posted" and v.period == body.period))
        pre = ls["prechecks"][-1] if ls["prechecks"] else None
        if (not pre or pre.as_of != cutoff or not pre.balanced or pre.blocking_count
                or pre.posted_voucher_ids != posted_ids or pre.snapshot_payload.get("trial_balance") != tb):
            raise WorkspaceError("须先完成全期预检并确认当前试算结果", 409)
        payload = {"trial_balance": tb, "reconciliation_summary": recon_res["domain_summary"],
                   **_review_basis(state, per, o_book, b_book)}
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
        ev = GLPeriodLockEvent(
            version=cur_ver + 1,
            ledger_id=body.ledger_id,
            period=body.period,
            action="submit_close_review",
            as_of=cutoff,
            balanced=True,
            blocking_count=0,
            posted_voucher_ids=posted_ids,
            snapshot_digest=digest,
            snapshot_payload=payload,
            actor=gl_app._actor(space),
            reference=body.reference,
            reason=body.reason or "提交合成期间锁定复核",
            idempotency_key=body.idempotency_key,
        )
        _insert_lock_event(q, space.owner, ev)
    return {"duplicate": False, "lock_book_version": ev.version, "stage": "pending_review", "event": ev.model_dump(mode="json")}


def lock_period(space, body: PeriodCloseActionRequest) -> dict[str, Any]:
    """SG-68 第 3 阶段：锁定合成会计期间（与 post_voucher 共用企业行锁，未平衡或有阻断项禁锁，生成不可变锁期版本）。"""
    gl_app._company(space)
    with space.db.transaction() as q:
        gl_app._lock(q, space)
        state, opening, vouchers, _, ls, o_book, b_book, recon_res = _reconcile_in_tx(
            q, space, ledger_id=body.ledger_id, period=body.period, as_of=body.as_of
        )
        gl_app._require_capability(q, state, space, "close_period")
        lock_events = _load_lock_events(q, space.owner, body.ledger_id)
        cur_ver = lock_events[-1].version if lock_events else 0
        if body.idempotency_key:
            prev = next((e for e in lock_events if e.idempotency_key == body.idempotency_key), None)
            if prev is not None:
                if (prev.action == "lock" and prev.period == body.period and prev.reference == body.reference
                        and prev.actor == gl_app._actor(space) and (not body.reason or body.reason == prev.reason)
                        and (not body.as_of or body.as_of == prev.as_of)):
                    return {"duplicate": True, "lock_book_version": cur_ver, "lock_version": prev.lock_version, "event": prev.model_dump(mode="json")}
                raise WorkspaceError("幂等键已绑定其他锁期操作", 409)
        if cur_ver != body.lock_book_version:
            raise WorkspaceError("锁期台账版本已更新，请刷新后重试", 409)

        per = state.periods[body.period]
        if per.status != "open":
            raise WorkspaceError(f"期间 {body.period} 已处于锁定状态，请勿重复锁期", 409)
        if body.as_of and body.as_of < per.end_date:
            raise WorkspaceError("锁定必须覆盖整个会计期间", 409)
        cutoff = min(body.as_of, per.end_date) if body.as_of else per.end_date
        tb = build_trial_balance(state, opening, vouchers, period=body.period, as_of=cutoff)
        blocking = recon_res["blocking_discrepancy_count"] + recon_res["unposted_draft_count"]
        if not tb["balanced"]:
            raise WorkspaceError("试算不平衡，禁止锁定合成会计期间", 409)
        if blocking > 0:
            raise WorkspaceError(f"存在 {blocking} 项未处理阻断差异或未过账草稿，禁止锁定合成会计期间", 409)

        if ls["stage"] == "pending_review":
            review = ls["last_review"]
            gl_app._require_capability(q, state, space, "prepare_voucher", "close_period", signer=review.actor)
            if review.actor == gl_app._actor(space):
                raise WorkspaceError("送审人与锁期复核人须独立", 403)
            current_ids = tuple(sorted(v.voucher_id for v in vouchers.values()
                                       if v.status == "posted" and v.period == body.period))
            basis = _review_basis(state, per, o_book, b_book)
            if (review.as_of != cutoff or review.posted_voucher_ids != current_ids
                    or any(review.snapshot_payload.get(k) != v for k, v in basis.items())
                    or review.snapshot_payload.get("trial_balance") != tb
                    or review.snapshot_payload.get("reconciliation_summary") != recon_res["domain_summary"]):
                raise WorkspaceError("送审后核算依据已变更，请重新送审", 409)
        elif ls["stage"] == "reopened":
            if ls["reopens"][-1].actor == gl_app._actor(space):
                raise WorkspaceError("重开人与重锁复核人须独立", 403)
        else:
            raise WorkspaceError("须先送审再独立锁期", 409)
        next_lock_ver = ls["current_lock_version"] + 1
        posted_ids = tuple(sorted(v.voucher_id for v in vouchers.values() if v.status == "posted" and v.period == body.period))
        payload = {
            "trial_balance": tb,
            "reconciliation_summary": recon_res["domain_summary"],
            **_review_basis(state, per, o_book, b_book),
        }
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()

        ev = GLPeriodLockEvent(
            version=cur_ver + 1,
            ledger_id=body.ledger_id,
            period=body.period,
            action="lock",
            lock_version=next_lock_ver,
            as_of=cutoff,
            balanced=True,
            blocking_count=0,
            posted_voucher_ids=posted_ids,
            snapshot_digest=digest,
            snapshot_payload=payload,
            actor=gl_app._actor(space),
            reference=body.reference,
            reason=body.reason or f"合成期间 {body.period} 锁定 v{next_lock_ver}",
            idempotency_key=body.idempotency_key,
        )
        # 原子同步关闭 sg_gl_ledgers 中的会计期间，确保与并发 post_voucher 严格互斥！
        l_ev = GLLedgerEvent(
            version=state.version + 1,
            ledger_id=body.ledger_id,
            action="set_period_status",
            period_key=body.period,
            period_status="closed",
            operator=gl_app._actor(space),
            reference=f"LOCK-{body.period}-V{next_lock_ver}-{body.reference}"[:80],
            note=ev.reason,
        )
        _insert_lock_event(q, space.owner, ev)
        gl_app._insert_ledger_event(q, space.owner, l_ev)
    return {
        "duplicate": False,
        "lock_book_version": ev.version,
        "lock_version": next_lock_ver,
        "ledger_version": l_ev.version,
        "stage": "locked",
        "event": ev.model_dump(mode="json"),
    }


def reopen_period(space, body: PeriodCloseActionRequest) -> dict[str, Any]:
    """SG-68 第 4 阶段：授权重开已锁合成期间（须独立复核人与必填原因，保留原锁期快照，重锁生成新版本）。"""
    gl_app._company(space)
    if not body.reason.strip():
        raise WorkspaceError("重开已锁期间必须填写明确原因 reason", 400)
    with space.db.transaction() as q:
        gl_app._lock(q, space)
        state, _ = gl_app._require_ledger(q, space.owner, body.ledger_id)
        gl_app._require_capability(q, state, space, "close_period")
        if body.period not in state.periods:
            raise WorkspaceError(f"账套 {body.ledger_id} 不存在会计期间 {body.period}", 404)
        lock_events = _load_lock_events(q, space.owner, body.ledger_id)
        cur_ver = lock_events[-1].version if lock_events else 0
        if body.idempotency_key:
            prev = next((e for e in lock_events if e.idempotency_key == body.idempotency_key), None)
            if prev is not None:
                if (prev.action == "reopen" and prev.period == body.period and prev.reference == body.reference
                        and prev.reason == body.reason and prev.actor == gl_app._actor(space)
                        and (not body.as_of or body.as_of == prev.as_of)):
                    return {"duplicate": True, "lock_book_version": cur_ver,
                            "preserved_lock_version": prev.lock_version, "event": prev.model_dump(mode="json")}
                raise WorkspaceError("幂等键已绑定其他期间操作", 409)
        if cur_ver != body.lock_book_version:
            raise WorkspaceError("锁期台账版本已更新，请刷新后重试", 409)
        ls = replay_period_lock_state(lock_events, body.period)
        last_lock: GLPeriodLockEvent | None = ls["last_lock"]
        if state.periods[body.period].status != "closed" or last_lock is None:
            raise WorkspaceError(f"期间 {body.period} 当前未锁定，无需重开", 409)
        if gl_app._actor(space) == last_lock.actor:
            raise WorkspaceError("重开已锁期间须由独立复核人操作，原锁期人不得自行重开", 403)

        cutoff = min(body.as_of, state.periods[body.period].end_date) if body.as_of else state.periods[body.period].end_date
        ev = GLPeriodLockEvent(
            version=cur_ver + 1,
            ledger_id=body.ledger_id,
            period=body.period,
            action="reopen",
            lock_version=last_lock.lock_version,
            as_of=cutoff,
            balanced=True,
            blocking_count=0,
            posted_voucher_ids=last_lock.posted_voucher_ids,
            snapshot_digest=last_lock.snapshot_digest,
            snapshot_payload={"reopened_from_lock_version": last_lock.lock_version},
            actor=gl_app._actor(space),
            reference=body.reference,
            reason=body.reason,
            idempotency_key=body.idempotency_key,
        )
        l_ev = GLLedgerEvent(
            version=state.version + 1,
            ledger_id=body.ledger_id,
            action="set_period_status",
            period_key=body.period,
            period_status="open",
            operator=gl_app._actor(space),
            reference=f"REOPEN-{body.period}-V{last_lock.lock_version}-{body.reference}"[:80],
            note=body.reason,
        )
        _insert_lock_event(q, space.owner, ev)
        gl_app._insert_ledger_event(q, space.owner, l_ev)
    return {
        "duplicate": False,
        "lock_book_version": ev.version,
        "ledger_version": l_ev.version,
        "stage": "reopened",
        "preserved_lock_version": last_lock.lock_version,
        "event": ev.model_dump(mode="json"),
    }


# ---------------------------------------------------------------------------
# SG-69: Internal Synthetic Management Statements & Versioned Archive
# ---------------------------------------------------------------------------

def can_read_statements(space):
    return (team.allowed(space.role, "get_gl_statements", "GET")
            and (space.access is None or space.access.enterprise))


def _require_statement_access(q, space):
    if space.actor:
        team.current(q, space)
    scopes.current(q, space, "get_gl_statements")
    if not can_read_statements(space):
        raise WorkspaceError("无权读取企业管理样表", 403)


@consistent_report
def get_management_statements(
    space,
    *,
    ledger_id: str,
    period: str,
    version: int | None = None,
    as_of: date | None = None,
) -> dict[str, Any]:
    """SG-69：读取指定期间已归档不可变样表版本（支持回退至任意历史版本）或只读实时计算三张内部管理样表。"""
    gl_app._company(space)
    with space.db.transaction() as q:
        _require_statement_access(q, space)
        state, _ = gl_app._require_ledger(q, space.owner, ledger_id)
        if period not in state.periods:
            raise WorkspaceError(f"账套 {ledger_id} 不存在会计期间 {period}", 404)
        lock_events = _load_lock_events(q, space.owner, ledger_id)
        ls = replay_period_lock_state(lock_events, period)
        archived_metas = [
            {
                "statement_version": e.statement_version,
                "as_of": e.as_of.isoformat(),
                "lock_version": e.lock_version,
                "reference": e.reference,
                "actor": e.actor,
                "snapshot_digest": e.snapshot_digest,
            }
            for e in ls["archived_statements"]
        ]
        if version is not None:
            hit = next((e for e in ls["archived_statements"] if e.statement_version == version), None)
            if hit is None:
                raise WorkspaceError(f"未找到期间 {period} 第 {version} 版已归档管理样表", 404)
            return {
                "saved": True,
                "statement_version": hit.statement_version,
                "archived_at_as_of": hit.as_of.isoformat(),
                "archived_versions": archived_metas,
                "statements": hit.snapshot_payload,
            }
        opening = replay_openings(gl_app._load_opening_events(q, space.owner, ledger_id))["confirmed"]
        vouchers = replay_vouchers(gl_app._load_voucher_events(q, space.owner, ledger_id))
        ms = replay_mapping_state(_load_mapping_events(q, space.owner, ledger_id))
        live = build_management_statements(
            company=space.company,
            ledger=state,
            opening=opening,
            vouchers=vouchers,
            mapping_state=ms,
            lock_state=ls,
            period=period,
            as_of=as_of,
        )
    return {
        "saved": False,
        "statement_version": 0,
        "archived_versions": archived_metas,
        "statements": live,
    }


def archive_management_statements(space, body: StatementArchiveRequest) -> dict[str, Any]:
    """SG-69：不可变归档内部管理三表新版本（永不覆盖旧版，便于随时切回上次可核验版本）。"""
    gl_app._company(space)
    with space.db.transaction() as q:
        gl_app._lock(q, space)
        _require_statement_access(q, space)
        state, _ = gl_app._require_ledger(q, space.owner, body.ledger_id)
        gl_app._require_capability(q, state, space, "close_period", "review_voucher")
        if body.period not in state.periods:
            raise WorkspaceError(f"账套 {body.ledger_id} 不存在会计期间 {body.period}", 404)
        lock_events = _load_lock_events(q, space.owner, body.ledger_id)
        cur_ver = lock_events[-1].version if lock_events else 0
        if body.idempotency_key:
            prev = next((e for e in lock_events if e.idempotency_key == body.idempotency_key), None)
            if prev is not None:
                if (prev.action == "archive_statements" and prev.period == body.period and prev.reference == body.reference
                        and prev.actor == gl_app._actor(space)
                        and (not body.expected_digest or prev.snapshot_digest == body.expected_digest)
                        and prev.as_of == min(body.as_of or state.periods[body.period].end_date,
                                              state.periods[body.period].end_date)):
                    return {
                        "duplicate": True,
                        "lock_book_version": cur_ver,
                        "statement_version": prev.statement_version,
                        "statements": prev.snapshot_payload,
                    }
                raise WorkspaceError("幂等键已绑定其他报表归档操作", 409)
        if cur_ver != body.lock_book_version:
            raise WorkspaceError("锁期与报表台账版本已更新，请刷新后重试", 409)

        ls = replay_period_lock_state(lock_events, body.period)
        opening = replay_openings(gl_app._load_opening_events(q, space.owner, body.ledger_id))["confirmed"]
        vouchers = replay_vouchers(gl_app._load_voucher_events(q, space.owner, body.ledger_id))
        ms = replay_mapping_state(_load_mapping_events(q, space.owner, body.ledger_id))
        stmt = build_management_statements(
            company=space.company,
            ledger=state,
            opening=opening,
            vouchers=vouchers,
            mapping_state=ms,
            lock_state=ls,
            period=body.period,
            as_of=body.as_of,
        )
        per = state.periods[body.period]
        cutoff = min(body.as_of, per.end_date) if body.as_of else per.end_date
        if body.expected_digest and body.expected_digest != stmt["statement_digest"]:
            raise WorkspaceError("报表依据已变更，请刷新核对后再归档", 409)
        next_stmt_ver = (ls["archived_statements"][-1].statement_version + 1) if ls["archived_statements"] else 1
        posted_ids = tuple(sorted(v.voucher_id for v in vouchers.values()
                                  if v.status == "posted" and v.period == body.period and v.voucher_date <= cutoff))
        ev = GLPeriodLockEvent(
            version=cur_ver + 1,
            ledger_id=body.ledger_id,
            period=body.period,
            action="archive_statements",
            lock_version=ls["current_lock_version"],
            statement_version=next_stmt_ver,
            as_of=cutoff,
            balanced=bool(stmt["balance_sheet"].get("equation_balanced", False)),
            blocking_count=0,
            posted_voucher_ids=posted_ids,
            snapshot_digest=stmt["statement_digest"],
            snapshot_payload=stmt,
            actor=gl_app._actor(space),
            reference=body.reference,
            reason=body.note or f"归档合成内部管理样表 v{next_stmt_ver}（{cutoff}）",
            idempotency_key=body.idempotency_key,
        )
        _insert_lock_event(q, space.owner, ev)
    return {
        "duplicate": False,
        "lock_book_version": ev.version,
        "statement_version": next_stmt_ver,
        "statements": stmt,
    }


__all__ = [
    "AccountClassificationInput",
    "DDL",
    "MapSourceToDraftRequest",
    "MappingRuleInput",
    "PeriodCloseActionRequest",
    "SaveMappingRulesRequest",
    "SourceRevisionSyncRequest",
    "StatementArchiveRequest",
    "archive_management_statements",
    "generate_mapped_draft",
    "get_management_statements",
    "get_mapping_view",
    "get_period_close",
    "is_voucher_stale",
    "lock_period",
    "precheck_period",
    "reconcile_gl",
    "record_source_revision",
    "reopen_period",
    "save_mapping_rules",
    "submit_period_close",
]
