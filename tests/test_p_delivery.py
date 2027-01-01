"""P. Offline interview delivery, only temporary SQLite files and loopback HTTP."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import sys
import pytest

from test_l_studio import LocalClient, HEAD, ROOT, boot, payment, send


@pytest.fixture(scope="module")
def launcher():
    sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
    import interview
    return interview


@pytest.fixture(scope="module")
def base(launcher,tmp_path_factory):
    with launcher.serve_test(tmp_path_factory.mktemp("prep")/"company.sqlite") as url:
        yield url


@pytest.fixture
def client(base):
    c=LocalClient(base)
    boot(c)
    yield c
    other=LocalClient(base)
    snap=boot(other)
    if snap["saved"]:
        send(other,"reset",dict(revision=snap["revision"],confirm=True))


def export(c):
    return send(c,"delivery/backup",dict(revision=boot(c)["revision"]))


def encode(packet):
    return json.dumps(packet,ensure_ascii=False,sort_keys=True,separators=(",",":"))


def hashed(packet):
    body={k:v for k,v in packet.items() if k!="digest"}
    return body|dict(digest=sha256(encode(body).encode()).hexdigest())


def restore(c,packet,preview=None,status=200):
    body=dict(content=encode(packet),revision=boot(c)["revision"])
    if preview:
        body.update(ticket=preview["ticket"],confirm=True)
    return send(c,"delivery/restore",body,status)


def test_readiness(client):
    status=client.get(ROOT+"/delivery").json()
    assert status["ready"] and status["revision"]==boot(client)["revision"]
    assert all(status["checks"].values()) and status["saved"]==0
    assert status["payments"]==3000 and status["can_manage"]
    assert client.get(ROOT+"/health").json()["delivery"] is True


def test_unavailable_on_enterprise(live_app):
    assert LocalClient(live_app[1]).get(ROOT+"/delivery").status_code==404


def test_prep_assets(client):
    assert "演示准备" in client.get("/interview").text
    for ext in ("js","css"):
        assert client.get("/interview/prep."+ext).status_code==200
    assert ROOT+"/delivery" not in client.get("/openapi.json").text


def test_session_end(client):
    before=boot(client)
    send(client,"delivery/end",dict(revision=before["revision"],confirm=True))
    assert client.get(ROOT+"/flows").status_code==403 and boot(client)==before


def test_export_minimal(client):
    send(client,"save",payment(boot(client)["revision"],first="20000.01"))
    snap=boot(client)
    data=export(client)
    assert set(data)=={"format","company","as_of","revision","changes","digest"}
    assert data["format"]=="spendguard-interview-v1" and data==hashed(data)
    assert data["changes"]==[dict(contract="HT-001",invoice="65000.00",first="20000.01",
                                  second="18000.00",third="15000.00")]
    assert data["company"]==snap["company"] and data["revision"]==snap["revision"]
    assert boot(client)==snap


def test_roundtrip_and_replay(client):
    c=client
    first=boot(c)
    send(c,"save",payment(first["revision"],second="17999.99",third="12000.01"))
    saved=boot(c)
    backup=export(c)
    send(c,"reset",dict(revision=saved["revision"],confirm=True))
    empty=boot(c)
    preview=restore(c,backup)
    assert boot(c)==empty and preview["before"]["metrics"]==empty["metrics"]
    assert preview["after"]["metrics"]==saved["metrics"] and preview["after"]["saved"]==1
    assert preview["digest"]==backup["digest"]
    done=restore(c,backup,preview)
    assert done["revision"]==empty["revision"]+1
    assert boot(c)==saved|dict(revision=done["revision"])
    restore(c,backup,preview,409)
    assert export(c)["changes"]==backup["changes"]


@pytest.mark.parametrize("role",["operator","cashier","approver","auditor"])
def test_only_admin(client,role):
    packet=export(client)
    send(client,"role",dict(role=role))
    assert client.get(ROOT+"/delivery").json()["can_manage"] is False
    send(client,"delivery/backup",dict(revision=packet["revision"]),403)
    restore(client,packet,status=403)


@pytest.mark.parametrize("field,bad",[("first","5e4"),("second",True),("third","1.234"),
    ("invoice","1.00"),("contract","HT-999"),("supplier","未知"),("revision",1)])
def test_invalid_even_with_new_digest(client,field,bad):
    before=boot(client)
    row=payment(1)
    del row["revision"]
    packet=hashed(export(client)|dict(changes=[row|{field:bad}]))
    restore(client,packet,status=400)
    assert boot(client)==before


@pytest.mark.parametrize("bad",["", "null", "{}", "[1]", "{"*1500, "A"*65537])
def test_invalid_file(client,bad):
    before=boot(client)
    send(client,"delivery/restore",dict(revision=before["revision"],content=bad),400)
    assert boot(client)==before


def test_truncated_file_not_reinitialized(tmp_path):
    from spendguard.app.studio import Store,WorkspaceError
    path=tmp_path/"zero.sqlite"
    path.write_bytes(b"")
    with pytest.raises(WorkspaceError):
        Store(path)
    assert path.read_bytes()==b""


@pytest.mark.parametrize("headers",[{"X-Forwarded-Proto":"https"},{"Sec-Fetch-Site":"cross-site"},
    {"Sec-Fetch-Site":"same-site"},{"Origin":"http://127.0.0.1:998"},{"Host":"other.invalid"}])
def test_local_boundary(client,headers):
    c=client
    assert c.get(ROOT+"/delivery",headers=headers).status_code==403
    before=boot(c)
    assert c.post(ROOT+"/delivery/backup",dict(revision=before["revision"]),headers=HEAD|headers).status_code==403
    assert boot(c)==before


def test_private_http_headers(client):
    from urllib.request import Request
    for path in ("/interview","/interview/prep.js",ROOT+"/delivery"):
        with client.opener.open(Request(client.base+path),timeout=8) as response:
            assert response.headers["Referrer-Policy"]=="no-referrer"
            assert response.headers["Cache-Control"]=="no-store"
            assert response.headers["Cross-Origin-Resource-Policy"]=="same-origin"
            assert response.headers["X-Content-Type-Options"]=="nosniff"
            assert response.headers["X-Frame-Options"]=="DENY"


def test_missing_marker_and_cookie(client):
    c=client
    assert LocalClient(c.base).get(ROOT+"/delivery").status_code==403
    for path in ("backup","restore","end"):
        assert c.post(ROOT+"/delivery/"+path,dict(revision=boot(c)["revision"])).status_code==403
    for name in ("company.sqlite","delivery.js","prep.py","secrets.json"):
        assert c.get("/interview/"+name).status_code==404


def test_session_cleanup_keeps_book_and_other_window(client):
    from test_o_workflow import board,start,report
    c=client
    send(c,"save",payment(boot(c)["revision"]))
    initial=boot(c)
    other=LocalClient(c.base)
    boot(other)
    own=start(c,contract="HT-002")
    other_case=start(other,contract="HT-002")
    send(c,"delivery/end",dict(confirm=False,revision=initial["revision"]),400)
    assert len(board(c)["cases"])==1
    send(c,"delivery/end",dict(confirm=True,revision=initial["revision"]))
    assert boot(c)==initial and not board(c)["cases"]
    report(c,own,404)
    assert report(other,other_case)["case"]["version"]==1


def test_backup_excludes_sessions_and_other_data(client):
    from test_o_workflow import start
    packet=export(client)
    start(client)
    send(client,"role",dict(role="admin"))
    assert export(client)==packet and not packet["changes"]
    assert "stamp" not in encode(packet) and "note" not in encode(packet)


@pytest.mark.parametrize("delta",[
    dict(company="别的企业"),dict(as_of="2026-01-01"),dict(format="unknown"),
    dict(revision=0),dict(revision=True),dict(revision=10**25),dict(ticket="private"),
    dict(changes=None),dict(changes=[] ,password="fake-placeholder"),
])
def test_bad_envelope(client,delta):
    before=boot(client)
    restore(client,hashed(export(client)|delta),status=400)
    assert boot(client)==before


def test_duplicate_keys_or_foreign_content(client):
    packet=export(client)
    before=boot(client)
    raw=encode(packet).replace('{"as_of":','{"as_of":"ignored","as_of":')
    send(client,"delivery/restore",dict(revision=before["revision"],content=raw),400)
    restore(client,packet|dict(digest="0"*64),status=400)
    assert boot(client)==before


@pytest.mark.parametrize("n",[2,71])
def test_no_duplicate_contract_or_oversize(client,n):
    row=payment(1)
    del row["revision"]
    before=boot(client)
    restore(client,hashed(export(client)|dict(changes=[row]*n)),status=400)
    assert boot(client)==before


def test_requires_both_preview_and_explicit_consent(client):
    packet=export(client)
    preview=restore(client,packet)
    before=boot(client)
    for extra in (dict(confirm=True),dict(ticket=preview["ticket"]),dict(confirm="true"),dict(confirm=1)):
        send(client,"delivery/restore",dict(revision=packet["revision"],content=encode(packet))|extra,400)
    assert boot(client)==before


def test_session_binding_and_role_change(client):
    packet=export(client)
    preview=restore(client,packet)
    other=LocalClient(client.base)
    snap=boot(other)
    restore(other,packet,preview,409)
    send(client,"role",dict(role="operator"))
    restore(client,packet,preview,403)
    send(client,"role",dict(role="admin"))
    restore(client,packet,preview,409)
    assert boot(client)==boot(other)==snap


def test_preview_stale_or_changed(client):
    c=client
    packet=export(c)
    preview=restore(c,packet)
    restore(c,hashed(packet|dict(revision=packet["revision"]+1)),preview,409)
    send(c,"save",payment(packet["revision"]))
    before=boot(c)
    send(c,"delivery/restore",dict(content=encode(packet),ticket=preview["ticket"],confirm=True,
                                    revision=packet["revision"]),409)
    restore(c,packet,preview,409)
    send(c,"delivery/backup",dict(revision=packet["revision"]),409)
    send(c,"delivery/end",dict(revision=packet["revision"],confirm=True),409)
    assert boot(c)==before


def test_atomic_competing_windows(client):
    c=client
    other=LocalClient(c.base)
    before=boot(other)
    packet=export(c)
    def job(x):
        source, ticket=x
        return source.post(ROOT+"/delivery/restore",dict(revision=before["revision"],content=encode(packet),
                                                         ticket=ticket,confirm=True),headers=HEAD).status_code
    requests=[(source,restore(source,packet)["ticket"]) for source in (c,other)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(job,requests))==[200,409]
    assert boot(c)==boot(other)==before|dict(revision=before["revision"]+1)


def test_rebase_and_restart(launcher,tmp_path):
    path=tmp_path/"snapshot.sqlite"
    with launcher.serve_test(tmp_path/"source.sqlite") as base:
        c=LocalClient(base)
        boot(c)
        for n in range(1,4):
            send(c,"save",payment(n,contract=f"HT-{n:03}",third=f"9999.0{n}"))
        expected=boot(c)
        packet=export(c)
    with launcher.serve_test(path) as base:
        c=LocalClient(base)
        boot(c)
        restore(c,packet,restore(c,packet))
        assert boot(c)==expected|dict(revision=2)
        send(c,"save",payment(2,contract="HT-004"))
        after=boot(c)
        assert after["saved"]==4
    with launcher.serve_test(path) as base:
        assert boot(LocalClient(base))==after


def test_replacement_invalidates_workflow(client):
    from test_o_workflow import start,report
    packet=export(client)
    case=start(client)
    send(client,"role",dict(role="admin"))
    restore(client,packet,restore(client,packet))
    report(client,case,404)


def test_atomic_rebuild_failure_rolls_back(tmp_path,monkeypatch):
    from spendguard.app import studio as s
    path=tmp_path/"demo.sqlite"
    store=s.Store(path)
    original=store.backup(1)
    packet=hashed(original|dict(revision=2))
    plan=s.delivery.Restore(revision=1,content=encode(packet))
    preview=store.restore(plan,b"temporary")
    body=plan.model_copy(update={"confirm":True,"ticket":preview["ticket"]})
    original_check=s.book.checks
    count=0
    def reject(data):
        nonlocal count
        count+=1
        return original_check(data) if count==1 else {"cash":False}
    with monkeypatch.context() as m:
        m.setattr(s.book,"checks",reject)
        with pytest.raises(s.WorkspaceError):
            store.restore(body,b"temporary")
    assert count==2 and store.backup(1)==s.Store(path).backup(1)==original


@pytest.mark.parametrize("alter",["blank","invalid","duplicate","foreign","missing","outdated","trigger"])
def test_corrupt_storage_preserved(tmp_path,alter):
    from spendguard.app.studio import Store,WorkspaceError
    path=tmp_path/"bad.sqlite"
    Store(path)
    if alter=="invalid":
        path.write_bytes(b"not sqlite")
    else:
        with closing(sqlite3.connect(path)) as db, db:
            if alter=="blank":
                db.execute("UPDATE interview_v1 SET changes='{}'")
            elif alter=="duplicate":
                db.execute("UPDATE interview_v1 SET changes=?",('[{"first":"0","first":"1"}]',))
            elif alter=="foreign":
                db.execute("CREATE TABLE misc (n INTEGER)")
            elif alter=="missing":
                db.execute("DELETE FROM interview_v1")
            elif alter=="outdated":
                db.execute("UPDATE interview_v1 SET changes=?",(encode([payment(1)]),))
            else:
                db.execute("CREATE TRIGGER extra AFTER UPDATE ON interview_v1 BEGIN SELECT 1; END")
    raw=path.read_bytes()
    with pytest.raises(WorkspaceError):
        Store(path)
    assert path.read_bytes()==raw


def test_missing_path_not_recreated(tmp_path):
    from spendguard.app.studio import Store,WorkspaceError
    path=tmp_path/"gone.sqlite"
    lab=Store(path)
    path.rename(tmp_path/"moved.sqlite")
    with pytest.raises(WorkspaceError):
        lab.snapshot()
    assert not path.exists()


def test_preflight_readonly(launcher,tmp_path):
    from spendguard.app.studio import STATIC
    folder=tmp_path/"fresh"
    path,version,count=launcher.preflight(folder,STATIC,check=True)
    assert not folder.exists() and (version,count)==(1,3000)
    launcher.preflight(folder,STATIC)
    before=path.read_bytes(),path.stat().st_mtime_ns
    assert launcher.preflight(folder,STATIC,check=True)==(path,1,3000)
    assert (path.read_bytes(),path.stat().st_mtime_ns)==before


@pytest.mark.parametrize("name",["payment-sample.xlsx","workflow.js","prep.css","studio.html","contract-review.html"])
def test_missing_resources(launcher,tmp_path,name):
    from shutil import copyfile
    from spendguard.app.studio import STATIC,delivery,WorkspaceError
    for names in delivery.ASSETS.values():
        for item in names:
            copyfile(STATIC/item,tmp_path/item)
    (tmp_path/name).write_bytes(b"invalid" if name.endswith(".xlsx") or name=="studio.html" else b"")
    with pytest.raises(WorkspaceError):
        launcher.preflight(tmp_path/"fresh",tmp_path)
    assert not (tmp_path/"fresh").exists()


def test_launcher_matching_service(launcher,base):
    from spendguard.app.studio import MARKER
    port=int(base.rsplit(":",1)[1])
    assert launcher.healthy(port,MARKER)
    assert not launcher.healthy(port,"foreign")
    assert not launcher.healthy(port,MARKER,True)


def test_offline_recovery_copy_isolated(tmp_path,launcher):
    from spendguard.app.studio import Store
    live=tmp_path/"company.sqlite"
    original=Store(live)
    original.save(payment(1,first="20000.01",second="17999.99"))
    source=tmp_path/"copy.json"
    packet=original.backup(2)
    source.write_text(encode(packet),encoding="utf8")
    live.write_bytes(b"truncated original")
    first,summary=launcher.recover_copy(source,tmp_path/"copies")
    second,_=launcher.recover_copy(source,tmp_path/"copies")
    assert first!=second and summary["saved"]==1 and summary["payments"]==3003
    assert Store(first,readonly=True).backup(2)==Store(second,readonly=True).backup(2)==packet
    assert live.read_bytes()==b"truncated original"


@pytest.mark.parametrize("raw",[b"",b"{}",b"\xff\xff",b"A"*65537])
def test_bad_offline_backup_preserved(tmp_path,launcher,raw):
    from spendguard.app.studio import WorkspaceError
    path=tmp_path/"packet.json"
    path.write_bytes(raw)
    with pytest.raises(WorkspaceError):
        launcher.recover_copy(path,tmp_path/"copies")
    assert path.read_bytes()==raw and not (tmp_path/"copies").exists()
