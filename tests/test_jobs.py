"""后台任务不使用真实模型或线上数据库。"""
import os
import secrets
from concurrent.futures import ThreadPoolExecutor
from urllib.error import HTTPError

import pytest

from spendguard.app import ingest_api, jobs
from spendguard.app.http_models import Upload
from spendguard.app.workspace import Database, Workspace, WorkspaceError
from spendguard.ingest.types import Extraction

FILE = Upload(filename="invoice.txt", content_b64="eA==", doc_type="invoice")


class Fake:
    def extract(self, document, kind):
        return Extraction(kind, {}, "mock", page_count=1)


@pytest.fixture
def space(monkeypatch):
    monkeypatch.setattr(ingest_api, "_provider", Fake)
    db = Database(company_pages=1)
    yield Workspace(db, "one", "测试企业")
    db.close()


def test_same_file_once(space):
    with ThreadPoolExecutor(5) as pool:
        ids = list(pool.map(lambda _: jobs.submit(space, FILE)["id"], range(10)))
        assert len(set(ids)) == 1
        assert sum(pool.map(lambda _: jobs.process_one(space.db), range(5))) == 1
    assert jobs.result(space, ids[0])["provider"] == "mock"
    assert space.status()["remaining"] == 0
    other = Workspace(space.db, "two", "另一个企业")
    assert not jobs.recent(other)
    with pytest.raises(WorkspaceError):
        jobs.result(other, ids[0])
    with space.db.transaction() as q:
        assert q("SELECT payload FROM sg_ocr_jobs").fetchone() == (None,)


def test_confirmed_fields_recovered(space):
    from spendguard.ingest import sample
    body = FILE.model_copy(update={"doc_type": ingest_api.DocType("contract")})
    key = jobs.submit(space, body)["id"]
    jobs.process_one(space.db)
    sid = jobs.result(space, key)["session_id"]
    values = dict(sample.DOCUMENTS[body.doc_type])
    values["payment_terms"] = "验收后全额"
    space.confirm(sid, values, revision=0)
    restored = jobs.result(space, key)
    assert restored["revision"] == 1
    assert restored["payment_terms"] == "验收后全额"
    fields = {f["name"]: f["value"] for f in restored["draft"]["fields"]}
    assert fields["contract_no"] == values["contract_no"]


def test_timeout_and_retry(space, monkeypatch):
    class Timeout:
        def extract(self, *args):
            raise TimeoutError("private")
    monkeypatch.setattr(ingest_api, "_provider", Timeout)
    key = jobs.submit(space, FILE)["id"]
    jobs.process_one(space.db)
    item = jobs.recent(space)[0]
    assert item["retryable"] and "private" not in str(item)
    monkeypatch.setattr(ingest_api, "_provider", Fake)
    jobs.retry(space, key)
    with pytest.raises(WorkspaceError):
        jobs.retry(space, key)
    jobs.process_one(space.db)
    assert jobs.result(space, key)["revision"] == 0
    assert space.status()["remaining"] == 0


def test_exhausted_and_expired(space):
    space.reserve(1)
    key = jobs.submit(space, FILE)["id"]
    jobs.process_one(space.db)
    assert "额度不足" in jobs.recent(space)[0]["message"]
    with space.db.transaction() as q:
        q("UPDATE sg_ocr_jobs SET expires=0")
    assert not jobs.process_one(space.db)
    assert not jobs.recent(space)
    assert jobs.submit(space, FILE)["id"] != key


@pytest.mark.parametrize("charged", [0, 1])
def test_lease(space, charged):
    jobs.submit(space, FILE)
    with space.db.transaction() as q:
        q("UPDATE sg_ocr_jobs SET state='running',attempts=1,charged=?", (charged,))
    assert jobs.process_one(space.db) == (not charged)
    assert jobs.recent(space)[0]["state"] == ("failed" if charged else "done")


def test_guest(http):
    browser = http[1]()
    with pytest.raises(HTTPError) as err:
        browser("ingest/jobs", FILE.model_dump(mode="json"))
    assert err.value.code == 403


@pytest.mark.skipif(not os.getenv("SG_TEST_DATABASE_URL"), reason="需要独立测试库")
def test_pg_restart(http, monkeypatch):
    state, client = http
    pg = os.environ["SG_TEST_DATABASE_URL"]
    state.database = Database(pg, signup="test")
    monkeypatch.setattr(ingest_api, "_provider", Fake)
    browser = client()
    browser("register", dict(login=secrets.token_hex(8), password=secrets.token_hex(12),
                             company="演示", invite="test"))
    path = "ingest/jobs"
    item = browser(path, FILE.model_dump(mode="json"))
    assert browser(path)[0]["state"] == "queued"
    state.database = Database(pg)
    with ThreadPoolExecutor(3) as pool:
        assert sum(pool.map(lambda _: jobs.process_one(state.database), range(3))) == 1
    assert browser(path + "/" + item["id"])["provider"] == "mock"
    assert browser("workspace")["remaining"] == 99
