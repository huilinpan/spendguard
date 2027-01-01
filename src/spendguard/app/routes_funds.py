"""现金流、资金调度、汇率及结账。"""
from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response

from . import assistant_v53, cashflow, closing as month_end_close, cockpit, cross_close, exchange_v54, fx, http_models as schema
from . import ops_v54, scheduling, team, treasury, treasury_v52, workpaper
from .routing import Space


def register_cashflow(router: APIRouter):
    @router.post("/cashflow/opening-balance", tags=["七日资金预测"], summary="登记企业银行期初余额（不可变追加，区分日初/含当日流水）")
    def post_opening_balance(body: schema.OpeningBalanceRequest, space: Space):
        return cashflow.set_opening_balance(space, team.attributed(space, body))


    @router.get("/cashflow/events", tags=["七日资金预测"], summary="查看本企业期初余额登记与计划资金事件")
    def get_cashflow_events(space: Space):
        return cashflow.list_events(space)


    @router.post("/cashflow/events", tags=["七日资金预测"], summary="新增已承诺/计划收支事件（如工资、租金、税款）")
    def post_cashflow_event(body: schema.PlannedCashEventRequest, space: Space):
        return cashflow.add_planned_event(space, team.attributed(space, body))


    @router.get("/cashflow/forecast", tags=["七日资金预测"], summary="只读计算七日余额预测与未确认匹配双情景（支持逐日点击下钻明细）")
    def get_cashflow_forecast(
        space: Space,
        as_of: date | None = None,
        horizon_days: int = 7,
        ar_collection_on: date | None = None,
        partial_ar_amount: str | None = None,
    ):
        return cashflow.get_forecast_view(
            space,
            as_of=as_of,
            horizon_days=horizon_days,
            ar_collection_on=ar_collection_on,
            partial_ar_amount=partial_ar_amount,
        )


def register_schedule(router: APIRouter):
    @router.post("/scheduling/simulate", tags=["排程与离线策略治理"], summary="只读模拟受限付款排程（锁定刚性支出，列出成本、不确定性与不可行原因）")
    def post_scheduling_simulate(body: schema.ScheduleSimulateRequest, space: Space):
        return scheduling.simulate_schedule(space, body)


    @router.get("/policy/candidates", tags=["排程与离线策略治理"], summary="查看当前生效风控策略、历史保留版本与只读策略候选")
    def get_policy_candidates(space: Space):
        return scheduling.list_policies(space)


    @router.post("/policy/candidates", tags=["排程与离线策略治理"], summary="离线生成只读策略候选（禁止自动发布，放宽规则立即拦截）")
    def post_policy_candidate(body: schema.PolicyCandidateRequest, space: Space):
        return scheduling.propose_policy_candidate(space, body)


    @router.post("/policy/signoff", tags=["排程与离线策略治理"], summary="人工签发或驳回策略候选（须双验证且不放宽规则，保留旧版本）")
    def post_policy_signoff(body: schema.PolicySignoffRequest, space: Space):
        return scheduling.signoff_policy_candidate(space, team.attributed(space, body))


    @router.post("/policy/evaluate-candidate", tags=["排程与离线策略治理"], summary="SG-77：离线对照候选策略硬约束（任一退化均阻断启用，不训练不发布）")
    def post_policy_evaluate_candidate(body: assistant_v53.PolicyOfflineEvaluateRequest, space: Space):
        return assistant_v53.evaluate_policy_candidate_offline(space, body)


    @router.post("/policy/rollback", tags=["排程与离线策略治理"], summary="SG-77：人工签发策略版本回退（追加不可变记录并保留历史）")
    def post_policy_rollback(body: assistant_v53.PolicyRollbackRequest, space: Space):
        return assistant_v53.rollback_policy_version(space, team.attributed(space, body))


    @router.get("/policy/explain-historical", tags=["排程与离线策略治理"], summary="SG-77：按历史锁定策略版本复原确定性解释（回退前后一致）")
    def get_policy_historical_explanation(space: Space, policy_version: str, amount: str, window_days: int):
        return assistant_v53.explain_historical_decision(space, policy_version=policy_version, amount=amount, window_days=window_days)


    @router.get("/close/month-end", tags=["月结与经营扩展"], summary="只读生成月末未达账项追责清单、跨期结转、借贷平衡凭证草稿及缺依据指标边界")
    def get_month_end_close(space: Space, period: str | None = None, as_of: date | None = None):
        return month_end_close.get_month_end_view(space, period=period, as_of=as_of)


def register(router: APIRouter):
    @router.get("/treasury/accounts", tags=["多账户与内部调拨"], summary="查看本企业多资金账户档案")
    def get_treasury_accounts(space: Space):
        return treasury.list_accounts(space)


    @router.post("/treasury/accounts", tags=["多账户与内部调拨"], summary="登记或变更企业资金账户档案")
    def post_treasury_account(body: schema.TreasuryAccountRequest, space: Space):
        return treasury.register_account(space, team.attributed(space, body))


    @router.get("/treasury/balances", tags=["多账户与内部调拨"], summary="按截止日重算分账户与企业汇总余额及内部调拨净额")
    def get_treasury_balances(space: Space, as_of: date | None = None, include_fx: bool = True):
        return treasury.get_balances_view(space, as_of=as_of, include_fx=include_fx)


    @router.get("/treasury/transfers", tags=["多账户与内部调拨"], summary="查看企业内部调拨配对与单边未达记录")
    def get_internal_transfers(space: Space, as_of: date | None = None):
        return treasury.list_transfers(space, as_of=as_of)


    @router.post("/treasury/transfers", tags=["多账户与内部调拨"], summary="登记成对或单边未达内部调拨（不执行实际银行转账）")
    def post_internal_transfer(body: schema.InternalTransferRequest, space: Space):
        return treasury.record_transfer(space, team.attributed(space, body))


    @router.post("/treasury/transfers/reverse", tags=["多账户与内部调拨"], summary="反向冲销内部调拨配对并保留原记录")
    def post_reverse_internal_transfer(body: schema.InternalTransferReverseRequest, space: Space):
        return treasury.reverse_transfer(space, team.attributed(space, body))


    @router.get("/treasury/forecast", tags=["多账户与内部调拨"], summary="分账户及多人民币账户企业汇总现金流预测")
    def get_treasury_forecast(
        space: Space,
        as_of: date | None = None,
        horizon_days: int = 7,
        account_label: str | None = None,
    ):
        return treasury.get_multi_account_forecast_view(
            space, as_of=as_of, horizon_days=horizon_days, account_label=account_label
        )


    @router.get("/fx/rates", tags=["多币种与汇率快照"], summary="查看截至指定日期的有效合成汇率快照与历史版本")
    def get_fx_rates(space: Space, as_of: date | None = None):
        return fx.list_rates(space, as_of=as_of)


    @router.post("/fx/rates", tags=["多币种与汇率快照"], summary="登记合成汇率快照（不可变追加，不连接外部行情）")
    def post_fx_rate(body: schema.FxRateRequest, space: Space):
        return fx.record_rate(space, team.attributed(space, body))


    @router.post("/fx/convert", tags=["多币种与汇率快照"], summary="按历史有效汇率折算为人民币（支持不可变确认留痕）")
    def post_fx_convert(body: schema.FxConvertRequest, space: Space):
        return fx.convert_and_confirm(space, team.attributed(space, body))


    @router.get("/fx/conversions", tags=["多币种与汇率快照"], summary="查看历史已确认不可变外币折算记录")
    def get_fx_conversions(space: Space):
        return fx.list_conversions(space)


    @router.get("/fx/summary", tags=["多币种与汇率快照"], summary="按截止日汇总多币种资金余额、人民币折算及舍入差额")
    def get_fx_summary(space: Space, as_of: date | None = None):
        return fx.get_fx_summary(space, as_of=as_of)


    @router.get("/fx/exposures", tags=["多币种与汇率快照"], summary="SG-71：按截止日计算外币未结敞口期末估值与未实现变动（不改写原值）")
    def get_fx_exposures(space: Space, as_of: date | None = None):
        return treasury_v52.get_fx_exposures(space, as_of=as_of)


    @router.post("/fx/exposures", tags=["多币种与汇率快照"], summary="SG-71：登记外币未结敞口确认日原值（显式校验币种最小单位与汇率）")
    def post_fx_exposure(body: treasury_v52.FxExposureRecognizeRequest, space: Space):
        return treasury_v52.recognize_fx_exposure(space, team.attributed(space, body))


    @router.post("/fx/exposures/settle", tags=["多币种与汇率快照"], summary="SG-71：登记外币敞口部分或全额结算（独立记录已实现汇兑损益）")
    def post_fx_exposure_settle(body: treasury_v52.FxExposureSettleRequest, space: Space):
        return treasury_v52.settle_fx_exposure(space, team.attributed(space, body))


    @router.get("/cashflow/weekly-forecasts", tags=["七日资金预测"], summary="SG-72：查询历史不可变冻结的 13 周滚动现金预测快照")
    def get_weekly_forecasts(space: Space, version: int | None = None):
        return treasury_v52.list_weekly_forecasts(space, version=version)


    @router.post("/cashflow/weekly-forecasts", tags=["七日资金预测"], summary="SG-72：按预测截止日冻结可知信息并保存 13 周三情景现金预测")
    def post_weekly_forecast(body: treasury_v52.WeeklyForecastCreateRequest, space: Space):
        return treasury_v52.create_weekly_forecast(space, team.attributed(space, body))


    @router.post("/cashflow/weekly-forecasts/backtest", tags=["七日资金预测"], summary="SG-72：回测已冻结 13 周预测（无后验样本仅报情景差额）")
    def post_weekly_forecast_backtest(body: treasury_v52.WeeklyForecastBacktestRequest, space: Space):
        return treasury_v52.backtest_weekly_forecast_view(space, body)


    @router.get("/cockpit/overview", tags=["财务负责人驾驶舱"], summary="跨模块可下钻逐笔复算的企业财务负责人驾驶舱")
    def get_cockpit_overview(
        space: Space,
        as_of: date | None = None,
        horizon_days: int = 7,
        account_label: str | None = None,
        department: str | None = None,
        supplier: str | None = None,
    ):
        return cockpit.get_cockpit_overview(
            space, as_of=as_of, horizon_days=horizon_days,
            account_label=account_label, department=department, supplier=supplier,
        )


    @router.get("/close/workpapers", tags=["月结工作底稿与管理报表"], summary="查看指定期间已保存月结底稿版本或只读预览")
    def get_close_workpapers(space: Space, period: str, version: int | None = None, as_of: date | None = None):
        return workpaper.get_workpapers(space, period=period, version=version, as_of=as_of)


    @router.post("/close/workpapers", tags=["月结工作底稿与管理报表"], summary="生成并不可变保存指定期间的新版本月结工作底稿")
    def post_close_workpaper(body: schema.CloseWorkpaperRequest, space: Space):
        return workpaper.generate_workpaper(space, team.attributed(space, body))


    @router.get("/close/workpapers/compare", tags=["月结工作底稿与管理报表"], summary="对比同一会计期间两个月结底稿版本与冲销差异")
    def compare_close_workpapers(space: Space, period: str, from_version: int, to_version: int):
        return workpaper.compare_workpapers(space, period=period, from_version=from_version, to_version=to_version)


    @router.get("/close/workpapers/export", tags=["月结工作底稿与管理报表"], summary="受权限控制导出月结工作底稿 CSV（仅管理员/审计）")
    def export_close_workpaper(space: Space, period: str, version: int | None = None, as_of: date | None = None):
        fname, csv_body = workpaper.export_workpaper_csv(space, period=period, version=version, as_of=as_of)
        return Response(
            csv_body.encode("utf-8"),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{fname}"', "Cache-Control": "no-store"},
        )

    @router.get("/close/cross-check", tags=["月结工作底稿与管理报表"], summary="SG-61：按截止日回放跨模块差异清单、四情景逐日现金流与可追溯轨迹")
    def get_close_cross_check(
        space: Space,
        period: str,
        as_of: date | None = None,
        horizon_days: int = 7,
        ar_collection_on: date | None = None,
        partial_ar_amount: str | None = None,
    ):
        return cross_close.get_cross_check(
            space,
            period=period,
            as_of=as_of,
            horizon_days=horizon_days,
            ar_collection_on=ar_collection_on,
            partial_ar_amount=partial_ar_amount,
        )

    @router.post("/close/discrepancies", tags=["月结工作底稿与管理报表"], summary="SG-61：指派跨模块月结差异责任人或登记修正依据")
    def post_close_discrepancy_action(body: cross_close.CloseDiscrepancyActionRequest, space: Space):
        return cross_close.record_discrepancy_action(space, team.attributed(space, body))

    @router.post("/close/prepare", tags=["月结工作底稿与管理报表"], summary="SG-61：登记关账准备快照（与正式关账严格分离）")
    def post_close_prepare(body: cross_close.CloseStageRequest, space: Space):
        return cross_close.prepare_close(space, team.attributed(space, body))

    @router.post("/close/formal", tags=["月结工作底稿与管理报表"], summary="SG-61：执行正式关账准入确认（存在无法解释阻断差额时拦截）")
    def post_close_formal(body: cross_close.CloseStageRequest, space: Space):
        return cross_close.formal_close(space, team.attributed(space, body))


    @router.get("/ops/runtime", tags=["运行监测与数据交换"], summary="SG-79：查看脱敏请求追踪、队列状态、异常清单与分类留存策略（仅本机）")
    def get_ops_runtime(space: Space):
        return ops_v54.get_runtime_monitor(space)


    @router.post("/ops/recover-jobs", tags=["运行监测与数据交换"], summary="SG-79：回收超时任务并清理过期草稿/会话/邀请，记录恢复用时与可恢复时点")
    def post_ops_recover_jobs(space: Space):
        return ops_v54.recover_jobs_and_cleanup(space)


    @router.get("/exchange/schema", tags=["运行监测与数据交换"], summary="SG-80：查询版本化离线 CSV/JSON 数据交换字段字典与兼容边界")
    def get_exchange_schema(space: Space):
        return exchange_v54.get_exchange_schema()


    async def unique_exchange_keys(request: Request):
        # Validation of a parsed mapping alone cannot detect a repeated JSON field.
        exchange_v54.decode_json(await request.body())

    @router.post("/exchange/preflight", dependencies=[Depends(unique_exchange_keys)], tags=["运行监测与数据交换"], summary="SG-80：离线数据交换导入前只读预检（版本/混币/冲突/危险单元格）")
    def post_exchange_preflight(body: exchange_v54.ExchangeImportRequest, space: Space):
        return exchange_v54.preflight_exchange(space, body)


    @router.post("/exchange/import", dependencies=[Depends(unique_exchange_keys)], tags=["运行监测与数据交换"], summary="SG-80：版本化离线数据交换原子导入（失败零半批，重复幂等）")
    def post_exchange_import(body: exchange_v54.ExchangeImportRequest, space: Space):
        return exchange_v54.import_exchange(space, body)


    @router.get("/exchange/export", tags=["运行监测与数据交换"], summary="SG-80：受权限控制离线导出带校验和 JSON/CSV（防公式注入，支持回读复核）")
    def get_exchange_export(space: Space, dataset: str = "open_items", fmt: str = "json", currency: str | None = None):
        return exchange_v54.export_exchange(space, dataset=dataset, fmt=fmt, currency=currency)  # type: ignore[arg-type]
