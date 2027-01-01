// P: rehearsal, backup, restore and cleanup, with a disposable Edge profile.
module.exports=async function({base,js,click,rpc,until,check,size,shot,step}) {
  const val=sel=>js(s=>document.querySelector(s)?.textContent||'',sel);
  const ready=()=>until(()=>document.querySelector('#stage')?.getAttribute('aria-busy')==='false');
  async function act(sel,label='') {step(sel+' '+label);await click(sel,label);await ready();}
  async function set(sel,value,kind='input') {
    await js((sel,value,kind)=>{const node=document.querySelector(sel);node.value=value;
      node.dispatchEvent(new Event(kind,{bubbles:true}));},sel,value,kind);
    await ready();
  }
  async function pick(text){
    await js(body=>{
      const dt=new DataTransfer(),field=document.querySelector('#prepFile');
      dt.items.add(new File([body],'demo.json',{type:'application/json'}));
      field.files=dt.files;field.dispatchEvent(new Event('change'));
    },text);
    await ready();
  }
  const launch=()=>until(()=>document.querySelector('#prepCount')?.textContent==='10 / 10');
  await rpc('Page.navigate',{url:base+'/interview#delivery'});
  await launch();await ready();
  check('119-entry',(await val('#prepSummary')).includes('3,000')&&(await val('#prepMode')).includes('未连接外部账本'));
  await act('#prepCheck');
  check('120-check',(await val('#prepReady')).includes('演示就绪')&&await js(()=>document.querySelectorAll('#prepChecks li').length===10));
  check('124-steps',await js(()=>document.querySelectorAll('.prep-step').length===5&&
    document.querySelector('a.prep-step').getAttribute('href')==='/contract-review'));
  await shot('ready','header');
  await act('.prep-step:nth-child(2)');
  check('124-assistant',(await val('#title'))==='财务助手');
  await act('nav [data-view=delivery]');await act('.prep-step:nth-child(4)');
  await act('#sampleSheet');
  check('124-sheet',(await val('#sheetGrid')).includes('4,000.01'));
  await act('nav [data-view=delivery]');await act('.prep-step:nth-child(5)');
  check('124-workflow',(await val('#title'))==='流程沙箱');
  await act('nav [data-view=lab]');await act('#preview');await act('#save');
  await act('nav [data-view=delivery]');
  check('121-added',(await val('#prepSaved')).includes('1 组'));
  await js(()=>{const old=URL.createObjectURL;
    URL.createObjectURL=b=>{window.captured=b.text();return old.call(URL,b);};
    HTMLAnchorElement.prototype.click=function(){window.fileName=this.download;};});
  await act('#prepDownload');
  const text=await js(async()=>await window.captured),packet=JSON.parse(text);
  check('121-backup',packet.changes.length===1&&packet.changes[0].first==='20000.00'&&packet.digest.length===64&&
    !text.includes('stamp')&&!text.includes('ticket')&&await js(()=>window.fileName==='SpendGuard-demo-v2.json'));
  await act('nav [data-view=center]');await act('#reset');await act('#inside button','确认恢复');
  await act('nav [data-view=delivery]');
  check('122-reset',(await val('#prepSummary')).includes('3,000'));
  await pick(text.replace('20000.00','20000.01'));
  check('122-tamper',(await val('#notice')).includes('摘要')&&(await val('#prepSaved')).includes('0 组'));
  await pick(text);
  check('122-preview',await js(()=>document.querySelector('#prepApply').disabled&&
    ['5,590,601.05','5,570,601.05','1,395,000.00'].every(s=>document.querySelector('#inside').textContent.includes(s))));
  await shot('compare','#dtitle');
  await size(390,844);
  check('125-narrow-dialog',await js(()=>document.querySelector('#drawer').scrollWidth<=390));
  await act('#inside button','取消');
  check('122-cancel',(await val('#prepSummary')).includes('3,000'));
  await pick(text);await act('#prepAgree');await act('#prepApply');
  check('122-replace',(await val('#prepSummary')).includes('3,003')&&(await val('#prepSummary')).includes('v4'));
  check('125-mobile',await js(()=>document.documentElement.scrollWidth<=390));
  await shot('mobile','#delivery');
  await size(1280,940);
  await act('.prep-step:nth-child(1)');
  check('122-reconciled',(await val('#metrics')).includes('5,570,601.05')&&(await val('#riskCount'))==='31');
  await act('nav [data-view=delivery]');await set('#role','auditor','change');
  check('119-restricted',await js(()=>document.querySelector('#prepAdmin').hidden&&!document.querySelector('#prepAccess').hidden));
  await act('#prepEnd');await act('#inside button','取消');
  check('123-cancel',await js(()=>document.querySelector('#role').value==='auditor'));
  await act('#prepEnd');await shot('end','#dtitle');await click('#inside button','确认清理');
  await until(()=>document.querySelector('#role')?.value==='admin'&&document.querySelector('#prepCount')?.textContent==='10 / 10');
  await ready();
  check('123-new-session',(await val('#prepSaved')).includes('1 组')&&await js(()=>!document.querySelector('#drawer').open));
  await act('nav [data-view=inspection]');
  check('123-no-import',!(await val('#sheetGrid')).includes('4,000.01'));
};
