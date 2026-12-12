"""上传链路测试：抽取 → 确认 → 五单组装 → 审核，以及会话管理。"""

from __future__ import annotations

import base64
import time

import pytest

from spendguard.app import ingest_api
from spendguard.ingest.compose import ComposeError, audit_composed, compose_document_set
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
    DocType.CONTRACT: VALUES,
    DocType.PURCHASE_ORDER: {"po_no": "PO-2026-0107", "total_amount": "120000.00", "created_on": "2026-01-20"},
    DocType.GOODS_RECEIPT: {"gr_no": "GR-2026-0088", "received_on": "2026-01-25"},
    DocType.INVOICE: {"invoice_no": "INV-2026-0007", "amount": "120000.00", "tax_rate": "0.13", "issued_on": "2026-01-26"},
    DocType.PAYMENT_REQUEST: {"request_no": "PAY-2026-0231", "requested_amount": "120000.00", "submitted_on": "2026-01-27"},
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
    return STORE.create(doc_type=doc_type, filename=f"{doc_type.value}.txt", source_hash="", extraction=extraction).sid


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
    result = ingest_api.audit_bundle(sessions)
    assert result["can_pay"] is True
    assert result["disposition"] == "pass"
    assert result["warnings"], "必须提示五单来自上传"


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
    """收货单是模板里的 10 台，发票金额一致 → 不应报 qty；这里只验证组装不炸。"""
    sessions = _confirmed_bundle()
    result = ingest_api.audit_bundle(sessions)
    assert "qty_mismatch" not in {f["code"] for f in result["findings"]}


# ---------------------------------------------------------------- 兼容旧流程


def test_audit_uploaded_still_works(stub_provider) -> None:
    sid = _seed(DocType.CONTRACT, VALUES)
    ingest_api.confirm_document(sid, VALUES)
    result = ingest_api.audit_uploaded(sid)
    assert result["can_pay"] is True
    assert result["warnings"]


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
