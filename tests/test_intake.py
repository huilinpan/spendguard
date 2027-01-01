"""Intake never needs a provider, network, or real document."""
import csv
import io
import os
from concurrent.futures import ThreadPoolExecutor

import pytest

from payment_story import story
from test_page_split import _sample_mixed_bundle
from spendguard.app import ingest_api
from spendguard.app.workspace import Database, WorkspaceError
from spendguard.ingest import sample
from spendguard.ingest.loader import IngestError


def source(omit=(), **changes):
    pages, _ = _sample_mixed_bundle()
    rows = [dict(page_no=p.page_no, text=p.text.replace("蓝海精密有限公司","向远设备有限公司"))
            for p in pages if p.page_no not in omit]
    return dict(batch_key="MIX-01", pages=rows + [dict(page_no=15,text=pages[0].text),
                                                   dict(page_no=16,text="")]) | changes


def choice(body, result, i=0, **updates):
    from spendguard.app import intake
    group = result["groups"][i]
    chosen = {k:[p for p in v if p not in result["duplicate_pages"]] for k,v in group["pages_by_type"].items()}
    return intake.Review(**(dict(source=body, preview=result["preview"], group_id=group["group_id"],
                                 selection=chosen, verified=True, note="已核对原始页码") | updates))


@pytest.fixture
def users():
    db = Database()
    yield story(db)
    db.close()


def test_same_supplier_review_required_retry_and_expiry(users):
    from spendguard.app import intake
    u = users[1]
    body = intake.Source(**source())
    r = intake.preview(u,body)
    assert len(r["groups"]) == 2 and r["duplicate_pages"] == [15]
    assert set(r["blank_or_noise_pages"]) == {6,16}
    assert {11,14} <= set(r["ambiguous_pages"])
    assert not r["auto_approved"] and r["preview"] == intake.preview(u,body)["preview"]
    pick = choice(body,r)
    for invalid in [choice(body,r,verified=False),choice(body,r,preview="f"*64),
                    choice(body,r,selection={**pick.selection,"invoice":[4]}),
                    choice(body,r,selection={**pick.selection,"contract":[1,2,15]}),
                    choice(body,r,selection={**pick.selection,"contract":[1]})]:
        with pytest.raises(WorkspaceError):
            intake.stage(u,invalid)
    with u.db.transaction() as q:
        assert q("SELECT count(*) FROM sg_intake_batches WHERE owner=?",(u.owner,)).fetchone()[0]==0
    first = intake.stage(u,pick)
    assert not first["duplicate"] and len(first["documents"]) == 5
    docs = first["documents"]
    contract = docs["contract"]
    assert contract["pages"] == [1,2]
    sid = contract["session_id"]
    assert "HT-2026-A01" in intake.source_page(u,sid,1)["text"]
    assert not u.get(sid).confirmed
    with pytest.raises(IngestError):
        ingest_api.audit_bundle({k:v["session_id"] for k,v in docs.items()},store=u)
    retry = intake.stage(u,pick)
    assert retry["duplicate"] and retry["documents"]["contract"]["session_id"] == sid
    with pytest.raises(WorkspaceError):
        intake.stage(u,choice(body,r,note="换了参数"))
    second = intake.stage(u,choice(body,r,1))
    assert second["documents"]["invoice"]["pages"] == [4]
    for who,page in [(story(u.db)[1],1),(u,7)]:
        with pytest.raises(WorkspaceError) as err:
            intake.source_page(who,sid,page)
        assert err.value.status == 404
    with u.db.transaction() as q:
        q("UPDATE sg_drafts SET expires=1 WHERE sid=?",(sid,))
    with pytest.raises(WorkspaceError) as err:
        intake.stage(u,pick)
    assert err.value.status == 410
    with pytest.raises(WorkspaceError):
        intake.source_page(u,sid,1)
    with u.db.transaction() as q:
        assert q("SELECT COUNT(*) FROM sg_intake_batches WHERE owner=?",(u.owner,)).fetchone()==(2,)


def test_missing_page_and_conflicting_material(users):
    from spendguard.app import intake
    u = users[1]
    body = intake.Source(**source(omit=(5,)))
    r = intake.preview(u,body)
    assert "goods_receipt" in r["groups"][0]["missing_doc_types"]
    with pytest.raises(WorkspaceError):
        intake.stage(u,choice(body,r))
    intake.stage(u,choice(body,r,1))
    other = intake.Source(**source())
    with pytest.raises(WorkspaceError) as exc:
        intake.stage(u,choice(other,intake.preview(u,other)))
    assert exc.value.status == 409
    with pytest.raises(WorkspaceError):
        intake.preview(users[-1],body)


def test_structured_field_mapping_and_amount_errors(users):
    from spendguard.app import intake
    u = users[1]
    def mapped(amount):
        stream = io.StringIO()
        writer = csv.writer(stream)
        writer.writerow(["原页","原文","含税合同额"])
        for p in source()["pages"]:
            writer.writerow([p["page_no"],p["text"],amount if p["page_no"]==1 else ""])
        return intake.Source(batch_key="CSV", csv_text=stream.getvalue(),
            mapping={"page_no":"原页","text":"原文","total_amount":"含税合同额"})
    for invalid in ("120000.001","NaN","-1.00","1e4"):
        r=intake.preview(u,mapped(invalid))
        assert r["errors"][0]["row"]==2 and r["errors"][0]["field"]=="total_amount"
        assert not r.get("preview")
    wrong = mapped("120000.00").model_copy(update={"mapping":{"page_no":"原页","text":"原文","invoice_no":"含税合同额"}})
    assert intake.preview(u, wrong)["errors"][0]["field"] == "invoice_no"
    body = mapped("120000.00")
    r = intake.preview(u,body)
    staged=intake.stage(u,choice(body,r))
    sid=staged["documents"]["contract"]["session_id"]
    field=u.get(sid).extraction.fields["total_amount"]
    assert field.value=="120000.00" and field.page==1
    assert intake.preview(u,body)["existing"]==["GRP-01"]


def test_corrected_fields_and_batch_mixing(users):
    from spendguard.app import intake
    u = users[1]
    body = intake.Source(**source())
    r = intake.preview(u,body)
    sets = []
    for i in (0,1):
        records=intake.stage(u,choice(body,r,i))["documents"]
        sessions={k:v["session_id"] for k,v in records.items()}
        for kind,fields in sample.DOCUMENTS.items():
            ingest_api.confirm_document(sessions[kind.value],fields,store=u,revision=0)
        sets.append(sessions)
    with pytest.raises(IngestError):
        ingest_api.audit_bundle(dict(sets[0],invoice=sets[1]["invoice"]),store=u)
    with pytest.raises(IngestError):
        ingest_api.audit_uploaded(sets[0]["contract"],store=u)
    restored = intake.stage(u,choice(body,r))["documents"]["contract"]
    assert restored["payment_terms"] == "验收后全额"
    assert next(f for f in restored["draft"]["fields"] if f["name"]=="contract_no")["page"] is None
    report = ingest_api.audit_bundle(sets[0],store=u)
    c=report["sources"]["contract"]
    assert c["batch"]["pages"]==[1,2] and c["batch"]["group_id"]=="GRP-01"
    assert c["fields"]["contract_no"]["original_page"]==1
    assert c["fields"]["contract_no"]["page"] is None
    assert "原始页码" in c["batch"]["note"]


@pytest.mark.skipif(not os.getenv("SG_TEST_DATABASE_URL"),reason="needs disposable PostgreSQL")
def test_pg_intake_once_and_fail_midway(monkeypatch):
    from spendguard.app import intake
    from spendguard.app.workspace import Workspace
    db=Database(os.environ["SG_TEST_DATABASE_URL"])
    user=story(db)[1]
    body=intake.Source(**source())
    pick=choice(body,intake.preview(user,body))
    original=Workspace.save_drafts
    def interrupted(self,drafts):
        original(self,drafts)
        raise RuntimeError("interrupt")
    with monkeypatch.context() as patch:
        patch.setattr(Workspace,"save_drafts",interrupted)
        with pytest.raises(RuntimeError):
            intake.stage(user,pick)
    with db.transaction() as q:
        assert q("SELECT COUNT(*) FROM sg_drafts WHERE owner=?",(user.owner,)).fetchone()==(0,)
    with ThreadPoolExecutor(2) as pool:
        both=list(pool.map(lambda x:intake.stage(user,x), [pick,pick]))
    assert sorted(x["duplicate"] for x in both)==[False,True]
    assert both[0]["documents"]==both[1]["documents"]
    with db.transaction() as q:
        assert q("SELECT COUNT(*) FROM sg_drafts WHERE owner=?",(user.owner,)).fetchone()==(5,)
    db.close()


@pytest.mark.skipif(not os.getenv("SG_TEST_DATABASE_URL"),reason="needs disposable PostgreSQL")
def test_pg_http_intake_context_sources_and_revocation(live_app):
    from test_p2_assistant import _Client
    from test_scope_access import install, proposal
    from spendguard.app.workspace import _digest
    from spendguard.app import intake
    import secrets
    import time
    from urllib.parse import urlencode
    state, base = live_app
    state.database = db = Database(os.environ["SG_TEST_DATABASE_URL"])
    users, other = story(db), story(db)

    def login(user):
        client = _Client(base)
        token = secrets.token_urlsafe(30)
        with db.transaction() as q:
            q("INSERT INTO sg_logins VALUES (?,?,?)",(_digest(token),user.actor,int(time.time())+240))
        client.opener.addheaders=[("Cookie","sg_workspace="+token)]
        return client

    root="/api/ingest/intake/"
    user=login(users[1])
    for guest in (_Client(base),login(users[-1])):
        assert guest.req("POST",root+"preview",source())[0]==403
    status,r=user.req("POST",root+"preview",source())
    assert status==200 and not r["auto_approved"]
    pick=choice(intake.Source(**source()),r).model_dump(mode="json")
    assert user.req("POST",root+"stage",dict(pick,verified=False))[0]==400
    assert login(other[1]).req("POST",root+"stage",pick)[0]==409
    status,saved=user.req("POST",root+"stage",pick)
    assert status==200 and not saved["duplicate"]
    assert user.req("POST",root+"stage",pick)[1]["duplicate"]
    query=urlencode(dict(session_id=saved["documents"]["invoice"]["session_id"],page_no=8))
    link=root+"page?"+query
    assert "INV-A01001" in user.req("GET",link)[1]["text"]
    assert login(other[1]).req("GET",link)[0]==404
    data=proposal(users)
    data["grants"][1].update(enterprise=False,departments=["RD"])
    install(users,data)
    assert user.req("GET",link)[0]==403
    assert user.req("POST",root+"stage",pick)[0]==403
    db.close()
