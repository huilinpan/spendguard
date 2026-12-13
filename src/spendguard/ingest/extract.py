"""抽取编排：加载 → 调供应商 → 落缓存。

缓存按 (源文件 sha256 + 单据类型) 存，作用有三个：
- CI 与测试不依赖网络；
- 同一份文件重复上传不重复付费；
- 演示可以离线复现（回放）。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from .loader import load
from .verify import verify_against_source
from .providers import Provider, ReplayProvider
from .types import DocType, Extraction, FieldCandidate, LoadedDocument

CACHE_DIR = Path(__file__).resolve().parents[3] / "data" / "ocr_cache"


def cache_key(content: bytes, doc_type: DocType) -> str:
    digest = hashlib.sha256()
    digest.update(content)
    digest.update(b"|independent-docs-v2|")
    digest.update(doc_type.value.encode("utf-8"))
    return digest.hexdigest()[:32]


def to_payload(extraction: Extraction) -> dict[str, Any]:
    return {
        "doc_type": extraction.doc_type.value,
        "provider": extraction.provider,
        "page_count": extraction.page_count,
        "notes": list(extraction.notes),
        "fields": {
            name: {"value": c.value, "confidence": c.confidence, "page": c.page, "raw": c.raw}
            for name, c in extraction.fields.items()
        },
    }


@dataclass
class ExtractionService:
    provider: Provider
    cache_dir: Path | None = None  # None 时用模块级 CACHE_DIR（便于测试替换）
    use_cache: bool = True

    def extract(self, content: bytes, filename: str, doc_type: DocType, *,
                document: LoadedDocument | None = None) -> Extraction:
        key = cache_key(content, doc_type)
        cached = self._read(key)
        if cached is not None and self.use_cache:
            return ReplayProvider(payload=cached).extract(_empty_doc(filename), doc_type)

        document = document or load(content, filename)
        raw = self.provider.extract(document, doc_type)
        # 原文校验：模型说的高置信度不算数，值要能在原文里找到
        extraction, _notes = verify_against_source(raw, document.texts)
        self._write(key, extraction)
        return extraction

    # -------------------------------------------------- 缓存
    def _path(self, key: str) -> Path:
        return (self.cache_dir or CACHE_DIR) / f"{key}.json"

    def _read(self, key: str) -> dict[str, Any] | None:
        path = self._path(key)
        if not path.exists():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:  # 缓存坏了就当没有
            return None

    def _write(self, key: str, extraction: Extraction) -> None:
        (self.cache_dir or CACHE_DIR).mkdir(parents=True, exist_ok=True)
        self._path(key).write_text(
            json.dumps(to_payload(extraction), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )


def _empty_doc(filename: str):
    from .types import LoadedDocument

    return LoadedDocument(filename=filename, kind="text", page_count=0)


def normalize_amount(raw: str | None) -> Decimal | None:
    """去掉 ¥ / 逗号 / 元，转 Decimal；解析不了返回 None（不猜）。"""
    if not raw:
        return None
    cleaned = raw.replace("¥", "").replace("￥", "").replace(",", "").replace("元", "").strip()
    try:
        return Decimal(cleaned)
    except Exception:  # noqa: BLE001
        return None


__all__ = ["CACHE_DIR", "ExtractionService", "cache_key", "normalize_amount", "to_payload"]
