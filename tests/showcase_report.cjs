// Run actual workbench functions with DOM doubles and offline responses.
const assert = require('node:assert/strict'), vm=require('node:vm');
const html = require('node:fs').readFileSync(require('node:path').join(__dirname,'../app/static/ingest.html'),'utf8');
function part(start,end) {
  const a=html.indexOf(start), b=html.indexOf(end,a);
  assert(a>=0 && b>a); return html.slice(a,b);
}
function element() {
  return {dataset:{},isConnected:true,disabled:false,hidden:false,focus(){this.focused=true},
    after(){},setAttribute(k,v){this[k]=v},classList:{toggle(){},contains(){return true}},scrollIntoView(){}};
}
const nodes={}, $=k=>nodes[k], print=element(), header=element(), layout=element();
for(const id of ['result','demoHistory','compareStatus','checkInvoice','invoiceAnswer','compareBook','boundBook','compareAudit']) nodes[id]=element();
$('result').querySelector=s=>s==='.report-head'?header:layout;
header.querySelector=()=>print;
layout.querySelector=element;
const books=['empty','paid','in_flight','missing'];
const options = [...part('<select id="demoHistory"', '</select>').matchAll(/<option value="([^"]+)">([^<]+)<\/option>/g)]
  .map(([,value,text])=>({value,text}));
const expectedBooks = {empty:'已核实为空',missing:'未提供',paid:'DEMO-I01 已付 1,000 元',in_flight:'DEMO-I01 在途 1,000 元'};
assert.deepEqual(Object.fromEntries(options.map(o=>[o.value,o.text])),expectedBooks);
$('demoHistory').options=options;
const select=$('compareBook'),compare=$('compareAudit'),run=$('checkInvoice');
select.replaceChildren=(...os)=>{select.options=os};
Object.defineProperty(select,'selectedOptions',{get(){return select.options.filter(o=>o.value===this.value)}});
const env={$,document:{createElement:element,body:element()},Option:function(text,value){return {text,value}},
  setWbStep(){},runAudit:async book=>{assert.equal(book,select.value);assert.ok(select.disabled && header.hidden && print.disabled);return '模拟失败'},
  fetch:async ()=>({ok:true,json:async ()=>({status:'paid',external_requests:0,snapshot:'s',steps:[{tool:'inspect_report',refs:['e1']}],
    evidence:[{id:'e7',text:'已付 <合成> & 记录'}],answer:'已付',decisions:1})}),
  TYPES:[['payment_request','付款申请'],['goods_receipt','收货单']],setMsg(m){env.msg=m}};
vm.runInNewContext(html.match(/const esc = [^\n]+/)[0]+'\n'+part('function attachReview','let auditSequence')+
  part('function findingView','function renderResult')+part('function checkRequiredFields','function renderFields'),env);
(async()=>{
  let inquiry,controls;
  header.after=node=>{controls=node};
  layout.querySelector=()=>({after(node){inquiry=node}});
  for(const number of ['DEMO-I01','DEMO-I02','DEMO-I01','INV-987','<demo>&']){
    for(const current of ['paid','in_flight']){
      const invoice_no={original:'DEMO-I01',confirmed:number,normalized:number};
      const sources={invoice:{fields:{invoice_no}},payment_request:{fields:{invoice_no}}};
      env.attachReview({ledger:{demo:true},snapshot:'s',sources},{demo_history:current});
      const safe=number==='<demo>&'?'&lt;demo&gt;&amp;':number;
      assert.ok(controls.innerHTML.includes('本次发票 '+safe));
      assert.ok(inquiry.innerHTML.includes('发票 '+safe+' 有已付或在途记录吗？'));
      assert.equal($('boundBook').textContent,expectedBooks[current]);
      assert.doesNotMatch(inquiry.innerHTML+controls.innerHTML,/同号发票|<demo>/);
      select.value=current==='paid'?'in_flight':'paid';select.onchange();
      assert.ok($('compareStatus').textContent.includes(expectedBooks[select.value]));
      assert.equal($('boundBook').textContent,expectedBooks[current]);
      assert.ok(header.hidden && layout.hidden && print.disabled && run.disabled);
    }
  }
  console.log('PASS real selector labels, current vs historic invoice, switch, restore and escaped text');
  for(let i=0;i<books.length;i++){
    const current=books[i];
    env.attachReview({ledger:{demo:true},snapshot:'s'},{demo_history:current});
    assert.equal($('boundBook').textContent,expectedBooks[current]);
    assert.ok(!header.hidden && !layout.hidden && !print.disabled && !run.disabled && compare.disabled);
    select.value=books[(i+1)%books.length];select.onchange();
    assert.ok(header.hidden && layout.hidden && print.disabled && run.disabled && !compare.disabled);
    await compare.onclick();
    assert.match($('compareStatus').textContent,/模拟失败/);
    assert.ok(header.hidden && layout.hidden && print.disabled && run.disabled && !select.disabled);
    select.value=current;select.onchange();
    assert.ok(!header.hidden && !layout.hidden && !print.disabled && !run.disabled && compare.disabled);
    if(current==='paid') {
      await run.onclick();
      assert.match($('invoiceAnswer').innerHTML,/e7<\/b> 已付 &lt;合成&gt; &amp; 记录/);
    }
  }
  console.log('PASS four books: pending, failed recheck, revert, print and investigation lock, escaped citations');
  for(const [type,label] of [['payment_request','申请金额'],['goods_receipt','实收']]){
    const input={...element(),value:'  ',getAttribute(k){return k==='aria-label'?label:'err'},
      closest(){return type==='payment_request'?null:{sectionRowIndex:1}}};
    nodes.err=element();nodes['box-'+type]={querySelectorAll:()=>[input],querySelector:()=>null};
    assert.equal(env.checkRequiredFields(type),false);
    assert.ok(input.focused && input['aria-invalid']==='true');
    assert.equal(env.msg,type==='payment_request'?'请填写付款申请的申请金额':'请填写收货单第 2 行的实收');
    input.value='10';assert.equal(env.checkRequiredFields(type),true);
  }
  env.DOCS={payment_request:{sid:'p',confirmed:true},goods_receipt:{sid:'g',confirmed:false}};
  vm.runInNewContext(part('function nextReview','function updateStates'),env);
  assert.equal(env.nextReview('payment_request')[0],'goods_receipt');
  env.DOCS.goods_receipt.confirmed=true;
  assert.equal(env.nextReview('payment_request'),undefined);
  env.DOCS.payment_request.confirmed=false;
  assert.equal(env.nextReview('goods_receipt')[0],'payment_request');
  const date=nodes.asOf=element();
  date.closest=()=>({offsetHeight:80});
  env.document.querySelector=()=>({getBoundingClientRect:()=>({bottom:1080})});
  env.innerHeight=680;
  let delta;
  env.window={scrollBy(options){delta=options.top}};
  env.goToPaper();
  assert.ok(date.focused && 1080-delta>0 && 1080-delta+100<env.innerHeight);
  const badge={},row={querySelector:()=>badge},card={querySelectorAll:()=>[row]};
  env.reflectConfirmation(card,true);
  assert.equal(badge.textContent,'已确认');assert.equal(row.className,'reviewed');
  env.reflectConfirmation(card,false);
  assert.equal(badge.textContent,'需确认');assert.equal(row.className,'confirm');
  console.log('PASS next unconfirmed document, wrap, all done and edited field badges');

  let panel, calls=0;
  layout.querySelector=()=>({after(node){panel=node}});
  nodes.audit={addEventListener(name,action){assert.equal(name,'click');this.onclick=action}};
  nodes.asOf={value:'2026-04-30'};
  Object.assign(env,{version:1,localPreview:true,localUpload:false,
    renderResult(data){
      assert.equal(data.snapshot,'second');
      panel.isConnected=false;
      select.disabled=false;
    },
    fetch:async (url,opts)=>{
      assert.equal(url,'/api/preview/bundle');
      assert.equal(JSON.parse(opts.body).demo_history,'paid');
      assert.ok(header.hidden && layout.hidden && select.disabled && print.disabled && run.disabled);
      return ++calls===1 ? {ok:false,status:503,json:async()=>({error:'模拟服务暂不可用'})}
        : {ok:true,json:async()=>({ledger:{demo:true},snapshot:'second'})};
    }});
  vm.runInNewContext(part('let auditSequence','const fieldNames'),env);
  env.attachReview({ledger:{demo:true},snapshot:'first'},{demo_history:'empty'});
  const originalPanel=panel;
  select.value='paid';select.onchange();
  await compare.onclick();
  assert.match($('compareStatus').textContent,/模拟服务暂不可用/);
  assert.ok(compare.focused && !compare.disabled && header.hidden && print.disabled && run.disabled);
  assert.equal($('boundBook').textContent,expectedBooks.empty);
  await compare.onclick();
  assert.equal(calls,2);assert.notEqual(panel,originalPanel);
  assert.equal($('boundBook').textContent,expectedBooks.paid);
  assert.equal($('demoHistory').value,'paid');
  assert.equal($('compareStatus').textContent,'');
  assert.ok(!header.hidden && !layout.hidden && !print.disabled && !run.disabled && compare.disabled);
  console.log('PASS actual runAudit with synthetic 503 and retry success, new snapshot and ledger');
  const f={severity:'block',code:'qty_mismatch',field:'invoice.line_items[].quantity',message:'开票 8，订单 10'};
  assert.match(env.reviewSummary([f]),/开票 8，订单 10。核对发票/);
  assert.equal(env.findingView(f)[2],'invoice');
  assert.equal(env.findingView({...f,field:'goods_receipt.lines[].qty_accepted'})[2],'goods_receipt');
  const split={severity:'block',code:'split_payment',disposition:'manual'};
  assert.equal(env.findingView(split)[0],'疑似拆分付款');
  assert.match(env.reviewSummary([split]),/已付和在途.*合并审批/);
  console.log('PASS payment and receipt missing values, first invalid focus, quantity summaries and destinations');
  const archive=element();
  Object.assign(env,{ledgerMarkup:()=>'',coverageMarkup:()=>''});
  vm.runInNewContext(part('function verdictInfo', "$('sample').onclick ="),env);
  env.renderResult({can_pay:false, disposition:'manual',
    findings:[{...split,field:'payment_request.requested_amount',
      message:'历史已付 0.00 + 在途 1200.00 + 本次 900.00 = 2100.00'}],
    obligation_review:{
      version:3, confirmed_versions:['V1.0','SUPP-01'], effective_total:'120000.00', due_amount:'60000.00',
      committed_paid:'10000.00', committed_in_flight:'20000.00', remaining_due:'30000.00', remaining_contract:'90000.00',
      nodes:[{node_id:'N1',label:'预付款',stage_label:'预付款',source_doc_version:'SUPP-01',amount:'60000.00',ratio:'0.5000',
        is_due:true,due_reason:'已到期',page:2,clause_no:'补充第1条',quote:'首期调为 50% <tag>'}],
      diffs:[{node_id:'N1',from_version:'V1.0',to_version:'SUPP-01',field_changes:['比例 30% → 50%']}],
      pending_obligations:[{node_id:'N2',doc_version:'SUPP-02',summary:'尾款 50%',page:1,verified:true}],
      conflicts:[],
    },
    budget_review:{
      version:2, passed:false, independent_note:'预算额度与合同额度独立核算，不能相互替代。',
      items:[{label:'BUD-RD · 部门预算 <dept>',limit_amount:'50000.00',reserved_amount:'20000.00',
        committed_amount:'10000.00',available_amount:'20000.00',incremental_amount:'30000.00',
        projected_available:'-10000.00',passed:false}],
      issues:['部门预算 BUD-RD 余额不足，超出 10000.00'],
    },
    evidence:[{kind:'history',ref:'拆单核对 1',text:'合同 <c1> · 申请 r1 · 在途 1200.00 CNY'}]},archive);
  assert.match(archive.innerHTML,/疑似拆分付款/);
  assert.match(archive.innerHTML,/历史已付 0.00 \+ 在途 1200.00/);
  assert.match(archive.innerHTML,/付款记录.*拆单核对 1.*合同 &lt;c1&gt; · 申请 r1 · 在途 1200.00 CNY/);
  assert.match(archive.innerHTML,/合同付款义务与补充协议核对.*V1\.0 → SUPP-01/);
  assert.match(archive.innerHTML,/第 2 页 · 补充第1条.*&lt;tag&gt;/);
  assert.match(archive.innerHTML,/待人工确认事项（未计入正式额度）/);
  assert.match(archive.innerHTML,/预算准入核对（与合同额度独立核算）[\s\S]*BUD-RD · 部门预算 &lt;dept&gt;/);
  assert.match(archive.innerHTML,/余额不足[\s\S]*-10000\.00|-10000\.00[\s\S]*余额不足/);
  assert.doesNotMatch(archive.innerHTML,/已付 1200|<c1>|<tag>|<dept>/);
  console.log('PASS archived split warning, in-flight subtotal, obligation & budget review and escaped evidence');
})().catch(e=>{console.error(e);process.exitCode=1});
