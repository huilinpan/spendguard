"""调查层只读数据工具（A02，R1/R2 审查后修订）。

修订要点：
- **真实归档结构**优先：网站报告是 `sources[单据].fields[字段].normalized/confirmed`，
  没有顶层 invoice_no / documents；本模块统一生成只读视图，绝不向旧报告反写 company。
- 企业归属只认 Workspace 的 owner/company 与归档主键，不用展示名、短 case_id 或模型传值。
- 检索键（合同号 / 发票号 / 申请号）从归档规范化字段推导，缺键返回 unavailable。
- 查询语义与原审核一致：申请号必须同合同；发票按引擎窗口；合同额度复用 History.for_contract。
- 证据按用途分型：verdict / finding / quota / payment / gap，不再混用 report。
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Iterable, Protocol

from pydantic import BaseModel, ConfigDict, Field

from ..contracts import History, Money, PaidRecord
from ..match.engine import default_config
from ..mcp.protocol import RPCError
from .citations import CitationError, fetch_clause as fetch_citation
from .model import NATIVE_PROMPT_VERSION_V2, NATIVE_PROMPT_VERSION_V3
from .native_v4 import V4, redact
from .retrieval import RetrievalError, search as search_chunks
from .source import ContractAttachment, ContractDocument, SourceError
from ..mcp.registry import Registry, ToolSpec
from .types import (
    DocKind,
    ErrorCode,
    Evidence,
    EvidenceKind,
    GapKind,
    InvestigationError,
    ObservationStatus,
    Scope,
    ToolName,
)

CENT = Decimal("0.01")
ALLOWED_TOOLS: tuple[ToolName, ...] = (
    ToolName.INSPECT_REPORT,
    ToolName.READ_FIELD,
    ToolName.LOOKUP_LEDGER,
    ToolName.TRACE_PAYMENT,
    ToolName.SEARCH_CONTRACT,
    ToolName.FETCH_CLAUSE,
)
SCOPE_KEY = "{company}/{report_key}/v{version}"
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True)
class ContractBinding:
    """合同哈希的三态：归档是否具有完整摘要、范围是否绑定、两者是否一致。"""

    archive_digest: str | None
    scope_digest: str | None
    status: str  # verified / archive_missing / archive_invalid / scope_unbound / scope_invalid

    @property
    def verified(self) -> bool:
        return self.status == "verified"


def contract_binding(archive_digest: Any, scope_digest: Any) -> ContractBinding:
    archive_ok = isinstance(archive_digest, str) and bool(_SHA256_RE.fullmatch(archive_digest))
    scope_ok = isinstance(scope_digest, str) and bool(_SHA256_RE.fullmatch(scope_digest))
    if not archive_ok:
        status = "archive_missing" if not archive_digest else "archive_invalid"
        return ContractBinding(None, scope_digest if scope_ok else None, status)
    if not scope_ok:
        status = "scope_unbound" if not scope_digest else "scope_invalid"
        return ContractBinding(archive_digest, None, status)
    if archive_digest != scope_digest:
        raise InvestigationError(ErrorCode.STALE_SOURCE, "合同哈希与调查范围不符")
    return ContractBinding(archive_digest, scope_digest, "verified")

# 按 doc + field 定义可查字段及其模型展示方式（R4 复审）。
# alias：主体/编号/金额 → 稳定别名；literal：日期、税率等低敏值可原样展示。
FIELD_VIEW: dict[str, dict[str, str]] = {
    "contract": {
        "contract_no": "alias",
        "supplier_name": "alias",
        "buyer_name": "alias",
        "total_amount": "alias",
        "tax_rate": "literal",
        "signed_on": "literal",
        "effective_from": "literal",
        "effective_to": "literal",
    },
    "purchase_order": {
        "po_no": "alias",
        "supplier_name": "alias",
        "buyer_name": "alias",
        "total_amount": "alias",
        "created_on": "literal",
    },
    "goods_receipt": {
        "gr_no": "alias",
        "po_no": "alias",
        "received_on": "literal",
    },
    "invoice": {
        "invoice_no": "alias",
        "seller_name": "alias",
        "buyer_name": "alias",
        "amount": "alias",
        "tax_rate": "literal",
        "issued_on": "literal",
    },
    "payment_request": {
        "request_no": "alias",
        "requested_amount": "alias",
        "submitted_on": "literal",
    },
}


class ReportBundle(BaseModel):
    """归档报告 + 固定版本账本的只读快照。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    report: dict[str, Any]
    ledger: dict[str, Any]


class ReportSource(Protocol):
    def load(self, scope: Scope) -> ReportBundle: ...


# ---------------------------------------------------------------- 只读视图构造


def _text(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def _documents_from_sources(sources: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """真实归档 → documents 视图；区分"原文页码"与"人工改动"。"""
    documents: dict[str, dict[str, Any]] = {}
    for doc, source in (sources or {}).items():
        fields: dict[str, dict[str, Any]] = {}
        changes = {
            str(item.get("field")): item
            for item in (source.get("changes") or [])
            if isinstance(item, dict) and _text(item.get("before"))
        }
        for name, entry in (source.get("fields") or {}).items():
            if not isinstance(entry, dict):
                continue
            normalized = entry.get("normalized")
            confirmed = entry.get("confirmed")
            original = entry.get("original")
            value = normalized if _text(normalized) else confirmed
            # 显式 page（含 null）优先；只有旧归档没有 page 键时才回退 original_page
            page = entry.get("page") if "page" in entry else entry.get("original_page")
            # 改动判定：归档 changes 语义，或 original 与 confirmed 明确不同；格式化差异不算
            changed_by_history = (
                name in changes and _text(changes[name].get("after")) != _text(changes[name].get("before"))
            )
            changed_by_value = bool(_text(original)) and bool(_text(confirmed)) and _text(original) != _text(confirmed)
            changed = changed_by_history or changed_by_value
            fields[name] = {
                "value": value,
                "page": None if changed else page,
                "changed": changed,
            }
        documents[doc] = {"doc_id": doc, "fields": fields}
    return documents


def _summary(report: dict[str, Any]) -> dict[str, Any]:
    ledger = report.get("ledger") or {}
    return {
        key: ledger.get(key)
        for key in ("available", "version", "as_of", "paid", "in_flight", "remaining", "projected", "requested", "total", "count")
    }


def _ledger_view(report: dict[str, Any], records: Iterable[dict[str, Any]]) -> dict[str, Any]:
    view = dict(_summary(report))
    view["records"] = list(records)
    view["available"] = bool(view.get("available"))
    return view


def _report_view(
    *,
    report_id: str,
    company: str,
    raw: dict[str, Any],
    documents: dict[str, dict[str, Any]],
    records: Iterable[dict[str, Any]],
) -> dict[str, Any]:
    view = {
        "report_id": _text(raw.get("report_id") or raw.get("case_id")) or report_id,
        "company": company,
        "mode": raw.get("mode"),
        "as_of": raw.get("as_of"),
        "can_pay": bool(raw.get("can_pay")),
        "disposition": raw.get("disposition"),
        "amount": raw.get("amount"),
        "findings": list(raw.get("findings") or []),
        "coverage": list(raw.get("coverage") or []),
        "documents": documents,
        "ledger": _ledger_view(raw, records),
    }
    source_ledger = raw.get("ledger") or {}
    if view["amount"] in (None, ""):
        amount = (documents.get("contract") or {}).get("fields", {}).get("total_amount", {}).get("value")
        view["amount"] = amount
    # 兼容键：由规范化字段推导，供旧调用方读取；不是授权凭据
    view["contract_no"] = _text((documents.get("contract") or {}).get("fields", {}).get("contract_no", {}).get("value")) or None
    view["invoice_no"] = _text((documents.get("invoice") or {}).get("fields", {}).get("invoice_no", {}).get("value")) or None
    view["request_no"] = _text(
        (documents.get("payment_request") or {}).get("fields", {}).get("request_no", {}).get("value")
    ) or None
    view["ledger"]["available"] = bool(source_ledger.get("available"))
    view["ledger"]["version"] = source_ledger.get("version")
    view["ledger"]["as_of"] = source_ledger.get("as_of")
    return view


def _record_dicts(history: History) -> list[dict[str, Any]]:
    return [
        {
            "request_no": record.request_no,
            "invoice_no": record.invoice_no,
            "contract_no": record.contract_no or "",
            "status": record.status,
            "paid_on": record.paid_on.isoformat(),
            "amount": str(record.amount.amount),
            "supplier": record.supplier,
        }
        for record in history.records
    ]


def _paid_records(records: Iterable[dict[str, Any]]) -> list[PaidRecord]:
    parsed: list[PaidRecord] = []
    for record in records:
        try:
            parsed.append(
                PaidRecord(
                    request_no=_text(record.get("request_no")),
                    invoice_no=_text(record.get("invoice_no")),
                    contract_no=_text(record.get("contract_no")) or None,
                    status=record.get("status") if record.get("status") in {"paid", "in_flight"} else "paid",
                    paid_on=date.fromisoformat(_text(record.get("paid_on"))),
                    amount=Money.of(_text(record.get("amount")) or "0"),
                    supplier=record.get("supplier"),
                )
            )
        except Exception:  # noqa: BLE001 - 账本行不合法时整体视为不可用
            raise InvestigationError(ErrorCode.STALE_SOURCE, "账本记录无法解析") from None
    return parsed


# ---------------------------------------------------------------- fixture 数据源


@dataclass(frozen=True)
class FixtureSource:
    """读 `tests/fixtures/investigation/dev/` 下的合成样本（只读）。"""

    root: Path

    def load(self, scope: Scope) -> ReportBundle:
        raw = self._find_report(scope.report_key)
        if raw.get("company") != scope.company:
            raise InvestigationError(ErrorCode.UNAUTHORIZED, "报告不属于当前企业")
        if not scope.ledger_available:
            ledger = {"available": False, "version": 0, "as_of": raw.get("as_of"), "records": []}
            return ReportBundle(report=_report_view(
                report_id=scope.report_key, company=scope.company, raw=raw,
                documents=raw.get("documents") or {}, records=[],
            ), ledger=ledger)

        path = self.root / "ledgers" / f"{scope.company}-v{scope.ledger_version}.json"
        if not path.exists():
            raise InvestigationError(ErrorCode.STALE_SOURCE, "固定账本版本不可用，请重新审核")
        ledger_file = json.loads(path.read_text(encoding="utf-8"))
        if ledger_file.get("company") != scope.company:
            raise InvestigationError(ErrorCode.UNAUTHORIZED, "账本不属于当前企业")
        if ledger_file.get("version") != scope.ledger_version:
            raise InvestigationError(ErrorCode.STALE_SOURCE, "账本版本与调查范围不符")
        if ledger_file.get("as_of") != raw.get("as_of"):
            raise InvestigationError(ErrorCode.STALE_SOURCE, "账本截止日与报告审核日不符")
        records = ledger_file.get("records") or []
        view = _report_view(
            report_id=scope.report_key, company=scope.company, raw=raw,
            documents=raw.get("documents") or {}, records=records,
        )
        return ReportBundle(report=view, ledger=view["ledger"])

    def _find_report(self, report_key: str) -> dict[str, Any]:
        for path in sorted((self.root / "reports").glob("*.json")):
            report = json.loads(path.read_text(encoding="utf-8"))
            if report.get("report_id") == report_key or report.get("case_id") == report_key:
                return report
        raise InvestigationError(ErrorCode.BAD_ARGUMENT, "报告不存在或已过期")


# ---------------------------------------------------------------- workspace 数据源


@dataclass
class WorkspaceSource:
    """真实企业归档：按 Workspace 的 owner 读取归档主键，推导只读视图。

    授权只认 `Workspace.read_report(key)`（内部按 owner 过滤）与 Workspace 的 owner/company；
    旧报告没有 company 字段时不补写、不猜测，展示视图里的 company 来自工作区本身。
    """

    space: Any

    def load(self, scope: Scope) -> ReportBundle:
        from ..app import ledger as ledger_app

        owner = getattr(self.space, "owner", None)
        company = getattr(self.space, "company", None)
        if owner != scope.owner or company != scope.company:
            raise InvestigationError(ErrorCode.UNAUTHORIZED, "工作区与调查范围不符")
        try:
            raw = self.space.read_report(scope.report_key)
        except Exception as exc:  # noqa: BLE001 - 归档读取失败统一视为不可见
            raise InvestigationError(ErrorCode.UNAUTHORIZED, "报告不存在或不属于当前企业") from exc
        if not isinstance(raw, dict):
            raise InvestigationError(ErrorCode.BAD_ARGUMENT, "归档内容不可读")

        mode = raw.get("mode")
        if mode != "uploaded":
            raise InvestigationError(ErrorCode.OUT_OF_SCOPE, "只允许调查已上传归档的报告")
        if _text(raw.get("as_of")) != scope.report_as_of.isoformat():
            raise InvestigationError(ErrorCode.STALE_SOURCE, "报告审核日与调查范围不符")

        documents, contract_hash = self._documents(raw)
        binding = contract_binding(contract_hash, scope.contract_hash)
        derived_ledger = raw.get("ledger") or {}
        derived_version = derived_ledger.get("version")
        derived_available = bool(derived_ledger.get("available"))
        records: list[dict[str, Any]] = []

        if scope.ledger_available:
            if not derived_available or not isinstance(derived_version, int) or derived_version <= 0:
                raise InvestigationError(ErrorCode.STALE_SOURCE, "报告没有可用账本版本")
            if scope.ledger_version != derived_version:
                raise InvestigationError(ErrorCode.STALE_SOURCE, "调查范围绑定的账本版本与归档不符")
            try:
                version, cutoff, history = ledger_app.read(self.space, derived_version)
            except Exception as exc:  # noqa: BLE001
                raise InvestigationError(ErrorCode.STALE_SOURCE, "固定账本版本不可用") from exc
            if version != derived_version:
                raise InvestigationError(ErrorCode.STALE_SOURCE, "账本版本不可用，不得改用最新版")
            if cutoff != _text(raw.get("as_of")):
                raise InvestigationError(ErrorCode.STALE_SOURCE, "账本截止日与报告审核日不符")
            if history.available:
                records = _record_dicts(history)
        elif derived_available:
            raise InvestigationError(ErrorCode.STALE_SOURCE, "归档含账本，但调查范围未绑定版本")

        view = _report_view(
            report_id=scope.report_key,
            company=company,
            raw=raw,
            documents=documents,
            records=records,
        )
        view["contract_hash"] = binding.archive_digest
        view["contract_binding"] = binding.status
        view["contract_type"] = self._contract_type(raw)
        # 只有"归档有完整摘要 + 范围已绑定 + 两者一致"才算已验证；缺失/非法只允许看已有发现。
        view["contract_verified"] = binding.verified
        return ReportBundle(report=view, ledger=view["ledger"])

    @staticmethod
    def _contract_type(raw: dict[str, Any]) -> str | None:
        """解析器类型只从可信归档的文件名后缀取；非 pdf/txt 记为不可取证。"""
        sources = raw.get("sources")
        if not isinstance(sources, dict):
            return None
        filename = (sources.get("contract") or {}).get("filename")
        suffix = Path(str(filename or "")).suffix.lower().lstrip(".")
        return suffix if suffix in {"pdf", "txt"} else None

    @staticmethod
    def _documents(raw: dict[str, Any]) -> tuple[dict[str, dict[str, Any]], str | None]:
        sources = raw.get("sources")
        if isinstance(sources, dict) and sources:
            contract = sources.get("contract") or {}
            digest = contract.get("sha256")
            return _documents_from_sources(sources), digest if isinstance(digest, str) else None
        # 兼容旧的内存归档（fixture 形状）：本身已带 documents
        documents = raw.get("documents")
        if isinstance(documents, dict):
            return documents, None
        return {}, None


def normalize_workspace_report(raw: dict[str, Any]) -> dict[str, Any]:
    """把任意归档规范成工具视图（兼容 sources 与 documents 两种形状）。"""
    if isinstance(raw.get("sources"), dict) and raw["sources"]:
        return _report_view(
            report_id=_text(raw.get("case_id") or raw.get("report_id")),
            company=_text(raw.get("company")),
            raw=raw,
            documents=_documents_from_sources(raw["sources"]),
            records=(raw.get("ledger") or {}).get("records") or [],
        )
    report = dict(raw)
    report.setdefault("report_id", report.get("case_id", ""))
    report.setdefault("mode", report.get("mode"))
    report.setdefault("findings", [])
    report.setdefault("coverage", [])
    report.setdefault("documents", {})
    report.setdefault("ledger", {"available": False, "version": 0, "as_of": report.get("as_of", "")})
    return report


# ---------------------------------------------------------------- 上下文


@dataclass
class ToolContext:
    scope: Scope
    source: ReportSource
    protocol_version: str = NATIVE_PROMPT_VERSION_V2
    evidence_seq: int = 0
    alias_seq: int = 0
    aliases: dict[str, dict[str, Any]] = field(default_factory=dict)
    value_alias_seq: int = 0
    value_aliases: dict[str, str] = field(default_factory=dict)
    contract_attachment: ContractAttachment | None = None
    contract_document: ContractDocument | None = None
    issued_candidates: dict[str, dict[str, Any]] = field(default_factory=dict)
    evidence_store: dict[str, Evidence] = field(default_factory=dict)
    citation_evidence: dict[str, str] = field(default_factory=dict)
    # v3：同一合同/相同覆盖范围/同类缺口的证据去重缓存（仅保存证据号，调用审计另存）。
    search_gap_evidence: dict[tuple[Any, ...], str] = field(default_factory=dict)
    generic_roles_v2: bool = False

    @property
    def scope_key(self) -> str:
        return SCOPE_KEY.format(
            company=self.scope.company, report_key=self.scope.report_key, version=self.scope.ledger_version or 0
        )

    def new_evidence(self, kind: EvidenceKind, locator: str, display: str) -> Evidence:
        self.evidence_seq += 1
        digest = hashlib.sha256(f"{self.scope_key}|{locator}|{display}".encode("utf-8")).hexdigest()
        item = Evidence(
            id=f"e{self.evidence_seq}",
            kind=kind,
            locator=locator[:200],
            digest=digest,
            display_value=display[:500],
            scope_key=self.scope_key[:200],
        )
        self.evidence_store[item.id] = item
        return item

    def new_alias(self, record: dict[str, Any]) -> str:
        self.alias_seq += 1
        alias = f"p{self.alias_seq}"
        self.aliases[alias] = record
        return alias

    def display_alias(self, value: str) -> str:
        """同一取值在整轮调查中保持同一别名；原始值只留在服务端。"""
        text = _text(value)
        if not text:
            return text
        if text not in self.value_aliases:
            self.value_alias_seq += 1
            self.value_aliases[text] = f"aliased-{self.value_alias_seq}"
        return self.value_aliases[text]


# ---------------------------------------------------------------- 参数


class InspectArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ReadFieldArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    doc: DocKind
    field: str = Field(min_length=1, max_length=64)


class LookupArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    by: str = Field(pattern="^(request|invoice|contract)$")


class TraceArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ref: str = Field(pattern=r"^p[1-9][0-9]{0,3}$")


class SearchArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=120)
    kind: str = Field(pattern="^(payment|invoice|delivery|acceptance)$")


class FetchArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ref: str = Field(pattern=r"^c[1-9][0-9]{0,3}$")


def _payload(
    tool: ToolName,
    status: ObservationStatus,
    *,
    facts: list[dict[str, Any]],
    evidence: list[Evidence],
    aliases: list[str] | None = None,
    truncated: bool = False,
    gap: GapKind | None = None,
    message: str = "",
) -> dict[str, Any]:
    return {
        "tool": tool.value,
        "status": status.value,
        "facts": facts,
        "evidence": [item.model_dump(mode="json") for item in evidence],
        "aliases": aliases or [],
        "truncated": truncated,
        "gap": gap.value if gap else None,
        "message": message,
    }


# ---------------------------------------------------------------- 键推导与额度


def lookup_keys(report: dict[str, Any]) -> dict[str, str | None]:
    """从归档视图规范化字段推导检索键；缺键或空串返回 None。"""
    documents = report.get("documents") or {}

    def field(doc: str, name: str) -> str | None:
        entry = ((documents.get(doc) or {}).get("fields") or {}).get(name) or {}
        value = _text(entry.get("value"))
        return value or None

    return {
        "contract_no": field("contract", "contract_no") or _text(report.get("contract_no")) or None,
        "invoice_no": field("invoice", "invoice_no") or _text(report.get("invoice_no")) or None,
        "request_no": field("payment_request", "request_no") or _text(report.get("request_no")) or None,
        "request_contract_no": field("payment_request", "contract_no")
        or field("contract", "contract_no")
        or _text(report.get("contract_no"))
        or None,
    }


def contract_quota(report: dict[str, Any], records: list[dict[str, Any]], as_of: date, contract_no: str) -> dict[str, Any]:
    """合同额度：复用 History.for_contract，不用账本"最新总额"自行推算。"""
    try:
        history = History(records=tuple(_paid_records(records)), available=True)
        scoped = history.for_contract(contract_no, "CNY", as_of)
        paid = sum((r.amount.amount for r in scoped.records if r.status == "paid"), Decimal("0"))
        in_flight = sum((r.amount.amount for r in scoped.records if r.status == "in_flight"), Decimal("0"))
        summary = report.get("ledger") or {}
        total = summary.get("total")
        requested = summary.get("requested")
        try:
            total_amount = Decimal(_text(total)) if total is not None else None
        except (InvalidOperation, ValueError):
            total_amount = None
        remaining = None
        if total_amount is not None:
            remaining = total_amount - (paid + in_flight)
        return {
            "paid": str(paid.quantize(CENT)),
            "in_flight": str(in_flight.quantize(CENT)),
            "total": _text(total) or None,
            "requested": _text(requested) or None,
            "remaining": str(remaining.quantize(CENT)) if remaining is not None else None,
            "projected": summary.get("projected"),
            "count": len(scoped.records),
        }
    except Exception:  # noqa: BLE001 - 账本不足以计算额度时给部分信息
        summary = report.get("ledger") or {}
        return {
            "paid": summary.get("paid"),
            "in_flight": summary.get("in_flight"),
            "total": summary.get("total"),
            "requested": summary.get("requested"),
            "remaining": summary.get("remaining"),
            "projected": summary.get("projected"),
            "count": summary.get("count"),
        }


# ---------------------------------------------------------------- 四个工具


def inspect_report(ctx: ToolContext) -> dict[str, Any]:
    """原结论摘要：能不能付、卡在哪、漏了哪些检查；不返回报告全文。"""
    bundle = ctx.source.load(ctx.scope)
    report, ledger = bundle.report, bundle.ledger
    keys = lookup_keys(report)

    verdict = ctx.new_evidence(
        EvidenceKind.VERDICT,
        "verdict",
        f"原判定：{'可付款' if report.get('can_pay') else '不可付款'}（{report.get('disposition')}）",
    )
    evidence = [verdict]
    findings: list[dict[str, Any]] = []
    for index, finding in enumerate(report.get("findings") or [], start=1):
        code = str(finding.get("code", ""))
        if code == "normal":
            continue
        item = ctx.new_evidence(
            EvidenceKind.FINDING,
            f"findings/{code}/{finding.get('field') or '-'}",
            str(finding.get("message") or code),
        )
        evidence.append(item)
        findings.append(
            {
                "ref": f"f{index}",
                "code": code,
                "severity": finding.get("severity"),
                "field": finding.get("field"),
                "clause_no": finding.get("clause_no"),
                "evidence": item.id,
            }
        )

    quota_evidence = None
    summary = report.get("ledger") or {}
    if summary.get("available"):
        quota_evidence = ctx.new_evidence(
            EvidenceKind.QUOTA,
            "ledger/quota",
            f"账本额度：剩余 {summary.get('remaining')} 元，预计 {summary.get('projected')} 元"
            f"（已付 {summary.get('paid')}，在途 {summary.get('in_flight')}）",
        )
        evidence.append(quota_evidence)

    missing_checks = [
        row.get("code")
        for row in (report.get("coverage") or [])
        if isinstance(row, dict) and row.get("status") != "checked"
    ]
    facts = {
        "quota_evidence": quota_evidence.id if quota_evidence else None,
        "can_pay": bool(report.get("can_pay")),
        "disposition": report.get("disposition"),
        "as_of": report.get("as_of"),
        "amount": report.get("amount"),
        "findings": findings,
        "missing_checks": missing_checks,
        "ledger": {
            key: summary.get(key)
            for key in ("available", "version", "as_of", "paid", "in_flight", "remaining", "projected")
        },
        "verdict_evidence": verdict.id,
    }
    message = "" if summary.get("available") else "该报告没有可用账本，历史付款无法核对"
    return _payload(ToolName.INSPECT_REPORT, ObservationStatus.OK, facts=[facts], evidence=evidence, message=message)


def read_field(ctx: ToolContext, doc: str, field: str) -> dict[str, Any]:
    """读归档确认值；按字段白名单返回，人工改动与原页码区分（R4/R1 复审）。"""
    args = ReadFieldArgs(doc=doc, field=field)
    allowed = FIELD_VIEW.get(args.doc.value, {})
    if ctx.protocol_version in (NATIVE_PROMPT_VERSION_V3, V4) and args.field not in allowed:
        facts = {
            "error_code": "field_not_allowed",
            "doc": args.doc.value,
            "field": args.field,
            "allowed_fields": sorted(allowed),
            "hint": "该字段不是允许读取的公开字段，不要重复调用同一参数。"
                    "请使用 inspect_report 已返回的摘要，或按目的使用 lookup_ledger/search_contract 等只读工具。",
        }
        return _payload(
            ToolName.READ_FIELD, ObservationStatus.DENIED, facts=[facts], evidence=[],
            message="该字段不提供读取；请按 allowed_fields 调整参数，或使用 inspect_report 的摘要与合适工具。",
        )
    if args.field not in allowed:
        raise RPCError(
            -32602,
            "该字段不提供给模型",
            {"available": sorted(allowed)},
        )
    bundle = ctx.source.load(ctx.scope)
    documents = bundle.report.get("documents") or {}
    entry = documents.get(args.doc.value)
    if ctx.protocol_version in (NATIVE_PROMPT_VERSION_V3, V4) and entry is None:
        item = ctx.new_evidence(
            EvidenceKind.GAP, f"documents/{args.doc.value}/unavailable",
            f"归档报告没有提供 {args.doc.value} 的确认字段，无法读取",
        )
        facts = {
            "error_code": "document_not_archived",
            "doc": args.doc.value,
            "field": args.field,
            "allowed_fields": sorted(allowed),
            "archived_fields": [],
            "hint": "该单据在归档报告中没有可读确认字段；不要重复读取。"
                    "直接使用 inspect_report 已返回的摘要，或改用 lookup_ledger 等适合的工具。",
            "evidence": item.id,
        }
        return _payload(
            ToolName.READ_FIELD, ObservationStatus.UNAVAILABLE, facts=[facts],
            evidence=[item], gap=GapKind.NOT_FOUND,
            message="该单据的归档确认字段不可用，不能读取原值；不要重复调用同一字段。",
        )
    if entry is None:
        raise RPCError(-32002, f"报告没有该单据：{args.doc.value}")
    fields = entry.get("fields") or {}
    if ctx.protocol_version in (NATIVE_PROMPT_VERSION_V3, V4) and args.field not in fields:
        item = ctx.new_evidence(
            EvidenceKind.GAP, f"documents/{args.doc.value}/{args.field}/unavailable",
            f"归档未提供 {args.doc.value}.{args.field} 的确认值",
        )
        facts = {
            "error_code": "field_not_archived",
            "doc": args.doc.value,
            "field": args.field,
            "allowed_fields": sorted(allowed),
            "archived_fields": sorted(fields),
            "hint": "该字段在白名单内，但归档没有提供确认值；不要重复读取。"
                    "请使用 inspect_report 的摘要或改用合适的只读工具继续。",
            "evidence": item.id,
        }
        return _payload(
            ToolName.READ_FIELD, ObservationStatus.UNAVAILABLE, facts=[facts],
            evidence=[item], gap=GapKind.NOT_FOUND,
            message="归档没有提供该字段的确认值，不能读取；不要重复调用同一字段。",
        )
    if args.field not in fields:
        raise RPCError(-32002, f"归档缺少字段 {args.field}", {"available": sorted(fields)})

    meta = fields[args.field]
    page = meta.get("page")
    changed = bool(meta.get("changed"))
    raw_value = meta.get("value")
    # 字段级展示方式：主体/编号/金额 → 稳定别名；日期/税率等允许原样。
    if allowed[args.field] == "alias":
        value = ctx.display_alias(raw_value) if _text(raw_value) else raw_value
    else:
        value = raw_value
    if changed:
        locator = f"documents/{args.doc.value}/{args.field}#changed"
        display = f"{args.field}：人工修改值（无原文页码）"
    elif page is not None:
        locator = f"documents/{args.doc.value}/{args.field}/page/{page}"
        display = f"{args.field}：原文第 {page} 页"
    else:
        locator = f"documents/{args.doc.value}/{args.field}/confirmed"
        display = f"{args.field}：已确认值（无原文页码）"

    item = ctx.new_evidence(EvidenceKind.FINDING, locator, display)
    facts = {
        "doc": args.doc.value,
        "field": args.field,
        "value": value,
        "changed": changed,
        "page": page,
        "evidence": item.id,
    }
    return _payload(ToolName.READ_FIELD, ObservationStatus.OK, facts=[facts], evidence=[item])


def _match_invoice(
    history: History, invoice_no: str, as_of: date
) -> tuple[list[PaidRecord], list[PaidRecord]]:
    """复用引擎窗口配置；窗口外同号记录单独返回，不算命中。"""
    window_days = default_config().duplicate_window_days
    cutoff = as_of - timedelta(days=window_days)
    within = list(history.duplicated((invoice_no,), as_of, window_days))
    outside = [
        record
        for record in history.records
        if record.invoice_no == invoice_no and record.paid_on < cutoff
    ]
    return within, outside


def lookup_ledger(ctx: ToolContext, by: str) -> dict[str, Any]:
    """按本申请/本发票/本合同查固定版本账本；返回别名而不是真实编号。"""
    args = LookupArgs(by=by)
    bundle = ctx.source.load(ctx.scope)
    report, ledger = bundle.report, bundle.ledger
    keys = lookup_keys(report)
    as_of = date.fromisoformat(_text(report.get("as_of"))) if report.get("as_of") else ctx.scope.report_as_of

    if not ledger.get("available"):
        item = ctx.new_evidence(EvidenceKind.GAP, "ledger", "账本不可用：无法查询历史付款或同票记录")
        return _payload(
            ToolName.LOOKUP_LEDGER,
            ObservationStatus.UNAVAILABLE,
            facts=[{"quota": None}],
            evidence=[item],
            gap=GapKind.LEDGER_UNAVAILABLE,
            message="该报告没有可用账本，不能声称已查空",
        )

    try:
        history = History(records=tuple(_paid_records(ledger.get("records") or [])), available=True)
    except InvestigationError as exc:
        item = ctx.new_evidence(EvidenceKind.GAP, "ledger", "账本记录无法解析")
        return _payload(
            ToolName.LOOKUP_LEDGER,
            ObservationStatus.UNAVAILABLE,
            facts=[{"quota": _quota(report)}],
            evidence=[item],
            gap=GapKind.LEDGER_UNAVAILABLE,
            message=str(exc),
        )

    contract_no = keys.get("contract_no")
    matches: list[PaidRecord] = []
    out_of_window: list[PaidRecord] = []
    needle: str | None

    if args.by == "request":
        needle = keys.get("request_no")
        request_contract = keys.get("request_contract_no")
        if not needle or not request_contract:
            return _missing_key(ctx, "申请号或合同号", report)
        matches = [
            record
            for record in history.records
            if record.request_no == needle and (record.contract_no or request_contract) == request_contract
        ]
    elif args.by == "invoice":
        needle = keys.get("invoice_no")
        if not needle:
            return _missing_key(ctx, "发票号", report)
        matches, out_of_window = _match_invoice(history, needle, as_of)
    else:
        needle = contract_no
        if not needle:
            return _missing_key(ctx, "合同号", report)
        matches = list(history.for_contract(needle, "CNY", as_of).records)

    truncated = len(matches) > 5
    matches = matches[:5]
    if not matches:
        item = ctx.new_evidence(
            EvidenceKind.GAP,
            f"ledger/v{ledger.get('version')}/{args.by}",
            "已查询固定版本账本，未发现窗口内匹配记录" if args.by == "invoice" else "已查询固定版本账本，未发现匹配记录",
        )
        facts = {
            "quota": _quota(report),
            "matches": [],
            "out_of_window": [
                {"state": record.status, "paid_on": record.paid_on.isoformat(), "amount": str(record.amount.amount)}
                for record in out_of_window[:5]
            ],
        }
        return _payload(
            ToolName.LOOKUP_LEDGER,
            ObservationStatus.EMPTY,
            facts=[facts],
            evidence=[item],
            gap=GapKind.NOT_FOUND,
            message="账本已查、窗口内无匹配记录" if args.by == "invoice" else "账本已查、无匹配记录",
        )

    evidence: list[Evidence] = []
    aliases: list[str] = []
    facts_matches: list[dict[str, Any]] = []
    for record in matches:
        alias = ctx.new_alias(
            {
                "request_no": record.request_no,
                "invoice_no": record.invoice_no,
                "contract_no": record.contract_no or "",
                "status": record.status,
                "paid_on": record.paid_on.isoformat(),
                "amount": str(record.amount.amount),
            }
        )
        aliases.append(alias)
        item = ctx.new_evidence(
            EvidenceKind.PAYMENT,
            f"ledger/v{ledger.get('version')}/{alias}",
            f"{'已付' if record.status == 'paid' else '在途'} {record.amount.amount} 元",
        )
        evidence.append(item)
        facts_matches.append(
            {
                "ref": alias,
                "state": record.status,
                "amount": str(record.amount.amount),
                "paid_on": record.paid_on.isoformat(),
                "same_contract": (record.contract_no or contract_no) == contract_no,
                "in_window": args.by != "invoice" or record in matches,
                "evidence": item.id,
            }
        )

    quota = _quota(report)
    if args.by == "contract" and contract_no:
        quota = contract_quota(report, ledger.get("records") or [], as_of, contract_no)

    facts = {
        "quota": quota,
        "matches": facts_matches,
        "out_of_window": [
            {"state": record.status, "paid_on": record.paid_on.isoformat(), "amount": str(record.amount.amount)}
            for record in out_of_window[:5]
        ],
    }
    return _payload(
        ToolName.LOOKUP_LEDGER,
        ObservationStatus.OK,
        facts=[facts],
        evidence=evidence,
        aliases=aliases,
        truncated=truncated,
        message="存在窗口内匹配记录" if not truncated else "存在更多匹配，已截断",
    )


def _missing_key(ctx: ToolContext, what: str, report: dict[str, Any]) -> dict[str, Any]:
    item = ctx.new_evidence(EvidenceKind.GAP, "documents/missing-key", f"归档缺少检索键：{what}")
    return _payload(
        ToolName.LOOKUP_LEDGER,
        ObservationStatus.UNAVAILABLE,
        facts=[{"quota": _quota(report), "matches": []}],
        evidence=[item],
        gap=GapKind.NOT_FOUND,
        message=f"归档缺少{what}，无法查询",
    )


def trace_payment(ctx: ToolContext, ref: str) -> dict[str, Any]:
    """只接受本轮 lookup_ledger 返回的别名；跨轮复用或瞎编别名一律拒绝。"""
    args = TraceArgs(ref=ref)
    record = ctx.aliases.get(args.ref)
    if record is None:
        raise RPCError(
            -32002,
            "该别名不存在或不属于本次调查",
            {"hint": "先调用 lookup_ledger 取得别名，再查对应付款"},
        )
    bundle = ctx.source.load(ctx.scope)
    ledger = bundle.ledger
    item = ctx.new_evidence(
        EvidenceKind.PAYMENT,
        f"ledger/v{ledger.get('version')}/{args.ref}/status",
        f"{'已付' if record.get('status') == 'paid' else '在途'} {record.get('amount')} 元",
    )
    facts = {
        "ref": args.ref,
        "state": record.get("status"),
        "paid_on": record.get("paid_on"),
        "amount": record.get("amount"),
        "same_contract": (record.get("contract_no") or "") == (lookup_keys(bundle.report).get("contract_no") or ""),
        "source_version": ledger.get("version"),
        "evidence": item.id,
    }
    return _payload(ToolName.TRACE_PAYMENT, ObservationStatus.OK, facts=[facts], evidence=[item])


class _ContractBlocked(Exception):
    def __init__(self, gap: GapKind, code: str, message: str) -> None:
        super().__init__(message)
        self.gap = gap
        self.code = code
        self.message = message


def _require_contract(ctx: ToolContext) -> ContractDocument:
    """search_contract 与 fetch_clause 共用同一校验：不信任布尔标志。"""
    try:
        bundle = ctx.source.load(ctx.scope)
        binding = contract_binding(bundle.report.get("contract_hash"), ctx.scope.contract_hash)
    except InvestigationError as exc:
        raise _ContractBlocked(
            GapKind.CONTRACT_SOURCE, exc.code.value, "合同原件无法验证，请重新上传五单"
        ) from exc
    if not binding.verified:
        raise _ContractBlocked(GapKind.CONTRACT_SOURCE, binding.status, "合同原件无法验证，请重新上传五单")
    if ctx.contract_document is None:
        if ctx.contract_attachment is None:
            raise _ContractBlocked(GapKind.CONTRACT_SOURCE, "missing_attachment", "尚未提供合同原件，无法引用原文")
        source_type = bundle.report.get("contract_type")
        if not source_type:
            raise _ContractBlocked(
                GapKind.CONTRACT_SOURCE, "contract_type_unavailable", "归档缺少可信合同类型，请重新上传五单"
            )
        attachment = ctx.contract_attachment
        try:
            ctx.contract_document = attachment.load(binding.archive_digest, source_type=source_type)
        except SourceError as exc:
            gap = GapKind.UNREADABLE if exc.code.value in {"encrypted", "unreadable", "no_text", "unsupported_type"} else GapKind.CONTRACT_SOURCE
            raise _ContractBlocked(gap, exc.code.value, f"合同原件不可用：{exc.message}") from exc
        finally:
            # 解析后不保留原始字节引用，避免上下文持久化原件
            ctx.contract_attachment = None
    if ctx.contract_document.doc_hash != binding.archive_digest:
        raise _ContractBlocked(GapKind.CONTRACT_SOURCE, "digest_mismatch", "合同原件与归档不一致")
    return ctx.contract_document


def _blocked_contract(ctx: ToolContext, tool: ToolName, blocked: _ContractBlocked) -> dict[str, Any]:
    item = ctx.new_evidence(EvidenceKind.GAP, f"contract/{blocked.code}", blocked.message)
    return _payload(
        tool,
        ObservationStatus.UNAVAILABLE,
        facts=[{"hits": [], "read_scope": "", "blocked": blocked.code}],
        evidence=[item],
        gap=blocked.gap,
        message=blocked.message,
    )


def search_contract(ctx: ToolContext, query: str, kind: str) -> dict[str, Any]:
    """检索合同原文候选；只给候选编号/位置/覆盖范围，必须 fetch_clause 回查后才能引用。"""
    args = SearchArgs(query=query, kind=kind)
    try:
        document = _require_contract(ctx)
    except _ContractBlocked as blocked:
        return _blocked_contract(ctx, ToolName.SEARCH_CONTRACT, blocked)

    try:
        result = search_chunks(document, args.query, args.kind)
    except RetrievalError as exc:
        raise RPCError(-32602, f"检索参数非法：{exc}") from exc

    coverage = {
        "read_scope": result.note,
        "unread_pages": list(result.unread_pages),
        "empty_pages": list(document.empty_pages),
        "partial": result.partial,
        "kind": args.kind,
    }
    coverage_incomplete = bool(result.unread_pages or document.empty_pages or result.partial)
    coverage_state = (
        ("incomplete" if coverage_incomplete else "complete") + ("_hit" if result.found else "_no_hit")
    )
    v3 = ctx.protocol_version in (NATIVE_PROMPT_VERSION_V3, V4)
    if v3:
        coverage["coverage_state"] = coverage_state

    if not result.found:
        gap = GapKind.UNREADABLE if (v3 and coverage_incomplete) else GapKind.NOT_FOUND
        if v3:
            cache_key = (
                document.doc_hash, ctx.scope.report_key, tuple(result.unread_pages),
                tuple(document.empty_pages), bool(result.partial), gap.value,
            )
            existing = ctx.search_gap_evidence.get(cache_key)
            if existing is not None and existing in ctx.evidence_store:
                item = ctx.evidence_store[existing]
            else:
                item = ctx.new_evidence(EvidenceKind.GAP, "contract/search", result.note)
                ctx.search_gap_evidence[cache_key] = item.id
        else:
            item = ctx.new_evidence(EvidenceKind.GAP, "contract/search", result.note)
        facts = {"query": args.query, "hits": [], **coverage}
        return _payload(
            ToolName.SEARCH_CONTRACT,
            ObservationStatus.EMPTY,
            facts=[facts],
            evidence=[item],
            gap=gap,
            message=result.note,
        )

    hits: list[dict[str, Any]] = []
    for rank, hit in enumerate(result.hits, start=1):
        chunk = next(item for item in document.chunks if item.chunk_id == hit.chunk_ref)
        # 登记本次调查已发出的候选：fetch_clause 只接受这里出现过的 ref
        ctx.issued_candidates[hit.chunk_ref] = {
            "doc_hash": document.doc_hash,
            "parser_version": document.parser_version,
            "text_hash": chunk.text_hash,
            "start": hit.start,
            "end": hit.end,
            "page": hit.page,
            "line_range": hit.line_range,
            "report_key": ctx.scope.report_key,
        }
        hits.append(
            {
                "ref": hit.chunk_ref,
                "rank": rank,
                "score": round(hit.score, 3),
                "label": "相关片段",
                "page": hit.page,
                "line_range": list(hit.line_range) if hit.line_range else None,
            }
        )

    facts = {"query": args.query, "hits": hits, **coverage}
    return _payload(
        ToolName.SEARCH_CONTRACT,
        ObservationStatus.OK,
        facts=[facts],
        evidence=[],
        message=result.note,
    )


def fetch_clause(ctx: ToolContext, ref: str) -> dict[str, Any]:
    """回查本次检索返回过的候选；未签发/来源变化一律拒绝，不生成合同证据。"""
    args = FetchArgs(ref=ref)
    try:
        document = _require_contract(ctx)
    except _ContractBlocked as blocked:
        return _blocked_contract(ctx, ToolName.FETCH_CLAUSE, blocked)

    candidate = ctx.issued_candidates.get(args.ref)
    if candidate is None:
        item = ctx.new_evidence(
            EvidenceKind.GAP, "contract/unissued", "该候选未经本次检索返回，不能作为合同引用"
        )
        return _payload(
            ToolName.FETCH_CLAUSE,
            ObservationStatus.UNAVAILABLE,
            facts=[{"citation_id": None, "hits": [], "blocked": "unissued_candidate"}],
            evidence=[item],
            gap=GapKind.NOT_FOUND,
            message="该候选未经本次检索返回，请先 search_contract 获取候选",
        )
    if (
        candidate.get("doc_hash") != document.doc_hash
        or candidate.get("parser_version") != document.parser_version
        or candidate.get("report_key") != ctx.scope.report_key
    ):
        item = ctx.new_evidence(
            EvidenceKind.GAP, "contract/changed", "合同原件与候选来源不一致，需重新检索"
        )
        return _payload(
            ToolName.FETCH_CLAUSE,
            ObservationStatus.UNAVAILABLE,
            facts=[{"citation_id": None, "hits": [], "blocked": "source_changed"}],
            evidence=[item],
            gap=GapKind.NOT_FOUND,
            message="合同原件与候选来源不一致，请重新检索",
        )

    chunk = next((entry for entry in document.chunks if entry.chunk_id == args.ref), None)
    if chunk is None:
        item = ctx.new_evidence(EvidenceKind.GAP, "contract/missing", "候选片段不在当前合同")
        return _payload(
            ToolName.FETCH_CLAUSE,
            ObservationStatus.UNAVAILABLE,
            facts=[{"citation_id": None, "hits": [], "blocked": "candidate_missing"}],
            evidence=[item],
            gap=GapKind.NOT_FOUND,
            message="候选片段不在当前合同，请重新检索",
        )
    expected = {
        "text_hash": chunk.text_hash,
        "start": chunk.start,
        "end": chunk.end,
        "page": chunk.page,
        "line_range": chunk.line_range,
    }
    if any(candidate.get(key) != value for key, value in expected.items()):
        item = ctx.new_evidence(EvidenceKind.GAP, "contract/metadata", "候选签发记录与当前片段不一致")
        return _payload(
            ToolName.FETCH_CLAUSE,
            ObservationStatus.UNAVAILABLE,
            facts=[{"citation_id": None, "hits": [], "blocked": "candidate_metadata"}],
            evidence=[item],
            gap=GapKind.NOT_FOUND,
            message="候选签发记录与当前片段不一致，请重新检索",
        )

    try:
        citation = fetch_citation(document, args.ref)
    except CitationError as exc:
        item = ctx.new_evidence(EvidenceKind.GAP, "contract/citation", exc.message)
        return _payload(
            ToolName.FETCH_CLAUSE,
            ObservationStatus.UNAVAILABLE,
            facts=[{"citation_id": None, "hits": [], "blocked": exc.code.value}],
            evidence=[item],
            gap=GapKind.NOT_FOUND,
            message=exc.message,
        )

    if citation.page is not None:
        location = f"第 {citation.page} 页"
    elif citation.line_range is not None:
        location = f"第 {citation.line_range[0]}–{citation.line_range[1]} 行"
    else:
        location = "全文"
    locator = f"contract/{citation.chunk_id}"
    # 合法重复回查复用同一证据号，避免重复证据（A04 复审）
    existing_id = ctx.citation_evidence.get(args.ref)
    item = ctx.evidence_store.get(existing_id) if existing_id else None
    if item is None:
        # 范围说明放在摘录之前：答案被截断时优先保留读取范围（A04 复审）
        item = ctx.new_evidence(
            EvidenceKind.CONTRACT,
            locator,
            f"合同{location}（相关片段；{document.scope_note()}）：{citation.text}",
        )
        ctx.citation_evidence[args.ref] = item.id
    facts = {
        "citation_id": citation.citation_id,
        "evidence": item.id,
        "kind": "contract",
        "locator": locator,
        "page": citation.page,
        "line_range": list(citation.line_range) if citation.line_range else None,
        "start": citation.start,
        "end": citation.end,
        "verified": True,
        "truncated": citation.truncated,
        "read_scope": document.scope_note(),
    }
    if ctx.protocol_version == V4:
        report = ctx.source.load(ctx.scope).report
        identifiers = [report.get(key) for key in ("company", "report_id", "case_id", "contract_no",
                                                    "invoice_no", "request_no")]
        facts["clause_excerpt"] = redact(citation.text, identifiers, generic_roles=ctx.generic_roles_v2)
    return _payload(
        ToolName.FETCH_CLAUSE,
        ObservationStatus.OK,
        facts=[facts],
        evidence=[item],
        message="摘录已按底本逐字校验；仅作原文引用，不构成履约结论",
    )


def _quota(report: dict[str, Any]) -> dict[str, Any]:
    ledger = report.get("ledger") or {}
    return {
        key: ledger.get(key)
        for key in ("available", "version", "remaining", "projected", "requested", "total", "paid", "in_flight")
    }


# ---------------------------------------------------------------- 注册表


_DESCRIPTIONS = {
    ToolName.INSPECT_REPORT: (
        "读原审核报告的结论摘要：能否付款、异常码与字段、缺失的检查、账本是否可用。"
        "调查开始时先调用它。它不返回报告全文，也不返回合同原文。"
    ),
    ToolName.READ_FIELD: (
        "读某份单据的归档确认值（合同/订单/收货/发票/付款申请），用于核对金额、日期、主体。"
        "返回 page=null 表示没有原文页码；changed=true 表示人工修改过。两者含义不同，"
        "changed=true 不得当作原文引用。"
    ),
    ToolName.LOOKUP_LEDGER: (
        "按本申请、本发票或本合同的编号查询固定版本企业账本，返回历史付款的别名（p1…）、"
        "状态（paid/in_flight）与额度摘要。发票只在审核窗口内算命中，窗口外记录单独标记。"
        "返回空表示已查无记录；返回 unavailable 表示账本未接入或缺少检索键，二者不能混为一谈。"
        "查到别名后才能调用 trace_payment。"
    ),
    ToolName.TRACE_PAYMENT: (
        "用 lookup_ledger 返回的别名查一笔历史付款的状态、日期与来源版本。"
        "不得传入申请号或任何不在本次调查中的别名。"
    ),
    ToolName.SEARCH_CONTRACT: (
        "在用户重新上传的同一份合同里检索候选片段（按付款/税率/交付/验收类型）。"
        "只返回短片段与位置，不是最终引文；未命中会说已读范围内未找到并列出未读取页。"
        "需要引用时再用 fetch_clause 回查原文。合同原件未验证时不可用。"
    ),
    ToolName.FETCH_CLAUSE: (
        "用 search_contract 返回的 chunk_ref 回查合同原文，返回逐字核验的摘录、页码/行号与引用 ID。"
        "只有这里返回的内容才可作为合同引用；不得用检索预览代替原文。"
    ),
}

_DESCRIPTIONS_V3: dict[ToolName, str] = {
    ToolName.INSPECT_REPORT: (
        "先调用 inspect_report 读取原审核报告摘要：原判定、异常码与字段、缺失的检查、账本是否可用、"
        "账本额度摘要，以及可直接引用的证据号。它不返回报告全文。已在这里给出的摘要不要再用 read_field "
        "重复读取；仅当需要核对摘要没有提供的某个公开归档字段时才调用 read_field。"
    ),
    ToolName.READ_FIELD: (
        "读取某份单据的归档确认值，用于核对金额、日期、主体。只提供公开字段；各单据可用字段："
        + "；".join(
            f"{doc}: {', '.join(sorted(fields))}" for doc, fields in FIELD_VIEW.items()
        )
        + "。field 不在公开字段列表内会返回 denied；在白名单但归档没有数据会返回 unavailable，"
          "两者都带 error_code、allowed_fields、hint，不要重复调用同一失败参数。"
          "返回 page=null 表示没有原文页码；changed=true 表示人工修改过，两者含义不同，changed=true 不得当作原文引用。"
    ),
    ToolName.LOOKUP_LEDGER: (
        "按固定版本企业账本查询历史付款，只返回别名（p 系列）与额度摘要。by 必须按调查目的选择："
        "by='invoice' 按本报告发票号查历史同票记录（包括其他申请），用于判断跨申请重复付款风险；"
        "发票只在审核窗口内算命中，窗口外记录单独标记。by='request' 只查本申请自身（同合同）的付款/在途记录，"
        "不能发现其他申请的同票记录。by='contract' 按合同号查该合同项下记录与额度。"
        "返回空表示已查无匹配；unavailable 表示账本未接入或缺检索键，二者不同。"
        "查到 aliases 后，可直接把 aliases 中实际返回的别名作为 trace_payment 的 ref 继续追踪。"
    ),
    ToolName.TRACE_PAYMENT: (
        "用 lookup_ledger 实际返回的 aliases 里的一项作为 ref，直接查这笔历史付款的状态、日期与来源版本；"
        "不要等下一次工具返回，也不要传真实申请号或任何不在本次调查中的别名。"
        "返回 status=ok 的 facts 带 payment 证据号，可用于 payment_status 主张。"
    ),
    ToolName.SEARCH_CONTRACT: (
        "在用户重新上传并验证为同一份的合同里检索候选片段。query 用公开问题中的核心词和原文常用措辞"
        "（多个词用空格分隔可提高召回），kind 选择 payment/invoice/delivery/acceptance。"
        "只返回候选位置与 read_scope、unread_pages、empty_pages、partial、coverage_state，不是最终引文。"
        "coverage_state=incomplete_no_hit（gap=unreadable）仅说明已读范围未命中，存在未读页/空页/截断，"
        "不能断言全文没有；coverage_state=complete_no_hit（gap=not_found）才是完整覆盖下无命中；"
        "coverage_state=incomplete_hit 表示有命中但仍有未覆盖范围。已命中后需 fetch_clause 回查原文才能引用，"
        "不得用检索预览冒充原文，也不要对同一缺口反复换词空转。合同原件缺失或未验证时 gap=contract_source。"
    ),
    ToolName.FETCH_CLAUSE: (
        "用 search_contract 实际返回的候选 ref 回查合同原文；只接受同一当前合同、本片段签发且未过期的候选，"
        "返回逐字核验的摘录、页码/行号、读取范围与 contract 证据号。"
        "只有这里返回的 evidence 才可作为 contract_quote 引用；不得用检索预览代替原文。"
    ),
}


def build_registry(ctx: ToolContext) -> Registry:
    registry = Registry()
    descriptions = (_DESCRIPTIONS_V3 if ctx.protocol_version in (NATIVE_PROMPT_VERSION_V3, V4)
                    else _DESCRIPTIONS)
    registry.add_tool(
        ToolSpec(
            name=ToolName.INSPECT_REPORT.value,
            title="读取原审核报告摘要",
            description=descriptions[ToolName.INSPECT_REPORT],
            input_schema={"type": "object", "properties": {}, "required": [], "additionalProperties": False},
            handler=lambda: inspect_report(ctx),
        )
    )
    registry.add_tool(
        ToolSpec(
            name=ToolName.READ_FIELD.value,
            title="读取归档确认字段",
            description=descriptions[ToolName.READ_FIELD],
            input_schema={
                "type": "object",
                "properties": {
                    "doc": {"type": "string", "enum": [kind.value for kind in DocKind], "description": "单据类型"},
                    "field": {"type": "string", "description": "该单据的公开字段名"},
                },
                "required": ["doc", "field"],
                "additionalProperties": False,
            },
            handler=lambda doc, field: read_field(ctx, doc, field),
        )
    )
    registry.add_tool(
        ToolSpec(
            name=ToolName.LOOKUP_LEDGER.value,
            title="查询固定版本账本",
            description=descriptions[ToolName.LOOKUP_LEDGER],
            input_schema={
                "type": "object",
                "properties": {
                    "by": {
                        "type": "string",
                        "enum": ["request", "invoice", "contract"],
                        "description": "按本申请的申请号、发票号还是合同号关联",
                    }
                },
                "required": ["by"],
                "additionalProperties": False,
            },
            handler=lambda by: lookup_ledger(ctx, by),
        )
    )
    registry.add_tool(
        ToolSpec(
            name=ToolName.TRACE_PAYMENT.value,
            title="按别名追踪历史付款",
            description=descriptions[ToolName.TRACE_PAYMENT],
            input_schema={
                "type": "object",
                "properties": {
                    "ref": {
                        "type": "string",
                        "pattern": "^p[1-9][0-9]{0,3}$",
                        "description": "lookup_ledger 返回的别名，例如 p1",
                    }
                },
                "required": ["ref"],
                "additionalProperties": False,
            },
            handler=lambda ref: trace_payment(ctx, ref),
        )
    )
    registry.add_tool(
        ToolSpec(
            name=ToolName.SEARCH_CONTRACT.value,
            title="检索合同候选片段",
            description=descriptions[ToolName.SEARCH_CONTRACT],
            input_schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "minLength": 1, "maxLength": 120, "description": "检索词"},
                    "kind": {
                        "type": "string",
                        "enum": ["payment", "invoice", "delivery", "acceptance"],
                        "description": "要核实的合同要素类型",
                    },
                },
                "required": ["query", "kind"],
                "additionalProperties": False,
            },
            handler=lambda query, kind: search_contract(ctx, query, kind),
        )
    )
    registry.add_tool(
        ToolSpec(
            name=ToolName.FETCH_CLAUSE.value,
            title="回查合同原文片段",
            description=descriptions[ToolName.FETCH_CLAUSE],
            input_schema={
                "type": "object",
                "properties": {
                    "ref": {
                        "type": "string",
                        "pattern": "^c[1-9][0-9]{0,3}$",
                        "description": "search_contract 返回的候选编号，例如 c2",
                    }
                },
                "required": ["ref"],
                "additionalProperties": False,
            },
            handler=lambda ref: fetch_clause(ctx, ref),
        )
    )
    return registry


def describe_tools() -> dict[str, str]:
    return {name.value: text for name, text in _DESCRIPTIONS.items()}


__all__ = [
    "ALLOWED_TOOLS",
    "FixtureSource",
    "InspectArgs",
    "LookupArgs",
    "ReadFieldArgs",
    "ReportBundle",
    "ReportSource",
    "ToolContext",
    "TraceArgs",
    "WorkspaceSource",
    "build_registry",
    "contract_quota",
    "describe_tools",
    "inspect_report",
    "lookup_keys",
    "lookup_ledger",
    "normalize_workspace_report",
    "read_field",
    "trace_payment",
]
