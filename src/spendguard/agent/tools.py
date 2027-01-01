"""只读工具集：Agent 能做的事，全部在这里注册。

原则：
- **只读**：没有写库、没有支付、没有外部网络；
- **确定性**：同一参数永远同一结果（金额判定走引擎，不走模型）；
- **小接口**：返回纯 dict / 列表，便于审计与缓存。
"""

from __future__ import annotations

from typing import Any

from ..contracts import DocumentSet, History
from ..contracts.budgets import BudgetBook, BudgetContext
from ..contracts.obligations import ContractObligationBook
from ..contracts.payees import PayeeBook
from ..match.anomaly import AnomalyCode, spec
from ..match.engine import default_config, due_amount, evaluate_with_coverage
from ..match.obligations import review_obligations
from .harness import ToolRegistry, ToolSpec

AUDIT_FLOW_TOOLS = frozenset(
    {
        "run_match",
        "get_clause",
        "find_clauses",
        "get_history",
        "get_document",
    }
)

DOC_TYPES = ("contract", "purchase_order", "goods_receipt", "invoice", "payment_request")


def _clause_dict(c) -> dict[str, Any]:
    return {"clause_no": c.clause_no, "title": c.title, "text": c.text, "page": c.page, "kind": c.kind.value}


def build_registry(
    ds: DocumentSet,
    history: History,
    *,
    payees: PayeeBook | None = None,
    obligations: ContractObligationBook | None = None,
    budgets: BudgetBook | None = None,
    budget_context: BudgetContext | None = None,
) -> ToolRegistry:
    reg = ToolRegistry()

    def run_match(*, include_coverage: bool = False) -> list[dict[str, Any]] | dict[str, Any]:
        verdict, checks = evaluate_with_coverage(
            ds, history, payees=payees, obligations=obligations,
            budgets=budgets, budget_context=budget_context,
        )
        findings = [
            {
                "code": f.code,
                "severity": f.severity.value,
                "disposition": f.disposition.value,
                "field_path": f.field_path,
                "expected": f.expected,
                "actual": f.actual,
                "delta": f.delta,
                "message": f.message,
                "clause_no": f.clause_no,
                "evidence": list(f.evidence),
            }
            for f in verdict.findings
        ]
        if include_coverage:
            return {"findings": findings, "coverage": [c.model_dump() for c in checks]}
        return findings

    def _obligation_clauses() -> list[dict[str, Any]]:
        if obligations is None:
            return []
        try:
            ledger = history.for_contract(ds.contract.contract_no, ds.contract.total_amount.currency, ds.as_of)
        except ValueError:
            ledger = None
        review = review_obligations(ds, history, ledger, obligations, default_config())
        if not review.applies:
            return []
        return [
            {"clause_no": ref, "title": ref, "text": text, "page": page, "kind": "payment"}
            for ref, page, text in review.evidence
        ]

    def get_clause(clause_no: str) -> dict[str, Any] | None:
        for item in _obligation_clauses():
            if clause_no in item["clause_no"]:
                return item
        c = ds.contract.clause(clause_no)
        return _clause_dict(c) if c else None

    def find_clauses(kind: str) -> list[dict[str, Any]]:
        if kind == "payment":
            ob_clauses = _obligation_clauses()
            if ob_clauses:
                return ob_clauses
        return [_clause_dict(c) for c in ds.contract.clauses if c.kind.value == kind]

    def get_history() -> dict[str, Any]:
        try:
            ledger = history.for_contract(ds.contract.contract_no, ds.contract.total_amount.currency, ds.as_of)
        except ValueError as exc:
            return {"records": None, "committed": None, "invoice_nos": [], "error": str(exc)}
        return {
            "records": len(ledger.records),
            "committed": str(ledger.committed_amount()),
            "invoice_nos": [r.invoice_no for r in ledger.records],
        }

    def get_document(doc_type: str) -> dict[str, Any]:
        if doc_type == "goods_receipt":
            gr = ds.goods_receipt
            return {"present": gr is not None, "accepted": str(gr.total_accepted) if gr else "0"}
        doc = {
            "contract": ds.contract,
            "purchase_order": ds.purchase_order,
            "invoice": ds.invoice,
            "payment_request": ds.payment_request,
        }.get(doc_type)
        if doc is None:
            raise ValueError(f"未知单据类型：{doc_type}")
        return {"doc_id": doc.doc_id, "issued_on": str(doc.issued_on), "source_hash": doc.source_hash[:12]}

    reg.register(ToolSpec("run_match", "跑三方匹配，返回全部异常", read_only=True), run_match)
    reg.register(ToolSpec("get_clause", "按条款号取合同条款原文与页码", read_only=True), get_clause)
    reg.register(ToolSpec("find_clauses", "按条款类型检索合同条款", read_only=True), find_clauses)
    reg.register(ToolSpec("get_history", "取历史付款账本摘要", read_only=True), get_history)
    reg.register(ToolSpec("get_document", "取单据元信息", read_only=True), get_document)
    return reg


def clause_kind_of(code: str) -> str | None:
    """异常码 → 应引用的条款类型。用于取证时决定查哪类条款。"""
    try:
        s = spec(AnomalyCode(code))
    except ValueError:
        return None
    return s.clause_kind.value if s.clause_kind else None


def due_of(ds: DocumentSet) -> str:
    return str(due_amount(ds))
