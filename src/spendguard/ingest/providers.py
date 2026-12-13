"""抽取供应商：视觉模型 / 文本模型 / 回放。

统一接口 `extract(doc, doc_type) -> Extraction`。
真实供应商用 GLM（OpenAI 兼容），测试与 CI 用回放，保证不依赖网络。
"""

from __future__ import annotations

import base64
import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol

from .types import DocType, Extraction, FieldCandidate, LoadedDocument

# 每类单据要抽哪些字段（顺序即展示顺序）
FIELD_SCHEMA: dict[DocType, dict[str, str]] = {
    DocType.CONTRACT: {
        "contract_no": "合同编号",
        "supplier_name": "乙方（供应商）名称",
        "buyer_name": "甲方（采购方）名称",
        "total_amount": "合同总金额（取「合同金额 / 合同总价 / 合计金额」；**不要取单价、明细行「总金额(元)」、预算金额或最高限价**；只取数字）",
        "tax_rate": "增值税税率（如 0.13）",
        "signed_on": "签订日期（YYYY-MM-DD）",
        "effective_from": "生效日期（YYYY-MM-DD）",
        "effective_to": "到期日期（YYYY-MM-DD，可空）",
    },
    DocType.INVOICE: {
        "invoice_no": "发票号码",
        "seller_name": "销售方名称",
        "buyer_name": "购买方名称",
        "amount": "价税合计金额（只取数字）",
        "tax_rate": "税率（如 0.13）",
        "issued_on": "开票日期（YYYY-MM-DD）",
        "po_no": "关联订单号",
        "contract_no": "关联合同号（选填）",
        "line_items": "发票明细数组，每行含 sku、quantity、unit_price（不含税单价）",
    },
    DocType.PURCHASE_ORDER: {
        "po_no": "订单编号",
        "supplier_name": "供应商名称",
        "total_amount": "订单总金额（只取数字）",
        "created_on": "下单日期（YYYY-MM-DD）",
        "contract_no": "关联合同号",
        "buyer_name": "采购方名称",
        "line_items": "订单明细数组，每行含 sku、quantity、unit_price（含税单价）",
    },
    DocType.GOODS_RECEIPT: {
        "gr_no": "收货单号",
        "po_no": "关联订单号",
        "received_on": "收货日期（YYYY-MM-DD）",
        "contract_no": "关联合同号（选填）",
        "lines": "收货明细数组，每行含 sku、qty_ordered、qty_received、qty_rejected（拒收量可选）",
    },
    DocType.PAYMENT_REQUEST: {
        "request_no": "付款申请单号",
        "requested_amount": "申请金额（只取数字）",
        "submitted_on": "申请日期（YYYY-MM-DD）",
        "invoice_no": "关联发票号码",
        "po_no": "关联订单号（选填）",
        "contract_no": "关联合同号",
    },
}


def build_prompt(doc_type: DocType) -> str:
    fields = FIELD_SCHEMA[doc_type]
    lines = "\n".join(f'  "{k}": {v}' for k, v in fields.items())
    return (
        f"你是财务单据信息抽取助手。请从这份{_doc_label(doc_type)}中抽取下列字段：\n"
        f"{{\n{lines}\n}}\n\n"
        "输出严格 JSON，格式：\n"
        '{"fields": {"字段名": {"value": "值或 null", "confidence": 0-1 的小数}}, "note": "可选说明"}\n\n'
        "要求：\n"
        "1. 只抽看得见的内容，**不要推测**；看不清就填 null 并把 confidence 写低；\n"
        "2. 金额只保留数字与小数点（去掉 ¥、逗号、元）；\n"
        "3. 日期统一为 YYYY-MM-DD；明细 value 返回本页 JSON 数组，金额与数量用十进制字符串，缺少字段留空。\n"
        "4. confidence 表示你对这个值的把握：清晰印刷 0.9+，略模糊 0.7–0.9，猜的 <0.7。"
    )


def _doc_label(doc_type: DocType) -> str:
    return {
        DocType.CONTRACT: "合同",
        DocType.INVOICE: "发票",
        DocType.PURCHASE_ORDER: "采购订单",
        DocType.GOODS_RECEIPT: "收货单",
        DocType.PAYMENT_REQUEST: "付款申请单",
    }[doc_type]


class Provider(Protocol):
    name: str

    def extract(self, doc: LoadedDocument, doc_type: DocType) -> Extraction: ...


# ---------------------------------------------------------------- 解析模型输出


def parse_model_json(text: str, doc_type: DocType, *, page: int | None = None) -> dict[str, FieldCandidate]:
    """把模型返回的 JSON 变成字段候选；缺字段给 None，不猜。"""
    data = _extract_json(text)
    raw_fields = data.get("fields") or {}
    out: dict[str, FieldCandidate] = {}
    for name in FIELD_SCHEMA[doc_type]:
        item = raw_fields.get(name)
        if isinstance(item, dict):
            raw_value = item.get("value")
            confidence = item.get("confidence", 0.5)
            if isinstance(raw_value, list):
                value = json.dumps(raw_value, ensure_ascii=False) if raw_value else None
            elif raw_value is None:
                value = None
            else:
                value = str(raw_value).strip()
                if value == "" or value.lower() in {"null", "none", "未知", "看不清"}:
                    value = None
        elif item is None:
            value, confidence = None, 0.0
        elif isinstance(item, list):
            value, confidence = (json.dumps(item, ensure_ascii=False) if item else None), 0.5
        else:
            value, confidence = str(item).strip(), 0.5
        try:
            confidence = float(confidence)
        except (TypeError, ValueError):
            confidence = 0.5
        if value is None:
            confidence = min(confidence, 0.0)
        out[name] = FieldCandidate(value=value, confidence=confidence, page=page).clamped()
    return out


def _extract_json(text: str) -> dict[str, Any]:
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("模型没有返回 JSON")
    return json.loads(text[start : end + 1], parse_float=str)


def merge_pages(parts: list[dict[str, FieldCandidate]]) -> dict[str, FieldCandidate]:
    """多页标量择优，明细按页合并并要求人工核对。"""
    merged: dict[str, FieldCandidate] = {}
    for part in parts:
        for name, candidate in part.items():
            current = merged.get(name)
            if name in ("line_items", "lines") and current and current.value and candidate.value:
                try:
                    rows = json.loads(current.value, parse_float=str)
                    extra = json.loads(candidate.value, parse_float=str)
                    if not isinstance(rows, list) or not isinstance(extra, list):
                        raise ValueError
                    merged[name] = FieldCandidate(
                        json.dumps(rows + extra, ensure_ascii=False),
                        min(current.confidence, candidate.confidence, 0.70),
                        page=None,
                    )
                except ValueError:
                    merged[name] = FieldCandidate("请核对跨页明细", 0.0)
                continue
            if current is None:
                merged[name] = candidate
                continue
            if candidate.value is None:
                continue
            if current.value is None or candidate.confidence > current.confidence:
                merged[name] = candidate
    return merged


# ---------------------------------------------------------------- 回放（离线）


@dataclass(frozen=True)
class ReplayProvider:
    """读缓存里的抽取结果——CI、评测、演示复现都用它。"""

    payload: dict[str, Any]
    name: str = "replay"

    def extract(self, doc: LoadedDocument, doc_type: DocType) -> Extraction:
        fields = {
            name: FieldCandidate(
                value=(item or {}).get("value"),
                confidence=float((item or {}).get("confidence", 0.5)),
                page=(item or {}).get("page"),
                raw=(item or {}).get("raw"),
            ).clamped()
            for name, item in (self.payload.get("fields") or {}).items()
        }
        # 补齐 schema 里缺失的字段，避免下游 KeyError
        for name in FIELD_SCHEMA[doc_type]:
            fields.setdefault(name, FieldCandidate(value=None, confidence=0.0))
        return Extraction(
            doc_type=doc_type,
            fields=fields,
            provider=self.name,
            page_count=doc.page_count,
            notes=tuple(self.payload.get("notes") or ()),
        )


# ---------------------------------------------------------------- GLM


@dataclass
class GLMProvider:
    """视觉 + 文本同一个端点：图片走 image_url，文本走 text。"""

    api_key: str
    model: str = "glm-4v-flash"
    base_url: str = "https://open.bigmodel.cn/api/paas/v4"
    timeout: float = 90.0
    chat: Callable[[list[dict[str, Any]]], str] | None = None
    name: str = "glm"

    def extract(self, doc: LoadedDocument, doc_type: DocType) -> Extraction:
        prompt = build_prompt(doc_type)
        parts: list[dict[str, FieldCandidate]] = []
        for page in doc.images:
            content = [
                {"type": "text", "text": prompt},
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{page.mime};base64,{base64.b64encode(page.data).decode()}"},
                },
            ]
            text = self._complete([{"role": "user", "content": content}])
            parts.append(parse_model_json(text, doc_type, page=page.page_no))
        for page in doc.texts:
            text_input = f"{prompt}\n\n单据文本（第 {page.page_no} 页）：\n{page.text[:12000]}"
            text = self._complete([{"role": "user", "content": text_input}])
            parts.append(parse_model_json(text, doc_type, page=page.page_no))

        if not parts:
            raise ValueError("文档没有可抽取的内容")
        return Extraction(
            doc_type=doc_type,
            fields=merge_pages(parts),
            provider=self.name,
            page_count=doc.page_count,
        )

    def _complete(self, messages: list[dict[str, Any]]) -> str:
        if self.chat is not None:
            return self.chat(messages)
        return _post_chat(self.base_url, self.api_key, self.model, messages, self.timeout)


def _post_chat(base_url: str, api_key: str, model: str, messages: list[dict[str, Any]], timeout: float) -> str:
    payload = {"model": model, "messages": messages, "temperature": 0.0}
    request = urllib.request.Request(
        f"{base_url.rstrip('/')}/chat/completions",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:  # noqa: S310
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:200]
        raise RuntimeError(f"OCR 调用失败 HTTP {exc.code}: {detail}") from exc
    return data["choices"][0]["message"].get("content") or ""


def provider_from_env() -> Provider | None:
    key = os.environ.get("ZHIPU_API_KEY") or os.environ.get("GLM_API_KEY") or ""
    if not key:
        return None
    return GLMProvider(api_key=key, model=os.environ.get("OCR_MODEL", "glm-4v-flash"))


__all__ = [
    "FIELD_SCHEMA",
    "GLMProvider",
    "Provider",
    "ReplayProvider",
    "build_prompt",
    "merge_pages",
    "parse_model_json",
    "provider_from_env",
]
