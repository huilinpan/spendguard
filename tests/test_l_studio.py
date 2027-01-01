"""L. A standalone interview app, synthetic state only."""
from decimal import Decimal
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import pytest


def source():
    from spendguard.app import studio_data
    return studio_data


class LocalClient:
    def __init__(self,base):
        from urllib.request import build_opener, ProxyHandler, HTTPCookieProcessor
        self.opener=build_opener(ProxyHandler({}),HTTPCookieProcessor())
        self.base=base

    def get(self,path,params=None,headers=None,*,payload=None):
        import json
        from urllib.parse import urlencode
        from urllib.request import Request
        from urllib.error import HTTPError
        from types import SimpleNamespace
        url=self.base+path+("?"+urlencode(params) if params else "")
        req=Request(url,data=payload,headers=headers or {})
        try:
            response=self.opener.open(req,timeout=8)
        except HTTPError as error:
            response=error
        with response:
            body=response.read().decode()
            return SimpleNamespace(status_code=response.status,text=body,json=lambda:json.loads(body))

    def post(self,path,json,headers=None):
        from json import dumps
        return self.get(path,headers={"Content-Type":"application/json",**(headers or {})},
                        payload=dumps(json).encode())


@pytest.fixture(scope="module")
def base(tmp_path_factory):
    import sys
    sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
    from interview import serve_test
    with serve_test(tmp_path_factory.mktemp("lab") / "demo.sqlite") as url:
        yield url


@pytest.fixture
def client(base):
    c=LocalClient(base)
    try:
        yield c
    finally:
        other=LocalClient(base)
        a=boot(other)
        if a["counts"]["payments"]!=3000:
            send(other,"reset",{"revision":a["revision"],"confirm":True})


ROOT = "/api/studio"
HEAD = {"X-Studio": "1"}
def boot(c):
    result=c.get(ROOT)
    assert result.status_code == 200
    return result.json()


def send(c, op, payload, status=200):
    result=c.post(ROOT+"/"+op,json=payload,headers=HEAD)
    assert result.status_code==status, (op,result.text[:100])
    return result.json()


def payment(revision, **kwargs):
    return dict(revision=revision, contract="HT-001", invoice="65000.00", first="20000",
                second="18000", third="15000") | kwargs


def test_seed_counts_and_reproducibility():
    data=source()
    a=data.build(())
    assert a==data.build(())
    assert {k:len(a[k]) for k in ("people","departments","suppliers","contracts","invoices","payments","flows","risks")}==dict(
        people=50,departments=8,suppliers=100,contracts=200,invoices=1000,payments=3000,flows=5000,risks=30)
    assert {x.day[5:7] for x in a["flows"]}=={f"{m:02}" for m in range(1,13)}


def test_chains_exact_and_no_double_count():
    data=source()
    a=data.build(())
    index={r.ref:r for key in data.SOURCES for r in a[key]}
    assert len(index)==sum(len(a[key]) for key in data.SOURCES)
    for key in data.SOURCES:
        for row in a[key]:
            assert isinstance(row.amount,Decimal)
            assert all(x in index for x in row.links)
    paid=[r for r in a["payments"] if r.status=="已付"]
    assert len(paid)==2940
    assert sum(r.amount for r in paid)==-sum(r.amount for r in a["flows"] if r.amount<0)
    assert sum(r.amount for r in a["ap"])==sum(r.amount for r in a["invoices"])-sum(r.amount for r in paid)
    assert all(r.status!="已付" for r in a["pending"])


def test_drill_and_reconcile(client):
    snap=boot(client)
    assert snap["checks"] and all(snap["checks"].values())
    for name in ["cash","ap","ar","risks","pending"]:
        d=client.get(ROOT+"/rows",params=dict(kind=name,revision=snap["revision"])).json()
        assert d["count"]==snap["counts"][name] and len(d["rows"])<=25
        assert d["total"]==snap["metrics"][name]
    assert snap["counts"]["risks"]==30
    row=client.get(ROOT+"/rows",params=dict(kind="risks",revision=snap["revision"])).json()["rows"][0]
    assert row["links"] and row["detail"]
    assert client.get(ROOT+"/row/"+row["ref"],params={"revision":snap["revision"]}).status_code==200


def test_scopes_tie_out(client):
    full=boot(client)
    scopes=[client.get(ROOT,params={"dept":name}).json() for name in full["departments"]]
    for k in ("cash","ap","ar","risks","pending"):
        assert sum(Decimal(s["metrics"][k]) for s in scopes)==Decimal(full["metrics"][k])
    assert client.get(ROOT,params={"dept":"未知"}).status_code==400


@pytest.mark.parametrize("value,expected", [("15000","split"),("12000","split"),("11999.99","clear"),("10000","clear")])
def test_live_rule_boundary(client,value,expected):
    payload=payment(boot(client)["revision"],third=value)
    r=send(client,"preview",payload)
    assert r["kind"]==expected
    assert Decimal(r["total"])==Decimal("38000")+Decimal(value)
    assert boot(client)["revision"]==payload["revision"]


def test_controls(client):
    v=boot(client)["revision"]
    for fields,expected in [({"third":"50000","invoice":"99000"},"large"),
                            ({"invoice":"52999.99"},"excess")]:
        assert send(client,"preview",payment(v,**fields))["kind"]==expected
    send(client,"preview",payment(v,contract="HT-200"),400)


@pytest.mark.parametrize("bad",[0,-1,True,1.1,"0.001","NaN","1e4","-0.01","0001","0","40000000000000000"])
def test_invalid_amounts(client,bad):
    send(client,"save",payment(boot(client)["revision"],third=bad),400)
    assert boot(client)["counts"]["payments"]==3000


def test_write_and_reset(client):
    a=boot(client)
    p=payment(a["revision"])
    result=send(client,"save",p)
    assert result["kind"]=="split" and result["excess"]=="3000.00"
    b=boot(client)
    assert b["counts"]["risks"]==31 and b["counts"]["payments"]==3003
    assert Decimal(a["metrics"]["cash"])-Decimal(b["metrics"]["cash"])==Decimal("20000")
    assert Decimal(b["metrics"]["ap"])-Decimal(a["metrics"]["ap"])==Decimal("45000")
    assert Decimal(b["metrics"]["pending"])-Decimal(a["metrics"]["pending"])==Decimal("18000")
    send(client,"save",p,409)
    send(client,"save",payment(b["revision"]),400)
    send(client,"reset",{"revision":b["revision"],"confirm":False},400)
    send(client,"reset",{"revision":b["revision"],"confirm":True})
    assert boot(client)["metrics"]==a["metrics"]
    send(client,"save",p,409)
    assert client.get(ROOT+"/rows",params={"kind":"risks","revision":b["revision"]}).status_code==409


def test_non_risk_retains_pending_and_no_cash_double_deduction(client):
    a=boot(client)
    send(client,"save",payment(a["revision"],third="10000.01"))
    b=boot(client)
    assert b["counts"]["risks"]==30
    assert Decimal(b["metrics"]["pending"])-Decimal(a["metrics"]["pending"])==Decimal("28000.01")
    assert Decimal(a["metrics"]["cash"])-Decimal(b["metrics"]["cash"])==Decimal("20000")


@pytest.mark.parametrize("role",["cashier","auditor","approver","operator"])
def test_role_enforcement(client,role):
    a=boot(client)
    send(client,"role",{"role":role})
    assert boot(client)["role"]==role
    send(client,"reset",{"revision":a["revision"],"confirm":True},403)
    send(client,"save",payment(a["revision"]),200 if role=="operator" else 403)
    send(client,"role",{"role":"root"},400)
    send(client,"role",{"role":"admin","company":"x"},400)


def test_boundary(client):
    a=boot(client)
    for headers in ({"Host":"example.invalid"},{"Origin":"https://example.invalid"},{"X-Forwarded-For":"192.0.2.1"}):
        assert client.get(ROOT,headers=headers).status_code==403
        assert client.get("/interview",headers=headers).status_code==403
    assert client.post(ROOT+"/save",json=payment(a["revision"])).status_code==403
    assert client.get(ROOT+"/rows",params=dict(kind="unknown",revision=a["revision"])).status_code==400
    assert client.get(ROOT+"/rows",params=dict(kind="ar",page=0,revision=a["revision"])).status_code==400
    assert ROOT not in client.get("/openapi.json").text


def test_legacy_only(live_app):
    from test_p2_assistant import _Client
    assert _Client(live_app[1]).req("GET",ROOT)[0]==404


def test_storage_reopen_and_conflict(tmp_path):
    from spendguard.app.studio import Store
    from spendguard.app.workspace import WorkspaceError
    path=tmp_path/"state.sqlite"
    lab=Store(path)
    ref=lab.snapshot()[0]
    def save(_):
        try:
            Store(path).save(payment(ref))
            return 200
        except WorkspaceError as exc:
            return exc.status
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(save,range(2)))==[200,409]
    v,d=Store(path).snapshot()
    assert len(d["payments"])==3003 and v!=ref and len(lab.snapshot()[1]["payments"])==3003
    assert list(tmp_path.iterdir())==[path]


def test_open_invoice_ties_to_individual_payments():
    book=source()
    data=book.build(())
    idx={r.ref:r for k in book.SOURCES for r in data[k]}
    balances={r.ref:r.amount for r in data["ap"]}
    for invoice in data["invoices"]:
        contract,*payments=(idx[x] for x in invoice.links)
        assert contract.party==invoice.party
        assert idx[contract.links[1]].dept==invoice.dept
        assert all(p.party==invoice.party and p.dept==invoice.dept and p.day>=invoice.day for p in payments)
        assert invoice.amount==balances.get(invoice.ref,0)+sum(p.amount for p in payments if p.status=="已付")
    assert all(len(set(r.day[5:7] for r in data["flows"] if r.dept==dept and r.amount>0))==12 for dept in book.DEPTS)


def test_linked_risk_documents_and_multiple_reasons(client):
    v=boot(client)["revision"]
    r=send(client,"preview",payment(v,invoice="52000.00"))
    assert r["hits"]==["excess","split"] and len(r["evidence"])==2
    send(client,"save",payment(v,invoice="52000.00"))
    snap=boot(client)
    assert snap["counts"]["risks"]==31
    assert sum(x["count"] for x in snap["distribution"])==31
    assert snap["queue"][0]["ref"]=="FX-FK-X001-3"
    assert "审批" in snap["queue"][0]["detail"] and "发票" in snap["queue"][0]["detail"]


def test_invalid_or_overcommitted_input(client):
    a=boot(client)
    for overrides in (dict(first="50000"),dict(second="50000"),dict(invoice="37999.99"),
                      dict(invoice="500000"),dict(revision=True),dict(company="other"),dict(third="1.000")):
        send(client,"save",payment(a["revision"]) | overrides,400)
    assert boot(client)["counts"]==a["counts"]


def test_new_browser_cannot_impersonate_existing_role(client):
    send(client,"role",dict(role="auditor"),403)
    assert boot(client)["role"]=="admin"
    send(client,"role",dict(role="auditor"))
    other=LocalClient(client.base)
    assert other.post(ROOT+"/reset",json={"revision":1,"confirm":True},headers=HEAD).status_code==403
    assert boot(other)["role"]=="admin" and boot(client)["role"]=="auditor"
    assert other.get("/interview").status_code==200
    assert other.get("/interview/studio.css").status_code==200
    assert other.get("/interview/company.sqlite").status_code==404
    assert other.get("/contract-review").status_code==200
    assert other.get(ROOT+"/health").json()["connected_ledger"] is False


def test_reject_unrelated_database(tmp_path):
    import sqlite3
    from contextlib import closing
    from spendguard.app.studio import Store
    from spendguard.app.workspace import WorkspaceError
    path=tmp_path/"different.sqlite"
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE unrelated (n INTEGER)")
        db.commit()
    before=path.read_bytes()
    with pytest.raises(WorkspaceError):
        Store(path)
    assert path.read_bytes()==before


def test_real_http_restart(tmp_path):
    import sys
    sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
    from interview import serve_test
    path=tmp_path/"restart.sqlite"
    with serve_test(path) as base:
        c=LocalClient(base)
        before=boot(c)
        send(c,"save",payment(before["revision"],first="20000.01"))
    with serve_test(path) as base:
        c=LocalClient(base)
        after=boot(c)
        assert after["revision"]==before["revision"]+1
        assert Decimal(after["metrics"]["cash"])==Decimal(before["metrics"]["cash"])-Decimal("20000.01")
        send(c,"reset",{"revision":after["revision"],"confirm":True})
    with serve_test(path) as base:
        assert boot(LocalClient(base))["metrics"]==before["metrics"]


def test_months_and_records_queries(client):
    snap=boot(client)
    args={"revision":snap["revision"],"kind":"flows"}
    for month in snap["months"]:
        response=client.get(ROOT+"/rows",params=dict(args,month=month["month"])).json()
        assert Decimal(response["total"])==Decimal(month["income"])-Decimal(month["cost"])
    result=client.get(ROOT+"/rows",params=dict(args,query="fk-0001")).json()
    assert len(result["rows"])==1 and result["rows"][0]["ref"]=="LS-FK-0001"
    for bad in (dict(month="13"),dict(category="split"),dict(query="字"*61)):
        assert client.get(ROOT+"/rows",params={**args,**bad}).status_code==400
