(() => {
  if (document.body.dataset.preview) return;
  const el = id => document.getElementById(id);
  const panel = el('scopePanel'), editor = el('scopeEditor'), message = el('scopeMessage');
  const apply = el('scopeApply'), preview = el('scopePreview');
  const list = value => value.split(/[,，]/).map(v=>v.trim()).filter(Boolean);
  const lines = id => el(id).value.split(/\r?\n/).filter(v=>v.trim()).map(list);
  const text = (tag,value) => {
    const node = document.createElement(tag);
    node.textContent = value;
    return node;
  };
  let account, version, saved, rows = [], epoch = 0, answerEpoch = 0;
  function invalidate() {
    saved = null;
    apply.disabled = true;
    message.textContent = '';
  }
  function clear() {
    epoch++; answerEpoch++;
    invalidate();
    account = null;
    rows = [];
    panel.open = false;
    panel.hidden = editor.hidden = el('expenseTools').hidden = true;
    el('scopeLoad').disabled = preview.disabled = false;
    for (const id of ['scopeState','scopeNote','scopeMembers','expenseAnswer']) el(id).replaceChildren();
    for (const id of ['scopeDepts','scopeProjects','scopeInvoices','expenseQuery']) el(id).value = '';
  }
  function sync(info,visible) {
    if (!visible || !info.company || !info.actor || info.role === 'solo') return clear();
    if (account && account.scope_context === info.scope_context && account.actor === info.actor) return;
    clear();
    account = info;
    panel.hidden = false;
    el('scopeAdmin').hidden = info.role !== 'admin' || info.scope_restricted || !info.permissions.includes('manage');
    el('scopeState').textContent = info.scope_version ? ' · v'+info.scope_version : ' · 未启用';
    el('scopeNote').textContent = info.scope_restricted ?
      '当前仅显示授权范围内的费用申请。整企报表和原始单据不可用。' :
      info.scope_version ? '当前成员具有全企业数据范围，操作仍受岗位限制。' : '当前沿用原有企业岗位权限。';
    el('expenseTools').hidden = false;
    el('expenseExport').hidden = !info.permissions.includes('export');
  }
  function memberRow(member,grant,root) {
    const tr = document.createElement('tr');
    tr.append(text('td',member.login),text('td',member.role+' v'+member.version));
    function field(name,value,type='text') {
      const cell=document.createElement('td'), input=document.createElement('input');
      input.type=type;
      input.setAttribute('aria-label',member.login+' '+name);
      if(type==='checkbox') input.checked=!!value;
      else input.value=value || '';
      cell.append(input);tr.append(cell);
      return input;
    }
    const self=member.actor===account.actor;
    const all=field('全企业',self||grant.enterprise,'checkbox');
    all.disabled=self;
    const dept=field('部门',grant.departments?.join(','));
    const projects=field('项目',grant.projects?.join(','));
    const start=field('生效日',grant.starts,'date'), end=field('截止日',grant.ends,'date');
    function update() {
      dept.disabled=projects.disabled=all.checked;
      start.disabled=end.disabled=self;
    }
    all.onchange=update;
    update();
    root.append(tr);
    return () => ({actor:member.actor,member_version:member.version,enterprise:all.checked,
      departments:all.checked?[]:list(dept.value),projects:all.checked?[]:list(projects.value),
      starts:start.value||null,ends:end.value||null});
  }
  function proposal() {
    const projects=lines('scopeProjects').map(([code,...departments])=>({code,departments}));
    const invoices=lines('scopeInvoices').map(([invoice_no,department,project,...rest])=>{
      if(rest.length || !department) throw Error('请核对票号、部门和项目列');
      return {invoice_no,department,project:project||null};
    });
    return {version,departments:list(el('scopeDepts').value),projects,invoices,grants:rows.map(read=>read())};
  }
  editor.oninput = () => { ++epoch; invalidate(); preview.disabled=false; };
  el('scopeLoad').onclick = async () => {
    if (!account || el('scopeAdmin').hidden || accountSwitchPending) return;
    const n=++epoch;
    invalidate();
    editor.hidden=true;
    try {
      const [scope,team]=await Promise.all([workspaceAPI('/api/team/scope'),workspaceAPI('/api/team')]);
      if(n!==epoch) return;
      version=scope.version;
      const policy=scope.policy || {departments:[],projects:[],grants:[],invoices:[]};
      el('scopeDepts').value=policy.departments.join(',');
      el('scopeProjects').value=policy.projects.map(p=>[p.code,...p.departments].join(',')).join('\n');
      el('scopeInvoices').value=policy.invoices.map(i=>[i.invoice_no,i.department,i.project].filter(Boolean).join(',')).join('\n');
      const table=document.createElement('table'),head=document.createElement('tr');
      for(const col of ['成员','岗位','全企业','部门','项目','生效日','截止日']) head.append(text('th',col));
      table.append(head);
      rows=team.members.filter(m=>m.active).map(m=>memberRow(m,policy.grants.find(
        g=>g.actor===m.actor && g.member_version===m.version)||{},table));
      el('scopeMembers').replaceChildren(table);
      editor.hidden=false;
      preview.disabled=false;
    } catch(e) { if(n===epoch) message.textContent=e.message; }
  };
  preview.onclick = async () => {
    if (editor.hidden || !account || accountSwitchPending) return;
    const n=++epoch;
    invalidate();
    preview.disabled=true;
    try {
      const body=proposal();
      const impact=await workspaceAPI('/api/team/scope/preview',body);
      if(n!==epoch) return;
      saved={proposal:body,preview:impact.preview};
      message.textContent='拟启用 v'+(version+1)+' · 有效成员 '+impact.members+' · 全企业 '+impact.enterprise+
        ' · 暂无可见范围 '+impact.unmapped+' · 未归属申请 '+impact.unassigned+'。请核对后确认。';
      apply.disabled=false;
    } catch(e) { if(n===epoch) message.textContent=e.message; }
    finally { if(n===epoch) preview.disabled=false; }
  };
  apply.onclick = async () => {
    if (!saved || apply.disabled || accountSwitchPending || editor.hidden) return;
    if (JSON.stringify(proposal())!==JSON.stringify(saved.proposal)) return invalidate();
    if (!confirm('启用后按授权范围限制业务访问。未映射成员将失去整企数据访问权。确认启用？')) return;
    const n=++epoch, body=saved;
    invalidate();
    try {
      await workspaceAPI('/api/team/scope/activate',body);
      if(n===epoch) await refreshWorkspace();
    } catch(e) { if(n===epoch) message.textContent=e.message; }
  };
  const query=()=>'?query='+encodeURIComponent(el('expenseQuery').value.trim());
  el('expenseQuery').oninput=()=>{answerEpoch++;el('expenseAnswer').textContent='';};
  el('expenseAsk').onclick=async()=>{
    if(!account || accountSwitchPending) return;
    const n=++answerEpoch;
    try {
      const result=await workspaceAPI('/api/expenses/assistant'+query(),{});
      if(n===answerEpoch) el('expenseAnswer').textContent=[result.answer,result.formula,
        ...result.references.map(r=>r.claim_no+' v'+r.version+' ¥'+r.amount)].join(' · ');
    } catch(e) { if(n===answerEpoch) el('expenseAnswer').textContent=e.message; }
  };
  el('expenseExport').onclick=()=>{
    if(account && account.permissions.includes('export') && !accountSwitchPending)
      location.assign('/api/expenses/export'+query()+'&context='+encodeURIComponent(account.scope_context));
  };
  document.addEventListener('sg:account-switch',e=>{if(e.detail.phase==='pending')clear();});
  window.ScopeUI={sync,clear};
})();
