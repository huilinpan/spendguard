"""SpendGuard Web 应用。阻塞的数据库、单据解析和模型调用在同步路由中执行。"""
from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from datetime import date

from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException

from ..contracts.money import CurrencyScopeError
from ..ingest.loader import IngestError
from . import api, history_check, http_models as schema, ingest_api, team
from . import scopes
from .routing import COOKIE, Space, _guest
from .team_access import EnterpriseRoute
from . import routes_metrics
from . import routes_procurement
from . import routes_settlements
from . import routes_funds
from . import routes_assistant
from . import routes_accounting
from .pages import PAGES, STATIC, render_page
from . import analytics, intake, jobs, page_split
from .workspace import COOKIE_TTL, Database, WorkspaceError

MAX_BODY = 25 * 1024 * 1024
logger = logging.getLogger(__name__)


def _error(message: str, status: int) -> JSONResponse:
    from ..sensitive import private_text
    if private_text(message):
        message = "请求未完成，请检查输入内容"
    return JSONResponse({"error": message}, status_code=status, headers={"Cache-Control": "no-store"})


class RequestLimits:
    """在解析 JSON 前限制大小，流式请求同时检查实际接收字节。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] != "POST":
            return await self.app(scope, receive, send)

        headers = Request(scope).headers
        async def finish_small_tail():
            # Windows 短连接关闭前若有未读分块，客户端可能丢失 413 响应。
            # 只丢弃有限的尾部，不等待大文件上传完毕，也不把尾部交给 JSON 解析器。
            if headers.get("expect", "").lower() == "100-continue":
                return
            remaining = 64 * 1024
            try:
                async with asyncio.timeout(0.25):
                    while remaining > 0:
                        event = await receive()
                        if not event.get("more_body"):
                            return
                        remaining -= len(event.get("body", b""))
            except TimeoutError:
                return

        try:
            length = int(headers.get("content-length", "0"))
            if length < 0:
                raise ValueError
        except ValueError:
            return await _error("无效的请求长度", 400)(scope, receive, send)
        content_type = headers.get("content-type", "").split(";")[0].strip().lower()
        if headers.get("sec-fetch-site") == "cross-site":
            await finish_small_tail()
            return await _error("请从本站提交", 403)(scope, receive, send)
        if length > MAX_BODY:
            await finish_small_tail()
            return await _error("请求体过大", 413)(scope, receive, send)
        if (length or headers.get("transfer-encoding")) and content_type != "application/json":
            await finish_small_tail()
            return await _error("请使用 JSON 提交", 415)(scope, receive, send)

        size = 0

        async def limited_receive():
            nonlocal size
            event = await receive()
            size += len(event.get("body", b""))
            if size > MAX_BODY:
                if event.get("more_body"):
                    await finish_small_tail()
                raise HTTPException(413, "请求体过大")
            return event

        await self.app(scope, limited_receive, send)


def _ocr() -> bool:
    return bool(os.getenv("ZHIPU_API_KEY") or os.getenv("GLM_API_KEY"))


router = APIRouter(prefix="/api", route_class=EnterpriseRoute, responses={
    400: {"model": schema.Error, "description": "请求格式或单据内容有误"},
    "4XX": {"model": schema.Error, "description": "登录、额度或资源不可用"},
    500: {"model": schema.Error, "description": "服务暂不可用"},
})


@router.get("/health", tags=["服务"], summary="读取服务状态和 OCR 配置")
async def health() -> schema.Health:
    return schema.Health(ok=True, ocr=_ocr())


@router.get("/stats", tags=["审核台"], summary="统计样例数量")
def stats():
    return api.stats()


@router.get("/cases", tags=["审核台"], summary="列出结构化样例")
def cases():
    return api.list_cases()


@router.get("/cases/{case_id}", tags=["审核台"], summary="执行审核并返回报告")
def case(case_id: str):
    return api.get_case(case_id)


@router.get("/cases/{case_id}/narrative", tags=["审核台"], summary="生成样例审核说明")
def narrative(case_id: str):
    return api.run_narrative(case_id)


@router.get("/workspace", tags=["企业工作区"], summary="查看当前账户、额度和最近报告",
            response_model=schema.WorkspaceInfo)
def workspace(space: Space):
    restricted = bool(space.access and not space.access.enterprise)
    status = space.status()
    permissions = set(team.PERMISSIONS[space.role]) if space.company else set()
    if space.access and not space.access.can_delegate:
        permissions.discard("manage")
    if restricted:
        status.update(limit=0, remaining=0)
    return {**status, "ocr": _ocr() and not restricted, "reports": [] if restricted else space.recent(),
            "scope_context": scopes.context_id(space),
            "scope_version": getattr(space.access, "version", 0), "scope_restricted": restricted,
            "audit_day": date.today().isoformat(), "actor": space.actor,
            "role": space.role if space.company else "",
            "member_version": space.member_version if space.company else 0,
            "permissions": sorted(permissions)}


routes_procurement.register(router)


@router.get("/history/check", tags=["历史核查"], summary="按截止日核对合同、预算和在途已付")
def check_history(space: Space, as_of: date | None = None):
    return history_check.check(space, as_of or date.today())


@router.get("/history/export", tags=["历史核查"], summary="导出本企业差异和核对依据", response_class=Response)
def export_history(space: Space, as_of: date | None = None):
    data = check_history(space, as_of)
    return Response(history_check.to_csv(data), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="history-{data["as_of"]}.csv"'})


@router.get("/team/retention", tags=["企业成员"])
def retention_preview(space: Space):
    return jobs.retention(space)


@router.get("/team/scope", tags=["企业成员"])
def scope_info(space: Space):
    return scopes.describe(space)


@router.post("/team/scope/preview", tags=["企业成员"])
def preview_scope(body: scopes.Proposal, space: Space):
    return scopes.preview(space, body)


@router.post("/team/scope/activate", tags=["企业成员"])
def activate_scope(body: scopes.Activation, space: Space):
    return scopes.activate(space, body)


@router.get("/team", tags=["企业成员"], summary="查看本企业成员及岗位")
def team_members(space: Space):
    return team.members(space)


@router.get("/team/audit", tags=["企业成员"], summary="查看最近 100 条操作记录")
def team_audit(space: Space):
    return team.recent(space)


@router.post("/team/invite", tags=["企业成员"], summary="为指定新账号创建一次性加入码")
def invite_member(body: team.Invitation, space: Space):
    return team.invite(space, body)


@router.post("/team/join", tags=["企业成员"], summary="以一次性加入码创建成员账号并登录")
def join_team(body: team.Join, request: Request):
    request.state.new_token = team.join(request.app.state.database, body)
    return {"ok": True}


@router.post("/team/change", tags=["企业成员"], summary="按成员版本变更岗位或启停成员")
def change_member(body: team.Change, space: Space):
    return team.change(space, body)


@router.post("/team/leave", tags=["企业成员"], summary="退出企业并注销全部会话")
def leave_team(space: Space, request: Request):
    result = team.change(space)
    request.state.new_token = ""
    return result


routes_procurement.register_controls(router)


routes_settlements.register(router)


routes_funds.register_cashflow(router)


routes_metrics.register(router)


routes_assistant.register_questions(router)


routes_funds.register_schedule(router)


@router.post("/ingest/split-pages", tags=["V4.1 扩展分析"], summary="混合多页扫描件自动拆页分类与跨采购归组（只读预分拣，与审批独立）")
def post_ingest_split_pages(body: schema.PageSplitRequest, space: Space):
    return page_split.split_pages_preview(space, body)


@router.get("/budgets/variance", tags=["V4.1 扩展分析"], summary="预算执行进度偏差分析与分级预警（纯 Decimal 只读）")
def get_budgets_variance(
    space: Space,
    as_of: date | None = None,
    department: str | None = None,
    project: str | None = None,
):
    return analytics.get_budget_variance_view(space, as_of=as_of, department=department, project=project)


@router.post("/analytics/price-clues", tags=["V4.1 扩展分析"], summary="供应商历史价格波动与异常交易线索只读检测（不自动阻断付款）")
def post_analytics_price_clues(body: schema.PriceCluesRequest, space: Space):
    return analytics.analyze_price_and_tx_clues(space, body)


routes_funds.register(router)


routes_assistant.register(router)


routes_settlements.register_ledger(router)


routes_accounting.register(router)


@router.get("/reports/{report_id}", tags=["企业工作区"], summary="读取当前企业的历史报告",
            response_model=schema.Report)
def report(report_id: str, space: Space):
    return space.read_report(report_id)


@router.post("/login", tags=["企业工作区"], summary="登录企业账户")
def login(body: schema.Login, request: Request) -> schema.Success:
    fields = {"login": body.login, "password": body.password.get_secret_value()}
    request.state.new_token = request.app.state.database.authenticate(fields)
    return schema.Success(ok=True)


@router.post("/register", tags=["企业工作区"], summary="使用邀请码创建独立企业并登录")
def register(body: schema.Register, request: Request) -> schema.Success:
    fields = {"login": body.login, "company": body.company, "password": body.password.get_secret_value(),
              "invite": body.invite.get_secret_value()}
    request.state.new_token = request.app.state.database.authenticate(fields, create=True)
    return schema.Success(ok=True)


@router.post("/logout", tags=["企业工作区"], summary="退出当前登录")
def logout(request: Request) -> schema.Success:
    request.app.state.database.logout(request.cookies.get(COOKIE, ""))
    request.state.new_token = ""
    return schema.Success(ok=True)


@router.post("/ingest/sample", tags=["五单审核"], summary="载入模拟五单，不调用模型",
             response_model=schema.Demo)
def sample(space: Space):
    return ingest_api.sample_bundle(store=space)


@router.post("/ingest/extract", tags=["五单审核"], summary="读取一份单据并返回待确认的字段",
             response_model=schema.Draft, responses={
                 413: {"model": schema.Error, "description": "请求体超过 25 MiB"},
                 429: {"model": schema.Error, "description": "识别额度不足或草稿已满"},
                 502: {"model": schema.Error, "description": "外部识别未完成"},
             })
def extract(body: schema.Upload, space: Space):
    """自动识别会向外部模型发送单据内容，按处理页数预留额度。请仅用虚构或脱敏材料。"""
    return ingest_api.extract_document(body.filename, body.content_b64, body.doc_type.value,
                                      store=space, manual=body.manual)


@router.post("/ingest/jobs", tags=["企业后台识别"], status_code=202, summary="临时保存单据并排队识别")
def enqueue(body: schema.Upload, request: Request, space: Space):
    """仅限企业自动识别。暂存文件最长 30 分钟，同类型相同内容复用任务。"""
    item = jobs.submit(space, body)
    request.app.state.worker.wake.set()
    return item


@router.get("/ingest/jobs", tags=["企业后台识别"], summary="查看当前企业有效任务和进度")
def job_list(space: Space):
    return jobs.recent(space)


@router.get("/ingest/jobs/{key}", tags=["企业后台识别"], summary="取回识别草稿及最新确认值")
def job_result(key: str, space: Space):
    return jobs.result(space, key)


@router.post("/ingest/jobs/{key}/retry", tags=["企业后台识别"], status_code=202,
             summary="重试一次，可能再次产生模型费用")
def job_retry(key: str, request: Request, space: Space):
    item = jobs.retry(space, key)
    request.app.state.worker.wake.set()
    return item


@router.get("/ingest/session/{session_id}", tags=["五单审核"], summary="查看草稿确认状态")
def session(session_id: str, space: Space):
    return ingest_api.get_session(session_id, store=space)


@router.post("/ingest/confirm", tags=["五单审核"], summary="确认一份单据并返回修订号",
             response_model=schema.Confirmed)
def confirm(body: schema.Confirmation, space: Space):
    return ingest_api.confirm_document(body.session_id, body.values, store=space, revision=body.revision)


@router.post("/ingest/bundle", tags=["五单审核"], summary="审核五份已确认单据，企业账户自动归档",
             response_model=schema.BundleResult)
def bundle(body: schema.Bundle, space: Space):
    result = ingest_api.audit_bundle(body.sessions, as_of=body.as_of, store=space,
                                     scenario=body.demo_history, payee_documents=body.payees,
                                     budget_ref=body.budget)
    schema.Report.model_validate(result)
    return {**result, "report_id": space.archive(result, sessions=body.sessions)}


@router.post("/ingest/audit", tags=["五单审核"], summary="用已确认合同模拟其他四单（兼容旧演示）")
def audit(body: schema.SessionRef, space: Space):
    return ingest_api.audit_uploaded(body.session_id, store=space)


@router.post("/ingest/intake/preview", tags=["批次接入"])
def intake_preview(body: intake.Source, space: Space):
    return intake.preview(space, body)


@router.post("/ingest/intake/stage", tags=["批次接入"])
def intake_stage(body: intake.Review, space: Space):
    return intake.stage(space, body)


@router.get("/ingest/intake/page", tags=["批次接入"])
def intake_page(session_id: str, page_no: int, space: Space):
    return intake.source_page(space, session_id, page_no)


def _pages(app: FastAPI):
    from .contract_review import is_local

    def page(request: Request):
        path = {"/index.html": "/", "/ingest.html": "/ingest", "/cases.html": "/cases"}.get(
            request.url.path, request.url.path)
        local_tools = is_local(request)
        if path == "/contract-review" and not local_tools:
            raise WorkspaceError("自主审查仅在本机独立环境开放。", 403)
        enterprise = path == "/enterprise"
        if enterprise:
            path = "/ingest"
        if path == "/ingest" and not request.cookies.get(COOKIE):
            _guest(request)
        request.state.demo_page = path == "/ingest" and not enterprise
        return HTMLResponse(render_page(path, preview=not enterprise, local_tools=local_tools))

    def asset(request: Request):
        name = request.url.path.lstrip("/")
        suffix = name.rsplit(".", 1)[-1] if "." in name else ""
        content_type = {"css": "text/css", "js": "text/javascript", "json": "application/json",
                        "png": "image/png"}.get(suffix, "text/javascript")
        return Response((STATIC / name).read_bytes(), media_type=content_type)

    for path in (*PAGES, "/contract-review", "/enterprise", "/index.html", "/ingest.html", "/cases.html"):
        app.add_api_route(path, page, include_in_schema=False)
    for path in ("/tokens.css", "/site.css", "/showcase.css", "/home.css", "/workbench.css", "/investigation.css",
                 "/proof.css", "/operations.js", "/accounting.js", "/gl_reports.js", "/planning.js", "/delivery.js", "/evidence.js", "/coverage.js", "/workspace.js", "/desk.js", "/intake.js", "/team.js", "/scopes.js", "/approvals.js", "/finance.js", "/treasury.js", "/assistant.js", "/ledger.js", "/payees.js", "/obligations.js",
                 "/budgets.js", "/calendar.js", "/reconciliation.js", "/receivables.js", "/cashflow.js",
                 "/metrics.js", "/scheduling.js", "/closing.js", "/extensions.js", "/investigation.js", "/batch.js",
                 "/contract-review.js", "/contract-review.css", "/replay/investigation-replay.json"):
        app.add_api_route(path, asset, include_in_schema=False)


def create_app(database: Database | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app):
        app.state.database = database if database is not None else Database.from_env()
        app.state.demo_db = Database(guest_pages=0)
        worker = app.state.worker = jobs.Worker(app.state.database)
        if app.state.database.url:
            worker.thread.start()
        try:
            yield
        finally:
            app.state.demo_db.close()
            worker.stop.set()
            worker.wake.set()
            if database is None:
                app.state.database.close()

    app = FastAPI(
        title="SpendGuard 采购付款审核", version="0.9.1", lifespan=lifespan, redoc_url=None,
        description="先载入模拟五单，再逐份确认并审核。请保持同一浏览器会话。"
                    "企业审核会保存报告，访客不归档。测试时仅使用虚构数据。",
        swagger_ui_parameters={"validatorUrl": None},
    )
    app.add_middleware(RequestLimits)

    @app.middleware("http")
    async def response_headers(request: Request, call_next):
        try:
            response = await call_next(request)
        except Exception as exc:
            logger.error("请求失败 %s", type(exc).__name__)
            return _error("请求未完成，请稍后重试", 500)
        response.headers["Cache-Control"] = "no-store"
        if hasattr(request.state, "trace_id"):
            response.headers["X-SG-Request-ID"] = request.state.trace_id
        token = getattr(request.state, "new_token", None)
        if token is not None:
            secure = bool(os.getenv("RENDER")) or request.url.scheme == "https"
            response.set_cookie(COOKIE, token, max_age=COOKIE_TTL if token else 0,
                                httponly=True, secure=secure, samesite="lax")
        if getattr(request.state, "demo_page", False):
            demo_session.ensure_session(request, response)
        return response

    @app.exception_handler(RequestValidationError)
    async def invalid(request, exc):
        problem = exc.errors()[0]
        field = problem.get("loc", ())[-1:] or ("body",)
        if problem["type"] == "json_invalid":
            return _error("请求体不是合法 JSON", 400)
        messages = {"as_of": "审核日期应为 YYYY-MM-DD", "values": "请提交单据字段",
                    "sessions": "请提交五单", "doc_type": "不支持的单据类型",
                    "password": "密码需 12–128 个字符", "login": "账号需 3–80 个字符"}
        return _error(messages.get(field[0], "请检查请求字段和格式"), 400)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request, exc):
        return _error(str(exc.detail), exc.status_code)

    @app.exception_handler(WorkspaceError)
    async def workspace_error(request, exc):
        return _error(str(exc), exc.status)

    @app.exception_handler(CurrencyScopeError)
    @app.exception_handler(IngestError)
    async def ingest_error(request, exc):
        return _error(str(exc), 400)

    @app.exception_handler(KeyError)
    async def unknown_case(request, exc):
        return _error("未找到审核样例", 404)

    # Only fixed-case investigations are public. The enterprise API keeps its original routes.
    from . import contract_demo, contract_review, demo_session, preview_batch, preview_review

    _pages(app)
    app.include_router(router)
    for public in (contract_demo, contract_review, demo_session, preview_batch, preview_review):
        app.include_router(public.router, include_in_schema=False)
    return app
