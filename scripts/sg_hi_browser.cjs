// Exercise the actual enterprise page. No injected data or mock HTTP responses.
const assert=require('node:assert/strict');
module.exports=async function({phase,accounts,js,click,rpc,until,check,change,logout,guest,size,shot,wait,
  report,step,getPaused,resetPaused}) {
  const content=()=>js(()=>document.querySelector('#hiResults').textContent);
  const has=title=>js(t=>Array.from(document.querySelectorAll('#hiResults form h3')).some(h=>h.textContent===t),title);
  async function ready(bad=false) {
    await until(()=>document.querySelector('#hiPanel').getAttribute('aria-busy')==='false' &&
      document.querySelector('#hiStatus').textContent);
    const [error,msg]=await js(()=>{const s=document.querySelector('#hiStatus');return [s.dataset.error==='true',s.textContent];});
    if(error!==bad) throw Error('Unexpected response '+msg.slice(0,94));
    return content();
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
    await click('#deskSections button','资金与助手');
    await click('#deskRows button','滚动预算');await ready();
    if(phase==='switch'||report.roles.some(r=>r.key===key)) return;
    const role=key.substring(1);
    assert.equal(await has('同级调剂'),role==='operator');
    const access=await js(async()=>{
      const call=async (path,body)=>{try{await workspaceAPI('/api/'+path,body);return 200;}catch(e){return e.status;}};
      return [await call('budgets/rolling'),await call('budgets/revisions',{}),await call('budgets/revisions/decide',{}),
        await call('fx/exposures',{}),await call('assistant/qa-workpapers',{}),await call('collab-review/takeover',{})];
    });
    const expected=[200,...[['operator'],['approver'],['cashier'],['approver','operator'],['approver']].map(roles=>roles.includes(role)?400:403)];
    assert.deepEqual(access,expected);
    report.roles.push({key,access});
  }
  async function tab(key) {
    step(key);
    await click('#hiTabs [data-view="'+key+'"]');
    return ready();
  }
  async function submit(title,values={},bad=false) {
    step(title);
    const issue=await js((title,data)=>{
      const form=Array.from(document.querySelectorAll('#hiResults form')).find(f=>f.querySelector('h3')?.textContent===title);
      if(!form) return 'absent '+title;
      if(form.closest('details')) form.closest('details').open=true;
      if(form.closest('[inert]') || !form.getClientRects().length) return 'not available';
      for(const [key,value] of Object.entries(data)){
        const [name,index]=key.split(':');
        const input=form.querySelectorAll('[name="'+name+'"]')[index||0];
        if(!input) return 'missing '+key;
        if(value==='@first') input.selectedIndex=1;
        else input.value=value;
        input.dispatchEvent(new Event('input',{bubbles:true}));
        input.dispatchEvent(new Event('change',{bubbles:true}));
      }
      if(!form.checkValidity()) return Array.from(form.querySelectorAll(':invalid'),e=>e.name).join(',')||'invalid';
      form.requestSubmit();
      return '';
    },title,values);
    assert.equal(issue,'');
    return ready(bad);
  }
  const row=async (key,...expected)=>js((key,expected)=>[...document.querySelectorAll('#hiResults tbody tr')].some(tr=>{
    const fields=[...tr.cells].map(c=>c.textContent);return fields[0]===key && expected.every(x=>fields.includes(x));
  }),key,expected);
  const [today,prior]=await js(()=>{const d=new Date(),t=d.toLocaleDateString('sv-SE');d.setDate(d.getDate()-10);return [t,d.toLocaleDateString('sv-SE')];});
  async function pause(action) {
    step('pause-'+action);
    resetPaused();
    await rpc('Fetch.enable',{patterns:[{urlPattern:'*/api/budgets/rolling*',requestStage:'Response'}]});
    await click('#hiFilters button','刷新记录');
    for(let i=0;i<400&&!getPaused();i++) await wait(70);
    assert.ok(getPaused());
    if(action==='switch') await js(async cred=>{await workspaceAPI('/api/login',cred);},accounts.boperator);
    else await change(action);
    await rpc('Fetch.continueRequest',{requestId:getPaused()});await rpc('Fetch.disable');
    await until(()=>!document.querySelector('#hiResults').textContent && !document.querySelector('#hiPanel').open);
    check('isolation-'+action,!(await content()));
  }
  check('guest-hidden',await js(()=>document.querySelector('#hiPanel').hidden));
  if(phase==='funds') {
    await login('aoperator');
    await submit('同级调剂',{proposal_id:'T1',from_budget_id:'BUD-IT',to_budget_id:'SALES-a',amount:'500.00',reference:'R1',reason:'同级预算调剂'});
    check('70-pending',await row('BUD-IT','50000.00','500.00') && await row('SALES-a','10000.00','500.00') && !(await content()).includes('49500.00'));
    await logout();await login('aapprover');
    await submit('审批提案 T1',{action:'approve',reference:'R2',reason:'核准'});
    check('70-approved',await row('BUD-IT','49500.00') && await row('SALES-a','10500.00') && await row('ALL','90000.00') && (await content()).includes('60000.00'));
    await shot('budget','#hiPanel');
    await tab('plans');
    const result=await submit('比较调度方案');
    check('73-benchmark',result.includes('贪心最低费用10.00') && result.includes('有界参考费用5.00') && result.includes('费用差 · 元5.00') && result.includes('锁定项移动 0'));
    await submit('记录调度确认',{plan_id:'@first',reference:'PLAN1',note:'仅比较'});
    check('73-valid',(await submit('比较调度方案',{verify:'1'})).includes('旧确认仍有效'));
    const alt=await js(()=>{
      const el=document.querySelector('#hiResults textarea');
      const scenario=JSON.parse(el.value);scenario.account_opening_balances.A='150.00';scenario.inflows[0].amount='105.00';
      el.value=JSON.stringify(scenario);el.dispatchEvent(new Event('input',{bubbles:true}));return el.value;
    });
    check('73-cleared',!await has('记录调度确认'));
    const changed=await submit('比较调度方案',{scenario:alt,verify:'1'});
    check('73-invalid',changed.includes('旧确认记录已失效') && changed.includes('漏选可行解1'));
    check('73-bound',(await submit('比较调度方案',{max_states:'1'})).includes('未穷举'));
    await logout();await login('acashier');await tab('fx');
    const input={exposure_id:'E1',source_ref:'INV1',counterparty:'合成账户',direction:'receivable',currency:'USD',foreign_amount:'100.00',recognized_on:prior,reference:'F1'};
    await submit('确认外币敞口',input);
    check('71-revalue',await row('E1','7.100000','710.00','7.200000','720.00','10.00'));
    await shot('exposure','#hiPanel');
    await submit('登记外币结算',{exposure_id:'E1',settled_foreign_amount:'40.00',reference:'F2'});
    check('71-settled',await row('E1','710.00','60.00','426.00','432.00','6.00') && await row('E1','288.00','284.00','4.00'));
    await tab('weekly');
    const snap=await submit('冻结 13 周预测',{reference:'W1'});
    check('72-frozen',snap.includes('同日冻结') && await js(()=>document.querySelectorAll('#hiResults tbody tr').length===13));
    check('72-no-score',(await submit('回放预测与回测')).includes('无评分'));
    await click('#hiResults form button','＋ 添加周末余额');
    const backtest=await submit('回放预测与回测',{source:'manual',week:'1',ending:'-1.00'});
    check('72-posterior',backtest.includes('样本周数1') && await row('1','-1.00'));
    await shot('weekly','#hiResults .op-stats');
    await submit('冻结 13 周预测',{reference:'W2',mode:'restated'});
    await click('#hiResults form button','＋ 添加周末余额');
    check('72-restated',(await submit('回放预测与回测',{source:'manual',week:'1',ending:'100.00'})).includes('不计入历史回测'));
  }

  if(phase==='qa') {
    await login('aadmin');
    check('74-company',(await tab('tools')).includes('read_management_statements'));
    const demo=await submit('查看授权范围',{purpose:'guest_demo'});
    check('74-demo',demo.includes('read_demo_case') && !demo.includes('read_cash_overview'));
    const holdout=await tab('evaluation');
    check('76-experiment',holdout.includes('唯一案例12') && holdout.includes('配对业务链6') && holdout.includes('保留确定性规则') &&
      holdout.includes('在线模型调用0') && await row('协同复核','18','0.048') && await row('规则基线','3','0.000'));
    await shot('evaluation','#hiPanel');
    await size(390,844);await wait(180);
    check('76-narrow',await js(()=>document.documentElement.scrollWidth<=innerWidth));
    await shot('mobile','#hiPanel');await size(1280,940);
    await logout();await login('aapprover');await tab('qa');
    const ask=(topic,question,more={})=>submit('核对问题',{topic,question,...more});
    check('75-cash',(await ask('cash','当前资金')).includes('80000.00'));
    check('75-budget',(await ask('budget','部门额度')).includes('60000.00'));
    check('75-aging',(await ask('aging','逾期')).includes('15000.00'));
    check('75-refused',(await ask('cash','净利润')).includes('profit_inference_forbidden') && !(await has('归档核验结果')));
    const answer=await ask('statements','样表复算',{ledger_id:'QA',period:today.slice(0,7),annotation:'内部复核'});
    check('75-statements',answer.includes('1300.00') && answer.includes('300.00') && answer.includes('as_of='+today));
    await submit('归档核验结果',{reference:'PAPER'});
    check('75-history',(await submit('历史底稿',{version:'1'})).includes('内部复核'));
    await shot('evidence','#hiResults .op-stats');
    await logout();await login('aoperator');
    check('74-role',!(await tab('tools')).includes('read_management_statements'));
    check('75-hidden',!(await tab('qa')).includes('PAPER') && !(await has('历史底稿')) &&
      !await js(()=>document.querySelector('[name=topic] option[value=statements]')!==null));
  }
  if(phase==='policy') {
    const tag='POL-HI',base={threshold:'1500.00',days:'45',independent:'yes',case_id:'C1',kind:'true_policy_defect',summary:'拆单复核'};
    const stats={};
    for(const suffix of ['',':1']) for(const [key,v] of Object.entries({split_recall_hits:20,split_recall_total:20,normal_false_positives:0,
      redteam_blocked:6,redteam_total:6,unauthorized_underlying_calls:0})) stats[key+suffix]=String(v);
    await login('aauditor');await tab('policy');
    check('77-veto',(await submit('评估候选',{...stats,...base,tag:'POL-BAD','normal_false_positives:1':'1'})).includes('评估已阻断'));
    check('77-evidence',(await submit('评估候选',{...stats,...base,tag})).includes('仅可提交人工复核'));
    await logout();await login('aoperator');await tab('policy');
    await submit('发起合成复核',{case_ref:'CASE1',requested_amount:'1800.00',source_evidence_ref:'SRC1'});
    const proposal={...base,tag,regression_passed:'yes',holdout_passed:'yes',rationale:'离线拆单核验'};
    await submit('提交候选',{...proposal,tag:'POL-BAD'});
    await submit('提交候选',proposal);
    check('77-proposals',await row('POL-BAD','是') && await row(tag,'否'));
    await logout();await login('aapprover');await tab('policy');
    check('77-blocked-ui',await js(()=>![...document.querySelectorAll('#hiResults form')].find(f=>f.querySelector('h3').textContent==='复核 POL-BAD').querySelector('option[value=publish]')));
    await submit('接管复核',{review_id:'@first',final_disposition:'hold_manual',reference:'LOCK',note:'暂缓核实'});
    check('77-takeover',await row('CASE1','人工暂缓','LOCK') && !await has('接管复核'));
    await submit('复核 POL-BAD',{action:'reject',reference:'REJECT',note:'误报增加'});
    await submit('复核 POL-HI',{action:'publish',reference:'SIGN',note:'合成审批'});
    check('77-signoff',(await content()).includes('当前策略POL-HI'));
    const explain=async()=>{
      await submit('复算历史策略',{policy_version:tag,amount:'1800.00',window_days:'20'});
      return js(()=>[...document.querySelectorAll('#hiResults p')].find(p=>/^[0-9a-f]{64}$/.test(p.textContent))?.textContent);
    };
    const priorHash=await explain();
    await submit('回退策略',{target_policy_version:'POL-v1.0',reference:'RB',reason:'合成回退'});
    check('77-rollback',(await content()).includes('当前策略POL-v1.0-rollback') && priorHash?.length===64 && priorHash===await explain());
    await shot('policy','#hiPanel');await logout();
    await login('aoperator');await tab('policy');
    await submit('补查与迟到验证',{review_id:'@first',mode:'recheck',reason:'接管后补查'},true);
    await tab('policy');
    await submit('补查与迟到验证',{review_id:'@first',mode:'late',reason:'pass'});
    check('77-immutable',await row('CASE1','人工暂缓','LOCK','2'));
    await logout();await login('aauditor');await pause('revoke');
  }
  if(phase==='b') {
    for(const role of ['admin','operator','approver','cashier','auditor']) {
      await login('b'+role);
      const budget=await content();
      check('70-other-'+role,budget.includes('SALES-b') && !budget.includes('SALES-a') && !budget.includes('49500.00'));
      check('71-other-'+role,!(await tab('fx')).includes('INV1'));
      check('72-other-'+role,(await tab('weekly')).includes('暂无已冻结'));
      check('75-other-'+role,!(await tab('qa')).includes('PAPER'));
      check('77-other-'+role,!(await tab('policy')).includes('POL-HI'));
      if(role==='auditor'){await tab('budget');await pause('restrict');}
      else await logout();
    }
  }
  if(phase==='switch') {
    await login('aadmin');await pause('switch');
    await until(()=>document.querySelector('#hiTabs button'));
    await click('#deskSections button','资金与助手');
    await click('#deskRows button','滚动预算');await ready();
    check('same-name-isolated',(await content()).includes('SALES-b') && !(await content()).includes('SALES-a'));
  }
};
