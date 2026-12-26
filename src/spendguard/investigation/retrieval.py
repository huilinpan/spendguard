"""合同检索：中文 bigram BM25 内存检索（A04）。

设计依据 docs/agent-upgrade/03：
- 复用 `agents/evidence_rank.py` 的 bigrams / bm25 / TERMS，不引新依赖；
- 按异常类型与用户查询构造检索词，排序后去重，取前三块，同分按源位置；
- 只返回候选（chunk_ref + 短片段 + 位置 + 分数），**不输出确定性引文**；
- 未命中时说"已读范围内未找到"，并列出未读取页；不得用预览冒充原文。
"""

from __future__ import annotations

from dataclasses import dataclass

from ..agents.evidence_rank import TERMS, bm25
from .source import ContractDocument

KINDS = tuple(TERMS)
PREVIEW_CHARS = 120
OVERLAP_DEDUPE = 0.5


class RetrievalError(ValueError):
    pass


@dataclass(frozen=True)
class SearchHit:
    chunk_ref: str
    page: int | None
    line_range: tuple[int, int] | None
    preview: str
    score: float
    start: int
    end: int


@dataclass(frozen=True)
class SearchResult:
    hits: tuple[SearchHit, ...]
    note: str
    unread_pages: tuple[int, ...]
    pages_read: int
    total_pages: int | None
    partial: bool
    kind: str

    @property
    def found(self) -> bool:
        return bool(self.hits)


def _overlap_ratio(first: SearchHit, second: SearchHit) -> float:
    intersection = max(0, min(first.end, second.end) - max(first.start, second.start))
    union = max(first.end, second.end) - min(first.start, second.start)
    return intersection / union if union > 0 else 0.0


def _preview(text: str) -> str:
    collapsed = " ".join(text.split())
    return collapsed[:PREVIEW_CHARS]


def search(document: ContractDocument, query: str, kind: str, *, limit: int = 3) -> SearchResult:
    if kind not in TERMS:
        raise RetrievalError(f"未知检索类型：{kind}")
    if not query or not query.strip():
        raise RetrievalError("检索词为空")
    if len(query) > 120:
        raise RetrievalError("检索词超过 120 字")

    scope = document.scope_note()
    unread = document.unread_pages
    if not document.chunks:
        return SearchResult(
            hits=(), note=f"已读范围内未找到；{scope}", unread_pages=unread,
            pages_read=document.pages_read, total_pages=document.total_pages,
            partial=document.partial, kind=kind,
        )

    expanded = f"{query.strip()} {TERMS[kind]}"
    documents = [chunk.text for chunk in document.chunks]
    scores = bm25(expanded, documents)

    ranked = sorted(
        ((score, index) for index, score in enumerate(scores) if score > 0),
        key=lambda item: (-item[0], document.chunks[item[1]].start),
    )

    hits: list[SearchHit] = []
    for score, index in ranked:
        chunk = document.chunks[index]
        hit = SearchHit(
            chunk_ref=chunk.chunk_id,
            page=chunk.page,
            line_range=chunk.line_range,
            preview=_preview(chunk.text),
            score=float(score),
            start=chunk.start,
            end=chunk.end,
        )
        if any(_overlap_ratio(hit, existing) >= OVERLAP_DEDUPE for existing in hits):
            continue
        if any(existing.chunk_ref == hit.chunk_ref for existing in hits):
            continue
        hits.append(hit)
        if len(hits) >= limit:
            break

    if not hits:
        return SearchResult(
            hits=(), note=f"已读范围内未找到；{scope}", unread_pages=unread,
            pages_read=document.pages_read, total_pages=document.total_pages,
            partial=document.partial, kind=kind,
        )
    note = f"{scope}；共 {len(hits)} 个候选片段，需 fetch_clause 回查原文后才能引用"
    return SearchResult(
        hits=tuple(hits), note=note, unread_pages=unread,
        pages_read=document.pages_read, total_pages=document.total_pages,
        partial=document.partial, kind=kind,
    )


__all__ = ["KINDS", "RetrievalError", "SearchHit", "SearchResult", "search"]
