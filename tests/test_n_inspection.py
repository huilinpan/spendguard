"""N: disposable interview client, never touch the user's local demo."""
import base64
import csv
import io
import json
import sys
from pathlib import Path

import pytest

from test_l_studio import LocalClient, boot, ROOT, HEAD, send

URL = ROOT+"/inspection"
SAMPLE = Path(__file__).resolve().parents[1]/"app/static/payment-sample.xlsx"
HEADER = ["申请单号", "付款日期", "供应商名称", "合同编号", "发票号码", "付款金额（元）", "状态", "票面金额", "币种"]
BASE = [
    ["001", "2026-12-01", "青山精工有限公司", "H1", "F1", "20000", "已付", "60000", "CNY"],
    ["002", "2026-12-15", "青山精工", "H2", "F2", "18000", "在途", "40000", "CNY"],
    ["003", "2026-12-31", "青山精工", "H3", "F3", "12000", "待审", "50000", "CNY"],
]


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
    from interview import serve_test
    with serve_test(tmp_path_factory.mktemp("inspect")/"private.sqlite") as url:
        yield url


@pytest.fixture
def c(site):
    client=LocalClient(site)
    client.snap=boot(client)
    return client


def upload(c, rows=BASE, headers=HEADER, **extra):
    buf=io.StringIO(newline="")
    csv.writer(buf).writerows([headers,*rows])
    return dict(revision=c.snap["revision"],kind="csv",content=base64.b64encode(
        buf.getvalue().encode("utf-8-sig")).decode()) | extra


def post(c, body, code=200, headers=HEAD):
    res=c.post(URL,body,headers=headers)
    assert res.status_code==code,res.text[:130]
    return res.json()


def inspect_book(c, body):
    preview=post(c,body)
    assert not preview["errors"] and preview["ticket"]
    result=post(c,body|{"ticket":preview["ticket"]})
    assert result["digest"]==preview["digest"]
    assert boot(c)==c.snap
    return result


def change(row, **updates):
    return [updates.get(key,value) for key,value in zip("ref day party contract invoice amount status face currency".split(),row)]


def test_page_and_download(c):
    assert "表格查账" in c.get("/interview").text
    assert c.get("/interview/inspection.js").status_code==200
    assert c.get("/interview/inspection.css").status_code==200
    assert URL not in c.get("/openapi.json").text


def test_sample(c):
    packet=upload(c,kind="xlsx",content=base64.b64encode(SAMPLE.read_bytes()).decode())
    result=inspect_book(c,packet)
    assert len(result["rows"])==9 and result["summary"]["unique"]==8
    assert result["summary"]["paid"]=="79000.00"
    assert result["summary"]["pending"]=="23000.01"
    assert result["summary"]["requested"]=="15000.00"
    assert {hit["key"] for hit in result["findings"]}=={"replay","large","split","excess","duplicate"}
    assert len(result["findings"])==5


def test_split_at_line_and_cross_contract(c):
    result=inspect_book(c,upload(c))
    hit,=result["findings"]
    assert hit["key"]=="split" and hit["row"]==4
    assert hit["sources"]==[2,3,4]
    assert all(n in hit["detail"] for n in ("20000.00","18000.00","12000.00","50000.00"))
    assert result["rows"][0]["ref"]=="001"
    assert result["summary"]["exposure"]=="12000.00"


@pytest.mark.parametrize("update",[dict(amount="11999.99"),dict(party="青海"),dict(day="2027-01-01")])
def test_no_false_split(c,update):
    rows=[*BASE[:2],change(BASE[2],**update)]
    assert inspect_book(c,upload(c,rows))["findings"]==[]


@pytest.mark.parametrize("value",["0","-5","1.009","1e5","12,34.56","NaN","Infinity","50000.001",
                                   "=1+2","10000000000000000","￥ 1 000",""])
def test_bad_money_blocks_entire_batch(c,value):
    report=post(c,upload(c,[BASE[0],change(BASE[1],amount=value)]))
    assert report["errors"][0]["row"]==3 and report["errors"][0]["field"]=="amount"
    assert not report["ticket"] and "summary" not in report


def test_other_application_absent(live_app):
    assert LocalClient(live_app[1]).post(URL,{},headers=HEAD).status_code==404


@pytest.mark.parametrize("word",["人民币","rmb","CNY","人民币元"])
def test_precise_import_and_currency(c,word):
    packet=upload(c,[change(BASE[0],amount="9,007,199,254,740,993.01",currency=word,face="9999999999999999.99")])
    report=inspect_book(c,packet)
    assert report["summary"]["paid"]=="9007199254740993.01"
    assert report["summary"]["pending"]=="0.00"
    assert report["summary"]["exposure"]=="9007199254740993.01"


@pytest.mark.parametrize("key,value",[("ref",""),("contract",""),("party","有限公司"),("party","<b>余</b>"),
    ("invoice","=1+1"),("status","已取消"),("currency",""),("currency","USD"),("currency","HKD"),
    ("face","-5"),("face","5.001"),("ref","A"*65),("day","2023/02/29"),("day","2026年1-2日"),
    ("day","2026-12-31日"),("day","2026-04-31"),("day","2026-12-29 13:11")])
def test_invalid_fields(c,key,value):
    r=post(c,upload(c,[change(BASE[0],**{key:value})]))
    assert not r["ticket"] and r["errors"][0]["field"]==key


@pytest.mark.parametrize("day",["2024/2/29","2024-2-29","2024年2月29日","20240229","45351"])
def test_dates(c,day):
    r=post(c,upload(c,[change(BASE[0],day=day)]))
    assert r["rows"][0]["day"]=="2024-02-29"


@pytest.mark.parametrize("key,value",[("amount","20000.01"),("invoice","F4"),("party","白云"),("face","120000")])
def test_snapshot_conflict(c,key,value):
    report=post(c,upload(c,[BASE[0],change(BASE[0],**{key:value})]))
    assert report["errors"][0]["row"]==3 and "第 2 行" in report["errors"][0]["message"]
    assert not report["ticket"]


def test_future_paid_state_cannot_hide_prior_pending(c):
    later=change(BASE[1],status="已付",day="2027-02-01")
    report=inspect_book(c,upload(c,[BASE[2],later,BASE[1],BASE[0]]))
    hit,=report["findings"]
    assert hit["key"]=="split" and hit["sources"]==[2,4,5]
    assert "在途 18000.00" in hit["detail"]
    assert report["summary"]["unique"]==3 and report["summary"]["paid"]=="38000.00"
    assert report["summary"]["pending"]=="0.00"
    assert report["rows"][2]["counted"]==3


def test_replay_without_self_match(c):
    record=change(BASE[0],amount="30000")
    report=inspect_book(c,upload(c,[record,record,change(record,status="在途")]))
    assert [h["key"] for h in report["findings"]]==["replay"]
    assert report["summary"]["exposure"]=="0.00"
    assert report["summary"]["unique"]==1 and report["summary"]["paid"]=="30000.00"


def test_large_history_and_requested_excluded(c):
    report=inspect_book(c,upload(c,[change(BASE[0],amount="50000"),change(BASE[1],status="待审"),BASE[2]]))
    assert [h["key"] for h in report["findings"]]==["large"]
    assert report["summary"]["requested"]=="30000.00"


def test_overlapping_risks_count_request_once(c):
    current=change(BASE[0],amount="25000",face="49999.99")
    other=change(current,ref="001a",contract="H8",status="在途")
    report=inspect_book(c,upload(c,[current,other]))
    assert {h["key"] for h in report["findings"]}=={"split","duplicate","excess"}
    assert all(h["sources"]==[2,3] for h in report["findings"])
    assert "超出 0.01" in next(h["detail"] for h in report["findings"] if h["key"]=="excess")
    assert report["summary"]["affected"]==1 and report["summary"]["exposure"]=="25000.00"


def test_invoice_and_party_scopes(c):
    a=change(BASE[0],amount="50000",face="50000")
    b=change(a,contract="H2",party="白云",amount="50000.01",face="50000.01")
    report=inspect_book(c,upload(c,[a,b]))
    assert len(report["findings"])==2 and all(x["key"]=="large" for x in report["findings"])


def test_optional_columns_and_english(c):
    header=["request_no","date","supplier","contract_no","invoice_no","payment_amount","status"]
    report=inspect_book(c,upload(c,[r[:7] for r in BASE],header))
    assert report["summary"]["face_checked"] is False
    assert report["findings"][0]["key"]=="split"


def test_ambiguous_mapping_manual(c):
    header=[*HEADER,"付款金额"]
    body=upload(c,[[*BASE[0],"60001"]],header)
    assert post(c,body)["problems"] and not post(c,body)["ticket"]
    assert post(c,body|{"mapping":{"amount":0}})["problems"]
    report=inspect_book(c,body|{"mapping":{"amount":9}})
    assert report["summary"]["paid"]=="60001.00"
    assert report["summary"]["exposure"]=="60001.00"


@pytest.mark.parametrize("mapping",[{"ref":45},{"role":1},{"party":-2},{"amount":True},{"day":"1"}])
def test_mapping_shape(c,mapping):
    post(c,upload(c,mapping=mapping),400)


@pytest.mark.parametrize("header",["币种","付款币种","交易币别","货币类型","currency","结算货币"])
def test_cannot_ignore_foreign_currency(c,header):
    body=upload(c,[change(BASE[0],currency="USD")],[*HEADER[:-1],header])
    assert not post(c,body)["ticket"]
    assert not post(c,body|{"mapping":{"currency":-1}})["ticket"]


@pytest.mark.parametrize("header",["银行账号","身份证号","收款账号","付款金额（万元）","金额(USD)","金额（分）"])
def test_reject_unsupported_column_types(c,header):
    post(c,upload(c,[[*BASE[0],"100"]],[*HEADER,header]),400)


def test_inline_corrections_and_ticket_binding(c):
    body=upload(c,[change(BASE[0],amount="6.789")])
    assert post(c,body)["errors"]
    fixed=body|dict(edits=[dict(row=2,field="amount",value="6.79")])
    r=inspect_book(c,fixed)
    assert r["rows"][0]["original"]=={"amount":"6.789"} and r["summary"]["paid"]=="6.79"
    token=post(c,fixed)["ticket"]
    post(c,body|dict(ticket=token),409)
    post(c,fixed|dict(mapping={"amount":5},ticket=token),409)
    post(c,upload(c,ticket=token),409)


@pytest.mark.parametrize("edit",[{"row":2,"field":"currency","value":"CNY"},
    {"row":1,"field":"ref","value":"123"},{"row":2,"field":"unknown","value":"123"}])
def test_only_mapped_cells_correctable(c,edit):
    post(c,upload(c,edits=[edit]),400)


def test_session_role_and_permission(c):
    body=upload(c)
    token=post(c,body)["ticket"]
    other=LocalClient(c.base)
    post(other,body,403)
    boot(other)
    post(other,body|{"ticket":token},409)
    send(c,"role",{"role":"auditor"})
    send(c,"role",{"role":"admin"})
    post(c,body|{"ticket":token},409)
    assert inspect_book(c,body)["summary"]["unique"]==3
    post(c,body,403,{})
    post(c,body,403,HEAD|{"Origin":"https://example.invalid"})
    post(c,body|{"revision":c.snap["revision"]+1},409)
    post(c,body|{"role":"admin"},400)


def test_redaction_and_batch_size(c):
    for content in ["0","SECRET-INPUT-??",base64.b64encode(b'not a worksheet').decode()]:
        r=post(c,upload(c,content=content,kind="xlsx"),400)
        assert content not in str(r) or content=="0"
    post(c,upload(c,[BASE[0]]*501),400)
    post(c,upload(c,[],HEADER),400)
    post(c,upload(c,headers=HEADER+["x"]*24),400)
    assert post(c,upload(c,[BASE[0]]*500))["size"]==500


def test_strict_upload_rejects_negative_or_malformed(c):
    for data in (b"\xff\xff",b"a,b\n12,5,6",b"a,b\nab,\x00",b"=a,b\nx,y",b"aa,a\n"+b"1"*257+b",z"):
        post(c,upload(c,content=base64.b64encode(data).decode()),400)
    post(c,upload(c,kind="xls"),400)


def test_download_identical(c):
    from urllib.request import build_opener,ProxyHandler
    with build_opener(ProxyHandler({})).open(c.base+"/interview/payment-sample.xlsx",timeout=5) as response:
        assert response.read()==SAMPLE.read_bytes() and response.headers["Cache-Control"]=="no-store"


# Isolated parser fixtures. Only generate byte streams in memory, no Excel engine.
def package(c,mutation="",**more):
    from zipfile import ZipFile
    from xml.etree import ElementTree as ET
    from spendguard.app.studio_sheet import NS
    with ZipFile(SAMPLE) as z:
        parts={n:z.read(n) for n in z.namelist()}
    path="xl/worksheets/sheet1.xml"
    sheet=ET.fromstring(parts[path])
    row=sheet.find(NS+"sheetData")[1]
    if mutation=="formula":
        ET.SubElement(row[5],NS+"f").text="10000*2"
    if mutation=="hidden":
        row.set("hidden","1")
    if mutation=="hidden_col":
        sheet.find(NS+"cols")[0].set("hidden","1")
    if mutation=="duplicate":
        row[3].set("r","C2")
    if mutation=="address":
        row[3].set("r","D3")
    if mutation=="cell_error":
        row[4].set("t","e")
    if mutation=="missing":
        row.remove(row[5])
    if mutation=="inline":
        row[0].clear()
        row[0].attrib.update(r="A2",t="inlineStr")
        ET.SubElement(ET.SubElement(row[0],NS+"is"),NS+"t").text="测试01"
    if mutation=="shared":
        row[0].set("t","s")
        row[0].find(NS+"v").text="0"
        parts["xl/sharedStrings.xml"]=f'<sst xmlns="{NS[1:-1]}"><si><r><t>测试</t></r><r><t>01</t></r></si></sst>'.encode()
    if mutation=="1904":
        row[1].set("t","n")
        row[1].find(NS+"v").text="1"
        wb=ET.fromstring(parts["xl/workbook.xml"])
        wb.insert(0,ET.Element(NS+"workbookPr",date1904="1"))
        parts["xl/workbook.xml"]=ET.tostring(wb,encoding="utf-8")
    if mutation=="multiple":
        from copy import deepcopy
        from spendguard.app.studio_sheet import REL
        wb=ET.fromstring(parts["xl/workbook.xml"])
        sheets=wb.find(NS+"sheets")
        extra=deepcopy(sheets[0])
        extra.set("name","第二页")
        extra.set("sheetId","2")
        extra.set(REL,"second")
        sheets.append(extra)
        parts["xl/workbook.xml"]=ET.tostring(wb,encoding="utf-8")
        links=ET.fromstring(parts["xl/_rels/workbook.xml.rels"])
        extra=deepcopy(next(x for x in links if x.get("Type").endswith("/worksheet")))
        extra.set("Id","second")
        extra.set("Target","worksheets/sheet2.xml")
        links.append(extra)
        parts["xl/_rels/workbook.xml.rels"]=ET.tostring(links,encoding="utf-8")
        parts["xl/worksheets/sheet2.xml"]=parts[path]
        # The first tab is instructions with no data. Selecting the second must still work.
        sheet.find(NS+"sheetData").clear()
    parts[path]=ET.tostring(sheet,encoding="utf-8")
    if mutation=="doctype":
        parts[path]=b"<!DOCTYPE worksheet>"+parts[path]
    if mutation=="external":
        parts["_rels/.rels"]=b'<Relationships><Relationship TargetMode="External" Target="https://example.invalid" /></Relationships>'
    if mutation=="macro":
        parts["xl/vbaProject.bin"]=b"no executable data"
    if mutation=="directory":
        parts["../other.xml"]=b"invalid"
    if mutation=="large":
        parts["xl/worksheets/sheet2.xml"]=b" "*4500000
    buf=io.BytesIO()
    with ZipFile(buf,"w",compression=8) as z:
        for name,data in parts.items():
            z.writestr(name,data)
    return upload(c,kind="xlsx",content=base64.b64encode(buf.getvalue()).decode(),**more)


@pytest.mark.parametrize("kind",["macro","doctype","external","directory","formula","hidden","hidden_col",
                                 "address","duplicate","cell_error","large"])
def test_workbook_rejections(c,kind):
    detail=post(c,package(c,kind),400)
    assert "application/" not in str(detail)
    assert "测试01" not in str(detail)


@pytest.mark.parametrize("kind",["inline","shared"])
def test_shared_and_inline(c,kind):
    data=post(c,package(c,kind))
    assert data["rows"][0]["ref"]=="测试01"


def test_excel_1904(c):
    data=post(c,package(c,"1904"))
    assert data["rows"][0]["day"]=="1904-01-02"


def test_sparse_columns_do_not_slide(c):
    data=post(c,package(c,"missing"))
    assert data["errors"][0]["field"]=="amount" and data["rows"][0]["status"]=="已付"


def test_select_sheet_before_inspecting(c):
    body=package(c,"multiple")
    initial=post(c,body)
    assert initial["sheets"]==["合成付款明细","第二页"] and not initial["ticket"]
    result=inspect_book(c,body|{"sheet":"第二页"})
    assert result["sheet"]=="第二页" and len(result["findings"])==5
    post(c,body|{"sheet":"不存在"},400)


@pytest.mark.parametrize("name",["公司","企业名称","账套","付款主体","公司代码","company","tenant_id"])
def test_no_cross_entity_aggregation(c,name):
    header=HEADER+[name]
    body=upload(c,[r+[company] for r,company in zip(BASE,("甲","乙","甲"))],header)
    post(c,body,400)
    post(c,upload(c,[BASE[0]+["甲"],BASE[1]+[""]],header),400)
    same=upload(c,[r+["甲"] for r in BASE],header)
    assert inspect_book(c,same)["summary"]["affected"]==1


def test_ignored_foreign_mark_and_amount_unit(c):
    post(c,upload(c,[BASE[0]+["JPY"]],HEADER+["币值"]),400)
    post(c,upload(c,headers=HEADER[:5]+["金额（万元）"]+HEADER[6:]),400)


def test_confirm_rechecks_version_during_execution(c,monkeypatch):
    from spendguard.app.studio import Store
    from spendguard.app.workspace import WorkspaceError
    body=upload(c)
    signed=body|dict(ticket=post(c,body)["ticket"])
    previous=Store.snapshot
    calls=[]
    def changed(store,expected=None):
        if expected is not None:
            calls.append(expected)
            if len(calls)==2:
                raise WorkspaceError("演示资料有变动",409)
        return previous(store,expected)
    monkeypatch.setattr(Store,"snapshot",changed)
    reply=post(c,signed,409)
    assert "summary" not in reply and "findings" not in reply


def test_full_capacity_distinct_rows(c):
    rows=[change(BASE[0],ref=f"ID-{n}",invoice=f"FP-{n}",amount="0.01") for n in range(500)]
    report=inspect_book(c,upload(c,rows))
    assert report["summary"]["paid"]=="5.00" and not report["findings"]


@pytest.mark.parametrize("mode,expected",[("complete",3),("limit",2),("disconnect",1),("expect",0),("get",0)])
def test_rejected_body_drain_is_bounded(mode,expected):
    import asyncio
    from starlette.requests import Request
    from spendguard.app.studio import discard_rejected_body
    calls=[]
    async def receive():
        calls.append(1)
        if mode=="disconnect":
            return {"type":"http.disconnect"}
        assert len(calls)<=3
        return {"type":"http.request","body":b"x"*(32768 if mode=="limit" else 8),"more_body":len(calls)<3}
    request=Request({"type":"http","method":"GET" if mode=="get" else "POST",
                     "headers":[(b"expect",b"100-continue")] if mode=="expect" else []},receive)
    asyncio.run(discard_rejected_body(request))
    assert len(calls)==expected


def test_rejected_body_times_out():
    import asyncio
    from starlette.requests import Request
    from spendguard.app.studio import discard_rejected_body
    cancelled=[]
    async def receive():
        try:
            await asyncio.sleep(3)
        finally:
            cancelled.append(True)
        raise AssertionError("stream was not bounded")
    req=Request({"type":"http","method":"POST","headers":[]},receive)
    asyncio.run(discard_rejected_body(req))
    assert cancelled==[True]
