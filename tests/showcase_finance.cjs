// Exercise the actual workbench script against offline synthetic DOM + HTTP doubles.
const assert = require('node:assert/strict');
const fs = require('node:fs'), vm = require('node:vm'), path = require('node:path');
const base = path.resolve(__dirname,'../app/static');
const html = fs.readFileSync(path.join(base,'ingest.html'),'utf8');
const nodes = new Map(), handlers = {}, calls = [];
function createElement(tag) {
  return {tag,children:[],value:'',textContent:'',hidden:false,open:false,
    append(...items){this.children.push(...items);},
    replaceChildren(...items){this.children=items;this.textContent='';},
    querySelectorAll(name){return this.children.flatMap(k=>[k,...k.querySelectorAll(name)]).filter(k=>k.tag===name);}};
}
const get = id=>{
  assert.equal(html.split('id="'+id+'"').length,2,'unique '+id);
  if (!nodes.has(id)) nodes.set(id,createElement('div'));
  return nodes.get(id);
};
const claim = {claim_no:'EX1',version:1,step:0,reviewers:['approver'],submitter:'operator',status:'pending',
  policy_version:1,amount:'0.01',review:{items:[{budget_id:'ALL'}]},claim:{department:'RD',lines:[]},events:[]};
const api = url=>{
  if (url.startsWith('/api/payables')) return {statements:[{supplier:'<img>',closing:'0.01'}],due:[],items:[]};
  if (url.startsWith('/api/expenses')) return {claims:[claim]};
  if (url.startsWith('/api/invoices')) return {items:[{face:{invoice_no:'N1',total:'100.01',purpose:'purchase'},remaining:'80.01',
    lifecycle:{credited_amount:'20.00',net_amount:'80.01',allocated_amount:'70.00',reversed_allocation_amount:'0.00',
      bank_refund_amount:'0.00',remaining_balance:'10.01',expense_claims:[],anomalies:[]},issues:['缺资料']}]};
  return {supplier:'甲',operators:['operator'],cases:[{case_id:'rr',evidence:['D1'],events:[],version:0}]};
};
const context = {window:{},document:{body:{dataset:{}},getElementById:get,createElement,
    addEventListener:(k,fn)=>{handlers[k]=fn;}},accountSwitchPending:false,prompt:()=>'合成说明',
    workspaceAPI:async(url,body)=>{calls.push({url,body});return api(url);}};
vm.runInNewContext(fs.readFileSync(path.join(base,'finance.js'),'utf8'),context);
const ui = context.window.FinanceUI;
const role = r=>ui.sync({role:r,actor:r,company:'合成',member_version:1,audit_day:'2026-12-26'},true);
const view = key=>{get('financePanel').open=true;get('finMode').value=key;return get('finMode').onchange();};
const buttons = ()=>get('finRows').querySelectorAll('button');
const click = label=>buttons().find(b=>b.textContent===label).onclick();
const submit = ()=>get('finForm').onsubmit({preventDefault(){}});
const input = (section,name)=>get(section).querySelectorAll('input').find(n=>n.name===name);
(async()=>{
  role('solo');
  assert.ok(get('financePanel').hidden);
  role('operator');
  await view('ap');
  assert.match(calls.at(-1).url,/start=2026-12-01&as_of=2026-12-26/);
  assert.equal(get('finRows').querySelectorAll('td')[0].textContent,'<img>');
  await view('invoice');
  assert.ok(!get('finForm').hidden);
  assert.ok(get('finRows').querySelectorAll('td').some(td=>td.textContent==='10.01'));
  input('finFields','total').value='0.01';
  await submit();
  assert.equal(calls.at(-2).body.total,'0.01');
  assert.equal(calls.at(-2).url,'/api/invoices/record');
  await view('expense');
  input('finLines','amount').value='6000.00';
  get('finAdd').onclick();
  await submit();
  assert.equal(calls.at(-2).body.lines.length,2);
  assert.equal(calls.at(-2).body.lines[0].amount,'6000.00');
  await click('撤回');
  assert.equal(calls.at(-2).url,'/api/expenses/withdraw');
  role('approver');
  await view('expense');
  assert.ok(get('finForm').hidden);
  await click('批准');
  assert.equal(calls.at(-2).url,'/api/expenses/decision');
  assert.ok(!('actor' in calls.at(-2).body));
  get('finParty').value='甲';
  await view('risk');
  await click('指派');
  assert.equal(calls.at(-2).body.responsible,'operator');
  assert.equal(calls.at(-2).url,'/api/supplier-risk/follow');
  claim.status='approved';
  role('cashier');
  await view('expense');
  await click('登记报销应付');
  assert.equal(calls.at(-2).url,'/api/expenses/register');
  role('auditor');
  await view('expense');
  assert.equal(buttons().length,0);
  assert.ok(get('finForm').hidden);
  let complete;
  context.workspaceAPI=()=>new Promise(resolve=>{complete=resolve;});
  const pending=view('invoice');
  handlers['sg:account-switch']({detail:{phase:'pending'}});
  complete(api('/api/invoices'));
  await pending;
  assert.equal(get('finRows').children.length,0);
  assert.ok(get('financePanel').hidden);
  console.log('SG-29..32 offline workbench roles, amount strings, actions and late responses OK');
})().catch(e=>{console.error(e);process.exitCode=1;});
