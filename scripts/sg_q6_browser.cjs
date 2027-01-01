// Real local interview UI, using only the synthetic workbook and a temporary service.
module.exports=async function({base,js,click,rpc,until,check,size,shot,step,wait}){
  const text=sel=>js(s=>document.querySelector(s)?.textContent||'',sel);
  const ready=()=>until(()=>document.querySelector('#stage')?.getAttribute('aria-busy')==='false');
  const fits=()=>js(()=>document.documentElement.scrollWidth<=innerWidth&&
    (!document.querySelector('#drawer').open||document.querySelector('#drawer').scrollWidth<=document.querySelector('#drawer').clientWidth));
  async function act(sel,label=''){step(sel+' '+label);await click(sel,label);await ready();}
  async function set(sel,value,kind='input'){
    step(sel+' '+kind);
    await js((s,v,k)=>{const field=document.querySelector(s);field.value=v;
      field.dispatchEvent(new Event(k,{bubbles:true}));},sel,value,kind);
    await ready();
  }
  async function upload(value,xlsx=false) {
    await js((value,xlsx)=>{
      const bytes=xlsx?Uint8Array.from(atob(value),c=>c.charCodeAt(0)):value;
      const dt=new DataTransfer(),input=document.querySelector('#sheetFile');
      dt.items.add(new File([bytes],xlsx?'two.xlsx':'rows.csv'));
      input.files=dt.files;input.dispatchEvent(new Event('change',{bubbles:true}));
    },value,xlsx);
    await ready();
  }
  const source=n=>act('[data-source="'+n+'"]');
  const trace=n=>act('.trace-links button','第 '+n+' 行');
  const back=()=>act('#sheetTrace .link');
  const run=()=>act('#runInspection');
  const risk=(n,k)=>act('[data-risk="sheet-'+n+'-'+k+'"]');
  const amend=async amount=>{
    await set('#inside [name=amount]',amount);
    await act('#inside button','保存并重新校验');
  };
  const locate=n=>js(n=>{
    const row=document.querySelector('#sheetGrid .located');
    if(!row) return false;
    const r=row.getBoundingClientRect();
    return row.dataset.row===String(n)&&document.activeElement===row&&r.bottom<=innerHeight+1&&r.top>=0;
  },n);
  const reset=()=>js(()=>document.querySelector('#sheetDelta').hidden&&!document.querySelector('#sheetDelta').textContent&&
    document.querySelector('#sheetTrace').hidden&&!document.querySelector('#sheetTrace').textContent);
  await size(1366,768);
  await rpc('Page.navigate',{url:base+'/interview#inspection'});
  await until(()=>document.querySelector('#title')?.textContent==='表格查账');await ready();
  const state=()=>js(async()=>await (await fetch('/api/studio')).json());
  const before=await state();
  await act('#sampleSheet');
  check('153-sample',await js(()=>document.querySelectorAll('#sheetGrid tbody tr').length===9));
  await run();
  check('153-unique',(await text('#riskSummary')).includes('8 笔')&&(await text('#riskScope')).includes('9 行'));
  check('154-baseline',await reset()&&(await text('#resultSize')).includes('5 条'));
  await set('#riskRule','split');await risk(4,'split');
  check('153-contributors',await js(()=>Array.from(document.querySelectorAll('.source-line'),r=>r.dataset.source).join()==='2,3,4'));
  check('153-contracts',await js(()=>['HT-01','HT-02','HT-03'].every((v,i)=>document.querySelectorAll('.source-line')[i].textContent.includes(v))));
  check('153-amounts',await js(()=>['已付 20000.00','在途 18000.00','本次 15000.00','53000.00'].every(v=>document.querySelector('.risk-detail').textContent.includes(v))));
  check('153-replay',(await text('.trace-excluded')).includes('未再计入')&&(await text('.trace-excluded')).includes('与第 4 行')&&
    await js(()=>document.querySelector('.trace-replay').dataset.source==='5'));
  await shot('evidence','#drawer');
  await act('#inside button','待补件');
  await set('#riskState','待补件');await set('#riskSearch','FK-003');await risk(4,'split');
  await source(2);check('153-paid',await locate(2)&&(await text('#sheetTrace')).includes('已付 ¥ 20,000.00'));
  await trace(3);check('153-pending',await locate(3)&&(await text('#sheetTrace')).includes('在途 ¥ 18,000.00'));
  await shot('located','header');
  await trace(4);check('153-requested',await locate(4)&&(await text('#sheetTrace')).includes('待审 ¥ 15,000.00'));
  await back();
  check('153-return',await js(()=>document.querySelector('#drawer').open&&document.activeElement.dataset.source==='4'&&
    document.querySelector('.risk-row[aria-current=true]').dataset.risk==='sheet-4-split'));
  check('153-filters',await js(()=>['split','待补件','FK-003'].every((v,i)=>document.querySelectorAll('#review select,#riskSearch')[i].value===v)));
  await source(5);check('153-excluded',await locate(5)&&(await text('#sheetTrace')).includes('重复未计入'));
  await back();await act('#close');
  await set('#riskState','');await set('#riskSearch','');await set('#riskRule','duplicate');await risk(10,'duplicate');
  check('153-distinct',await js(()=>!document.querySelector('.trace-excluded')&&document.querySelectorAll('.source-line').length===2));
  await act('#close');await set('#riskRule','excess');await risk(8,'excess');
  check('154-penny',(await text('.risk-detail')).includes('超出 0.01 元'));
  await source(8);check('154-target',await locate(8));
  await act('.located button');await amend('4,000.001');
  check('154-precision',(await text('#tableChecks')).includes('第 8 行')&&await js(()=>document.querySelector('#runInspection').disabled));
  check('154-error-cell',(await text('tr[data-row="8"] td.wrong'))==='4,000.001');
  check('154-stale-locked',await reset()&&await js(()=>document.querySelector('#fromSheet').disabled&&!document.querySelector('#riskList').childElementCount));
  await shot('error','header');
  await act('#tableChecks .issue');check('154-focus',await js(()=>document.activeElement.name==='amount'));
  await amend('4,000.00');
  check('154-corrected',(await text('#tableChecks')).includes('上次查账有 5 条')&&await js(()=>!document.querySelector('#runInspection').disabled));
  check('154-raw',await js(()=>document.querySelector('.amended').title==='原值 4000.01'));
  await run();
  check('154-comparison',await js(()=>['第 8 行','4,000.01 → 4,000.00','5 条 → 4 条'].every(s=>document.querySelector('.delta-summary').innerText.includes(s))));
  check('154-removed',(await text('.delta-tags .removed')).includes('不再提示 · 第 8 行 超票面金额'));
  check('154-kept',(await text('.delta-tags .kept')).includes('仍有 · 第 4 行 疑似拆单'));
  check('154-current',(await text('#riskSummary')).includes('23,000.00')&&await js(()=>document.querySelectorAll('.risk-row').length===4&&!document.querySelector('[data-risk="sheet-8-excess"]')));
  check('154-no-old-marks',!(await text('#riskList')).includes('待补件'));
  await shot('compare','header');await act('#sheetDelta summary');
  check('154-detail',(await text('#sheetDelta details')).includes('超出 0.01 元')&&(await text('#sheetDelta details')).includes('53000.00'));
  await act('#sheetDelta summary');await act('#theme');await shot('dark','header');
  await act('#theme');
  for(const width of [1024,768,390,320]){
    await size(width,844);await wait(90);
    check('154-width-'+width,await fits());
    if(width===390) await shot('mobile-compare','#riskScope');
  }
  await risk(4,'split');check('153-mobile-proof',await fits());
  await source(3);
  check('154-no-stale-guidance',!(await text('#tableChecks')).includes('确认并查账后可对照')&&await text('#riskCount')==='4');
  check('153-mobile-grid',await fits()&&await locate(3));
  await shot('mobile-row','#sheetTrace');await back();await act('#close');await size(1366,768);
  await act('#fromDemo');
  check('154-separate',await reset()&&(await text('#resultSize')).includes('30 条'));
  await act('#fromSheet');check('154-reopen',(await text('.delta-summary')).includes('5 条 → 4 条'));
  await act('#backSheet');await act('tr[data-row="8"] button');await amend('4000.02');await run();
  check('154-next-valid',(await text('.delta-summary')).includes('4,000.00 → 4,000.02')&&(await text('.delta-summary')).includes('4 条 → 5 条'));
  check('154-added',(await text('.delta-tags .added')).includes('第 8 行 超票面金额'));
  await act('#backSheet');await act('#mapLabel');
  await set('#fieldMap [data-field=face]','-1','change');
  check('154-column-reset',await reset()&&await js(()=>document.querySelector('#runInspection').disabled));
  await act('#applyMap');
  check('154-known-face-required',(await text('#tableChecks')).includes('请确认票面金额列')&&await js(()=>document.querySelector('#runInspection').disabled));
  await set('#fieldMap [data-field=face]','7','change');await act('#applyMap');await run();
  check('154-remap',await reset()&&(await text('#resultSize')).includes('5 条')&&(await text('#riskSummary')).includes('23,000.01'));
  await act('#backSheet');await act('#discardSheet');
  const multi=require('node:fs').readFileSync(require('node:path').resolve(process.argv[4],'../sheets.xlsx')).toString('base64');
  await upload(multi,true);await set('#sheetTab','第二页','change');await run();await act('#backSheet');
  await act('tr[data-row="8"] button');await amend('4000');await run();
  check('154-tab-compare',(await text('.delta-summary')).includes('5 条 → 4 条'));
  await act('#backSheet');await set('#sheetTab','合成付款明细','change');
  check('154-tab-reset',await reset()&&!await text('.amended')&&(await text('#sheetGrid')).includes('4,000.01'));
  await run();check('154-tab-separate',await reset()&&(await text('#resultSize')).includes('5 条'));
  await act('#backSheet');await act('#discardSheet');
  const lines=['申请号,日期,供应商,合同号,发票号,金额,状态'];
  for(let i=1;i<=27;i++) lines.push('A'+i+',2026-12-01,供应商'+i+',HT'+i+',FP'+i+',50000,在途');
  await upload(lines.join('\n'));
  check('154-new-file',await reset()&&(await text('#sheetInfo')).includes('27 行明细'));
  await run();await set('#riskRule','large');await act('#riskPager button','下一页');
  await js(()=>window.scrollTo(0,document.documentElement.scrollHeight));
  const scroll=await js(()=>window.scrollY);
  await risk(24,'large');await source(24);
  check('153-page-two',(await text('#sheetPager')).includes('2 / 3')&&await locate(24));
  await back();
  check('153-restore-page',(await text('#riskPager')).includes('2 / 3')&&(await text('#dtitle')).includes('A23'));
  check('153-restore-scroll',await js(y=>Math.abs(scrollY-y)<3,scroll));
  await act('#close');await act('#riskPager button','下一页');await risk(28,'large');await source(28);
  check('153-last-page',(await text('#sheetPager')).includes('3 / 3')&&await locate(28));
  await act('.located button');await amend('50000.001');
  check('154-invalid-page',(await text('#sheetPager')).includes('3 / 3')&&(await text('#tableChecks')).includes('第 28 行'));
  await act('#tableChecks .issue');await amend('49999.99');await run();
  check('154-other-rule',(await text('.delta-tags .removed')).includes('第 28 行 单笔达线'));
  await set('#role','auditor','change');
  check('154-role-reset',await reset()&&await js(()=>document.querySelector('#fromSheet').disabled&&!document.querySelector('#sheetGrid').textContent));
  await set('#role','admin','change');
  check('154-no-write',JSON.stringify(before)===JSON.stringify(await state()));
};
