"""Bounded, read-only contract text. Never use the enterprise ledger, OCR or a shared index."""
from __future__ import annotations

import base64
from dataclasses import dataclass
from hashlib import sha256
import io
from pathlib import Path
import re
from threading import Lock
import zipfile

from pydantic import BaseModel, ConfigDict, Field

from .workspace import WorkspaceError

LIMIT = 6 * 1024 * 1024
MAX_TEXT = 180_000
MAX_PAGES = 80
MAX_LINES = 3000
PDF_LOCK = Lock()  # PyMuPDF document access is not thread safe.
MARKER = re.compile(r"(?im)^[ \t]*\[\[PAGE[ \t]+([0-9]{1,5})\]\][ \t]*$")
CLAUSE = re.compile(r"^(第[一二三四五六七八九十百零〇两0-9]{1,8}[条款章]|[0-9]{1,3}(?:\.[0-9]{1,3}){0,4}(?=[ 、.．）)]|[\u4e00-\u9fff]))")


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class File(Input):
    filename: str = Field(min_length=1, max_length=200)
    content_b64: str = Field(min_length=1, max_length=LIMIT * 4 // 3)


@dataclass(frozen=True)
class Page:
    number: int
    kind: str
    text: str


@dataclass(frozen=True)
class Fragment:
    page: int
    kind: str
    start: int
    end: int
    quote: str
    clause: str
    sha256: str


@dataclass(frozen=True)
class Document:
    sha256: str
    pages: tuple[Page, ...]
    fragments: tuple[Fragment, ...]

    @property
    def unread(self):
        return [p.number for p in self.pages if not p.text.strip()]


def _check_size(ok):
    if not ok:
        raise WorkspaceError("超过审查上限，请拆分文件并保留原页码。", 413)


def _pdf(raw):
    import pymupdf
    if b"%PDF-" not in raw[:1024]:
        raise WorkspaceError("文件不是可识别的 PDF。")
    with PDF_LOCK, pymupdf.open(stream=raw, filetype="pdf") as doc:
        if doc.needs_pass:
            raise WorkspaceError("不能读取加密 PDF，请使用可读取的脱敏样本。")
        _check_size(len(doc) <= MAX_PAGES)
        for n, page in enumerate(doc, 1):
            yield Page(n, "pdf", page.get_text("text", sort=True).strip())


def _docx(raw):
    # Read only the main document part, in order. Never resolve external relationships.
    from xml.etree import ElementTree as etree

    class PlainText(etree.TreeBuilder):
        def doctype(self, name, pubid, system):
            raise WorkspaceError("不支持包含 DTD 的 Word 文档。")

    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        parts = z.infolist()
        _check_size(len(parts) <= 1500 and sum(p.file_size for p in parts) <= 20 * 1024**2)
        if z.namelist().count("word/document.xml") != 1 or "[Content_Types].xml" not in z.namelist():
            raise WorkspaceError("请提供有效的 DOCX 文件。")
        xml = z.read("word/document.xml")
    root = etree.fromstring(xml, etree.XMLParser(target=PlainText()))
    w = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    body = root.find(w + "body")
    if body is None:
        raise WorkspaceError("无法读取 Word 正文。")
    chunks = []
    for block in body:
        if block.tag not in {w+"p", w+"tbl"}:
            continue
        # Traverse text runs once even with merged or nested cells.
        runs = []
        for part in block.iter():
            if part.tag == w+"t":
                runs.append(part.text or "")
            elif part.tag in {w+"br", w+"p", w+"tr"}:
                runs.append("\n")
            elif part.tag in {w+"tab", w+"tc"}:
                runs.append("\t")
        chunks.append("".join(runs).strip())
    text = "\n".join(chunks)
    _check_size(len(text) <= MAX_TEXT)
    start = 0
    number = 1
    while start < len(text):
        end = min(start+4000, len(text))
        if end < len(text):
            last = text.rfind("\n", start+2000, end)
            if last != -1:
                end = last+1
        yield Page(number, "section", text[start:end])
        start = end
        number += 1


def _text(raw):
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("gb18030")
    _check_size(len(text) <= MAX_TEXT)
    if "\x00" in text:
        raise WorkspaceError("请使用 UTF-8 或 GB18030 文本。")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    found = list(MARKER.finditer(text))
    if not found:
        for n, part in enumerate(text.split("\f"), 1):
            yield Page(n, "section", part)
        return
    if text[:found[0].start()].strip():
        raise WorkspaceError("请在第一段原文前标记 [[PAGE 1]]。")
    previous = 0
    for i, m in enumerate(found):
        number = int(m[1])
        if number <= previous:
            raise WorkspaceError("页标记须为正整数并严格递增。")
        previous = number
        end = found[i+1].start() if i+1 < len(found) else len(text)
        yield Page(number, "marker", text[m.end():end].strip("\n"))


def _lines(text):
    # Preserve page-local offsets when an extractor wraps a sentence mid-clause.
    start = end = 0
    for line in re.finditer(r"[^\n]+", text):
        value = line.group().strip()
        if not value:
            continue
        if end and (line.start() != end+1 or line.end()-start>600 or CLAUSE.match(value)
                    or not re.search(r"(?:在|于|应当|自|之日起|之日|应为|为|期限|支付|按|超过|以及|且|后|，|,|：)$",
                                     text[start:end].rstrip())):
            yield start,end
            start = line.start()
        elif not end:
            start = line.start()
        end = line.end()
    if end:
        yield start,end


def _fragments(page, digest):
    # Retain offsets into the exact rendered page, including punctuation and non-BMP text.
    for start, stop in _lines(page.text):
        while start < stop:
            end = min(start+600, stop)
            if end < stop:
                split = page.text.rfind("。", start+200, end)
                if split != -1:
                    end = split+1
            quote = page.text[start:end].strip()
            if quote:
                pos = page.text.index(quote, start, end)
                heading = CLAUSE.match(quote)
                yield Fragment(page.number, page.kind, pos, pos+len(quote), quote,
                               heading[1] if heading else "", digest)
            start = end


def parse(source: File) -> Document:
    loader = {".pdf": _pdf, ".txt": _text, ".docx": _docx}.get(Path(source.filename).suffix.lower())
    if not loader:
        raise WorkspaceError("请选择 PDF、DOCX 或 TXT 文件。")
    try:
        raw = base64.b64decode(source.content_b64, validate=True)
        _check_size(len(raw) <= LIMIT)
        digest = sha256(raw).hexdigest()
        total = 0
        pages, fragments = [], []
        for page in loader(raw):
            total += len(page.text)
            _check_size(total <= MAX_TEXT and len(pages) < MAX_PAGES)
            pages.append(page)
            for frag in _fragments(page, digest):
                _check_size(len(fragments) < MAX_LINES)
                fragments.append(frag)
    except WorkspaceError:
        raise
    except Exception:
        raise WorkspaceError("文件解析失败，请检查格式、编码或加密状态。") from None
    if not fragments:
        raise WorkspaceError("没有可读正文。扫描件未启用 OCR，请换用文字版或粘贴原文。")
    return Document(digest, tuple(pages), tuple(fragments))
