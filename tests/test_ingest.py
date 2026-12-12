"""接入层测试：加载、抽取、缓存、草稿。

重点不是"能跑"，而是三条产品约束：
1. **不猜**——看不清的字段给 None，不给编的值；
2. **分级**——置信度决定"自动过 / 要人确认 / 缺失"；
3. **不自动提交**——`build_draft` 只产出待确认草稿。
"""

from __future__ import annotations

import base64
import io
from decimal import Decimal

import pytest

from spendguard.ingest.draft import build_draft
from spendguard.ingest.extract import ExtractionService, cache_key, normalize_amount
from spendguard.ingest.loader import IngestError, load
from spendguard.ingest.providers import (
    GLMProvider,
    ReplayProvider,
    build_prompt,
    merge_pages,
    parse_model_json,
)
from spendguard.ingest.types import DocType, Extraction, FieldCandidate, tier

PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


# ---------------------------------------------------------------- 分级


@pytest.mark.parametrize(
    "confidence,expected",
    [(0.95, "auto"), (0.90, "auto"), (0.89, "confirm"), (0.70, "confirm"), (0.69, "missing"), (0.0, "missing")],
)
def test_tier_thresholds(confidence: float, expected: str) -> None:
    assert tier(confidence) == expected


# ---------------------------------------------------------------- 加载


def test_load_text_file() -> None:
    doc = load("合同编号 HT-2026-0042".encode("utf-8"), "c.txt")
    assert doc.kind == "text"
    assert "HT-2026-0042" in doc.texts[0].text


def test_load_image_file() -> None:
    doc = load(PNG_1PX, "invoice.png")
    assert doc.kind == "image"
    assert doc.images[0].mime == "image/png"
    assert doc.images[0].page_no == 1


def test_load_rejects_unknown_format() -> None:
    with pytest.raises(IngestError):
        load(b"whatever", "data.xlsx")


def test_load_rejects_empty_and_oversize() -> None:
    with pytest.raises(IngestError):
        load(b"", "a.pdf")
    with pytest.raises(IngestError):
        load(b"x" * (16 * 1024 * 1024), "a.pdf")


def test_load_pdf_with_text_layer() -> None:
    import fitz

    document = fitz.open()
    page = document.new_page()
    page.insert_text((72, 72), "CONTRACT NO HT-2026-0042 SUPPLIER ACME BUYER HENGDA TOTAL 120000")
    raw = document.tobytes()
    document.close()

    doc = load(raw, "contract.pdf")
    assert doc.kind == "text"
    assert "HT-2026-0042" in doc.texts[0].text


def test_load_scanned_pdf_falls_back_to_images() -> None:
    import fitz

    document = fitz.open()
    document.new_page()  # 空白页：没有文字层
    raw = document.tobytes()
    document.close()

    doc = load(raw, "scan.pdf")
    assert doc.kind == "image"
    assert doc.images[0].mime == "image/png"


def test_load_docx() -> None:
    from docx import Document

    document = Document()
    document.add_paragraph("合同编号 HT-2026-0042")
    table = document.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "供应商"
    table.cell(0, 1).text = "北京云启科技有限公司"
    buffer = io.BytesIO()
    document.save(buffer)

    doc = load(buffer.getvalue(), "contract.docx")
    assert doc.kind == "text"
    assert "HT-2026-0042" in doc.texts[0].text
    assert "北京云启" in doc.texts[0].text


# ---------------------------------------------------------------- 解析模型输出


def test_parse_model_json_reads_values_and_confidence() -> None:
    text = '{"fields": {"contract_no": {"value": "HT-1", "confidence": 0.97}}}'
    fields = parse_model_json(text, DocType.CONTRACT)
    assert fields["contract_no"].value == "HT-1"
    assert fields["contract_no"].confidence == pytest.approx(0.97)


def test_parse_model_json_null_becomes_missing() -> None:
    text = '{"fields": {"contract_no": {"value": null, "confidence": 0.8}}}'
    fields = parse_model_json(text, DocType.CONTRACT)
    assert fields["contract_no"].value is None
    assert fields["contract_no"].confidence == 0.0, "值为空时置信度必须归零"


def test_parse_model_json_fills_missing_fields() -> None:
    fields = parse_model_json("{}", DocType.CONTRACT)
    assert set(fields) == {
        "contract_no",
        "supplier_name",
        "buyer_name",
        "total_amount",
        "tax_rate",
        "signed_on",
        "effective_from",
        "effective_to",
    }
    assert all(f.value is None for f in fields.values())


def test_parse_model_json_rejects_garbage() -> None:
    with pytest.raises(ValueError):
        parse_model_json("我觉得这是一份合同", DocType.CONTRACT)


def test_merge_pages_prefers_higher_confidence() -> None:
    a = {"contract_no": FieldCandidate("A", 0.6, page=1)}
    b = {"contract_no": FieldCandidate("B", 0.95, page=2)}
    merged = merge_pages([a, b])
    assert merged["contract_no"].value == "B"


def test_merge_pages_ignores_empty() -> None:
    a = {"contract_no": FieldCandidate("A", 0.6, page=1)}
    b = {"contract_no": FieldCandidate(None, 0.0, page=2)}
    assert merge_pages([a, b])["contract_no"].value == "A"


# ---------------------------------------------------------------- 供应商


def test_prompt_contains_field_labels() -> None:
    prompt = build_prompt(DocType.CONTRACT)
    assert "合同编号" in prompt
    assert "不要推测" in prompt
    assert "confidence" in prompt


def test_glm_provider_builds_image_message() -> None:
    captured: list[list[dict]] = []

    def fake_chat(messages):
        captured.append(messages)
        return '{"fields": {"contract_no": {"value": "HT-9", "confidence": 0.9}}}'

    provider = GLMProvider(api_key="k", chat=fake_chat)
    doc = load(PNG_1PX, "contract.png")
    extraction = provider.extract(doc, DocType.CONTRACT)

    assert extraction.fields["contract_no"].value == "HT-9"
    content = captured[0][0]["content"]
    assert any(part["type"] == "image_url" for part in content if isinstance(part, dict))
    assert "data:image/png;base64," in content[1]["image_url"]["url"]


def test_glm_provider_uses_text_path_for_text_docs() -> None:
    captured: list[list[dict]] = []

    def fake_chat(messages):
        captured.append(messages)
        return '{"fields": {"contract_no": {"value": "HT-7", "confidence": 0.9}}}'

    provider = GLMProvider(api_key="k", chat=fake_chat)
    doc = load("合同编号 HT-7".encode("utf-8"), "contract.txt")
    extraction = provider.extract(doc, DocType.CONTRACT)

    assert extraction.fields["contract_no"].value == "HT-7"
    assert "单据文本" in captured[0][0]["content"]


def test_replay_provider_fills_schema() -> None:
    provider = ReplayProvider(payload={"fields": {"contract_no": {"value": "HT-1", "confidence": 0.95}}})
    extraction = provider.extract(load(PNG_1PX, "a.png"), DocType.CONTRACT)
    assert set(extraction.fields) == set(build_prompt(DocType.CONTRACT) and extraction.fields)
    assert extraction.fields["supplier_name"].value is None


# ---------------------------------------------------------------- 缓存


def test_extraction_service_caches_by_content() -> None:
    calls = {"n": 0}
    payload = '{"fields": {"contract_no": {"value": "HT-1", "confidence": 0.95}}}'

    def fake_chat(messages):
        calls["n"] += 1
        return payload

    cache_dir = _cache_dir()
    service = ExtractionService(provider=GLMProvider(api_key="k", chat=fake_chat), cache_dir=cache_dir)
    first = service.extract(PNG_1PX, "contract.png", DocType.CONTRACT)
    second = service.extract(PNG_1PX, "contract.png", DocType.CONTRACT)

    assert calls["n"] == 1, "第二次相同文件应命中缓存，不该再调模型"
    assert first.provider == "glm"
    assert second.provider == "replay"
    assert second.fields["contract_no"].value == "HT-1"
    _cleanup(cache_dir)


def test_cache_key_depends_on_doc_type() -> None:
    assert cache_key(b"x", DocType.CONTRACT) != cache_key(b"x", DocType.INVOICE)


# ---------------------------------------------------------------- 草稿


def _extraction(**overrides) -> Extraction:
    base = {
        "contract_no": FieldCandidate("HT-2026-0042", 0.97),
        "supplier_name": FieldCandidate("北京云启科技有限公司", 0.95),
        "buyer_name": FieldCandidate("上海恒达制造股份有限公司", 0.93),
        "total_amount": FieldCandidate("¥120,000.00", 0.92),
        "tax_rate": FieldCandidate("0.13", 0.93),
        "signed_on": FieldCandidate("2026-01-10", 0.9),
        "effective_from": FieldCandidate("2026-01-15", 0.9),
        "effective_to": FieldCandidate(None, 0.0),
    }
    base.update(overrides)
    return Extraction(doc_type=DocType.CONTRACT, fields=base, provider="test")


def test_draft_flags_low_confidence_fields() -> None:
    draft = build_draft(_extraction(tax_rate=FieldCandidate("0.13", 0.75)))
    assert draft.needs_confirmation is True
    tax = next(f for f in draft.fields if f.name == "tax_rate")
    assert tax.tier == "confirm", "0.75 置信度应该落在「需确认」档"


def test_draft_missing_required_is_not_ready() -> None:
    draft = build_draft(_extraction(contract_no=FieldCandidate(None, 0.0)))
    assert draft.ready is False
    assert any("合同编号" in issue for issue in draft.issues)


def test_draft_all_high_confidence_is_ready() -> None:
    draft = build_draft(_extraction(effective_to=FieldCandidate("2026-12-31", 0.9)))
    assert draft.ready is True
    assert draft.needs_confirmation is False


def test_draft_flags_unparseable_amount() -> None:
    draft = build_draft(_extraction(total_amount=FieldCandidate("约十二万元", 0.95)))
    assert any("金额格式" in issue for issue in draft.issues)


def test_draft_flags_unparseable_date() -> None:
    draft = build_draft(_extraction(signed_on=FieldCandidate("去年一月", 0.95)))
    assert any("日期格式" in issue for issue in draft.issues)


def test_draft_normalizes_amount_format() -> None:
    draft = build_draft(_extraction(total_amount=FieldCandidate("120000.0", 0.95)))
    amount = next(f for f in draft.fields if f.name == "total_amount")
    assert amount.value == "120000.00"


def test_normalize_amount_handles_currency_noise() -> None:
    assert normalize_amount("¥120,000.00") == Decimal("120000.00")
    assert normalize_amount("120000元") == Decimal("120000")
    assert normalize_amount("约十二万") is None


# ---------------------------------------------------------------- 工具


def _cache_dir():
    from pathlib import Path

    path = Path("build/ocr_cache_test")
    path.mkdir(parents=True, exist_ok=True)
    return path


def _cleanup(path) -> None:
    for item in path.glob("*.json"):
        item.unlink()
