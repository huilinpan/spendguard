"""混合多页扫描件拆页分类与跨采购归组只读企业服务（SG-18 · V4.1）。"""
from __future__ import annotations

from typing import Any

from ..contracts.page_split import PageInput
from ..ingest.page_split import parse_bundled_pages, split_and_group
from .workspace import WorkspaceError


def _company(space) -> None:
    if not space.company:
        raise WorkspaceError("混合扫描件自动拆页与归组仅限已登录企业", 403)


def split_pages_preview(space, body) -> dict[str, Any]:
    """只读拆页分类与归组预分拣：绝不自动确认草稿、绝不改账本或发起审批。"""
    _company(space)
    pages: list[PageInput] = []
    if body.pages:
        for item in body.pages:
            pages.append(
                PageInput(
                    page_no=item.page_no,
                    text=item.text,
                    filename=body.filename,
                )
            )
    elif body.bundled_text:
        pages = parse_bundled_pages(body.bundled_text, filename=body.filename)
    else:
        raise WorkspaceError("请提供 pages 列表或含 [[PAGE N]] 标记的 bundled_text", 400)

    if len(pages) > 100:
        raise WorkspaceError("单次拆页预分拣最多支持 100 页", 400)

    res = split_and_group(pages, source_filename=body.filename)
    return {
        "company": space.company,
        **res.model_dump(mode="json"),
    }


__all__ = ["split_pages_preview"]
