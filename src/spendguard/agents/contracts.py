"""多 Agent 的契约：角色之间传结构化消息，不传自然语言聊天。

三个角色的消息都定义在这里，原因是：
- 类型化消息是"不是剧场"的硬证据（能单测、能回放、能审计）；
- 契约集中，改一处不会漏改另一处。

信息边界（刻意的）：
- `CaseMeta` 是 Planner 能看到的**全部**信息，必须不含引擎结论之外的标签
  （不含 expected codes、不含 group/label、不含原始金额）；
- `FindingSummary` 只暴露"引擎发现了什么类型的问题"，不暴露"应该引用哪条条款"
  （`clause_no` 留给 Auditor 自己去找）。
"""

from __future__ import annotations

from decimal import Decimal
from enum import Enum
from typing import Any, Iterable, Literal

from pydantic import BaseModel, ConfigDict, Field

from ..contracts import DocumentSet
from ..contracts.findings import Finding
from ..match.anomaly import AnomalyCode, spec

# 高风险：出现就该直接转人工，不进自动流程
HIGH_RISK_CODES: frozenset[str] = frozenset(
    {
        AnomalyCode.PAYEE_MISMATCH.value,
        AnomalyCode.SPLIT_PAYMENT.value,
        AnomalyCode.DUPLICATE_PAYMENT.value,
    }
)

AMOUNT_BANDS: tuple[tuple[Decimal, str], ...] = (
    (Decimal("50000"), "small"),
    (Decimal("200000"), "medium"),
)


class Route(str, Enum):
    """处置路径。三选一，由 Planner 决定。"""

    AUDIT = "audit"          # 走完整审核 + 取证
    NEED_DOCS = "need_docs"  # 材料不全，先向业务方要材料
    MANUAL = "manual"        # 高风险，人工直接处理


class FindingSummary(BaseModel):
    """给 Planner 看的摘要：只有"哪类问题"，没有"该引用哪条条款"。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    code: str
    severity: str
    field_path: str


class CaseMeta(BaseModel):
    """Planner 可见的全部信息。

    刻意不含：原始金额、expected codes、group、label、clause_no。
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    case_id: str
    amount_band: Literal["small", "medium", "large"]
    document_count: int = Field(ge=1, le=5)
    has_goods_receipt: bool
    supplier_name: str
    days_contract_to_invoice: int
    finding_codes: tuple[str, ...] = ()


class PlanDecision(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    route: Route
    reason: str = Field(min_length=1, max_length=200)
    source: Literal["rule", "model", "fallback"] = "rule"


class AuditReport(BaseModel):
    """Auditor 的输出。`cited_clauses` 是它自己去查的，不是引擎给的。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    case_id: str
    can_pay: bool
    disposition: str
    findings: tuple[FindingSummary, ...] = ()
    cited_clauses: tuple[str, ...] = ()
    steps_used: int = 0
    invalid_citations: tuple[str, ...] = ()


class ReviewVerdict(BaseModel):
    """Reviewer 的输出：只能加严，不能放宽。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    decision: Literal["agree", "escalate"]
    reasons: tuple[str, ...] = ()
    source: Literal["rule", "model", "fallback"] = "rule"


# ---------------------------------------------------------------- 元信息


def amount_band(amount: Decimal) -> Literal["small", "medium", "large"]:
    for limit, name in AMOUNT_BANDS:
        if amount < limit:
            return name  # type: ignore[return-value]
    return "large"


def build_case_meta(ds: DocumentSet, findings: tuple[Finding, ...] | list[Finding]) -> CaseMeta:
    """从单据 + 引擎结果构造 Planner 可见的元信息。

    注意：`findings` 传的是**引擎跑出来的结果**，不是用例标签。
    """
    codes: list[str] = []
    for f in findings:
        code = f.code.value if hasattr(f.code, "value") else str(f.code)
        if code == AnomalyCode.NORMAL.value:
            continue
        if code not in codes:
            codes.append(code)

    days = (ds.invoice.issued_on - ds.contract.effective_from).days
    return CaseMeta(
        case_id=ds.case_id,
        amount_band=amount_band(Decimal(ds.contract.total_amount.amount)),
        document_count=4 + (1 if ds.goods_receipt is not None else 0),
        has_goods_receipt=ds.goods_receipt is not None,
        supplier_name=ds.contract.supplier.name,
        days_contract_to_invoice=days,
        finding_codes=tuple(codes),
    )


# ---------------------------------------------------------------- 路由策略


def route_for(codes: tuple[str, ...] | list[str]) -> Route:
    """路由策略（也是 gold 的生成规则）。

    顺序有意义：
    1. 材料不全 → 先要材料（其他判断都建立在材料齐的基础上）
    2. 高风险 → 人工
    3. 其余 → 正常审核
    """
    code_set = set(codes)
    if AnomalyCode.DATA_INCOMPLETE.value in code_set:
        return Route.NEED_DOCS
    if code_set & HIGH_RISK_CODES:
        return Route.MANUAL
    return Route.AUDIT


def summarize_findings(findings: tuple[Finding, ...] | list[Finding]) -> tuple[FindingSummary, ...]:
    out: list[FindingSummary] = []
    for f in findings:
        code = f.code.value if hasattr(f.code, "value") else str(f.code)
        if code == AnomalyCode.NORMAL.value:
            continue
        severity = f.severity.value if hasattr(f.severity, "value") else str(f.severity)
        out.append(FindingSummary(code=code, severity=severity, field_path=f.field_path))
    return tuple(out)


def required_clause_kinds(findings: tuple[Finding, ...] | list[Finding]) -> tuple[str, ...]:
    """取证 gold：按异常矩阵推导"必须引用哪几类条款"。

    为什么不用 `Finding.clause_no` 当 gold：全量 146 条 findings 里只有 12 条带 clause_no（8%），
    拿它当标准只能覆盖 12 条，测不出什么。异常矩阵里每条异常都声明了 `clause_kind`
    （delivery / acceptance / payment / invoice），用「问题类型 → 条款类型」才是可测的。
    """
    codes = []
    for f in findings:
        code = f.code.value if hasattr(f.code, "value") else str(f.code)
        if code != AnomalyCode.NORMAL.value:
            codes.append(code)
    return required_clause_kinds_from_codes(codes)


def required_clause_kinds_from_codes(codes: Iterable[str]) -> tuple[str, ...]:
    """按异常码推导需要的条款类型（顺序稳定，去重）。未知码直接跳过，不抛错。"""
    kinds: list[str] = []
    for code in codes:
        try:
            anomaly = AnomalyCode(code)
        except ValueError:
            continue
        if anomaly is AnomalyCode.NORMAL:
            continue
        clause_kind = spec(anomaly).clause_kind
        if clause_kind is None:
            continue
        value = clause_kind.value
        if value not in kinds:
            kinds.append(value)
    return tuple(kinds)


def meta_as_prompt_payload(meta: CaseMeta) -> dict[str, Any]:
    return meta.model_dump(mode="json")


__all__ = [
    "AMOUNT_BANDS",
    "HIGH_RISK_CODES",
    "AuditReport",
    "CaseMeta",
    "FindingSummary",
    "PlanDecision",
    "ReviewVerdict",
    "Route",
    "amount_band",
    "build_case_meta",
    "meta_as_prompt_payload",
    "required_clause_kinds",
    "required_clause_kinds_from_codes",
    "route_for",
    "summarize_findings",
]
