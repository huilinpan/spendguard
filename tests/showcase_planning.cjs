// Real modules, synthetic responses. Verify exact transport and identity barriers without a browser.
const assert=require('node:assert/strict'), fs=require('node:fs'), path=require('node:path'), vm=require('node:vm');
const source=file=>fs.readFileSync(path.join(__dirname,'../app/static',file),'utf8');
const nodes={},events={},window={},requests=[];
class Element {
  constructor(tag){Object.assign(this,{tag,children:[],dataset:{},isConnected:true,hidden:false,textContent:'',value:''});}
  append(...items){this.children.push(...items);}
  replaceChildren(...items){this.children=items;this.textContent='';}
  setAttribute(k,v){this[k]=v;}
  addEventListener(k,v){this[k]=v;}
  querySelectorAll(key){return this.children.flatMap(n=>[n,...n.querySelectorAll('*')]).filter(n=>key==='*'||n.name);}
}
const el=id=>nodes[id]??=new Element(id);
const document={body:{dataset:{}},getElementById:el,createElement:tag=>new Element(tag),addEventListener:(k,f)=>events[k]=f};
const ctx={document,window,URLSearchParams,accountSwitchPending:false,Option:class extends Element {},confirm:()=>true,
  workspaceAPI:(url,body)=>new Promise(resolve=>requests.push({url,body,resolve})),refreshWorkspace:async()=>{}};
for(const file of ['accounting.js','evidence.js','planning.js']) {
  const code=source(file);
  assert.doesNotMatch(code,/innerHTML|parseFloat|toFixed/);
  vm.runInNewContext(code,ctx);
}
const next=actor=>({actor,role:'operator',company:'同名',scope_context:actor,permissions:['read','submit','archive_qa']});
const ui=window.PlanningUI;
const tick=()=>new Promise(resolve=>setImmediate(resolve));
function answer(path,data) {
  const req=requests.shift();
  assert.ok(req?.url.includes(path),path);req.resolve(data);
}
const frame=el('hiResults'),event={preventDefault(){}};
(async()=>{
  ui.sync({...next('a'),scope_restricted:true},true);
  assert.ok(el('hiPanel').hidden);
  ui.sync(next('a'),true);assert.equal(el('hiTabs').children.length,8);
  const open=ui.open('budget');
  const items=['A','B'].map(budget_id=>({budget_id,scope_kind:'department'}));
  Element.prototype.createTHead=Element.prototype.createTBody=()=>new Element('group');
  answer('budgets/rolling',{tiers:{company:[],department:items,project:[]},tier_totals:{department:{active:'0.00'}},
    budget_version:5,revision_version:2,revision_history:[],pending_changes:[]});
  await tick();answer('/workspace',next('a'));await open;
  const transfer=frame.children.find(e=>e.tag==='form');
  const fields=transfer.querySelectorAll('[name]');
  const amount='9007199254740993.01';
  for(const [name,value] of Object.entries({from_budget_id:'A',to_budget_id:'B',amount,reference:'X'}))
    fields.find(e=>e.name===name).value=value;
  const write=transfer.onsubmit(event);
  await transfer.onsubmit(event);
  assert.equal(requests.length,1);
  assert.equal(requests[0].body.amount,amount);
  assert.equal(requests[0].body.expected_budget_version,5);
  ui.sync(next('b'),true);answer('budgets/revisions',{});await write;
  assert.equal(frame.children.length,0);
  const late=ui.open('qa');
  answer('qa-workpapers',{version:1,workpapers:[{question:'private'}]});
  await tick();answer('/workspace',{...next('b'),scope_restricted:true});await late;
  assert.ok(el('hiPanel').hidden);assert.equal(frame.children.length,0);
  ui.sync(next('c'),true);
  const pending=ui.open('tools');
  events['sg:account-switch']({detail:{phase:'pending'}});
  answer('assistant/tools',{});await pending;
  assert.equal(el('hiTabs').children.length,0);
  assert.equal(requests.length,0);
  console.log('PASS planning: exact amount, double submit, switch, revocation, stale evidence');
})().catch(e=>{console.error(e);process.exitCode=1;});
