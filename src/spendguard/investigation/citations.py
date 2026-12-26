"""引用回查：fetch_clause 的权威切片与逐字校验（A04）。

- 只接受 search_contract 产生的 chunk_ref；
- 返回的摘录必须能按定位在底本上逐字复现（text[start:end] 与块一致、哈希一致）；
- 可选 quote 用于校验模型是否篡改/拼接；不一致直接拒绝，不返回"最接近"的原文；
- 超出上限截断时明确标记，不冒充完整条款。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum

from .source import ContractDocument, sha256_hex

MAX_QUOTE_CHARS = 1200
_REF = re.compile(r"^c[1-9][0-9]{0,3}$")


class CitationErrorCode(str, Enum):
    INVALID_REF = "invalid_ref"
    NOT_FOUND = "not_found"
    INTEGRITY = "integrity"
    QUOTE_MISMATCH = "quote_mismatch"


class CitationError(ValueError):
    def __init__(self, code: CitationErrorCode, message: str) -> None:
        super().__init__(f"[{code.value}] {message}")
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Citation:
    citation_id: str
    chunk_id: str
    page: int | None
    line_range: tuple[int, int] | None
    start: int
    end: int
    text: str
    text_hash: str
    truncated: bool = False


def fetch_clause(
    document: ContractDocument,
    chunk_ref: str,
    *,
    quote: str | None = None,
    max_chars: int = MAX_QUOTE_CHARS,
) -> Citation:
    if not isinstance(chunk_ref, str) or not _REF.fullmatch(chunk_ref):
        raise CitationError(CitationErrorCode.INVALID_REF, "引用编号格式非法")
    chunk = next((item for item in document.chunks if item.chunk_id == chunk_ref), None)
    if chunk is None:
        raise CitationError(CitationErrorCode.NOT_FOUND, "引用不属于当前合同")

    # 区间有效性 + 位置必须能在底本上逐字复现
    if not (0 <= chunk.start < chunk.end <= len(document.text)):
        raise CitationError(CitationErrorCode.INTEGRITY, "引用区间越界")
    slice_text = document.text[chunk.start:chunk.end]
    if slice_text != chunk.text:
        raise CitationError(CitationErrorCode.INTEGRITY, "引用定位与底本不一致")
    # 重新计算 UTF-8 SHA-256，不能只信保存的摘要（A04 返修）
    recomputed = sha256_hex(slice_text.encode("utf-8"))
    if recomputed != chunk.text_hash:
        raise CitationError(CitationErrorCode.INTEGRITY, "引用摘要校验失败")
    if not slice_text.strip():
        raise CitationError(CitationErrorCode.INTEGRITY, "引用内容为空")

    if quote is not None:
        if not quote.strip():
            raise CitationError(CitationErrorCode.QUOTE_MISMATCH, "引文为空")
        if quote not in slice_text:
            raise CitationError(CitationErrorCode.QUOTE_MISMATCH, "引文无法在原文中逐字复现")

    truncated = len(slice_text) > max_chars
    return Citation(
        citation_id=chunk.chunk_id,
        chunk_id=chunk.chunk_id,
        page=chunk.page,
        line_range=chunk.line_range,
        start=chunk.start,
        end=chunk.start + min(len(slice_text), max_chars),
        text=slice_text[:max_chars],
        text_hash=chunk.text_hash,
        truncated=truncated,
    )


__all__ = [
    "MAX_QUOTE_CHARS",
    "Citation",
    "CitationError",
    "CitationErrorCode",
    "fetch_clause",
]
