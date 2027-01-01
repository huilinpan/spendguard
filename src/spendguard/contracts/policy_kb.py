"""企业制度库与条款检索契约（SG-37 · P2）。

硬约束：
1. 全部模型 frozen=True, extra="forbid"，不编造页码或条款引文（强校验原文 SHA-256）。
2. 按企业、岗位角色（allowed_roles）、生效日（as_of）与版本检索，禁止跨企业引用。
3. 显式检测旧版与新版冲突（显式覆盖与无承接重叠生效冲突）、无授权与缺依据。
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import hashlib
import secrets
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

STRICT = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

PolicyRole = Literal["admin", "operator", "approver", "cashier", "auditor", "solo"]
PolicyDocStatus = Literal["active", "superseded", "revoked"]
ConflictKind = Literal["version_override", "overlapping_active_conflict"]


def text_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class PolicyClause(BaseModel):
    model_config = STRICT

    clause_id: str = Field(default_factory=lambda: "PLC-" + secrets.token_hex(6), min_length=1, max_length=64)
    doc_id: str = Field(min_length=1, max_length=64)
    doc_title: str = Field(min_length=1, max_length=160)
    doc_version: str = Field(min_length=1, max_length=64)
    clause_no: str = Field(min_length=1, max_length=32)
    topic_key: str = Field(min_length=1, max_length=64)
    page: int = Field(ge=1, le=500, strict=True)
    quote: str = Field(min_length=1, max_length=2000)
    quote_sha256: str = Field(min_length=64, max_length=64)
    effective_from: date
    effective_to: date | None = None
    allowed_roles: tuple[PolicyRole, ...] = ("admin", "operator", "approver", "cashier", "auditor", "solo")

    @model_validator(mode="after")
    def _check_dates_and_hash(self) -> "PolicyClause":
        if self.effective_to is not None and self.effective_to < self.effective_from:
            raise ValueError("制度条款失效日不得早于生效日")
        if self.quote_sha256 != text_sha256(self.quote):
            raise ValueError("条款引文哈希与原文不符，禁止伪造引文")
        if not self.allowed_roles:
            raise ValueError("制度条款须至少指定一个允许查阅的岗位")
        return self


class PolicyDocument(BaseModel):
    model_config = STRICT

    entry_id: str = Field(default_factory=lambda: "PLD-" + secrets.token_hex(6), min_length=1, max_length=64)
    doc_id: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=160)
    doc_version: str = Field(min_length=1, max_length=64)
    source_file: str = Field(min_length=1, max_length=200)
    effective_from: date
    effective_to: date | None = None
    supersedes_version: str | None = Field(default=None, min_length=1, max_length=64)
    allowed_roles: tuple[PolicyRole, ...] = ("admin", "operator", "approver", "cashier", "auditor", "solo")
    status: PolicyDocStatus = "active"
    clauses: tuple[PolicyClause, ...] = Field(min_length=1)
    operator: str = Field(min_length=1, max_length=64)
    reference: str = Field(min_length=1, max_length=64)
    note: str = Field(default="", max_length=300)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)

    @model_validator(mode="after")
    def _check_dates(self) -> "PolicyDocument":
        if self.effective_to is not None and self.effective_to < self.effective_from:
            raise ValueError("制度文档失效日不得早于生效日")
        return self


class PolicyLibraryBook(BaseModel):
    model_config = STRICT

    version: int = Field(ge=0)
    documents: tuple[PolicyDocument, ...] = ()

    def used_references(self) -> set[str]:
        return {d.reference for d in self.documents}

    def by_idem(self) -> dict[str, PolicyDocument]:
        return {d.idempotency_key: d for d in self.documents if d.idempotency_key}

    def by_doc_and_version(self) -> dict[tuple[str, str], PolicyDocument]:
        return {(d.doc_id, d.doc_version): d for d in self.documents}


class PolicyConflictItem(BaseModel):
    model_config = STRICT

    doc_id: str
    topic_key: str
    clause_no: str
    old_version: str
    new_version: str
    old_page: int = Field(ge=1)
    new_page: int = Field(ge=1)
    old_quote: str
    new_quote: str
    kind: ConflictKind
    explanation: str


class PolicyCitationHit(BaseModel):
    model_config = STRICT

    doc_id: str
    doc_title: str
    doc_version: str
    source_file: str
    clause_no: str
    topic_key: str
    page: int = Field(ge=1)
    quote: str
    quote_sha256: str
    effective_from: date
    effective_to: date | None = None
    score: Decimal
    superseded_by: str | None = None

    @field_validator("score")
    @classmethod
    def _check_score(cls, v: Decimal) -> Decimal:
        if not v.is_finite() or v < Decimal("0"):
            raise ValueError("检索分值须为非负有限 Decimal")
        return v.quantize(Decimal("0.0001"))


class PolicySearchResult(BaseModel):
    model_config = STRICT

    company: str
    as_of: date
    role: str
    query: str
    hits: tuple[PolicyCitationHit, ...] = ()
    conflicts: tuple[PolicyConflictItem, ...] = ()
    unauthorized_matches_count: int = Field(default=0, ge=0)
    expired_or_future_matches_count: int = Field(default=0, ge=0)
    missing_basis: bool
    notice: str


__all__ = [
    "ConflictKind",
    "PolicyCitationHit",
    "PolicyClause",
    "PolicyConflictItem",
    "PolicyDocStatus",
    "PolicyDocument",
    "PolicyLibraryBook",
    "PolicyRole",
    "PolicySearchResult",
    "text_sha256",
]
