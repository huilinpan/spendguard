"""Stateless, synthetic-only ledger investigation. Registered by preview.py only."""
import hashlib
import json
from datetime import date
from uuid import uuid4

from fastapi import APIRouter, HTTPException
from pydantic import ConfigDict, Field

from . import ingest_api, ledger
from .http_models import Bundle, Report
from .demo_session import DemoSpace as Space
from ..investigation.loop import Investigator
from ..investigation.mcp_bridge import InvestigationMCP
from ..investigation.model import ModelReply, ScriptedModel
from ..investigation.tools import ReportBundle, normalize_workspace_report, _record_dicts
from ..investigation.types import EvidenceKind, ObservationStatus, Scope, ToolName

router = APIRouter(prefix="/api/preview", include_in_schema=False)


class Sample(Bundle):
    model_config = ConfigDict(extra="forbid")


class Inquiry(Sample):
    snapshot: str = Field(pattern="^[0-9a-f]{64}$")


@router.get("/ready")
def ready():
    return {"site": "SpendGuard-P014"}


def audited(body, space):
    if space.company or space.db.url:
        raise HTTPException(403, "只支持模拟五单")
    raw = ingest_api.audit_bundle(body.sessions, as_of=body.as_of, store=space, scenario=body.demo_history)
    report = Report.model_validate(raw).model_dump(mode="json")
    if report["mode"] != "sample":
        raise HTTPException(403, "仅支持模拟数据")
    # This is a consistency check. Guest isolation is enforced by the draft store.
    binding = dict(report=report, sessions=body.sessions, scenario=body.demo_history)
    stamp = hashlib.sha256(json.dumps(binding, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    return dict(report, snapshot=stamp, report_id=None)


@router.post("/bundle")
def audit(body: Sample, space: Space):
    return audited(body, space)


class SampleSource:
    def __init__(self, scope, report):
        self.scope = scope
        self.bundle = ReportBundle(report=report, ledger=report["ledger"])

    def load(self, scope):
        if scope != self.scope:
            raise HTTPException(409, "本次调查范围已变化")
        return self.bundle


class InvoicePlanner(ScriptedModel):
    """Limit the answer to this invoice. Absence, an empty search and payment differ."""
    def act(self, request):
        if request.observations:
            last = request.observations[-1]
            kind = None
            if last.tool == ToolName.LOOKUP_LEDGER and last.status in (
                    ObservationStatus.UNAVAILABLE, ObservationStatus.EMPTY):
                kind = EvidenceKind.GAP
            if last.tool == ToolName.TRACE_PAYMENT:
                kind = EvidenceKind.PAYMENT
            if kind:
                ref, = [item.id for item in last.evidence if item.kind == kind]
                claim = "payment_status" if kind == EvidenceKind.PAYMENT else "coverage_gap"
                return ModelReply(dict(type="finish", claims=[dict(kind=claim, refs=[ref])]),
                                  provider=self.provider, kind="scripted")
        return super().act(request)


@router.post("/investigate")
def investigate(body: Inquiry, space: Space):
    raw = audited(body, space)
    if raw["snapshot"] != body.snapshot:
        raise HTTPException(409, "单据或账本已变化，请重新审核。")
    if not (raw.get("ledger") or {}).get("demo"):
        raise HTTPException(409, "五单尚未组装完成，请先修正报告中的字段。")
    day = date.fromisoformat(raw["as_of"])
    version, _, history = ledger.snapshot(space, True, body.demo_history, day)
    view = normalize_workspace_report(raw)
    book = view["ledger"]
    if history.available != book["available"] or version != book["version"]:
        raise HTTPException(409, "模拟账本与报告不一致。")
    book["records"] = _record_dicts(history)
    scope = Scope(run_id=uuid4().hex, owner=hashlib.sha256(space.owner.encode()).hexdigest(),
                  company="本机合成示例", report_key=body.snapshot, report_as_of=day,
                  ledger_available=history.available, ledger_version=version if history.available else None,
                  allowed_tools=(ToolName.INSPECT_REPORT, ToolName.LOOKUP_LEDGER, ToolName.TRACE_PAYMENT))
    mcp = InvestigationMCP(scope=scope, source=SampleSource(scope, view))
    try:
        result = Investigator(question="同号发票在查询窗口内是否有已付或在途记录？",
                              mcp=mcp, model=InvoicePlanner()).run()
    finally:
        mcp.close()
    steps = result.state.observations
    if not result.completed or len(result.claims) != 1 or len(steps) < 2:
        raise HTTPException(409, "本次调查未完成，未形成可验证结论。")
    last = steps[-1]
    status = last.status.value
    if last.tool == ToolName.TRACE_PAYMENT and last.status == ObservationStatus.OK:
        status = last.facts[0]["state"]
    if status not in {"paid", "in_flight", "empty", "unavailable"}:
        raise HTTPException(409, "未取得有效的账本查询结果。")
    return dict(snapshot=body.snapshot, status=status, answer=result.answer,
                decisions=result.model_calls, external_requests=0,
                steps=[dict(tool=o.tool.value, status=o.status.value,
                            refs=[e.id for e in o.evidence]) for o in steps],
                evidence=[dict(id=e.id, kind=e.kind.value, text=e.display_value)
                          for e in result.claims[0].evidence])
