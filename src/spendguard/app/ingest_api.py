"""上传接入的 API 层：逐单抽取 → 逐单确认 → 五单组装 → 审核。

和 `api.py` 分开的原因：这条链路依赖 OCR 供应商与内存会话，
不该混进"只读审核台"的纯函数层。
"""

from __future__ import annotations

import base64
import binascii
from typing import Any

from ..ingest.compose import ComposeError, audit_composed, compose_document_set, compose_from_documents, validate_document
from ..ingest.draft import build_draft
from ..ingest.extract import ExtractionService
from ..ingest.loader import IngestError, load
from ..ingest.providers import provider_from_env
from ..ingest.session import STORE, SessionNotFound
from ..ingest.types import DocType
from ..ingest.verify import downgraded_fields


def _provider():
    provider = provider_from_env()
    if provider is None:
        raise IngestError("服务器未配置 OCR 供应商（需要设置 ZHIPU_API_KEY 或 GLM_API_KEY）")
    return provider


def _decode(content_b64: str) -> bytes:
    try:
        return base64.b64decode(content_b64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise IngestError("文件内容不是合法的 base64") from exc


def _session_values(session) -> dict[str, str]:  # noqa: ANN001
    return {name: (c.value or "") for name, c in session.extraction.fields.items()}


def extract_document(filename: str, content_b64: str, doc_type: str) -> dict[str, Any]:
    try:
        kind = DocType(doc_type)
    except ValueError as exc:
        raise IngestError(f"不支持的单据类型：{doc_type}") from exc

    content = _decode(content_b64)
    extraction = ExtractionService(provider=_provider()).extract(content, filename, kind)
    document = load(content, filename)
    preview = "\n".join(p.text for p in document.texts)[:1500] if document.texts else ""

    draft = build_draft(extraction)
    session = STORE.create(
        doc_type=kind,
        filename=filename,
        source_hash="",
        extraction=extraction,
        source_preview=preview,
    )

    return {
        "session_id": session.sid,
        "doc_type": kind.value,
        "filename": filename,
        "provider": extraction.provider,
        "notes": list(extraction.notes),
        "downgraded": list(downgraded_fields(extraction)),
        "source_preview": preview,
        "draft": {
            "fields": [
                {
                    "name": f.name,
                    "label": f.label,
                    "value": f.value,
                    "confidence": round(f.confidence, 3),
                    "tier": f.tier,
                    "page": f.page,
                }
                for f in draft.fields
            ],
            "issues": list(draft.issues),
            "ready": draft.ready,
            "needs_confirmation": draft.needs_confirmation,
        },
    }


def confirm_document(session_id: str, values: dict[str, str]) -> dict[str, Any]:
    try:
        session = STORE.get(session_id)
    except SessionNotFound as exc:
        raise IngestError("会话不存在或已过期，请重新上传") from exc

    merged = _session_values(session)
    merged.update({k: str(v) for k, v in (values or {}).items()})

    validate_document(session.doc_type, merged)
    STORE.confirm(session_id, merged)

    summary: dict[str, Any] = {
        "ok": True,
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


def audit_bundle(sessions: dict[str, str]) -> dict[str, Any]:
    """五单齐了才审核。缺哪单就在错误里说清楚。"""
    docs: dict[DocType, dict[str, str]] = {}
    for type_name, session_id in (sessions or {}).items():
        try:
            kind = DocType(type_name)
        except ValueError as exc:
            raise IngestError(f"未知单据类型：{type_name}") from exc
        try:
            session = STORE.get(str(session_id))
        except SessionNotFound as exc:
            raise IngestError(f"{type_name} 的会话已过期，请重新上传") from exc
        if session.doc_type is not kind:
            raise IngestError(f"{type_name} 的会话类型不匹配")
        if session.confirmed is None:
            raise IngestError(f"{type_name} 还没确认字段")
        docs[kind] = session.confirmed

    missing = [t.value for t in DocType if t not in docs]
    if missing:
        raise IngestError(f"还缺少单据：{', '.join(missing)}")

    ds, history, notes = compose_from_documents(docs, case_id="UP-" + next(iter(sessions.values()))[:6])
    result = audit_composed(ds, history)
    result["warnings"] = list(notes)
    return result


def audit_uploaded(session_id: str) -> dict[str, Any]:
    """兼容旧流程：只有合同，其余四单按合同自动生成（演示用）。"""
    try:
        session = STORE.get(session_id)
    except SessionNotFound as exc:
        raise IngestError("会话不存在或已过期，请重新上传") from exc
    if session.confirmed is None:
        raise IngestError("还没有确认字段，不能审核")

    ds, history, notes = compose_document_set(session.confirmed, case_id=f"UP-{session.sid[:6]}")
    result = audit_composed(ds, history)
    result["warnings"] = list(notes)
    return result


def get_session(session_id: str) -> dict[str, Any]:
    try:
        session = STORE.get(session_id)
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
]
