// 服务端决定审批顺序与可登记状态。页面只提交报告 ID、预期版本和意见。
(() => {
  if (document.body.dataset.preview) return;
  const el = id => document.getElementById(id);
  const panel = el('approvalPanel'), message = el('approvalMessage');
  const states = {pending:'审批中', approved:'待出纳登记', registered:'已登记在途',
                  rejected:'已驳回', returned:'退回补件', withdrawn:'已撤回'};
  const actions = {approve:'批准', return:'退回补件', reject:'驳回', withdraw:'撤回',
                   register:'登记在途', submit:'提交审批'};
  let selectedFlow;
  let info, data, seq = 0, busy = false;
  const create = (tag, text) => {
    const n = document.createElement(tag);
    if (text !== undefined) n.textContent = text;
    return n;
  };
  function option(select, value, label) {
    const n = create('option', label);
    n.value = value;
    select.append(n);
  }
  function clear() {
    seq++;
    info = data = selectedFlow = null;
    busy = false;
    panel.hidden = true;
    panel.open = false;
    el('approvalSubmit').hidden = el('approvalPolicy').hidden = true;
    for (const id of ['approvalReviewers','approvalRows','approvalReports','approvalRule','approvalCount','approvalMessage']) {
      el(id).replaceChildren();
    }
    el('approvalNote').value = el('approvalThreshold').value = '';
    el('approvalMine').checked = true;
  }
  function sync(account, visible) {
    if (!account.company || !visible || !account.actor || account.role === 'solo') return clear();
    if (account.actor !== info?.actor || account.member_version !== info?.member_version) clear();
    info = account;
    panel.hidden = false;
    if (panel.open) load();
  }
  function current(n) {
    return seq === n && info && !panel.hidden && !accountSwitchPending;
  }
  function fail(e) {
    if (e.status === 401 || e.status === 403) {
      clear();
      refreshWorkspace();
    } else message.textContent = e.message;
  }
  async function load(success = '') {
    if (!info || busy || accountSwitchPending) return;
    const n = ++seq;
    message.textContent = '正在核对最新审批状态…';
    try {
      const queue = await workspaceAPI('/api/approvals');
      if (!current(n)) return;
      const team = info.role === 'admin' ? await workspaceAPI('/api/team') : null;
      if (!current(n)) return;
      data = queue;
      const cfg = data.policy;
      el('approvalCount').textContent = ' · ' + data.tasks.length + ' 项待办';
      el('approvalRule').textContent = cfg ? '规则 v' + cfg.version + ' · 金额达到 ¥' + cfg.threshold +
        ' 走 ' + cfg.reviewers.length + ' 级审批' + (cfg.elevate_risk ? '，风险提示同样升级。' : '。') +
        '审批不付款，出纳登记时复查所有版本。' : '管理员尚未开启付款审批。';
      el('approvalPolicy').hidden = !team;
      if (team) {
        const root = el('approvalReviewers');
        root.replaceChildren();
        el('approvalThreshold').value = cfg?.threshold || '';
        el('approvalElevate').checked = cfg?.elevate_risk ?? true;
        for (let i = 0; i < 5; i++) {
          const label = create('label', '第 ' + (i+1) + ' 级'), select = create('select');
          option(select, '', i ? '不启用' : '选择审批人');
          for (const m of team.members.filter(m => m.active && m.role === 'approver')) {
            option(select, m.actor, m.login);
          }
          select.required = i === 0;
          select.value = cfg?.reviewers[i] || '';
          label.append(select);
          root.append(label);
        }
      }
      el('approvalSubmit').hidden = info.role !== 'operator' || !cfg;
      const reports = el('approvalReports');
      reports.replaceChildren();
      option(reports, '', data.choices.length ? '选择待提交报告' : '暂无符合条件的报告');
      for (const item of data.choices) option(reports, item.report_id,
        item.contract_no + ' / ' + item.request_no + ' · ¥' + item.amount + ' · ' + item.report_id.slice(0,8));
      render();
      message.textContent = success;
    } catch(e) { if (current(n)) fail(e); }
  }
  async function write(url, payload, success) {
    if (!info || busy || accountSwitchPending) return;
    busy = true;
    const n = ++seq;
    message.textContent = '提交中…';
    try {
      await workspaceAPI(url, payload);
      if (!current(n)) return;
      el('approvalNote').value = '';
      busy = false;
      if (url.startsWith('/api/ledger/')) {
        if (el('book').open) await readBook();
        if (!current(n)) return;
      }
      await load(success);
    } catch(e) {
      if (current(n)) fail(e);
    } finally { if (n === seq) busy = false; }
  }
  function act(item, action) {
    const note = ['return','reject'].includes(action) ? prompt('请填写原因，不要填写账户或口令。') : '';
    if (note === null || (['return','reject'].includes(action) && !note.trim())) return;
    if (!confirm(actions[action] + ' · ' + item.contract_no + ' / ' + item.request_no +
      ' · ¥' + item.amount + '？' + (action === 'register' ? '同步预占预算，不发起转账。' : ''))) return;
    if (action === 'register') {
      return write('/api/ledger/reserve/' + item.report_id, {}, '已登记在途并核对预算，请刷新账本。');
    }
    const body = {report_id:item.report_id, version:item.version, note};
    if (action !== 'withdraw') body.action = action;
    return write('/api/approvals/' + (action === 'withdraw' ? action : 'decision'), body, '已记录' + actions[action]);
  }
  async function inspect(key) {
    const n = seq;
    try {
      const report = await workspaceAPI('/api/reports/' + key);
      if (!current(n)) return;
      el('savedTitle').textContent = '审批依据 · ' + key.slice(0,12);
      el('investigateSaved').hidden = true;
      renderResult(report, el('savedBody'));
      el('saved').showModal();
    } catch(e) { if (current(n)) fail(e); }
  }
  function render() {
    const rows = el('approvalRows');
    rows.replaceChildren();
    if (!data) return;
    const items = data.requests.filter(r => selectedFlow ? r.flow === selectedFlow :
      !el('approvalMine').checked || data.tasks.includes(r.flow));
    if (selectedFlow) {
      const reset = create('button', '取消单据定位');
      reset.onclick = () => { selectedFlow = null; render(); };
      rows.append(reset);
    }
    if (!items.length) rows.append(create('p', '当前筛选下没有申请。取消勾选可查看全部审批记录。'));
    for (const item of items) {
      const block = create('section');
      block.className = 'approval-record';
      const bar = create('div');
      bar.className = 'space-row';
      const title = item.contract_no + ' / ' + item.request_no + '　¥' + item.amount;
      const status = item.stale_reason ? '待重审' : states[item.status];
      block.append(create('strong', title), create('p', status + ' · 已批 ' + item.step + '/' +
        item.reviewers.length + ' · 规则 v' + item.policy_version + ' · 申请 v' + item.version +
        (item.risk ? ' · 存在风险提示' : '')));
      if (item.stale_reason) block.append(create('p', item.stale_reason));
      const pe = item.prepayment_evidence;
      if (pe) {
        const review = create('details');
        const p = pe.payee, s = pe.split_exposure, c = pe.contract_changes;
        review.open = !!item.stale_reason || !!selectedFlow;
        review.append(create('summary','付款前复查 · 送审快照 '+pe.captured_on),
          create('p',p.supplier+' · 账户 v'+p.version+' · '+(p.masked || '无生效备案')+
            (p.previous_masked ? ' · 上一账户 '+p.previous_masked : '')+
            (p.account_changed ? ' · 已换号' : '')+(p.pending_change ? ' · 换号待核实' : '')),
          create('p',s.window_days+' 天内已付 ¥'+s.paid_in_window+' · 在途 ¥'+s.in_flight_in_window+
            ' · 本次 ¥'+s.current_amount+' · 线下小额合计 ¥'+s.window_total+' · 审批线 ¥'+s.approval_line+
            (s.approaching_line ? ' · 累计达到审批线' : '')),
          create('p','合同 v'+c.contract_version+' · 待确认版本 '+(c.pending_versions.join('、') || '无')+
            ' · 变更 '+c.diff_count+' 项 · 风险线索 '+pe.risk_clues.open_count+' 项（仅供复核）'));
        for (const d of c.diffs) review.append(create('p',d.node_id+' → '+d.to_version+' · '+d.field_changes.join('、')));
        for (const r of pe.related_requests) review.append(create('p','关联申请 '+r.contract_no+' / '+r.request_no+' · ¥'+r.amount+' · '+(states[r.status]||r.status)));
        for (const clue of pe.risk_clues.cases) review.append(create('p',clue.explanation));
        for (const change of item.prepayment_changes || []) review.append(create('p','登记前变化 · '+change));
        block.append(review);
      }
      const history = create('details');
      history.append(create('summary','操作历史与证据版本'));
      for (const e of item.events) {
        const detail = create('p', new Date(e.created).toLocaleString('zh-CN') + ' · ' + actions[e.action] +
          ' · ' + e.actor.slice(0,8) + ' · 账本 v' + e.ledger_version + ' · 账户 v' + e.payee_version +
          ' · 合同 v' + e.contract_version + ' · 预算 v' + e.budget_version + '　' + e.note);
        if (e.action === 'submit') {
          const view = create('button', '查看该版报告');
          view.onclick = () => inspect(e.report_id);
          detail.append(view);
        }
        history.append(detail);
      }
      if (selectedFlow) history.open = true;
      const allowed = [];
      if (item.status === 'pending' && info.actor === item.submitter) allowed.push('withdraw');
      if (data.tasks.includes(item.flow) && !item.stale_reason) {
        if (info.role === 'approver' && item.status === 'pending') allowed.push('approve','return','reject');
        if (info.role === 'cashier' && item.status === 'approved') allowed.push('register');
      }
      const report = create('button', '核对报告');
      report.onclick = () => inspect(item.report_id);
      bar.append(report);
      for (const key of allowed) {
        const button = create('button', actions[key]);
        button.onclick = () => act(item, key);
        bar.append(button);
      }
      block.append(history, bar);
      rows.append(block);
    }
  }
  el('approvalPolicy').onsubmit = event => {
    event.preventDefault();
    if (!data || info?.role !== 'admin') return;
    const values = [...el('approvalReviewers').querySelectorAll('select')].map(s => s.value);
    const reviewers = values.filter(Boolean);
    if (!reviewers.length || reviewers.some((v,i) => v !== values[i]) || new Set(reviewers).size !== reviewers.length) {
      message.textContent = '请按顺序选择不同的审批人，不能跳级。';
      return;
    }
    if (!confirm('确认启用此审批规则？旧流程未登记的申请需要重审。')) return;
    return write('/api/approvals/policy',{version:data.policy?.version || 0,reviewers,
      threshold:el('approvalThreshold').value.trim(),elevate_risk:el('approvalElevate').checked},'已更新审批规则。');
  };
  el('approvalSubmit').onsubmit = event => {
    event.preventDefault();
    const item = data?.choices.find(c=>c.report_id === el('approvalReports').value);
    if (!item || info?.role !== 'operator') return;
    return write('/api/approvals/submit',{report_id:item.report_id,version:item.version,
      note:el('approvalNote').value.trim()},'已提交审批。');
  };
  el('approvalRefresh').onclick = () => load();
  el('approvalMine').onchange = () => { selectedFlow = null; render(); };
  panel.ontoggle = () => { if (panel.open && info) load(); };
  document.addEventListener('sg:account-switch', e => {
    if (e.detail.phase === 'pending') { seq++; busy = false; }
    if (e.detail.phase === 'success') clear();
  });
  window.ApprovalUI = {sync,clear,locate(flow) {
    selectedFlow = flow;
    if (panel.open) return load();
  }};
})();
