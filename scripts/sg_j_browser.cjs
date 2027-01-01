// Real loopback HTTP and disposable companies. Keep only status codes and assertion names.
const assert=require('node:assert/strict');
const fs=require('node:fs'),path=require('node:path');
module.exports=async function({phase,accounts,js,click,rpc,until,check,change,logout,guest,size,shot,wait,
  report,step,getPaused,resetPaused}) {
  const content=()=>js(()=>document.querySelector('#deliveryResults').textContent);
  async function ready(error=false) {
    await until(()=>document.querySelector('#deliveryPanel').getAttribute('aria-busy')==='false' &&
      document.querySelector('#deliveryStatus').textContent);
    assert.equal(await js(()=>document.querySelector('#deliveryStatus').dataset.error==='true'),error);
    return content();
  }
  async function login(key) {
    step(key);await guest();await click('#loginOpen');
    await js(cred=>{
      const f=document.querySelector('#loginForm');
      for(const [k,v] of Object.entries(cred)) f.elements.namedItem(k).value=v;
      f.requestSubmit();
    },accounts[key]);
    await until(()=>document.querySelector('#roleDesk')?.getClientRects().length);
    await click('#deskSections button','离线运维');
    await click('#deskRows button','离线预检与导入');await ready();
    if(phase==='switch') return;
    const role=key.slice(1),monitor=['admin','auditor'].includes(role);
    const n=monitor?3:1;
    check(key+'-visible',await js(n=>['#deskRows','#deliveryTabs'].every(s=>document.querySelectorAll(s+' button').length===n),n));
    const access=await js(async()=>{
      const call=async (path,data)=>{try{await workspaceAPI('/api/'+path,data);return 200;}catch(e){return e.status;}};
      const empty={dataset:'open_items',format:'json',schema_version:'v2',batch_id:'EMPTY',records:[]};
      return [await call('exchange/schema'),await call('exchange/preflight',empty),await call('exchange/import',empty),
        await call('exchange/export'),await call('ops/runtime')];
    });
    assert.deepEqual(access,[200,200,role==='cashier'?400:403,monitor?200:403,monitor?200:403]);
    if(role!=='admin') {
      const recovery=await js(async()=>{try{await workspaceAPI('/api/ops/recover-jobs',{});return 200;}catch(e){return e.status;}});
      assert.equal(recovery,403);access.push(recovery);
    }
    report.roles.push({key,access});
  }
  async function tab(view) {
    step(view);await click('#deliveryTabs [data-view="'+view+'"]');return ready();
  }
  async function submit(values,error=false) {
    await js(data=>{
      const form=document.querySelector('#deliveryResults form');
      for(const [k,v] of Object.entries(data)) {
        const field=form.elements.namedItem(k);
        field.value=v;field.dispatchEvent(new Event('input',{bubbles:true}));
      }
      if(!form.checkValidity()) throw Error('invalid fields');
      form.requestSubmit();
    },values);
    return ready(error);
  }
  async function pause(action) {
    step('pause-'+action);resetPaused();
    await rpc('Fetch.enable',{patterns:[{urlPattern:'*/api/exchange/export*',requestStage:'Response'}]});
    await click('#deliveryResults button','读取导出记录');
    for(let i=0;i<400&&!getPaused();i++) await wait(70);
    assert.ok(getPaused());
    if(action==='switch') await js(async cred=>{await workspaceAPI('/api/login',cred);},accounts.boperator);
    else await change(action);
    await rpc('Fetch.continueRequest',{requestId:getPaused()});await rpc('Fetch.disable');
    await until(()=>!document.querySelector('#deliveryResults').textContent && !document.querySelector('#deliveryPanel').open);
    check('isolation-'+action,!(await content()));
  }
  check('guest-hidden',await js(()=>document.querySelector('#deliveryPanel').hidden));
  const item={direction:'payable',source_type:'invoice',source_ref:'J-USD',counterparty:'合成供方',
    original_amount:'9007199254740993.01',issued_on:'2026-06-01',due_on:'2026-06-30',
    currency:'USD',external_source_system:'LOCAL',source_ref_ext:'EXT-01'};
  const batch={format:'json',batch_id:'J-A',expected_currency:'USD',payload:JSON.stringify([item])};
  const preview=()=>js(()=>document.querySelector('#deliveryResults textarea')?.value||'');
  if(phase==='switch') {
    await login('aadmin');await tab('export');await pause('switch');return;
  }
  for(const role of ['operator','approver','cashier','admin','auditor']) {
    const key=phase+role;await login(key);
    const canPost=role==='cashier';
    if(phase==='a'&&canPost) {
      const fail=await submit({...batch,payload:JSON.stringify([item,{...item,source_ref:'@BAD'}])},true);
      check('80-invalid',fail.includes('危险')&&!fail.includes('确认整批导入'));
      check('80-preview',(await submit(batch)).includes('确认整批导入'));
      await js(()=>document.querySelector('#deliveryResults textarea').dispatchEvent(new Event('input',{bubbles:true})));
      check('80-edit-invalidates',!(await content()).includes('确认整批导入'));
      await submit(batch);await click('#deliveryResults button','确认整批导入');
      check('80-committed',(await ready()).includes('实际新增1'));
      const repeated=await submit(batch);
      check('80-duplicate',repeated.includes('重复跳过1')&&!repeated.includes('确认整批导入'));
      await size(390,844);
      check('80-mobile',await js(()=>document.querySelector('#deliveryPanel').scrollWidth<=document.querySelector('#deliveryPanel').clientWidth+1));
      await shot('mobile','#deliveryPanel');await size(1280,940);
    } else {
      const text=await submit(batch);
      check(key+'-preflight',text.includes('确认整批导入')===canPost);
    }
    if(['admin','auditor'].includes(role)) {
      const runtime=await tab('runtime');
      check(key+'-recovery',runtime.includes('接管超时任务并清理')===(role==='admin'));
      if(role==='admin') {
        await click('#deliveryResults button','接管超时任务并清理');
        check(key+'-expired-draft',(await ready()).includes('删除草稿1'));
        await click('#deliveryResults button','刷新监测');await ready();
        if(phase==='a') await shot('runtime','#deliveryPanel');
      }
      await tab('export');
      await submit({currency:'USD'});
      const data=await preview();
      check(key+'-json',phase==='a'?data.includes(item.original_amount)&&data.includes('EXT-01'):!data);
      await submit({format:'csv'});
      const csv=await preview();
      check(key+'-csv',phase==='a'?csv.includes(item.original_amount)&&csv.includes('EXT-01'):!csv);
      if(phase==='a'&&role==='admin') {
        await shot('export','#deliveryPanel');
        const folder=path.resolve(process.argv[4]);
        await rpc('Page.setDownloadBehavior',{behavior:'allow',downloadPath:folder});
        await click('#deliveryResults button','下载已核对文件');await ready();
        const file=path.join(folder,'SG-open_items-USD-v2.csv');
        for(let n=0;n<120&&!fs.existsSync(file);n++) await wait(100);
        check('80-file-bytes',fs.readFileSync(file,'utf8').replace(/\r\n/g,'\n')===csv);
        await tab('exchange');
        const same=await submit({...batch,format:'csv',payload:csv});
        check('80-csv-readback',same.includes('重复跳过1')&&!same.includes('确认整批导入'));
      }
      if(role==='auditor') {await pause(phase==='a'?'revoke':'restrict');continue;}
    }
    await logout();
  }
};
