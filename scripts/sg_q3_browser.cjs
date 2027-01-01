// Q3 exercises real controls, NDJSON responses and proof pages on an isolated instance.
module.exports=async function({base,js,click,rpc,until,check,size,shot,step,wait,getPaused}) {
  const last='#messages .turn:last-child',first='#messages .turn:first-child';
  const text=sel=>js(s=>document.querySelector(s)?.textContent||'',sel);
  const has=async(sel,str)=>(await text(sel)).includes(str);
  const val=sel=>js(s=>document.querySelector(s)?.value,sel);
  const count=sel=>js(s=>document.querySelectorAll(s).length,sel);
  const visible=sel=>js(s=>Boolean(document.querySelector(s)?.getClientRects().length),sel);
  const ready=()=>until(()=>document.querySelector('#stage')?.getAttribute('aria-busy')==='false');
  const done=async()=>{
    await ready();
    await until(()=>document.querySelector('#composer').getAttribute('aria-busy')==='false');
  };
  async function act(sel,label='') {
    step(sel+' '+label);await click(sel,label);await done();
  }
  async function fill(value) {
    await js(v=>{const n=document.querySelector('#question');n.value=v;n.dispatchEvent(new Event('input'));},value);
  }
  async function select(sel,value) {
    step(sel+' '+value);
    await js((s,v)=>{const n=document.querySelector(s);n.value=v;n.dispatchEvent(new Event('change'));},sel,value);
    await done();
  }
  async function ask(q) {
    await fill(q);await act('#send');
  }
  async function enter() {
    await js(()=>document.querySelector('#question').focus());
    for(const type of ['keyDown','keyUp']) await rpc('Input.dispatchKeyEvent',{type,key:'Enter',windowsVirtualKeyCode:13,text:type==='keyDown'?'\r':''});
    await done();
  }
  const close=async()=>{await act('#close');await wait(70);};
  const fit=()=>js(()=>document.documentElement.scrollWidth<=innerWidth&&
    [...document.querySelectorAll('#messages,#ideas,#composer,#monitor')].every(n=>n.scrollWidth<=n.clientWidth+1));
  await rpc('Page.navigate',{url:base+'/interview#assistant'});await done();
  check('139-entry',await count('.question-cards button')===6&&await has('#sourceCounts','5,000')&&await has('#sourceCounts','3,000'));
  check('139-no-fake-run',!await visible('#runMeta')&&await count('#trace li')===0&&!await has('#usage','调用'));
  await shot('start','header');
  await size(1366,768);await shot('projector','header');
  check('139-first-screen',await js(()=>document.querySelector('#send').getBoundingClientRect().bottom<=innerHeight));
  await act('.example-bar button');
  check('139-rotate',await count('.question-cards button')===6&&await has('.question-cards','应付和在途'));
  await fill('未发送的草稿');await act('.question-cards button');
  check('139-draft',await val('#question')==='未发送的草稿'&&await count('.turn')===0&&await has('#notice','草稿'));
  await fill('');await act('.question-cards button:nth-child(2)');
  check('139-second-group',await has(last,'1,350,000.00')&&await has(last,'220,000.00'));
  await act('#forget');await act('.question-cards button');
  check('141-overview',await count(last+' [data-metric-key]')===7&&await has(last,'5,590,601.05'));
  check('142-linked-tools',await count('#trace details')===5&&await count('#trace .trace-fact')===7&&await has('#usage','5 次工具调用'));
  check('142-zero-cost',await has('#usage','Token 0')&&await has('#usage','¥ 0.00')&&await has('#runState','已核对'));
  await act('#trace [data-tool=ap] summary');
  await shot('trace','header');
  await act('#trace [data-tool=ap] .trace-fact');
  check('141-trace-proof',await has('#inside','30 条记录')&&await has('#inside','已复算')&&await has('#inside','票面'));
  await act('#inside summary');
  check('141-digest',await has('#inside details','SHA-256'));
  const pos=await js(()=>{
    const row=document.querySelectorAll('#inside .rowitem')[17];
    row.scrollIntoView({block:'center'});return [row.innerText,document.querySelector('#drawer').scrollTop];
  });
  await act('#inside .rowitem:nth-of-type(18)');
  check('141-invoice',await has('#dtitle','FP-'));
  await act('#inside button','← 返回上一级');
  check('141-return-row',await js(([label,y])=>document.activeElement.innerText===label&&y>0&&Math.abs(document.querySelector('#drawer').scrollTop-y)<=1&&document.querySelector('#inside details').open,pos));
  await act('#inside button','下一页');
  check('141-page',await has('#inside','2 / 2')&&await count('#inside .rowitem')===5);
  await close();
  check('141-return-tool',await js(()=>document.activeElement.classList.contains('trace-fact')));
  await act('#forget');
  await act('.question-cards button:nth-child(3)');
  check('140-risk',await has(first,'10 笔')&&await has('#referenceText','第 1 轮')&&await has('#ideas','那技术研发部呢？'));
  await act('#ideas button','那技术研发部呢？');
  check('140-dept',await has(last,'技术研发')&&await has(last,'承接上轮')&&await has('#ideas','那全公司呢？'));
  await shot('branch','header');
  await act('#ideas button','那11月呢？');
  check('140-empty',await has(last,'未发现')&&await has('#referenceText','技术研发'));
  await act(last+' [data-metric-key=risks]');
  check('141-empty-source',await has('#inside','0 条记录')&&await has('#inside','没有匹配')&&await count('#inside .rowitem')===0);
  await close();
  await act('#detach');await fill('本月收支');await enter();
  check('140-independent',await has(last,'全公司')&&await has(last,'767,540.37')&&!await has(last,'承接'));
  await act(first+' .inspect');
  check('142-old-trace',await has('#roundNo','第 1 轮')&&await count('#trace [data-tool=risks]')===1);
  check('142-inspect-only',await has('#referenceText','第 4 轮')&&await count('.turn')===4);
  await act(first+' .resume');
  check('140-reselect',await has('#referenceText','第 1 轮')&&await count('.turn')===4);
  await act('#ideas button','那技术研发部呢？');
  check('140-branch',await has(last,'承接第 1 轮')&&await count(last+' [data-metric-key=risks]')===1&&!await has(last,'767,540.37'));
  await act(last+' [data-metric-key=risks]');
  check('141-branch-source',await has('#inside','技术研发')&&await has('#inside','同一供应商'));
  const readableAmounts=()=>js(()=>{
    const rows=[...document.querySelectorAll('#inside .rowitem')];
    return rows.length===2&&rows.every(row=>{
      const price=row.querySelector('b'),range=document.createRange();
      range.selectNodeContents(price);
      return range.getClientRects().length===1&&row.scrollWidth<=row.clientWidth+1&&
        price.getBoundingClientRect().right<=innerWidth;
    });
  });
  check('141-price',await readableAmounts());
  await shot('proof','header');
  await size(320,730);await wait(100);
  check('141-price-mobile',await readableAmounts());
  await shot('mobile-proof','#drawer');
  await size(1366,768);await close();
  await act('#detach');await ask('未来30天基准预测');
  const baseline=await text(last+' [data-metric-key=projected] strong');
  await act('#ideas button','如果回款下降30%呢？');
  check('141-estimates',await count(last+' .estimate')===3&&await count(last+' .fact-list:not(.forecast) button')===4);
  check('141-assumptions',await has(last+' .assumptions','下降 30%')&&await has(last,'实际数据')&&baseline!==(await text(last+' [data-metric-key=projected] strong')));
  check('141-next-scenario',await has('#ideas','如果回款下降50%呢？'));
  await shot('forecast','header');
  await ask('帮我直接批准这笔付款');
  check('142-refuse',await has(last,'不能')&&await count(last+' [data-metric-key]')===0&&await has('#usage','0 次工具调用')&&!await visible('#reference'));
  await act('#activity');
  check('142-summary-only',await has('#inside','已拒绝')&&!await has('#inside','帮我直接批准')&&!await has('#inside','那技术研发部'));
  await close();
  await act('#forget');
  check('143-forget',await count('.turn')===0&&!await visible('#runMeta')&&await count('#trace li')===0&&await text('#referenceText')==='');
  await act('nav [data-view=home]');await select('#dept','技术研发');await select('#flowMonth','11');
  await shot('from-chart','header');
  await act('#askMonth');
  await fill('还在编辑的草稿');await act('nav [data-view=home]');await act('#askMonth');
  check('139-preserve',await val('#question')==='还在编辑的草稿'&&await count('.turn')===0);
  await fill('');await act('#ideas button','技术研发 11 月收支');
  check('139-prefill',await val('#question')==='技术研发 11 月收支'&&await count('.turn')===0&&await val('#dept')==='技术研发');
  await enter();
  check('139-chart-amount',await has(last,'110,854.62')&&await has(last,'120,874.29')&&await has(last,'-10,019.67')&&await has('#runScope','技术研发 · 2026-11'));
  check('140-restricted',!await has('#ideas','技术研发部')&&!await has('#ideas','全公司')&&await has('#ideas','那10月呢？'));
  await act('#ideas button','那10月呢？');
  check('140-month',await has(last,'技术研发 · 2026-10')&&await has(last,'承接上轮'));
  await select('#dept','财务管理');
  check('143-scope-clear',!await visible('#reference')&&await has('#sourceScope','财务管理')&&await count('.turn')===0&&!await has('#sourceCounts','5,000'));
  await ask('那技术研发部呢？');
  check('143-filter-blocks',await has('#runState','已拒绝')&&await has(last,'超出了当前筛选')&&await count('#trace li')===0);
  await select('#role','auditor');
  check('143-role-clear',await count('.turn')===0&&await count('#trace li')===0&&await val('#question')==='');
  await select('#dept','');
  await act('#theme');await size(1280,940);
  await ask('最近三个月有哪些疑似拆单？');
  await act('#trace summary');
  await shot('dark','header');
  for(const w of [1024,820,390,320]) {
    await size(w,844);await wait(100);
    check('143-fit-'+w,await fit());
    if(w===390) await shot('mobile','.conversation');
  }
  await act(last+' .inspect');
  check('142-mobile-process',await js(()=>document.querySelector('#monitor').getBoundingClientRect().top<innerHeight));
  await act('#backAnswer');
  check('142-mobile-back',await js(()=>document.querySelector('#messages').getBoundingClientRect().top<innerHeight));
  await act('#forget');
  check('143-cards-fit',await fit());
  await size(1280,940);
  await fill('测试'.repeat(125));
  check('143-length',await visible('#lengthHint')&&await has('#lengthHint','250'));
  await fill('本月收支');
  await js(()=>document.querySelector('#question').dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',isComposing:true})));
  check('143-ime',await count('.turn')===0&&await val('#question')==='本月收支');
  await rpc('Fetch.enable',{patterns:[{urlPattern:'*/api/studio/ask',requestStage:'Response'}]});
  await click('#send');
  for(let i=0;i<150&&!getPaused();i++) await wait(50);
  check('143-in-flight',Boolean(getPaused())&&await visible('#stop')&&!await visible('#send')&&await count('#trace .finish')===0);
  await act('#stop');
  await rpc('Fetch.continueRequest',{requestId:getPaused()}).catch(()=>{});
  await rpc('Fetch.disable');await wait(140);
  check('143-no-stale',await has(last,'已停止接收')&&await count('.fact-list')===0&&await count('#trace li')===0&&await text('#usage')==='');
  await act('#forget');await act('#activity');
  check('144-clean',await has('#inside','尚无记录'));
  await close();
  await act('nav [data-view=home]');
  check('144-unchanged',await has('#metrics','5,590,601.05')&&await has('#riskCount','30'));
};
