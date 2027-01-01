// Exercise the real ledger module with controllable transports. Browser tests cover DOM rendering.
const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm'),path=require('node:path');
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
const account=source('accounting.js'),report=source('gl_reports.js');
for(const id of ['glPanel','glTabs','glFilters','glStatus','glResults']) assert.ok(source('ingest.html').includes('id="'+id+'"'));
for(const code of [account,report]) {
  assert.doesNotMatch(code,/innerHTML|parseFloat|toFixed/);
  vm.runInNewContext(code,ctx);
}
const ui=window.AccountingUI;
const who=(actor,read=false)=>({actor,company:'同名',scope_context:actor,permissions:read?['read','read_statements']:['read']});
const sync=(k,read=false)=>ui.sync(who(k,read),true);
const tick=()=>new Promise(resolve=>setImmediate(resolve));
const ledgers=()=>({ledgers:[{ledger_id:'L',accounts:{},periods:{'2026-07':{period:'2026-07',status:'open',start_date:'2026-07-01'}},
  enabled:true,version:9,current_capabilities:['prepare_voucher']}]});
function answer(path,data) {
  const req=requests.shift();
  assert.ok(req?.url.includes(path),path);req.resolve(data);
}
(async()=>{
  sync('op');
  assert.equal(el('glTabs').children.length,7);
  await ui.open('statements');assert.equal(requests.length,0);
  const first=ui.open('vouchers');
  answer('ledgers',ledgers());await tick();
  answer('vouchers',{vouchers:[],voucher_version:4,coa_version:9});
  answer('mappings',{stale_vouchers:[]});await tick();
  answer('/workspace',who('op'));await first;
  const draft=el('glResults').children.find(x=>x.tag==='form');
  const fields=draft.querySelectorAll('[name]');
  const amount='9007199254740993.01';
  fields.find(x=>x.name==='debit').value=amount;
  fields.filter(x=>x.name==='credit')[1].value=amount;
  const event={preventDefault(){}};
  const write=draft.onsubmit(event);
  await draft.onsubmit(event);
  assert.equal(requests.length,1);
  assert.equal(requests[0].body.lines[0].debit,amount);
  assert.equal(requests[0].body.lines[1].credit,amount);
  assert.equal(requests[0].body.voucher_version,4);
  sync('audit',true);
  answer('vouchers/draft',{});await write;
  assert.equal(el('glResults').children.length,0);
  assert.equal(el('glTabs').children.length,8);
  const old=ui.open('statements');
  answer('ledgers',ledgers());await tick();
  answer('period-close',{});answer('statements',{});
  await tick();answer('/workspace',{...who('audit',true),scope_restricted:true});await old;
  assert.ok(el('glPanel').hidden);
  sync('other',true);
  const late=ui.open('setup');
  events['sg:account-switch']({detail:{phase:'pending'}});
  answer('ledgers',{ledgers:[]});await late;
  assert.equal(el('glTabs').children.length,0);
  assert.equal(requests.length,0);
  console.log('PASS ledger guards, exact transport, duplicate submit, revocation and cross-company responses');
})().catch(err=>{console.error(err);process.exitCode=1;});
