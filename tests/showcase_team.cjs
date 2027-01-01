// SG-22/23/25 · Offline module with delayed API responses and a minimal DOM.
const assert = require('node:assert/strict');
const fs = require('node:fs'), vm = require('node:vm'), path = require('node:path');
const base = path.resolve(__dirname, '../app/static');
const html = fs.readFileSync(path.join(base, 'ingest.html'), 'utf8');
const nodes = new Map(), handlers = {};
function element() {
  return {hidden:true, children:[], textContent:'', value:'', dataset:{},
    append(...items) { this.children.push(...items); },
    replaceChildren(...items) { this.children = items; this.textContent = ''; },
    reset() { this.value = ''; }, setAttribute(){}, reportValidity(){ return true; }};
}
const get = id => {
  assert.ok(html.includes('id="' + id + '"'), 'missing element ' + id);
  if (!nodes.has(id)) nodes.set(id, element());
  return nodes.get(id);
};
const identity = {form:{id:'budgetAllocate'}};
const external = {form:{id:'payeeDecision'}};
const document = {body:element(), getElementById:get, createElement:element, querySelectorAll:()=>[identity,external],
  addEventListener:(key,fn)=>{handlers[key]=fn;}};
const context = {document, window:{}, accountSwitchPending:false, confirm:()=>true,
  workspaceAPI:async url=>{ throw Error('unexpected ' + url); }};
vm.runInNewContext(fs.readFileSync(path.join(base,'team.js'),'utf8'), context);
const ui = context.window.TeamUI;
const admin = {actor:'a', member_version:2, role:'admin', company:'同名', audit_day:'2026-12-27',
  accounts:true, permissions:['read','manage','audit','export']};
const audit = {...admin, actor:'b', role:'auditor', permissions:['audit','export','read']};
const operator = {...admin, actor:'c', role:'operator', permissions:['submit','read']};
const flush = () => new Promise(resolve=>setImmediate(resolve));
(async()=>{
  ui.sync({accounts:true},true);
  assert.ok(get('teamPanel').hidden && get('historyPanel').hidden && !get('joinOpen').hidden);
  ui.sync(admin,true);
  assert.ok(!get('teamManage').hidden && !get('teamLoad').hidden && !get('historyExport').hidden);
  let release;
  context.workspaceAPI = () => new Promise(r=>{release=r;});
  get('teamLoad').onclick();
  ui.sync(audit,true);
  release({members:[{actor:'a',login:'previous',role:'admin',active:true,version:2}]});
  await flush();
  assert.equal(get('teamList').children.length,0);
  assert.ok(get('teamManage').hidden && !get('teamLog').hidden);
  context.workspaceAPI = async url => {
    assert.equal(url,'/api/history/check?as_of=2026-12-27');
    return {as_of:'2026-12-27',ledger_version:2,budget_version:4,paid:'230.04',in_flight:'120.01',
      review_rows:1,issue_labels:{no_hold:'未见占用'}, rows:[
        {contract_no:'<合同甲>',request_no:'R',status:'in_flight',amount:'120.01',issues:[],event_ids:['abc']},
        {contract_no:'合同乙',request_no:'R',status:'paid',amount:'230.04',issues:['no_hold'],event_ids:[]}]};
  };
  get('historyOnly').checked=true;
  get('historyRead').onclick();
  await flush();
  assert.match(get('historyMessage').textContent,/已付 ¥230.04.*在途 ¥120.01/);
  const rows = () => get('historyRows').children[0].children[1].children;
  assert.equal(rows().length,1);
  get('historyOnly').checked=false;
  get('historyOnly').onchange();
  assert.equal(rows().length,2);
  assert.match(rows()[0].children[0].textContent,/<合同甲>/);
  ui.sync(operator,true);
  assert.equal(get('historyRows').children.length,0);
  assert.ok(get('teamLoad').hidden && get('teamManage').hidden && get('historyExport').hidden);
  assert.ok(identity.readOnly && identity.value === operator.actor && !external.value);
  context.workspaceAPI = () => new Promise(r=>{release=r;});
  get('historyRead').onclick();
  handlers['sg:account-switch']({detail:{phase:'pending'}});
  handlers['sg:account-switch']({detail:{phase:'success'}});
  release({rows:[]});
  await flush();
  assert.ok(get('teamPanel').hidden && get('historyPanel').hidden);
  assert.equal(get('historyMessage').textContent,'');
  assert.equal(identity.value,'');
  assert.ok(html.includes('window.TeamUI?.clear()'));
  console.log('PASS guest, roles, two contracts, history filter, same-name switch and stale responses');
})().catch(e=>{ console.error(e); process.exitCode=1; });
