"""取证 Agent 的状态图。

    intake → scan ─┬─(有异常)→ collect → decide → commit
                   └─(无异常)──────────→ decide → commit

每个节点只做一件事，且**不认识模型**：W2 全链路确定性，模型在 W3 才进场（且只写措辞）。
"""

from __future__ import annotations

from typing import Any

from ..contracts import Disposition, DocumentSet, Finding, History, Verdict
from ..contracts.budgets import BudgetBook, BudgetContext
from ..contracts.obligations import ContractObligationBook
from ..contracts.payees import PayeeBook
from ..match.anomaly import AnomalyCode
from ..match.coverage import RuleCheck
from ..match.engine import resolve_history
from ..match.softcheck import incomplete_findings
from .harness import AuditRecord, Budget, Harness
from .minigraph import CompiledGraph, Checkpointer, StateGraph
from .report import render_report
from .state import AgentResult, AgentState, Evidence
from .tools import AUDIT_FLOW_TOOLS, build_registry, clause_kind_of

NORMAL = AnomalyCode.NORMAL.value


def _step(state: dict[str, Any], name: str) -> list[str]:
    return [*state.get("steps", []), name]


def build_graph(h: Harness, checkpointer: Checkpointer | None = None) -> CompiledGraph:
    def intake(state: dict[str, Any]) -> dict[str, Any]:
        ds: DocumentSet = state["document_set"]
        present = ["contract", "purchase_order", "invoice", "payment_request"]
        if ds.goods_receipt is not None:
            present.append("goods_receipt")
        return {"case_id": ds.case_id, "documents": present, "steps": _step(state, "intake")}

    def scan(state: dict[str, Any]) -> dict[str, Any]:
        raw = h.call("run_match", include_coverage=True)
        findings = [Finding(**r) for r in raw["findings"]]
        checks = tuple(RuleCheck(**r) for r in raw["coverage"])
        return {"findings": findings, "coverage": checks, "steps": _step(state, "scan")}

    def after_scan(state: dict[str, Any]) -> str:
        has_anomaly = any(f.code != NORMAL for f in state.get("findings", []))
        return "collect" if has_anomaly else "decide"

    def collect(state: dict[str, Any]) -> dict[str, Any]:
        """按异常去查依据：先看该异常指向的条款号，再按条款类型兜底。"""
        evidence: list[Evidence] = []
        seen: set[str] = set()
        for f in state.get("findings", []):
            if f.code == NORMAL:
                continue
            if f.code == AnomalyCode.SPLIT_PAYMENT.value:
                # 沿用匹配时的贡献明细，避免按单合同或裸申请号重新取账。
                evidence.extend(
                    Evidence(kind="history", ref=f"拆单核对 {i}", text=line)
                    for i, line in enumerate(f.evidence, 1)
                )
                continue
            if f.field_path == "contract.payment_terms" or (
                f.code in (AnomalyCode.PAYMENT_TERM_VIOLATION.value, AnomalyCode.CUMULATIVE_OVER_CONTRACT.value)
                and f.clause_no
            ):
                ob_clauses = [
                    c for c in h.call("find_clauses", kind="payment")
                    if " · " in c.get("clause_no", "")
                ]
                if ob_clauses:
                    for c in ob_clauses:
                        if c["clause_no"] in seen:
                            continue
                        seen.add(c["clause_no"])
                        evidence.append(
                            Evidence(kind="clause", ref=c["clause_no"], text=c["text"], page=c["page"])
                        )
                    continue
            if f.clause_no and f.clause_no not in seen:
                clause = h.call("get_clause", clause_no=f.clause_no)
                if clause:
                    seen.add(f.clause_no)
                    evidence.append(
                        Evidence(
                            kind="clause",
                            ref=clause["clause_no"],
                            text=clause["text"],
                            page=clause["page"],
                        )
                    )
                continue
            kind = clause_kind_of(f.code)
            if kind:
                clauses = h.call("find_clauses", kind=kind)
                for c in clauses:
                    if c["clause_no"] in seen:
                        continue
                    seen.add(c["clause_no"])
                    evidence.append(
                        Evidence(kind="clause", ref=c["clause_no"], text=c["text"], page=c["page"])
                    )
                    break  # 一类异常只取一条最相关的条款
        return {"evidence": evidence, "steps": _step(state, "collect")}

    def decide(state: dict[str, Any]) -> dict[str, Any]:
        verdict = Verdict(case_id=state["case_id"], findings=tuple(state.get("findings", [])))
        return {"disposition": verdict.top_disposition, "steps": _step(state, "decide")}

    def commit(state: dict[str, Any]) -> dict[str, Any]:
        quality = tuple(incomplete_findings(state["document_set"]))
        report = render_report(
            case_id=state["case_id"],
            findings=tuple(state.get("findings", [])),
            evidence=tuple(state.get("evidence", [])),
            disposition=state["disposition"],
            audit_calls=len(h.records),
            budget_calls=h.budget.max_calls,
            coverage=state["coverage"],
            quality=quality,
        )
        return {"report": report, "quality": quality, "steps": _step(state, "commit")}

    g = StateGraph()
    g.add_node("intake", intake)
    g.add_node("scan", scan)
    g.add_node("collect", collect)
    g.add_node("decide", decide)
    g.add_node("commit", commit)

    g.set_entry_point("intake")
    g.add_edge("intake", "scan")
    g.add_conditional_edges("scan", after_scan, {"collect": "collect", "decide": "decide"})
    g.add_edge("collect", "decide")
    g.add_edge("decide", "commit")
    return g.compile(checkpointer=checkpointer)


def run_case(
    ds: DocumentSet,
    history: History | None = None,
    *,
    budget: Budget | None = None,
    allowed: frozenset[str] | None = None,
    checkpointer: Checkpointer | None = None,
    payees: PayeeBook | None = None,
    obligations: ContractObligationBook | None = None,
    budgets: BudgetBook | None = None,
    budget_context: BudgetContext | None = None,
) -> AgentResult:
    """跑一条单据集，返回结论 + 证据 + 审计。"""
    hist = resolve_history(ds, history)
    registry = build_registry(
        ds, hist, payees=payees, obligations=obligations,
        budgets=budgets, budget_context=budget_context,
    )
    harness = Harness(
        registry=registry,
        allowed=allowed if allowed is not None else AUDIT_FLOW_TOOLS,
        budget=budget or Budget(),
    )

    graph = build_graph(harness, checkpointer=checkpointer)
    initial: AgentState = {
        "case_id": ds.case_id,
        "document_set": ds,
        "history": hist,
        "findings": [],
        "evidence": [],
        "steps": [],
    }
    state = graph.invoke(dict(initial))

    return AgentResult(
        case_id=state["case_id"],
        findings=tuple(state.get("findings", [])),
        evidence=tuple(state.get("evidence", [])),
        disposition=state["disposition"],
        report=state["report"],
        coverage=state["coverage"],
        steps=tuple(state.get("steps", [])),
        audit=tuple(r.model_dump() for r in harness.records),
        budget_calls=harness.budget.calls,
        budget_tokens=harness.budget.tokens,
        quality=tuple(state.get("quality", ())),
    )


def audit_rows(records: list[AuditRecord]) -> list[dict[str, Any]]:
    return [r.model_dump() for r in records]


__all__ = ["build_graph", "run_case", "audit_rows"]
