"""Nine local, fixed-input witnesses. No database, credentials or provider transport."""
import hashlib
import json
import re
from datetime import date
from pathlib import Path

from fastapi import APIRouter, HTTPException

from ..investigation.loop import Investigator, Limits
from ..investigation.mcp_bridge import InvestigationMCP
from ..investigation.native_v4 import V4
from ..investigation.service import investigation_model, review_summary
from ..investigation.source import ContractAttachment
from ..investigation.tools import ReportBundle
from ..investigation.types import Scope, ToolName

router = APIRouter()
CASES = json.loads(Path(__file__).with_suffix(".json").read_bytes())


class DemoSource:
    def load(self, scope):
        ledger = dict(available=False, version=None, as_of=scope.report_as_of.isoformat(), records=[])
        return ReportBundle(ledger=ledger, report=dict(
            report_id=scope.report_key, case_id=scope.report_key, company=scope.company,
            mode="uploaded", as_of=ledger["as_of"], can_pay=False, disposition="manual",
            amount="275.00", findings=[], coverage=[], documents={}, ledger=ledger,
            contract_no="HT-FICT-01", invoice_no="INV-FICT-01", request_no="REQ-FICT-01",
            contract_hash=scope.contract_hash, contract_binding="verified",
            contract_verified=True, contract_type="txt"))


def scripted(case):
    actions = [("inspect_report", {}), ("search_contract", {"query": "尾款 付款", "kind": "payment"})]
    actions += [("fetch_clause", {"ref": ref}) for ref in case["fetch"]]
    actions.extend(case["decisions"])

    def send(messages, tools, **kwargs):
        if not actions and messages[-1]["role"] == "user":
            missing = re.search(r"回查候选 (c[1-9]\d*)", messages[-1]["content"])
            if missing:
                actions.extend([("fetch_clause", {"ref": missing[1]}), case["decisions"][-1]])
        if not actions:
            raise ValueError("no scripted action")
        action = actions.pop(0)
        message = dict(role="assistant", content=None)
        if isinstance(action, tuple):
            name, args = action
            message["tool_calls"] = [dict(id=f"tool_{len(messages)}", type="function",
                function=dict(name=name, arguments=json.dumps(args, ensure_ascii=False)))]
        else:
            message["content"] = json.dumps(action, ensure_ascii=False)
        return {"choices": [{"message": message}]}
    return send


@router.get("/api/contract-demo/{case_id}", include_in_schema=False)
def execute(case_id: str):
    case = CASES.get(case_id)
    if not case:
        raise HTTPException(404, "未知合成案例")
    raw = "".join(f"第{'一二'[i]}条 {line}\n" for i, line in enumerate(case["lines"])).encode()
    scope = Scope(run_id="demo-run", owner="demo-owner", company="原野合成技术有限公司",
                  report_key="RPT-SYN-01", report_as_of=date(2026, 12, 1),
                  ledger_version=None, ledger_available=False,
                  contract_hash=hashlib.sha256(raw).hexdigest(), allowed_tools=tuple(ToolName))
    mcp = InvestigationMCP(scope=scope, source=DemoSource(), protocol_version=V4,
                           contract=ContractAttachment(data=raw, filename="sample.txt"))
    try:
        result = Investigator(question=case["question"], mcp=mcp,
            model=investigation_model(scripted(case), contract_review=True), limits=Limits()).run()
    finally:
        mcp.close()
    if not result.completed:
        raise HTTPException(409, "演示脚本未通过核查")
    viewed = [o.facts[0]["citation_id"] for o in result.state.observations
              if o.tool == ToolName.FETCH_CLAUSE and o.facts and o.facts[0].get("verified")]
    return dict(id=case_id, mode="offline", answer=result.answer, review=review_summary(result),
                viewed=viewed, calls=result.model_calls, tools=result.tool_calls)
