// Offline DOM tests for SG-46..49. No browser coverage is inferred.
const assert = require('node:assert/strict');
const vm = require('node:vm'), fs = require('node:fs'), path = require('node:path');
const read = file=>fs.readFileSync(path.join(__dirname,'../app/static',file),'utf8');
const html = read('ingest.html'), nodes = new Map();
function element(tag){
  return {tag,children:[],value:'',hidden:false,disabled:false,textContent:'',
    append(...children){this.children.push(...children);},
    replaceChildren(...children){this.children=children;this.textContent='';},
    setAttribute(){}};
}
function el(id){
  assert.ok(html.includes('id="'+id+'"'),id);
  if(!nodes.has(id))nodes.set(id,element(id));
  return nodes.get(id);
}
const handlers={}, calls=[], window={};
const document={body:{dataset:{}},getElementById:el,createElement:element,
  addEventListener:(k,fn)=>handlers[k]=fn};
let release,download,refresh=0;
const admin={actor:'a',role:'admin',company:'同名',permissions:['export','manage'],scope_context:'v0'};
const audit={actor:'b',role:'auditor',company:'同名',permissions:['export'],scope_context:'v1',
             scope_version:1,scope_restricted:true};
async function api(url,body){
  calls.push([url,body]);
  if(url==='/api/team/scope')return {version:0};
  if(url==='/api/team')return {members:[admin,audit].map(u=>({...u,version:1,active:true,login:'合成'+u.actor}))};
  if(url.endsWith('/preview'))return {members:2,enterprise:1,unmapped:1,unassigned:0,preview:'ok'};
  if(url.endsWith('/activate'))return {version:1};
  if(url.includes('/assistant?'))return new Promise(r=>release=r);
  throw Error('unexpected '+url);
}
vm.runInNewContext(read('scopes.js'),{window,document,accountSwitchPending:false,workspaceAPI:api,
  location:{assign(dest){download=dest;}},confirm:()=>true,refreshWorkspace:async()=>refresh++});
(async()=>{
  const ui=window.ScopeUI;
  ui.sync(admin,true);
  await el('scopeLoad').onclick();
  el('scopeDepts').value='RD,SALES';
  el('scopeProjects').value='P,RD,SALES';
  el('scopeInvoices').value='T1,RD,P';
  await el('scopePreview').onclick();
  let data=calls.at(-1)[1];
  assert.equal(data.grants[0].enterprise,true);
  assert.equal(data.grants[1].enterprise,false);
  assert.equal(data.invoices[0].project,'P');
  assert.equal(data.projects[0].departments.length,2);
  assert.equal(el('scopeApply').disabled,false);
  el('scopeEditor').oninput();
  assert.equal(el('scopeApply').disabled,true);
  await el('scopePreview').onclick();
  await el('scopeApply').onclick();
  assert.equal(refresh,1);
  assert.equal(calls.at(-1)[1].preview,'ok');
  ui.sync({...admin,scope_context:'limited',permissions:['export']},true);
  assert.ok(el('scopeAdmin').hidden);
  ui.sync(audit,true);
  assert.ok(el('scopeAdmin').hidden);
  assert.equal(el('scopeMembers').children.length,0);
  el('expenseQuery').value='C1';
  el('expenseExport').onclick();
  assert.equal(download,'/api/expenses/export?query=C1&context=v1');
  const pending=el('expenseAsk').onclick();
  ui.sync({...audit,scope_context:'v2',role:'operator',permissions:['submit']},true);
  release({answer:'OLD',formula:'OLD',references:[]});
  await pending;
  assert.equal(el('expenseAnswer').textContent,'');
  assert.equal(el('expenseQuery').value,'');
  assert.ok(el('expenseExport').hidden);
  handlers['sg:account-switch']({detail:{phase:'pending'}});
  assert.ok(el('scopePanel').hidden && el('expenseTools').hidden);
  console.log('PASS scope preview, opt-in, unassigned, export context and late reply');
})().catch(e=>{console.error(e);process.exitCode=1;});
