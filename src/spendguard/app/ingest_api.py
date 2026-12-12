"""上传接入的 API 层：抽取 → 确认 → 审核。

和 `api.py` 分开的原因：这条链路依赖 OCR 供应商与内存会话，
不该混进"只读审核台"的纯函数层。
"""

from __future__ import annotations

import base64
import binascii
from typing import Any

from ..ingest.compose import ComposeError, audit_composed, compose_document_set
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
        source_hash="",  # 由缓存键覆盖，这里不重复存明文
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

    merged = {name: (c.value or "") for name, c in session.extraction.fields.items()}
    merged.update({k: str(v) for k, v in (values or {}).items()})

    ds, history, notes = compose_document_set(merged, case_id=f"UP-{session.sid[:6]}")
    STORE.confirm(session_id, merged)
    STORE.attach(session_id, {"ds": ds, "history": history, "notes": notes})

    return {
        "ok": True,
        "case_id": ds.case_id,
        "contract_no": ds.contract.contract_no,
        "supplier": ds.contract.supplier.name,
        "buyer": ds.contract.buyer.name,
        "amount": str(ds.contract.total_amount.amount),
        "warnings": list(notes),
    }


def audit_uploaded(session_id: str) -> dict[str, Any]:
    try:
        session = STORE.get(session_id)
    except SessionNotFound as exc:
        raise IngestError("会话不存在或已过期，请重新上传") from exc

    if not session.built or "ds" not in session.built:
        raise IngestError("还没有确认字段，不能审核")

    result = audit_composed(session.built["ds"], session.built["history"])
    result["warnings"] = list(session.built.get("notes") or ())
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
        "built": session.built is not None,
    }


__all__ = ["audit_uploaded", "confirm_document", "extract_document", "get_session", "ComposeError"]
