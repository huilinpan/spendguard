// SG-44. Offline handler observations only. Browser observations are recorded separately.
const assert = require('node:assert/strict');
const fs = require('node:fs'), vm = require('node:vm'), path = require('node:path');
const source = file => fs.readFileSync(path.resolve(__dirname,'../app/static',file),'utf8');
const html = source('ingest.html'), nodes = new Map();
function element(tag) {
  return {tag, value:'', children:[], hidden:false, dataset:{}, textContent:'',
    append(...args){this.children.push(...args);},
    replaceChildren(...args){this.children = args; this.textContent='';},
    reset(){this.value='';}, addEventListener(k,f){this['on'+k]=f;},
    querySelectorAll(name){return this.children.flatMap(c=>[c,...(c.querySelectorAll?.(name)||[])]).filter(c=>c.tag===name);}
  };
}
function get(id) {
  assert.ok(html.includes('id="'+id+'"'),id);
  if (!nodes.has(id)) nodes.set(id,element(id));
  return nodes.get(id);
}
const document = {...element('document'),body:element('body'),getElementById:get,createElement:element};
const window={}, ctx={document,window,URLSearchParams,accountSwitchPending:false};
const amount={amount:'100.00',currency:'CNY'};
const plan={plan_id:'A',name:'A',feasible:true,total_cost:amount,total_gap:amount,ending_balance:amount,
  min_consolidated_balance:amount,min_account_balance:amount,daily_series:[],conflicts:[],
  transfer_suggestions:[],schedule_moves:[],assumptions:[]};
const rights={admin:['audit','export','manage'],operator:['submit'],approver:['approve'],
              cashier:['register'],auditor:['audit','export']};
let account;
ctx.workspaceAPI=async url=>{
  if(url==='/api/team')return {members:[]};
  if(url==='/api/approvals'){
    const policy={threshold:'5000.00',reviewers:['first','second'],version:1};
    const item={report_id:'1'.repeat(64),version:1,flow:'F',contract_no:'C',request_no:'R',
      status:'pending',step:0,reviewers:policy.reviewers,submitter:'op',events:[],amount:account.amount};
    return {policy,choices:[item],tasks:account.role==='approver'?['F']:account.role==='cashier'?['G']:[],
      requests:[item,{...item,flow:'G',status:'approved'}]};
  }
  if(url==='/api/policies/docs')return {version:1,documents:[],restricted_count:0,role:account.role};
  if(url==='/api/treasury/plans/confirmations')return {version:0,confirmations:[]};
  if(url==='/api/treasury/plans/compare')return {baseline:plan,candidates:[],recommended_plan_id:'A'};
  throw Error('Unexpected endpoint');
};
for(const file of ['team','approvals','assistant','treasury']) vm.runInNewContext(source(file+'.js'),ctx);
const find=(id,text)=>get(id).querySelectorAll('button').find(x=>x.textContent===text&&!x.hidden);
async function roleMatrix() {
  const rows=[];
  for(const tag of ['a','b'])for(const [role,permissions] of Object.entries(rights)){
    account={role,permissions,actor:tag+role,company:'同名合成',member_version:1,
      audit_day:'2026-06-20',amount:tag==='a'?'6000.00':'5900.00'};
    get('trMode').value='workpaper';
    get('asMode').value='policy';
    for(const ui of ['Team','Approval','Treasury','Assistant'])window[ui+'UI'].sync(account,true);
    await get('approvalRefresh').onclick();
    await window.AssistantUI.runPrimary();
    assert.match(get('asStatus').textContent,/可见制度/);
    const publish=!!find('asTools','发布制度新版本');
    get('asMode').value='alerts';get('asMode').onchange();
    const scan=!get('asAction').hidden;
    get('asMode').value='plan';get('asMode').onchange();
    await window.AssistantUI.runPrimary();
    await find('asTools','只读比较方案').onclick();
    const observed={audit:!get('teamLog').hidden,publish,submit:!get('approvalSubmit').hidden,
      approve:!!find('approvalRows','批准'),reserve:!!find('approvalRows','登记在途'),scan,
      confirm:!!find('asTools','仅记录确认，不转账'),export:!get('trExport').hidden};
    const expected={audit:['admin','auditor'].includes(role),publish:role==='admin',
      submit:role==='operator',approve:role==='approver',reserve:role==='cashier',scan:role==='operator',
      confirm:role==='approver',export:['admin','auditor'].includes(role)};
    assert.deepEqual(observed,expected,tag+role);
    rows.push({company:tag,role,observed});
  }
  console.log(JSON.stringify(rows));
}

async function revoke() {
  let resets=0,release,refreshes=0;
  const restricted=['Team','Approval','Treasury','Finance','Assistant'];
  const state={document,$:get,window:{},accountSwitchPending:false,
    resetForAccountIdentityChange(){resets++;},fetch:async url=>{
      if(url==='/api/workspace'){refreshes++;return new Promise(resolve=>{release=resolve;});}
      return {ok:false,status:401,json:async()=>({error:'expired'})};
    }};
  for(const name of restricted)state.window[name+'UI']={clear(){this.cleared=true;}};
  state.window.BudgetUI = {enable(on,reset){this.cleared=!on && reset;}};
  vm.runInNewContext(source('workspace.js'),state);
  vm.runInNewContext("workspaceIdentity='a/1';initialized=true",state);
  await assert.rejects(state.workspaceAPI('/api/alerts/scan',{}),e=>e.status===401);
  assert.equal(resets,1,'old workspace remains visible after revocation');
  assert.ok(state.window.BudgetUI.cleared);
  for(const name of restricted)assert.ok(state.window[name+'UI'].cleared);
  release({ok:true,json:async()=>({actor:'old',company:'old',member_version:1})});
  await new Promise(resolve=>setImmediate(resolve));
  assert.notEqual(get('spaceName').textContent,'old');
  assert.equal(refreshes,1);
  vm.runInNewContext("workspaceIdentity='b/1'",state);
  const old=state.workspaceAPI('/api/approvals');
  vm.runInNewContext("workspaceIdentity='c/1'",state);
  await assert.rejects(old);
  assert.equal(resets,1,'late denial cleared the new workspace');
}
roleMatrix().then(revoke).catch(e=>{console.error(e);process.exitCode=1;});
