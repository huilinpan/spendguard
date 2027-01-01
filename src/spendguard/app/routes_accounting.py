"""F 批（V5.0 · SG-62 至 SG-65）：独立合成账套、期初余额、凭证过账与总账回放路由。"""
from __future__ import annotations

from datetime import date

from fastapi import APIRouter

from . import accounting, gl_reporting
from .routing import Space


def register(router: APIRouter) -> None:
    @router.get("/accounting/ledgers", tags=["合成账套与凭证"], summary="SG-62：查看本企业独立合成账套状态")
    def get_gl_ledgers(space: Space, ledger_id: str | None = None):
        return accounting.list_ledgers(space, ledger_id=ledger_id)

    @router.post("/accounting/ledgers", tags=["合成账套与凭证"], summary="SG-62：创建独立合成账套（默认关闭）")
    def post_gl_ledger(body: accounting.LedgerCreateRequest, space: Space):
        return accounting.create_ledger(space, body)

    @router.post("/accounting/ledgers/toggle", tags=["合成账套与凭证"], summary="SG-62：启停合成账套过账入口（保留历史只读查询）")
    def post_gl_ledger_toggle(body: accounting.LedgerToggleRequest, space: Space):
        return accounting.toggle_ledger(space, body)

    @router.post("/accounting/accounts", tags=["合成账套与凭证"], summary="SG-62：新增或更新科目（防重码/防环/防跨账套）")
    def post_gl_account(body: accounting.AccountUpsertRequest, space: Space):
        return accounting.upsert_account(space, body)

    @router.post("/accounting/periods", tags=["合成账套与凭证"], summary="SG-62：登记无交叠会计期间")
    def post_gl_period(body: accounting.PeriodAddRequest, space: Space):
        return accounting.add_period(space, body)

    @router.post("/accounting/periods/status", tags=["合成账套与凭证"], summary="SG-62：开启或关闭会计期间（需 close_period 授权）")
    def post_gl_period_status(body: accounting.PeriodStatusRequest, space: Space):
        return accounting.set_period_status(space, body)

    @router.post("/accounting/grants", tags=["合成账套与凭证"], summary="SG-62：为成员配置独立核算专项授权")
    def post_gl_grant(body: accounting.AccountingGrantRequest, space: Space):
        return accounting.set_grant(space, body)

    @router.post("/accounting/openings/preview", tags=["合成账套与凭证"], summary="SG-63：只读预检合成期初余额与借贷差额")
    def post_gl_opening_preview(body: accounting.OpeningPreviewRequest, space: Space):
        return accounting.preview_opening(space, body)

    @router.post("/accounting/openings/submit", tags=["合成账套与凭证"], summary="SG-63：第一人提交合成期初批次")
    def post_gl_opening_submit(body: accounting.OpeningSubmitRequest, space: Space):
        return accounting.submit_opening(space, body)

    @router.post("/accounting/openings/confirm", tags=["合成账套与凭证"], summary="SG-63：第二人独立确认合成期初生效")
    def post_gl_opening_confirm(body: accounting.OpeningConfirmRequest, space: Space):
        return accounting.confirm_opening(space, body)

    @router.get("/accounting/trial-balance", tags=["合成账套与凭证"], summary="SG-63：查询合成账套科目余额表与试算平衡")
    def get_gl_trial_balance(space: Space, ledger_id: str, period: str | None = None, as_of: date | None = None):
        return accounting.get_trial_balance(space, ledger_id=ledger_id, period=period, as_of=as_of)

    @router.get("/accounting/vouchers", tags=["合成账套与凭证"], summary="SG-64：列出合成账套凭证及状态")
    def get_gl_vouchers(space: Space, ledger_id: str, period: str | None = None, status: str | None = None):
        return accounting.list_vouchers(space, ledger_id=ledger_id, period=period, status=status)

    @router.post("/accounting/vouchers/draft", tags=["合成账套与凭证"], summary="SG-64：制单创建凭证草稿（草稿不改余额）")
    def post_gl_voucher_draft(body: accounting.VoucherDraftRequest, space: Space):
        return accounting.create_draft(space, body)

    @router.post("/accounting/vouchers/review", tags=["合成账套与凭证"], summary="SG-64：独立复核凭证草稿（禁止自审）")
    def post_gl_voucher_review(body: accounting.VoucherReviewRequest, space: Space):
        return accounting.review_voucher(space, body)

    @router.post("/accounting/vouchers/post", tags=["合成账套与凭证"], summary="SG-64：人工过账已复核凭证（需独立 post_voucher 授权）")
    def post_gl_voucher_post(body: accounting.VoucherPostRequest, space: Space):
        return accounting.post_voucher(space, body)

    @router.post("/accounting/vouchers/reverse", tags=["合成账套与凭证"], summary="SG-65：制作全额/部分冲销或替代更正凭证草稿")
    def post_gl_voucher_reverse(body: accounting.VoucherReverseRequest, space: Space):
        return accounting.create_reversal_draft(space, body)

    @router.get("/accounting/ledger-replay", tags=["合成账套与凭证"], summary="SG-65：按科目/来源/凭证号/期间回放总账与明细")
    def get_gl_ledger_replay(
        space: Space,
        ledger_id: str,
        period: str | None = None,
        as_of: date | None = None,
        account_code: str | None = None,
        source_event_key: str | None = None,
        voucher_no: str | None = None,
    ):
        return accounting.query_ledger_replay(
            space,
            ledger_id=ledger_id,
            period=period,
            as_of=as_of,
            account_code=account_code,
            source_event_key=source_event_key,
            voucher_no=voucher_no,
        )

    @router.get("/accounting/mappings", tags=["业财核对与管理报表"], summary="SG-66：查看版本化来源映射规则、待复核草稿与未映射来源")
    def get_gl_mappings(space: Space, ledger_id: str, period: str | None = None):
        return gl_reporting.get_mapping_view(space, ledger_id=ledger_id, period=period)

    @router.post("/accounting/mappings/rules", tags=["业财核对与管理报表"], summary="SG-66：保存版本化来源映射规则与报表/现金流分类")
    def post_gl_mapping_rules(body: gl_reporting.SaveMappingRulesRequest, space: Space):
        return gl_reporting.save_mapping_rules(space, body)

    @router.post("/accounting/mappings/generate", tags=["业财核对与管理报表"], summary="SG-66：由业务来源生成待核对凭证草稿（拒绝双计与审批直生已付）")
    def post_gl_mapping_generate(body: gl_reporting.MapSourceToDraftRequest, space: Space):
        return gl_reporting.generate_mapped_draft(space, body)

    @router.post("/accounting/mappings/source-revision", tags=["业财核对与管理报表"], summary="SG-66：来源更正将未过账草稿置待复核，已过账指示走冲销")
    def post_gl_mapping_source_revision(body: gl_reporting.SourceRevisionSyncRequest, space: Space):
        return gl_reporting.record_source_revision(space, body)

    @router.get("/accounting/reconcile", tags=["业财核对与管理报表"], summary="SG-67：只读核对总账、应收应付子账、银行余额与预算执行")
    def get_gl_reconcile(space: Space, ledger_id: str, period: str, as_of: date | None = None):
        return gl_reporting.reconcile_gl(space, ledger_id=ledger_id, period=period, as_of=as_of)

    @router.get("/accounting/period-close", tags=["业财核对与管理报表"], summary="SG-68：查看合成期间锁定阶段、历史锁期版本与重开记录")
    def get_gl_period_close(space: Space, ledger_id: str, period: str):
        return gl_reporting.get_period_close(space, ledger_id=ledger_id, period=period)

    @router.post("/accounting/period-close/precheck", tags=["业财核对与管理报表"], summary="SG-68：合成关期预检查（不锁期）")
    def post_gl_period_precheck(body: gl_reporting.PeriodCloseActionRequest, space: Space):
        return gl_reporting.precheck_period(space, body)

    @router.post("/accounting/period-close/submit", tags=["业财核对与管理报表"], summary="SG-68：提交合成关期待复核")
    def post_gl_period_submit(body: gl_reporting.PeriodCloseActionRequest, space: Space):
        return gl_reporting.submit_period_close(space, body)

    @router.post("/accounting/period-close/lock", tags=["业财核对与管理报表"], summary="SG-68：原子锁定合成会计期间（未平衡或有阻断项拦截）")
    def post_gl_period_lock(body: gl_reporting.PeriodCloseActionRequest, space: Space):
        return gl_reporting.lock_period(space, body)

    @router.post("/accounting/period-close/reopen", tags=["业财核对与管理报表"], summary="SG-68：独立复核授权重开已锁期间（保留原锁期快照）")
    def post_gl_period_reopen(body: gl_reporting.PeriodCloseActionRequest, space: Space):
        return gl_reporting.reopen_period(space, body)

    @router.get("/accounting/statements", tags=["业财核对与管理报表"], summary="SG-69：生成或读取指定版本内部管理三表（逐行可追溯）")
    def get_gl_statements(space: Space, ledger_id: str, period: str, version: int | None = None, as_of: date | None = None):
        return gl_reporting.get_management_statements(space, ledger_id=ledger_id, period=period, version=version, as_of=as_of)

    @router.post("/accounting/statements/archive", tags=["业财核对与管理报表"], summary="SG-69：不可变归档内部管理三表新版本")
    def post_gl_statements_archive(body: gl_reporting.StatementArchiveRequest, space: Space):
        return gl_reporting.archive_management_statements(space, body)
