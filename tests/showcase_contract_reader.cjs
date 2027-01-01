// The browser uses these functions directly. All positions are Unicode code points.
const assert=require('node:assert/strict');
const {findText,outline,checkedQuote,checkedAnswer}=require('../app/static/contract-review.js');
const sha256='d'.repeat(64);
const pages=[
  {kind:'marker',number:3,text:'  第三条　支付\n😀付款 [1].* 付款'},
  {kind:'marker',number:9,text:'3.2 尾款需付款\n5.1 质保\n3.2 修订\n120000.00 元。'},
];
const data={sha256,pages};
const found=findText(pages,'付款');
assert.deepEqual(found.map(f=>f.page),[3,3,9]);
for(const hit of found) {
  const text=pages.find(p=>p.number===hit.page).text;
  assert.equal(Array.from(text).slice(hit.start,hit.end).join(''),'付款');
}
assert.equal(findText(pages,' [1].* ').length,1);
assert.deepEqual(findText(pages,'   '),[]);
assert.equal(findText(pages,'付\n款').length,0);
assert.equal(findText([{number:1,text:'😀😀😀'}],'😀')[2].start,2);
const index=outline(pages);
assert.deepEqual(index.map(x=>x.label),['第三条','3.2','5.1','3.2']);
assert.equal(index[0].start,2);
assert.equal(index[3].page,9);
const f={...found[0],sha256,kind:'marker',clause:''};
assert.ok(checkedQuote(data,f));
for(const change of [{kind:'pdf'},{page:1},{start:-1},{end:9999},{quote:'伪造'},{end:2.5},{sha256:'c'.repeat(64)}])
  assert.ok(!checkedQuote(data,{...f,...change}));
const context={sha256,page:f.page,start:f.start};
const a={sha256,citations:[f],context,mode:'offline',status:'grounded',followup:false};
assert.ok(checkedAnswer(data,a,null));
for(const change of [{status:'refused'},{mode:'fake'},{context:null},{citations:[]},
  {followup:true},{context:{...context,page:9}},{citations:[f,{...f,quote:'伪造'}]}])
  assert.ok(!checkedAnswer(data,{...a,...change},null));
assert.ok(checkedAnswer(data,{...a,context:null,status:'insufficient',citations:[]},null));
assert.ok(checkedAnswer(data,{...a,followup:true},context));
assert.ok(!checkedAnswer(data,{...a,followup:true},{...context,start:99}));
console.log('Q4 Unicode positions, literal search and source binding passed');
