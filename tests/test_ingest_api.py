"""上传链路测试：抽取 → 确认 → 五单组装 → 审核，以及会话管理。"""

from __future__ import annotations

import base64
import hashlib
import json
import time
from datetime import date
from decimal import Decimal

import pytest

from spendguard.app import ingest_api
from spendguard.contracts import History
from spendguard.testing.factories import make_history, paid
from spendguard.ingest.compose import ComposeError, audit_composed, compose_document_set, compose_from_documents
from spendguard.ingest.loader import IngestError
from spendguard.ingest.session import STORE, SessionNotFound, SessionStore
from spendguard.ingest.types import DocType, Extraction, FieldCandidate

TEXT = (
    "合同编号：HT-2026-0901\n"
    "甲方（采购方）：上海恒达制造股份有限公司\n"
    "乙方（供应商）：北京云启科技有限公司\n"
    "合同总金额：人民币 120,000.00 元\n"
    "增值税税率：13%\n"
    "签订日期：2026年1月10日\n"
    "生效日期：2026年1月15日\n"
    "到期日期：2026年12月31日\n"
)

VALUES = {
    "contract_no": "HT-2026-0901",
    "supplier_name": "北京云启科技有限公司",
    "buyer_name": "上海恒达制造股份有限公司",
    "total_amount": "120000.00",
    "tax_rate": "0.13",
    "signed_on": "2026-01-10",
    "effective_from": "2026-01-15",
    "effective_to": "2026-12-31",
}

DOC_VALUES: dict[DocType, dict[str, str]] = {
    DocType.CONTRACT: {**VALUES, "payment_terms": "验收后全额"},
    DocType.PURCHASE_ORDER: {
        "po_no": "PO-2026-0107", "total_amount": "120000.00", "created_on": "2026-01-20",
        "supplier_name": VALUES["supplier_name"], "buyer_name": VALUES["buyer_name"],
        "contract_no": VALUES["contract_no"],
        "line_items": '[{"sku":"A","quantity":"10","unit_price":"12000"}]',
    },
    DocType.GOODS_RECEIPT: {
        "gr_no": "GR-2026-0088", "received_on": "2026-01-25", "po_no": "PO-2026-0107",
        "lines": '[{"sku":"A","qty_ordered":"10","qty_received":"10"}]',
    },
    DocType.INVOICE: {
        "invoice_no": "INV-2026-0007", "amount": "120000.00", "tax_rate": "0.13", "issued_on": "2026-01-26",
        "seller_name": VALUES["supplier_name"], "buyer_name": VALUES["buyer_name"], "po_no": "PO-2026-0107",
        "line_items": '[{"sku":"A","quantity":"10","unit_price":"10619.47"}]',
    },
    DocType.PAYMENT_REQUEST: {
        "request_no": "PAY-2026-0231", "requested_amount": "120000.00", "submitted_on": "2026-01-27",
        "invoice_no": "INV-2026-0007", "contract_no": VALUES["contract_no"],
    },
}


class _StubProvider:
    name = "stub"

    def extract(self, doc, doc_type):  # noqa: ANN001
        fields = {
            "contract_no": FieldCandidate("HT-2026-0901", 0.99),
            "supplier_name": FieldCandidate("北京云启科技有限公司", 0.98),
            "buyer_name": FieldCandidate("上海某某贸易有限公司", 1.0),  # 原文里没有这家，应被降级
            "total_amount": FieldCandidate("120000.00", 0.97),
            "tax_rate": FieldCandidate("0.13", 0.95),
            "signed_on": FieldCandidate("2026-01-10", 0.96),
            "effective_from": FieldCandidate("2026-01-15", 0.96),
            "effective_to": FieldCandidate("2026-12-31", 0.95),
        }
        return Extraction(doc_type=doc_type, fields=fields, provider=self.name, page_count=1)


@pytest.fixture()
def stub_provider(monkeypatch):
    monkeypatch.setattr(ingest_api, "_provider", lambda: _StubProvider())
    return _StubProvider()


@pytest.fixture(autouse=True)
def _isolated_cache(monkeypatch):
    """每个测试独立缓存目录——否则测试之间会互相命中缓存，出现顺序依赖。"""
    import shutil
    import uuid
    from pathlib import Path

    cache = Path("build/ocr_cache_test") / uuid.uuid4().hex
    cache.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("spendguard.ingest.extract.CACHE_DIR", cache)
    yield
    shutil.rmtree(cache, ignore_errors=True)


def _seed(doc_type: DocType, values: dict[str, str]) -> str:
    """直接造一个已抽取的会话，省去 OCR（组合与校验才是测试重点）。"""
    extraction = Extraction(
        doc_type=doc_type,
        fields={k: FieldCandidate(v, 0.99) for k, v in values.items()},
        provider="stub",
    )
    digest = hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()
    return STORE.create(doc_type=doc_type, filename=f"{doc_type.value}.txt", source_hash=digest, extraction=extraction).sid


def _confirmed_bundle(**overrides) -> dict[str, str]:
    sessions: dict[str, str] = {}
    for doc_type, values in DOC_VALUES.items():
        values = {**values, **overrides.get(doc_type, {})}
        sid = _seed(doc_type, values)
        ingest_api.confirm_document(sid, values)
        sessions[doc_type.value] = sid
    return sessions


# ---------------------------------------------------------------- 会话


def test_session_store_create_and_get() -> None:
    store = SessionStore()
    extraction = Extraction(doc_type=DocType.CONTRACT, fields={}, provider="t")
    session = store.create(doc_type=DocType.CONTRACT, filename="a.pdf", source_hash="x", extraction=extraction)
    assert store.get(session.sid).filename == "a.pdf"


def test_session_store_expires() -> None:
    store = SessionStore(ttl_seconds=0)
    extraction = Extraction(doc_type=DocType.CONTRACT, fields={}, provider="t")
    session = store.create(doc_type=DocType.CONTRACT, filename="a.pdf", source_hash="x", extraction=extraction)
    time.sleep(0.01)
    with pytest.raises(SessionNotFound):
        store.get(session.sid)


def test_session_store_evicts_oldest_when_full() -> None:
    store = SessionStore(max_items=2)
    extraction = Extraction(doc_type=DocType.CONTRACT, fields={}, provider="t")
    first = store.create(doc_type=DocType.CONTRACT, filename="1", source_hash="x", extraction=extraction)
    store.create(doc_type=DocType.CONTRACT, filename="2", source_hash="x", extraction=extraction)
    store.create(doc_type=DocType.CONTRACT, filename="3", source_hash="x", extraction=extraction)
    with pytest.raises(SessionNotFound):
        store.get(first.sid)


# ---------------------------------------------------------------- 抽取


def test_extract_document_returns_draft(stub_provider) -> None:
    content = base64.b64encode(TEXT.encode("utf-8")).decode()
    data = ingest_api.extract_document("c.txt", content, "contract")
    assert data["session_id"]
    assert data["draft"]["fields"]
    assert any(f["name"] == "contract_no" and f["tier"] == "auto" for f in data["draft"]["fields"])
    assert data["source_preview"].startswith("合同编号")


def test_extract_document_downgrades_unverified_field(stub_provider) -> None:
    content = base64.b64encode(TEXT.encode("utf-8")).decode()
    data = ingest_api.extract_document("c.txt", content, "contract")
    assert "buyer_name" in data["downgraded"]


def test_extract_document_rejects_bad_base64(stub_provider) -> None:
    with pytest.raises(IngestError):
        ingest_api.extract_document("c.txt", "!!!not-base64!!!", "contract")


def test_extract_document_rejects_unknown_type(stub_provider) -> None:
    with pytest.raises(IngestError):
        ingest_api.extract_document("c.txt", base64.b64encode(b"x").decode(), "payroll")


# ---------------------------------------------------------------- 确认


def test_confirm_contract_returns_summary(stub_provider) -> None:
    sid = _seed(DocType.CONTRACT, VALUES)
    summary = ingest_api.confirm_document(sid, VALUES)
    assert summary["ok"] is True
    assert summary["contract_no"] == "HT-2026-0901"
    assert summary["doc_type"] == "contract"


def test_confirm_with_missing_required_fails(stub_provider) -> None:
    sid = _seed(DocType.CONTRACT, VALUES)
    bad = dict(VALUES, contract_no="")
    with pytest.raises(ComposeError):
        ingest_api.confirm_document(sid, bad)


def test_get_session_reports_state(stub_provider) -> None:
    sid = _seed(DocType.CONTRACT, VALUES)
    assert ingest_api.get_session(sid)["confirmed"] is False
    ingest_api.confirm_document(sid, VALUES)
    assert ingest_api.get_session(sid)["confirmed"] is True


# ---------------------------------------------------------------- 五单组装


def test_bundle_audit_clean(stub_provider) -> None:
    sessions = _confirmed_bundle()
    result = ingest_api.audit_bundle(sessions, history=History())
    assert result["can_pay"] is True
    assert result["disposition"] == "pass"
    assert result["warnings"], "必须提示五单来自上传"


def test_bundle_without_ledger_needs_review(stub_provider) -> None:
    result = ingest_api.audit_bundle(_confirmed_bundle())
    assert result["can_pay"] is False
    assert result["disposition"] == "manual"
    assert any(f["field"] == "history.records" for f in result["findings"])
    assert "未取得历史账本" in result["report"]


def test_bundle_uses_supplied_ledger(stub_provider) -> None:
    history = make_history(paid("OLD", "30000", status="in_flight"))
    result = ingest_api.audit_bundle(_confirmed_bundle(), history=history)
    assert result["can_pay"] is False
    assert "cumulative_over_contract" in result["actual"]


def test_bundle_requires_all_documents(stub_provider) -> None:
    sessions = _confirmed_bundle()
    sessions.pop(DocType.INVOICE.value)
    with pytest.raises(IngestError) as exc:
        ingest_api.audit_bundle(sessions)
    assert "invoice" in str(exc.value)


def test_bundle_requires_confirmation(stub_provider) -> None:
    sessions = _confirmed_bundle()
    sid = _seed(DocType.PAYMENT_REQUEST, DOC_VALUES[DocType.PAYMENT_REQUEST])  # 未确认
    sessions[DocType.PAYMENT_REQUEST.value] = sid
    with pytest.raises(IngestError) as exc:
        ingest_api.audit_bundle(sessions)
    assert "confirm" in str(exc.value).lower() or "确认" in str(exc.value)


def test_bundle_detects_amount_mismatch(stub_provider) -> None:
    sessions = _confirmed_bundle(**{DocType.INVOICE: {"amount": "100000.00"}})
    result = ingest_api.audit_bundle(sessions)
    codes = {f["code"] for f in result["findings"]}
    assert "amount_mismatch" in codes
    assert result["can_pay"] is False


def test_bundle_detects_qty_via_receipt(stub_provider) -> None:
    """实际确认的订单、收货单和发票均为 10 台。"""
    sessions = _confirmed_bundle()
    result = ingest_api.audit_bundle(sessions)
    assert "qty_mismatch" not in {f["code"] for f in result["findings"]}


def _audit(kind, **changes):
    sessions = _confirmed_bundle(**{kind: changes})
    return ingest_api.audit_bundle(sessions, history=History())


def test_supplier_is_not_overwritten():
    result = _audit(DocType.PURCHASE_ORDER, supplier_name="另一家供货商")
    assert not result["can_pay"] and "supplier_mismatch" in result["actual"]
    assert "另一家供货商" in result["report"] and VALUES["supplier_name"] in result["report"]


@pytest.mark.parametrize("kind,key,expected", [
    (DocType.GOODS_RECEIPT, "po_no", "PO-2026-0107"),
    (DocType.INVOICE, "po_no", "PO-2026-0107"),
    (DocType.PAYMENT_REQUEST, "invoice_no", "INV-2026-0007"),
    (DocType.PURCHASE_ORDER, "contract_no", VALUES["contract_no"]),
])
def test_reference_mismatch_reports_both_values(kind, key, expected):
    result = _audit(kind, **{key: "UNRELATED"})
    assert not result["can_pay"] and result["disposition"] == "manual"
    assert "UNRELATED" in result["report"] and expected in result["report"]
    assert result["findings"][0]["field"] == f"{kind.value}.{key}"


def test_quantity_uses_independent_receipt():
    result = _audit(DocType.GOODS_RECEIPT, lines='[{"qty_ordered":10,"qty_received":8}]')
    assert not result["can_pay"] and "qty_mismatch" in result["actual"]
    assert "实收 8" in result["report"] and "订单 10" in result["report"]


def test_assembly_keeps_every_line_and_no_test_defaults():
    docs = dict(DOC_VALUES)
    docs[DocType.PURCHASE_ORDER] = {**docs[DocType.PURCHASE_ORDER], "line_items":
        '[{"sku":"AB","quantity":4,"unit_price":15000},{"sku":"CD","quantity":6,"unit_price":10000}]'}
    ds, _, _ = compose_from_documents(docs, case_id="BOUND")
    assert [(i.sku, i.quantity) for i in ds.purchase_order.line_items] == [("AB", 4), ("CD", 6)]
    assert not ds.contract.clauses and not ds.contract.line_items
    assert not ds.goods_receipt.signed_by and not ds.payment_request.bank_account_tail
    assert not ds.purchase_order.approved_on


def test_amount_conflict_cannot_produce_template_evidence():
    result = _audit(DocType.INVOICE, amount="100000")
    assert "amount_mismatch" in result["actual"]
    assert not result["evidence"] and all(f["clause_no"] is None for f in result["findings"])
    assert "质保金" not in result["report"]


@pytest.mark.parametrize("kind,field", [
    (DocType.CONTRACT, "payment_terms"), (DocType.PURCHASE_ORDER, "supplier_name"),
    (DocType.GOODS_RECEIPT, "lines"), (DocType.INVOICE, "seller_name"),
    (DocType.PAYMENT_REQUEST, "invoice_no"),
])
def test_missing_input_never_silently_defaults(kind, field):
    with pytest.raises(ComposeError, match=field):
        compose_from_documents({**DOC_VALUES, kind: {**DOC_VALUES[kind], field: ""}}, case_id="MISSING")


def test_trace_preserves_original_value_page_and_revisions(stub_provider):
    content = TEXT.encode()
    data = ingest_api.extract_document("source.txt", base64.b64encode(content).decode(), "contract")
    sid = data["session_id"]
    ingest_api.confirm_document(sid, {"buyer_name": "修正一次", "total_amount": "¥120,000"})
    ingest_api.confirm_document(sid, {"buyer_name": VALUES["buyer_name"], "payment_terms": "验收后全额"})
    sessions = _confirmed_bundle()
    sessions["contract"] = sid
    result = ingest_api.audit_bundle(sessions, history=History())
    src = result["sources"]["contract"]
    assert src["sha256"] == hashlib.sha256(content).hexdigest()
    assert src["fields"]["buyer_name"]["original"] == "上海某某贸易有限公司"
    assert src["fields"]["buyer_name"]["page"] is None
    assert src["fields"]["contract_no"]["page"] == 1
    assert src["fields"]["total_amount"]["confirmed"] == "¥120,000"
    assert src["fields"]["total_amount"]["normalized"] == "120000.00"
    assert [e["after"] for e in src["changes"] if e["field"] == "buyer_name"] == ["修正一次", VALUES["buyer_name"]]
    second = ingest_api.extract_document("source.txt", base64.b64encode(content + b"!").decode(), "contract")
    assert STORE.get(second["session_id"]).source_hash != src["sha256"]


@pytest.mark.parametrize("raw,expected", [("0.5%", "0.005"), ("1%", "0.01"), ("13%", "0.13"), ("0.13", "0.13")])
def test_tax_and_review_date(raw, expected):
    docs = {k: dict(v) for k, v in DOC_VALUES.items()}
    for k in (DocType.CONTRACT, DocType.INVOICE):
        docs[k]["tax_rate"] = raw
    ds, _, _ = compose_from_documents(docs, case_id="REPLAY", as_of=date(2026, 5, 1))
    assert ds.as_of == date(2026, 5, 1)
    assert ds.contract.tax_rate == ds.invoice.tax_rate == Decimal(expected)


# ---------------------------------------------------------------- 兼容旧流程


def test_audit_uploaded_still_works(stub_provider) -> None:
    sid = _seed(DocType.CONTRACT, VALUES)
    ingest_api.confirm_document(sid, VALUES)
    result = ingest_api.audit_uploaded(sid)
    assert result["can_pay"] is True
    assert result["warnings"]
    assert result["mode"] == "demo" and "仅供演示" in result["report"]
    assert result["evidence"] == []


def test_replay_dates_change_only_the_review_clock():
    sessions = _confirmed_bundle()
    early = ingest_api.audit_bundle(sessions, history=History(), as_of=date(2026, 1, 26))
    late = ingest_api.audit_bundle(sessions, history=History(), as_of=date(2026, 1, 28))
    assert early["mode"] == late["mode"] == "uploaded"
    assert "time_order_violation" in early["actual"] and not early["can_pay"]
    assert late["can_pay"] and late["sources"] == early["sources"]


def test_missing_terms_return_manual_without_invented_evidence():
    result = _audit(DocType.CONTRACT, payment_terms="")
    assert result["disposition"] == "manual" and not result["can_pay"]
    assert "payment_terms" in result["report"] and not result["evidence"]


def test_formatting_lines_is_not_a_human_correction():
    sessions = _confirmed_bundle()
    kind = DocType.PURCHASE_ORDER
    value = json.dumps(json.loads(DOC_VALUES[kind]["line_items"]), indent=4)
    ingest_api.confirm_document(sessions[kind.value], {"line_items": value})
    result = ingest_api.audit_bundle(sessions, history=History())
    assert result["sources"][kind.value]["changes"] == []


def test_multi_page_extraction_combines_rows_without_inventing_single_page():
    from spendguard.ingest.providers import merge_pages, parse_model_json

    pages = [parse_model_json(json.dumps({"fields": {"lines": {"value": [
        {"qty_ordered": "5", "qty_received": qty}
    ]}}}), DocType.GOODS_RECEIPT, page=i) for i, qty in enumerate(("5", "3"), 1)]
    merged = merge_pages(pages)["lines"]
    assert merged.page is None
    assert "qty_mismatch" in _audit(DocType.GOODS_RECEIPT, lines=merged.value)["actual"]


def test_ambiguous_rate_requires_confirmation():
    with pytest.raises(ComposeError, match="歧义"):
        _audit(DocType.INVOICE, tax_rate="1")


def test_document_digest_matches_actual_upload(stub_provider):
    data = ingest_api.extract_document("file.txt", base64.b64encode(TEXT.encode()).decode(), "contract")
    ds, _, _ = compose_from_documents(
        DOC_VALUES, case_id="HASH", source_hashes={DocType.CONTRACT: data["source_hash"]}
    )
    assert ds.contract.source_hash == hashlib.sha256(TEXT.encode()).hexdigest()
    assert len({d.source_hash for d in ds.documents()}) == 5


# ---------------------------------------------------------------- 组装细节


@pytest.mark.parametrize(
    "field,value",
    [("total_amount", "0"), ("total_amount", "约十二万"), ("signed_on", "去年"), ("contract_no", "")],
)
def test_compose_rejects_bad_values(field: str, value: str) -> None:
    values = dict(VALUES)
    values[field] = value
    with pytest.raises(ComposeError):
        compose_document_set(values, case_id="UP-X")


def test_compose_dates_are_consistent() -> None:
    ds, hist, _ = compose_document_set(VALUES, case_id="UP-X")
    assert ds.purchase_order.created_on <= ds.goods_receipt.received_on
    result = audit_composed(ds, hist)
    assert result["can_pay"] is True
