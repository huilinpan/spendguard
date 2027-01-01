// One real rehearsal on a disposable loopback company, then cleanup and a complete replay.
// Wall time includes UI waits and screenshots, excludes narration and troubleshooting.
const fs=require('node:fs'),path=require('node:path');
module.exports=async function({base,js,rpc,until,check,size,shot,wait,inContractTab,step}){
  const log={viewport:[1366,768],clock:'performance.now',unit:'ms',runs:[]};
  const write=()=>fs.writeFileSync(path.join(process.argv[3],'timing.json'),JSON.stringify(log,null,2));
  const text=sel=>js(s=>document.querySelector(s)?.textContent||'',sel);
  const has=async(sel,part)=>(await text(sel)).includes(part);
  const count=sel=>js(s=>document.querySelectorAll(s).length,sel);
  const fits=()=>js(()=>document.documentElement.scrollWidth<=innerWidth);
  const company=()=>js(async()=>await (await fetch('/api/studio',{cache:'no-store'})).json());
  const ready=()=>until(()=>document.querySelector('#stage')?.getAttribute('aria-busy')==='false');
  const contractReady=()=>until(()=>document.querySelector('#main-content')?.getAttribute('aria-busy')==='false');
  const launch=async()=>{await until(()=>document.querySelector('#prepCount')?.textContent==='10 / 10');await ready();};
  // Hit-test each visible control. Do not dispatch synthetic DOM clicks or inject answers.
  async function press(sel,label='') {
    step(sel+' '+label);
    const point=await js(async(s,label)=>{
      const node=[...document.querySelectorAll(s)].find(n=>!label||n.textContent.trim()===label);
      if(!node||node.disabled||node.closest('[inert]')||!node.getClientRects().length) return null;
      node.scrollIntoView({block:'center',inline:'nearest',behavior:'instant'});
      await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
      const r=node.getBoundingClientRect();
      const x=r.x+r.width/2,y=r.y+r.height/2;
      return node.contains(document.elementFromPoint(x,y))?{x,y}:null;
    },sel,label);
    if(!point) throw Error('inaccessible '+sel+' '+label);
    await rpc('Input.dispatchMouseEvent',{...point,type:'mouseMoved'});
    for(const type of ['mousePressed','mouseReleased'])
      await rpc('Input.dispatchMouseEvent',{...point,type,button:'left',clickCount:1});
  }
  async function act(sel,label='') {
    await press(sel,label);await ready();
  }
  async function type(sel,value) {
    await press(sel);
    await rpc('Input.dispatchKeyEvent',{type:'keyDown',key:'a',code:'KeyA',modifiers:2,windowsVirtualKeyCode:65});
    await rpc('Input.dispatchKeyEvent',{type:'keyUp',key:'a',code:'KeyA',modifiers:2,windowsVirtualKeyCode:65});
    await rpc('Input.insertText',{text:value});
    if(!await js((s,v)=>document.querySelector(s).value===v,sel,value)) throw Error('input mismatch '+sel);
  }
  const homeBase=()=>act('nav [data-view=delivery]');
  const overview=async()=>{await homeBase();await launch();};
  const last='#messages .turn:last-child';
  const proof='#trace [data-tool=risks]';
  const done=()=>until(()=>document.querySelector('#composer')?.getAttribute('aria-busy')==='false');
  const cr=async sel=>{await press(sel);await contractReady();};
  const setup=async()=>{
    await size(...log.viewport);
    await rpc('Page.navigate',{url:base+'/interview#delivery'});await launch();
    await act('#prepCheck');await launch();
    check('155-ready',await count('#prepChecks li')===10&&await count('#prepChecks .prep-warn')===0&&
      await has('#prepSummary','3,000')&&await has('#prepMode','未连接外部账本'));
    check('155-guide',await count('#prepGuide .prep-stop')===5&&await count('#prepGuide .prep-step')===5);
    check('155-targets',await js(()=>['30 笔','技术研发 2 笔','3.2','第 5 行','49,999.99'].every((v,i)=>
      document.querySelectorAll('.prep-expected')[i].innerText.includes(v))));
    check('155-schedule',await js(()=>Array.from(document.querySelectorAll('#prepGuide small'),x=>x.textContent).join()==='0:00–0:30,0:30–1:15,1:15–2:15,2:15–3:15,3:15–5:00'));
    check('155-initial-fit',await fits()&&await js(()=>innerWidth===1366&&innerHeight===768&&document.querySelector('#prepPayment').getBoundingClientRect().bottom<=innerHeight));
    await shot('guide','header');
    await act('#prepEvidence summary');
    check('155-evidence',await js(()=>['150/150','6/6','误升 2','漏检 1','PDF','跳过','39-前端第七批'].every(s=>document.querySelector('#prepEvidence').innerText.includes(s))));
    check('155-separate',await has('.prep-brief','各自独立')&&await has('.prep-brief','离线查询')&&await has('.prep-brief','Decimal'));
    await shot('basis','#prepEvidence');await act('#prepEvidence summary');
    await act('#theme');check('155-dark',await js(()=>document.documentElement.classList.contains('dark')));
    await shot('dark','header');await act('#theme');
    for(const w of [1024,768,390,320]){
      await size(w,844);await wait(100);check('155-width-'+w,await fits());
      if(w===390) await shot('mobile','#prepGuide');
    }
    await size(...log.viewport);await wait(120);
    await act('.prep-finish .prep-step');check('155-extra',await has('#title','流程沙箱'));
    await overview();
  };
  async function lap(replay) {
    const prefix='156-'+(replay?'replay-':'main-');
    const verify=(k,v)=>check(prefix+k,v);
    const capture=async(name,sel='header')=>{if(!replay) await shot(name,sel);};
    const run={replay,segments:[],elapsed:0,completed:false};log.runs.push(run);
    const start=performance.now();
    const segment=name=>{
      const elapsed=Math.round(performance.now()-start);
      run.segments.push({name,ms:elapsed-run.elapsed});run.elapsed=elapsed;
    };
    await act('#prepGuide .prep-stop:nth-child(1)');
    verify('december',await has('#flowCost','220,000.00'));
    await act('#flowOpen');await act('.flow-filters button','采购支出');
    verify('ledger',await has('#inside','30 条记录')&&await has('#inside','-220,000.00')&&
      await count('#inside [data-direction=out]')>0&&!await count('#inside [data-direction=in]'));
    await capture('cash');await act('#close');await overview();segment('home');

    await act('#prepGuide .prep-stop:nth-child(2)');
    await type('#question','最近三个月有哪些疑似拆单？');await act('#send');await done();
    verify('company',await has(last,'10 笔')&&await count('#messages .turn')===1);
    await act('#ideas button','那技术研发部呢？');await done();
    verify('followup',await has(last,'承接上轮')&&await has(last,'技术研发')&&await has(last,'2 笔'));
    await act(proof+' summary');
    verify('tools',await count(proof+' details[open] .trace-fact')>0&&await has('#usage','Token 0'));
    await capture('tools');
    await act(proof+' .trace-fact');
    verify('recomputed',await has('.proof-panel','已复算')&&await has('.proof-panel','2 条记录')&&
      await count('#inside .rowitem')===2&&await has('#inside','技术研发'));
    await capture('proof');await act('#close');await overview();segment('assistant');

    await inContractTab(base,()=>press('#prepGuide a[href="/contract-review"]'),async()=>{
      await size(...log.viewport);await contractReady();
      verify('contract-tab',await js(()=>innerWidth===1366&&innerHeight===768&&document.querySelector('#localOption').hidden));
      await cr('#sample');await type('#question','验收后多久付尾款？');await cr('#submit');
      verify('contract-answer',await has('#dialog .cr-summary','30 日内')&&await count('#dialog .cite')>0);
      await cr('#dialog .cite');
      verify('clause',await has('#anchor','3.2')&&await has('#text mark','验收合格后 30 日内')&&await js(()=>
        document.querySelector('.cite[aria-current]')?.lastChild.textContent===document.querySelector('#text mark')?.textContent));
      await capture('contract','.mast');
    });
    await launch();segment('contract');

    await act('#prepGuide .prep-stop:nth-child(4)');await act('#sampleSheet');await act('#runInspection');
    verify('sheet',await has('#riskScope','9 行')&&await has('#riskSummary','8 笔')&&await count('.risk-row')===5);
    await act('[data-risk="sheet-4-split"]');
    verify('sources',await has('.risk-detail','53000.00')&&await js(()=>Array.from(document.querySelectorAll('.source-line'),r=>r.dataset.source).join()==='2,3,4'));
    verify('duplicate',await has('.trace-excluded','第 5 行')&&await has('.trace-excluded','未再计入'));
    await capture('sheet','#drawer');await act('.source-line[data-source="3"]');
    await until(()=>document.querySelector('.located')?.dataset.row==='3');
    verify('locate',await has('.located','18,000.00')&&await has('.located','HT-02')&&await has('.located','在途'));
    await overview();segment('inspection');

    await act('#prepPayment');
    verify('new-trial',await has('#title','付款演练')&&!await count('#decision table'));
    await act('[data-amount="12000.00"]');await act('#preview');
    verify('at-line',await has('#decision','恰好达到')&&await has('#decision','疑似拆单'));
    await act('[data-amount="11999.99"]');
    verify('editable',await js(()=>document.querySelector('#save').disabled&&document.querySelector('#wfCarry').disabled));
    await act('#preview');
    verify('penny',await js(()=>['12,000.00','11,999.99','50,000.00','49,999.99','疑似拆单','未命中三项规则'].every(s=>
      document.querySelector('#decision table').innerText.includes(s))));
    await act('#decision summary');
    verify('documents',await js(()=>['HT-001','FP-X001','FK-X001-1','FK-X001-2','FK-X001-3'].every(s=>
      document.querySelector('#decision details[open]').innerText.includes(s)))&&await has('#decision','尚未获批'));
    await capture('payment','#labReview');segment('payment');
    verify('time',run.elapsed>0&&run.elapsed<=300000);
    run.completed=true;write();
  }
  try {
    await setup();
    const initial=await company();
    check('156-base',initial.counts.payments===3000&&initial.saved===0&&initial.revision===1);
    await lap(false);
    await type('#form [name=third]','11999.999');await act('#preview');
    check('156-bad-amount',await has('#notice','两位小数')&&await js(()=>document.querySelector('#save').disabled&&document.querySelector('#wfCarry').disabled));
    await shot('invalid','header');await overview();
    await inContractTab(base,()=>press('#prepGuide a'),async()=>{
      await size(...log.viewport);await contractReady();await cr('#sample');
      await type('#question','保险费是多少？');await cr('#submit');
      check('156-unfounded',await has('#dialog','依据不足')&&!await count('#dialog .cite')&&!await count('#text mark'));
      await shot('no-proof','.mast');
    });
    await launch();
    check('156-readonly',JSON.stringify(initial)===JSON.stringify(await company()));
    const timeOrigin=await js(()=>performance.timeOrigin);
    await act('#prepEnd');await press('#inside button','确认清理');
    await until(old=>performance.timeOrigin!==old,timeOrigin);await launch();
    await act('nav [data-view=assistant]');await act('#activity');
    check('156-empty-assistant',!await count('#messages .turn')&&!await count('#inside .activity-entry'));
    await act('#close');await act('nav [data-view=inspection]');
    check('156-empty-sheet',await js(()=>document.querySelector('#previewCard').hidden&&!document.querySelector('#sheetGrid').textContent));
    await act('nav [data-view=review]');
    check('156-empty-import',await js(()=>document.querySelector('#fromSheet').disabled));
    await overview();await lap(true);
    check('156-isolated',JSON.stringify(initial)===JSON.stringify(await company()));
    await overview();check('156-finish',await has('#prepSaved','0 组')&&await has('#prepReady','演示就绪'));
    log.passed=true;
  } finally {write();}
};
