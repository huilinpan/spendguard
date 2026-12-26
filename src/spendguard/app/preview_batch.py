"""One local procurement at a time. No provider, OCR, or binary document rendering."""
import io
import json
import secrets
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, Field

from ..ingest import sample
from ..ingest.loader import IngestError
from ..ingest.providers import FIELD_SCHEMA
from ..ingest.session import DraftSession
from ..ingest.types import DocType, Extraction, FieldCandidate
from . import ingest_api
from .demo_session import DemoSpace as Space

router = APIRouter(prefix="/api/preview", include_in_schema=False)
LIMIT = 3 * 1024 * 1024
NAMES = dict(zip(DocType, ("合同", "采购订单", "收货单", "发票", "付款申请"), strict=True))
LABELS = dict(contract_no="合同号", supplier_name="供应商", buyer_name="采购方", total_amount="总金额",
              tax_rate="税率", payment_terms="付款条件", signed_on="签订日期", effective_from="生效日期",
              effective_to="到期日期", po_no="订单号", created_on="下单日期", gr_no="收货单号",
              received_on="收货日期", invoice_no="发票号", seller_name="销售方", amount="价税合计",
              issued_on="开票日期", request_no="付款申请号", requested_amount="申请金额", submitted_on="申请日期")
ROWS = {"lines": ("sku", "qty_ordered", "qty_received", "qty_rejected"),
        "line_items": ("sku", "description", "quantity", "unit_price")}
HEADERS = {DocType.GOODS_RECEIPT: "货号 | 应收 | 实收 | 拒收（可空）",
           DocType.PURCHASE_ORDER: "货号 | 品名 | 数量 | 含税单价",
           DocType.INVOICE: "货号 | 品名 | 数量 | 不含税单价"}
SIGNATURES = {".pdf": b"%PDF-", ".jpg": b"\xff\xd8\xff", ".jpeg": b"\xff\xd8\xff",
              ".png": b"\x89PNG\r\n\x1a\n", ".docx": b"PK\x03\x04"}


class Item(BaseModel, extra="forbid"):
    doc_type: DocType
    filename: str = Field(min_length=1, max_length=180, pattern=r"^[^/\\\x00-\x1f]+$")
    content_b64: str = Field(min_length=1, max_length=4 * LIMIT // 3)


class Batch(BaseModel, extra="forbid"):
    files: list[Item] = Field(min_length=5, max_length=5)


def examples():
    for number, (kind, title) in enumerate(NAMES.items(), 1):
        lines = ["单据类型：" + title]
        for key, value in sample.DOCUMENTS[kind].items():
            if key in ROWS:
                lines.append("# 明细列依次为 " + HEADERS[kind])
                for row in json.loads(value):
                    lines.append("明细：" + " | ".join(row.get(k, "") for k in ROWS[key]).strip())
            else:
                lines.append(LABELS[key] + "：" + value)
        yield f"{number:02}-{title}.txt", ("\n".join(lines) + "\n").encode("utf-8")


@router.get("/templates.zip")
def templates():
    buf = io.BytesIO()
    with ZipFile(buf, "w", ZIP_DEFLATED) as archive:
        for filename, content in examples():
            archive.writestr(filename, content)
    return Response(buf.getvalue(), media_type="application/zip",
                    headers={"Content-Disposition": 'attachment; filename="SpendGuard-five.zip"'})


def parse_text(kind, text):
    lines = [s.strip() for s in text.splitlines() if s.strip() and not s.strip().startswith("#")]
    if not lines or not lines[0].startswith("单据类型"):
        return {}
    if lines[0].replace(":", "：").partition("：")[2].strip() != NAMES[kind]:
        raise IngestError("首行的单据类型与所选分类不一致，请更正分类。")
    keys = {label: key for key, label in LABELS.items() if key in FIELD_SCHEMA[kind]}
    if kind == DocType.CONTRACT:
        keys["付款条件"] = "payment_terms"
    values, rows = {}, []
    row_key = "lines" if kind == DocType.GOODS_RECEIPT else "line_items"
    for line in lines[1:]:
        name, sep, value = line.replace(":", "：", 1).partition("：")
        name, value = name.strip(), value.strip()
        if not sep or len(value) > 512:
            raise IngestError("请按模板填写，每行一个字段，内容不超过 512 字。")
        if name == "明细" and kind in HEADERS:
            parts = [part.strip() for part in value.split("|")]
            if len(parts) != 4 or len(rows) >= 100:
                raise IngestError("明细每行须有四列，用 | 分隔，最多 100 行。")
            rows.append({k: v for k, v in zip(ROWS[row_key], parts) if v})
        elif name not in keys or keys[name] in values:
            raise IngestError(f"字段「{name[:30]}」不在模板内或重复填写。")
        else:
            values[keys[name]] = value
    if rows:
        values[row_key] = json.dumps(rows, ensure_ascii=False)
    return {k: v for k, v in values.items() if v}


class Staging:
    def __init__(self):
        self.pending = []

    def create(self, **fields):
        draft = DraftSession(sid=secrets.token_urlsafe(16), **fields)
        self.pending.append(draft)
        return draft


def prepare(item, stage):
    kind = item.doc_type
    raw = ingest_api._decode(item.content_b64)
    suffix = Path(item.filename).suffix.lower()
    if not raw or len(raw) > LIMIT:
        raise IngestError("文件为空或超过 3 MB。")
    preview, values = "", {}
    if suffix == ".txt":
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError as err:
            raise IngestError("请将文本另存为 UTF-8。") from err
        if not text.strip() or "\x00" in text:
            raise IngestError("请提供非空的纯文本。")
        values = parse_text(kind, text)
        preview = text[:1500]
    elif suffix not in SIGNATURES or not raw.startswith(SIGNATURES[suffix]):
        raise IngestError("文件格式不支持或文件头与扩展名不符。")
    note = ("已按文本模板预填，请对照原文核实。" if values else
            "未提取字段，请打开原件对照填写。此模式不识别图片或文档正文。")
    extraction = Extraction(kind, {k: FieldCandidate(v, 1.0) for k, v in values.items()},
                            "template" if values else "manual", notes=(note,))
    response = ingest_api._draft_response(item.filename, raw, extraction, preview, store=stage)
    if kind == DocType.CONTRACT:
        response["terms"] = values.get("payment_terms", "")
    return response


@router.post("/batch")
def upload_batch(body: Batch, space: Space):
    if space.company or space.db.url:
        raise HTTPException(403, "批量演示仅支持演示访客。")
    if {f.doc_type for f in body.files} != set(DocType):
        raise IngestError("每类单据各需一份，请检查重复或缺少的类型。")
    stage, docs = Staging(), {}
    for item in body.files:
        try:
            docs[item.doc_type.value] = prepare(item, stage)
        except IngestError as exc:
            raise IngestError(f"{item.filename} · {exc}") from exc
    if len({d.source_hash for d in stage.pending}) != len(stage.pending):
        raise IngestError("有文件内容完全相同，请移除重复文件后补齐。")
    space.save_drafts(stage.pending)
    return {"documents": docs}
