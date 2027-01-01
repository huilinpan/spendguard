"""往来、核销及账本。"""
from __future__ import annotations

from datetime import date

from fastapi import APIRouter
from . import http_models as schema, ledger, receivables, reconciliation, settlements, team
from .routing import Space


def register(router: APIRouter):
    @router.get("/open-items", tags=["往来与银行流水"], summary="查看本企业应收应付未结项台账及剩余余额")
    def get_open_items(space: Space):
        return reconciliation.get_open_items_view(space)


    @router.post("/open-items/preview", tags=["往来与银行流水"], summary="预检未结项批次，不保存")
    def preview_open_items(body: schema.OpenItemImportRequest, space: Space):
        return reconciliation.import_open_items(space, body, preview=True)


    @router.post("/open-items/import", tags=["往来与银行流水"], summary="幂等导入应收应付未结项（冲突拒绝，不覆盖原记录）")
    def import_open_items(body: schema.OpenItemImportRequest, space: Space):
        return reconciliation.import_open_items(space, body)


    @router.get("/bank-entries", tags=["往来与银行流水"], summary="查看本企业银行流水、剩余可核销额及缺标识待核实队列")
    def get_bank_entries(space: Space):
        return reconciliation.get_bank_entries_view(space)


    @router.post("/bank-entries/preview", tags=["往来与银行流水"], summary="预检银行流水批次，不保存")
    def preview_bank_entries(body: schema.BankEntryImportRequest, space: Space):
        return reconciliation.import_bank_entries(space, body, preview=True)


    @router.post("/bank-entries/import", tags=["往来与银行流水"], summary="幂等导入银行流水（同流水号冲突拒绝，缺流水号转人工核实）")
    def import_bank_entries(body: schema.BankEntryImportRequest, space: Space):
        return reconciliation.import_bank_entries(space, body)


    @router.get("/reconciliation/candidates", tags=["往来与银行流水"], summary="生成并查看银行流水与未结项的匹配候选（不自动入账）")
    def get_reconciliation_candidates(space: Space, window_days: int = 30, remaining_only: bool = False):
        return reconciliation.list_candidates(space, window_days=window_days, remaining_only=remaining_only)


    @router.post("/reconciliation/decide", tags=["往来与银行流水"], summary="人工确认或拒绝一条对账候选（确认同步原子写入核销分配）")
    def decide_reconciliation_candidate(body: schema.CandidateDecisionRequest, space: Space, window_days: int = 30):
        return reconciliation.decide_candidate(space, team.attributed(space, body), window_days=window_days)


    @router.get("/reconciliation/allocations", tags=["往来与银行流水"], summary="查看企业核销/冲销台账及流水与未结项实时剩余余额")
    def get_reconciliation_allocations(space: Space):
        return reconciliation.get_allocations_view(space)


    @router.post("/reconciliation/allocations", tags=["往来与银行流水"], summary="执行部分核销、拆分或合并核销（单事务两端防超额、幂等、并发锁）")
    def post_reconciliation_allocation(body: schema.AllocationRequest, space: Space):
        return reconciliation.allocate(space, team.attributed(space, body))


    @router.post("/reconciliation/allocations/reverse", tags=["往来与银行流水"], summary="追加反向冲销记录（保留原交易，恢复两端剩余余额）")
    def post_reconciliation_reversal(body: schema.AllocationReverseRequest, space: Space):
        return reconciliation.reverse_allocation(space, team.attributed(space, body))


    @router.get("/receivables/aging", tags=["应收与催收"], summary="按截止日汇总应收账龄分桶、争议工单、回款承诺与本地草稿")
    def get_receivables_aging(space: Space, as_of: date | None = None):
        return receivables.get_aging_view(space, as_of=as_of)


    @router.post("/receivables/promises", tags=["应收与催收"], summary="登记或更新客户回款承诺（绝不冲减真实应收余额）")
    def post_receivables_promise(body: schema.PaymentPromiseRequest, space: Space, as_of: date | None = None):
        return receivables.record_promise(space, body, as_of=as_of)


    @router.post("/receivables/disputes", tags=["应收与催收"], summary="登记或解决客户争议工单（保留原证据与记录）")
    def post_receivables_dispute(body: schema.DisputeTicketRequest, space: Space, as_of: date | None = None):
        return receivables.record_dispute(space, body, as_of=as_of)


    @router.post("/receivables/drafts", tags=["应收与催收"], summary="生成或保存纯本地催收跟进草稿（sent=false，绝不发送邮件）")
    def post_receivables_draft(body: schema.CollectionDraftRequest, space: Space, as_of: date | None = None):
        return receivables.create_local_draft(space, team.attributed(space, body), as_of=as_of)


    @router.post("/receivables/sources", tags=["应收与催收"], summary="登记最小合成销售合同与开票应收来源")
    def post_receivables_source(body: receivables.SalesSourceRequest, space: Space, as_of: date | None = None):
        return receivables.record_sales_source(space, body, as_of=as_of)


    @router.get("/receivables/statement", tags=["应收与催收"], summary="按区间与截止日生成客户对账单、争议余额与承诺变更时间线")
    def get_receivables_statement(space: Space, start: date, as_of: date, counterparty: str | None = None):
        return receivables.customer_statement(space, start=start, as_of=as_of, counterparty=counterparty)


def register_ledger(router: APIRouter):
    @router.get("/ledger", tags=["企业账本"], summary="查看当前账本或指定版本")
    def get_ledger(space: Space, version: int | None = None):
        return ledger.view(ledger.read(space, version))


    @router.post("/ledger/preview", tags=["企业账本"], summary="校验全量 CSV，不保存")
    def preview_ledger(body: ledger.Import, space: Space):
        return ledger.import_csv(space, body, preview=True)


    @router.post("/ledger", tags=["企业账本"], summary="按版本提交完整账本")
    def save_ledger(body: ledger.Import, space: Space):
        return ledger.import_csv(space, body)


    @router.post("/ledger/reserve/{report_id}", tags=["企业账本"], summary="基于今日审核报告登记在途，不执行付款")
    def reserve_ledger(report_id: str, space: Space):
        return ledger.reserve(space, report_id)


    @router.get("/payment-settlements", tags=["往来与银行流水"], summary="查看在途付款申请与银行结算分配汇总（保留旧台账快照）")
    def get_payment_settlements(space: Space, as_of: date | None = None):
        return settlements.summary(space, as_of=as_of)


    @router.post("/payment-settlements", tags=["往来与银行流水"], summary="确认在途付款申请的银行部分或合并结算扣款")
    def post_payment_settlement(body: settlements.SettlementCreateRequest, space: Space):
        return settlements.settle(space, body)


    @router.post("/payment-settlements/reverse", tags=["往来与银行流水"], summary="追加在途付款结算反向更正记录")
    def post_payment_settlement_reverse(body: settlements.SettlementReverseRequest, space: Space):
        return settlements.reverse(space, body)
