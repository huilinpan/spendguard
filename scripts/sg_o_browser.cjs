// O: exercise the local interface as a human would, with a disposable Edge profile.
module.exports=async function({base,js,click,rpc,until,check,size,shot,step}) {
  const val=sel=>js(s=>document.querySelector(s)?.textContent||'',sel);
  const ready=()=>until(()=>document.querySelector('#stage')?.getAttribute('aria-busy')==='false');
  async function act(sel,label='') {step(sel+' '+label);await click(sel,label);await ready();}
  async function set(sel,value,kind='input') {
    await js((sel,value,kind)=>{const node=document.querySelector(sel);node.value=value;
      node.dispatchEvent(new Event(kind,{bubbles:true}));},sel,value,kind);
    await ready();
  }
  const is=async state=>(await val('#wfRef')).includes(state);
  let change=0;
  const handoff=async role=>{
    await act('#wfAction button.primary');
    check('113-'+(++change)+'-'+role,await js(r=>document.querySelector('#role').value===r,role));
  };
  const decide=async label=>{
    await act('#wfAction .link');await act('#wfApply','确认'+label);
  };
  await rpc('Page.navigate',{url:base+'/interview#workflow'});
  await until(()=>document.querySelector('#title')?.textContent==='流程沙箱');
  await ready();
  check('112-entry',await js(()=>document.querySelector('#wfSubmit').hidden));
  await act('#wfOperator');
  await act('#wfPreview');
  check('112-amounts',(await val('#wfPreviewText')).includes('53000.00'));
  await shot('draft','header');
  await set('#wfForm [name=wf_third]','15000.01');
  check('112-recheck',await js(()=>document.querySelector('#wfSubmit').disabled));
  await act('[data-scenario=split]');await act('#wfPreview');await act('#wfSubmit');
  check('112-review',await is('待初审'));
  await handoff('approver');
  check('115-blocked',await js(()=>!document.querySelector('#wfChoice option[value=approve]'))&&
    (await val('#wfRisk')).includes('先退回补件'));
  await shot('risk','header');
  await decide('退回补件');
  check('114-returned',await is('待补件'));
  await handoff('operator');
  await act('#wfAction .link');await set('#wfAction input[name=wf_revision_amount]','12000');
  await shot('returned','#wfCase');
  await act('#wfApply','确认补件重提');
  check('114-material',await is('待初审')&&(await val('#wfRisk')).includes('AUTH-2026-2'));
  check('115-equality',(await val('#wfRisk')).includes('50000.00'));
  await handoff('approver');await decide('复核通过');
  check('115-escalated',await is('待加签'));
  await handoff('admin');await decide('复核通过');
  check('116-notpaid',await is('待出纳核对'));
  await handoff('cashier');await decide('核对归档');
  check('116-archive',await is('已归档')&&await js(()=>document.querySelectorAll('#wfEvents .wf-entry').length===6));
  await shot('closed','header');
  await set('#role','auditor','change');await act('#wfReport');
  check('117-history',await js(()=>['15,000.00','12,000.00','AUTH-2026-2','SHA-256','未记账','FK-X001-3'].every(
    s=>document.querySelector('.wf-paper').textContent.includes(s))));
  await shot('report','#dtitle');
  const pdf=await rpc('Page.printToPDF',{printBackground:true});
  const bytes=Buffer.from(pdf.data,'base64');
  check('117-print',bytes.subarray(0,5).toString()==='%PDF-'&&bytes.length>10000);
  require('fs').writeFileSync(require('path').join(process.argv[3],'report.pdf'),bytes);
  await js(()=>{const old=URL.createObjectURL;
    URL.createObjectURL=b=>{window.captured=b.text();return old.call(URL,b);};
    HTMLAnchorElement.prototype.click=function(){window.fileName=this.download;};});
  await act('.wf-tools button','导出 JSON');
  check('117-export',await js(async()=>{
    const text=await window.captured,d=JSON.parse(text);
    return d.events.length===6&&d.events[2].material==='AUTH-2026-2'&&!d.paid&&d.simulated&&
      d.case.assessment.total==='50000.00'&&d.case.state==='closed'&&!text.includes('"stamp"')&&
      window.fileName===d.case.id+'-v6.json';
  }));
  await size(390,844);
  check('118-mobile-report',await js(()=>document.querySelector('#drawer').scrollWidth<=390));
  await act('#close');
  check('118-mobile',await js(()=>document.documentElement.scrollWidth<=390));
  await shot('mobile','#wfCase');
  await size(1280,940);
  await set('#wfFilter','mine','change');
  check('113-filter',(await val('#wfQueue')).includes('无匹配'));
  await set('#role','admin','change');await act('#wfClear');await act('#inside button','确认清空');
  check('116-clear',(await val('#wfSize'))==='0 / 20');
  await act('nav [data-view=lab]');await act('[data-case=clear]');await act('#preview');await act('#wfCarry');
  check('112-carry',await js(()=>document.querySelector('#wfForm [name=wf_third]').value==='10000'&&
      !document.querySelector('#wfDraft').hidden&&document.querySelector('#wfSubmit').disabled));
  await act('#wfOperator');await act('#wfPreview');await act('#wfSubmit');await handoff('approver');
  await decide('复核通过');
  check('115-regular',await is('待出纳核对')&&!(await val('#wfSteps')).includes('加签'));
  await act('nav [data-view=home]');
  check('118-unchanged',(await val('#metrics')).includes('5,590,601.05')&&await val('#riskCount')==='30');
};
