// Native Node 22+ and a disposable loopback Chromium profile. No installed browser libraries.
const fs=require('node:fs'), path=require('node:path'), {spawn}=require('node:child_process');
const assert=require('node:assert/strict'), readline=require('node:readline');
const input=readline.createInterface({input:process.stdin});
const read=()=>new Promise(resolve=>input.once('line',l=>resolve(JSON.parse(l))));
const wait=ms=>new Promise(resolve=>setTimeout(resolve,ms));
const [browser,out]=process.argv.slice(2);
const report={roles:[],checks:[],errors:[]};
let ws, edge, id=0, tabsession, current='start', paused, crashed=false;
const pending=new Map();
const timeoutMs=45000;
function rpc(method,params={},sessionId=tabsession) {
  return new Promise((resolve,reject)=>{
    const key=++id;
    const timer=setTimeout(()=>{pending.delete(key);reject(Error('Timeout '+method));},timeoutMs);
    pending.set(key,r=>{clearTimeout(timer); r.error?reject(Error(method+' '+r.error.code)):resolve(r.result);});
    ws.send(JSON.stringify({id:key,method,params,sessionId}));
  });
}
async function js(fn,...args) {
  const r=await rpc('Runtime.evaluate',{expression:'('+fn.toString()+')(...'+JSON.stringify(args)+')',
    returnByValue:true,awaitPromise:true,userGesture:true});
  if(r.exceptionDetails) throw Error(r.exceptionDetails.exception?.description?.slice(0,135)||'page exception');
  return r.result?.value;
}
async function until(fn,...args) {
  const end=Date.now()+timeoutMs;
  while(Date.now()<end) {
    if(crashed || ws.readyState!==1) throw Error('Chromium stopped');
    if(await js(fn,...args).catch(()=>false)) return;
    await wait(90);
  }
  throw Error('timeout '+fn.toString().slice(0,100));
}
async function click(selector,text='') {
  assert.ok(await js((sel,label)=>{
    const target=Array.from(document.querySelectorAll(sel)).find(n=>!label || n.textContent.trim()===label);
    if(!target || target.disabled || !target.getClientRects().length || target.closest('[inert]')) return false;
    target.click(); return true;
  },selector,text),'invisible control '+selector+' '+text);
}
async function submit(title,values,scope='#opResults') {
  const errors=await js((root,title,data)=>{
    const f=Array.from(document.querySelectorAll(root+' form')).find(f=>f.querySelector('h3')?.textContent===title);
    if(!f || !f.getClientRects().length || f.closest('[inert]')) return ['missing form '+title];
    for(const [name,value] of Object.entries(data)) {
      const field=f.querySelector('[name="'+name+'"]');
      if(!field) return ['missing '+name];
      if(value.startsWith('@option:')) {
        const opt=Array.from(field.options).find(o=>o.text.includes(value.substring(8)));
        if(!opt) return ['missing option '+name];
        field.value=opt.value;
      } else field.value=value;
      field.dispatchEvent(new Event('input',{bubbles:true}));
    }
    if(!f.checkValidity()) return Array.from(f.querySelectorAll(':invalid'),n=>n.name);
    f.requestSubmit();return [];
  },scope,title,values);
  assert.deepEqual(errors,[]);
  await ready();
}
async function ready(){
  await until(()=>document.querySelector('#operationsPanel')?.getAttribute('aria-busy')==='false'
    && document.querySelector('#opStatus').textContent.length>0);
  const problem=await js(()=>document.querySelector('#opStatus').dataset.error==='true'?document.querySelector('#opStatus').textContent:'');
  if(problem) throw Error('page status '+problem.slice(0,120));
}
const content=()=>js(()=>document.querySelector('#opResults').innerText);
async function tab(key) {
  await click('#opTabs [data-view="'+key+'"]');
}
async function query(key) {
  await tab(key);
  await click('#opControls button','查询与刷新'); await ready();
  return content();
}
async function shot(name,selector='#operationsPanel') {
  await js(sel=>document.querySelector(sel).scrollIntoView({block:'start',behavior:'instant'}),selector);
  await wait(240);
  const {data}=await rpc('Page.captureScreenshot',{format:'png'});
  fs.writeFileSync(path.join(out,name+'.png'),Buffer.from(data,'base64'));
}
function check(key,ok) {
  assert.ok(ok,key);
  report.checks.push(key);
}
// The contract link opens a separate, same-service tab. Follow that real link and
// restore the original studio target, including the current browser session.
async function inContractTab(base,open,visit) {
  const studio=tabsession;
  const pages=async()=>(await rpc('Target.getTargets',{})).targetInfos;
  const existing=new Set((await pages()).map(t=>t.targetId));
  await open();
  const end=Date.now()+timeoutMs;
  let tab;
  while(Date.now()<end&&!tab) {
    tab=(await pages()).find(t=>!existing.has(t.targetId)&&t.type==='page'&&t.url===base+'/contract-review');
    if(!tab) await wait(50);
  }
  assert.ok(tab,'contract tab did not open');
  const targetId=tab.targetId;
  try {
    tabsession=(await rpc('Target.attachToTarget',{targetId,flatten:true})).sessionId;
    await rpc('Page.enable');await rpc('Runtime.enable');
    await visit();
  } finally {
    tabsession=studio;
    await rpc('Target.closeTarget',{targetId});
    await rpc('Page.bringToFront');
  }
}
async function main() {
  const {base,accounts,phase,accounting,planning,delivery}=await read();
  assert.match(base,/^http:\/\/127\.0\.0\.1:[0-9]+$/);
  const profile=process.argv[4];
  edge=spawn(browser,['--headless=new','--no-first-run','--no-default-browser-check','--disable-extensions',
    '--disable-breakpad','--disable-crash-reporter','--disable-sync','--disable-background-networking','--disable-component-update','--disable-default-apps',
    '--disable-features=msEdgeSidebarV2,msEdgeFirstRunExperience','--disable-gpu','--no-proxy-server',
    '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1','--remote-debugging-port=0',
    '--remote-debugging-address=127.0.0.1','--user-data-dir='+profile,'about:blank'],
    {stdio:'ignore',windowsHide:true});
  const portFile=path.join(profile,'DevToolsActivePort');
  for(let i=0;i<200&&!fs.existsSync(portFile);i++) await wait(100);
  const [port,endpoint]=fs.readFileSync(portFile,'utf8').trim().split(/\r?\n/);
  ws=new WebSocket('ws://127.0.0.1:'+port+endpoint);
  await new Promise((resolve,reject)=>{ws.onopen=resolve;ws.onerror=reject;});
  ws.onmessage=e=>{
    const event=JSON.parse(e.data);
    if(event.id) {pending.get(event.id)?.(event);pending.delete(event.id);return;}
    if(event.method==='Page.javascriptDialogOpening') rpc('Page.handleJavaScriptDialog',{accept:true});
    if(event.method==='Inspector.targetCrashed') crashed=true;
    if(event.method==='Runtime.exceptionThrown') report.errors.push(event.params.exceptionDetails.text);
    if(event.method==='Fetch.requestPaused') paused=event.params.requestId;
  };
  report.browser=(await rpc('Browser.getVersion')).product;
  const {targetId}=await rpc('Target.createTarget',{url:'about:blank'});
  tabsession=(await rpc('Target.attachToTarget',{targetId,flatten:true})).sessionId;
  await rpc('Page.enable');await rpc('Runtime.enable');await rpc('Inspector.enable');
  const size=(width,height)=>rpc('Emulation.setDeviceMetricsOverride',{width,height,deviceScaleFactor:1,mobile:false});
  await size(1280,940);
  if(phase==='rehearsal') {
    await require('./sg_q7_browser.cjs')({base,js,rpc,until,check,size,shot,wait,inContractTab,step:name=>{current=name;}});
    assert.deepEqual(report.errors,[]);
    fs.writeFileSync(path.join(out,'acceptance.json'),JSON.stringify(report,null,2));
    return;
  }
  if(phase==='trace'||phase==='payment'||phase==='reader'||phase==='dialogue'||phase==='trend'||phase==='shell'||phase==='prep'||phase==='workflow'||phase==='inspection'||phase==='contract'||phase==='studio'||phase==='copilot') {
    await require(phase==='trace'?'./sg_q6_browser.cjs':phase==='payment'?'./sg_q5_browser.cjs':phase==='reader'?'./sg_q4_browser.cjs':phase==='dialogue'?'./sg_q3_browser.cjs':phase==='trend'?'./sg_q2_browser.cjs':phase==='shell'?'./sg_q1_browser.cjs':phase==='prep'?'./sg_p_browser.cjs':phase==='workflow'?'./sg_o_browser.cjs':phase==='inspection'?'./sg_n_browser.cjs':phase==='copilot'?'./sg_m_browser.cjs':phase==='studio'?'./sg_l_browser.cjs':'./sg_k_browser.cjs')({base,js,click,rpc,until,check,size,shot,wait,
      step:name=>{current=name;},getPaused:()=>paused});
    assert.deepEqual(report.errors,[]);
    fs.writeFileSync(path.join(out,'acceptance.json'),JSON.stringify(report,null,2));
    return;
  }
  await rpc('Page.navigate',{url:base+'/enterprise'});
  const guest=()=>until(()=>document.querySelector('#loginOpen')?.getClientRects().length);
  await guest();
  if(!accounting && !planning && !delivery) check('guest-hidden',await js(()=>document.querySelector('#operationsPanel').hidden));
  async function login(key) {
    current=key;
    await guest();
    await click('#loginOpen');
    await js(values=>{
      const form=document.querySelector('#loginForm');
      for(const [name,value] of Object.entries(values)) form.elements.namedItem(name).value=value;
      form.requestSubmit();
    },accounts[key]);
    await until(()=>document.querySelector('#roleDesk')?.getClientRects().length);
    await click('#deskSections button','履约与结算');
    await click('#deskRows button','逐行与分批核对');
    await until(()=>document.querySelector('#opControls form')?.getClientRects().length);
  }
  async function logout(){
    await click('#logout');await guest();
  }
  async function change(action) {process.stdout.write(action+'\n');await read();}
  if(accounting || planning || delivery) {
    await require(delivery?'./sg_j_browser.cjs':planning?'./sg_hi_browser.cjs':'./sg_fg_browser.cjs')({phase,accounts,js,click,rpc,until,check,change,logout,guest,size,shot,wait,
      report,step:name=>{current=name;},getPaused:()=>paused,resetPaused:()=>{paused=null;}});
    assert.deepEqual(report.errors,[]);
    fs.writeFileSync(path.join(out,phase+'.json'),JSON.stringify(report,null,2));
    return;
  }
  if(phase==='switch') {
    await login('cauditor');
    current='ambiguous-scenarios';
    await tab('closing');
    await submit('跨模块关账复核',{period:'2026-06',as_of:'2026-06-24',ar_collection_on:'2026-06-26',partial_ar_amount:'20000.00'},'#opControls');
    const series=await js(()=>Array.from(document.querySelectorAll('#opResults details:first-of-type table'),t=>({
      label:t.parentElement.getAttribute('aria-label'),last:t.tBodies[0].rows[t.tBodies[0].rows.length-1].cells[4].textContent
    })));
    check('61-six-branches',series.length===6);
    for(const [name,matched,unrelated] of [['全额回款','45000.00','15000.00'],['部分回款','15000.00','-15000.00'],['回款延期','-5000.00','-35000.00']]) {
      for(const [kind,amount] of [['假设待确认扣款匹配',matched],['假设扣款无关',unrelated]]) {
        check('61-'+name+'-'+kind+'-'+amount,series.some(s=>s.label.startsWith(name) && s.label.includes(kind) &&
          s.label.endsWith('期末 '+amount) && s.last===amount));
      }
    }
    await logout();
    await login('aoperator');
    current='same-name-switch';
    await query('statement');
    await rpc('Fetch.enable',{patterns:[{urlPattern:'*/api/receivables/statement*',requestStage:'Response'}]});
    await click('#opControls button','查询与刷新');
    for(let i=0;i<150&&!paused;i++) await wait(75);
    assert.ok(paused);
    await js(async cred=>{await workspaceAPI('/api/login',cred);},accounts.boperator);
    await rpc('Fetch.continueRequest',{requestId:paused});await rpc('Fetch.disable');
    await until(()=>document.querySelector('#opTabs button') && !document.querySelector('#opControls form'));
    check('same-name-switch-cleared',await js(()=>!document.querySelector('#opResults').textContent));
    await click('#deskSections button','履约与结算');
    await click('#deskRows button','客户对账单');
    const currentData=await query('statement');
    check('same-name-switch-isolated',currentData.includes('合成客户-b')&&!currentData.includes('合成客户-a'));
    await logout();
  }
  for(const tag of phase==='switch'?[]:[phase]) for(const role of ['admin','operator','cashier','approver','auditor']) {
    const key=tag+role;
    await login(key);
    const hasForm=title=>js(t=>Array.from(document.querySelectorAll('#opResults form h3')).some(h=>h.textContent===t),title);
    if(key==='aadmin') {
      current='lines';
      await click('#opControls button','填入同总量错行示例');
      await click('#opControls button','核对明细');await ready();
      check('54-sku', (await content()).includes('存在差异'));
      await js(()=>{
        const lines=document.querySelectorAll('#opControls .op-repeat');
        const qty=lines[2].querySelectorAll('[name=quantity]');
        qty[0].value='4';qty[1].value='4';
        lines[1].querySelector('[name=qty_returned]').value='2';
        document.querySelector('#opControls [name=mode]').value='part';
      });
      await click('#opControls button','核对明细');await ready();
      check('54-partial-return',(await content()).includes('80.08'));
      await tab('monthly');
      await submit('月度合同计划',{total:'100.00',planned:'100',start:'2024-01-31',count:'3',as_of:'2024-02-29'},'#opControls');
      const plan=await content();
      check('55-tail-and-leap',plan.includes('33.34')&&plan.includes('66.66')&&plan.includes('2024-02-29'));
      await shot('monthly');
      await size(390,844);
      check('mobile-panel-fit',await js(()=>document.querySelector('#operationsPanel').scrollWidth<=document.querySelector('#operationsPanel').clientWidth+2));
      await shot('mobile');
      await size(1280,940);
      current='confirmed-monthly';
      await js(()=>{
        document.querySelector('#obligationBook').open=true;
        document.querySelector('#obContractNo').value='CT-55';
      });
      await click('#obRead');
      await until(()=>document.querySelector('#obSchedule').textContent.includes('33.34'));
      check('55-confirmed',await js(()=>document.querySelector('#obSchedule').textContent.includes('月度计划')));
      current='invoice';
      await click('#deskRows button','原票、红冲与余额');
      await until(()=>document.querySelector('#financePanel').innerText.includes('10.01'));
      const inv=await js(()=>document.querySelector('#financePanel').textContent);
      check('57-history-and-balance',['100.01','80.01','70.00','10.01','异常处置历史','查归档原票'].every(x=>inv.includes(x)));
      current='approval';
      await click('#deskRows button','付款前复查');
      await js(()=>{const mine=document.querySelector('#approvalMine'); if(mine.checked) mine.click();});
      await until(()=>document.querySelector('#approvalPanel').textContent.includes('付款前复查 · 送审快照'));
      check('56-change',await js(()=>{const text=document.querySelector('#approvalPanel').textContent;
        return text.includes('待重审') && text.includes('审批线') && text.includes('登记前变化') && !/\d{16,}/.test(text);}));
    }
    current=key+'-settle';
    const initial=await query('settle');
    const register=await hasForm('确认银行扣款');
    assert.equal(register,role==='cashier');
    if(key==='acashier') {
      assert.ok(initial.includes('30000.00'));
      await submit('确认银行扣款',{reference:'PAY-58',request:'@option:OLD',bank_entry_id:'@option:BANK-a',amount:'10000.00'});
      const documentText=await content();
      check('58-partial',['10000.00','20000.00','30000.00','PAY-58'].every(x=>documentText.includes(x)));
      await shot('settle');
      await submit('反向更正',{settlement_id:'@option:PAY-58',reference:'REV-58',note:'合成更正'});
      const reversed=await content();
      check('58-reverse',reversed.includes('REV-58') && reversed.includes('30000.00') && !reversed.includes('20000.00'));
    }
    current=key+'-statement';
    const stmt=await query('statement');
    assert.ok(stmt.includes('合成客户-'+tag) && !stmt.includes('合成客户-'+(tag==='a'?'b':'a')));
    const source=await hasForm('登记销售来源');
    assert.equal(source,role==='operator');
    if(key==='aoperator') {
      check('59-statement',['32000.00','18000.00','20000.00','30000.00','已更新','生效'].every(x=>stmt.includes(x)));
      await submit('登记销售来源',{sales_contract_no:'NEW',counterparty:'合成新增',invoice_no:'ADD-59',billed_amount:'0.01',
        due_on:await js(()=>document.querySelector('#opControls [name=as_of]').value),reference:'AR-NEW'});
      check('59-source',(await content()).includes('ADD-59'));
    }
    current=key+'-budget';
    await query('budget');
    const refund=await hasForm('退款'), move=await hasForm('重归属');
    assert.equal(refund,role==='cashier');assert.equal(move,role==='approver');
    if(key==='acashier') {
      const request='@option:REQ-60-a',reason='合成凭据';
      await submit('转实际',{request,amount:'40.00',reference:'ACT-60',reason});
      await submit('退款',{request,amount:'10.00',reference:'REF-60',reason,refund_policy:'return_to_budget',cause:'refund'});
      const text=await content();
      check('60-refund',['60.00','30.00','10.00','REF-60','ACT-60'].every(x=>text.includes(x)));
      await shot('budget');
    }
    current=key+'-closing';
    await query('closing');
    const prepare=await hasForm('登记关账准备');
    assert.equal(prepare,role==='cashier');
    if(role==='cashier') {
      await submit('登记关账准备',{reference:'PREP-61'});
      check('61-prepare',(await content()).includes('PREP-61') && !(await hasForm('确认正式关账')));
    }
    if(key==='bapprover') {
      check('61-confirmed-scenarios',await js(()=>document.querySelectorAll('#opResults details:first-of-type table').length===3));
      check('61-before-explanation',!(await hasForm('确认正式关账')) && (await content()).includes('受阻'));
      await submit('登记差异处置',{discrepancy_id:'@option:BANK-b',action:'explain',correction_ref:'B-SOURCE',reference:'B-EXPLAIN',note:'合成月末未核销依据'});
      check('61-explained',(await content()).includes('B-SOURCE') && await hasForm('确认正式关账'));
    }
    if(role==='approver') {
      const canClose=await hasForm('确认正式关账');
      check('61-guard',canClose===(await content()).includes('可复核'));
      if(canClose) {
        await submit('确认正式关账',{reference:'CLOSE-61'});
        check('61-formal',(await content()).includes('CLOSE-61'));
      }
    }
    const access=await js(async()=>{
      const get=async (path,post)=>{try{await workspaceAPI('/api/'+path,post?{}:undefined);return 200;}catch(e){return e.status;}};
      const paths=['payment-settlements','receivables/sources','budgets/refund','budgets/reattribute','close/prepare','close/formal'];
      return Promise.all(paths.map(path=>get(path,true)));
    });
    const allowed=['cashier','operator','cashier','approver','cashier','approver'];
    for(let i=0;i<access.length;i++) assert.ok(role===allowed[i]?[400,422].includes(access[i]):access[i]===403,'direct permission '+i+'/'+access[i]);
    report.roles.push({key,register,source,refund,move,prepare,access});
    if(role==='auditor') {
      current=key+'-late';
      await tab('statement');
      await rpc('Fetch.enable',{patterns:[{urlPattern:'*/api/receivables/statement*',requestStage:'Response'}]});
      paused=null;
      await click('#opControls button','查询与刷新');
      for(let i=0;i<150&&!paused;i++) await wait(75);
      assert.ok(paused);
      await change(tag==='a'?'revoke':'restrict');
      await rpc('Fetch.continueRequest',{requestId:paused});await rpc('Fetch.disable');
      await until(()=>document.querySelector('#operationsPanel').hidden);
      check(key+'-discard',await js(()=>document.querySelector('#opResults').textContent==='' &&
        !document.querySelector('#opControls input') && !document.querySelector('#opTabs button')));
      if(tag==='a') {
        await until(()=>!document.querySelector('#loginOpen').hidden);
        continue;
      }
    }
    await logout();
  }
  assert.deepEqual(report.errors,[]);
  fs.writeFileSync(path.join(out,phase+'.json'),JSON.stringify(report,null,2));
}
main().catch(async e=>{
  console.error('failed step',current,e.message.slice(0,200));
  if(tabsession && !crashed && ws.readyState===1) {
    const hint=await js(()=>['glStatus','opStatus','accountError','finState','approvalState'].map(id=>document.getElementById(id)?.innerText?.slice(0,80))).catch(()=>[]);
    console.error(JSON.stringify(hint));
  }
  process.exitCode=1;
}).finally(async()=>{
  if(ws?.readyState===1) {tabsession=undefined;await rpc('Browser.close').catch(()=>{});ws.close();}
  if(edge && edge.exitCode===null) {
    await Promise.race([new Promise(resolve=>edge.once('exit',resolve)),wait(3000)]);
    if(edge.exitCode===null) edge.kill();
  }
  input.close();
  process.exit(process.exitCode||0);
});
