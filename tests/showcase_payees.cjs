// Execute the enterprise controls with offline API responses and no browser storage.
const assert = require('node:assert/strict');
const fs = require('node:fs'), vm = require('node:vm'), path = require('node:path');
const base = path.join(__dirname, '../app/static');
const html = fs.readFileSync(path.join(base, 'ingest.html'), 'utf8');
const js = fs.readFileSync(path.join(base, 'payees.js'), 'utf8');
const nodes = {};
function element(tag) {
  return {tag, children:[], value:'', hidden:false, dataset:{},
    querySelectorAll(name) {return this.children.flatMap(c=>c.tag===name?[c]:c.querySelectorAll(name))},
    addEventListener(name,fn){this['on'+name]=fn}, append(c){this.children.push(c)},
    replaceChildren(){this.children=[]},reset(){this.formData={}}};
}
function $(id) {
  assert.ok(html.includes('id="'+id+'"'), 'Missing '+id);
  return nodes[id] ||= element('div');
}
const document = {...element('document'), createElement:element};
const window = {};
const calls = [];
const env = {window, document, $, localPreview:false, accountSwitchPending:false, identityEpoch:0,
  URLSearchParams, confirm:()=>true, invalidate(){}, FormData:function(form){return Object.entries(form.formData)},
  workspaceAPI:async (url,body)=>{
    calls.push({url,body});
    if (body) return {};
    const posted = calls.filter(c=>c.body).length;
    return {version:posted, as_of:'2026-03-15', supplier:'<合成供应商>',effective_version:posted===2?1:null,
      records:posted?[{proposal_id:'test-id',version:1,masked:'****0123',effective_from:'2026-03-15',
        status:posted===1?'pending':'approved'}]:[]};
  }};
vm.runInNewContext(js,{localPreview:true});
vm.runInNewContext(js,env);
const ui = window.PayeeUI;
const tick = () => new Promise(resolve=>setImmediate(resolve));
(async()=>{
  ui.enable(true);
  $('asOf').value='2026-03-15';
  $('payeeSupplier').value='<合成供应商>';
  await $('payeeRead').onclick();
  assert.match(calls[0].url,/as_of=2026-03-15/);
  assert.equal($('payeeProposal').hidden,false);
  const account={bank_name:'合成行',account_name:'合成户名',account_no:'010000000123'};
  $('payeeProposal').formData={...account,effective_from:'2026-03-15',contract_no:''};
  $('payeeProposal').onsubmit({preventDefault(){}});
  await tick();
  assert.equal(calls[1].body.version,0);
  assert.equal(calls[1].body.account.account_no,account.account_no);
  assert.ok(!$('payeeDecision').hidden && $('payeeProposal').hidden);
  assert.match($('payeeVersions').children[0].textContent,/\*\*\*\*0123.*待审批/);
  assert.ok(!$('payeeVersions').children[0].textContent.includes(account.account_no));
  $('payeeDecision').formData={status:'approved',reference:'REF1',reviewer:'R1'};
  $('payeeDecision').onsubmit({preventDefault(){}});
  await tick();
  assert.equal(calls[3].body.version,1);
  assert.equal(calls[3].body.proposal_id,'test-id');
  assert.match($('payeeStatus').textContent,/有效备案 v1/);
  assert.equal(ui.documents(),undefined);
  const inputs=$('requestAccount').querySelectorAll('input');
  inputs[0].value=account.bank_name;
  assert.throws(()=>ui.documents(),/补齐/);
  for (const input of inputs) input.value=account[input.name];
  assert.equal(inputs[2].type,'password');
  assert.equal(ui.documents().payment_request.account_no,account.account_no);
  assert.equal(ui.documents().contract,null);
  const inflight=$('payeeRead').onclick();
  document['on'+'sg:account-switch']({detail:{phase:'pending'}});
  await inflight;
  assert.ok($('payeeBook').hidden && $('payeeAudit').hidden);
  assert.equal($('payeeVersions').children.length,0);
  assert.ok(inputs.every(i=>i.value===''));
  console.log('PASS supplier lookup, masked versions, proposal and decision, independent accounts, switch isolation');
})().catch(err=>{console.error(err);process.exitCode=1});
