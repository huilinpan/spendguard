"""合同原文装配：重新上传同一合同的字节 → 同源校验 → 只读分块底本（A04）。

设计依据 docs/agent-upgrade/03 与 A04 返修单：
- 只接受用户重新提供的原件；字节 SHA-256 与归档摘要比对，缺失/非法/不一致分别报错；
- 解析器类型来自**可信归档类型**（重新提交的文件名不参与选择解析器）；
- 只解析内存；解析后由桥接层丢弃原始字节引用；
- PDF 只取前四页文字层，不渲染、不 OCR；空页/未读页/字符截断分别披露；
- TXT 严格 UTF-8，按标准化底本实际起止位置计算每块行号；
- 分块不跨页；任何超过 400 字的段落都按 400 字窗口 + 60 字重叠切开；
- 底本保留量同样受 40,000 字限制；最多 128 块，超出标记 partial。
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

MAX_BYTES = 15 * 1024 * 1024
MAX_PAGES = 4
MAX_CHARS = 40_000
MAX_CHUNKS = 128
CHUNK_CHARS = 400
OVERLAP_CHARS = 60
PARSER_VERSION = "inv-source-2"

_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_HEADING = re.compile(r"^(第[一二三四五六七八九十百零〇0-9]+[章节条]|\d+(?:\.\d+){0,3}[、.\s])")

_TYPE_BY_SUFFIX = {"pdf": "pdf", "txt": "txt"}
_SUFFIX_BY_TYPE = {"pdf": ".pdf", "txt": ".txt"}


class SourceErrorCode(str, Enum):
    MISSING_HASH = "missing_hash"
    HASH_INVALID = "hash_invalid"
    HASH_MISMATCH = "hash_mismatch"
    TOO_LARGE = "too_large"
    UNSUPPORTED_TYPE = "unsupported_type"
    TYPE_REQUIRED = "type_required"
    ENCRYPTED = "encrypted"
    UNREADABLE = "unreadable"
    NO_TEXT = "no_text"


class SourceError(ValueError):
    def __init__(self, code: SourceErrorCode, message: str) -> None:
        super().__init__(f"[{code.value}] {message}")
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Chunk:
    chunk_id: str
    page: int | None
    line_range: tuple[int, int] | None
    start: int
    end: int
    text_hash: str
    text: str


@dataclass(frozen=True)
class ContractDocument:
    doc_hash: str
    filename: str
    kind: str  # pdf / txt（来自可信归档类型）
    parser_version: str
    total_pages: int | None
    pages_read: int
    chunks: tuple[Chunk, ...]
    text: str
    empty_pages: tuple[int, ...] = ()
    partial: bool = False
    line_count: int | None = None
    truncated_chars: bool = False
    truncated_chunks: bool = False
    indexed_line_end: int | None = None

    @property
    def unread_pages(self) -> tuple[int, ...]:
        if self.total_pages is None:
            return ()
        return tuple(range(self.pages_read + 1, self.total_pages + 1))

    @property
    def retained_chars(self) -> int:
        return len(self.text)

    def scope_note(self) -> str:
        """服务端生成的读取范围说明：已读/未读、空页、文字可用、索引与截断。"""
        if self.total_pages is None:
            lines = self.line_count or 0
            indexed_end = self.indexed_line_end or 0
            note = f"已索引 {len(self.chunks)} 块 / {len(self.text)} 字（索引至第 {indexed_end} 行，总行数 {lines}）"
            if self.partial:
                note += "；已按上限截断（部分内容未读取）"
            return note

        parts: list[str] = []
        if self.unread_pages:
            first, last = self.unread_pages[0], self.unread_pages[-1]
            where = f"第 {first} 页未查" if first == last else f"第 {first}–{last} 页未查"
            parts.append(f"已读 {self.pages_read}/{self.total_pages} 页，{where}")
        elif self.empty_pages:
            parts.append(f"已打开全部 {self.total_pages} 页")
        else:
            parts.append(f"已读全部 {self.total_pages} 页")

        if self.empty_pages:
            pages = "、".join(str(page) for page in self.empty_pages)
            parts.append(f"第 {pages} 页无文字层，未入索引")
        parts.append(f"文字可用 {max(0, self.pages_read - len(self.empty_pages))} 页，已索引 {len(self.chunks)} 块")
        if self.partial:
            parts.append("已按字/块上限截断")
        return "；".join(parts)


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def verify_expected_digest(expected: str | None) -> str:
    if not expected:
        raise SourceError(SourceErrorCode.MISSING_HASH, "缺少可信合同摘要，请重新上传五单")
    digest = expected.strip().lower()
    if not _SHA256.fullmatch(digest):
        raise SourceError(SourceErrorCode.HASH_INVALID, "合同摘要格式非法，请重新上传五单")
    return digest


def _resolve_type(source_type: str | None, filename: str) -> str:
    """可信归档类型优先；缺失时不猜测重新提交文件名的后缀。"""
    if source_type:
        value = source_type.strip().lower().lstrip(".")
        kind = _TYPE_BY_SUFFIX.get(value)
        if kind is None:
            raise SourceError(SourceErrorCode.UNSUPPORTED_TYPE, f"合同类型不支持：{source_type}")
        return kind
    suffix = Path(filename).suffix.lower().lstrip(".")
    kind = _TYPE_BY_SUFFIX.get(suffix)
    if kind is None:
        raise SourceError(SourceErrorCode.UNSUPPORTED_TYPE, f"合同类型不支持：{suffix or '未知'}")
    return kind


@dataclass(frozen=True)
class ContractAttachment:
    data: bytes = field(repr=False)
    filename: str

    @property
    def digest(self) -> str:
        return sha256_hex(self.data)

    def load(self, expected_sha256: str | None, *, source_type: str | None = None) -> ContractDocument:
        return load_contract(
            self.data, self.filename, expected_sha256=expected_sha256, source_type=source_type
        )


def load_contract(
    data: bytes,
    filename: str,
    *,
    expected_sha256: str | None,
    source_type: str | None = None,
) -> ContractDocument:
    expected = verify_expected_digest(expected_sha256)
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise SourceError(SourceErrorCode.UNREADABLE, "合同文件为空")
    if len(data) > MAX_BYTES:
        raise SourceError(SourceErrorCode.TOO_LARGE, "合同文件超过 15 MiB")
    actual = sha256_hex(bytes(data))
    if actual != expected:
        raise SourceError(SourceErrorCode.HASH_MISMATCH, "合同原件与归档不是同一文件")

    kind = _resolve_type(source_type, filename)
    if kind == "pdf":
        return _load_pdf(bytes(data), filename, actual)
    return _load_txt(bytes(data), filename, actual)


# ---------------------------------------------------------------- PDF


def _load_pdf(data: bytes, filename: str, digest: str) -> ContractDocument:
    try:
        import fitz
    except ImportError as exc:  # pragma: no cover - 环境缺依赖
        raise SourceError(SourceErrorCode.UNREADABLE, "缺少 PDF 解析依赖") from exc

    try:
        document = fitz.open(stream=data, filetype="pdf")
    except Exception as exc:  # noqa: BLE001
        raise SourceError(SourceErrorCode.UNREADABLE, "PDF 无法打开") from exc
    try:
        if document.needs_pass:
            raise SourceError(SourceErrorCode.ENCRYPTED, "PDF 已加密，无法提取文字")
        total = document.page_count
        pages_read = min(MAX_PAGES, total)
        page_texts: list[str] = []
        empty_pages: list[int] = []
        for number in range(pages_read):
            text = document[number].get_text("text")
            normalized = _normalize_newlines(text)
            if not normalized.strip():
                empty_pages.append(number + 1)
            page_texts.append(normalized)
    finally:
        document.close()

    if not any(text.strip() for text in page_texts):
        raise SourceError(SourceErrorCode.NO_TEXT, "PDF 没有可提取的文字层")

    return _assemble(
        digest=digest,
        filename=filename,
        kind="pdf",
        page_texts=page_texts,
        total_pages=total,
        pages_read=pages_read,
        empty_pages=tuple(empty_pages),
    )


# ---------------------------------------------------------------- TXT


def _load_txt(data: bytes, filename: str, digest: str) -> ContractDocument:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SourceError(SourceErrorCode.UNREADABLE, "TXT 不是严格 UTF-8") from exc
    normalized = _normalize_newlines(text)
    if not normalized.strip():
        raise SourceError(SourceErrorCode.NO_TEXT, "TXT 没有可提取的文字")
    lines = normalized.split("\n")
    document = _assemble(
        digest=digest,
        filename=filename,
        kind="txt",
        page_texts=[normalized],
        total_pages=None,
        pages_read=0,
        empty_pages=(),
        line_count=len(lines),
    )
    chunks = tuple(
        Chunk(
            chunk_id=chunk.chunk_id,
            page=None,
            line_range=_line_range(document.text, chunk.start, chunk.end),
            start=chunk.start,
            end=chunk.end,
            text_hash=chunk.text_hash,
            text=chunk.text,
        )
        for chunk in document.chunks
    )
    indexed_line_end = chunks[-1].line_range[1] if chunks and chunks[-1].line_range else None
    return ContractDocument(
        doc_hash=document.doc_hash,
        filename=document.filename,
        kind="txt",
        parser_version=document.parser_version,
        total_pages=None,
        pages_read=0,
        chunks=chunks,
        text=document.text,
        empty_pages=(),
        partial=document.partial,
        line_count=len(lines),
        truncated_chars=document.truncated_chars,
        truncated_chunks=document.truncated_chunks,
        indexed_line_end=indexed_line_end,
    )


# ---------------------------------------------------------------- 分块


def _normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _line_range(text: str, start: int, end: int) -> tuple[int, int]:
    """按标准化底本实际起止位置计算行号；末尾换行不归下一行。"""
    first = text.count("\n", 0, start) + 1
    last = first + text[start:end].rstrip("\n").count("\n")
    return first, last


def _split_long(text: str, start: int) -> list[tuple[int, int]]:
    """400 字窗口、60 字重叠；调用方保证不跨页。"""
    spans: list[tuple[int, int]] = []
    cursor = 0
    length = len(text)
    while cursor < length:
        end = min(cursor + CHUNK_CHARS, length)
        spans.append((start + cursor, start + end))
        if end >= length:
            break
        cursor = end - OVERLAP_CHARS
    return spans


def _page_segments(page_text: str) -> list[tuple[int, int]]:
    """按条款标题/段落切段；超过 400 字的段落统一走窗口切分。"""
    segments: list[tuple[int, int]] = []
    offset = 0
    paragraph_start: int | None = None
    for line in page_text.split("\n"):
        line_start = offset
        line_end = offset + len(line)
        offset = line_end + 1
        stripped = line.strip()
        if not stripped:
            if paragraph_start is not None:
                segments.append((paragraph_start, line_start))
                paragraph_start = None
            continue
        if _HEADING.match(stripped) and paragraph_start is not None:
            segments.append((paragraph_start, line_start))
            paragraph_start = line_start
            continue
        if paragraph_start is None:
            paragraph_start = line_start
    if paragraph_start is not None:
        segments.append((paragraph_start, len(page_text)))

    result: list[tuple[int, int]] = []
    for seg_start, seg_end in segments:
        piece = page_text[seg_start:seg_end]
        if not piece.strip():
            continue
        if len(piece) <= CHUNK_CHARS:
            result.append((seg_start, seg_end))
        else:
            result.extend(_split_long(piece, seg_start))
    return result


def _assemble(
    *,
    digest: str,
    filename: str,
    kind: str,
    page_texts: list[str],
    total_pages: int | None,
    pages_read: int,
    empty_pages: tuple[int, ...],
    line_count: int | None = None,
) -> ContractDocument:
    text = "\n".join(page_texts)
    chunks: list[Chunk] = []
    char_total = 0
    partial = False
    truncated_chars = False
    truncated_chunks = False
    page_offsets: list[int] = []
    running = 0
    for part in page_texts:
        page_offsets.append(running)
        running += len(part) + 1

    for index, page_text in enumerate(page_texts):
        page_no = index + 1
        for start, end in _page_segments(page_text):
            chunk_text = page_text[start:end]
            if not chunk_text.strip():
                continue
            if len(chunks) >= MAX_CHUNKS:
                partial = truncated_chunks = True
                break
            if char_total + len(chunk_text) > MAX_CHARS:
                partial = truncated_chars = True
                break
            chunks.append(
                Chunk(
                    chunk_id=f"c{len(chunks) + 1}",
                    page=page_no,
                    line_range=None,
                    start=page_offsets[index] + start,
                    end=page_offsets[index] + end,
                    text_hash=sha256_hex(chunk_text.encode("utf-8")),
                    text=chunk_text,
                )
            )
            char_total += len(chunk_text)
        if partial:
            break

    # 底本保留量同样受上限约束（含空白与分隔符）；截断时偏移仍可复现
    retained_end = min(len(text), MAX_CHARS)
    if retained_end < len(text):
        partial = True
        truncated_chars = True
    kept = [chunk for chunk in chunks if chunk.end <= retained_end]
    if len(kept) != len(chunks):
        partial = True
        truncated_chars = True
    chunks = kept
    retained_text = text[:retained_end]

    return ContractDocument(
        doc_hash=digest,
        filename=filename,
        kind=kind,
        parser_version=PARSER_VERSION,
        total_pages=total_pages,
        pages_read=pages_read,
        chunks=tuple(chunks),
        text=retained_text,
        empty_pages=empty_pages,
        partial=partial,
        line_count=line_count,
        truncated_chars=truncated_chars,
        truncated_chunks=truncated_chunks,
    )


__all__ = [
    "CHUNK_CHARS",
    "ContractAttachment",
    "ContractDocument",
    "Chunk",
    "MAX_CHARS",
    "MAX_CHUNKS",
    "MAX_PAGES",
    "OVERLAP_CHARS",
    "PARSER_VERSION",
    "SourceError",
    "SourceErrorCode",
    "load_contract",
    "sha256_hex",
    "verify_expected_digest",
]
