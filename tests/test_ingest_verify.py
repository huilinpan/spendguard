"""原文校验测试：置信度不能只由模型说了算。"""

from __future__ import annotations

import pytest

from spendguard.ingest.draft import build_draft
from spendguard.ingest.extract import ExtractionService
from spendguard.ingest.providers import GLMProvider
from spendguard.ingest.types import DocType, Extraction, FieldCandidate, PageText
from spendguard.ingest.verify import DOWNGRADE_TO, downgraded_fields, verify_against_source

SOURCE = PageText(
    text=(
        "设备采购合同\n"
        "合同编号：HT-2026-0042\n"
        "甲方（采购方）：上海恒达制造股份有限公司\n"
        "乙方（供应商）：北京云启科技有限公司\n"
        "合同总金额：人民币 120,000.00 元\n"
        "增值税税率：13%\n"
        "签订日期：2026年1月10日\n"
        "生效日期：2026年1月15日\n"
    ),
    page_no=1,
)


def _extraction(**overrides) -> Extraction:
    fields = {
        "contract_no": FieldCandidate("HT-2026-0042", 1.0),
        "supplier_name": FieldCandidate("北京云启科技有限公司", 1.0),
        "buyer_name": FieldCandidate("上海恒达制造股份有限公司", 1.0),
        "total_amount": FieldCandidate("120000.00", 1.0),
        "tax_rate": FieldCandidate("0.13", 1.0),
        "signed_on": FieldCandidate("2026-01-10", 1.0),
        "effective_from": FieldCandidate("2026-01-15", 1.0),
        "effective_to": FieldCandidate(None, 0.0),
    }
    fields.update(overrides)
    return Extraction(doc_type=DocType.CONTRACT, fields=fields, provider="test")


# ---------------------------------------------------------------- 能对上的


def test_value_found_in_source_keeps_confidence() -> None:
    extraction, notes = verify_against_source(_extraction(), [SOURCE])
    assert extraction.fields["contract_no"].confidence == pytest.approx(1.0)
    assert extraction.fields["supplier_name"].confidence == pytest.approx(1.0)
    assert not downgraded_fields(extraction)


def test_amount_with_thousands_separator_matches() -> None:
    extraction, _ = verify_against_source(_extraction(total_amount=FieldCandidate("120,000.00", 1.0)), [SOURCE])
    assert extraction.fields["total_amount"].confidence == pytest.approx(1.0)


def test_date_in_chinese_format_matches() -> None:
    extraction, _ = verify_against_source(_extraction(signed_on=FieldCandidate("2026-01-10", 1.0)), [SOURCE])
    assert extraction.fields["signed_on"].confidence == pytest.approx(1.0)


# ---------------------------------------------------------------- 对不上的


def test_value_not_in_source_is_downgraded() -> None:
    extraction, notes = verify_against_source(
        _extraction(buyer_name=FieldCandidate("上海某某贸易有限公司", 1.0)), [SOURCE]
    )
    field = extraction.fields["buyer_name"]
    assert field.confidence == pytest.approx(DOWNGRADE_TO)
    assert field.raw is not None and field.raw.startswith("not_in_source:")
    assert notes and "未在原文中找到" in notes[0]


def test_wrong_amount_is_downgraded() -> None:
    extraction, _ = verify_against_source(_extraction(total_amount=FieldCandidate("1200000.00", 1.0)), [SOURCE])
    assert extraction.fields["total_amount"].confidence == pytest.approx(DOWNGRADE_TO)


def test_only_wrong_field_is_downgraded() -> None:
    extraction, _ = verify_against_source(_extraction(tax_rate=FieldCandidate("0.09", 1.0)), [SOURCE])
    assert downgraded_fields(extraction) == ("tax_rate",)
    assert extraction.fields["contract_no"].confidence == pytest.approx(1.0)


def test_one_percent_is_not_found_inside_thirteen_percent_or_document_id():
    extraction, _ = verify_against_source(_extraction(tax_rate=FieldCandidate("1%", 1.0, page=1)), [SOURCE])
    assert extraction.fields["tax_rate"].page is None
    assert "tax_rate" in downgraded_fields(extraction)


def test_ambiguous_source_page_cannot_be_guessed():
    extraction, _ = verify_against_source(_extraction(), [SOURCE, PageText(text=SOURCE.text, page_no=2)])
    assert extraction.fields["contract_no"].page is None


def test_notes_are_appended_not_replaced() -> None:
    import dataclasses

    original = dataclasses.replace(_extraction(), notes=("已有说明",))
    extraction, _ = verify_against_source(original, [SOURCE])
    assert extraction.notes[0] == "已有说明"


# ---------------------------------------------------------------- 无法校验


def test_no_source_text_skips_with_note() -> None:
    extraction, notes = verify_against_source(_extraction(), [])
    assert notes and "跳过原文校验" in notes[0]
    assert extraction.fields["contract_no"].confidence == pytest.approx(1.0)


def test_empty_source_skips() -> None:
    extraction, notes = verify_against_source(_extraction(), [PageText(text="   ", page_no=1)])
    assert notes and "跳过原文校验" in notes[0]


# ---------------------------------------------------------------- 与服务集成


def test_service_applies_verification(tmp_path=None) -> None:
    from pathlib import Path

    cache_dir = Path("build/ocr_cache_verify")
    cache_dir.mkdir(parents=True, exist_ok=True)
    for item in cache_dir.glob("*.json"):
        item.unlink()

    def fake_chat(messages):
        return (
            '{"fields": {'
            '"contract_no": {"value": "HT-2026-0042", "confidence": 1.0}, '
            '"buyer_name": {"value": "编出来的公司", "confidence": 1.0}'
            "}}"
        )

    service = ExtractionService(
        provider=GLMProvider(api_key="k", chat=fake_chat), cache_dir=cache_dir
    )
    extraction = service.extract(SOURCE.text.encode("utf-8"), "c.txt", DocType.CONTRACT)

    assert extraction.fields["contract_no"].confidence == pytest.approx(1.0)
    assert extraction.fields["buyer_name"].confidence == pytest.approx(DOWNGRADE_TO)
    for item in cache_dir.glob("*.json"):
        item.unlink()


def test_replay_keeps_downgraded_confidence() -> None:
    from pathlib import Path

    cache_dir = Path("build/ocr_cache_verify2")
    cache_dir.mkdir(parents=True, exist_ok=True)
    for item in cache_dir.glob("*.json"):
        item.unlink()

    def fake_chat(messages):
        return '{"fields": {"buyer_name": {"value": "编出来的公司", "confidence": 1.0}}}'

    service = ExtractionService(provider=GLMProvider(api_key="k", chat=fake_chat), cache_dir=cache_dir)
    service.extract(SOURCE.text.encode("utf-8"), "c.txt", DocType.CONTRACT)
    second = service.extract(SOURCE.text.encode("utf-8"), "c.txt", DocType.CONTRACT)

    assert second.provider == "replay"
    assert second.fields["buyer_name"].confidence == pytest.approx(DOWNGRADE_TO)
    for item in cache_dir.glob("*.json"):
        item.unlink()


def test_draft_marks_downgraded_field_as_confirm() -> None:
    extraction, _ = verify_against_source(_extraction(tax_rate=FieldCandidate("0.09", 1.0)), [SOURCE])
    draft = build_draft(extraction)
    tax = next(f for f in draft.fields if f.name == "tax_rate")
    assert tax.tier == "confirm"
    assert draft.needs_confirmation is True
