"""O batch. Real HTTP against a temporary interview app, only synthetic inputs."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
import pytest

from test_l_studio import HEAD, ROOT, LocalClient, boot, payment, send

PATH=ROOT+"/flows"
DEFAULT=dict(contract="HT-001",invoice="65000",first="20000",second="18000",third="15000")


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
    from interview import serve_test
    with serve_test(tmp_path_factory.mktemp("flows")/"demo.sqlite") as url:
        yield url


@pytest.fixture
def c(server):
    client=LocalClient(server)
    client.snap=boot(client)
    return client


def board(c):
    response=c.get(PATH)
    assert response.status_code==200
    return response.json()


def role(c,name):
    send(c,"role",{"role":name})
    return board(c)


def post(c,body,status=200,headers=HEAD):
    r=c.post(PATH,body,headers=headers)
    assert r.status_code==status,(r.status_code,r.text[:65])
    return r.json()


def act(c,action,case=None,status=200,**extra):
    data=board(c)
    body=dict(action=action,revision=data["revision"],stamp=data["stamp"],note="核对合成凭据")
    if case:
        body.update(case=case["id"],version=case["version"])
    result=post(c,body|extra,status)
    return result["case"] if status==200 else result


def start(c,**amounts):
    role(c,"operator")
    return act(c,"submit",payment=DEFAULT|amounts)


def report(c,case,status=200):
    r=c.get(PATH+"/"+case["id"]+"/report",dict(version=case["version"],revision=case["revision"]))
    assert r.status_code==status
    return r.json()


def test_page_and_assets(c):
    assert "流程沙箱" in c.get("/interview").text
    assert c.get("/interview/workflow.js").status_code==200
    assert c.get("/interview/workflow.css").status_code==200
    assert PATH not in c.get("/openapi.json").text


def test_unavailable_in_regular_application(live_app):
    assert LocalClient(live_app[1]).get(PATH).status_code==404


def test_board_is_empty_and_read_only(c):
    b=board(c)
    assert b["cases"]==[] and b["role"]=="admin" and not b["can_submit"]
    assert b["revision"]==c.snap["revision"]
    assert boot(c)==c.snap


def test_end_to_end(c):
    first=start(c)
    assert first["state"]=="review" and first["owner"]=="approver"
    assert first["assessment"]["hits"]==["split"]
    assert first["assessment"]["total"]=="53000.00"
    assert first["payment"]["third"]=="15000.00"
    role(c,"approver")
    act(c,"approve",first,409)
    returned=act(c,"return",first,note="缺少分批采购授权")
    assert returned["state"]=="returned" and returned["owner"]=="operator"
    role(c,"operator")
    revised=act(c,"resubmit",returned,material="AUTH-2026-1",third="12000")
    assert revised["assessment"]["total"]=="50000.00"
    assert revised["assessment"]["hits"]==["split"]
    role(c,"approver")
    elevated=act(c,"approve",revised)
    assert elevated["state"]=="elevated" and elevated["owner"]=="admin"
    role(c,"admin")
    pending=act(c,"approve",elevated)
    assert pending["state"]=="checked" and pending["owner"]=="cashier"
    role(c,"cashier")
    done=act(c,"finish",pending)
    assert done["state"]=="closed" and done["version"]==6 and not done["actions"]
    role(c,"auditor")
    r=report(c,done)
    assert r["simulated"] and not r["paid"] and r["case"]["id"]==done["id"]
    assert [e["role"] for e in r["events"]]==["operator","approver","operator","approver","admin","cashier"]
    assert [e["version"] for e in r["events"]]==list(range(1,7))
    assert r["events"][0]["amount"]=="15000.00" and r["events"][-1]["amount"]=="12000.00"
    assert r["events"][2]["material"]=="AUTH-2026-1" and r["events"][1]["note"]=="缺少分批采购授权"
    assert len(r["digest"])==64 and "stamp" not in r
    assert report(c,done)==r
    role(c,"admin")
    assert boot(c)==c.snap


@pytest.mark.parametrize("amount,hits,total",[("11999.99",[],"49999.99"),("12000",["split"],"50000.00"),
    ("12000.01",["split"],"50000.01"),("27000",["split"],"65000.00"),
    ("27000.01",["excess","split"],"65000.01"),("50000",["excess","large"],"88000.00")])
def test_financial_boundaries(c,amount,hits,total):
    item=start(c,third=amount)
    assert item["assessment"]["hits"]==hits and item["assessment"]["total"]==total
    role(c,"approver")
    if hits:
        act(c,"approve",item,409)
    else:
        assert act(c,"approve",item)["state"]=="checked"


@pytest.mark.parametrize("role_name",["admin","approver","cashier","auditor"])
def test_submit_only_operator(c,role_name):
    role(c,role_name)
    act(c,"submit",status=403,payment=DEFAULT)
    assert board(c)["cases"]==[]


@pytest.mark.parametrize("amount",["0","0.0001","-1","1.234","5e4","NaN","9999999","100,000",5,True,None])
def test_invalid_amounts(c,amount):
    role(c,"operator")
    act(c,"submit",payment=DEFAULT|dict(third=amount),status=400)
    assert board(c)["cases"]==[]


def test_isolated_and_versioned(c):
    case=start(c)
    other=LocalClient(c.base)
    assert other.get(PATH).status_code==403
    boot(other)
    assert board(other)["cases"]==[]
    report(other,case,404)
    withdrawn=act(c,"withdraw",case)
    assert withdrawn["state"]=="withdrawn"
    report(c,case,409)
    act(c,"withdraw",case,409)
    assert report(c,withdrawn)["case"]["state"]=="withdrawn"


def test_duplicate_active_and_closed_contract(c):
    item=start(c)
    act(c,"submit",payment=DEFAULT|dict(third="1000"),status=409)
    assert len(board(c)["cases"])==1
    act(c,"withdraw",item)
    assert start(c)["id"]!=item["id"]


def test_stale_tab_after_role_roundtrip(c):
    b=role(c,"operator")
    role(c,"approver")
    role(c,"operator")
    post(c,dict(stamp=b["stamp"],revision=b["revision"],payment=DEFAULT,action="submit",note="申请"),409)
    assert board(c)["cases"]==[]


def test_simultaneous_submit(c):
    b=role(c,"operator")
    body=dict(stamp=b["stamp"],revision=b["revision"],payment=DEFAULT,action="submit",note="申请")
    with ThreadPoolExecutor(max_workers=2) as pool:
        codes=pool.map(lambda _:c.post(PATH,body,headers=HEAD).status_code,range(2))
    assert sorted(codes)==[200,409]
    assert len(board(c)["cases"])==1


@pytest.mark.parametrize("invalid",[
    dict(note=" \t"),dict(note="A"*181),dict(note="<script>"),dict(note="1234567890123456"),
    dict(note="模拟\u202e说明"),dict(note="分\n行"),dict(state="closed"),dict(version=True),
    dict(role="approver"),dict(assessment={"kind":"clear"}),dict(paid=True),dict(third="1"),
    dict(payment=DEFAULT|dict(contract="MISSING")),dict(payment=DEFAULT|dict(first="50000")),
    dict(payment=DEFAULT|dict(invoice="37999.99")),dict(payment=DEFAULT|dict(tenant_id="x")),
])
def test_reject_untrusted_fields(c,invalid):
    b=role(c,"operator")
    body=dict(stamp=b["stamp"],revision=b["revision"],payment=DEFAULT,action="submit",note="模拟")
    result=post(c,body|invalid,400)
    assert "1234567890123456" not in json.dumps(result) and board(c)==b


@pytest.mark.parametrize("headers",[{},HEAD|{"Origin":"https://example.invalid"},HEAD|{"Host":"example.invalid"}])
def test_local_only(c,headers):
    b=role(c,"operator")
    post(c,dict(stamp=b["stamp"],revision=b["revision"],payment=DEFAULT,action="submit",note="申请"),403,headers)
    assert board(c)==b


@pytest.mark.parametrize("wrong,action",[("cashier","finish"),("operator","approve"),("admin","approve"),
                                          ("auditor","reject"),("approver","withdraw"),("operator","resubmit")])
def test_no_shortcut(c,wrong,action):
    item=start(c,third="10.01")
    before=role(c,wrong)
    act(c,action,item,403)
    assert board(c)==before


def test_rejected(c):
    item=start(c)
    role(c,"approver")
    item=act(c,"reject",item)
    assert not item["owner"] and report(c,item)["case"]["state"]=="rejected"
    act(c,"return",item,409)


def returned_case(c,**kwargs):
    item=start(c,**kwargs)
    role(c,"approver")
    item=act(c,"return",item)
    role(c,"operator")
    return item


@pytest.mark.parametrize("invalid",[{},dict(material="AUTH-1"),dict(third="10000"),
    dict(material="不合法",third="5"),dict(material="AUTH-1",third="0.001"),
    dict(material="AUTH-1",third="1",payment=DEFAULT|dict(first="500"))])
def test_bad_supplement(c,invalid):
    item=returned_case(c)
    before=board(c)
    act(c,"resubmit",item,400,**invalid)
    assert board(c)==before


def test_excess_even_after_material(c):
    item=returned_case(c,third="27000.01")
    item=act(c,"resubmit",item,third="30000",material="AUTH-1")
    a=role(c,"approver")
    assert "approve" not in a["cases"][0]["actions"]
    act(c,"approve",item,409)
    item=act(c,"return",item)
    role(c,"operator")
    act(c,"resubmit",item,400,third="100",material="auth-1")
    item=act(c,"resubmit",item,third="100",material="AUTH-2")
    assert not item["assessment"]["hits"] and item["elevated"]
    role(c,"approver")
    assert act(c,"approve",item)["state"]=="elevated"


def test_admin_return_needs_fresh_review(c):
    item=returned_case(c,third="200")
    item=act(c,"resubmit",item,third="12000.01",material="AUTH-1")
    role(c,"approver")
    first=act(c,"approve",item)
    assert first["state"]=="elevated"
    role(c,"admin")
    second=act(c,"return",first)
    role(c,"operator")
    again=act(c,"resubmit",second,third="50",material="AUTH-2")
    assert again["owner"]=="approver" and again["elevated"]
    role(c,"admin")
    act(c,"approve",again,403)
    role(c,"approver")
    item=act(c,"approve",again)
    role(c,"admin")
    assert act(c,"reject",item)["state"]=="rejected"


def test_cannot_rewrite_history(c):
    item=start(c,third="20")
    role(c,"approver")
    act(c,"approve",item,400,payment=DEFAULT)
    act(c,"approve",item,400,third="100")
    item=act(c,"approve",item)
    role(c,"operator")
    act(c,"withdraw",item,403)
    role(c,"cashier")
    closed=act(c,"finish",item)
    act(c,"finish",closed,409)
    assert report(c,closed)["events"][-1]["amount"]=="20.00"


def test_clear_is_scoped_and_confirmed(c):
    other=LocalClient(c.base)
    boot(other)
    saved=start(other)
    item=start(c)
    def clear(confirm,status):
        b=board(c)
        send(c,"flows/clear",dict(revision=b["revision"],stamp=b["stamp"],confirm=confirm),status)
    clear(True,403)
    role(c,"admin")
    clear(False,400)
    assert report(c,item)["case"]["version"]==1
    clear(True,200)
    assert board(c)["cases"]==[]
    report(c,item,404)
    assert report(other,saved)["case"]["id"]==saved["id"]


def test_book_change_invalidates_old_actions_and_reports(c):
    item=start(c)
    b=board(c)
    other=LocalClient(c.base)
    snap=boot(other)
    try:
        send(other,"save",payment(snap["revision"]))
        assert not board(c)["cases"]
        report(c,item,404)
        post(c,dict(revision=b["revision"],stamp=b["stamp"],action="withdraw",case=item["id"],version=1,note="撤回"),409)
    finally:
        send(other,"reset",dict(revision=boot(other)["revision"],confirm=True))
    assert not board(c)["cases"] and boot(other)["counts"]==snap["counts"]


def test_report_independent_hash(c):
    from hashlib import sha256
    item=start(c)
    body=report(c,item)
    digest=body.pop("digest")
    assert sha256(json.dumps(body,sort_keys=True,ensure_ascii=False,separators=(",",":")).encode()).hexdigest()==digest
    assert not any(k in body["case"] for k in ("actions","stamp","ticket"))
    report(c,item|dict(revision=item["revision"]+1),409)


def test_replay_rejects_changed_prior_amount(c):
    from dataclasses import replace
    from spendguard.app import studio_workflow as w
    data=w.book.build(())
    box=w.Sandbox(1)
    def prepare(role,action,**kwargs):
        item=box.prepare(w.Operation(action=action,revision=1,note="模拟",stamp=box.stamp,**kwargs),data,role)
        box.cases[item.id]=item
        return item
    item=prepare("operator","submit",payment=DEFAULT)
    item=prepare("approver","return",case=item.id,version=1)
    wrong=replace(item.events[0],amount="100.00")
    with pytest.raises(w.WorkspaceError):
        w.verified_report(replace(item,events=(wrong,item.events[1])),data,{})
    assert len(w.verified_report(item,data,{})["events"])==2


def test_capacity_limits():
    from spendguard.app import studio_workflow as w
    data=w.book.build(())
    box=w.Sandbox(1)
    def put(role,action,**kw):
        item=box.prepare(w.Operation(revision=1,stamp=box.stamp,action=action,note="测试",**kw),data,role)
        box.cases[item.id]=item
        box.rotate()
        return dict(case=item.id,version=len(item.events))
    ref=put("operator","submit",payment=DEFAULT)
    for i in range(18):
        ref=put("approver","return",**ref)
        ref=put("operator","resubmit",third="15000",material=f"AUTH-{i}",**ref)
    assert "return" not in box.cases[ref["case"]].actions("approver")
    with pytest.raises(w.WorkspaceError):
        put("approver","return",**ref)
    ref=put("approver","approve",**ref)
    ref=put("admin","approve",**ref)
    ref=put("cashier","finish",**ref)
    assert ref["version"]==w.MAX_EVENTS
    for _ in range(w.MAX_CASES-1):
        put("operator","withdraw",**put("operator","submit",payment=DEFAULT))
    with pytest.raises(w.WorkspaceError):
        put("operator","submit",payment=DEFAULT)
