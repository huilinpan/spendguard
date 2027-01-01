// SG-26/27 · offline DOM and role transitions without cookies or real data
const assert = require('node:assert/strict');
const fs = require('node:fs'), vm = require('node:vm'), path = require('node:path');
const base = path.resolve(__dirname,'../app/static');
const html = fs.readFileSync(path.join(base,'ingest.html'),'utf8');
const nodes = new Map(), handlers = {}, calls = [];
function createElement(tag) {
  return {tag, children:[], textContent:'', hidden:true, open:false, value:'',
    append(...items){this.children.push(...items);},
    replaceChildren(...items){this.children=items;this.textContent='';},
    querySelectorAll(name){return this.children.flatMap(k=>[k,...k.querySelectorAll(name)]).filter(k=>k.tag===name);}
  };
}
function get(id){
  assert.ok(html.includes('id="'+id+'"'), 'missing element ' + id);
  if (!nodes.has(id)) nodes.set(id,createElement('div'));
  return nodes.get(id);
}
const cfg = {version:1, threshold:'6000.00',reviewers:['first','second'],elevate_risk:true};
const item = {report_id:'1'.repeat(64),version:1,flow:'F',contract_no:'C',request_no:'REQ',
  status:'pending',step:0,reviewers:cfg.reviewers,submitter:'operator',events:[],amount:'6000.00'};
const queue = {policy:cfg,tasks:['F'],requests:[item],choices:[item]};
const context = {window:{},document:{body:{dataset:{}},getElementById:get,createElement,
  addEventListener:(key,fn)=>{handlers[key]=fn;}},accountSwitchPending:false,confirm:()=>true,prompt:()=>'请补件',
  workspaceAPI:async(url,body)=>{
    calls.push({url,body});
    if(url==='/api/team') return {members:[{role:'approver',active:true,login:'一审',actor:'first'}]};
    return queue;
  }};
vm.runInNewContext(fs.readFileSync(path.join(base,'approvals.js'),'utf8'),context);
const ui=context.window.ApprovalUI, refresh=()=>get('approvalRefresh').onclick();
const as=role=>ui.sync({role,actor:role,member_version:1,company:'合成'},true);
const buttons=()=>get('approvalRows').querySelectorAll('button');
const click=label=>buttons().find(b=>b.textContent===label).onclick();
(async()=>{
  as('solo');
  assert.ok(get('approvalPanel').hidden);
  as('admin');
  await refresh();
  assert.ok(!get('approvalPolicy').hidden && get('approvalSubmit').hidden);
  const picks=get('approvalReviewers').querySelectorAll('select');
  assert.equal(picks.length,5);
  picks[1].value='first';
  await get('approvalPolicy').onsubmit({preventDefault(){}});
  assert.match(get('approvalMessage').textContent,/不同/);
  as('operator');
  await refresh();
  assert.ok(get('approvalPolicy').hidden && !get('approvalSubmit').hidden);
  await click('撤回');
  assert.equal(calls.at(-2).url,'/api/approvals/withdraw');
  as('approver');
  await refresh();
  await click('退回补件');
  const decision=calls.at(-2);
  assert.equal(decision.body.note,'请补件');
  assert.equal(decision.body.version,1);
  assert.ok(!('actor' in decision.body));
  item.status='approved';
  item.step=2;
  as('cashier');
  await refresh();
  await click('登记在途');
  assert.equal(calls.at(-2).url,'/api/ledger/reserve/'+item.report_id);
  as('auditor');
  await refresh();
  assert.deepEqual(buttons().map(b=>b.textContent),['核对报告']);
  let release;
  context.workspaceAPI=()=>new Promise(r=>{release=r;});
  const waiting=refresh();
  handlers['sg:account-switch']({detail:{phase:'pending'}});
  handlers['sg:account-switch']({detail:{phase:'success'}});
  release(queue);
  await waiting;
  assert.equal(get('approvalRows').children.length,0);
  assert.ok(get('approvalPanel').hidden);
  assert.match(html,/window.ApprovalUI\?\.clear\(\)/);
  console.log('PASS policy order, withdraw, return, cashier registration, read-only audit and late response');
})().catch(err=>{console.error(err);process.exitCode=1;});
