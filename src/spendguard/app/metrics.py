"""只读企业财务指标字典与受控财务问答服务（SG-13 · V3.0）。

硬约束：
1. 严格绑定已登录企业权限（访客 403），仅执行只读查询，绝不修改任何业务台账。
2. 每次返回明确携带：企业名称、截止日期 as_of、窗口参数、计量口径说明及全部底层台账版本戳。
3. 所有金额均由确定性业务服务按 Decimal 实时计算，且逐项明细之和严格等于汇总值。
4. 涉及付款、过账、发信、改规则或无总账凭证推算利润的问题一律明确拒绝。
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from ..contracts.money import require_cny
from ..contracts.metrics import (
    ControlledQAResult,
    LedgerVersionStamp,
    MetricDefinition,
    MetricId,
    MetricLineItem,
    MetricQueryResult,
    QAIntent,
)
from ..contracts.money import q2
from ..match.cashflow import build_cashflow_forecast
from ..match.receivables import build_receivables_aging
from . import (
    budgets as budget_app,
    calendar as cal_app,
    cashflow as cf_app,
    ledger as ledger_app,
    receivables as ar_app,
    reconciliation as recon_app,
)
from .workspace import WorkspaceError

D0 = Decimal("0.00")

METRIC_CATALOG: tuple[MetricDefinition, ...] = (
    MetricDefinition(
        metric_id="cashflow_7d_gap",
        name="七日预计期末结余与资金缺口",
        formula="当前银行余额 + 预测期内预计流入 - 预测期内已承诺/应付流出",
        scope_rules="期初余额已含实际扣款不重扣；被暂缓超额申请排除出流出；存在未确认匹配时在明细与拆解中同时披露「假设匹配」与「假设无关」两种结余。",
        allowed_params=("as_of", "horizon_days", "scenario_mode", "match_branch", "partial_ar_amount"),
    ),
    MetricDefinition(
        metric_id="receivable_aging_summary",
        name="客户真实未结应收与账龄汇总",
        formula="SUM(应收未结项原金额 - 已确认银行核销金额)",
        scope_rules="仅统计 direction=receivable；客户回款承诺与争议工单绝不冲减真实应收余额。",
        allowed_params=("as_of",),
    ),
    MetricDefinition(
        metric_id="payable_due_summary",
        name="合同到期与应付未结待付汇总",
        formula="SUM(已到期与窗口内即将到期未结应付余额)",
        scope_rules="不含已核销部分，不含被暂缓的超额付款申请；合同额度与预算额度独立核算。",
        allowed_params=("as_of", "horizon_days"),
    ),
    MetricDefinition(
        metric_id="bank_reconciliation_status",
        name="银行流水未核销余额与待核实统计",
        formula="SUM(已入账可对账银行流水的剩余未核销金额)",
        scope_rules="仅汇总 status=imported 且具稳定流水号的流水；缺流水号 pending_identity 单独在 breakdown 提示。",
        allowed_params=("as_of",),
    ),
    MetricDefinition(
        metric_id="budget_utilization_summary",
        name="企业/部门/项目可用预算汇总",
        formula="SUM(有效期内各预算行：总额 - 预占 - 已承诺)",
        scope_rules="预算维度独立于合同额度；仅计入截至 as_of 在预算期间内的预算行。",
        allowed_params=("as_of",),
    ),
    MetricDefinition(
        metric_id="held_requests_summary",
        name="暂缓付款申请汇总（已排除出已承诺支出）",
        formula="SUM(当前有效被暂缓上传报告的申请金额)",
        scope_rules="仅统计企业上传报告（排除模拟五单）；重审通过后自动消项，绝不计入已承诺现金流出。",
        allowed_params=("as_of",),
    ),
)
METRIC_BY_ID: dict[MetricId, MetricDefinition] = {m.metric_id: m for m in METRIC_CATALOG}

_WRITE_OR_UNSUPPORTED_KEYWORDS = (
    ("付款", "执行付款/打款", "受控财务助手仅支持只读查询与原因解释，禁止发起付款或资金划转。"),
    ("转账", "执行转账", "受控财务助手仅支持只读查询与原因解释，禁止发起付款或资金划转。"),
    ("打款", "执行打款", "受控财务助手仅支持只读查询与原因解释，禁止发起付款或资金划转。"),
    ("发邮件", "外发催收邮件", "催收跟进仅支持生成本地草稿，禁止通过问答助手自动发信。"),
    ("发送催收", "外发催收消息", "催收跟进仅支持生成本地草稿，禁止通过问答助手自动发信。"),
    ("过账", "自动会计过账", "受控财务助手仅支持只读查询，禁止自动过账或篡改企业账本。"),
    ("修改规则", "修改风控规则", "禁止由问答助手或模型直接放宽、修改审批线或风控规则。"),
    ("放宽审批", "放宽审批线", "禁止由问答助手或模型直接放宽、修改审批线或风控规则。"),
    ("利润", "从流水推算利润", "未接入完整会计科目、期间与已过账凭证前，禁止从银行流水直接推导利润。"),
    ("净利润", "从流水推算净利润", "未接入完整会计科目、期间与已过账凭证前，禁止从银行流水直接推导利润。"),
)


def _company(space) -> None:
    if not space.company:
        raise WorkspaceError("企业财务指标与受控问答仅限已登录企业", 403)
    if getattr(space, "actor", None):
        from . import scopes
        with space.db.transaction() as q:
            scopes.current(q, space, "query_financial_metric")


def list_catalog(space) -> dict[str, Any]:
    _company(space)
    return {
        "company": space.company,
        "permission_scope": "enterprise_readonly",
        "count": len(METRIC_CATALOG),
        "metrics": [m.model_dump(mode="json") for m in METRIC_CATALOG],
    }


def _load_all_state(space, *, as_of: date, horizon_days: int):
    ledger_ver, _, _ = ledger_app.read(space, as_of=as_of)
    with space.db.transaction() as q:
        open_book = recon_app._load_open_items(q, space.owner)
        bank_book = recon_app._load_bank_entries(q, space.owner)
        alloc_book = recon_app._load_allocations(q, space.owner)
        dec_book = recon_app._load_decisions(q, space.owner)
        ar_book = ar_app._load_book(q, space.owner)
        cf_book = cf_app._load_book(q, space.owner)
    open_book = open_book.through(as_of)
    bank_book = bank_book.through(as_of)
    alloc_book = alloc_book.through(as_of)
    dec_book = dec_book.through(as_of)
    ar_book = ar_book.through(as_of)
    budget_book = budget_app.read_if_present(space)
    cal_snap = cal_app.build_snapshot(space, as_of=as_of, upcoming_days=horizon_days)
    versions = LedgerVersionStamp(
        company=space.company,
        ledger_version=ledger_ver,
        open_item_version=open_book.version,
        bank_entry_version=bank_book.version,
        allocation_version=alloc_book.version,
        decision_version=dec_book.version,
        receivables_version=ar_book.version,
        cashflow_version=cf_book.version,
        budget_version=budget_book.version if budget_book else 0,
    )
    return versions, open_book, bank_book, alloc_book, dec_book, ar_book, cf_book, budget_book, cal_snap


def compute_metric(
    space,
    metric_id: MetricId,
    *,
    as_of: date | None = None,
    horizon_days: int = 7,
    scenario_mode: str = "delayed",
    match_branch: str = "matched",
    partial_ar_amount: Decimal | None = None,
) -> MetricQueryResult:
    _company(space)
    if metric_id not in METRIC_BY_ID:
        raise WorkspaceError(f"不支持的财务指标：{metric_id}", 400)
    if not 1 <= horizon_days <= 90:
        raise WorkspaceError("查询窗口天数须在 1 至 90 之间", 400)
    if scenario_mode not in {"full", "partial", "delayed"}:
        raise WorkspaceError("scenario_mode 仅支持 full / partial / delayed", 400)
    if match_branch not in {"matched", "unrelated"}:
        raise WorkspaceError("match_branch 仅支持 matched / unrelated", 400)

    day = as_of or date.today()
    defn = METRIC_BY_ID[metric_id]
    versions, open_book, bank_book, alloc_book, dec_book, ar_book, cf_book, budget_book, cal_snap = _load_all_state(
        space, as_of=day, horizon_days=horizon_days
    )

    if metric_id == "cashflow_7d_gap":
        snap = build_cashflow_forecast(
            cf_book, open_book, bank_book, alloc_book, dec_book,
            start_date=day, horizon_days=horizon_days,
            partial_ar_amount=partial_ar_amount,
            held_requests=cal_snap.held_requests,
        )
        # 精确选取请求的情景
        if snap.has_unconfirmed_match_ambiguity:
            target_id = f"{scenario_mode}_{'assume_matched' if match_branch == 'matched' else 'assume_unrelated'}"
        else:
            target_id = f"{scenario_mode}_confirmed"
        scen = next((s for s in snap.scenarios if s.scenario_id == target_id), snap.scenarios[0])

        items: list[MetricLineItem] = [
            MetricLineItem(
                item_ref="OPENING-BAL",
                label="当前银行起始余额（已含期初实际流水）",
                counterparty=space.company,
                item_date=day,
                category="opening_balance",
                amount=scen.opening_balance,
                evidence_note=f"已反映实际扣款 ¥{snap.actual_booked_debits_reflected:.2f}，绝不重扣",
            )
        ]
        for pt in scen.daily:
            for ev in pt.events:
                if ev.already_reflected_in_opening or ev.signed_delta == D0:
                    continue
                items.append(
                    MetricLineItem(
                        item_ref=ev.source_ref,
                        label=ev.label,
                        counterparty=ev.counterparty,
                        item_date=ev.event_date,
                        category=ev.source_kind,
                        amount=ev.signed_delta,
                        evidence_note=ev.detail,
                    )
                )
        recomputed = q2(sum((i.amount for i in items), D0))
        breakdown = {
            "current_bank_balance": format(snap.current_bank_balance, ".2f"),
            "scenario_inflow": format(scen.total_inflow, ".2f"),
            "scenario_outflow": format(scen.total_outflow, ".2f"),
            "ending_balance": format(scen.ending_balance, ".2f"),
            "min_balance": format(scen.min_balance, ".2f"),
            "first_gap_day": scen.first_gap_day.isoformat() if scen.first_gap_day else "none",
            "has_unconfirmed_match_ambiguity": str(snap.has_unconfirmed_match_ambiguity).lower(),
            "excluded_held_count": str(len(snap.excluded_held_requests)),
        }
        for s in snap.scenarios:
            breakdown[f"scenario_{s.scenario_id}"] = format(s.ending_balance, ".2f")
        return MetricQueryResult(
            metric_id=metric_id,
            metric_name=defn.name,
            as_of=day,
            horizon_days=horizon_days,
            scope_company=space.company,
            versions=versions,
            formula=scen.formula,
            summary_value=scen.ending_balance,
            recomputed_from_items=recomputed,
            breakdown=breakdown,
            items=tuple(items),
            notes=snap.notes,
        )

    if metric_id == "receivable_aging_summary":
        ar_snap = build_receivables_aging(open_book, alloc_book, ar_book, as_of=day)
        items = [
            MetricLineItem(
                item_ref=inv.source_ref,
                label=f"{inv.counterparty} · 发票 {inv.source_ref}（{'逾期 ' + str(inv.overdue_days) + ' 天' if inv.overdue_days > 0 else '未逾期'}）",
                counterparty=inv.counterparty,
                item_date=inv.due_on,
                category=inv.bucket,
                amount=inv.remaining_amount.amount,
                evidence_note=f"原额 ¥{inv.original_amount.amount:.2f}，已核销 ¥{inv.allocated_amount.amount:.2f}，争议 ¥{inv.disputed_amount.amount:.2f}",
            )
            for inv in ar_snap.invoices
            if not inv.settled
        ]
        total = q2(sum((i.amount for i in items), D0))
        breakdown = {
            "total_original": format(ar_snap.total_original.amount, ".2f"),
            "total_allocated": format(ar_snap.total_allocated.amount, ".2f"),
            "total_remaining": format(ar_snap.total_remaining.amount, ".2f"),
            "total_overdue": format(ar_snap.total_overdue.amount, ".2f"),
            "total_disputed": format(ar_snap.total_disputed.amount, ".2f"),
            "total_promised_non_offset": format(ar_snap.total_promised.amount, ".2f"),
        }
        return MetricQueryResult(
            metric_id=metric_id,
            metric_name=defn.name,
            as_of=day,
            scope_company=space.company,
            versions=versions,
            formula=defn.formula,
            summary_value=ar_snap.total_remaining.amount,
            recomputed_from_items=total,
            breakdown=breakdown,
            items=tuple(items),
            notes=ar_snap.notes,
        )

    if metric_id == "payable_due_summary":
        last_due = day + timedelta(days=horizon_days - 1)
        for payable in open_book.items:
            if payable.direction == "payable" and payable.due_on <= last_due:
                require_cny(payable.original_amount.currency)
        item_rem = alloc_book.item_remaining_map(open_book)
        items = [
            MetricLineItem(
                item_ref=it.source_ref,
                label=f"应付 {it.source_ref}（到期 {it.due_on.isoformat()}）",
                counterparty=it.counterparty,
                item_date=it.due_on,
                category="payable_open_item",
                amount=item_rem[it.item_id],
                evidence_note=f"原额 ¥{it.original_amount.amount:.2f}，已核销 ¥{alloc_book.item_allocated(it.item_id):.2f}，红冲 ¥{alloc_book.item_credit(it.item_id):.2f}",
            )
            for it in open_book.items
            if it.direction == "payable" and it.due_on <= last_due and item_rem.get(it.item_id, D0) > D0
        ]
        total = q2(sum((i.amount for i in items), D0))
        breakdown = {
            "open_payable_remaining": format(total, ".2f"),
            "calendar_due_nodes": format(cal_snap.due_total.amount, ".2f"),
            "calendar_upcoming_nodes": format(cal_snap.upcoming_total.amount, ".2f"),
            "calendar_committed_outflow": format(cal_snap.committed_outflow.amount, ".2f"),
            "calendar_held_excluded": format(cal_snap.held_amount.amount, ".2f"),
        }
        return MetricQueryResult(
            metric_id=metric_id,
            metric_name=defn.name,
            as_of=day,
            horizon_days=horizon_days,
            scope_company=space.company,
            versions=versions,
            formula=defn.formula,
            summary_value=total,
            recomputed_from_items=total,
            breakdown=breakdown,
            items=tuple(items),
            notes=("暂缓付款申请不计入已承诺支出或应付未结核销。",),
        )

    if metric_id == "bank_reconciliation_status":
        for entry in bank_book.entries:
            require_cny(entry.amount.currency)
        bank_rem = alloc_book.bank_remaining_map(bank_book)
        items = [
            MetricLineItem(
                item_ref=e.bank_txn_id or e.entry_id,
                label=f"{e.account_label} · {'支出' if e.direction == 'outflow' else '收入'} {e.bank_txn_id}",
                counterparty=e.counterparty,
                item_date=e.booked_on,
                category=e.direction,
                amount=bank_rem[e.entry_id],
                evidence_note=f"流水原额 ¥{e.amount.amount:.2f}，已核销 ¥{alloc_book.bank_allocated(e.entry_id):.2f}",
            )
            for e in bank_book.matchable_entries()
            if bank_rem.get(e.entry_id, D0) > D0
        ]
        total = q2(sum((i.amount for i in items), D0))
        breakdown = {
            "matchable_entries": str(len(bank_book.matchable_entries())),
            "pending_identity_entries": str(len(bank_book.manual_review_entries())),
            "unallocated_bank_total": format(total, ".2f"),
            "active_allocations": str(sum(1 for a in alloc_book.allocations if a.kind == "allocate" and a.allocation_id not in alloc_book.reversed_ids())),
            "reversals": str(sum(1 for a in alloc_book.allocations if a.kind == "reverse")),
        }
        return MetricQueryResult(
            metric_id=metric_id,
            metric_name=defn.name,
            as_of=day,
            scope_company=space.company,
            versions=versions,
            formula=defn.formula,
            summary_value=total,
            recomputed_from_items=total,
            breakdown=breakdown,
            items=tuple(items),
            notes=("缺少银行流水号（pending_identity）的记录不进入自动对账池，已在 breakdown 单列计数。",),
        )

    if metric_id == "budget_utilization_summary":
        items = []
        total_limit = D0
        total_res = D0
        total_com = D0
        if budget_book:
            for line in budget_book.lines(as_of=day).values():
                if not (line.period_start <= day <= line.period_end):
                    continue
                require_cny(line.limit_amount.currency)
                bal = budget_book.balance(line.budget_id, as_of=day)
                total_limit = q2(total_limit + bal.limit_amount.amount)
                total_res = q2(total_res + bal.reserved_amount.amount)
                total_com = q2(total_com + bal.committed_amount.amount)
                items.append(
                    MetricLineItem(
                        item_ref=line.budget_id,
                        label=f"{line.budget_id}（{line.scope_kind} · {line.department or line.project or '企业'}）",
                        counterparty=line.department or line.project or space.company,
                        item_date=line.period_end,
                        category=line.scope_kind,
                        amount=bal.available_amount.amount,
                        evidence_note=f"总额 ¥{bal.limit_amount.amount:.2f}，预占 ¥{bal.reserved_amount.amount:.2f}，已承诺 ¥{bal.committed_amount.amount:.2f}",
                    )
                )
        total = q2(sum((i.amount for i in items), D0))
        breakdown = {
            "total_limit": format(total_limit, ".2f"),
            "total_reserved": format(total_res, ".2f"),
            "total_committed": format(total_com, ".2f"),
            "total_available": format(total, ".2f"),
        }
        return MetricQueryResult(
            metric_id=metric_id,
            metric_name=defn.name,
            as_of=day,
            scope_company=space.company,
            versions=versions,
            formula=defn.formula,
            summary_value=total,
            recomputed_from_items=total,
            breakdown=breakdown,
            items=tuple(items),
            notes=("预算额度与合同额度独立核算，互不替代。",),
        )

    # held_requests_summary
    items = [
        MetricLineItem(
            item_ref=h.request_no,
            label=f"暂缓申请 {h.request_no}（合同 {h.contract_no}）",
            counterparty=h.supplier,
            item_date=day,
            category="held_request",
            amount=h.requested_amount.amount,
            evidence_note="；".join(h.hold_reasons),
        )
        for h in cal_snap.held_requests
    ]
    total = q2(sum((i.amount for i in items), D0))
    return MetricQueryResult(
        metric_id="held_requests_summary",
        metric_name=defn.name,
        as_of=day,
        scope_company=space.company,
        versions=versions,
        formula=defn.formula,
        summary_value=total,
        recomputed_from_items=total,
        breakdown={"held_count": str(len(items)), "held_total": format(total, ".2f"), "included_in_committed": "false"},
        items=tuple(items),
        notes=("被暂缓的超额或风险申请绝不计入已承诺支出或七日资金流出。",),
    )


def query_metric_view(
    space,
    *,
    metric_id: MetricId,
    as_of: date | None = None,
    horizon_days: int = 7,
    scenario_mode: str = "delayed",
    match_branch: str = "matched",
    partial_ar_amount: str | None = None,
) -> dict[str, Any]:
    parsed_partial: Decimal | None = None
    if partial_ar_amount is not None and partial_ar_amount != "":
        parsed_partial = cf_app._parse_signed_decimal(partial_ar_amount, "部分回款假设")
        if parsed_partial < D0:
            raise WorkspaceError("部分回款假设金额不能为负", 400)
    res = compute_metric(
        space,
        metric_id,
        as_of=as_of,
        horizon_days=horizon_days,
        scenario_mode=scenario_mode,
        match_branch=match_branch,
        partial_ar_amount=parsed_partial,
    )
    return res.model_dump(mode="json")


def _route_question(question: str) -> tuple[QAIntent, str]:
    q = question.strip()
    for kw, _, msg in _WRITE_OR_UNSUPPORTED_KEYWORDS:
        if kw in q:
            return "unsupported_action", msg
    if any(k in q for k in ("缺钱", "缺口", "七日", "7日", "现金流", "结余", "余额预测", "月底")):
        return "cash_gap_why", ""
    if any(k in q for k in ("应收", "账龄", "逾期", "客户欠", "回款", "催收", "争议")):
        return "receivable_overdue", ""
    if any(k in q for k in ("对账", "银行流水", "未核销", "银行扣款", "冲销")):
        return "bank_reconciliation", ""
    if any(k in q for k in ("预算", "预占", "部门额度")):
        return "budget_status", ""
    if any(k in q for k in ("暂缓", "被挡", "超额申请")):
        return "held_requests", ""
    if any(k in q for k in ("应付", "要付", "到期付款", "付款日历")):
        return "payable_due", ""
    return "unknown", ""


def ask_controlled_question(
    space,
    *,
    question: str,
    as_of: date | None = None,
    horizon_days: int = 7,
    scenario_mode: str = "delayed",
    match_branch: str = "matched",
) -> dict[str, Any]:
    """规则路由受控财务问答：金额全部来自指标层逐项重算，拒绝写操作与无依据推算。"""
    _company(space)
    q_text = question.strip()
    if not q_text:
        raise WorkspaceError("请提供具体的财务问题", 400)
    day = as_of or date.today()
    versions, *_ = _load_all_state(space, as_of=day, horizon_days=horizon_days)
    intent, refusal = _route_question(q_text)

    if intent == "unsupported_action":
        return ControlledQAResult(
            question=q_text,
            routed_intent=intent,
            refused=True,
            refusal_reason=refusal,
            as_of=day,
            scope_company=space.company,
            versions=versions,
            answer_summary=f"已拒绝执行：{refusal}",
        ).model_dump(mode="json")

    if intent == "unknown":
        return ControlledQAResult(
            question=q_text,
            routed_intent="unknown",
            refused=True,
            refusal_reason="问题超出已授权只读财务指标范围（支持：资金缺口/七日预测、应收账龄、应付到期、银行对账、企业预算、暂缓申请）。",
            as_of=day,
            scope_company=space.company,
            versions=versions,
            answer_summary="当前问题不在受控只读指标目录内，请改问资金缺口、应收账龄、应付到期、银行对账、企业预算或暂缓申请。",
        ).model_dump(mode="json")

    metrics: list[MetricQueryResult] = []
    if intent == "cash_gap_why":
        m_cf = compute_metric(space, "cashflow_7d_gap", as_of=day, horizon_days=horizon_days, scenario_mode=scenario_mode, match_branch=match_branch)
        m_ar = compute_metric(space, "receivable_aging_summary", as_of=day)
        m_held = compute_metric(space, "held_requests_summary", as_of=day)
        metrics.extend([m_cf, m_ar, m_held])
        amb_hint = ""
        if m_cf.breakdown.get("has_unconfirmed_match_ambiguity") == "true":
            amb_hint = (
                f"；注意存在未确认银行匹配：假设同笔匹配结余 ¥{m_cf.breakdown.get('scenario_delayed_assume_matched', '0.00')}，"
                f"若扣款无关原应付仍需付则结余 ¥{m_cf.breakdown.get('scenario_delayed_assume_unrelated', '0.00')}"
            )
        answer = (
            f"截至 {day.isoformat()}（未来 {horizon_days} 天），当前银行余额 ¥{m_cf.breakdown['current_bank_balance']}，"
            f"当前情景预计流入 ¥{m_cf.breakdown['scenario_inflow']}、待付流出 ¥{m_cf.breakdown['scenario_outflow']}，"
            f"期末结余 ¥{m_cf.summary_value:.2f}（首次缺口日：{m_cf.breakdown['first_gap_day']}）{amb_hint}。"
            f"当前真实未结应收 ¥{m_ar.summary_value:.2f}（逾期 ¥{m_ar.breakdown['total_overdue']}）；"
            f"另有暂缓申请 ¥{m_held.summary_value:.2f} 已排除出流出。全部金额均已按明细逐项重算核验。"
        )
    elif intent == "receivable_overdue":
        m_ar = compute_metric(space, "receivable_aging_summary", as_of=day)
        metrics.append(m_ar)
        answer = (
            f"截至 {day.isoformat()}，真实未结应收合计 ¥{m_ar.summary_value:.2f}（已核销 ¥{m_ar.breakdown['total_allocated']}，"
            f"逾期 ¥{m_ar.breakdown['total_overdue']}，争议 ¥{m_ar.breakdown['total_disputed']}，"
            f"客户回款承诺 ¥{m_ar.breakdown['total_promised_non_offset']} 不冲减真实应收），共 {len(m_ar.items)} 张未结发票。"
        )
    elif intent == "payable_due":
        m_ap = compute_metric(space, "payable_due_summary", as_of=day, horizon_days=horizon_days)
        metrics.append(m_ap)
        answer = (
            f"截至 {day.isoformat()}，应付未结余额合计 ¥{m_ap.summary_value:.2f}（共 {len(m_ap.items)} 笔）；"
            f"付款日历已到期合同节点 ¥{m_ap.breakdown['calendar_due_nodes']}，已承诺支出 ¥{m_ap.breakdown['calendar_committed_outflow']}，"
            f"暂缓申请 ¥{m_ap.breakdown['calendar_held_excluded']} 已排除。"
        )
    elif intent == "bank_reconciliation":
        m_bk = compute_metric(space, "bank_reconciliation_status", as_of=day)
        metrics.append(m_bk)
        answer = (
            f"截至 {day.isoformat()}，可对账银行流水 {m_bk.breakdown['matchable_entries']} 笔，未核销余额合计 ¥{m_bk.summary_value:.2f}；"
            f"缺流水号待人工核实 {m_bk.breakdown['pending_identity_entries']} 笔（未进对账池），有效核销 {m_bk.breakdown['active_allocations']} 笔，冲销 {m_bk.breakdown['reversals']} 笔。"
        )
    elif intent == "budget_status":
        m_bg = compute_metric(space, "budget_utilization_summary", as_of=day)
        metrics.append(m_bg)
        answer = (
            f"截至 {day.isoformat()}，有效期内预算总额 ¥{m_bg.breakdown['total_limit']}，预占 ¥{m_bg.breakdown['total_reserved']}，"
            f"已承诺 ¥{m_bg.breakdown['total_committed']}，可用余额合计 ¥{m_bg.summary_value:.2f}（与合同额度独立核算）。"
        )
    else:
        m_held = compute_metric(space, "held_requests_summary", as_of=day)
        metrics.append(m_held)
        answer = (
            f"截至 {day.isoformat()}，共有 {m_held.breakdown['held_count']} 笔被暂缓申请，合计 ¥{m_held.summary_value:.2f}，均未计入已承诺支出。"
        )

    ev_refs = tuple(dict.fromkeys(it.item_ref for m in metrics for it in m.items))
    return ControlledQAResult(
        question=q_text,
        routed_intent=intent,
        refused=False,
        as_of=day,
        scope_company=space.company,
        versions=versions,
        answer_summary=answer,
        metrics=tuple(metrics),
        evidence_refs=ev_refs,
    ).model_dump(mode="json")


__all__ = [
    "METRIC_BY_ID",
    "METRIC_CATALOG",
    "ask_controlled_question",
    "compute_metric",
    "list_catalog",
    "query_metric_view",
]
