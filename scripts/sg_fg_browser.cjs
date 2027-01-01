// Actual browser checks for the independent accounting ledger, invoked by sg_de_browser.py --accounting.
const assert=require('node:assert/strict');
module.exports=async function({phase,accounts,js,click,rpc,until,check,change,logout,guest,size,shot,wait,
  report,step,getPaused,resetPaused}) {
  const content=()=>js(()=>document.querySelector('#glResults').textContent);
  const has=title=>js(t=>Array.from(document.querySelectorAll('#glResults form h3')).some(h=>h.textContent===t),title);
  async function ready(expectedError=false) {
    await until(()=>document.querySelector('#glPanel').getAttribute('aria-busy')==='false' &&
      document.querySelector('#glStatus').textContent);
    const [bad,msg]=await js(()=>{const s=document.querySelector('#glStatus');return [s.dataset.error==='true',s.textContent];});
    if(bad!==expectedError) throw Error('Unexpected response '+msg.slice(0,94));
  }
  async function login(key) {
    step(key);
    await guest();
    await click('#loginOpen');
    await js(cred=>{
      const f=document.querySelector('#loginForm');
      for(const [k,v] of Object.entries(cred)) f.elements.namedItem(k).value=v;
      f.requestSubmit();
    },accounts[key]);
    await until(()=>document.querySelector('#roleDesk')?.getClientRects().length);
    await click('#deskSections button','合成核算');
    await click('#deskRows button','账套设置');
    await ready();
    if(phase!== 'switch' && !report.roles.some(r=>r.key===key)) {
      const expected=!key.endsWith('operator')&&!key.endsWith('cashier');
      const tabVisible=await js(()=>!!document.querySelector('#glTabs [data-view=statements]'));
      const menuVisible=await js(()=>document.querySelector('#deskRows').textContent.includes('管理样表'));
      assert.equal(tabVisible,expected);assert.equal(menuVisible,expected);
      const access=await js(async()=>{
        const call=async (path,body)=>{try{await workspaceAPI('/api/accounting/'+path,body);return 200;}catch(e){return e.status;}};
        const query='?ledger_id=L&period=2026-07';
        return [await call('statements'+query),await call('statements/archive',{}),await call('grants',{})];
      });
      assert.deepEqual(access,[expected?200:403,expected?400:403,key.endsWith('admin')?400:403]);
      report.roles.push({key,tabVisible,menuVisible,access});
    }
  }
  async function tab(key) {
    step(key);
    await click('#glTabs [data-view="'+key+'"]');await ready();
    return content();
  }
  async function submit(title,data,rows=[],bad=false) {
    step(title);
    const issue=await js((title,data,rows)=>{
      const f=Array.from(document.querySelectorAll('#glResults form')).find(f=>f.querySelector('h3')?.textContent===title);
      if(!f) return 'absent '+title;
      if(f.closest('details')) f.closest('details').open=true;
      if(f.closest('[inert]') || !f.getClientRects().length) return 'not available';
      function fill(parent,values){
        for(const [key,value] of Object.entries(values)){
          const input=parent.querySelector('[name="'+key+'"]');
          if(!input) throw Error('missing '+key);
          if(value==='@first') input.selectedIndex=1;
          else input.value=value;
          input.dispatchEvent(new Event('input',{bubbles:true}));
        }
      }
      fill(f,data);
      rows.forEach((row,i)=>fill(f.querySelectorAll('.op-repeat .op-fields')[i],row));
      if(!f.checkValidity()) return Array.from(f.querySelectorAll(':invalid'),e=>e.name).join(',')||'invalid';
      f.requestSubmit();
      return '';
    },title,data,rows);
    assert.equal(issue,'');
    await ready(bad);
    return content();
  }
  async function review(ref) {
    await login('aapprover');
    await tab('vouchers');
    const text=await submit('复核凭证',{action:'approve',reference:ref});
    assert.ok(text.includes('待过账'));
    await logout();
  }
  async function post(ref) {
    await login('acashier');
    await tab('vouchers');
    const text=await submit('人工过账',{reference:ref});
    assert.ok(text.includes('已过账'));
    await logout();
  }
  async function pause(key,action) {
    await tab(key);
    resetPaused();
    await rpc('Fetch.enable',{patterns:[{urlPattern:'*/api/accounting/'+key+'*',requestStage:'Response'}]});
    await click('#glFilters button','刷新账套');
    for(let i=0;i<300&&!getPaused();i++) await wait(80);
    assert.ok(getPaused());
    if(action==='switch') await js(async cred=>{await workspaceAPI('/api/login',cred);},accounts.boperator);
    else await change(action);
    await rpc('Fetch.continueRequest',{requestId:getPaused()});await rpc('Fetch.disable');
    await until(()=>!document.querySelector('#glResults').textContent &&
      (document.querySelector('#glPanel').hidden || !document.querySelector('#glTabs [data-view=statements]')));
    check('isolation-'+action,!(await content()));
  }
  check('guest-hidden',await js(()=>document.querySelector('#glPanel').hidden));
  if(phase==='opening') {
    await login('aadmin');
    check('62-ledger',await has('创建合成账套') && (await content()).includes('实收资本'));
    const created=await submit('创建合成账套',{ledger_id:'TEST',name:'新建演练',reference:'CRT'});
    check('62-default-off',created.includes('未启用') && await has('启用账套'));
    await submit('启用账套',{reference:'ENABLE'});
    await submit('新增科目',{code:'1001',name:'库存现金',category:'asset',normal_side:'debit',reference:'ADD'});
    await submit('登记会计期间',{period:'2026-07',start_date:'2026-07-01',end_date:'2026-07-31',reference:'JUL'});
    check('62-account-period',(await content()).includes('库存现金') && (await content()).includes('2026-07-31'));
    await logout();
    await login('aoperator');await tab('opening');
    const rows=[{account_code:'1002',amount:'1000.00'},{account_code:'4001',amount:'999.99'}];
    const diff=await submit('期初批次预检',{},rows,true);
    check('63-penny',diff.includes('0.01') && !(await has('提交期初')));
    rows[1].amount='1000.00';
    await submit('期初批次预检',{},rows);
    await submit('提交期初',{batch_id:'OB',reference:'SUB'});
    check('63-no-self',!(await has('独立确认 OB')) && (await content()).includes('待确认'));
    await logout();
    await login('aapprover');await tab('opening');
    const opened=await submit('独立确认 OB',{reference:'CONF'});
    check('63-confirmed',opened.includes('1000.00') && opened.includes('期初已生效'));
    await shot('opening','#glPanel');await logout();
  }
  if(phase==='posting') {
    await login('aoperator');await tab('vouchers');
    const draft=await submit('新建凭证草稿',{voucher_date:'2026-07-05',source_event_key:'SALE',source_version:'v1',reference:'SALE-D'},
      [{account_code:'1002',debit:'100.00',summary:'合成收款'},{account_code:'6001',credit:'100.00',summary:'合成收入'}]);
    check('64-draft',draft.includes('SALE-D') && draft.includes('待复核') && !(await has('复核凭证')));
    const pending=await tab('close');
    check('68-blocked',pending.includes('未过账 1') && !(await has('提交关期复核')));
    await logout();
    await review('SALE-R');await post('SALE-P');
    await login('aoperator');await tab('vouchers');
    await submit('部分冲销草稿',{reverses_voucher_id:'@first',voucher_date:'2026-07-12',source_event_key:'REV',source_version:'v1',
      reference:'REV-D',note:'合成部分冲销'},[
      {original_line_no:'1',account_code:'1002',credit:'30.00',summary:'冲销收款'},
      {original_line_no:'2',account_code:'6001',debit:'30.00',summary:'冲销收入'}]);
    await logout();
    await review('REV-R');await post('REV-P');
    await login('aauditor');
    const replayed=await tab('replay');
    check('65-net',['SALE','REV','100.00','30.00','70.00','1070.00'].every(k=>replayed.includes(k)));
    const past=await submit('按截止日回放',{as_of:'2026-07-06'});
    check('65-cutoff',past.includes('1100.00') && !past.includes('REV') && !past.includes('1070.00'));
    await logout();
  }
  if(phase==='closing') {
    await login('aoperator');await tab('close');
    await submit('登记全期预检',{reference:'CHECK'});
    const pending=await submit('提交关期复核',{reference:'REVIEW'});
    check('68-submit',pending.includes('待独立复核') && !(await has('独立锁期')));
    await logout();
    await login('acloser');await tab('close');
    const locked=await submit('独立锁期',{reference:'LOCK'});
    check('68-lock',locked.includes('锁期快照 v1') && !(await has('授权重开')));
    await logout();await login('aapprover');await tab('close');
    const reopened=await submit('授权重开',{reference:'OPEN',reason:'独立复核后补录'});
    check('68-reopen',reopened.includes('已重开') && !(await has('独立锁期')));
    await logout();await login('acloser');await tab('close');
    const final=await submit('独立锁期',{reference:'LOCK2'});
    check('68-history',final.includes('锁期快照 v1') && final.includes('锁期快照 v2'));
    const live=await tab('statements');
    check('69-three-statements',['资产负债样表','损益样表','现金流样表','1070.00','70.00','SALE','REV','OB'].every(k=>live.includes(k)));
    const checks=await js(()=>({
      stats:Array.from(document.querySelectorAll('#glResults .op-stats strong'),e=>e.textContent),
      cash:Array.from(document.querySelectorAll('[aria-label="现金流样表"] tbody td'),e=>e.textContent)
    }));
    assert.deepEqual(checks.stats,['1070.00','0.00','1070.00','0.00','70.00','0.00','70.00']);
    assert.deepEqual(checks.cash,['1000.00','70.00','0.00','0.00','70.00','1070.00','0.00']);
    check('69-exact-cells',checks.stats.length===7 && checks.cash.length===7);
    await submit('归档当前样表',{reference:'V1'});
    await logout();await login('aauditor');await tab('statements');
    const saved=await submit('报表版本',{version:'1'});
    check('69-history',saved.includes('已归档 v1') && saved.includes('1070.00') && !(await has('归档当前样表')));
    await shot('statements','#glPanel');
    await size(390,844);
    check('69-mobile',await js(()=>document.querySelector('#glPanel').scrollWidth<=document.querySelector('#glPanel').clientWidth+2));
    await shot('mobile','#glPanel');
    await pause('statements','revoke');
  }
  if(phase==='b') {
    for(const role of ['admin','operator','cashier','approver','auditor']) {
      await login('b'+role);
      if(role==='admin') {
        const text=await tab('statements');
        check('69-missing',text.includes('不可计算') && !text.includes('1070.00'));
        await tab('mappings');await submit('保存整版规则',{reference:'MAP2'});
        check('66-rule',(await content()).includes('映射规则 · v2'));
      }
      if(role==='operator') {
        await tab('mappings');
        const body={source_kind:'payable_invoice',economic_event_id:'B-THREE',source_version:'v3',
          amount:'9.98',counterparty:'合成乙',department:'RD',voucher_date:'2026-07-09',reference:'MAP'};
        await submit('来源生成草稿',body,[],true);
        await tab('mappings');
        await submit('来源生成草稿',{...body,amount:'9.99'});
        const result=await tab('vouchers');
        check('66-verified-source',result.includes('B-THREE') && result.includes('9.99') && result.includes('待复核'));
      }
      if(role==='auditor') {
        await tab('reconcile');
        const rows=await js(()=>Array.from(document.querySelectorAll('#glResults tbody tr'),r=>Array.from(r.cells,c=>c.textContent)));
        check('67-penny-both',rows.some(r=>r[2]==='B-ONE'&&r[4]==='2'&&r[8]==='0.01')&&rows.some(r=>r[2]==='B-TWO'&&r[4]==='2'&&r[8]==='-0.01'));
        await shot('reconcile','#glPanel');
        await pause('statements','restrict');
      }
      await logout();
    }
  }
  if(phase==='switch') {
    await login('aadmin');
    await pause('statements','switch');
    await until(()=>document.querySelector('#glTabs button') && !document.querySelector('#glTabs [data-view=statements]'));
    await click('#deskSections button','合成核算');
    await click('#deskRows button','总分核对');await ready();
    check('same-name-isolated',(await content()).includes('B-ONE') && !(await content()).includes('1070.00'));
  }
};
