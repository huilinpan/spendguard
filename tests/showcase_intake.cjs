const assert=require('node:assert/strict'), fs=require('node:fs'),vm=require('node:vm'),path=require('node:path');
const read=k=>fs.readFileSync(path.join(__dirname,'../app/static',k),'utf8');
const html=read('ingest.html'), nodes=new Map(),listeners={};
class E {
  constructor(tag){Object.assign(this,{tag,children:[],value:'',textContent:''});}
  append(...a){this.children.push(...a);}
  prepend(...a){this.children.unshift(...a);}
  replaceChildren(...a){this.children=a;}
  setAttribute(k,v){this[k]=v;}
}
function el(id){
  assert.ok(html.includes('id="'+id+'"'),id);
  if(!nodes.has(id))nodes.set(id,new E(id));
  return nodes.get(id);
}
const document={body:{dataset:{}},createElement:t=>new E(t),getElementById:el,addEventListener:(k,f)=>listeners[k]=f};
const kinds=['contract','purchase_order','goods_receipt','invoice','payment_request'];
const docs={},window={},calls=[];
const pages=Object.fromEntries(kinds.map((k,i)=>[k,[i+1]]));
const documents=Object.fromEntries(kinds.map((k,i)=>[k,{session_id:'session-'+i,revision:0,pages:[i+1]}]));
const preview={errors:[],existing:[],groups:[{group_id:'GRP-01',procurement_key:'CT-A',pages_by_type:pages}],
  duplicate_pages:[],blank_or_noise_pages:[],unassigned_pages:[],preview:'v1'};
let expired=false,late=false,finish;
async function api(path,body){
  calls.push([path,body]);
  if(late)return new Promise(resolve=>finish=resolve);
  if(path.endsWith('preview'))return body.csv_text?{errors:[{row:2,field:'amount',reason:'精度错误'}]}:preview;
  if(path.endsWith('stage'))return {documents};
  if(expired)throw Error('expired');
  return {text:'ORIGINAL',sha256:'hash'};
}
const ctx={document,window,workspaceAPI:api,accountSwitchPending:false,TYPES:kinds.map(k=>[k]),
  DOCS:docs,uploadToken:{},version:0,nextUploadToken(){},replaceDocumentForUpload(){},
  rememberSessionRevision:()=>0,renderFields(){},updateStates(){},confirm:()=>true};
vm.runInNewContext(read('intake.js'),ctx);
(async()=>{
  const ui=window.IntakeUI, operator={actor:'op',permissions:['submit']};
  ui.sync(operator,true);
  el('intakeExample').onclick();
  await el('intakePreview').onclick();
  assert.equal(calls[0][1].pages.length,5);
  const fields=el('intakeGroups').children[0].children;
  const submit=fields.at(-1),toggle=fields.at(-2).children[0],note=fields.at(-3);
  assert.ok(submit.disabled);
  await submit.onclick(); assert.equal(calls.length,1);
  toggle.checked=true;note.value='核对';note.oninput();assert.ok(!submit.disabled);
  fields[1].children[0].oninput();assert.ok(submit.disabled&&!toggle.checked);
  toggle.checked=true;toggle.onchange();
  await submit.onclick();
  assert.equal(calls[1][1].verified,true);
  assert.equal(Object.keys(docs).length,5);assert.ok(Object.values(docs).every(d=>!d.confirmed));
  const link=el('intakeSources').children[0];
  await link.onclick();assert.match(el('intakeOriginal').textContent,/ORIGINAL/);
  expired=true; await link.onclick();assert.doesNotMatch(el('intakeOriginal').textContent,/ORIGINAL/);
  el('intakeFormat').value='csv';el('intakeFormat').oninput();
  el('intakeMap').value='page_no=页码\ntext=原文'; await el('intakePreview').onclick();
  assert.match(el('intakeState').textContent,/2 行 · amount/);
  late=true; const pending=el('intakePreview').onclick();
  listeners['sg:account-switch']({detail:{phase:'pending'}});finish(preview);await pending;
  assert.equal(el('intakeGroups').children.length,0);assert.equal(el('intakeText').value,'');
  ui.sync({...operator,scope_restricted:true},true);assert.ok(el('intakePanel').hidden);
  console.log('PASS intake review, manual edits, expired page, CSV errors and stale response');
})().catch(e=>{console.error(e.stack);process.exitCode=1;});
