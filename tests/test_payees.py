"""SG-04，全部为合成账号。显式启用备案核对与旧版两单比对分别验证。"""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
import json
import os
import secrets
from urllib.error import HTTPError
from urllib.parse import urlencode

import pytest
from pydantic import ValidationError

from spendguard.agent import run_case
from spendguard.app import ingest_api, ledger, payees
from spendguard.app.http_models import PayeeDecision, PayeeDocuments, PayeeProposal
from spendguard.app.workspace import Database, Workspace, WorkspaceError
from spendguard.contracts import History, PayeeAccount
from spendguard.contracts.payees import AccountRef, PayeeBook, PayeeRegistration
from spendguard.ingest import sample
from spendguard.ingest.loader import IngestError
from spendguard.ingest.types import Extraction
from spendguard.match.engine import evaluate_with_coverage
from spendguard.testing.factories import make_contract, make_document_set, make_payment, replace

TODAY = date.today()
DAY = make_document_set().as_of
CONTRACT = make_contract().contract_no
SUPPLIER = make_contract().supplier.name
PG = os.getenv("SG_TEST_DATABASE_URL")


def account(number, holder=SUPPLIER):
    return PayeeAccount(bank_name="合成行", account_name=holder, account_no=number)


A = account("010000000123")
B = account("920000000123")  # 尾号相同，完整账号不同
C = account("930000000789")


def entry(number, acc, *, status="approved", start=DAY, end=None, decision=DAY,
          contract=None, replaces=None):
    approval = {} if status == "pending" else dict(decided_on=decision, reviewer="R1", reference=f"REF-{number}")
    return PayeeRegistration(version=number, account=AccountRef.of(acc), status=status,
                             submitted_on=DAY - timedelta(days=1), effective_from=start, effective_to=end,
                             contract_no=contract, replaces=replaces, **approval)


FIRST = entry(1, A)
CHANGE = entry(3, B, contract=CONTRACT, replaces=1)


def review(records, agreed=A, requested=A, day=DAY, supplier=SUPPLIER):
    ds = make_document_set(as_of=day, contract=make_contract(payee_account=agreed),
                           payment_request=make_payment(payee_account=requested))
    book = PayeeBook(supplier=supplier, version=len(records) * 2, records=records)
    verdict, checks = evaluate_with_coverage(ds, History(), payees=book)
    assert len(checks) == 15
    row, = [c for c in checks if c.code == "payee_mismatch"]
    assert row.hit == any(f.code == row.code for f in verdict.findings)
    result = run_case(ds, History(), payees=book)
    assert result.verdict() == verdict and result.coverage == checks
    assert row.reason in result.report
    assert all(acc.account_no not in result.model_dump_json() for acc in (A, B, C))
    return row, result


@pytest.mark.parametrize("records,agreed,requested,status,code,text", [
    ([FIRST], A, A, "checked", "normal", "备案一致"),
    ([FIRST], A, B, "checked", "payee_mismatch", "有效备案不符"),
    ([FIRST, CHANGE], A, B, "checked", "normal", "已授权"),
    ([FIRST, CHANGE], A, A, "checked", "payee_mismatch", "替代"),
    ([FIRST, CHANGE], C, B, "checked", "payee_mismatch", "变更授权"),
    ([FIRST, entry(3, B)], A, B, "checked", "payee_mismatch", "变更授权"),
    ([FIRST, entry(3, B, contract="OTHER", replaces=1)], A, B, "checked", "payee_mismatch", "变更授权"),
    ([FIRST, entry(3, B, status="pending")], A, B, "checked", "payee_mismatch", "待审批"),
    ([FIRST, entry(3, B, status="rejected")], A, B, "checked", "payee_mismatch", "已驳回"),
    ([FIRST, entry(3, B, start=DAY + timedelta(days=1))], A, B, "checked", "payee_mismatch", "尚未生效"),
    ([FIRST, entry(3, B, decision=DAY + timedelta(days=1))], A, B, "checked", "payee_mismatch", "待审批"),
    ([FIRST, entry(3, B, status="pending")], A, A, "checked", "normal", "备案一致"),
    ([FIRST], None, B, "partial", "payee_mismatch", "申请账号或户名"),
    ([FIRST], None, A, "needs_data", "data_invalid", "缺少"),
    ([FIRST], A, None, "needs_data", "data_invalid", "缺少"),
    ([FIRST], None, None, "needs_data", "data_invalid", "缺少"),
    ([], A, A, "partial", "data_invalid", "无有效备案"),
    ([], A, B, "partial", "payee_mismatch", "合同与申请不符"),
    ([entry(1, A, status="pending")], A, A, "partial", "data_invalid", "待审批"),
    ([FIRST], A, account(A.account_no, "另一公司"), "checked", "payee_mismatch", "户名"),
    ([FIRST], A, account(A.account_no, "北京 云启（科技）有限公司"), "checked", "normal", "备案一致"),
], ids=[f"PA{i:02}" for i in range(1, 22)])
def test_account_review(records, agreed, requested, status, code, text):
    row, result = review(records, agreed, requested)
    assert row.status == status and result.codes == {code}
    assert text in row.reason
    assert result.can_pay == (code == "normal")
    if code != "normal":
        assert result.disposition.value == "manual"


def test_end_date_inclusive_then_no_reactivation_of_old_version():
    records = [FIRST, entry(3, B, end=DAY)]
    assert review(records, B, B)[1].can_pay
    row, result = review(records, B, B, day=DAY + timedelta(days=1))
    assert not result.can_pay and "到期" in row.reason
    assert not review(records, day=DAY + timedelta(days=1))[1].can_pay


def test_do_not_use_another_legal_entity_with_similar_name():
    row, result = review([FIRST], supplier="北京云启科技股份有限公司")
    assert not result.can_pay and row.status == "needs_data" and "归属" in row.reason


def test_approval_is_only_available_from_decision_day():
    future = replace(CHANGE, decided_on=DAY + timedelta(days=1))
    assert review([FIRST, future], A, A)[1].can_pay
    assert review([FIRST, future], A, B, day=DAY + timedelta(days=1))[1].can_pay


def test_invalid_approval_does_not_validate():
    for changes in [{"reference": ""}, {"reviewer": None}, {"decided_on": DAY-timedelta(days=2)},
                    {"effective_to": DAY-timedelta(days=1)}, {"replaces": 1}]:
        with pytest.raises(ValidationError):
            replace(FIRST, **changes)


@pytest.fixture
def space():
    db = Database()
    yield Workspace(db, "owner", "合成企业")
    db.close()


def proposal(version=0, acc=A, **kw):
    return PayeeProposal(supplier=sample.SUPPLIER, version=version, account=acc.model_dump(),
                         effective_from=TODAY, **kw)


def decision(snapshot, status="approved"):
    version = snapshot["version"]
    return PayeeDecision(supplier=sample.SUPPLIER, version=version, reviewer="审核员甲",
                         proposal_id=snapshot["records"][-1]["proposal_id"],
                         reference=f"APP-{version}", status=status)


def submit(space, demo=False):
    ids = {}
    for kind, fields in sample.DOCUMENTS.items():
        draft = space.create(doc_type=kind, filename="synthetic.txt", source_hash="b"*64,
                             extraction=Extraction(kind, {}, "sample" if demo else "manual"))
        values = dict(fields)
        if "lines" in values:
            values["lines"] = values["lines"].replace('"8"', '"10"')
        if "effective_to" in values:
            values["effective_to"] = "2099-12-31"
        ingest_api.confirm_document(draft.sid, values, store=space, revision=0)
        ids[kind.value] = draft.sid
    return ids


def empty_ledger(space):
    ledger.import_csv(space, ledger.Import(version=0, as_of=TODAY.isoformat(), csv_text=ledger.HEADER, complete=True))


def test_archive_is_masked_and_stale_report_cannot_reserve(space):
    empty_ledger(space)
    ids = submit(space)
    pre = space.archive(ingest_api.audit_bundle(ids, store=space))
    pending = payees.append(space, proposal())
    assert pending["version"] == 1 and not pending["effective_version"]
    with pytest.raises(WorkspaceError, match="备案已更新"):
        ledger.reserve(space, pre)
    assert not ingest_api.audit_bundle(ids, store=space)["can_pay"]
    payees.append(space, decision(pending), decision=True)
    docs = PayeeDocuments(contract=A.model_dump(), payment_request=A.model_dump())
    report = ingest_api.audit_bundle(ids, store=space, payee_documents=docs)
    assert report["can_pay"] and report["payee_review"]["version"] == 2
    assert "未核对收款账户" not in str(report["warnings"])
    key = space.archive(report)
    change = payees.append(space, proposal(2, B, contract_no="DEMO-C01"))
    payees.append(space, decision(change), decision=True)
    with pytest.raises(WorkspaceError, match="备案已更新"):
        ledger.reserve(space, key)
    assert space.read_report(key) == report
    assert not ingest_api.audit_bundle(ids, store=space, payee_documents=docs)["can_pay"]
    changed = PayeeDocuments(contract=A.model_dump(), payment_request=B.model_dump())
    current = ingest_api.audit_bundle(ids, store=space, payee_documents=changed)
    assert current["can_pay"] and "已授权" in current["report"] and "APP-3" in current["report"]
    assert current["payee_review"]["effective_version"] == 3
    assert current["payee_review"]["reviewer"] == "审核员甲"
    assert ledger.reserve(space, space.archive(current))["in_flight"] == "11300.00"
    with space.db.transaction() as q:
        for table in ("sg_payees", "sg_reports", "sg_drafts"):
            raw = str(q(f"SELECT body FROM {table}").fetchall())
            assert A.account_no not in raw and B.account_no not in raw
        assert len(q("SELECT body FROM sg_payees").fetchall()) == 4
    public = json.dumps(payees.view(payees.read(space, sample.SUPPLIER), TODAY))
    assert "fingerprint" not in public and "salt" not in public and A.masked in public


def test_cannot_forge_or_replay_decisions(space):
    with pytest.raises(WorkspaceError):
        payees.append(space, proposal(contract_no="C"))
    first = payees.append(space, proposal())
    with pytest.raises(WorkspaceError):
        payees.append(space, proposal(1))
    payees.append(space, decision(first, "rejected"), decision=True)
    assert payees.read(space, sample.SUPPLIER).effective(TODAY) is None
    with pytest.raises(WorkspaceError):
        payees.append(space, decision(first), decision=True)
    second = payees.append(space, proposal(2))
    with pytest.raises(WorkspaceError, match="凭据号"):
        payees.append(space, replace(decision(second), reference="APP-1"), decision=True)
    with pytest.raises(ValidationError):
        PayeeDecision(**decision(second).model_dump(), decided_on="2025-01-01")


def test_workspace_isolation_and_demo(space):
    first = payees.append(space, proposal())
    other = Workspace(space.db, "other", space.company)
    assert payees.read(other, sample.SUPPLIER).version == 0
    payees.append(other, proposal(acc=B))
    with pytest.raises(WorkspaceError, match="备案申请已变化"):
        payees.append(other, decision(first), decision=True)
    ids = submit(space, demo=True)
    audit = ingest_api.audit_bundle(ids, store=space, scenario="empty")
    assert "payee_review" not in audit
    with pytest.raises(WorkspaceError):
        ingest_api.audit_bundle(ids, store=space, payee_documents=PayeeDocuments())
    with pytest.raises(IngestError):
        ingest_api.confirm_document(ids["contract"], {"account_no": A.account_no}, store=space, revision=1)


def race(space):
    pending = payees.append(space, proposal())
    def approve():
        try:
            return payees.append(space, decision(pending), decision=True)["version"]
        except WorkspaceError as exc:
            return exc.status
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(lambda _: approve(), range(2))) == [2, 409]


def test_concurrent_decisions(space):
    race(space)


def test_guest_and_forged_fields_rejected(http, space):
    _, client = http
    guest = client()
    pending = payees.append(space, proposal())
    for url, data in [("payees?supplier=demo", None), ("payees", proposal().model_dump(mode="json")),
                      ("payees/decision", decision(pending).model_dump(mode="json"))]:
        with pytest.raises(HTTPError) as err:
            guest(url, data)
        assert err.value.code == 403
    with pytest.raises(HTTPError) as err:
        guest("payees", {**proposal().model_dump(mode="json"), "owner": "other", "status": "approved"})
    assert err.value.code == 400 and A.account_no not in str(err.value.read())


@pytest.mark.skipif(not PG, reason="需要独立 PostgreSQL")
def test_postgres_restart_and_concurrent_decisions():
    db = Database(PG, signup="local")
    token = db.authenticate(dict(company="测试", login=secrets.token_hex(8), invite="local",
                                 password=secrets.token_hex(12)), create=True)
    race(db.resolve(token))
    stored = payees.read(Database(PG).resolve(token), sample.SUPPLIER)
    assert stored.version == 2 and stored.effective(TODAY).account.matches(A)


@pytest.mark.skipif(not PG, reason="需要独立 PostgreSQL")
def test_enterprise_http_archive_and_isolation(http):
    state, client = http
    state.database = Database(PG, signup="local")
    a, b = client(), client()
    for browser in (a, b):
        browser("register", dict(company="合成企业", login=secrets.token_hex(8), invite="local",
                                 password=secrets.token_hex(12)))
    pending = a("payees", proposal().model_dump(mode="json"))
    result = a("payees/decision", decision(pending).model_dump(mode="json"))
    assert result["effective_version"] == 1 and A.account_no not in str(result)
    path = "payees?" + urlencode({"supplier": sample.SUPPLIER})
    assert a(path)["version"] == 2 and b(path)["version"] == 0
    a("ledger", dict(version=0, as_of=TODAY.isoformat(), csv_text=ledger.HEADER, complete=True))
    ids = {}
    for kind, fields in sample.DOCUMENTS.items():
        draft = a("ingest/extract", dict(filename="test.txt", content_b64="eA==", doc_type=kind.value, manual=True))
        values = dict(fields)
        if "lines" in values:
            values["lines"] = values["lines"].replace('"8"', '"10"')
        if "effective_to" in values:
            values["effective_to"] = "2099-12-31"
        ids[kind.value] = draft["session_id"]
        a("ingest/confirm", dict(session_id=draft["session_id"], values=values, revision=0))
    request = dict(sessions=ids, payees=dict(contract=A.model_dump(), payment_request=B.model_dump()))
    report = a("ingest/bundle", request)
    assert not report["can_pay"] and report["actual"] == ["payee_mismatch"]
    saved = a("reports/" + report["report_id"])
    assert saved["payee_review"] == report["payee_review"]
    assert A.account_no not in str(saved) and B.account_no not in str(saved)
    with pytest.raises(HTTPError) as err:
        b("reports/" + report["report_id"])
    assert err.value.code == 404
