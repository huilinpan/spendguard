(() => {
  if (document.body.dataset.preview) return;
  const el = id => document.getElementById(id);
  const root = el('roleDesk'), crumb = el('deskCrumb'), filter = el('deskFilter');
  const status = el('deskState'), reload = el('deskReload');
  const roles = {admin:'管理员',operator:'经办',approver:'审批',cashier:'出纳',auditor:'审计',solo:'独立账号'};
  const primary = {
    admin:['teamPanel','成员管理与撤权','members'], operator:['batchCard','补件与重新核对'],
    approver:['approvalPanel','付款核证与审批'], cashier:['reconciliationPanel','核销余额与冲销记录','allocations'],
    auditor:['archive','查阅归档报告']
  };
  const sections = {
    '业务单据':[['batchCard','上传与核对五单'],['intakePanel','混合页与 CSV 预检'],['approvalPanel','付款审批记录'],['financePanel','发票、报销与供应商'],
      ['obligationBook','合同义务'],['budgetBook','预算管理'],['payeeBook','收款账户']],
    '履约与结算':[['operationsPanel','逐行与分批核对','lines'],['operationsPanel','月付计划试算','monthly'],
      ['approvalPanel','付款前复查'],['financePanel','原票、红冲与余额','invoice'],
      ['operationsPanel','付款结算与冲销','settle'],['operationsPanel','客户对账单','statement'],
      ['operationsPanel','预算转实与退款','budget'],['operationsPanel','跨模块关账','closing']],
    '往来':[['reconciliationPanel','往来对账与核销'],['receivablesPanel','应收跟进']],
    '资金':[['book','付款账本'],['treasuryPanel','账户、汇率与调拨'],['calendarPanel','付款日历'],
      ['cashflowPanel','现金流预测'],['schedulingPanel','调度模拟']],
    '合成核算':[['glPanel','账套设置','setup'],['glPanel','期初余额','opening'],['glPanel','凭证处理','vouchers'],
      ['glPanel','账簿回放','replay'],['glPanel','来源映射','mappings'],['glPanel','总分核对','reconcile'],
      ['glPanel','锁期与重开','close'],['glPanel','管理样表','statements']],
    '资金与助手':[['hiPanel','滚动预算','budget'],['hiPanel','外币敞口','fx'],['hiPanel','周预测与回测','weekly'],
      ['hiPanel','多账户调度','plans'],['hiPanel','工具授权','tools'],['hiPanel','问答与底稿','qa'],
      ['hiPanel','离线评测','evaluation'],['hiPanel','接管与策略','policy']],
    '离线运维':[['deliveryPanel','离线预检与导入','exchange'],['deliveryPanel','授权导出','export'],['deliveryPanel','运行与恢复','runtime']],
    '核算报表':[['archive','查阅归档报告'],['metricsPanel','财务指标'],['closingPanel','月结检查'],['historyPanel','历史核查']],
    '管理工具':[['teamPanel','成员与操作审计'],['scopePanel','部门与项目授权'],['assistantPanel','制度与财务助手']]
  };
  let identity, generation=0, section, groups={}, tasks=[], state='', current;
  function button(label, action) {
    const b=document.createElement('button');
    b.type='button'; b.textContent=label; b.onclick=action;
    return b;
  }
  function clear() {
    ++generation;
    identity=null; current=null; groups={}; tasks=[]; state='';
    root.hidden=crumb.hidden=true;
    reload.disabled=false;
    filter.value='';
    for (const id of ['deskRights','deskState','deskSections','deskRows','deskTrail']) el(id).replaceChildren();
  }
  function open([id,title,action,flow]) {
    const target=el(id);
    if (!identity || accountSwitchPending || !target || target.hidden) {
      status.textContent='入口已不可用，请刷新工作区。';
      return;
    }
    if (id==='deliveryPanel') window.DeliveryUI?.open(action);
    if (id==='hiPanel') window.PlanningUI?.open(action);
    if (id==='glPanel') window.AccountingUI?.open(action);
    if (id==='operationsPanel') window.OperationsUI?.open(action);
    if (action==='invoice') window.FinanceUI?.showInvoices?.();
    if (id==='approvalPanel') window.ApprovalUI?.locate?.(flow || null);
    if (target.tagName==='DETAILS') target.open=true;
    if (action==='allocations') window.ReconciliationUI?.loadAllocations();
    if (action==='members') el('teamLoad').click();
    current=target;
    el('deskTrail').textContent=section+' / '+title;
    target.prepend(crumb);
    crumb.hidden=false;
    target.tabIndex=-1;
    target.focus();
    target.scrollIntoView({block:'start'});
  }
  el('deskBack').onclick=()=>{
    crumb.hidden=true;
    if (current?.tagName==='DETAILS') current.open=false;
    current=null;
    filter.focus();
    root.scrollIntoView({block:'start'});
  };
  function render() {
    if(!identity) return;
    const items=section==='我的待办' ? [...tasks,...groups[section]] : groups[section];
    const q=filter.value.trim().toLowerCase();
    const rows=items.filter(x=>x[1].toLowerCase().includes(q));
    const n=generation;
    el('deskRows').replaceChildren(...rows.map(x=>button(x[1],()=>{if(n===generation) open(x);})));
    status.textContent=(section==='我的待办' ? state+' ' : '')+(rows.length ? '' : '未找到匹配项。');
    el('deskSections').replaceChildren(...Object.keys(groups).map(label=>{
      const b=button(label,()=>{if(n!==generation)return;section=label;filter.value='';render();filter.focus();});
      b.setAttribute('aria-pressed',String(label===section));
      return b;
    }));
  }
  filter.oninput=render;
  reload.onclick=async()=>{
    if(!identity || reload.hidden || reload.disabled || accountSwitchPending) return;
    const n=++generation;
    reload.disabled=true;
    tasks=[]; section='我的待办'; state='正在读取付款待办…';render();
    try {
      const result=await workspaceAPI('/api/approvals');
      if(n!==generation) return;
      tasks=result.requests.filter(r=>result.tasks.includes(r.flow)).map(r=>{
        const action=r.stale_reason?'待重审':({approved:'待登记',pending:'待审核'})[r.status]||'待补件';
        return ['approvalPanel',[action,r.contract_no,r.request_no,'¥'+r.amount].join(' · '),'flow',r.flow];
      });
      state='我的付款待办 '+tasks.length+' 笔';
    } catch {
      if(n===generation) state='待办读取失败，请刷新重试。';
    } finally {
      if(n===generation){reload.disabled=false;render();}
    }
  };
  function sync(info,visible) {
    if(!visible || !info.company || !info.actor) return clear();
    const key=info.scope_context || [info.actor,info.member_version,info.role].join('/');
    if(identity===key) return;
    clear(); identity=key;
    const restricted=info.scope_restricted, canManage=info.permissions.includes('manage');
    el('deskRights').textContent=(roles[info.role]||'成员')+' · '+(restricted?'仅授权费用范围':'全企业范围，按岗位操作');
    section='我的待办';
    const available=items=>items.filter(x=>x && el(x[0]) && !el(x[0]).hidden);
    if(restricted){
      const expense=['financePanel','授权范围内的费用申请'];
      groups={[section]:[expense],'业务单据':[expense],'核算报表':[['scopePanel','费用汇总与来源']]};
    } else {
      const first=info.role==='admin' && !canManage ? ['teamPanel','查看团队信息'] : primary[info.role];
      groups[section]=available([first,['archive','最近审核报告']].filter((x,i)=>!i||first?.[0]!=='archive'));
      for(const [label,items] of Object.entries(sections)) {
        const permissions={statements:'read_statements',export:'export',runtime:'audit'};
        const links=available(items).filter(x=>!permissions[x[2]]||info.permissions.includes(permissions[x[2]]));
        if(links.length) groups[label]=links;
      }
    }
    reload.hidden=!!restricted || el('approvalPanel').hidden || !['approver','operator','cashier'].includes(info.role);
    state=reload.hidden?'常用入口':'刷新付款待办可按单据查看证据。';
    root.hidden=false;
    render();
  }
  document.addEventListener('sg:account-switch',e=>{if(e.detail.phase==='pending')clear();});
  window.DeskUI={sync,clear};
})();
