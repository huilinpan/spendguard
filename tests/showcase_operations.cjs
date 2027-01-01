// D/E desk lifecycle. Real route, session and write checks are in scripts/sg_de_browser.py.
const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm'),path=require('node:path');
const source=name=>fs.readFileSync(path.resolve(__dirname,'../app/static',name),'utf8');
const nodes={},events={},window={};
class Element {
  constructor(tag) {
    Object.assign(this,{tag,children:[],dataset:{},hidden:false,isConnected:true,textContent:'',value:''});
  }
  append(...children) {this.children.push(...children);}
  replaceChildren(...children){this.children=children;this.textContent='';}
  setAttribute(k,v){this[k]=v;}
  addEventListener(k,fn){this[k]=fn;}
  querySelectorAll(key){
    return this.children.flatMap(n=>[n,...n.querySelectorAll('*')]).filter(n=>key==='*'||n.name);
  }
}
const el=id=>nodes[id]??=new Element(id);
const document={body:{dataset:{}},getElementById:el,createElement:tag=>new Element(tag),addEventListener:(k,f)=>events[k]=f};
const requests=[];
const ctx={document,window,URLSearchParams,accountSwitchPending:false,Option:class extends Element {},
  workspaceAPI:(url,body)=>new Promise(resolve=>requests.push({url,body,resolve})),refreshWorkspace:async()=>{}};
const html=source('ingest.html');
for(const id of ['operationsPanel','opTabs','opControls','opStatus','opResults']) assert.ok(html.includes('id="'+id+'"'));
vm.runInNewContext(source('operations.js'),ctx);
const ui=window.OperationsUI;
const identity=(key,restricted=false)=>({actor:key,scope_context:key,company:'同名',permissions:['read'],
  audit_day:'2026-12-29',scope_restricted:restricted});
const sync=(key,restricted=false)=>ui.sync(identity(key,restricted),true);
const submit=()=>el('opControls').children[0].onsubmit({preventDefault(){}});
(async()=>{
  ui.sync({},true);assert.equal(el('operationsPanel').hidden,true);
  sync('dept',true);assert.equal(el('operationsPanel').hidden,true);
  sync('a');
  assert.equal(el('opTabs').children.length,6);
  ui.open('monthly');
  const amount='9007199254740991.01';
  for(const input of el('opControls').querySelectorAll('[name]')){
    if(['planned','total'].includes(input.name)) input.value=amount;
    if(input.name==='count') input.value='3';
  }
  const first=submit();
  const monthly=requests.shift();
  assert.equal(monthly.body.total,amount);
  assert.equal(monthly.body.planned,amount);
  assert.equal(monthly.body.count,3);
  await submit();
  assert.equal(requests.length,0,'ignore duplicate submit');
  sync('b');
  monthly.resolve({reason:'旧企业消息',reliable:false});
  await first;
  assert.equal(el('opStatus').textContent,'');
  assert.equal(el('opResults').children.length,0);
  ui.open('statement');
  const late=submit();
  const item=requests.shift();
  assert.match(item.url,/receivables\/statement\?start=2026-12-01&as_of=2026-12-29/);
  item.resolve({statements:[]});
  await new Promise(r=>setImmediate(r));
  assert.equal(requests[0].url,'/api/workspace');
  requests.shift().resolve(identity('b',true));
  await late;
  assert.ok(el('operationsPanel').hidden);
  assert.equal(el('opControls').children.length,0);
  sync('c');
  ui.open('closing');
  const later=submit();
  events['sg:account-switch']({detail:{phase:'pending'}});
  requests.shift().resolve({});
  await later;
  assert.ok(el('operationsPanel').hidden);
  assert.equal(el('opTabs').children.length,0);
  console.log('PASS decimal transport, double-submit, late response, scope and company switch');
})().catch(err=>{console.error(err);process.exitCode=1;});
