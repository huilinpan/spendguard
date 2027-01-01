"""制度检索、财务问答、预警、调度建议和协同复核。"""
from __future__ import annotations

from datetime import date

from fastapi import APIRouter
from . import alerts, assistant_v53, collab_review, executive_brief, http_models as schema
from . import metrics as financial_metrics, policy_kb, team, treasury_plan
from .routing import Space


def register_questions(router: APIRouter):
    @router.post("/assistant/ask", tags=["只读财务指标与问答"], summary="受控只读财务问答（规则路由至指标层，拒绝写操作与无依据推算）")
    def ask_financial_assistant(body: schema.ControlledQuestionRequest, space: Space):
        return financial_metrics.ask_controlled_question(
            space,
            question=body.question,
            as_of=body.as_of,
            horizon_days=body.horizon_days,
            scenario_mode=body.scenario_mode,
            match_branch=body.match_branch,
        )


def register(router: APIRouter):
    @router.get("/policies/docs", tags=["企业制度库"], summary="查看当前企业对登录岗位可见的制度文档")
    def get_policy_docs(space: Space):
        return policy_kb.list_policy_docs(space)


    @router.post("/policies/docs", tags=["企业制度库"], summary="发布或追加企业制度新版本（仅管理员）")
    def post_policy_doc(body: schema.PolicyDocPublishRequest, space: Space):
        return policy_kb.publish_policy_doc(space, team.attributed(space, body))


    @router.get("/policies/search", tags=["企业制度库"], summary="按企业、岗位、生效日与版本检索制度条款与新旧冲突")
    def search_policy_docs(space: Space, query: str, as_of: date | None = None, include_historical: bool = False):
        return policy_kb.search_policies(space, query=query, as_of=as_of, include_historical=include_historical)


    @router.post("/assistant/executive-qa", tags=["受控财务助手"], summary="财务主管受控只读问答（拒绝无法核验结论）")
    def post_executive_qa(body: schema.ExecutiveQaRequest, space: Space):
        return executive_brief.ask_executive_question(space, body)


    @router.get("/assistant/briefings", tags=["受控财务助手"], summary="查看已保存的可编辑经营分析简报草稿")
    def get_executive_briefings(space: Space):
        return executive_brief.list_briefings(space)


    @router.post("/assistant/briefings", tags=["受控财务助手"], summary="从授权指标生成并保存可编辑经营简报草稿（不外发）")
    def post_executive_briefing(body: schema.ExecutiveBriefingRequest, space: Space):
        return executive_brief.save_briefing_draft(space, team.attributed(space, body))


    @router.get("/alerts", tags=["主动风险待办"], summary="查看当前企业站内风险跟进待办清单")
    def get_alerts(space: Space, status: str | None = None):
        return alerts.list_alerts(space, status=status)


    @router.post("/alerts/scan", tags=["主动风险待办"], summary="幂等扫描到期/逾期/低余额/账户异常并生成站内待办（不外发）")
    def post_alerts_scan(body: schema.AlertScanRequest, space: Space):
        return alerts.scan_alerts(space, team.attributed(space, body))


    @router.post("/alerts/action", tags=["主动风险待办"], summary="认领、关闭或重开站内风险待办并保留处理依据")
    def post_alerts_action(body: schema.AlertActionRequest, space: Space):
        return alerts.act_on_alert(space, team.attributed(space, body))


    @router.post("/treasury/plans/compare", tags=["资金调度建议"], summary="只读比较原计划与多账户调度候选方案（禁动锁定款）")
    def post_treasury_plan_compare(body: schema.TreasuryPlanCompareRequest, space: Space):
        return treasury_plan.compare_plans_view(space, body)


    @router.get("/treasury/plans/confirmations", tags=["资金调度建议"], summary="查看已留痕的资金调度方案人工确认记录")
    def get_treasury_plan_confirmations(space: Space):
        return treasury_plan.list_confirmations(space)


    @router.post("/treasury/plans/confirm", tags=["资金调度建议"], summary="人工确认可行资金调度方案（绝不触发自动转账）")
    def post_treasury_plan_confirm(body: schema.TreasuryPlanConfirmRequest, space: Space):
        return treasury_plan.confirm_plan(space, team.attributed(space, body))


    @router.post("/treasury/plans/benchmark", tags=["资金调度建议"], summary="SG-73：在小规模有上限样本上对照贪心方案与穷举参考方案（只读）")
    def post_treasury_plan_benchmark(body: treasury_plan.TreasuryPlanBenchmarkRequest, space: Space):
        return treasury_plan.benchmark_plans_view(space, body)


    @router.post("/treasury/plans/verify-confirmation", tags=["资金调度建议"], summary="SG-73：校验已确认资金调度方案在当前输入参数下是否仍然有效")
    def post_treasury_plan_verify(body: treasury_plan.TreasuryPlanVerifyConfirmationRequest, space: Space):
        return treasury_plan.verify_confirmation_validity(space, body)


    @router.get("/collab-review", tags=["多智能体协同复核"], summary="查看多智能体协同复核与人工接管台账")
    def get_collab_reviews(space: Space):
        return collab_review.list_reviews(space)


    @router.post("/collab-review/run", tags=["多智能体协同复核"], summary="运行三角色最小权限离线协同复核（补查最多一次）")
    def post_collab_run(body: schema.CollabReviewRunRequest, space: Space):
        return collab_review.start_review(space, body)


    @router.post("/collab-review/takeover", tags=["多智能体协同复核"], summary="人工接管并锁定最终裁决（防迟到智能体覆盖）")
    def post_collab_takeover(body: schema.CollabReviewTakeoverRequest, space: Space):
        return collab_review.human_takeover(space, team.attributed(space, body))


    @router.post("/collab-review/late-result", tags=["多智能体协同复核"], summary="验证人工接管后迟到智能体结果绝不可覆盖")
    def post_collab_late_result(body: schema.CollabReviewLateResultRequest, space: Space):
        return collab_review.submit_late_result(space, body)


    @router.post("/collab-review/recheck", tags=["多智能体协同复核"], summary="SG-77：人工接管后禁止新补查并审计留痕")
    def post_collab_recheck(body: collab_review.CollabRecheckRequest, space: Space):
        return collab_review.request_recheck_after_takeover(space, body)


    @router.get("/assistant/tools", tags=["受控财务助手"], summary="SG-74：查询当前主体与用途的白名单只读工具清单")
    def get_assistant_tools(space: Space, purpose: str = "company_query"):
        return assistant_v53.list_authorized_tools(space, purpose=purpose)  # type: ignore[arg-type]


    @router.post("/assistant/verifiable-qa", tags=["受控财务助手"], summary="SG-75：四层分离的可回算问答（原始事实/规则/假设/人工批注）")
    def post_verifiable_qa(body: assistant_v53.VerifiableQaRequest, space: Space):
        return assistant_v53.ask_verifiable_qa(space, body)


    @router.get("/assistant/qa-workpapers", tags=["受控财务助手"], summary="SG-75：查询问答证据工作底稿并实时屏蔽过期/无权引文")
    def get_qa_workpapers(space: Space, version: int | None = None, read_as_of: date | None = None):
        return assistant_v53.list_qa_workpapers(space, version=version, read_as_of=read_as_of)


    @router.post("/assistant/qa-workpapers", tags=["受控财务助手"], summary="SG-75：不可变归档已核验的可回算问答证据工作底稿")
    def post_qa_workpaper(body: assistant_v53.QaWorkpaperSaveRequest, space: Space):
        return assistant_v53.save_qa_workpaper(space, team.attributed(space, body))
