const assert=require('node:assert/strict'), fs=require('node:fs'),vm=require('node:vm'),path=require('node:path');
const read=k=>fs.readFileSync(path.join(__dirname,'../app/static',k),'utf8');
const html=read('ingest.html'), nodes=new Map(), listeners={};
let focus, returned, selected, calls=0;
class Element {
  constructor(tagName){ Object.assign(this,{tagName,hidden:false,children:[],textContent:'',value:''}); }
  replaceChildren(...a){this.children=a;this.textContent='';}
  append(...a){this.children.push(...a);}
  prepend(...a){this.children.unshift(...a);}
  remove(){}
  setAttribute(k,v){this[k]=v;}
  focus(){focus=this;}
  scrollIntoView(){}
  querySelector(){return this;}
  click(){return this.onclick?.();}
}
const el=id=>{
  assert.ok(html.includes('id="'+id+'"'),id);
  if(!nodes.has(id)) nodes.set(id,new Element(id));
  return nodes.get(id);
};
const document={body:{dataset:{}},getElementById:el,createElement:t=>new Element(t),
  addEventListener:(k,f)=>listeners[k]=f};
const window={ApprovalUI:{locate:k=>selected=k},ReconciliationUI:{loadAllocations:()=>calls++}};
const api=async url=>new Promise((resolve,reject)=>{returned={resolve,reject,url};});
function buttons(id){return el(id).children.filter(x=>x.tagName==='button');}
function choose(id,text){const b=buttons(id).find(b=>b.textContent.includes(text));assert.ok(b,text);return b.click();}
const ctx={window,document,workspaceAPI:api,accountSwitchPending:false};
(async()=>{
  assert.match(html,/id="roleDesk"/);
  vm.runInNewContext(read('desk.js'),ctx);
  const desk=window.DeskUI;
  function use(role,restricted=false){
    desk.sync({role,actor:role,company:'同名',scope_restricted:restricted,scope_context:role+restricted,
      permissions:role==='admin'?['manage','audit']:['read']},true);
  }
  desk.sync({},true);assert.ok(el('roleDesk').hidden);
  for(const [role,title,id] of [['operator','补件','batchCard'],['approver','核证','approvalPanel'],
    ['cashier','核销','reconciliationPanel'],['auditor','归档','archive'],['admin','撤权','teamPanel']]){
    use(role);assert.ok(!el('roleDesk').hidden);
    el('deskFilter').value=title;el('deskFilter').oninput();
    choose('deskRows',title);
    assert.equal(focus,el(id));
    el('deskBack').click();
    assert.equal(focus,el('deskFilter'));
    assert.equal(el('deskFilter').value,title);
  }
  assert.equal(calls,1);
  use('approver');
  const load=el('deskReload').click();returned.reject(Error('offline'));await load;
  assert.match(el('deskState').textContent,/重试/);
  const retry=el('deskReload').click();
  returned.resolve({tasks:['f'],requests:[{flow:'f',request_no:'REQ-1',contract_no:'CT',amount:'10.01',status:'pending'}]});
  await retry;choose('deskRows','REQ-1');assert.equal(selected,'f');
  el('deskBack').click();
  const late=el('deskReload').click();
  use('operator',true);
  returned.resolve({tasks:['f'],requests:[{flow:'f',request_no:'OLD'}]});await late;
  assert.ok(buttons('deskRows').every(b=>!b.textContent.includes('OLD')&&!b.textContent.includes('补件')));
  assert.ok(el('deskReload').hidden);
  choose('deskSections','业务单据');
  assert.equal(buttons('deskRows').length,1);
  listeners['sg:account-switch']({detail:{phase:'pending'}});
  assert.ok(el('roleDesk').hidden);assert.equal(el('deskFilter').value,'');
  assert.equal(buttons('deskRows').length,0);
  assert.match(read('workbench.css'),/\.desk-grid/);
  console.log('PASS 5 roles, tasks, focus return, permissions, retry, late result, switch');
})().catch(e=>{console.error(e.message.slice(0,140));process.exitCode=1;});
