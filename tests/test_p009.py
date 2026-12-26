import base64
import json
import pytest
from spendguard.app.preview_batch import Batch, Item, examples, upload_batch, LIMIT
from spendguard.app.workspace import Database, Workspace, WorkspaceError
from spendguard.ingest.loader import IngestError
from spendguard.ingest.types import DocType
from spendguard.ingest import sample
from spendguard.app import ingest_api


@pytest.fixture
def guest():
    db = Database()
    try:
        yield Workspace(db, "guest-batch")
    finally:
        db.close()


def batch():
    return Batch(files=[Item(doc_type=kind, filename=name, content_b64=base64.b64encode(data).decode())
                        for kind, (name, data) in zip(DocType, examples(), strict=True)])


def test_flow(guest):
    docs = upload_batch(batch(), guest)["documents"]
    sessions = {k: v["session_id"] for k, v in docs.items()}
    assert docs["contract"]["terms"] == "验收后全额"
    with pytest.raises(IngestError, match="还没确认"):
        ingest_api.audit_bundle(sessions, store=guest)
    for k, d in docs.items():
        assert d["provider"] == "template"
        values = ingest_api._session_values(guest.get(sessions[k]))
        expected = sample.DOCUMENTS[DocType(k)]
        assert values.keys() == expected.keys()
        for field, value in values.items():
            if field in ("lines", "line_items"):
                assert json.loads(value) == json.loads(expected[field])
            else:
                assert value == expected[field]
        ingest_api.confirm_document(sessions[k], {}, store=guest, revision=0)
    with pytest.raises(WorkspaceError, match="不能使用模拟账本"):
        ingest_api.audit_bundle(sessions, store=guest, scenario="paid")
    report = ingest_api.audit_bundle(sessions, store=guest)
    assert report["mode"] == "uploaded" and not report["can_pay"]
    assert not report["ledger"]["available"] and not report["ledger"]["demo"]
    assert set(report["actual"]) == {"qty_mismatch", "data_invalid"}
    assert any("未取得历史账本" in finding["message"] for finding in report["findings"])


@pytest.mark.parametrize("issue", ["duplicate", "mismatch", "copy", "empty", "size", "unknown",
                                    "wrong_magic", "encoding", "duplicate_key", "bad_rows"])
def test_reject_before_publish(guest, issue):
    body = batch()
    item = body.files[-1]
    if issue == "duplicate":
        item.doc_type = DocType.CONTRACT
    elif issue == "mismatch":
        item.content_b64 = body.files[0].content_b64
    elif issue == "copy":
        item.content_b64 = body.files[0].content_b64 = "YWJj"
    elif issue == "unknown":
        item.filename = "付款.exe"
    elif issue == "wrong_magic":
        item.filename = "付款.pdf"
    elif issue == "duplicate_key":
        item.content_b64 = base64.b64encode(base64.b64decode(item.content_b64) + "申请金额：12".encode()).decode()
    elif issue == "bad_rows":
        body.files[2].content_b64 = base64.b64encode("单据类型：收货单\n明细：a|b".encode()).decode()
    else:
        item.content_b64 = base64.b64encode({"empty": b"", "size": b"a" * (LIMIT+1), "encoding": b"\xff"}[issue]).decode()
    with pytest.raises(IngestError):
        upload_batch(body, guest)
    with guest.db.transaction() as query:
        assert query("SELECT COUNT(*) FROM sg_drafts").fetchone()[0] == 0


@pytest.mark.parametrize("suffix,raw", [(".pdf", b"%PDF-"), (".jpg", b"\xff\xd8\xff"),
                                        (".png", b"\x89PNG\r\n\x1a\n"), (".docx", b"PK\x03\x04"),
                                        (".txt", b"plain text")])
def test_manual_only(guest, monkeypatch, suffix, raw):
    monkeypatch.setattr(ingest_api, "_provider", lambda: pytest.fail("provider"))
    body = batch()
    item = body.files[0]
    item.filename = "合同" + suffix
    item.content_b64 = base64.b64encode(raw).decode()
    doc = upload_batch(body, guest)["documents"]["contract"]
    assert doc["provider"] == "manual" and not doc["terms"]
    assert not any(f["value"] for f in doc["draft"]["fields"])
