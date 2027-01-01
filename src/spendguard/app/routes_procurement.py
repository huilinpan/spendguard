"""采购、报销、付款审批和预算。"""
from __future__ import annotations

from datetime import date

from fastapi import APIRouter
from fastapi.responses import Response

from . import approvals, budgets, calendar as payment_calendar, expenses, expense_view, invoices
from . import http_models as schema, obligations, payables, payees, supplier_risk, team, treasury_v52
from .workspace import WorkspaceError
from .procurement_preview import LineReview, MonthlyReview
from .routing import Space


def register(router: APIRouter):
    @router.get("/payables", tags=["应付与发票"])
    def payable_statement(space: Space, start: date, as_of: date, supplier: str | None = None):
        return payables.statement(space, start, as_of, supplier)


    @router.get("/invoices", tags=["应付与发票"])
    def invoice_register(space: Space):
        return invoices.register(space)


    @router.post("/invoices/record", tags=["应付与发票"])
    def record_invoice(body: invoices.Invoice, space: Space):
        return invoices.record(space, body)


    @router.get("/expenses", tags=["费用与差旅"])
    def expense_queue(space: Space, query: str = ""):
        return expenses.dashboard(space, query)


    @router.get("/expenses/detail", tags=["费用与差旅"])
    def expense_detail(space: Space, claim_no: str, version: int | None = None):
        return expense_view.detail(space, claim_no, version)


    @router.get("/expenses/summary", tags=["费用与差旅"])
    def expense_summary(space: Space, query: str = ""):
        return expense_view.summarize(space, query)


    @router.get("/expenses/export", tags=["费用与差旅"])
    def expense_export(space: Space, query: str = ""):
        return Response(expense_view.export_csv(space, query).encode("utf-8-sig"), media_type="text/csv",
                        headers={"Content-Disposition": 'attachment; filename="expenses.csv"'})


    @router.post("/expenses/assistant", tags=["费用与差旅"])
    def expense_assistant(space: Space, query: str = ""):
        return expense_view.assistant(space, query)


    @router.post("/expenses/batch", tags=["费用与差旅"])
    def expense_batch(body: expenses.Batch, space: Space):
        return expenses.decide_batch(space, body)


    @router.post("/expenses/submit", tags=["费用与差旅"])
    def submit_expense(body: expenses.Claim, space: Space):
        return expenses.submit(space, body)


    @router.post("/expenses/withdraw", tags=["费用与差旅"])
    def withdraw_expense(body: expenses.Action, space: Space):
        if body.action != "withdraw":
            raise WorkspaceError("仅可撤回申请", 403)
        return expenses.act(space, body)


    @router.post("/expenses/decision", tags=["费用与差旅"])
    def decide_expense(body: expenses.Action, space: Space):
        if body.action not in ("approve", "reject"):
            raise WorkspaceError("仅可处理审批", 403)
        return expenses.act(space, body)


    @router.post("/expenses/register", tags=["费用与差旅"])
    def register_expense(body: expenses.Action, space: Space):
        if body.action != "register":
            raise WorkspaceError("仅可登记应付", 403)
        return expenses.act(space, body)


    @router.get("/supplier-risk", tags=["供应商风险"])
    def supplier_profile(space: Space, supplier: str):
        return supplier_risk.profile(space, supplier)


    @router.post("/supplier-risk/disputes", tags=["供应商风险"])
    def supplier_dispute(body: supplier_risk.Dispute, space: Space):
        return supplier_risk.dispute(space, body)


    @router.post("/supplier-risk/follow", tags=["供应商风险"])
    def supplier_follow(body: supplier_risk.Follow, space: Space):
        return supplier_risk.handle(space, body)


    @router.get("/approvals", tags=["付款审批"], summary="查看审批制度、个人待办与各版本决策")
    def approval_queue(space: Space):
        return approvals.dashboard(space)


    @router.post("/approvals/policy", tags=["付款审批"], summary="启用或更新本企业审批规则")
    def approval_policy(body: approvals.Policy, space: Space):
        return approvals.configure(space, body)


    @router.post("/approvals/submit", tags=["付款审批"], summary="提交已审核的企业上传报告")
    def submit_payment(body: approvals.Submit, space: Space):
        return approvals.submit(space, body)


    @router.post("/approvals/decision", tags=["付款审批"], summary="指定审批人按顺序批准、退回或驳回")
    def decide_payment(body: approvals.Decision, space: Space):
        return approvals.decide(space, body)


    @router.post("/approvals/withdraw", tags=["付款审批"], summary="经办人撤回自己的待审申请")
    def withdraw_payment(body: approvals.Submit, space: Space):
        if not body.version:
            raise WorkspaceError("请提供待撤回的审批版本")
        return approvals.decide(space, approvals.Decision(**body.model_dump(), action="withdraw"))


def register_controls(router: APIRouter):
    @router.post("/procurement/lines", tags=["采购核对"], summary="只读核对订单、收货、开票与历史消耗")
    def review_procurement_lines(body: LineReview, space: Space):
        with space.db.transaction():
            return body.review()

    @router.post("/procurement/monthly", tags=["采购核对"], summary="只读试算月付计划，不改变合同义务")
    def review_monthly_plan(body: MonthlyReview, space: Space):
        with space.db.transaction():
            return body.review()

    @router.get("/payees", tags=["供应商账户"], summary="查看本企业指定供应商的备案记录和审核日有效版本")
    def get_payees(space: Space, supplier: str, as_of: date | None = None):
        return payees.view(payees.read(space, supplier), as_of or date.today())


    @router.post("/payees", tags=["供应商账户"], summary="提交待核实的供应商账户备案")
    def propose_payee(body: schema.PayeeProposal, space: Space):
        return payees.append(space, body)


    @router.post("/payees/decision", tags=["供应商账户"], summary="登记已有的外部审批决定和凭据号")
    def decide_payee(body: schema.PayeeDecision, space: Space):
        return payees.append(space, body, decision=True)


    @router.get("/obligations", tags=["合同付款义务"], summary="按审核日查看合同付款义务、补充协议对照与待确认事项")
    def get_obligations(space: Space, contract_no: str, as_of: date | None = None):
        return obligations.view(obligations.read(space, contract_no), as_of or date.today())


    @router.post("/obligations/extract", tags=["合同付款义务"], summary="提交主合同或补充协议原文，离线提取待确认付款义务")
    def extract_obligations(body: schema.ObligationSubmit, space: Space, as_of: date | None = None):
        return obligations.submit(space, body, as_of=as_of)


    @router.post("/obligations/confirm", tags=["合同付款义务"], summary="人工确认或撤销合同付款义务及补充协议版本")
    def confirm_obligations(body: schema.ObligationDecision, space: Space, as_of: date | None = None):
        return obligations.decide(space, team.attributed(space, body), as_of=as_of)


    @router.get("/budgets", tags=["企业预算"], summary="查询本企业、部门与项目预算余额及占用明细")
    def get_budgets(space: Space, as_of: date | None = None, department: str | None = None, project: str | None = None):
        return budgets.view(budgets.read(space), as_of or date.today(), department=department, project=project)


    @router.post("/budgets", tags=["企业预算"], summary="配置或调整企业、部门、项目预算额度")
    def allocate_budget(body: schema.BudgetAllocationInput, space: Space, as_of: date | None = None):
        return budgets.allocate(space, team.attributed(space, body), as_of=as_of)


    @router.post("/budgets/reserve", tags=["企业预算"], summary="预算预占（幂等、防重复占用、并发控制）")
    def reserve_budget(body: schema.BudgetMutationInput, space: Space, as_of: date | None = None):
        return budgets.mutate(space, team.attributed(space, body), action="reserve", as_of=as_of)


    @router.post("/budgets/commit", tags=["企业预算"], summary="预占转承诺（不重复扣减预算）")
    def commit_budget(body: schema.BudgetMutationInput, space: Space, as_of: date | None = None):
        return budgets.mutate(space, team.attributed(space, body), action="commit", as_of=as_of)


    @router.post("/budgets/release", tags=["企业预算"], summary="拒绝或撤销释放预算占用并保留审计事件")
    def release_budget(body: schema.BudgetMutationInput, space: Space, as_of: date | None = None):
        return budgets.mutate(space, team.attributed(space, body), action="release", as_of=as_of)


    @router.post("/budgets/actualize", tags=["企业预算"], summary="将预占或承诺部分/全额转为实际执行（不重复占用）")
    def actualize_budget(body: budgets.BudgetActualizeRequest, space: Space, as_of: date | None = None):
        return budgets.convert_to_actual(space, body, as_of=as_of)


    @router.post("/budgets/refund", tags=["企业预算"], summary="登记预算退款或红冲（按显式政策区分返还与不返还）")
    def refund_budget(body: budgets.BudgetRefundRequest, space: Space, as_of: date | None = None):
        return budgets.record_refund(space, body, as_of=as_of)


    @router.post("/budgets/reattribute", tags=["企业预算"], summary="按明确依据原子调整未转实际预占的预算归属")
    def reattribute_budget(body: budgets.BudgetReattributeRequest, space: Space, as_of: date | None = None):
        return budgets.reattribute(space, body, as_of=as_of)


    @router.get("/budgets/tiers", tags=["企业预算"], summary="按公司、部门、项目独立复算预算并单列历史缺维度待归属")
    def get_budget_tiers(space: Space, as_of: date | None = None):
        return budgets.tier_summary(space, as_of=as_of)


    @router.get("/budgets/rolling", tags=["企业预算"], summary="SG-70：按截止日分别展示原预算、在用预算、已执行、可用与待审批变更")
    def get_rolling_budgets(space: Space, as_of: date | None = None):
        return treasury_v52.get_rolling_budgets(space, as_of=as_of)


    @router.post("/budgets/revisions", tags=["企业预算"], summary="SG-70：提交年度目标、月度滚动修订或同级预算调剂提案（审批前不生效）")
    def post_budget_revision(body: treasury_v52.BudgetRevisionProposeRequest, space: Space):
        return treasury_v52.propose_budget_revision(space, team.attributed(space, body))


    @router.post("/budgets/revisions/decide", tags=["企业预算"], summary="SG-70：审批或驳回滚动预算/调剂提案（禁自批，批准时原子生效）")
    def post_budget_revision_decide(body: treasury_v52.BudgetRevisionDecideRequest, space: Space):
        return treasury_v52.decide_budget_revision(space, team.attributed(space, body))


    @router.get("/calendar", tags=["付款日历"], summary="汇总合同付款节点、已到期/即将到期、暂缓申请、账户风险、预算占用与待补事项")
    def get_calendar(space: Space, as_of: date | None = None, upcoming_days: int = 14):
        return payment_calendar.view(space, as_of=as_of, upcoming_days=upcoming_days)
