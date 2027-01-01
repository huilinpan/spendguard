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
for(const file of ['accounting.js','delivery.js']) {
  const code=source(file);
  assert.doesNotMatch(code,/innerHTML|parseFloat|toFixed/);
  vm.runInNewContext(code,ctx);
}
const next=actor=>({actor,company:'同名',scope_context:actor,permissions:['read','register']});
const ui=window.DeliveryUI, frame=el('deliveryResults');
const tick=()=>new Promise(resolve=>setImmediate(resolve));
Element.prototype.createTHead=Element.prototype.createTBody=()=>new Element('group');
function answer(path,data) {
  const req=requests.shift();
  assert.ok(req?.url.includes(path),path);req.resolve(data);return req.body;
}
const find=key=>frame.querySelectorAll('*').find(e=>e.name===key||e.textContent===key);
(async()=>{
  ui.sync({...next('a'),scope_restricted:true},true);
  assert.ok(el('deliveryPanel').hidden);
  ui.sync(next('a'),true);assert.equal(el('deliveryTabs').children.length,1);
  ui.open('runtime');ui.open('export');assert.equal(requests.length,0);
  const ready=ui.open('exchange');
  answer('exchange/schema',{datasets:{},supported_versions:['v1','v2']});
  await tick();answer('/workspace',next('a'));await ready;
  const form=frame.children[0],raw='[{"original_amount":"9007199254740993.01"}]';
  find('format').value='json';find('payload').value=raw;find('batch_id').value='b';
  const submit=()=>form.onsubmit({preventDefault(){}});
  const checked=async()=>{
    const p=submit();
    const req=answer('exchange/preflight',{ok:true,would_insert:1,duplicate_skipped:0,manual_review_count:0});
    assert.equal(req.records_text,raw);assert.ok(!req.records);
    await tick();answer('/workspace',next('a'));await p;
  };
  await checked();
  find('payload').value='[]';
  find('确认整批导入').onclick();
  assert.equal(requests.length,0);assert.ok(!find('确认整批导入'));
  find('payload').value=raw;await checked();
  const save=find('确认整批导入');
  const p=save.onclick();save.onclick();
  assert.equal(requests.length,1);
  assert.equal(answer('exchange/import',{inserted_count:1}).records_text,raw);
  await tick();answer('/workspace',next('b'));await p;
  assert.ok(el('deliveryPanel').hidden && !frame.children.length);
  ui.sync({...next('b'),permissions:['read','audit','export']},true);
  assert.equal(el('deliveryTabs').children.length,3);
  const stale=ui.open('runtime');
  events['sg:account-switch']({detail:{phase:'pending'}});
  answer('ops/runtime',{});await stale;
  assert.equal(requests.length,0);assert.ok(!frame.children.length);
  console.log('Offline operations controls, exact payload, stale and duplicate requests passed');
})().catch(e=>{console.error(e);process.exitCode=1;});
