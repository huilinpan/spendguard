"""SG-28 · 预检使用正式转换、幂等与冲突规则，预检不写入。"""
from datetime import date

import pytest

from spendguard.app import http_models as schemas, ledger, reconciliation as rc
from spendguard.app.workspace import Database, Workspace, WorkspaceError
from test_reconciliation_import import SAMPLE_BANK_CSV, SAMPLE_OPEN_CSV, company_http


@pytest.mark.parametrize("kind,raw", [("bank-entries", SAMPLE_BANK_CSV), ("open-items", SAMPLE_OPEN_CSV)])
def test_preview_import_duplicate_and_conflict(company_http,kind,raw):
    _, client = company_http
    a, b = client("合成公司"), client("合成公司")
    payload = {"batch_id":"new", "csv_text":raw}
    before = a(kind)
    preview = a(kind+"/preview",payload)
    assert preview["version"] == 0 and preview["would_import"] == 2 and preview["preview"]
    assert before == a(kind)
    result = a(kind+"/import", dict(payload,version=preview["version"]))
    assert result["version"] == 2
    duplicate = a(kind+"/preview",payload)
    assert duplicate["would_import"] == 0 and duplicate["duplicate_count"] == 2
    assert b(kind)["version"] == 0
    from urllib.error import HTTPError
    bad = raw.replace("30000.00","30000.01").replace("36000.00","36000.01")
    for mode in ("preview", "import"):
        with pytest.raises(HTTPError) as exc:
            a(kind+"/"+mode, dict(payload,csv_text=bad))
        assert exc.value.code == 409
    assert a(kind)["version"] == 2
    with pytest.raises(HTTPError) as exc:
        a(kind+"/import", dict(payload,version=preview["version"]))
    assert exc.value.code == 409


def test_manual_queue_preview_and_replay():
    db = Database()
    w = Workspace(db,"A","合成")
    raw = SAMPLE_BANK_CSV.replace("TXN-20260401-01","")
    body = schemas.BankEntryImportRequest(batch_id="demo",csv_text=raw)
    preview = rc.import_bank_entries(w,body,preview=True)
    assert preview["manual_review_count"] == 1 and preview["would_import"] == 1
    assert rc.get_bank_entries_view(w)["version"] == 0
    rc.import_bank_entries(w,body)
    assert rc.import_bank_entries(w,body,preview=True)["duplicate_count"] == 2
    db.close()


def test_ledger_preview_delta_and_no_change():
    db = Database()
    w = Workspace(db,"A","合成")
    day = date.today().isoformat()
    body = ledger.Import(version=0,complete=True,as_of=day,
                         csv_text=ledger.HEADER + f"\nC,R,I,合成,{day},在途,1.01")
    p = ledger.import_csv(w,body,preview=True)
    assert p["preflight"] == {"new":1, "unchanged":0, "settled":0}
    assert ledger.read(w)[0] == 0
    ledger.import_csv(w,body)
    same = body.model_copy(update={"version":1})
    assert ledger.import_csv(w,same,preview=True)["preflight"]["unchanged"] == 1
    paid = same.model_copy(update={"csv_text":body.csv_text.replace("在途","已付")})
    assert ledger.import_csv(w,paid,preview=True)["preflight"]["settled"] == 1
    with pytest.raises(WorkspaceError):
        ledger.import_csv(w,same.model_copy(update={"csv_text":body.csv_text+"\nbroken"}))
    assert ledger.read(w)[0] == 1
    db.close()
