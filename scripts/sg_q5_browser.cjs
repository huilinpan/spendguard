// Q5: drive the real interview page against the launcher's disposable company.
module.exports=async function({base,js,click,rpc,until,check,size,shot,wait,step}){
  const ready=()=>until(()=>document.querySelector('#stage')?.getAttribute('aria-busy')==='false');
  const val=sel=>js(s=>document.querySelector(s)?.textContent||'',sel);
  const values=key=>js(key=>{
    const row=[...document.querySelectorAll('#decision tbody tr')].find(r=>r.firstChild.textContent.startsWith(key));
    return row?Array.from(row.cells).slice(1).map(c=>c.textContent).join('|'):'';
  },key);
  const disabled=()=>js(()=>['save','wfCarry'].every(id=>document.getElementById(id).disabled));
  const fits=()=>js(()=>document.documentElement.scrollWidth<=innerWidth&&
    [...document.querySelectorAll('#decision td,.wf-pair>div')].every(e=>e.scrollWidth<=e.clientWidth+1));
  async function act(sel,label='') {step(sel+' '+label);await click(sel,label);await ready();}
  async function set(sel,value,kind='input'){
    step(sel+' '+kind);
    await js((s,v,k)=>{const e=document.querySelector(s);e.value=v;e.dispatchEvent(new Event(k,{bubbles:true}));},sel,value,kind);
    await ready();
  }
  const third=v=>set('#form [name=third]',v);
  const launch=async()=>{
    await act('#wfCarry');
    if(await js(()=>!document.querySelector('#wfOperator').hidden)) await act('#wfOperator');
    await act('#wfPreview');await act('#wfSubmit');
  };
  const handoff=()=>act('#wfAction button.primary');
  const decide=async label=>{await act('#wfAction .link');await act('#wfApply','确认'+label);};
  await size(1366,768);
  await rpc('Page.navigate',{url:base+'/interview#lab'});
  await until(()=>document.querySelector('#title')?.textContent==='付款演练');
  await ready();
  check('151-entry',await disabled()&&await js(()=>document.querySelector('#form [name=third]').value==='15000'));
  await shot('start','header');
  await act('#preview');
  check('151-default',await values('累计')==='53,000.00'&&await values('规则')==='疑似拆单');
  check('152-over-line',(await val('#decision')).includes('超审批线 3,000.00 元'));
  await act('#decision summary');
  check('152-evidence',await js(()=>['HT-001','FP-X001','FK-X001-1','FK-X001-2','FK-X001-3','在途 18000.00 CNY']
    .every(s=>document.querySelector('#decision details[open]').innerText.includes(s))));
  await shot('proof','#labReview');
  await act('[data-amount="12000.00"]');
  check('151-no-auto',await disabled()&&await values('累计')==='53,000.00'&&(await val('#labStatus')).includes('仅供参考'));
  await act('#preview');
  check('151-line',await values('累计')==='53,000.00|50,000.00'&&(await val('#decision')).includes('恰好达到'));
  check('151-line-hit',await values('规则')==='疑似拆单|疑似拆单');
  await act('[data-amount="11999.99"]');
  check('151-one-reference',await disabled()&&await values('累计')==='50,000.00');
  await act('#preview');
  check('151-pair',await values('本次')==='12,000.00|11,999.99'&&await values('累计')==='50,000.00|49,999.99');
  check('151-status',await values('规则')==='疑似拆单|未命中三项规则'&&(await val('#decision')).includes('尚未获批'));
  check('152-previous-reason',(await val('#decision')).includes('上次累计恰好达线，需人工复核'));
  check('151-history',await values('已付')==='20,000.00|20,000.00'&&await values('在途')==='18,000.00|18,000.00');
  check('151-invoice',await values('发票')==='65,000.00|65,000.00'&&await values('审批线')==='50,000.00|50,000.00');
  check('151-changes',await js(()=>Array.from(document.querySelectorAll('#decision .changed th'),n=>n.firstChild.textContent).join()==='本次申请,累计占用,规则'));
  check('151-projector',await fits()&&await js(()=>['#preview','#wfCarry','#decision summary'].every(s=>document.querySelector(s).getBoundingClientRect().bottom<=innerHeight)));
  await shot('compare','header');
  await act('#theme');await shot('dark','header');
  check('151-dark',await js(()=>document.documentElement.classList.contains('dark')));
  await act('#theme');
  for(const w of [1024,768,390,320]){
    await size(w,844);await wait(100);
    check('151-width-'+w,await fits());
    if(w===390) await shot('mobile','#labReview');
  }
  await size(1366,768);
  // A late response must stay invalid even if the user undid an edit.
  await js(()=>{
    const t=document.querySelector('#form [name=third]');
    document.querySelector('#form').requestSubmit();
    for(const v of ['12','11999.99']) {t.value=v;t.dispatchEvent(new Event('input',{bubbles:true}));}
  });
  await ready();
  check('151-stale-result',await disabled()&&await values('累计')==='49,999.99');
  await third('12000.001');await act('#preview');
  check('151-invalid',await disabled()&&await values('累计')==='49,999.99'&&!!await val('#notice'));
  await third('12000');await act('#preview');
  check('151-no-failed-column',await values('本次')==='11,999.99|12,000.00');
  await set('#form [name=first]','20000.01');
  check('151-lock-paid',await disabled());
  await act('#preview');
  check('151-edit-paid',await values('已付')==='20,000.00|20,000.01'&&await values('累计')==='50,000.00|50,000.01');
  await set('#form [name=second]','17999.99');
  check('151-lock-pending',await disabled());
  await set('#form [name=invoice]','49000.00');
  check('151-lock-invoice',await disabled());
  await act('#preview');
  check('152-all-hits',await values('规则')==='疑似拆单|超发票余额疑似拆单');
  await set('#contract','HT-002','change');
  check('151-contract',await disabled()&&!await values('本次')&&!(await val('#decision')).includes('HT-001'));
  await act('#preview');check('151-new-contract',await values('累计')==='50,000.00'&&(await val('#decision')).includes('HT-002'));
  await act('[data-case=large]');
  check('151-preset',await disabled()&&!await values('累计'));
  await act('#preview');check('151-single',await values('规则')==='单笔达线');
  await act('#refresh');check('151-reload',await disabled()&&!await values('累计'));
  await act('#preview');
  await act('#wfCarry');
  check('152-draft',await js(()=>document.querySelector('[name=wf_third]').value==='15000'&&
    document.querySelector('#wfQueue .wf-link')===null&&document.querySelector('#wfSubmit').disabled));
  await act('#wfOperator');await act('#wfPreview');await act('#wfSubmit');
  check('152-submit',(await val('#wfRef')).includes('待初审')&&(await val('.wf-pair')).includes('需要加签'));
  await handoff();
  check('152-no-shortcut',await js(()=>!document.querySelector('#wfChoice option[value=approve]')));
  await decide('退回补件');await handoff();
  await act('#wfAction .link');
  await set('#wfAction [name=wf_revision_amount]','11999.99');await act('#wfApply','确认补件重提');
  check('152-revise',(await val('#wfRef')).includes('v3')&&(await val('#wfRisk')).includes('AUTH-2026-2'));
  check('152-current',await js(()=>['未命中','尚未获批','49,999.99'].every(s=>document.querySelector('.wf-pair>div').innerText.includes(s))));
  check('152-history',await js(()=>['保留历史加签要求','v1','拆单','15,000.00','53,000.00'].every(s=>document.querySelector('.wf-pair>div+div').innerText.includes(s))));
  await shot('retained','header');
  await act('.wf-pair button');
  check('152-first-event',await js(()=>document.activeElement.dataset.version==='1'&&document.activeElement.textContent.includes('15,000.00')));
  await shot('history','#wfTrail');
  await size(320,818);await wait(100);
  check('152-mobile',await fits());
  await shot('mobile-route','#wfRisk');
  await size(1366,768);
  await handoff();await decide('复核通过');
  check('152-actual-route',(await val('#wfRef')).includes('待加签')&&(await val('.wf-pair')).includes('待加签'));
  await act('nav [data-view=lab]');
  check('151-role',await disabled()&&!await values('累计'));
  await set('#contract','HT-002','change');await third('11999.99');await act('#preview');
  check('151-read-only',await js(()=>document.querySelector('#save').disabled&&!document.querySelector('#wfCarry').disabled));
  await launch();
  check('152-clean-flow',(await val('.wf-pair')).includes('未触发加签')&&!await val('.wf-pair button'));
  await handoff();await decide('复核通过');
  check('152-no-escalation',(await val('#wfRef')).includes('待出纳核对'));
  await set('#role','admin','change');
  await act('nav [data-view=lab]');await act('#preview');
  check('152-ledger-unchanged',await js(async()=>{
    const r=await (await fetch('/api/studio')).json();
    return r.counts.payments===3000&&r.counts.invoices===1000&&r.saved===0;
  }));
  // Emulate a sample revision change in another tab of this disposable company.
  check('151-version-update',await js(async()=>{
    const {revision}=await (await fetch('/api/studio')).json();
    return (await fetch('/api/studio/reset',{method:'POST',headers:{'Content-Type':'application/json','X-Studio':'1'},
      body:JSON.stringify({revision,confirm:true})})).ok;
  }));
  await act('#preview');
  check('151-version',await disabled()&&!await values('累计')&&(await val('#notice')).includes('刷新'));
  await act('#refresh');await act('#preview');await act('#save');
  check('151-saved',await disabled()&&await values('累计')==='53,000.00'&&(await val('#decision')).includes('FP-X001'));
  await act('#decision button','下一组演练');
  check('151-saved-reset',await disabled()&&!await values('累计')&&await js(()=>document.querySelector('#contract').value==='HT-002'));
};
