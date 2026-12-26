import json
from pathlib import Path

import pytest
from spendguard.app.pages import render_page, STATIC

@pytest.mark.parametrize('route',['/', '/ingest','/cases','/installment','/contract-demo','/evaluation'])
def test_shared_shell(route):
    html=render_page(route,preview=True).decode()
    assert html.count('aria-label="主导航"')==1
    assert html.count(f'href="{route}" aria-current="page"')==2
    assert 'href="/docs"' not in html and 'href="/showcase.css"' in html
    assert '<!--NAV-->' not in html and '<!--FOOTER-->' not in html
    assert '<main' in html and 'id="main-content"' in html

def report():
    html=render_page('/evaluation',preview=True).decode()
    assert '/*ASSESSMENT*/' not in html
    return json.JSONDecoder().raw_decode(html.split('const dataset=',1)[1])[0]

def test_history():
    data=report()
    rows=data['rows']
    assert len(rows)==len({x['id'] for x in rows})==9
    assert {x['id'] for x in rows if not x['full']}=={'P4-06'}
    assert {x['id'] for x in rows if not x['first']}=={'P4-24','P4-28'}
    assert sum(x['correct'] for x in rows)==9
    assert sum(x['requests'] for x in rows)==data['requests']==40
    assert data['upper']=='0.268306' and data['estimate']=='0.02326404'
    assert data['stress'][0][1]==[22,67] and data['stress'][1][1]==[12,67]

def test_case_links():
    html=render_page('/contract-demo',preview=True).decode()
    items=json.JSONDecoder().raw_decode(html.split('const data=',1)[1])[0]
    assert {x['id'] for x in items}=={x['id'] for x in report()['rows']}
    assert "style-src 'self'" in html and "connect-src 'self'" in html
    for x in items:
        entry=next(r for r in report()['rows'] if r['id']==x['id'])
        assert entry['seen']==len(x['historical'])
        assert entry['total']==len(x['lines'])
        assert entry['refs']==len(x['cited'])
        assert entry['decision']==x['expected']
        assert entry['corrections']==x['corrections']

def test_no_live_resources():
    for name in ('index.html','contract-demo.html','evaluation.html','showcase.css'):
        body=(STATIC/name).read_text('utf8')
        assert 'https://' not in body and 'http://' not in body
