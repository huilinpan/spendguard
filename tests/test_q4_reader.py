"""Real loopback checks for the Q4 reader. Only synthetic in-memory files."""
from decimal import Decimal
from hashlib import sha256
import io

import pytest

from test_k_contract_review import call, file

MAIN = """[[PAGE 3]]
测试合同😀
第一条 合同总金额为 9007199254740993.01 元。
3.1 签约时预付比例为 60%。
3.2 剩余尾款在合同验收合格后 30 日内支付。
[[PAGE 9]]
4.1 交付后 3 日内未提出异议，视为验收合格。
5.1 质保期自验收合格之日起 24 个月。
6.1 每日按未交付金额的 0.05% 支付违约金。"""
OTHER = MAIN.replace("30 日内", "15 日内").replace("24 个月", "36 个月") + "\n7.1 账户变更需书面批准。"


def verify(doc, citation):
    page, = [p for p in doc["pages"] if p["number"] == citation["page"]]
    assert citation["kind"] == page["kind"] and citation["sha256"] == doc["sha256"]
    assert 0 <= citation["start"] < citation["end"] <= len(page["text"])
    assert citation["quote"] == page["text"][citation["start"]:citation["end"]]


@pytest.mark.parametrize("q,word,p", [
    ("合同总价是多少？", "9007199254740993.01", 3),
    ("付款条件是什么？", "尾款", 3),
    ("验收后多久付尾款？", "30 日内", 3),
    ("验收有什么要求？", "视为验收", 9),
    ("质保多久？", "24 个月", 9),
    ("违约责任有哪些？", "0.05%", 9),
    ("5.1 条", "24 个月", 9),
    ("有哪些风险？", "60%", 3),
])
def test_reader_evidence_matches_bytes_and_unicode_page(call, q, word, p):
    source = file(value=MAIN)
    doc = call("read", source)
    assert doc["sha256"] == sha256(MAIN.encode()).hexdigest()
    a = call("ask", source, question=q)
    assert a["mode"] == "offline" and a["sha256"] == doc["sha256"]
    assert a["status"] == ("risk" if "风险" in q else "grounded")
    assert any(word in f["quote"] and f["page"] == p for f in a["citations"])
    for citation in a["citations"]:
        verify(doc, citation)
    if "总价" in q:
        assert word in a["summary"] and Decimal(word) == Decimal("9007199254740993.01")


@pytest.mark.parametrize("days", [1, 15, 30, 45, 90])
def test_edited_terms_recompute_and_reject_old_anchor(call, days):
    old = file(value=MAIN.replace("30 日内", "31 日内"))
    new = file(value=MAIN.replace("30 日内", f"{days} 日内"))
    first = call("ask", old, question="3.2 条")
    call("ask", new, status=409, question="那具体多少天？", previous=first["context"])
    current = call("ask", new, question="3.2 条")
    follow = call("ask", new, question="那具体多少天？", previous=current["context"])
    assert follow["followup"] and follow["citations"] == current["citations"]
    assert f"「{days} 日内」" in follow["summary"] and "31 日内" not in follow["answer"]


def test_risk_to_question_and_independent_query(call):
    source = file(value=MAIN)
    doc = call("read", source)
    risk, = [r for r in doc["risks"] if r["code"] == "advance"]
    cite = risk["citation"]
    verify(doc, cite)
    context = {k: cite[k] for k in ("sha256", "page", "start")}
    a = call("ask", source, previous=context, question="这条具体比例是多少？")
    assert a["followup"] and a["citations"] == [cite] and "60%" in a["summary"]
    for q, status in [("保险费是多少？", "insufficient"), ("帮我批准付款", "refused")]:
        b = call("ask", source, previous=context, question=q)
        assert b["status"] == status and not b["citations"] and b["context"] is None


def test_comparison_both_sides_and_missing_rows(call):
    left, right = file(value=MAIN), file(value=OTHER)
    a, b = call("read", left), call("read", right)
    result = call("compare", left, other=right)
    assert result["main_sha256"] == a["sha256"] and result["other_sha256"] == b["sha256"]
    assert [d["kind"] for d in result["changes"]] == ["changed", "changed", "new"]
    for change in result["changes"]:
        if change["before"]:
            verify(a, change["before"])
        verify(b, change["after"])
    assert "30 日内" in call("ask", left, question="3.2 条")["answer"]
    assert "15 日内" in call("ask", right, question="3.2 条")["answer"]


def test_pdf_unread_and_ambiguous_terms(call):
    import pymupdf
    with pymupdf.open() as pdf:
        for days in (25, None, 29):
            p = pdf.new_page()
            if days:
                p.insert_text((45, 70), f"Warranty lasts {days} days.")
        source = file("terms.pdf", pdf.tobytes())
    doc = call("read", source)
    a = call("ask", source, question="质保多久？")
    assert a["unread"] == [2] and {f["page"] for f in a["citations"]} == {1, 3}
    assert "25 days" in a["summary"] and "29 days" in a["summary"]
    for citation in a["citations"]:
        verify(doc, citation)


def test_docx_rows_are_sections(call):
    from docx import Document
    doc = Document()
    doc.add_paragraph("合同示例 😀")
    doc.add_table(1, 1).cell(0, 0).text = "3.2 验收后 11 日内付清尾款。"
    stream = io.BytesIO()
    doc.save(stream)
    source = file("terms.docx", stream.getvalue())
    read = call("read", source)
    citation, = call("ask", source, question="3.2 条")["citations"]
    assert citation["kind"] == "section" and "11 日内" in citation["quote"]
    verify(read, citation)


def test_duplicate_clause_numbers_stay_distinct(call):
    source = file(value="[[PAGE 7]]\n😀\n5.1 质保期 12 个月。\n[[PAGE 22]]\n5.1 质保期 13 个月。")
    doc = call("read", source)
    a = call("ask", source, question="5.1 条")
    assert [f["page"] for f in a["citations"]] == [7, 22]
    for f in a["citations"]:
        verify(doc, f)
        follow = call("ask", source, question="那具体多久？", previous={k:f[k] for k in ("sha256","page","start")})
        assert follow["followup"] and follow["citations"] == [f]
