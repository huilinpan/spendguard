"""企业制度库分页提取、版本冲突检测与受权条款检索（SG-37 · 纯确定性规则）。"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import re
from typing import Iterable

from ..contracts.policy_kb import (
    PolicyCitationHit,
    PolicyClause,
    PolicyConflictItem,
    PolicyDocument,
    PolicyLibraryBook,
    PolicyRole,
    PolicySearchResult,
    text_sha256,
)

PAGE_MARKER = re.compile(r"^\s*(?:\[\[PAGE\s+(\d+)\]\]|---\s*第\s*(\d+)\s*页\s*---)\s*$")
CLAUSE_HEAD = re.compile(r"^\s*((?:\d+(?:\.\d+)+)|(?:第[一二三四五六七八九十百\d]+条))\s*(.*)$")
TOKEN_RE = re.compile(r"[\u4e00-\u9fff]{2,}|[A-Za-z0-9_-]{2,}")

TOPIC_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("approval_threshold", ("审批", "起点", "阈值", "多级", "逐级", "授权")),
    ("travel_cap", ("差旅", "住宿", "交通", "报销", "补贴", "出差")),
    ("payee_change", ("收款账户", "换号", "备案", "银行账号", "变更")),
    ("budget_control", ("预算", "预占", "超支", "预警", "部门预算")),
    ("treasury_transfer", ("内部调拨", "资金调度", "调拨", "账户余额", "安全底线")),
    ("month_end_close", ("月结", "关账", "底稿", "冲销", "核销")),
    ("supplier_risk", ("供应商", "争议", "价格偏离", "风险", "黑名单")),
)


def _infer_topic(text: str, clause_no: str) -> str:
    for topic, kws in TOPIC_KEYWORDS:
        if any(k in text for k in kws):
            return topic
    return f"clause_{clause_no}"


def _tokenize(text: str) -> set[str]:
    raw = text.lower()
    tokens: set[str] = set()
    for m in TOKEN_RE.findall(raw):
        tokens.add(m)
        if re.fullmatch(r"[\u4e00-\u9fff]{2,}", m):
            for i in range(len(m) - 1):
                tokens.add(m[i : i + 2])
    return tokens


def extract_policy_clauses(
    *,
    doc_id: str,
    title: str,
    doc_version: str,
    source_text: str,
    effective_from: date,
    effective_to: date | None,
    allowed_roles: tuple[PolicyRole, ...],
) -> tuple[PolicyClause, ...]:
    """从带 `[[PAGE N]]` 标记的合成制度原文中提取条款，禁止编造页码或引文。"""
    current_page: int | None = None
    clauses: list[PolicyClause] = []
    auto_idx = 0
    for raw_line in source_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        pm = PAGE_MARKER.match(line)
        if pm:
            current_page = int(pm.group(1) or pm.group(2))
            continue
        if current_page is None:
            raise ValueError("制度原文必须使用 [[PAGE N]] 标明真实页码，禁止无页码条目")
        cm = CLAUSE_HEAD.match(line)
        if cm:
            clause_no = cm.group(1)
        else:
            auto_idx += 1
            clause_no = f"P{current_page}-{auto_idx}"
        quote = line
        clauses.append(
            PolicyClause(
                doc_id=doc_id,
                doc_title=title,
                doc_version=doc_version,
                clause_no=clause_no,
                topic_key=_infer_topic(quote, clause_no),
                page=current_page,
                quote=quote,
                quote_sha256=text_sha256(quote),
                effective_from=effective_from,
                effective_to=effective_to,
                allowed_roles=allowed_roles,
            )
        )
    if not clauses:
        raise ValueError("制度原文中未解析出任何有效条款")
    return tuple(clauses)


def _is_effective(doc: PolicyDocument, as_of: date) -> bool:
    if doc.status != "active":
        return False
    if doc.effective_from > as_of:
        return False
    if doc.effective_to is not None and doc.effective_to < as_of:
        return False
    return True


def _role_allowed(role: str, allowed_roles: Iterable[str]) -> bool:
    if role == "solo":
        return True
    return role in allowed_roles


def search_policy_library(
    book: PolicyLibraryBook,
    *,
    company: str,
    role: str,
    as_of: date,
    query: str,
    include_historical: bool = False,
) -> PolicySearchResult:
    """按企业、岗位权限、生效日与版本检索制度条款，检测新旧冲突、无授权与缺依据。"""
    q_tokens = _tokenize(query)
    if not q_tokens:
        raise ValueError("检索关键词不能为空")

    # 识别被新版显式承接取代的旧版本（截至 as_of 已生效的新版才取代旧版）
    documents = book.by_doc_and_version()

    def replaces(newer, older):
        seen = set()
        while newer and newer.supersedes_version and newer.doc_version not in seen:
            if newer.supersedes_version == older.doc_version:
                return True
            seen.add(newer.doc_version)
            newer = documents.get((newer.doc_id, newer.supersedes_version))
        return False

    superseded_by: dict[tuple[str, str], str] = {}
    for d in book.documents:
        if d.supersedes_version and _is_effective(d, as_of):
            superseded_by[(d.doc_id, d.supersedes_version)] = (
                d.doc_version if _role_allowed(role, d.allowed_roles) else "已被受限版本替代"
            )

    # 收集同 doc_id 下的生效文档以检测旧版与新版冲突
    by_doc: dict[str, list[PolicyDocument]] = {}
    for d in book.documents:
        by_doc.setdefault(d.doc_id, []).append(d)

    hits: list[PolicyCitationHit] = []
    conflicts: list[PolicyConflictItem] = []
    unauthorized_count = 0
    expired_or_future_count = 0
    matched_doc_topics: set[tuple[str, str]] = set()

    for doc in book.documents:
        eff = _is_effective(doc, as_of)
        sup_ver = superseded_by.get((doc.doc_id, doc.doc_version))
        for clause in doc.clauses:
            c_tokens = _tokenize(clause.clause_no + " " + clause.quote)
            overlap = q_tokens & c_tokens
            if not overlap:
                continue
            if not _role_allowed(role, clause.allowed_roles) or not _role_allowed(role, doc.allowed_roles):
                if eff and sup_ver is None:
                    unauthorized_count += 1
                continue
            if not eff:
                expired_or_future_count += 1
                if not include_historical:
                    continue
            if sup_ver is not None and not include_historical:
                # 记录旧版被新版覆盖供冲突对照
                matched_doc_topics.add((doc.doc_id, clause.topic_key))
                continue
            score = (Decimal(len(overlap)) / Decimal(len(q_tokens))).quantize(Decimal("0.0001"))
            matched_doc_topics.add((doc.doc_id, clause.topic_key))
            hits.append(
                PolicyCitationHit(
                    doc_id=doc.doc_id,
                    doc_title=doc.title,
                    doc_version=doc.doc_version,
                    source_file=doc.source_file,
                    clause_no=clause.clause_no,
                    topic_key=clause.topic_key,
                    page=clause.page,
                    quote=clause.quote,
                    quote_sha256=clause.quote_sha256,
                    effective_from=doc.effective_from,
                    effective_to=doc.effective_to,
                    score=score,
                    superseded_by=sup_ver,
                )
            )

    # 检测同制度不同版本之间的显式覆盖差异与无承接并行冲突（仅限当前岗位有权查阅的文档，防止越权泄露旧文）
    for doc_id, docs in by_doc.items():
        auth_docs = [d for d in docs if _role_allowed(role, d.allowed_roles) and _is_effective(d, as_of)]
        if len(auth_docs) < 2:
            continue
        sorted_docs = sorted(auth_docs, key=lambda d: d.effective_from)
        for i in range(len(sorted_docs)):
            for j in range(i + 1, len(sorted_docs)):
                d_old, d_new = sorted_docs[i], sorted_docs[j]
                is_override = replaces(d_new, d_old)
                old_by_key = {(c.topic_key, c.clause_no): c for c in d_old.clauses if _role_allowed(role, c.allowed_roles)}
                old_by_topic = {c.topic_key: c for c in d_old.clauses if _role_allowed(role, c.allowed_roles)}
                for c_new in d_new.clauses:
                    if not _role_allowed(role, c_new.allowed_roles) or (doc_id, c_new.topic_key) not in matched_doc_topics:
                        continue
                    c_old = old_by_key.get((c_new.topic_key, c_new.clause_no)) or old_by_topic.get(c_new.topic_key)
                    if c_old is None or c_old.quote == c_new.quote:
                        continue
                    kind = "version_override" if is_override else "overlapping_active_conflict"
                    expl = (
                        f"制度 {doc_id} 新版 {d_new.doc_version}（生效 {d_new.effective_from}）已覆盖旧版 {d_old.doc_version} 条款，执行时以新版为准。"
                        if is_override
                        else f"警告：制度 {doc_id} 的 {d_old.doc_version} 与 {d_new.doc_version} 在 {as_of} 同时生效且未声明承接覆盖关系，存在制度冲突，须人工核实适用版本。"
                    )
                    conflicts.append(
                        PolicyConflictItem(
                            doc_id=doc_id,
                            topic_key=c_new.topic_key,
                            clause_no=c_new.clause_no,
                            old_version=d_old.doc_version,
                            new_version=d_new.doc_version,
                            old_page=c_old.page,
                            new_page=c_new.page,
                            old_quote=c_old.quote,
                            new_quote=c_new.quote,
                            kind=kind,
                            explanation=expl,
                        )
                    )

    hits.sort(key=lambda h: (-h.score, h.doc_id, h.doc_version, h.page, h.clause_no))
    missing = len(hits) == 0
    if not missing:
        active_conflicts = [c for c in conflicts if c.kind == "overlapping_active_conflict"]
        if active_conflicts:
            notice = f"命中 {len(hits)} 条有效制度条款，但发现 {len(active_conflicts)} 项未声明承接关系的新旧版本并行冲突，请人工确认适用口径。"
        elif conflicts:
            notice = f"命中 {len(hits)} 条有效制度条款，同时标注 {len(conflicts)} 项新旧版本覆盖变更对照。"
        else:
            notice = f"命中 {len(hits)} 条截至 {as_of.isoformat()} 有效的本企业授权制度条款，均已核验原文页码与哈希。"
    elif unauthorized_count > 0:
        notice = f"无授权查阅：本企业存在 {unauthorized_count} 条相关有效条款，但当前岗位（{role}）不在允许查阅角色范围内，已拦截原文输出。"
    elif expired_or_future_count > 0:
        notice = f"缺少有效依据：截至 {as_of.isoformat()} 无当前生效条款（存在 {expired_or_future_count} 条未生效或已失效版本）。"
    else:
        notice = f"缺少制度依据：本企业制度库截至 {as_of.isoformat()} 未检索到与「{query}」匹配的条款，禁止自行编造制度口径。"

    return PolicySearchResult(
        company=company,
        as_of=as_of,
        role=role,
        query=query,
        hits=tuple(hits),
        conflicts=tuple(conflicts),
        unauthorized_matches_count=unauthorized_count,
        expired_or_future_matches_count=expired_or_future_count,
        missing_basis=missing,
        notice=notice,
    )


__all__ = ["extract_policy_clauses", "search_policy_library"]
