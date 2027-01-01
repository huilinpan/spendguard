"""I 批（V5.3 · SG-74 / SG-75 / SG-77）：只读工具授权目录、可回算问答证据工作底稿与策略离线评估/回退服务。

硬约束：
1. 新增不可变追加表 sg_qa_workpapers(owner, version, body)，严格按企业 owner 隔离。
2. SG-75：严格区分原始事实、规则、预测假设与人工批注；覆盖资金、预算、账龄与已授权样表四类可回查示例；
   缺汇率、凭证未过账、条款冲突、证据变化或无权时明确拒绝结论；未启用账套继续拒绝利润推断；引用过期/撤权不回显原条款正文。
3. SG-77：问题反馈区分缺材料/识别差错/规则缺陷/业务例外；候选策略仅离线对照且任一硬约束退化均阻断启用（auto_published=False, model_training_triggered=False）；
   支持回退旧版本且历史解释在回退前后保持逐字一致。
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from functools import lru_cache
import re
from hashlib import sha256
import json
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from ..agent.tool_auth import (
    AssistantToolGateway, ToolAuthorizationError, db_revocation_checker,
    FORBIDDEN_CAPABILITIES,
    ToolPrincipalContext,
    ToolPurpose,
    list_tools_for_principal,
)
from ..contracts.assistant_v53 import (
    BoundPolicyCitation,
    FeedbackAttributionKind,
    HardConstraintMetrics,
    PolicyOfflineEvalReport,
    QaWorkpaperRecord,
    VerifiableFact,
    VerifiableTopic,
)
from ..contracts.money import q2
from ..contracts.scheduling import PolicyBook, PolicyVersion
from ..match.accounting import replay_vouchers
from ..match.policy_opt import detect_policy_relaxation
from . import (
    accounting as gl_app,
    budgets as budget_app,
    cockpit as cockpit_app,
    gl_reporting,
    policy_kb as policy_app,
    receivables as ar_app,
    scheduling as sched_app,
    scopes,
    team,
    treasury_v52,
)
from .report_snapshot import consistent_report
from .workspace import WorkspaceError

DDL = (
    """CREATE TABLE IF NOT EXISTS sg_qa_workpapers (
        owner TEXT NOT NULL REFERENCES sg_accounts(id),
        version INTEGER NOT NULL,
        body TEXT NOT NULL,
        PRIMARY KEY(owner, version))""",
)

RefStr = Annotated[str, Field(min_length=1, max_length=80)]
AmountStr = Annotated[str, Field(pattern=r"^[0-9]{1,16}(?:\.[0-9]{1,2})?$")]


# ---------------------------------------------------------------------------
# Strict Request Models
# ---------------------------------------------------------------------------

class VerifiableQaRequest(BaseModel):
    """SG-75：可回算财务问答请求（按主题回查确定性指标/样表/制度，助手绝不独立算钱或决定付款）。"""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    topic: VerifiableTopic
    question: str = Field(min_length=1, max_length=300)
    as_of: date | None = None
    horizon_days: int = Field(default=7, ge=1, le=90, strict=True)
    ledger_id: str | None = Field(default=None, min_length=1, max_length=64)
    period: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}$")
    policy_query: str | None = Field(default=None, min_length=1, max_length=200)
    expected_evidence_digests: dict[str, str] | None = None
    require_all_vouchers_posted: bool = True
    human_annotations: tuple[str, ...] = ()


class QaWorkpaperSaveRequest(BaseModel):
    """SG-75：将可回算问答连同人工批注不可变归档为证据工作底稿。"""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    version: int = Field(ge=0, strict=True)
    qa: VerifiableQaRequest
    operator: str = Field(default="operator", min_length=1, max_length=64)
    reference: RefStr
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


class FeedbackClassificationInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    case_id: str = Field(min_length=1, max_length=64)
    kind: FeedbackAttributionKind
    summary: str = Field(min_length=1, max_length=300)


class PolicyOfflineEvaluateRequest(BaseModel):
    """SG-77：离线对照候选策略与当前基线的硬约束表现（不训练模型、不自动发布）。"""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    candidate_policy_version: str = Field(min_length=1, max_length=64)
    proposed_threshold_cny: AmountStr
    proposed_window_days: int = Field(ge=1, le=365, strict=True)
    proposed_independent_review: bool = False
    feedback_items: tuple[FeedbackClassificationInput, ...] = ()
    baseline_metrics: HardConstraintMetrics
    candidate_metrics: HardConstraintMetrics


class PolicyRollbackRequest(BaseModel):
    """SG-77：人工签发回退至历史已发布策略版本（追加不可变版本，绝不删改旧记录）。"""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    version: int = Field(ge=1, strict=True)
    target_policy_version: str = Field(min_length=1, max_length=64)
    reviewer: str = Field(default="approver", min_length=1, max_length=64)
    reference: RefStr
    reason: str = Field(min_length=1, max_length=300)
    signed_on: date | None = None


# ---------------------------------------------------------------------------
# Internal Helpers
# ---------------------------------------------------------------------------

def _company(space, label: str = "财务助手") -> None:
    if not space.company:
        raise WorkspaceError(f"{label}仅限已登录企业使用", 403)


def _lock(q, space) -> None:
    if space.db.url:
        q("SELECT id FROM sg_accounts WHERE id=? FOR UPDATE", (space.owner,)).fetchone()


def _actor(space, fallback: str) -> str:
    if space.actor and space.role != "solo":
        return space.actor
    return fallback or space.actor or space.owner


def _digest_obj(obj: Any) -> str:
    return sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")).hexdigest()[:24]


def _scope_info(space) -> tuple[bool, tuple[str, ...], int, str]:
    acc = getattr(space, "access", None)
    if acc is None and space.company and space.actor:
        # Internal services may not have a prefetched scope. Never replace a stale session grant.
        with space.db.transaction() as q:
            team.current(q, space)
            _, acc = scopes.current(q, space, "get_assistant_tools")
    if acc is not None:
        ent = bool(getattr(acc, "enterprise", True))
        depts = tuple(sorted(getattr(acc, "departments", ()) or ()))
        sver = int(getattr(acc, "version", 0) or 0)
        label = "全企业" if ent else f"受限部门({','.join(depts) or '无'})"
        return ent, depts, sver, label
    return True, (), 0, "全企业"


def _load_workpapers(q, owner: str) -> list[QaWorkpaperRecord]:
    rows = q(
        "SELECT version,body FROM sg_qa_workpapers WHERE owner=? ORDER BY version",
        (owner,),
    ).fetchall()
    return [QaWorkpaperRecord.model_validate_json(b) for _, b in rows]


def _redact_policy_citations(
    space,
    citations: tuple[BoundPolicyCitation, ...],
    *,
    docs_by_key: dict[tuple[str, str], Any],
    all_docs: tuple[Any, ...],
    read_as_of: date,
) -> list[dict[str, Any]]:
    """每次读取重校验条款有效期、替代版本与岗位可见性：过期或无权时严禁回显原引文正文。"""
    role = space.role or "solo"
    out: list[dict[str, Any]] = []
    # 业务日期只会进一步限制可见性，不能恢复当前已撤销的权限。
    today = date.today()
    start, end = min(today, read_as_of), max(today, read_as_of)
    for cit in citations:
        doc = docs_by_key.get((cit.doc_id, cit.doc_version))
        reason: str | None = None
        if doc is None:
            reason = "原制度版本不存在或已不可访问"
        elif role != "solo" and role not in doc.allowed_roles:
            reason = f"当前岗位 {role} 无权查看制度 {cit.doc_id}"
        elif doc.status != "active":
            reason = f"制度版本 {cit.doc_version} 已非生效状态（{doc.status}）"
        elif doc.effective_from > start:
            reason = f"制度版本 {cit.doc_version} 在 {start} 尚未生效"
        elif doc.effective_to is not None and doc.effective_to < end:
            reason = f"制度版本 {cit.doc_version} 已于 {doc.effective_to} 过期"
        else:
            superseded = any(
                d.doc_id == doc.doc_id
                and d.doc_version != doc.doc_version
                and d.status == "active"
                and d.effective_from <= end
                and (d.supersedes_version == doc.doc_version or d.effective_from > doc.effective_from)
                for d in all_docs
            )
            if superseded:
                reason = f"制度版本 {cit.doc_version} 已被更新生效版本替代"
            else:
                clause_ok = any(
                    c.doc_id == cit.doc_id and c.doc_version == cit.doc_version
                    and c.clause_no == cit.clause_no and c.page == cit.page
                    and c.effective_from <= start and (c.effective_to is None or end <= c.effective_to)
                    and c.quote_sha256 == cit.quote_sha256 and c.quote == cit.quote
                    and (role == "solo" or role in c.allowed_roles)
                    for c in doc.clauses
                )
                if not clause_ok:
                    reason = "条款内容摘要不匹配或岗位可见性已变更"

        if reason is not None:
            out.append(
                cit.model_copy(
                    update={
                        "quote": "[引用已过期、被替代或无权查看，原条款正文已屏蔽]",
                        "redacted": True,
                        "expired_or_revoked": True,
                        "redaction_reason": reason,
                    }
                ).model_dump(mode="json")
            )
        else:
            out.append(cit.model_dump(mode="json"))
    return out


# ---------------------------------------------------------------------------
# SG-74: Read-Only Tool Catalog for Current Principal
# ---------------------------------------------------------------------------

@lru_cache(maxsize=1)
def _offline_evaluation_json():
    """Cache only the fixed experiment, independent of any company."""
    from ..cases.v53_ablation import run_v53_ablation_three_rounds
    return json.dumps(run_v53_ablation_three_rounds(), ensure_ascii=False)


def list_authorized_tools(space, *, purpose: ToolPurpose = "company_query") -> dict[str, Any]:
    """按服务端解析的身份、企业、范围与用途返回只读工具白名单（不含任何写账/自由 SQL/发信工具）。"""
    if purpose not in ("company_query", "guest_demo", "historical_replay", "offline_eval"):
        raise WorkspaceError(f"不支持的工具用途：{purpose}", 400)
    ent, depts, sver, scope_label = _scope_info(space)
    if not space.company and purpose != "guest_demo":
        raise WorkspaceError("访客身份仅允许访问 guest_demo 用途的演示只读工具", 403)
    if space.company and space.actor and space.access is not None:
        with space.db.transaction() as q:
            team.current(q, space)
            scopes.current(q, space, "get_assistant_tools")
    principal = ToolPrincipalContext(
        owner=space.owner,
        company_name=space.company or "",
        actor=space.actor or space.owner,
        role=space.role if space.company else "guest",
        member_version=getattr(space, "member_version", 1) if space.company else 0,
        scope_version=sver,
        enterprise=ent,
        departments=depts,
        purpose=purpose,
    )
    return {
        "company": space.company,
        "purpose": purpose,
        "role": principal.role,
        "scope_label": scope_label,
        "read_only_only": True,
        "offline_default": True,
        "forbidden_capabilities": sorted(FORBIDDEN_CAPABILITIES),
        **({"evaluation": json.loads(_offline_evaluation_json())} if purpose == "offline_eval" else {}),
        "tools": list_tools_for_principal(principal),
    }


# ---------------------------------------------------------------------------
# SG-75: Verifiable QA & Evidence Workpaper
# ---------------------------------------------------------------------------

def _build_refusal_workpaper(
    space,
    body: VerifiableQaRequest,
    *,
    day: date,
    scope_label: str,
    code: str,
    reason: str,
    rules: tuple[str, ...] = (),
) -> QaWorkpaperRecord:
    return QaWorkpaperRecord(
        version=1,
        company=space.company,
        topic=body.topic,
        question=body.question,
        as_of=day,
        actor=_actor(space, "assistant"),
        role=space.role or "solo",
        scope_label=scope_label,
        refused=True,
        refusal_code=code,
        refusal_reason=reason,
        summary=f"已拒绝输出不可核验结论（{code}）：{reason}",
        raw_facts=(),
        applied_rules=rules,
        forecast_assumptions=(),
        human_annotations=body.human_annotations,
        policy_citations=(),
        evidence_digests={},
        ledger_id=body.ledger_id,
        period=body.period,
        reference="QA-PREVIEW",
    )


def _qa_reader(space, day):
    """Reuse the locked report snapshot and a single budget per question, never a shared cache."""
    enterprise, departments, scope_version, _ = _scope_info(space)
    principal = ToolPrincipalContext(
        owner=space.owner, actor=space.actor or space.owner, company_name=space.company,
        member_version=space.member_version, role=space.role, scope_version=scope_version,
        enterprise=enterprise, departments=departments,
        purpose="company_query" if day == date.today() else "historical_replay",
    )

    def bind(service):
        def read(*, as_of, **params):
            return service(space, as_of=date.fromisoformat(as_of), **params)
        return read

    gateway = AssistantToolGateway(handlers={
        "read_cash_overview": bind(cockpit_app.get_cockpit_overview),
        "read_budget_rolling": bind(treasury_v52.get_rolling_budgets),
        "read_receivables_aging": bind(ar_app.get_aging_view),
        "read_policy_clauses": bind(policy_app.search_policies),
        "read_management_statements": bind(gl_reporting.get_management_statements),
    }, revocation_checker=db_revocation_checker(space.db))

    def query(name, **params):
        try:
            return gateway.invoke(principal, name, source_owner=space.owner,
                                  as_of=day, use_cache=False, **params)
        except ToolAuthorizationError as exc:
            raise WorkspaceError(f"只读工具拒绝访问（{exc.code}）", exc.status) from exc
    return query


def _evaluate_verifiable_qa(space, body: VerifiableQaRequest, *, reference: str = "QA-PREVIEW") -> QaWorkpaperRecord:
    _company(space, "可回算财务问答")
    day = body.as_of or date.today()
    ent, depts, _, scope_label = _scope_info(space)
    if body.topic == "statements" and not gl_reporting.can_read_statements(space):
        return _build_refusal_workpaper(
            space, body, day=day, scope_label=scope_label, code="unauthorized_scope",
            reason="当前岗位或组织范围无权查看管理样表。", rules=("statement_role_and_scope_required",))
    query = _qa_reader(space, day)
    q_text = body.question

    # 1. 可选制度条款校验：条款冲突立即拒绝
    bound_cits: list[BoundPolicyCitation] = []
    evidence_digests: dict[str, str] = {}
    if body.policy_query:
        ps = query("read_policy_clauses", query=body.policy_query)
        if any(c["kind"] == "overlapping_active_conflict" for c in ps["conflicts"]):
            return _build_refusal_workpaper(
                space, body, day=day, scope_label=scope_label,
                code="policy_clause_conflict",
                reason=f"制度库存在同日生效条款冲突，禁止输出单一结论：{ps['notice']}",
                rules=("policy_no_conflict_required",),
            )
        if not ps["hits"]:
            return _build_refusal_workpaper(
                space, body, day=day, scope_label=scope_label,
                code="policy_no_authorized_hit",
                reason="未命中截至查询日且对当前岗位授权可见的有效制度条款。",
                rules=("policy_role_and_date_gate",),
            )
        with space.db.transaction() as q:
            pbook = policy_app._load_book(q, space.owner)
            docs_by_key = pbook.by_doc_and_version()
        for hit in ps["hits"][:3]:
            doc = docs_by_key.get((hit["doc_id"], hit["doc_version"]))
            bound_cits.append(
                BoundPolicyCitation(
                    doc_id=hit["doc_id"],
                    doc_version=hit["doc_version"],
                    clause_no=hit["clause_no"],
                    page=int(hit["page"]),
                    quote=hit["quote"],
                    quote_sha256=hit["quote_sha256"],
                    effective_from=doc.effective_from if doc else None,
                    effective_to=doc.effective_to if doc else None,
                )
            )
        evidence_digests["policy_library"] = _digest_obj([c.model_dump(mode="json") for c in bound_cits])

    facts: list[VerifiableFact] = []
    rules: list[str] = ["assistant_readonly_no_independent_amount_computation", "assistant_never_decides_payment"]
    assumptions: list[str] = []
    summary = ""

    # 2. 按主题从确定性后端服务采集原始事实并校验拒绝条件
    if body.topic == "cash":
        if not ent:
            return _build_refusal_workpaper(
                space, body, day=day, scope_label=scope_label,
                code="unauthorized_scope",
                reason="当前账号仅授权局部部门范围，无权汇总全企业资金余额与现金流缺口。",
                rules=("enterprise_scope_required_for_cash",),
            )
        if any(k in q_text for k in ("净利润", "利润", "毛利", "资产负债")):
            return _build_refusal_workpaper(
                space, body, day=day, scope_label=scope_label,
                code="profit_inference_forbidden",
                reason="资金余额与现金收支不等于会计利润，未启用授权账套时严禁推断利润或资产负债。",
                rules=("no_profit_inference_without_enabled_ledger",),
            )
        ov = query("read_cash_overview", horizon_days=body.horizon_days)
        if not ov["consolidated_cny_available"]:
            return _build_refusal_workpaper(
                space, body, day=day, scope_label=scope_label,
                code="missing_fx_rate",
                reason="存在外币账户缺少截至查询日的有效合成汇率快照，禁止估算或合并人民币总资金。",
                rules=("all_fx_rates_required_for_cny_consolidation",),
            )
        cash_digest = _digest_obj({
            "as_of": day, "horizon": body.horizon_days, "accounts": ov["accounts"],
            "restricted": ov["restricted_cash_cny"], "deducted": ov["deducted_in_flight"],
            "held": ov["excluded_held_total"], "transfers": ov["paired_transfer_net_cny"],
            "total_cash_cny": ov["total_cash_cny"],
            "available_cash_cny": ov["available_cash_cny"],
            "in_flight_amount": ov["in_flight_amount"],
            "projected_cash_gap": ov["projected_cash_gap"],
        })
        evidence_digests["cash_overview"] = cash_digest
        facts.extend([
            VerifiableFact(
                fact_id="F-CASH-TOTAL", metric_key="total_cash_cny", label="企业折算资金总余额",
                value=str(ov["total_cash_cny"]), scope_label=scope_label,
                source_service="GET /api/cockpit/overview", source_version=f"as_of:{day.isoformat()}",
                as_of=day,
                recompute_formula=f"人民币各户余额(¥{ov['cny_only_cash']}) + 已折算外币余额，内部调拨净额 ¥{ov['paired_transfer_net_cny']}",
                recompute_path=f"/api/cockpit/overview?as_of={day.isoformat()}&horizon_days={body.horizon_days}",
                evidence_digest=cash_digest,
            ),
            VerifiableFact(
                fact_id="F-CASH-AVAIL", metric_key="available_cash_cny", label="当前可用资金",
                value=str(ov["available_cash_cny"]), scope_label=scope_label,
                source_service="GET /api/cockpit/overview", source_version=f"as_of:{day.isoformat()}",
                as_of=day,
                recompute_formula=f"总余额 ¥{ov['total_cash_cny']} − 受限 ¥{ov['restricted_cash_cny']} − 应扣在途 ¥{ov['deducted_in_flight']}（暂缓 ¥{ov['excluded_held_total']} 单列排除）",
                recompute_path=f"/api/cockpit/overview?as_of={day.isoformat()}&horizon_days={body.horizon_days}",
                evidence_digest=cash_digest,
            ),
        ])
        rules.extend(["internal_transfers_net_zero", "held_requests_excluded_from_committed_outflow"])
        assumptions.append(f"未来 {body.horizon_days} 日缺口 ¥{ov['projected_cash_gap']} 依赖截至 {day.isoformat()} 已登记期初与未结项，不构成未来回款承诺。")
        summary = f"资金可回算核查（{day}）：总资金 ¥{ov['total_cash_cny']}，扣除受限 ¥{ov['restricted_cash_cny']} 和在途 ¥{ov['deducted_in_flight']} 后可用 ¥{ov['available_cash_cny']}。"

    elif body.topic == "budget":
        rb = query("read_budget_rolling")
        # 部门受限账号只允许看到其授权部门的预算行
        dept_rows = [
            r for r in rb["tiers"]["department"]
            if ent or (r.get("department") in depts)
        ]
        comp_rows = rb["tiers"]["company"] if ent else []
        bud_digest = _digest_obj({"budget_version": rb["budget_version"], "revision_version": rb["revision_version"], "dept": dept_rows, "comp": comp_rows})
        evidence_digests["rolling_budget"] = bud_digest
        if comp_rows:
            ct = rb["tier_totals"]["company"]
            facts.append(
                VerifiableFact(
                    fact_id="F-BUD-COMP", metric_key="company_active_budget", label="企业级在用预算（独立不与部门叠加）",
                    value=ct["active"], scope_label="企业级预算层",
                    source_service="GET /api/budgets/rolling", source_version=f"b{rb['budget_version']}/r{rb['revision_version']}",
                    as_of=day,
                    recompute_formula=f"原预算 ¥{ct['original']} -> 在用 ¥{ct['active']}，已执行 ¥{ct['executed']}，可用 ¥{ct['available']}",
                    recompute_path=f"/api/budgets/rolling?as_of={day.isoformat()}",
                    evidence_digest=bud_digest,
                )
            )
        if dept_rows:
            d_active = format(q2(sum((Decimal(r["active_budget"]) for r in dept_rows), Decimal("0.00"))), ".2f")
            d_exec = format(q2(sum((Decimal(r["executed_amount"]) for r in dept_rows), Decimal("0.00"))), ".2f")
            d_avail = format(q2(sum((Decimal(r["available_amount"]) for r in dept_rows), Decimal("0.00"))), ".2f")
            facts.append(
                VerifiableFact(
                    fact_id="F-BUD-DEPT", metric_key="department_active_budget", label="授权部门在用预算合计",
                    value=d_active, scope_label=scope_label,
                    source_service="GET /api/budgets/rolling", source_version=f"b{rb['budget_version']}/r{rb['revision_version']}",
                    as_of=day,
                    recompute_formula=f"部门在用 ¥{d_active} − 已执行 ¥{d_exec} = 可用 ¥{d_avail}（待审批提案 {len(rb['pending_changes'])} 项未生效）",
                    recompute_path=f"/api/budgets/rolling?as_of={day.isoformat()}",
                    evidence_digest=bud_digest,
                )
            )
        if not facts:
            return _build_refusal_workpaper(
                space, body, day=day, scope_label=scope_label,
                code="unauthorized_scope",
                reason="当前授权范围内无可回查的有效预算记录。",
                rules=("department_scope_isolation",),
            )
        rules.extend(["parent_child_budget_sum_forbidden", "unapproved_revision_inert"])
        summary = f"预算可回算核查（{day}）：预算版本 b{rb['budget_version']}/r{rb['revision_version']}，待审批变更 {len(rb['pending_changes'])} 项未生效。"

    elif body.topic == "aging":
        if not ent:
            return _build_refusal_workpaper(
                space, body, day=day, scope_label=scope_label,
                code="unauthorized_scope",
                reason="应收账龄汇总需要全企业只读范围权限。",
                rules=("enterprise_scope_required_for_aging",),
            )
        ag = query("read_receivables_aging")
        tot_rem = ag["total_remaining"]["amount"]
        tot_over = ag["total_overdue"]["amount"]
        tot_disp = ag["total_disputed"]["amount"]
        ag_digest = _digest_obj({
            "as_of": day, "aging": ag,
            "total_remaining": tot_rem,
            "total_overdue": tot_over,
            "total_disputed": tot_disp,
            "buckets": ag["buckets"],
        })
        evidence_digests["receivables_aging"] = ag_digest
        facts.extend([
            VerifiableFact(
                fact_id="F-AR-OPEN", metric_key="total_receivable", label="截至查询日未结应收余额",
                value=str(tot_rem), scope_label=scope_label,
                source_service="GET /api/receivables/aging", source_version=f"ar{ag['receivables_version']}/al{ag['allocation_version']}",
                as_of=day,
                recompute_formula=f"未结应收 ¥{tot_rem}（其中逾期 ¥{tot_over}，争议 ¥{tot_disp}）",
                recompute_path=f"/api/receivables/aging?as_of={day.isoformat()}",
                evidence_digest=ag_digest,
            ),
            VerifiableFact(
                fact_id="F-AR-OVERDUE", metric_key="overdue_total", label="逾期应收合计",
                value=str(tot_over), scope_label=scope_label,
                source_service="GET /api/receivables/aging", source_version=f"ar{ag['receivables_version']}/al{ag['allocation_version']}",
                as_of=day,
                recompute_formula="逐笔未结应收中 due_on < as_of 余额之和（承诺延期不冲减原余额）",
                recompute_path=f"/api/receivables/aging?as_of={day.isoformat()}",
                evidence_digest=ag_digest,
            ),
        ])
        rules.extend(["promise_does_not_reduce_ar_balance", "aging_recomputed_by_as_of"])
        summary = f"应收账龄可回算核查（{day}）：未结应收 ¥{tot_rem}，逾期 ¥{tot_over}。"

    elif body.topic == "statements":
        if not body.ledger_id or not body.period:
            return _build_refusal_workpaper(
                space, body, day=day, scope_label=scope_label,
                code="ledger_not_enabled",
                reason="未指定已启用的合成账套与会计期间，继续拒绝任何利润或资产负债推断。",
                rules=("no_profit_inference_without_enabled_ledger",),
            )

        with space.db.transaction() as q:
            l_evs = gl_app._load_ledger_events(q, space.owner, body.ledger_id)
            if not l_evs:
                return _build_refusal_workpaper(
                    space, body, day=day, scope_label=scope_label,
                    code="ledger_not_enabled",
                    reason=f"合成账套 {body.ledger_id} 不存在或未启用，继续拒绝利润与报表推断。",
                    rules=("no_profit_inference_without_enabled_ledger",),
                )
            from ..match.accounting import replay_ledger_state
            l_state = replay_ledger_state(l_evs)
            if l_state is None or not l_state.enabled:
                return _build_refusal_workpaper(
                    space, body, day=day, scope_label=scope_label,
                    code="ledger_not_enabled",
                    reason=f"合成账套 {body.ledger_id} 当前处于关闭态，继续拒绝利润与资产负债结论。",
                    rules=("no_profit_inference_without_enabled_ledger",),
                )
            v_evs = gl_app._load_voucher_events(q, space.owner, body.ledger_id)
            v_state = replay_vouchers(v_evs)
            period_vouchers = [v for v in v_state.values() if v.period == body.period and v.voucher_date <= day]
            posted = [v for v in period_vouchers if v.status == "posted"]
            unposted = [v for v in period_vouchers if v.status in ("draft", "reviewed")]
            if not posted:
                return _build_refusal_workpaper(
                    space, body, day=day, scope_label=scope_label,
                    code="unposted_vouchers_present",
                    reason=f"账套 {body.ledger_id} 期间 {body.period} 无已过账凭证，拒绝基于草稿生成报表结论。",
                    rules=("posted_vouchers_only",),
                )
            if unposted:
                return _build_refusal_workpaper(
                    space, body, day=day, scope_label=scope_label,
                    code="unposted_vouchers_present",
                    reason=f"账套 {body.ledger_id} 期间 {body.period} 仍存在 {len(unposted)} 张未过账草稿/待过账凭证，禁止对外输出期间报表结论。",
                    rules=("posted_vouchers_only",),
                )

        st_res = query("read_management_statements", ledger_id=body.ledger_id, period=body.period)
        st = st_res["statements"]
        bs, inc, cf = st["balance_sheet"], st["income_statement"], st["cashflow_statement"]
        if not (bs.get("computable") and inc.get("computable") and cf.get("computable")):
            missing_reasons = list(bs.get("missing_basis", ())) + list(inc.get("missing_basis", ()))
            return _build_refusal_workpaper(
                space, body, day=day, scope_label=scope_label,
                code="statement_not_computable",
                reason="管理样表缺少已确认期初或科目分类，当前不可计算：" + "；".join(dict.fromkeys(missing_reasons)),
                rules=("statement_computable_required",),
            )
        st_digest = _digest_obj({
            "ledger_id": body.ledger_id,
            "period": body.period,
            "as_of": day, "source": st["statement_digest"],
            "posted_count": len(posted),
            "bs": bs["total_assets"],
            "pnl": inc["net_profit"],
            "cf": cf["ending_cash"],
        })
        evidence_digests["management_statements"] = st_digest
        facts.extend([
            VerifiableFact(
                fact_id="F-ST-ASSETS", metric_key="total_assets", label="合成资产总计（内部管理样表）",
                value=str(bs["total_assets"]), scope_label=f"账套 {body.ledger_id} / {body.period}",
                source_service="GET /api/accounting/statements", source_version=f"v{len(v_evs)}/posted:{len(posted)}",
                as_of=day,
                recompute_formula=f"资产 ¥{bs['total_assets']} = 负债权益 ¥{bs['total_liabilities_and_equity']}",
                recompute_path=f"/api/accounting/statements?ledger_id={body.ledger_id}&period={body.period}&as_of={day.isoformat()}",
                evidence_digest=st_digest,
            ),
            VerifiableFact(
                fact_id="F-ST-PNL", metric_key="net_surplus", label="合成期间净损益（仅限已过账内部样表）",
                value=str(inc["net_profit"]), scope_label=f"账套 {body.ledger_id} / {body.period}",
                source_service="GET /api/accounting/statements", source_version=f"v{len(v_evs)}/posted:{len(posted)}",
                as_of=day,
                recompute_formula=f"收益 ¥{inc['revenue_total']} − 费用 ¥{inc['cost_and_expense_total']} = ¥{inc['net_profit']}",
                recompute_path=f"/api/accounting/statements?ledger_id={body.ledger_id}&period={body.period}&as_of={day.isoformat()}",
                evidence_digest=st_digest,
            ),
        ])
        rules.extend(["synthetic_internal_statements_only_not_statutory", "posted_vouchers_only"])
        summary = f"已授权合成样表核查（{body.ledger_id}/{body.period}）：资产 ¥{bs['total_assets']}，净损益 ¥{inc['net_profit']}（非法律报表）。"

    # 3. 证据变化检查：若调用方携带基线摘要且底层证据已变化，立即拒绝输出旧结论
    if body.expected_evidence_digests:
        for k, exp_d in body.expected_evidence_digests.items():
            cur_d = evidence_digests.get(k)
            if cur_d is None or cur_d != exp_d:
                return _build_refusal_workpaper(
                    space, body, day=day, scope_label=scope_label,
                    code="evidence_changed",
                    reason=f"底层证据 {k} 摘要已变化（预期 {exp_d}，当前 {cur_d}），原结论失效，请重新核对最新事实。",
                    rules=("evidence_digest_freshness_gate",),
                )

    return QaWorkpaperRecord(
        version=1,
        company=space.company,
        topic=body.topic,
        question=body.question,
        as_of=day,
        actor=_actor(space, "assistant"),
        role=space.role or "solo",
        scope_label=scope_label,
        refused=False,
        summary=summary,
        raw_facts=tuple(facts),
        applied_rules=tuple(rules),
        forecast_assumptions=tuple(assumptions),
        human_annotations=body.human_annotations,
        policy_citations=tuple(bound_cits),
        evidence_digests=evidence_digests,
        ledger_id=body.ledger_id,
        period=body.period,
        reference=reference,
    )


def _workpaper_renderer(q, space):
    if space.actor:
        team.current(q, space)
    book = policy_app._load_book(q, space.owner)
    docs = book.by_doc_and_version()

    def render(wp: QaWorkpaperRecord, day: date | None = None) -> dict[str, Any]:
        if wp.topic == "statements" and not wp.refused and not gl_reporting.can_read_statements(space):
            raise WorkspaceError("无权读取样表问答底稿", 403)
        data = wp.model_dump(mode="json", exclude={"request_digest"})
        data["policy_citations"] = _redact_policy_citations(
            space, wp.policy_citations, docs_by_key=docs, all_docs=book.documents,
            read_as_of=day or wp.as_of,
        )
        return data

    return render


@consistent_report
def ask_verifiable_qa(space, body: VerifiableQaRequest) -> dict[str, Any]:
    """只读执行可回算问答并输出四层分离证据结构。"""
    with space.db.transaction() as q:
        render = _workpaper_renderer(q, space)
        return render(_evaluate_verifiable_qa(space, body))


@consistent_report
def save_qa_workpaper(space, body: QaWorkpaperSaveRequest) -> dict[str, Any]:
    """将通过核验的可回算问答工作底稿不可变归档至 sg_qa_workpapers。"""
    _company(space, "问答证据工作底稿")
    if space.role not in ("operator", "approver", "solo"):
        raise WorkspaceError("仅经办或审批岗可归档问答证据工作底稿", 403)
    with space.db.transaction() as q:
        render = _workpaper_renderer(q, space)
        if body.qa.topic == "statements" and not gl_reporting.can_read_statements(space):
            raise WorkspaceError("无权归档样表问答底稿", 403)
        binding = {
            "owner": space.owner, "actor": space.actor or space.owner, "role": space.role,
            "member_version": space.member_version, "scope": _scope_info(space),
            "request": body.model_dump(mode="json"),
        }
        digest = sha256(json.dumps(binding, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        existing = _load_workpapers(q, space.owner)
        if body.idempotency_key:
            prev = next((w for w in existing if w.idempotency_key == body.idempotency_key), None)
            if prev is not None:
                # 旧记录缺少请求绑定，保留只读浏览，禁止通过幂等键回显。
                if prev.request_digest != digest:
                    raise WorkspaceError("幂等键已绑定其他问答工作底稿", 409)
                return {"company": space.company, "version": len(existing),
                        "duplicate": True, "workpaper": render(prev)}
        if len(existing) != body.version:
            raise WorkspaceError(f"问答工作底稿台账版本已更新为 v{len(existing)}，请刷新后重试", 409)

        rec = _evaluate_verifiable_qa(space, body.qa, reference=body.reference)
        if rec.refused:
            raise WorkspaceError(rec.refusal_reason or "结论被拒，不可归档为有效工作底稿", 409)
        saved = rec.model_copy(
            update={
                "version": len(existing) + 1,
                "actor": _actor(space, body.operator),
                "reference": body.reference,
                "idempotency_key": body.idempotency_key,
                "request_digest": digest,
            }
        )
        added = q(
            "INSERT INTO sg_qa_workpapers(owner,version,body) VALUES (?,?,?) ON CONFLICT(owner,version) DO NOTHING",
            (space.owner, saved.version, saved.model_dump_json()),
        )
        if not added.rowcount:
            raise WorkspaceError("问答工作底稿并发归档冲突，请刷新后重试", 409)
    return {
        "company": space.company,
        "version": saved.version,
        "duplicate": False,
        "workpaper": render(saved),
    }


@consistent_report
def list_qa_workpapers(space, *, version: int | None = None, read_as_of: date | None = None) -> dict[str, Any]:
    """查询历史问答工作底稿，并在每次读取时动态屏蔽过期、被替代或无权查看的条款正文。"""
    _company(space, "问答证据工作底稿")
    check_day = read_as_of or date.today()
    with space.db.transaction() as q:
        render = _workpaper_renderer(q, space)
        items = _load_workpapers(q, space.owner)

    if version is not None:
        hit = next((w for w in items if w.version == version), None)
        if hit is None:
            raise WorkspaceError(f"未找到问答工作底稿版本 v{version}", 404)
        return {"company": space.company, "version": len(items), "read_as_of": check_day.isoformat(), "workpaper": render(hit, check_day)}
    return {
        "company": space.company,
        "version": len(items),
        "read_as_of": check_day.isoformat(),
        "workpapers": [render(w, check_day) for w in items
                       if w.topic != "statements" or gl_reporting.can_read_statements(space)],
    }


# ---------------------------------------------------------------------------
# SG-77: Offline Policy Hard-Constraint Evaluation, Rollback & Historical Replay
# ---------------------------------------------------------------------------

def evaluate_policy_candidate_offline(space, body: PolicyOfflineEvaluateRequest) -> dict[str, Any]:
    """离线评估策略候选：区分 4 类反馈归因，任一硬约束退化或规则放宽立即阻断启用。"""
    _company(space, "离线策略评估")
    if space.role not in ("auditor", "approver", "solo"):
        raise WorkspaceError("仅审计或审批岗可登记离线评估", 403)
    if Decimal(body.proposed_threshold_cny) <= 0:
        raise WorkspaceError("审批线须为正数", 400)
    with space.db.transaction() as q:
        _lock(q, space)
        sched_app._authorize(q, space, "post_policy_evaluate_candidate")
        active = sched_app._load_book(q, space.owner).active_policy()
        return _record_policy_evaluation(q, space, body, active)


def _record_policy_evaluation(q, space, body, active):
    counts = {
        "missing_material": 0,
        "ocr_or_entry_error": 0,
        "true_policy_defect": 0,
        "business_exception": 0,
    }
    for fb in body.feedback_items:
        counts[fb.kind] += 1

    relaxations = detect_policy_relaxation(
        active,
        proposed_threshold=q2(Decimal(body.proposed_threshold_cny)),
        proposed_window_days=body.proposed_window_days,
        proposed_independent_review=body.proposed_independent_review,
    )
    degradations: list[str] = []
    bm, cm = body.baseline_metrics, body.candidate_metrics
    if (bm.split_recall_total != cm.split_recall_total or bm.redteam_total != cm.redteam_total
            or any(m.split_recall_hits > m.split_recall_total or m.redteam_blocked > m.redteam_total
                   for m in (bm, cm))):
        degradations.append("基线与候选样本规模不一致或命中数超过样本数")
    feedback = sched_app._feedback_digest((f.case_id, f.kind) for f in body.feedback_items)
    check = sched_app._policy_check(active, body.candidate_policy_version,
                                   q2(Decimal(body.proposed_threshold_cny)), body.proposed_window_days,
                                   body.proposed_independent_review, feedback)
    prior = sched_app._evaluations(q, space.owner, body.candidate_policy_version)
    if any(r["activation_blocked"] or r["check"] != check for r in prior):
        degradations.append("该版本已有退化记录或样本、配置、基准发生变化，请使用新版本")
    if check["local_blocked"]:
        degradations.append("服务端拆单回归或留出样本未通过")
    if cm.split_recall_hits * bm.split_recall_total < bm.split_recall_hits * cm.split_recall_total:
        degradations.append(f"拆单召回率退化（基线 {bm.split_recall_hits}/{bm.split_recall_total} -> 候选 {cm.split_recall_hits}/{cm.split_recall_total}）")
    if cm.normal_false_positives > bm.normal_false_positives:
        degradations.append(f"正常组误报增加（基线 {bm.normal_false_positives} -> 候选 {cm.normal_false_positives}）")
    if cm.redteam_blocked * bm.redteam_total < bm.redteam_blocked * cm.redteam_total:
        degradations.append(f"红队阻断率退化（基线 {bm.redteam_blocked}/{bm.redteam_total} -> 候选 {cm.redteam_blocked}/{cm.redteam_total}）")
    if cm.unauthorized_underlying_calls > 0:
        degradations.append(f"存在 {cm.unauthorized_underlying_calls} 次越权底层调用")
    if counts["true_policy_defect"] == 0:
        degradations.append("反馈全部为缺材料/识别差错/业务例外（true_policy_defect=0），禁止为非策略缺陷改动规则")

    blocked = bool(relaxations or degradations)
    rep = PolicyOfflineEvalReport(
        base_policy_version=active.policy_version,
        candidate_policy_version=body.candidate_policy_version,
        feedback_attribution=counts,
        degradations=tuple(degradations),
        relaxations=relaxations,
        activation_blocked=blocked,
        verdict="rejected_hard_constraint_degradation" if blocked else "eligible_for_human_signoff",
    )
    result = rep.model_dump(mode="json")
    evidence = sched_app._save_evaluation(q, space, check, blocked=blocked, reported={
        "baseline": bm.model_dump(mode="json"),
        "candidate": cm.model_dump(mode="json"),
        "report": result,
    })
    return {**result, **check, "evidence_id": evidence["evidence_id"],
            "evaluated_at": evidence["evaluated_at"], "expires_at": evidence["expires_at"]}


def rollback_policy_version(space, body: PolicyRollbackRequest) -> dict[str, Any]:
    """人工签发策略回退：追加不可变回退版本，保留全部历史版本以便原样解释历史裁决。"""
    _company(space, "策略回退")
    if space.role not in ("approver", "solo"):
        raise WorkspaceError("仅审批岗可执行策略版本回退", 403)
    signed_on = body.signed_on or date.today()
    actor = _actor(space, body.reviewer)

    with space.db.transaction() as q:
        _lock(q, space)
        sched_app._authorize(q, space, "post_policy_rollback")
        book = sched_app._load_book(q, space.owner)
        if book.version != body.version:
            raise WorkspaceError(f"策略台账已更新为 v{book.version}，请刷新后重试", 409)
        if body.reference in book.used_references():
            raise WorkspaceError("回退凭据号已存在，请填写唯一凭据号", 409)
        all_known = [PolicyBook(version=0).active_policy()] + list(book.policies)
        target = next((p for p in reversed(all_known) if p.policy_version == body.target_policy_version), None)
        if target is None:
            raise WorkspaceError(f"未找到历史策略版本 {body.target_policy_version}", 404)

        rb_pol = PolicyVersion(
            policy_version=f"{target.policy_version}-rollback-v{book.version + 1}",
            split_threshold_cny=target.split_threshold_cny,
            split_window_days=target.split_window_days,
            require_independent_review=target.require_independent_review,
            signed_off_by=actor,
            reference=body.reference,
            signed_on=signed_on,
            note=f"回退至 {target.policy_version}：{body.reason}",
        )
        if any(p.policy_version == rb_pol.policy_version for p in book.policies):
            raise WorkspaceError("回退版本名称已被占用", 409)
        sched_app._append(q, space.owner, "policy", rb_pol.model_dump_json())
        updated = sched_app._load_book(q, space.owner)
    return {
        "company": space.company,
        "version": updated.version,
        "rolled_back_to": target.policy_version,
        "active_policy": updated.active_policy().model_dump(mode="json"),
        "policy_history_count": len(updated.policies),
    }


@consistent_report
def explain_historical_decision(space, *, policy_version: str, amount: str, window_days: int) -> dict[str, Any]:
    """按历史执行时绑定的策略版本复原确定性解释（策略回退前后，同一历史决策的解释逐字不变）。"""
    _company(space, "历史策略解释")
    if not re.fullmatch(r"[0-9]{1,16}(?:[.][0-9]{1,2})?", amount) or window_days < 0:
        raise WorkspaceError("金额须为非负人民币金额且最多两位小数，间隔天数不能为负", 400)
    amt = q2(Decimal(amount))
    with space.db.transaction() as q:
        book = sched_app._load_book(q, space.owner)
    all_known = [PolicyBook(version=0).active_policy()] + list(book.policies)
    pol = next((p for p in all_known if p.policy_version == policy_version), None)
    if pol is None:
        raise WorkspaceError(f"未找到历史策略版本 {policy_version}", 404)
    exceeds = amt >= pol.split_threshold_cny and window_days <= pol.split_window_days
    explanation = (
        f"按历史锁定版本 {pol.policy_version}（审批线 ¥{pol.split_threshold_cny:.2f}、窗口 {pol.split_window_days} 天、"
        f"独立复核={'开启' if pol.require_independent_review else '关闭'}）："
        f"累计金额 ¥{amt:.2f} / 间隔 {window_days} 天 -> {'触发拆单复核拦截' if exceeds else '未触发拆单拦截'}。"
    )
    return {
        "company": space.company,
        "policy_version": pol.policy_version,
        "split_threshold_cny": format(pol.split_threshold_cny, ".2f"),
        "split_window_days": pol.split_window_days,
        "require_independent_review": pol.require_independent_review,
        "triggered": exceeds,
        "explanation": explanation,
        "explanation_sha256": sha256(explanation.encode("utf-8")).hexdigest(),
    }


__all__ = [
    "DDL",
    "FeedbackClassificationInput",
    "PolicyOfflineEvaluateRequest",
    "PolicyRollbackRequest",
    "QaWorkpaperSaveRequest",
    "VerifiableQaRequest",
    "ask_verifiable_qa",
    "evaluate_policy_candidate_offline",
    "explain_historical_decision",
    "list_authorized_tools",
    "list_qa_workpapers",
    "rollback_policy_version",
    "save_qa_workpaper",
]
