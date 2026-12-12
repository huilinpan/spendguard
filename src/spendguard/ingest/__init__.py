"""上传接入层：把 PDF / 图片 / Word 变成"带置信度的字段候选"。

设计原则：
1. **不自动填进审核**——抽取结果一律先给人确认（见 v2 规划 §3.3）；
2. **供应商可插拔**——视觉模型 / 文本模型 / 回放，同一接口；
3. **可离线复现**——每次抽取按源文件 sha256 落缓存，CI 与评测不依赖网络。
"""

from .types import DocType, Extraction, FieldCandidate, LoadedDocument, PageImage, PageText, tier

__all__ = [
    "DocType",
    "Extraction",
    "FieldCandidate",
    "LoadedDocument",
    "PageImage",
    "PageText",
    "tier",
]
