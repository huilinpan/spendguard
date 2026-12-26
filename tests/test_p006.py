import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
import pytest
from spendguard.app.contract_demo import CASES
from spendguard.app.web import create_app
from spendguard.app.workspace import Database
from spendguard.investigation.service import investigation_model
from spendguard.app.investigation_api import present_answer

async def get(path,method='GET'):
    app=create_app(database=Database())
    events=[]
    async def read():
        await asyncio.Event().wait()
    async def write(message):
        events.append(message)
    async with app.router.lifespan_context(app):
        await app(dict(type='http',asgi={'version':'3.0','spec_version':'2.4'},method=method,
            http_version='1.1',headers=[(b'host',b'localhost')],scheme='http',server=('localhost',80),
            client=('127.0.0.1',3000),path=path,root_path='',query_string=b''),read,write)
    return events[0]['status'],b''.join(x.get('body',b'') for x in events).decode()

@pytest.mark.parametrize('path,marker',[
    ('/','/contract-demo'),('/ingest','/contract-demo'),('/contract-demo','运行模拟调查'),
    ('/installment','<!'),('/cases','<!'),('/evidence','<!'),('/investigation.js','review.checked'),
    ('/api/cases','case_id')])
def test_http(path,marker):
    code,content=asyncio.run(get(path))
    assert code==200 and marker in content

@pytest.mark.parametrize('sid',CASES)
def test_demo(sid):
    code,content=asyncio.run(get('/api/contract-demo/'+sid))
    assert code==200
    result=json.loads(content)
    html=(Path(__file__).resolve().parents[1]/'app/static/contract-demo.html').read_text('utf8')
    data=json.JSONDecoder().raw_decode(html.split('const data=',1)[1])[0]
    witness=next(x for x in data if x['id']==sid)
    assert result['answer']==witness['new'] and result['calls']==witness['new_calls']
    assert result['mode']=='offline' and result['viewed']==witness['viewed']
    assert result['review']['checked']==len(witness['lines'])
    assert result['review']['cited']==len(witness['cited'])
    if witness['extra']:assert result['review']['corrections']==1
    if witness['expected']=='insufficient':assert result['review']['abstain'] and '背景摘录' in content

def test_unknown():
    assert asyncio.run(get('/api/contract-demo/P4-01'))[0]==404

def test_config():
    assert investigation_model(None).protocol_version=='a09-native-v1'
    candidate=investigation_model(None,contract_review=True)
    assert candidate.protocol_version=='a09-native-v4'
    assert candidate.v4.exclusive_finish and candidate.v4.related_review and candidate.v4.explain_abstention
    assert not candidate.v4.scope_guard


@pytest.mark.parametrize('sid', ['P4-06','P4-15','P4-27'])
def test_service_turn(monkeypatch,sid):
    from spendguard.app import contract_demo as demo
    from spendguard.investigation import service as svc
    from spendguard.investigation.source import load_contract
    from unittest.mock import Mock
    import hashlib
    import datetime
    case=CASES[sid]
    raw=''.join(f"第{'一二'[i]}条 {line}\n" for i,line in enumerate(case['lines'])).encode()
    digest=hashlib.sha256(raw).hexdigest()
    document=load_contract(raw,'demo.txt',expected_sha256=digest,source_type='txt')
    scope=svc.Scope(run_id='test-run',owner='test-owner',company='原野合成技术有限公司',
        report_key='RPT-SYN-01',report_as_of=datetime.date(2026,12,1),ledger_available=False,
        ledger_version=None,contract_hash=digest,allowed_tools=tuple(svc.ToolName))
    service=svc.InvestigationService(None,None,config=svc.ServiceConfig(contract_review=True))
    service.store=Mock()
    service.store.get_turn.return_value=SimpleNamespace(question=case['question'],cancel_requested=False,
                                                       state={},status='completed')
    service.store.run_scope.return_value=(scope.company,scope.model_dump(mode='json'))
    service.store.recent_answers.return_value=[]
    send=demo.scripted(case)
    monkeypatch.setattr(svc,'Workspace',lambda *a:None)
    monkeypatch.setattr(svc,'WorkspaceSource',lambda _:demo.DemoSource())
    monkeypatch.setattr(service,'_build_contract',lambda *a:document)
    monkeypatch.setattr(service,'_dispatch_model_call',lambda claim,*a,**kw:send(*a,**kw))
    result=service._run_turn(dict(owner=scope.owner,run_id=scope.run_id,turn_no=1,fence=1))
    answer=present_answer(1,service.store.finalize_turn.call_args.kwargs['answer'])
    assert result['status']=='completed' and answer['review']['checked']==2
    assert answer['review']==demo.execute(sid)['review']
    assert answer['answer']==demo.execute(sid)['answer']
