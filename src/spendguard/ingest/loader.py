"""把上传的文件拆成"页"：PDF 渲染成图或取文字层，图片直接透传，Word 取段落。

依赖都是可选的，缺失时才报错——核心审核链路不该因为"没装 PDF 库"就跑不起来。
"""

from __future__ import annotations

import io
from pathlib import Path

from .types import LoadedDocument, PageImage, PageText

MAX_BYTES = 15 * 1024 * 1024
MAX_PAGES = 4
RENDER_DPI = 150
TEXT_LAYER_MIN_CHARS = 30  # 一页文字少于这个数，认为没有可用文字层


class IngestError(ValueError):
    """接入层可预期的错误（格式不支持 / 文件过大 / 解析失败）。"""


def load(content: bytes, filename: str, *, max_pages: int = MAX_PAGES, dpi: int = RENDER_DPI) -> LoadedDocument:
    if not content:
        raise IngestError("文件为空")
    if len(content) > MAX_BYTES:
        raise IngestError(f"文件过大（{len(content) / 1024 / 1024:.1f}MB，上限 {MAX_BYTES // 1024 // 1024}MB）")

    suffix = Path(filename).suffix.lower()
    if suffix == ".pdf":
        return _load_pdf(content, filename, max_pages=max_pages, dpi=dpi)
    if suffix in {".png", ".jpg", ".jpeg", ".webp"}:
        return _load_image(content, filename, suffix)
    if suffix == ".docx":
        return _load_docx(content, filename)
    if suffix in {".txt", ".md"}:
        return _load_text(content, filename)
    raise IngestError(f"不支持的格式：{suffix or '未知'}（支持 PDF / PNG / JPG / DOCX / TXT）")


def _load_pdf(content: bytes, filename: str, *, max_pages: int, dpi: int) -> LoadedDocument:
    try:
        import pymupdf as fitz
    except ImportError as exc:  # pragma: no cover - 环境缺依赖时才走到
        raise IngestError("服务器未安装 PDF 解析组件（PyMuPDF）") from exc

    try:
        doc = fitz.open(stream=content, filetype="pdf")
    except Exception as exc:  # noqa: BLE001
        raise IngestError(f"PDF 无法解析：{exc}") from exc

    try:
        pages = [doc[i] for i in range(min(len(doc), max_pages))]
        texts: list[PageText] = []
        for index, page in enumerate(pages, start=1):
            text = (page.get_text() or "").strip()
            texts.append(PageText(text=text, page_no=index))

        # 文字层够用就走文本（便宜且稳定）；否则渲染成图交给视觉模型
        if texts and all(len(t.text) >= TEXT_LAYER_MIN_CHARS for t in texts):
            return LoadedDocument(
                filename=filename,
                kind="text",
                texts=tuple(texts),
                page_count=len(pages), total_pages=len(doc),
            )

        images: list[PageImage] = []
        for index, page in enumerate(pages, start=1):
            pix = page.get_pixmap(dpi=dpi)
            images.append(PageImage(data=pix.tobytes("png"), mime="image/png", page_no=index))
        return LoadedDocument(
            filename=filename,
            kind="image",
            images=tuple(images),
            page_count=len(pages), total_pages=len(doc),
        )
    finally:
        doc.close()


def _load_image(content: bytes, filename: str, suffix: str) -> LoadedDocument:
    mime = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "webp": "image/webp"}[suffix.strip(".")]
    return LoadedDocument(
        filename=filename,
        kind="image",
        images=(PageImage(data=content, mime=mime, page_no=1),),
        page_count=1,
    )


def _load_docx(content: bytes, filename: str) -> LoadedDocument:
    try:
        from docx import Document
    except ImportError as exc:  # pragma: no cover
        raise IngestError("服务器未安装 Word 解析组件（python-docx）") from exc

    try:
        document = Document(io.BytesIO(content))
    except Exception as exc:  # noqa: BLE001
        raise IngestError(f"Word 无法解析：{exc}") from exc

    chunks: list[str] = [p.text for p in document.paragraphs if p.text.strip()]
    for table in document.tables:
        for row in table.rows:
            cells = [c.text.strip() for c in row.cells]
            line = " | ".join(c for c in cells if c)
            if line:
                chunks.append(line)
    return LoadedDocument(
        filename=filename,
        kind="text",
        texts=(PageText(text="\n".join(chunks), page_no=1),),
        page_count=1,
    )


def _load_text(content: bytes, filename: str) -> LoadedDocument:
    for encoding in ("utf-8", "gbk", "latin-1"):
        try:
            text = content.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:  # pragma: no cover - latin-1 不会失败
        raise IngestError("无法识别文本编码")
    return LoadedDocument(
        filename=filename,
        kind="text",
        texts=(PageText(text=text, page_no=1),),
        page_count=1,
    )


__all__ = ["IngestError", "MAX_BYTES", "MAX_PAGES", "load"]
