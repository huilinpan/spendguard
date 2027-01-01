"""财务主管受控问答与可编辑经营分析简报草稿服务（SG-38 · P2）。

硬约束：
1. 所有金额严格从授权指标服务（SG-35 驾驶舱、SG-36 月结底稿、SG-37 制度库）读取，逐项带可回查引用。
2. 遇到无总账/无凭证支撑的问题（如净利润、毛利率、权责收入、资产负债表、预测股价）或写操作指令（自动转账/过账/发信）明确拒绝。
3. 简报草稿按不可变版本保存至 `sg_exec_briefings`，支持修改标题/批注，但不允许篡改底层指标数值，恒设 auto_sent=False。
"""
from __future__ import annotations

from datetime import date
from typing import Any

from ..contracts.executive_brief import (
    BriefingSection,
    ExecutiveBriefingDraft,
    ExecutiveQaResponse,
    VerifiedMetricCitation,
)
from ..match.closing import parse_period_bounds
from . import cockpit as cockpit_app, policy_kb as policy_app, workpaper as wp_app
from .report_snapshot import consistent_report
from .workspace import WorkspaceError

DDL = (
    """CREATE TABLE IF NOT EXISTS sg_exec_briefings (
        owner TEXT NOT NULL REFERENCES sg_accounts(id),
        version INTEGER NOT NULL,
        body TEXT NOT NULL,
        PRIMARY KEY(owner, version))""",
)

REFUSE_PATTERNS: tuple[tuple[str, str], ...] = (
    ("净利润", "缺少完整复式记账科目、收入确认与总账过账凭据，不得推算净利润。"),
    ("利润", "现金流收支不等于会计利润，缺少总账依据，不得生成无法核验的利润结论。"),
    ("应纳税额", "缺少计税依据与已过账税务凭据。"),
    ("净资产", "缺少已过账的资产、负债科目。"),
    ("总资产", "缺少完整会计科目与资产台账。"),
    ("毛利", "缺少存货成本结转与收入确认底稿，无法核验毛利率。"),
    ("资产负债", "当前未建立完整复式记账总账体系，不得伪造资产负债表指标。"),
    ("营业收入", "资金回款不等于权责发生制营业收入，缺少收入确认依据。"),
    ("自动付款", "系统严格禁止自动发起付款、转账或过账，须经人工审批与出纳操作。"),
    ("自动转账", "系统严格禁止自动转账，所有资金调度仅提供只读建议。"),
    ("外发邮件", "系统严格禁止对外发送邮件或消息，简报仅保存为本地可编辑草稿。"),
    ("保证", "不得对未来未确认回款或经营结果作出无法核验的保证性结论。"),
)


def _company(space) -> None:
    if not space.company:
        raise WorkspaceError("财务主管问答与经营简报仅限已登录企业使用", 403)


def _lock(q, space) -> None:
    if space.db.url:
        q("SELECT id FROM sg_accounts WHERE id=? FOR UPDATE", (space.owner,)).fetchone()


def _load_briefings(q, owner: str) -> list[ExecutiveBriefingDraft]:
    rows = q(
        "SELECT version,body FROM sg_exec_briefings WHERE owner=? ORDER BY version",
        (owner,),
    ).fetchall()
    return [ExecutiveBriefingDraft.model_validate_json(b) for _, b in rows]


def _build_citations(ov: dict[str, Any], as_of: date) -> dict[str, VerifiedMetricCitation]:
    return {
        "total_cash_cny": VerifiedMetricCitation(
            metric_key="total_cash_cny",
            label="企业资金总余额（折人民币）",
            value=ov["total_cash_cny"] if ov["total_cash_cny"] is not None else "缺外币汇率暂不可合并",
            source_service="GET /api/cockpit/overview",
            as_of=as_of,
            recomputable_ref=f"cockpit.drilldown.cash (as_of={as_of.isoformat()})",
        ),
        "available_cash_cny": VerifiedMetricCitation(
            metric_key="available_cash_cny",
            label="当前可用资金（总余额−在途）",
            value=ov["available_cash_cny"] if ov["available_cash_cny"] is not None else "缺外币汇率",
            source_service="GET /api/cockpit/overview",
            as_of=as_of,
            recomputable_ref=f"cockpit.available_cash_cny (in_flight={ov['in_flight_amount']})",
        ),
        "projected_cash_gap": VerifiedMetricCitation(
            metric_key="projected_cash_gap",
            label="未来预测最大资金缺口",
            value=ov["projected_cash_gap"],
            source_service="GET /api/cockpit/overview",
            as_of=as_of,
            recomputable_ref=f"treasury.forecast (min_balance={ov['forecast_min_balance']}, first_gap_day={ov['first_gap_day']})",
        ),
        "budget_utilized": VerifiedMetricCitation(
            metric_key="budget_utilized",
            label="预算总占用（预占+承诺）",
            value=ov["budget_utilized"],
            source_service="GET /api/cockpit/overview",
            as_of=as_of,
            recomputable_ref=f"budgets.variance (limit={ov['budget_limit']}, ratio={ov['budget_utilization_ratio']})",
        ),
        "overdue_receivables": VerifiedMetricCitation(
            metric_key="overdue_receivables",
            label="逾期未结应收合计",
            value=ov["overdue_receivables"],
            source_service="GET /api/cockpit/overview",
            as_of=as_of,
            recomputable_ref=f"cockpit.drilldown.overdue_receivables (total_ar={ov['total_open_receivables']})",
        ),
        "due_payables": VerifiedMetricCitation(
            metric_key="due_payables",
            label="截至当日到期应付合计",
            value=ov["due_payables"],
            source_service="GET /api/cockpit/overview",
            as_of=as_of,
            recomputable_ref=f"cockpit.drilldown.due_payables (total_ap={ov['total_open_payables']})",
        ),
    }


@consistent_report
def ask_executive_question(space, body) -> dict[str, Any]:
    """基于授权指标服务与本企业制度库回答财务主管问题，拒绝无法核验结论。"""
    _company(space)
    q_text = body.question.strip()
    day = body.as_of or date.today()
    role = space.role or "solo"

    blocked: list[str] = []
    for kw, reason in REFUSE_PATTERNS:
        if kw in q_text:
            blocked.append(f"{kw}：{reason}")
    if blocked:
        resp = ExecutiveQaResponse(
            company=space.company,
            as_of=day,
            role=role,
            question=q_text,
            topic="refused",
            refused=True,
            refusal_reason=blocked[0],
            answer_summary="已拒绝生成无法核验或越权操作的结论：" + " ".join(blocked),
            unverifiable_claims_blocked=tuple(blocked),
        )
        return resp.model_dump(mode="json")

    ov = cockpit_app.get_cockpit_overview(space, as_of=day, horizon_days=body.horizon_days)
    cits = _build_citations(ov, day)
    pol_hits: tuple[dict[str, Any], ...] = ()
    if any(k in q_text for k in ("制度", "条款", "审批", "差旅", "规定", "政策")):
        ps = policy_app.search_policies(space, query=q_text, as_of=day)
        pol_hits = tuple(ps["hits"][:5])
        if not pol_hits or any(c["kind"] == "overlapping_active_conflict" for c in ps["conflicts"]):
            return _refusal(space, day, role, q_text, ps["notice"])
    cash_question = any(k in q_text for k in ("缺口", "缺钱", "资金", "余额", "现金流"))
    overview = any(k in q_text for k in ("总览", "概览", "经营分析", "经营情况", "财务汇总", "财务状况"))
    if not ov["consolidated_cny_available"] and (cash_question or overview):
        return _refusal(space, day, role, q_text, "缺少有效外币汇率，无法核实企业合并可用资金。")

    findings: list[str] = []
    selected_cits: list[VerifiedMetricCitation] = []
    if cash_question:
        topic = "cash_gap"
        selected_cits = [cits["total_cash_cny"], cits["available_cash_cny"], cits["projected_cash_gap"], cits["due_payables"]]
        findings.append(f"截至 {day} 折算总资金 ¥{cits['total_cash_cny'].value}，排除受限资金并扣除在途 ¥{ov['in_flight_amount']} 后可用资金 ¥{cits['available_cash_cny'].value}。")
        findings.append(f"未来 {body.horizon_days} 日预计最低结余 ¥{ov['forecast_min_balance']}，最大缺口 ¥{ov['projected_cash_gap']}（暂缓申请 ¥{ov['excluded_held_total']} 已单列排除）。")
        summary = f"资金与缺口核查完成：可用资金 ¥{cits['available_cash_cny'].value}，未来 {body.horizon_days} 日预计缺口 ¥{ov['projected_cash_gap']}。"
    elif any(k in q_text for k in ("预算", "偏差", "超支", "预警")):
        topic = "budget_variance"
        selected_cits = [cits["budget_utilized"]]
        findings.append(f"预算总限额 ¥{ov['budget_limit']}，已占（预占+承诺）¥{ov['budget_utilized']}，可用 ¥{ov['budget_available']}，综合执行率 {ov['budget_utilization_ratio']}。")
        findings.append(f"预算分级统计：超支 {ov['budget_over_count']} 项、预警 {ov['budget_warning_count']} 项、关注 {ov['budget_watch_count']} 项（与合同额度独立核算）。")
        summary = f"预算执行偏差核查完成：已占 ¥{ov['budget_utilized']}（执行率 {ov['budget_utilization_ratio']}），超支 {ov['budget_over_count']} 项、预警 {ov['budget_warning_count']} 项。"
    elif any(k in q_text for k in ("应收", "逾期", "回款", "客户")):
        topic = "receivable_anomaly"
        selected_cits = [cits["overdue_receivables"]]
        findings.append(f"真实未结应收合计 ¥{ov['total_open_receivables']}，其中逾期应收 ¥{ov['overdue_receivables']}（共 {len(ov['drilldown']['overdue_receivables'])} 笔逾期明细可回查）。")
        summary = f"应收异常核查完成：未结应收 ¥{ov['total_open_receivables']}，逾期应收 ¥{ov['overdue_receivables']}。"
    elif pol_hits:
        topic = "policy_guidance"
        findings.append(f"命中本企业截至 {day} 的授权有效制度条款 {len(pol_hits)} 条，均附原始页码与 SHA-256 哈希。")
        summary = f"已从本企业授权制度库检索到 {len(pol_hits)} 条有效依据。"
    elif overview:
        topic = "overview"
        selected_cits = [cits["total_cash_cny"], cits["available_cash_cny"], cits["projected_cash_gap"], cits["budget_utilized"], cits["overdue_receivables"], cits["due_payables"]]
        findings.append(f"总资金 ¥{cits['total_cash_cny'].value}、可用 ¥{cits['available_cash_cny'].value}、预计缺口 ¥{ov['projected_cash_gap']}。")
        findings.append(f"到期应付 ¥{ov['due_payables']}、逾期应收 ¥{ov['overdue_receivables']}、预算执行率 {ov['budget_utilization_ratio']}、未闭案风险 {ov['open_risk_case_count']} 项。")
        summary = f"经营资金总览（{day}）：可用资金 ¥{cits['available_cash_cny'].value}，预算执行率 {ov['budget_utilization_ratio']}，逾期应收 ¥{ov['overdue_receivables']}。"

    else:
        return _refusal(space, day, role, q_text, "缺少可核验的指标或制度依据，请指定资金、预算、应收或经营总览。")

    resp = ExecutiveQaResponse(
        company=space.company,
        as_of=day,
        role=role,
        question=q_text,
        topic=topic,  # type: ignore[arg-type]
        refused=False,
        answer_summary=summary,
        findings=tuple(findings),
        metric_citations=tuple(selected_cits),
        policy_citations=pol_hits,
    )
    return resp.model_dump(mode="json")


def _refusal(space, day, role, question, reason):
    return ExecutiveQaResponse(company=space.company, as_of=day, role=role, question=question,
        topic="refused", refused=True, refusal_reason=reason, answer_summary=reason,
        unverifiable_claims_blocked=(reason,)).model_dump(mode="json")


def _visible_draft(space, draft, docs):
    # Re-authorize archived quotes on every read, including idempotent POST responses.
    result = draft.model_dump(mode="json")
    allowed = []
    for hit in draft.policy_citations:
        doc = docs.get((hit.get("doc_id"), hit.get("doc_version")))
        if doc is None or (space.role != "solo" and space.role not in doc.allowed_roles):
            continue
        if any(c.quote_sha256 == hit.get("quote_sha256") and c.quote == hit.get("quote")
               and (space.role == "solo" or space.role in c.allowed_roles) for c in doc.clauses):
            allowed.append(hit)
    result["policy_citations"] = allowed
    return result


def list_briefings(space) -> dict[str, Any]:
    _company(space)
    with space.db.transaction() as q:
        items = _load_briefings(q, space.owner)
        docs = policy_app._load_book(q, space.owner).by_doc_and_version()
    return {
        "company": space.company,
        "version": items[-1].version if items else 0,
        "drafts": [_visible_draft(space, d, docs) for d in items],
    }


@consistent_report
def save_briefing_draft(space, body) -> dict[str, Any]:
    """从授权指标与月结底稿生成并保存可编辑经营分析简报新版本（绝不编造金额、绝不自动外发）。"""
    _company(space)
    try:
        _, p_end = parse_period_bounds(body.period)
    except ValueError as exc:
        raise WorkspaceError(str(exc), 400) from exc
    day = min(body.as_of or p_end, p_end)

    ov = cockpit_app.get_cockpit_overview(space, as_of=day, horizon_days=body.horizon_days)
    wp_data = wp_app.get_workpapers(space, period=body.period, as_of=day)
    wp = wp_data["workpaper"]
    cits = _build_citations(ov, day)
    pol_hits: tuple[dict[str, Any], ...] = ()
    if body.policy_query:
        result = policy_app.search_policies(space, query=body.policy_query, as_of=day)
        if not result["hits"] or any(c["kind"] == "overlapping_active_conflict" for c in result["conflicts"]):
            raise WorkspaceError(result["notice"], 409)
        pol_hits = tuple(result["hits"][:5])

    if not ov["consolidated_cny_available"]:
        raise WorkspaceError("缺少有效汇率，不可生成合并资金简报", 409)
    sections = (
        BriefingSection(
            section_id="cash_and_gap",
            title="一、资金余额与现金流缺口",
            summary=f"截至 {day} 折算总资金 ¥{cits['total_cash_cny'].value}，可用资金 ¥{cits['available_cash_cny'].value}，未来 {body.horizon_days} 日预计最大缺口 ¥{ov['projected_cash_gap']}。",
            bullets=(
                f"企业人民币合计：¥{ov['cny_only_cash']}；成对内部调拨净额：¥{ov['paired_transfer_net_cny']}（单边未达 {ov['in_transit_transfer_count']} 笔）。",
                f"账本已付 ¥{ov['paid_amount']}、在途 ¥{ov['in_flight_amount']}；暂缓付款申请 ¥{ov['excluded_held_total']} 已单列排除。",
            ),
            metric_citations=(cits["total_cash_cny"], cits["available_cash_cny"], cits["projected_cash_gap"]),
        ),
        BriefingSection(
            section_id="budget_variance",
            title="二、预算执行与偏差预警",
            summary=f"预算总限额 ¥{ov['budget_limit']}，总占用 ¥{ov['budget_utilized']}（执行率 {ov['budget_utilization_ratio']}），超支 {ov['budget_over_count']} 项、预警 {ov['budget_warning_count']} 项。",
            bullets=(
                f"预算可用余额 ¥{ov['budget_available']}，与合同额度独立核算。",
            ),
            metric_citations=(cits["budget_utilized"],),
        ),
        BriefingSection(
            section_id="ar_ap_and_risk",
            title="三、往来异常与供应商风险",
            summary=f"截至 {day} 到期应付 ¥{ov['due_payables']}，逾期应收 ¥{ov['overdue_receivables']}，未闭案风险事项 {ov['open_risk_case_count']} 项。",
            bullets=(
                f"月结底稿阻断项：{wp['open_variance_report']['blocking_close_count']} 项（formal_close_executed=false）。",
            ),
            metric_citations=(cits["due_payables"], cits["overdue_receivables"]),
        ),
    )
    uncomp_notices = tuple(
        f"{m['name']}：暂不可计算（{m['explanation']}）"
        for m in wp["uncomputable_accounting_metrics"]
    )
    title = body.title.strip() if body.title and body.title.strip() else f"{space.company} {body.period} 财务经营分析简报（草稿）"

    with space.db.transaction() as q:
        _lock(q, space)
        existing = _load_briefings(q, space.owner)
        if body.idempotency_key:
            for prev in existing:
                if prev.idempotency_key == body.idempotency_key:
                    if (prev.period == body.period and prev.reference == body.reference and prev.as_of == day
                            and prev.author == body.author and prev.title == title and prev.editor_note == body.editor_note):
                        return {"company": space.company, "version": prev.version, "duplicate": True, "draft": _visible_draft(space, prev, policy_app._load_book(q, space.owner).by_doc_and_version())}
                    raise WorkspaceError("幂等键已绑定其他经营简报草稿", 409)
        if any(p.reference == body.reference for p in existing):
            raise WorkspaceError("简报凭据号已存在，请填写唯一凭据号", 409)
        next_ver = (existing[-1].version + 1) if existing else 1
        draft = ExecutiveBriefingDraft(
            company=space.company,
            period=body.period,
            as_of=day,
            version=next_ver,
            author=body.author,
            reference=body.reference,
            title=title,
            sections=sections,
            uncomputable_notices=uncomp_notices,
            policy_citations=pol_hits,
            editor_note=body.editor_note,
            idempotency_key=body.idempotency_key,
        )
        added = q(
            "INSERT INTO sg_exec_briefings(owner,version,body) VALUES (?,?,?) ON CONFLICT(owner,version) DO NOTHING",
            (space.owner, next_ver, draft.model_dump_json()),
        )
        if not added.rowcount:
            raise WorkspaceError("经营简报并发保存冲突，请刷新后重试", 409)
    return {"company": space.company, "version": next_ver, "duplicate": False, "draft": draft.model_dump(mode="json")}


__all__ = ["DDL", "ask_executive_question", "list_briefings", "save_briefing_draft"]
