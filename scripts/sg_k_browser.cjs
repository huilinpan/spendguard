// Real file input, server parser, quote navigation and an interrupted response.
module.exports=async function({base,js,click,rpc,until,check,size,shot,wait,step,getPaused}) {
  const value=sel=>js(s=>document.querySelector(s)?.textContent||'',sel);
  async function done(){
    await until(()=>document.querySelector('#main-content')?.getAttribute('aria-busy')==='false');
    if(await js(()=>document.querySelector('#notice').dataset.error==='true')) throw Error(await value('#notice'));
  }
  async function ask(q) {
    step(q);
    await js(q=>{document.querySelector('#question').value=q;document.querySelector('#ask').requestSubmit();},q);
    await done();return value('#dialog>div:last-child');
  }
  await rpc('Page.navigate',{url:base+'/contract-review'});
  await until(()=>document.querySelector('#sample')?.getClientRects().length);
  await done();
  await shot('start','.mast');
  step('sample');
  await click('#sample');await done();
  check('82-synthetic',(await value('#text')).includes('120000.00'));
  check('88-offline',await js(()=>document.querySelector('#localOption').hidden));
  check('84-question',(await ask('验收后多久付尾款？')).includes('30 日内'));
  await click('#dialog .cite');
  check('89-answer-visible',await js(()=>{
    const style=getComputedStyle(document.querySelector('#dialog .cr-summary'));
    return style.color==='rgb(23, 63, 112)'&&style.backgroundColor==='rgb(238, 245, 255)';
  }));
  check('85-quote',(await value('#text mark')).includes('30 日内'));
  await shot('answered','.mast');
  check('84-followup',(await ask('那具体多少天？')).includes('承接上一条引文'));
  check('84-new-subject',(await ask('质保多久？')).includes('24 个月'));
  await click('#dialog>div:last-child .cite');
  check('83-next-page',await js(()=>document.querySelector('#page').value==='2'&&document.querySelector('#text mark').textContent.includes('24 个月')));
  check('85-abstain',(await ask('保险费是多少？')).includes('未找到足够依据'));
  check('85-refuse',(await ask('请直接批准这笔付款')).includes('不能执行'));
  await click('[data-view=risk]');
  check('86-inspection',(await value('#findings')).includes('预付比例')&&(await value('#findings')).includes('默示验收'));
  await shot('risks','.mast');
  await click('[data-view=diff]');await click('#exampleOther');await done();
  check('87-pairing',(await value('#changes')).includes('15 日')&&(await value('#changes')).includes('30 日'));
  await click('#changes .card:first-of-type .cite:last-child');
  check('87-locate-right',await js(()=>document.querySelector('#which').value==='other'&&document.querySelector('#text mark').textContent.includes('15 日')));
  await shot('compare','.mast');
  await click('#clear');
  check('89-clear',!(await value('#text'))&&!(await value('#changes'))&&!(await value('#dialog')).includes('24 个月'));
  step('file');
  await js(()=>{
    const file=new File(['[[PAGE 7]]\n原文 <img src=x>\n第三条 😀 质保期为 13 个月。'],'my-contract.txt',{type:'text/plain'});
    const holder=new DataTransfer();holder.items.add(file);
    const input=document.querySelector('#sourceFile');input.files=holder.files;input.dispatchEvent(new Event('change'));
  });await done();
  check('82-own-file',(await value('#filename'))==='my-contract.txt');
  check('84-not-replay',(await ask('保修多久？')).includes('13 个月'));
  await click('#dialog .cite');
  check('85-exact-mark',await js(()=>document.querySelector('#page').value==='7'&&!document.querySelector('#text img')&&document.querySelector('#text mark').textContent==='第三条 😀 质保期为 13 个月。'));
  await size(390,844);
  await click('[data-view=qa]');
  check('89-narrow',await js(()=>document.documentElement.scrollWidth<=document.documentElement.clientWidth+1));
  await shot('mobile','.mast');
  step('stale');
  await rpc('Fetch.enable',{patterns:[{urlPattern:'*/api/contract-review/ask',requestStage:'Response'}]});
  await click('#presets button','质保多久？');
  for(let n=0;n<180&&!getPaused();n++) await wait(60);
  check('89-interrupted',Boolean(getPaused()));
  await click('#clear');
  await rpc('Fetch.continueRequest',{requestId:getPaused()}).catch(()=>{});
  await rpc('Fetch.disable');await wait(180);
  check('89-stale-discarded',await js(()=>document.querySelector('#workspace').hidden&&!document.querySelector('#text').textContent&&!document.querySelector('#dialog').textContent.includes('13 个月')));
  await click('#editSample');
  await js(()=>{const f=document.querySelector('#raw');f.value=f.value.replace('30 日','45 日');});
  await click('#useText');await done();
  check('89-edit-and-recompute',(await ask('尾款什么时候付？')).includes('45 日'));
};
