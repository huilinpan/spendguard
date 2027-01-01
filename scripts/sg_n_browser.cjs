// Disposable localhost acceptance for the import and the two review sources.
module.exports=async function({base,js,click,rpc,until,check,size,shot,step}) {
  const val=sel=>js(s=>document.querySelector(s)?.textContent||'',sel);
  const ready=()=>until(()=>document.querySelector('#stage')?.getAttribute('aria-busy')==='false');
  async function act(sel,label='') {step(sel+' '+label);await click(sel,label);await ready();}
  async function set(sel,value,kind='input') {
    await js((sel,value,kind)=>{const node=document.querySelector(sel);node.value=value;
      node.dispatchEvent(new Event(kind,{bubbles:true}));},sel,value,kind);
    await ready();
  }
  async function csv(text) {
    await js(text=>{
      const files=new DataTransfer(),field=document.querySelector('#sheetFile');
      files.items.add(new File([text],"payments.csv",{type:'text/csv'}));
      field.files=files.files;field.dispatchEvent(new Event('change'));
    },text);
    await ready();
  }
  await rpc('Page.navigate',{url:base+'/interview#inspection'});
  await until(()=>document.querySelector('#title')?.textContent==='表格查账');
  await ready();
  check('105-landing',await js(()=>document.querySelector('a[download]')?.href.endsWith('payment-sample.xlsx')));
  await shot('import','header');
  await act('#sampleSheet');
  check('105-excel',(await val('#sheetGrid')).includes('4,000.01')&&(await val('#sheetGrid')).includes('2026-12-01'));
  check('106-mapping',(await val('#mapLabel')).includes('9 / 9'));
  check('107-clean',await js(()=>!document.querySelector('#runInspection').disabled));
  await shot('preview','header');
  await act('#runInspection');
  check('108-summary',await js(()=>['8 笔','79,000.00','23,000.01','15,000.00','70,000.01'].every(
      s=>document.querySelector('#riskSummary').textContent.includes(s))));
  check('109-rules',await js(()=>document.querySelectorAll('.risk-row').length===5&&document.querySelector('#riskCount').textContent==='5'));
  await shot('review','header');
  await set('#riskRule','split');
  check('109-filter',(await val('#resultSize')).includes('1 条'));
  await act('.risk-row');
  check('110-proof',await js(()=>document.querySelectorAll('.source-line').length===3)&&
    (await val('#inside')).includes('53000.00')&&(await val('#inside')).includes('HT-02'));
  await shot('trace','header');
  await act('#inside button','待补件');
  await set('#riskState','待补件');
  check('110-mark',(await val('#riskList')).includes('FK-003'));
  await set('#riskSearch','无关公司');
  check('109-search',(await val('#resultSize')).includes('0 条'));
  await set('#riskSearch','');
  await js(()=>{const old=URL.createObjectURL;
    URL.createObjectURL=b=>{window.captured=b.text();return old.call(URL,b);};
    HTMLAnchorElement.prototype.click=function(){window.fileName=this.download;};});
  await act('#exportChecks');
  check('110-export',await js(async()=>{
    const text=await window.captured,d=JSON.parse(text);
    return d.rows.length===9&&d.findings.length===5&&d.findings.some(r=>r.state==='待补件')&&
      !text.includes('"content"')&&!text.includes('"ticket"')&&window.fileName.endsWith('.json');
  }));
  await act('#fromDemo');
  check('109-demo',(await val('#resultSize')).includes('30 条'));
  await act('#riskPager button','下一页');
  check('109-pages',(await val('#riskPager')).includes('2 / 3'));
  await act('.risk-row');await act('#inside button','查看原始风险记录 ↗');
  check('110-builtin',(await val('#dtitle')).includes('FX-'));
  await act('#close');await act('#fromSheet');
  check('109-isolated',(await val('#resultSize')).includes('5 条')&&(await val('#riskList')).includes('待补件'));
  await act('#backSheet');await act('#discardSheet');
  const header='申请号,日期,供应商,合同号,发票号,现场金额,状态\n';
  await csv(header+'A,2026-05-01,晨光,HT,FP,50000.001,在途');
  check('106-custom',await js(()=>document.querySelector('#runInspection').disabled&&document.querySelector('#mappingBox').open));
  await set('#fieldMap select[data-field=amount]','5','change');
  await act('#applyMap');
  check('107-precision',(await val('#tableChecks')).includes('第 2 行')&&await js(()=>document.querySelector('#runInspection').disabled));
  await act('#tableChecks button');
  await set('#inside input[name=amount]','50000');
  await act('#inside button','保存并重新校验');
  check('107-correction',(await val('#tableChecks')).includes('已修订 1'));
  await act('#runInspection');await act('.risk-row');
  check('110-original',(await val('#inside')).includes('50000.001 → 50000'));
  await act('#close');
  await size(390,844);
  check('111-mobile',await js(()=>document.documentElement.scrollWidth<=390));
  await shot('mobile','aside');
  await act('#backSheet');
  check('111-mobile-grid',await js(()=>document.documentElement.scrollWidth<=390));
  await size(1280,940);
  await set('#role','auditor','change');
  check('111-role',await js(()=>document.querySelector('#previewCard').hidden&&!document.querySelector('#sheetGrid').textContent));
  await act('nav [data-view=review]');
  check('111-cleared',await js(()=>document.querySelector('#fromSheet').disabled));
  await act('nav [data-view=home]');
  check('111-unchanged',(await val('#metrics')).includes('5,590,601.05')&&await val('#riskCount')==='30');
};