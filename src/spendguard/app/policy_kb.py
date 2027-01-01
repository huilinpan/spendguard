"""企业制度库与条款检索持久化服务（SG-37 · P2）。"""
from __future__ import annotations

from datetime import date
from typing import Any

from ..contracts.policy_kb import PolicyDocument, PolicyLibraryBook
from ..match.policy_kb import extract_policy_clauses, search_policy_library
from .workspace import WorkspaceError

DDL = (
    """CREATE TABLE IF NOT EXISTS sg_policy_docs (
        owner TEXT NOT NULL REFERENCES sg_accounts(id),
        version INTEGER NOT NULL,
        body TEXT NOT NULL,
        PRIMARY KEY(owner, version))""",
)


def _company(space) -> None:
    if not space.company:
        raise WorkspaceError("企业制度库仅限已登录企业使用", 403)


def _lock(q, space) -> None:
    if space.db.url:
        q("SELECT id FROM sg_accounts WHERE id=? FOR UPDATE", (space.owner,)).fetchone()


def _load_book(q, owner: str) -> PolicyLibraryBook:
    rows = q(
        "SELECT version,body FROM sg_policy_docs WHERE owner=? ORDER BY version",
        (owner,),
    ).fetchall()
    docs = tuple(PolicyDocument.model_validate_json(b) for _, b in rows)
    ver = rows[-1][0] if rows else 0
    return PolicyLibraryBook(version=ver, documents=docs)


def list_policy_docs(space) -> dict[str, Any]:
    _company(space)
    with space.db.transaction() as q:
        book = _load_book(q, space.owner)
    role = space.role or "solo"
    visible = [
        d.model_dump(mode="json")
        for d in book.documents
        if role == "solo" or role in d.allowed_roles
    ]
    restricted = len(book.documents) - len(visible)
    return {
        "company": space.company,
        "version": book.version,
        "role": role,
        "documents": visible,
        "restricted_count": restricted,
    }


def publish_policy_doc(space, body) -> dict[str, Any]:
    """登记或发布企业制度文档新版本（不可变追加，要求真实 [[PAGE N]] 页码）。"""
    _company(space)
    try:
        clauses = extract_policy_clauses(
            doc_id=body.doc_id,
            title=body.title,
            doc_version=body.doc_version,
            source_text=body.source_text,
            effective_from=body.effective_from,
            effective_to=body.effective_to,
            allowed_roles=tuple(body.allowed_roles),
        )
    except ValueError as exc:
        raise WorkspaceError(str(exc), 400) from exc

    if body.effective_to and body.effective_to < body.effective_from:
        raise WorkspaceError("制度失效日期早于生效日期")
    doc = PolicyDocument(
        doc_id=body.doc_id,
        title=body.title,
        doc_version=body.doc_version,
        source_file=body.source_file,
        effective_from=body.effective_from,
        effective_to=body.effective_to,
        supersedes_version=body.supersedes_version,
        allowed_roles=tuple(body.allowed_roles),
        status=body.status,
        clauses=clauses,
        operator=body.operator,
        reference=body.reference,
        note=body.note,
        idempotency_key=body.idempotency_key,
    )

    with space.db.transaction() as q:
        _lock(q, space)
        book = _load_book(q, space.owner)
        if body.idempotency_key:
            prev = book.by_idem().get(body.idempotency_key)
            if prev is not None:
                generated_ids = {"entry_id": True, "clauses": {"__all__": {"clause_id"}}}
                if prev.model_dump(exclude=generated_ids) == doc.model_dump(exclude=generated_ids):
                    return {"company": space.company, "version": book.version, "duplicate": True, "document": prev.model_dump(mode="json")}
                raise WorkspaceError("幂等键已绑定其他制度文档版本", 409)
        if body.version != book.version:
            raise WorkspaceError(f"制度库版本已更新为 v{book.version}，请刷新后重试", 409)
        if (doc.doc_id, doc.doc_version) in book.by_doc_and_version():
            raise WorkspaceError(f"制度 {doc.doc_id} 的版本 {doc.doc_version} 已存在，历史版本不可覆盖", 409)
        if doc.reference in book.used_references():
            raise WorkspaceError("制度发布凭据号已使用，请使用唯一凭据号", 409)
        if doc.supersedes_version and (doc.doc_id, doc.supersedes_version) not in book.by_doc_and_version():
            raise WorkspaceError(f"声明承接的旧版本 {doc.supersedes_version} 不存在", 400)

        if doc.supersedes_version:
            prior = book.by_doc_and_version()[(doc.doc_id, doc.supersedes_version)]
            if prior.effective_from > doc.effective_from:
                raise WorkspaceError("承接版本不得早于旧版生效日", 400)

        next_ver = book.version + 1
        added = q(
            "INSERT INTO sg_policy_docs(owner,version,body) VALUES (?,?,?) ON CONFLICT(owner,version) DO NOTHING",
            (space.owner, next_ver, doc.model_dump_json()),
        )
        if not added.rowcount:
            raise WorkspaceError("制度库并发写入冲突，请刷新后重试", 409)
    return {"company": space.company, "version": next_ver, "duplicate": False, "document": doc.model_dump(mode="json")}


def search_policies(space, *, query: str, as_of: date | None = None, include_historical: bool = False) -> dict[str, Any]:
    """按当前企业、登录岗位、生效日与版本检索制度条款。"""
    _company(space)
    day = as_of or date.today()
    role = space.role or "solo"
    with space.db.transaction() as q:
        book = _load_book(q, space.owner)
    try:
        result = search_policy_library(
            book,
            company=space.company,
            role=role,
            as_of=day,
            query=query,
            include_historical=include_historical,
        )
    except ValueError as exc:
        raise WorkspaceError(str(exc), 400) from exc
    return result.model_dump(mode="json")


__all__ = ["DDL", "_load_book", "list_policy_docs", "publish_policy_doc", "search_policies"]
