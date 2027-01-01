"""上传接入的 API 层：逐单抽取 → 逐单确认 → 五单组装 → 审核。

和 `api.py` 分开的原因：这条链路依赖 OCR 供应商与内存会话，
不该混进"只读审核台"的纯函数层。
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
from dataclasses import replace
from datetime import date
from typing import Any

from ..agent.report import coverage_section
from ..contracts import History
from ..contracts.budgets import BudgetContext
from ..match.budget import review_budget
from ..match.coverage import unexecuted
from ..match.engine import default_config
from ..match.obligations import review_obligations
from ..ingest import sample
from ..ingest.compose import (
    ComposeError, ReferenceConflict, audit_composed, compose_document_set, compose_from_documents, validate_document,
)
from ..ingest.draft import build_draft
from ..ingest.extract import ExtractionService
from ..ingest.loader import IngestError, load
from ..ingest.providers import provider_from_env
from ..ingest.session import STORE, DraftSession, SessionNotFound, field_changed
from ..ingest.values import _parse_amount, _parse_date, parse_rate
from ..ingest.types import DocType, Extraction, FieldCandidate
from ..ingest.verify import downgraded_fields
from . import budgets as enterprise_budgets, obligations as contract_obligations, payees
from .http_models import BudgetBundleRef, PayeeDocuments
from .workspace import Workspace, WorkspaceError


def _provider():
    return provider_from_env()


def _decode(content_b64: str) -> bytes:
    try:
        return base64.b64decode(content_b64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise IngestError("文件内容不是合法的 base64") from exc


def _session_values(session) -> dict[str, str]:  # noqa: ANN001
    if session.confirmed is not None:
        return dict(session.confirmed)
    return {name: (c.value or "") for name, c in session.extraction.fields.items()}


def _normalized(name: str, value: str) -> str:
    if not value.strip():
        return ""
    if name in ("amount", "total_amount", "requested_amount"):
        return f"{_parse_amount(value, name).amount:.2f}"
    if name == "tax_rate":
        return str(parse_rate(value))
    if name in ("signed_on", "issued_on", "submitted_on", "received_on", "created_on", "effective_from", "effective_to"):
        return _parse_date(value, name).isoformat()
    return value.strip()


def _source(session: DraftSession) -> dict[str, Any]:
    fields = {}
    for name, value in (session.confirmed or {}).items():
        candidate = session.extraction.get(name)
        original = candidate.value if candidate else None
        page = candidate.page if candidate and original else None
        fields[name] = {
            "original": original, "original_page": page, "confirmed": value,
            "normalized": _normalized(name, value),
            "page": page if not field_changed(name, original or "", value) else None,
        }
    return {**({"batch": session.intake["metadata"]} if session.intake else {}),
            "provider": session.extraction.provider, "read_warning": session.extraction.read_warning,
            "filename": session.filename, "sha256": session.source_hash, "revision": session.revision,
            "fields": fields, "changes": list(session.changes)}


def extract_document(filename: str, content_b64: str, doc_type: str, *, store=None, manual=False) -> dict[str, Any]:
    store = STORE if store is None else store
    try:
        kind = DocType(doc_type)
    except ValueError as exc:
        raise IngestError(f"不支持的单据类型：{doc_type}") from exc

    content = _decode(content_b64)
    document = load(content, filename)
    preview = "\n".join(p.text for p in document.texts)[:1500] if document.texts else ""

    provider = None if manual else _provider()
    if provider is None:
        extraction = Extraction(kind, {}, "manual", page_count=document.page_count,
                                notes=("已选择手工录入。" if manual else "未配置识别模型，请对照原件手工填写并确认。",))
    elif isinstance(store, Workspace):
        extraction = store.recognize(provider, document, kind)
    else:
        extraction = ExtractionService(provider=provider).extract(content, filename, kind, document=document)
    if document.total_pages and document.total_pages > document.page_count:
        warning = (f"PDF 共 {document.total_pages} 页，仅读取前 {document.page_count} 页。"
                   f"第 {document.page_count + 1} 页起未读取，请人工核对剩余内容。")
        extraction = replace(extraction, read_warning=warning)
    return _draft_response(filename, content, extraction, preview, store=store)


def sample_bundle(*, store=None) -> dict[str, Any]:
    store = STORE if store is None else store
    drafts = {}
    for kind, values in sample.DOCUMENTS.items():
        preview = json.dumps(values, ensure_ascii=False, indent=2)
        fields = {key: FieldCandidate(value, 1.0) for key, value in values.items()}
        extraction = Extraction(kind, fields, "sample", notes=("虚构样本，直接载入预设字段，未调用模型。",))
        drafts[kind.value] = _draft_response(f"demo-{kind.value}.json", preview.encode(), extraction, preview, store=store)
    return {"as_of": sample.AS_OF, "documents": drafts}


def _draft_response(filename: str, content: bytes, extraction: Extraction, preview: str, *, store=None) -> dict[str, Any]:
    store = STORE if store is None else store
    kind = extraction.doc_type
    session = store.create(
        doc_type=kind,
        filename=filename,
        source_hash=hashlib.sha256(content).hexdigest(),
        extraction=extraction,
        source_preview=preview,
    )

    return draft_view(session)


def draft_view(session: DraftSession) -> dict[str, Any]:
    extraction = session.extraction
    filename, kind, preview = session.filename, session.doc_type, session.source_preview
    draft = build_draft(extraction)
    return {
        **({"pages": session.intake["metadata"]["pages"], "revision": session.revision,
            "payment_terms": (session.confirmed or {}).get("payment_terms", ""),
            "confirmed": session.confirmed is not None} if session.intake else {}),
        "session_id": session.sid,
        "source_hash": session.source_hash,
        "doc_type": kind.value,
        "filename": filename,
        "provider": extraction.provider,
        "notes": list(extraction.notes),
        "read_warning": extraction.read_warning,
        "downgraded": list(downgraded_fields(extraction)),
        "source_preview": preview,
        "draft": {
            "fields": [
                {
                    "name": f.name,
                    "label": f.label,
                    "value": (session.confirmed or {}).get(f.name, f.value),
                    "confidence": round(f.confidence, 3),
                    "tier": f.tier,
                    "page": None if session.confirmed and field_changed(
                        f.name, f.value or "", session.confirmed.get(f.name, "")) else f.page,
                }
                for f in draft.fields
            ],
            "issues": list(draft.issues),
            "ready": draft.ready,
            "needs_confirmation": draft.needs_confirmation,
        },
    }


def confirm_document(session_id: str, values: dict[str, str], *, store=None, revision=None) -> dict[str, Any]:
    store = STORE if store is None else store
    try:
        session = store.get(session_id)
    except SessionNotFound as exc:
        raise IngestError("会话不存在或已过期，请重新上传") from exc

    if revision is not None and revision != session.revision:
        raise IngestError("单据已更新，请重新核对")
    if any(k.startswith(("payee", "account_", "bank_account")) for k in values or {}):
        raise IngestError("请在企业审核的收款账户核对区录入，勿将账号写入单据草稿")
    merged = _session_values(session)
    merged.update({k: str(v) for k, v in (values or {}).items()})

    validate_document(session.doc_type, merged)
    try:
        session = store.confirm(session_id, merged, revision=session.revision)
    except (ValueError, SessionNotFound) as exc:
        raise IngestError("会话已过期或发生变化，请重新确认") from exc

    summary: dict[str, Any] = {
        "ok": True,
        "revision": session.revision,
        "session_id": session_id,
        "doc_type": session.doc_type.value,
        "fields": len([v for v in merged.values() if v]),
    }
    if session.doc_type is DocType.CONTRACT:
        summary.update(
            {
                "contract_no": merged.get("contract_no"),
                "supplier": merged.get("supplier_name"),
                "buyer": merged.get("buyer_name"),
                "amount": merged.get("total_amount"),
            }
        )
    return summary


def audit_bundle(
    sessions: dict[str, str], *, store=None, history: History | None = None, as_of: date | None = None,
    scenario: str = "missing", payee_documents: PayeeDocuments | None = None,
    budget_ref: BudgetBundleRef | None = None,
) -> dict[str, Any]:
    """账本只由服务端传入。未接入时保留单据检查，转人工复核。"""
    store = STORE if store is None else store
    docs: dict[DocType, dict[str, str]] = {}
    sources: dict[str, dict[str, Any]] = {}
    for type_name, session_id in (sessions or {}).items():
        try:
            kind = DocType(type_name)
        except ValueError as exc:
            raise IngestError(f"未知单据类型：{type_name}") from exc
        try:
            session = store.get(str(session_id))
        except SessionNotFound as exc:
            raise IngestError(f"{type_name} 的会话已过期，请重新上传") from exc
        if session.doc_type is not kind:
            raise IngestError(f"{type_name} 的会话类型不匹配")
        if session.confirmed is None:
            raise IngestError(f"{type_name} 还没确认字段")
        docs[kind] = session.confirmed
        sources[kind.value] = _source(session)

    missing = [t.value for t in DocType if t not in docs]
    if missing:
        raise IngestError(f"还缺少单据：{', '.join(missing)}")

    groups = {(b["source_digest"], b["batch_key"], b["group_id"]) if (b := src.get("batch")) else None
              for src in sources.values()}
    if len(groups) != 1:
        raise IngestError("批次单据必须来自同一已核实的采购分组")
    sample_count = sum(src["provider"] == "sample" for src in sources.values())
    if 0 < sample_count < len(sources):
        raise IngestError("模拟单据不能和上传单据混用，请重新开始")
    enterprise = isinstance(store, Workspace) and bool(store.company) and not sample_count
    if payee_documents is not None and not enterprise:
        raise WorkspaceError("仅企业上传五单可核对备案账户", 403)
    if budget_ref is not None and not enterprise:
        raise WorkspaceError("仅企业上传五单可指定预算归属", 403)
    case_id = "UP-" + sessions[DocType.CONTRACT.value][:6]
    review_day = as_of or date.today()
    from . import ledger as books
    snapshot = None
    if history is None and isinstance(store, Workspace):
        snapshot = books.snapshot(store, bool(sample_count), scenario, review_day)
        rev, cutoff, raw = snapshot
        history = raw if cutoff == review_day.isoformat() else History(available=False)
    try:
        ds, ledger, notes = compose_from_documents(
            docs, case_id=case_id, history=history, as_of=review_day,
            source_hashes={k: sources[k.value]["sha256"] for k in docs},
        )
    except ComposeError as exc:
        conflict = isinstance(exc, ReferenceConflict)
        finding = {
            "code": "data_invalid", "severity": "block", "disposition": "manual",
            "field": exc.path if conflict else "document_set", "message": str(exc),
            "expected": exc.expected if conflict else None, "actual": exc.actual if conflict else None,
            "clause_no": None,
        }
        checks = unexecuted()
        result = {
            "coverage": [c.row() for c in checks],
            "case_id": case_id, "as_of": review_day.isoformat(), "can_pay": False, "disposition": "manual",
            "expected": [], "actual": ["data_invalid"], "findings": [finding], "evidence": [],
            "warnings": ["单据组装未完成，尚未执行付款规则。"], "engine_findings": 0,
            "steps": ["compose"], "report": f"不可付款，请人工复核。{exc}\n\n{coverage_section(checks)}",
        }
    else:
        book = payees.read(store, ds.contract.supplier.name) if enterprise else None
        ob_book = contract_obligations.read_if_present(store, ds.contract.contract_no) if enterprise else None
        budget_book = enterprise_budgets.read_if_present(store) if enterprise else None
        budget_ctx = (
            BudgetContext(
                department=((budget_ref.department if budget_ref else None)
                            or ds.payment_request.cost_center or ds.purchase_order.cost_center or None),
                project=budget_ref.project if budget_ref else None,
                budget_ids=tuple(budget_ref.budget_ids) if budget_ref else (),
            )
            if budget_book is not None
            else None
        )
        if payee_documents is not None:
            # 账户仅存于本次审核的冻结单据，不进入草稿、字段来源或修订轨迹。
            data = ds.model_dump()
            for kind in ("contract", "payment_request"):
                data[kind]["payee_account"] = getattr(payee_documents, kind)
            ds = type(ds).model_validate(data)
        enforce = book is not None and (book.version > 0 or payee_documents is not None)
        result = audit_composed(
            ds, ledger, payees=book if enforce else None, obligations=ob_book,
            budgets=budget_book, budget_context=budget_ctx,
        )
        if enforce:
            row = next(c for c in result["coverage"] if c["code"] == "payee_mismatch")
            active = book.effective(review_day)
            result["payee_review"] = {"version": book.version, "as_of": review_day.isoformat(),
                                      "effective_version": active.version if active else None,
                                      "reviewer": active.reviewer if active else None,
                                      "reference": active.reference if active else None,
                                      "status": row["status"], "reason": row["reason"]}
        else:
            notes = (*notes, "未核对收款账户，请另行核实。")
        effective_total_override = None
        if ob_book is not None:
            try:
                contract_ledger = ledger.for_contract(ds.contract.contract_no, ds.contract.total_amount.currency, ds.as_of)
            except ValueError:
                contract_ledger = None
            ob_review = review_obligations(ds, ledger, contract_ledger, ob_book, default_config())
            result["obligation_review"] = ob_review.to_dict()
            if ob_review.warnings:
                notes = (*notes, *ob_review.warnings)
            if ob_review.applies and ob_review.schedule is not None and not ob_review.schedule.conflicts:
                effective_total_override = ob_review.effective_total.amount
        if budget_book is not None:
            b_review = review_budget(ds, budget_book, budget_ctx)
            result["budget_review"] = b_review.to_dict()
            if b_review.admission.warnings:
                notes = (*notes, *b_review.admission.warnings)
        result["warnings"] = list(notes)
        if snapshot is not None:
            result["ledger"] = books.summary(
                ds, ledger, rev, cutoff, bool(sample_count), effective_total=effective_total_override
            )
            if cutoff and not ledger.available:
                result["warnings"].append(f"账本截止日 {cutoff} 与审核日不一致，本次未使用该账本。")
            if ledger.available:
                label = "模拟账本" if sample_count else f"企业账本 v{rev}"
                result["report"] = f"{label} · 截止 {cutoff} · 共 {len(ledger.records)} 笔\n" + result["report"]
    result["mode"] = "sample" if sample_count else "uploaded"
    notices = [f"{s['filename']} · {s['read_warning']}" for s in sources.values() if s["read_warning"]]
    if sample_count:
        notices.insert(0, "虚构五单演示，未调用识别模型。")
    if notices:
        result["warnings"] = notices + result["warnings"]
        result["report"] = "\n".join(notices) + "\n\n" + result["report"]
    result["sources"] = sources
    return result


def audit_uploaded(session_id: str, *, store=None) -> dict[str, Any]:
    """兼容旧流程：只有合同，其余四单按合同自动生成（演示用）。"""
    store = STORE if store is None else store
    try:
        session = store.get(session_id)
    except SessionNotFound as exc:
        raise IngestError("会话不存在或已过期，请重新上传") from exc
    if session.intake:
        raise IngestError("批次材料须在五单审核中使用")
    if session.confirmed is None:
        raise IngestError("还没有确认字段，不能审核")

    ds, history, notes = compose_document_set(session.confirmed, case_id=f"UP-{session.sid[:6]}")
    result = audit_composed(ds, history)
    result["mode"] = "demo"
    result["report"] = "仅供演示，已模拟其余四单。\n" + result["report"]
    result["warnings"] = list(notes)
    if session.extraction.read_warning:
        result["warnings"].insert(0, session.extraction.read_warning)
        result["report"] = session.extraction.read_warning + "\n" + result["report"]
    return result


def get_session(session_id: str, *, store=None) -> dict[str, Any]:
    store = STORE if store is None else store
    try:
        session = store.get(session_id)
    except SessionNotFound as exc:
        raise IngestError("会话不存在或已过期") from exc
    return {
        "session_id": session.sid,
        "doc_type": session.doc_type.value,
        "filename": session.filename,
        "confirmed": session.confirmed is not None,
        "confirmed_count": len(session.confirmed or {}),
    }


__all__ = [
    "ComposeError",
    "audit_bundle",
    "audit_uploaded",
    "confirm_document",
    "extract_document",
    "get_session",
    "sample_bundle",
]
