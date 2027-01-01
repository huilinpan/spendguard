// SG-29..32. Amounts remain strings across the entire UI boundary.
(() => {
  if (document.body.dataset.preview) return;
  const el = id => document.getElementById(id);
  const panel = el('financePanel'), rows = el('finRows'), message = el('finStatus');
  const mode = () => el('finMode').value, party = () => el('finParty').value.trim();
  const node = (tag, text) => {
    const n = document.createElement(tag);
    if (text !== undefined) n.textContent = text;
    return n;
  };
  const button = (text, fn) => {
    const b = node('button', text);
    b.type = 'button';
    b.onclick = fn;
    return b;
  };
  const help = {
    ap:'供应商留空可查全部。期初 + 净新增（已减当期红冲）− 净核销 = 期末。到期计划仅列未结清项目。',
    invoice:'仅离线检查，不提供官方验真或申报。使用合成原件编号。采购原票需合同、验收、到期日，核对通过即建立应付。红票填正数和原票号。',
    expense:'每张费用票合并为一行，只能用于一份有效申请。差旅填写往返日期和目的地。按审批制度逐级审核，登记形成应付并预占预算，不发起付款。',
    risk:'请填写供应商全称。每条待处理线索计 10 分，上限 100。缺少同物料历史价格时不评分。仅供调查，不自动拒付。'
  };
  const fields = {
    invoice:[['purpose','用途',[['purchase','采购'],['expense','报销']]],['invoice_no','票号'],
      ['supplier','开票方'],['issued_on','开票日','date'],['original_ref','原件编号'],
      ['report_id','五单报告 ID（选填）'],['net','不含税金额','money'],['tax','税额','money'],['total','价税合计','money'],
      ['credit_for','红冲原票号'],['contract_no','合同号'],['acceptance_ref','验收编号'],
      ['due_on','到期日','date'],['sku','物料编码'],['unit_price','单价','money']],
    expense:[['kind','申请类型',[['expense','一般报销'],['travel','差旅报销']]],['claim_no','申请号'],
      ['department','部门'],['project','项目（选填）'],['purpose','事由'],['destination','目的地'],
      ['depart_on','出发日','date'],['return_on','返回日','date']],
    line:[['invoice_no','费用票号'],['category','费用类别'],['amount','报销金额','money'],['spent_on','发生日','date']],
    risk:[['contract_no','争议合同号'],['reference','争议凭据号'],['reason','争议说明']]
  };
  let info, seq = 0, busy = false, formFields = {}, lines = [];
  const current = n => n === seq && info && !panel.hidden && !accountSwitchPending;
  function controls(container, type) {
    const group = {};
    for (const [key, title, spec] of fields[type]) {
      const label = node('label',title), input = node(Array.isArray(spec)?'select':'input');
      if (Array.isArray(spec)) {
        for (const [value,text] of spec) {
          const opt = node('option',text);
          opt.value = value;
          input.append(opt);
        }
        input.value = spec[0][0];
      } else if (spec === 'date') input.type = 'date';
      else if (spec === 'money') input.inputMode = 'decimal';
      input.name = key;
      label.append(input);
      container.append(label);
      group[key] = input;
    }
    return group;
  }
  function addLine() {
    if (lines.length >= 50) return;
    const row = node('div');
    row.className = 'space-row';
    const group = controls(row,'line');
    lines.push(group);
    row.append(button('移除',() => {
      if (lines.length === 1) return;
      lines = lines.filter(g=>g!==group);
      row.remove();
    }));
    el('finLines').append(row);
  }
  function resetForm() {
    formFields = {};
    lines = [];
    el('finFields').replaceChildren();
    el('finLines').replaceChildren();
    const key = mode();
    el('finForm').hidden = info?.role !== 'operator' || key === 'ap';
    if (el('finForm').hidden) return;
    formFields = controls(el('finFields'),key);
    el('finAdd').hidden = key !== 'expense';
    if (key === 'expense') addLine();
    el('finSave').textContent = {expense:'提交报销',invoice:'核对并登记发票',risk:'登记合同争议'}[key];
  }
  function clear() {
    seq++;
    info = null;
    busy = panel.open = el('finMode').disabled = false;
    panel.hidden = true;
    rows.replaceChildren();
    message.textContent = '';
    el('finMode').value = 'ap';
    for (const id of ['finParty','finStart','finEnd']) el(id).value = '';
    resetForm();
  }
  function switchView() {
    seq++;
    rows.replaceChildren();
    message.textContent = '';
    el('finPartyLabel').hidden = !['ap','risk'].includes(mode());
    el('finStartLabel').hidden = el('finEndLabel').hidden = mode() !== 'ap';
    el('finHelp').textContent = help[mode()];
    resetForm();
    if (panel.open) return load();
  }
  function sync(account, visible) {
    if (!visible || !account.company || !account.actor || account.role === 'solo') return clear();
    if (info?.actor === account.actor && info?.member_version === account.member_version &&
        info.role === account.role && info.company === account.company && info.scope_context === account.scope_context) return;
    clear();
    info = account;
    if (account.scope_restricted) el('finMode').value = 'expense';
    el('finMode').disabled = !!account.scope_restricted;
    panel.hidden = false;
    el('finEnd').value = account.audit_day;
    el('finStart').value = account.audit_day.slice(0,7)+'-01';
    switchView();
  }
  function table(title, headings, data) {
    rows.append(node('h4',title+' · '+data.length));
    if (!data.length) return;
    const box = node('div'), t = node('table'), header = node('tr');
    box.className = 'team-scroll';
    box.tabIndex = 0;
    for (const key of headings) header.append(node('th',key));
    t.append(header);
    for (const line of data) {
      const tr = node('tr');
      for (const value of line) tr.append(node('td',value ?? '—'));
      t.append(tr);
    }
    box.append(t);
    rows.append(box);
  }
  function renderAP(data) {
    table('对账单',['交易对方','期初','净新增','其中红冲','净核销','期末'],
      data.statements.map(r=>[r.supplier,r.opening,r.additions,r.credits,r.net_allocated,r.closing]));
    table('到期计划',['到期日','交易对方','来源','待付','逾期天数'],
      data.due.map(r=>[r.due_on,r.supplier,r.source_ref,r.amount,r.overdue_days]));
    const status = {open:'未结',partial:'部分结算',settled:'结清'};
    table('来源与核销凭据',['项目','来源','合同','验收','原件','原额','状态','日期与凭据'],
      data.items.map(r=>[r.item_id,r.source_ref,r.contract_no,r.acceptance_ref,r.original_ref,r.original_amount,
        status[r.state],r.events.map(e=>[e.date,{credit:'红冲',allocate:'核销',reverse:'冲销'}[e.kind],
          e.reference,e.amount,e.bank_txn_id].join(' ')).join(' / ') || '—']));
  }
  function renderInvoices(data) {
    table('票面与生命周期台账',
      ['发票号','用途','开票方','开票日','原件','原额','已红冲','票面净额','已核销/占用','反向核销','银行退款','剩余额度','红冲原票','关联应付/报销','核对结果'],
      data.items.map(r=>{
        const f = r.face, lc = r.lifecycle || {};
        const used = f.purpose==='expense' ? (lc.expense_used_amount ?? lc.allocated_amount ?? '0.00') : (lc.allocated_amount ?? '0.00');
        const claims = (lc.expense_claims || []).map(c=>c.claim_no+'('+c.status+')').join('、');
        const ref = [r.item_id, claims].filter(Boolean).join(' / ') || null;
        return [f.invoice_no,f.purpose==='expense'?'报销':'采购',f.supplier,f.issued_on,f.original_ref,
          f.total,lc.credited_amount ?? '0.00',lc.net_amount ?? r.remaining,used,
          lc.reversed_allocation_amount ?? '0.00',lc.bank_refund_amount ?? '0.00',
          lc.remaining_balance ?? r.remaining,f.credit_for,ref,r.issues.join('、') || '票面一致'];
      }));
    for (const {face, origin, lifecycle} of data.items) {
      if (origin) {
        const detail = node('details');
        detail.append(node('summary','查归档原票 · '+face.invoice_no+' · '+face.report_id),
          node('p',[origin.invoice_no,origin.supplier,origin.issued_on,'¥'+origin.total,origin.contract_no,
            origin.acceptance_ref,'原票 v'+origin.revision,'SHA-256 '+origin.sha256].join(' · ')));
        rows.append(detail);
      }
      if (lifecycle?.anomalies?.length && !face.credit_for) {
        const anom = node('details');
        anom.append(node('summary','异常处置历史 · '+face.invoice_no+' · '+lifecycle.anomalies.length+' 条'),
          ...lifecycle.anomalies.map(a=>node('p',['v'+a.version,a.original_ref,(a.issues||[]).join('、')].filter(Boolean).join(' · '))));
        rows.append(anom);
      }
    }
  }
  function renderExpenses(data) {
    const states = {pending:'待审',approved:'待出纳登记',registered:'已登记应付',withdrawn:'已撤回',rejected:'已驳回'};
    if (!data.claims.length) rows.append(node('p','暂无申请'));
    for (const e of data.claims) {
      const c = e.claim;
      rows.append(node('h4',[e.claim_no,'¥'+e.amount,states[e.status],e.step+'/'+e.reviewers.length].join(' · ')),
        node('p',[c.department,c.project,c.purpose,c.destination,c.depart_on,c.return_on].filter(Boolean).join(' · ')),
        node('p','预算 '+e.review.items.map(b=>b.budget_id).join('、')+' · 审批规则 v'+e.policy_version));
      table('费用明细',['发生日','类别','票号','金额'],c.lines.map(l=>[l.spent_on,l.category,l.invoice_no,l.amount]));
      for (const a of e.events) rows.append(node('p',[a.created,a.actor,states[a.status],a.note].join(' ')));
      const action = (name,label) => rows.append(button(label,()=>{
        const note = prompt(label+'说明（驳回时必填）','');
        if (note === null) return;
        return write('/api/expenses/'+(['approve','reject'].includes(name)?'decision':name),
          {claim_no:e.claim_no,version:e.version,action:name,note});
      }));
      if (info.role === 'operator' && info.actor === e.submitter && ['pending','approved'].includes(e.status)) action('withdraw','撤回');
      if (info.role === 'approver' && e.status === 'pending' && info.actor === e.reviewers[e.step]) {
        action('approve','批准');
        action('reject','驳回');
      }
      if (info.role === 'cashier' && e.status === 'approved') action('register','登记报销应付');
    }
  }
  function renderRisk(data) {
    const labels = {assign:'指派',close:'结案',reopen:'重开',dispute:'登记争议'};
    rows.append(node('h4',data.supplier+' · 待处理 '+data.outstanding+' · 价格依据 '+data.price_basis+
      ' · 调查分值 '+(data.score ?? '暂不评分')));
    for (const c of data.cases) {
      rows.append(node('h4',c.explanation),node('p','凭据 '+c.evidence.join('、')),
        node('p',(c.status==='closed'?'已结案':'待处理')+' · 责任人 '+(c.responsible || '待指派')));
      for (const e of c.events) rows.append(node('p',[e.created,e.actor,labels[e.action],e.note].join(' ')));
      if (info.role !== 'approver' || !data.operators.length) continue;
      const group = node('div'), pick = node('select');
      group.className = 'space-row';
      for (const id of data.operators) {
        const option = node('option','经办 '+id);
        option.value = id;
        pick.append(option);
      }
      pick.value = data.operators.includes(c.responsible)?c.responsible:data.operators[0];
      group.append(pick);
      const choices = c.status==='closed'?['reopen']:c.responsible?['assign','close']:['assign'];
      for (const action of choices) group.append(button(labels[action],()=>{
        const note = prompt('请填写处置依据和结果');
        if (!note?.trim()) return;
        return write('/api/supplier-risk/follow',{supplier:data.supplier,case_id:c.case_id,
          version:c.version,responsible:pick.value,action,note});
      }));
      rows.append(group);
    }
  }
  function fail(err) {
    if (err.status===401 || err.status===403) {
      clear();
      refreshWorkspace();
    } else message.textContent = err.message;
  }
  async function load(done='') {
    if (!info || busy || accountSwitchPending) return;
    const n = ++seq, key = mode(), supplier = encodeURIComponent(party());
    rows.replaceChildren();
    if (key==='risk' && !supplier) { message.textContent='请填写供应商全称'; return; }
    const paths = {invoice:'/api/invoices',expense:'/api/expenses',risk:'/api/supplier-risk?supplier='+supplier,
      ap:'/api/payables?start='+el('finStart').value+'&as_of='+el('finEnd').value+'&supplier='+supplier};
    message.textContent = '正在查询…';
    try {
      const data = await workspaceAPI(paths[key]);
      if (!current(n)) return;
      ({ap:renderAP,invoice:renderInvoices,expense:renderExpenses,risk:renderRisk})[key](data);
      message.textContent = done;
    } catch (e) { if (current(n)) fail(e); }
  }
  async function write(url, body) {
    if (!info || busy || accountSwitchPending) return;
    busy = el('finMode').disabled = true;
    const n = ++seq;
    try {
      const result = await workspaceAPI(url,body);
      if (!current(n)) return;
      const issues = result.issues?.join('、');
      if (!issues) resetForm();
      busy = false;
      return load(issues || (result.duplicate?'已存在，未重复登记':'已保存'));
    } catch (err) {
      if (current(n)) fail(err);
    } finally {
      if (n === seq) busy = false;
      if (!busy) el('finMode').disabled = !!info?.scope_restricted;
    }
  }
  const values = group => Object.fromEntries(Object.entries(group).map(([k,f])=>[k,f.value.trim()]).filter(([,v])=>v));
  el('finForm').onsubmit = event => {
    event.preventDefault();
    if (info?.role !== 'operator') return;
    const body = values(formFields);
    if (mode()==='invoice') return write('/api/invoices/record',body);
    if (mode()==='risk') return write('/api/supplier-risk/disputes',{...body,supplier:party()});
    if (mode()==='expense') return write('/api/expenses/submit',{...body,lines:lines.map(values)});
  };
  el('finAdd').onclick = addLine;
  el('finMode').onchange = switchView;
  el('finRefresh').onclick = () => load();
  panel.ontoggle = () => { if (panel.open) return load(); };
  document.addEventListener('sg:account-switch',e=>{
    if (e.detail.phase==='pending' || e.detail.phase==='success') clear();
  });
  window.FinanceUI = {sync,clear,showInvoices(){
    if(!info || info.scope_restricted || busy) return;
    el('finMode').value='invoice';
    return switchView();
  }};
})();
