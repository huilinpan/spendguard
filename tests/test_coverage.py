"""规则范围、离线演示和真实文件格式回归。"""
import base64
import io
from datetime import date

import pymupdf as fitz
import pytest
from docx import Document

from spendguard.agent import narrate, run_case
from spendguard.app import ingest_api as api
from spendguard.contracts import History, Money
from spendguard.ingest import sample
from spendguard.ingest.loader import IngestError, load
from spendguard.ingest.session import SessionStore
from spendguard.ingest.types import DocType, Extraction
from spendguard.match.anomaly import EXCEPTION_CODES
from spendguard.match.engine import DETECTORS
from spendguard.testing.factories import make_contract, make_document_set, make_invoice, make_payment, paid


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(api, "STORE", SessionStore())
    monkeypatch.setattr(api, "_provider", lambda: None)
    monkeypatch.setattr("spendguard.ingest.extract.CACHE_DIR", tmp_path / "cache")


def checks(ds, history=None):
    return {c.code: c for c in run_case(ds, history).coverage}


def test_one_row_per_business_rule():
    result = run_case(make_document_set())
    assert set(DETECTORS) == set(EXCEPTION_CODES)
    assert len(result.coverage) == len(EXCEPTION_CODES) == 15
    assert {c.code for c in result.coverage} == {c.value for c in EXCEPTION_CODES}
    assert all(c.title in result.report for c in result.coverage)


def test_normal_is_not_blanket_approval():
    ds = make_document_set(contract=make_contract(tax_rate=None))
    result = run_case(ds, History())
    assert result.can_pay
    assert checks(ds)["tax_rate_mismatch"].status == "needs_data"
    assert checks(ds)["payee_mismatch"].status == "needs_data"
    assert "补齐资料" in result.report and "可直接通过" not in result.report
    assert "补齐资料" in narrate(result).text and "全部通过" not in narrate(result).text


@pytest.mark.parametrize("required", [True, False])
def test_receipt_absence_depends_on_terms(required):
    rows = checks(make_document_set(goods_receipt=None, contract=make_contract(requires_acceptance=required)))
    assert rows["missing_acceptance"].status == ("checked" if required else "not_applicable")
    assert rows["missing_acceptance"].hit is required
    assert rows["qty_mismatch"].status == ("needs_data" if required else "not_applicable")
    assert rows["time_order_violation"].status == ("partial" if required else "checked")


def test_missing_invoice_lines_only_skips_invoice_quantity():
    ds = make_document_set(invoice=make_invoice(line_items=()))
    row = checks(ds, History())["qty_mismatch"]
    assert row.status == "partial" and "开票数量" in row.reason


def test_missing_terms_keeps_zero_due_block():
    ds = make_document_set(contract=make_contract(payment_terms=()))
    row = checks(ds, History())["payment_term_violation"]
    assert row.hit and row.status == "partial" and "零" in row.reason


def test_history_absent_and_checked_empty_differ():
    ds = make_document_set(payment_request=make_payment(requested_amount=Money.of("100")))
    unavailable = checks(ds, History(available=False))
    empty = checks(ds, History())
    for code in ("payment_term_violation", "cumulative_over_contract", "split_payment"):
        assert unavailable[code].status == "needs_data"
        assert empty[code].status == "checked"
    assert unavailable["duplicate_payment"].status == "partial"
    assert empty["duplicate_payment"].status == "checked"


def test_partial_check_can_hit():
    ds = make_document_set(payment_request=make_payment(invoice_nos=make_payment().invoice_nos * 2))
    row = checks(ds, History(available=False))["duplicate_payment"]
    assert row.status == "partial" and row.hit


def test_conflicting_ledger_and_missing_supplier():
    ds = make_document_set(payment_request=make_payment(requested_amount=Money.of("100")))
    rec = paid("INV-H", "10", on=ds.as_of).model_copy(update={"request_no": "REQ-H"})
    rows = checks(ds, History(records=(rec,)))
    assert rows["split_payment"].status == "partial"
    rows = checks(ds, History(records=(rec, rec.model_copy(update={"amount": Money.of("11")}))))
    assert "冲突" in rows["payment_term_violation"].reason


def confirmed_sample():
    drafts = api.sample_bundle()["documents"]
    ids = {name: item["session_id"] for name, item in drafts.items()}
    for sid in ids.values():
        api.confirm_document(sid, {})
    return ids


def test_offline_demo_is_editable_and_not_ocr(monkeypatch):
    monkeypatch.setattr(api, "_provider", lambda: pytest.fail("不应连接模型"))
    ids = confirmed_sample()
    day = date.fromisoformat(sample.AS_OF)
    result = api.audit_bundle(ids, as_of=day)
    assert result["mode"] == "sample" and "虚构" in result["report"]
    assert set(result["actual"]) == {"qty_mismatch", "data_invalid"}
    assert {c["code"] for c in result["coverage"] if c["hit"]} == {"qty_mismatch"}
    api.confirm_document(ids["goods_receipt"], {"lines": '[{"sku":"A01","qty_ordered":"10","qty_received":"10"}]'})
    result = api.audit_bundle(ids, as_of=day)
    assert result["actual"] == ["data_invalid"] and not result["can_pay"]
    assert result["sources"]["goods_receipt"]["revision"] == 2


def test_unmatched_order_skips_all_rules():
    ids = confirmed_sample()
    api.confirm_document(ids["goods_receipt"], {"po_no": "OTHER"})
    result = api.audit_bundle(ids, as_of=date.fromisoformat(sample.AS_OF))
    assert result["steps"] == ["compose"]
    assert len(result["coverage"]) == 15 and all(c["status"] == "not_run" for c in result["coverage"])
    assert "未检查" in result["report"]


def upload(name, data, kind="contract"):
    return api.extract_document(name, base64.b64encode(data).decode(), kind)


def test_sample_cannot_mix_with_uploads():
    ids = confirmed_sample()
    ids["contract"] = upload("real.txt", b"manual")["session_id"]
    api.confirm_document(ids["contract"], sample.DOCUMENTS[DocType.CONTRACT])
    with pytest.raises(IngestError, match="混用"):
        api.audit_bundle(ids)


def pdf(count=5, *, scan=False):
    with fitz.open() as doc:
        for i in range(1, count + 1):
            page = doc.new_page(width=320, height=140)
            if not scan:
                page.insert_text((15, 30), f"Fictional sample for upload verification PAGE-{i}")
        return doc.tobytes()


@pytest.mark.parametrize("scan", [True, False])
def test_limit_applies_to_scanned_and_text_pdf(scan):
    content = pdf(scan=scan)
    document = load(content, "test.pdf")
    assert document.total_pages == 5 and document.page_count == 4
    assert document.kind == ("image" if scan else "text")
    data = upload("test.pdf", content)
    assert "第 5 页起未读取" in data["read_warning"]
    assert "PAGE-5" not in data["source_preview"]
    if not scan:
        assert "PAGE-4" in data["source_preview"]
    assert not upload("four.pdf", pdf(4))["read_warning"]


def test_pdf_warning_survives_cache_and_report(monkeypatch):
    calls = []

    class Fake:
        def extract(self, doc, doc_type):
            calls.append(doc.page_count)
            return Extraction(doc_type, {}, "fake")

    monkeypatch.setattr(api, "_provider", Fake)
    content = pdf()
    upload("first.pdf", content)
    cached = upload("second.pdf", content)
    assert calls == [4] and cached["read_warning"]
    ids = {}
    for kind, values in sample.DOCUMENTS.items():
        item = cached if kind == DocType.CONTRACT else upload("draft.txt", b"example", kind.value)
        ids[kind.value] = item["session_id"]
        api.confirm_document(item["session_id"], values)
    result = api.audit_bundle(ids, as_of=date.fromisoformat(sample.AS_OF))
    assert "第 5 页起未读取" in result["report"]
    assert any("second.pdf" in w for w in result["warnings"])


def test_manual_docx_and_png_have_no_guessed_values(tmp_path):
    doc = Document()
    doc.add_paragraph("DEMO-P01")
    doc.add_table(rows=1, cols=1).cell(0, 0).text = "A01"
    buf = io.BytesIO()
    doc.save(buf)
    word = upload("sample.docx", buf.getvalue())
    assert "DEMO-P01" in word["source_preview"] and "A01" in word["source_preview"]
    with fitz.open() as image:
        png = image.new_page(width=10, height=10).get_pixmap().tobytes("png")
    for item in (word, upload("sample.png", png)):
        assert item["provider"] == "manual" and not item["draft"]["ready"]
        assert not any(f["value"] for f in item["draft"]["fields"])
        with pytest.raises(IngestError):
            api.confirm_document(item["session_id"], {})
    assert not (tmp_path / "cache").exists()
