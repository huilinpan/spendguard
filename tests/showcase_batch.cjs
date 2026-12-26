// Offline controller tests. Stub DOM, file reads and transport, execute shipped sources.
const assert = require('node:assert/strict');
const fs = require('node:fs'), path = require('node:path'), vm = require('node:vm');
const root = path.join(__dirname, '..');
const read = name => fs.readFileSync(path.join(root, 'app/static', name), 'utf8');
const html = read('ingest.html'), js = html.split('<script>')[1].split('</script>')[0];
new vm.Script(js);
const slice = (a,b) => js.slice(js.indexOf(a),js.indexOf(b,js.indexOf(a)));
function element() {
  return {children:[], classList:{remove(){},add(){}}, lastElementChild:{}, add(){}, focus(){}, scrollIntoView(){},
    querySelector(){return element()}, setAttribute(){}, append(...xs){this.children.push(...xs)},
    replaceChildren(...xs){this.children=xs}};
}
const nodes=Object.fromEntries([...html.matchAll(/ id="([^"]+)"/g)].map(m=>[m[1],element()]));
const $=id=>nodes[id] ||= element();
const document={createElement:element,querySelector:$};
let hits=0, body;
const files = fs.readdirSync(path.join(root,'examples','documents')).sort().map(name=>({name,size:128}));
const box = {document, $, window:{addEventListener(){}}, Option:class {}, fileToBase64:async f=>f.name,
  renderFields(){}, updateStates(){}, fetch:async (route,options)=>{
    assert.equal(route,'/api/preview/batch');
    body=JSON.parse(options.body);
    if(++hits===1) return {ok:false,json:async()=>({error:'请更正分类'})};
    return {ok:true,json:async()=>({documents:Object.fromEntries(body.files.map(({doc_type:k})=>
      [k,{doc_type:k,session_id:k,draft:{fields:[{name:'field'}]},provider:'template',terms:'验收后全额'}]))})};
  }};
vm.runInNewContext(slice('const TYPES =','const localPreview')+
  slice('const TYPE_RULES','async function loadFile')+read('batch.js')+'\nenableBatchImport()', box);
const add=files=>{$('localFiles').files=files;$('localFiles').onchange()};
const drop=files=>$('batchDrop').ondrop({preventDefault(){},dataTransfer:{files}});
const set=(i,v)=>{const s=$('batchList').children[i].children[1];s.value=v;s.onchange()};
const size=()=>$('batchList').children.length;
(async()=>{
  assert.equal(box.suggestPaper('report.jpg'),'');
  assert.equal(box.suggestPaper('发票-合同.pdf'),'');
  assert.equal(box.suggestPaper('PO-012.docx'),'purchase_order');
  add([{name:'file.zip',size:9},{name:'abc.txt',size:0},{name:'file.jpg',size:3145729}]);
  assert.equal(size(),0);
  add(files.slice(0,3));
  box.confirm=()=>false;
  $('clearFiles').onclick();
  assert.equal(size(),3,'cancelling clear must retain files');
  box.confirm=()=>true;
  $('clearFiles').onclick();
  assert.equal(size(),0);
  add(files.slice(0,3));
  assert.match($('batchHint').textContent,/还缺发票、付款申请/);
  drop([files[0],files[4]]);
  assert.match($('batchHint').textContent,/重复/);
  add([files[3]]);
  assert.equal(size(),5);
  assert.match($('batchError').textContent,/最多五份/);
  $('batchList').children[3].children[2].onclick();
  drop([files[3]]);
  set(0,'');
  assert.equal($('importFiles').disabled,true);
  set(0,'contract');
  assert.equal($('importFiles').disabled,false);
  assert.equal(hits,0);
  console.log('PASS partial, drop, duplicate, remove, ambiguous, override, invalid type/size, no early submit');
  const first=$('importFiles').onclick();
  $('clearFiles').onclick();
  assert.equal(size(),5,'clear blocked while busy');
  await $('importFiles').onclick();
  await first;
  assert.equal(hits,1);
  assert.equal(size(),5,'failed import should retain all files');
  assert.match($('batchError').textContent,/请更正分类/);
  assert.equal(size(),5);
  assert.equal($('.wb-docs').hidden,true);
  await $('importFiles').onclick();
  assert.equal(new Set(body.files.map(x=>x.doc_type)).size,5);
  assert.equal($('terms').value,'验收后全额');
  assert.equal($('demoHistory').value,'missing');
  assert.equal(size(),0);
  assert.equal($('.wb-docs').hidden,false);
  assert.equal($('startCard').hidden,true);
  assert.equal($('batchError').textContent,'');
  console.log('PASS busy lock, retry retains files, five distinct drafts, payment terms, no simulated ledger');
})().catch(e=>{console.error(e);process.exitCode=1});
