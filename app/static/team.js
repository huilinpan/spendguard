// 企业协作、岗位和历史核查。服务器授权，浏览器仅负责按岗位展示。
(() => {
  if (document.body.dataset.preview) return;
  const el = id => document.getElementById(id);
  const roles = {operator:'经办', approver:'审批', cashier:'出纳', auditor:'审计', admin:'管理员'};
  const labels = {solo:'独立账号', ...roles};
  const rights = {read:'查阅', submit:'提交', approve:'审批', register:'登记', audit:'审计', manage:'管理成员', export:'导出核查表'};
  const states = {paid:'已付', in_flight:'在途', reserved:'预占', committed:'承诺', released:'释放'};
  let info, epoch = 0, snapshot, busy = false;
  const tickets = new Map();
  const allow = key => !!info?.permissions?.includes(key);
  function node(tag, text) {
    const item = document.createElement(tag);
    if (text !== undefined) item.textContent = String(text);
    return item;
  }
  function roleOptions(select, current) {
    for (const [value, label] of Object.entries(roles)) {
      const option = node('option', label);
      option.value = value;
      option.selected = value === current;
      select.append(option);
    }
  }
  function table(target, columns, data) {
    const t = node('table'), head = node('thead'), row = node('tr'), body = node('tbody');
    for (const value of columns) row.append(node('th', value));
    head.append(row);
    for (const values of data) {
      const r = node('tr');
      for (const value of values) r.append(node('td', value ?? '—'));
      body.append(r);
    }
    t.append(head, body);
    target.replaceChildren(t);
  }
  function closeJoin() {
    el('joinForm').reset();
    el('joinForm').hidden = true;
  }
  function resetHistory() {
    snapshot = null;
    el('historyRows').replaceChildren();
    el('historyMessage').textContent = '';
  }
  function clear() {
    epoch++;
    tickets.clear();
    busy = false;
    info = null;
    closeJoin();
    el('teamInvite').reset();
    el('teamPanel').hidden = el('historyPanel').hidden = el('joinOpen').hidden = true;
    el('teamPanel').open = el('historyPanel').open = false;
    for (const id of ['teamMessage','teamCode','teamList','teamEvents','teamRights','teamRole']) el(id).replaceChildren();
    resetHistory();
    for (const input of identityFields()) {
      if (input.readOnly) {
        input.defaultValue = input.value = '';
        input.readOnly = false;
      }
    }
    const select = el('budgetMutate')?.elements?.action;
    if (select) {
      for (const opt of select.options) {
        opt.disabled = false;
        opt.defaultSelected = opt.value === 'reserve';
      }
    }
    delete document.body.dataset.team;
  }
  function identityFields() {
    // 外部审批人代号属于外部凭据，单独保留。
    const fields = document.querySelectorAll('input[name="reviewer"],input[name="operator"],input[name="author"]');
    return [...fields].filter(input => input.form?.id !== 'payeeDecision');
  }
  function sync(next, visible) {
    if (!visible || !next.company || info?.actor !== next.actor || info?.member_version !== next.member_version) clear();
    el('joinOpen').hidden = !!next.company || !next.accounts;
    if (!visible || !next.company) return;
    info = next;
    document.body.dataset.team = next.role;
    el('teamPanel').hidden = el('historyPanel').hidden = false;
    el('teamRole').textContent = ' · ' + labels[info.role];
    el('teamRights').textContent = '当前权限　' + info.permissions.map(k => rights[k]).join('、');
    el('teamLoad').hidden = el('teamLog').hidden = !allow('audit');
    el('teamManage').hidden = !allow('manage');
    el('teamLeave').hidden = info.role === 'solo';
    el('historyExport').hidden = !allow('export');
    if (!el('historyDay').value) el('historyDay').value = info.audit_day;
    if (info.role !== 'solo' && info.actor) {
      for (const input of identityFields()) {
        input.defaultValue = input.value = info.actor;
        input.readOnly = true;
      }
    }
    const select = el('budgetMutate')?.elements?.action;
    if (select) {
      for (const opt of select.options) {
        opt.disabled = !allow(opt.value === 'reserve' ? 'submit' : 'register');
        opt.defaultSelected = opt.value === (info.role === 'cashier' ? 'commit' : 'reserve');
      }
      if (select.selectedOptions[0]?.disabled && allow('register')) select.value = 'commit';
    }
  }
  async function run(key, fn, apply, editing = false) {
    if (!info || (editing && busy) || accountSwitchPending) return;
    if (editing) busy = true;
    const previous = epoch, ticket = Symbol();
    tickets.set(key, ticket);
    const current = () => epoch === previous && tickets.get(key) === ticket && !accountSwitchPending;
    const message = el(key === 'history' ? 'historyMessage' : 'teamMessage');
    message.textContent = '正在读取…';
    try {
      const data = await fn();
      if (!current()) return;
      message.textContent = '';
      apply(data);
    } catch (e) {
      if (!current()) return;
      message.textContent = e.message;
      if (e.status === 401 || e.status === 403) {
        clear();
        refreshWorkspace();
      }
    } finally {
      if (editing && previous === epoch) busy = false;
    }
  }
  function listMembers(data) {
    el('teamList').replaceChildren();
    for (const m of data.members) {
      const line = node('div');
      line.className = 'space-row';
      const me = m.actor === info.actor;
      line.append(node('span', m.login + (me ? '（本人）' : '') + ' · ' + labels[m.role] +
        (m.active ? '' : ' · 已停用') + ' · ' + m.actor.slice(0, 8) + ' · v' + m.version));
      if (!me && allow('manage')) {
        const select = node('select');
        select.setAttribute('aria-label', m.login + ' 的岗位');
        roleOptions(select, m.role);
        line.append(select);
        for (const action of (m.active ? ['调整岗位','停用'] : ['重新启用'])) {
          const btn = node('button', action);
          btn.onclick = () => {
            if (!confirm('确认对 ' + m.login + ' 执行「' + action + '」？')) return;
            const body = {actor:m.actor, role:action === '停用' ? m.role : select.value,
                          version:m.version, active:action !== '停用'};
            run('members', () => workspaceAPI('/api/team/change', body), loadMembers, true);
          };
          line.append(btn);
        }
      }
      el('teamList').append(line);
    }
  }
  function loadMembers() {
    return run('members', () => workspaceAPI('/api/team'), listMembers);
  }
  roleOptions(el('teamInviteRole'), 'operator');
  el('teamLoad').onclick = loadMembers;
  el('teamLog').onclick = () => run('audit', () => workspaceAPI('/api/team/audit'), data =>
    table(el('teamEvents'), ['时间','操作者','岗位','操作','对象摘要','对象版本','结果','原因','授权版本','请求关联号'],
      data.events.map(e => [new Date(e.created / 1000).toLocaleString('zh-CN'), e.actor.slice(0,8),
        labels[e.role] + ' v' + e.member_version, e.operation, e.object_ref.slice(0,12), e.object_version, e.status, e.reason || '—', e.scope_version, e.request_id])));
  el('teamInvite').onsubmit = e => {
    e.preventDefault();
    if (info?.role === 'solo' && !confirm('发出邀请后将切换为管理员，不能再以此账号提交、审批或登记。确认启用团队协作？')) return;
    const body = Object.fromEntries(new FormData(e.target));
    el('teamCode').textContent = '';
    run('invite', () => workspaceAPI('/api/team/invite', body), result => {
      if (info.role === 'solo') {
        const next = {...info, role:'admin', permissions:['read','manage','audit','export'], member_version:info.member_version+1};
        sync(next, true);
        el('teamPanel').open = true;
      }
      el('teamCode').textContent = body.login + ' 的一次性加入码（请私下转交）　' + result.invite;
      loadMembers();
    }, true);
  };
  el('teamLeave').onclick = () => {
    if (confirm('退出企业将停用你的成员资格并注销所有会话，确认退出？')) switchAccount('/api/team/leave', {});
  };
  el('joinOpen').onclick = () => {
    if (accountSwitchPending) return;
    el('loginForm').hidden = true;
    el('joinForm').hidden = false;
    el('accountError').textContent = '';
  };
  el('joinCancel').onclick = closeJoin;
  el('joinForm').onsubmit = e => {
    e.preventDefault();
    switchAccount('/api/team/join', Object.fromEntries(new FormData(e.target)));
  };
  function showHistory() {
    if (!snapshot) return;
    const data = snapshot;
    el('historyMessage').textContent = '截至 ' + data.as_of + '　账本 v' + data.ledger_version +
      '（' + (data.ledger_as_of || '未导入') + '） · 预算 v' + data.budget_version + '　已付 ¥' +
      data.paid + '　在途 ¥' + data.in_flight + '　待核 ' + data.review_rows + ' / ' + data.rows.length + ' 行';
    const rows = data.rows.filter(r => !el('historyOnly').checked || r.issues.length);
    if (!rows.length) {
      el('historyRows').replaceChildren(node('p', data.rows.length ? '当前筛选下没有待核行。' : '截止日内没有账本或预算占用。'));
      return;
    }
    table(el('historyRows'), ['合同 / 版本','申请号','预算','付款状态','金额','占用状态','占用','差额','待核事项','账本行','预算事件编号'],
      rows.map(r => [r.contract_no ? r.contract_no + ' / ' + (r.contract_version || '—') : '待核', r.request_no,
        r.budget_id || '—', states[r.status], r.amount, states[r.state], r.held, r.delta,
        r.issues.map(k => data.issue_labels[k]).join('、') || '一致', r.ledger_row, r.event_ids.join(' / ') || '—']));
  }
  el('historyOnly').onchange = showHistory;
  el('historyDay').onchange = () => { tickets.delete('history'); resetHistory(); };
  el('historyRead').onclick = () => {
    if (!el('historyDay').reportValidity()) return;
    resetHistory();
    run('history', () => workspaceAPI('/api/history/check?as_of=' + el('historyDay').value), data => {
      snapshot = data;
      showHistory();
    });
  };
  el('historyExport').onclick = () => {
    if (!allow('export') || !el('historyDay').reportValidity()) return;
    const day = el('historyDay').value;
    run('history', async () => {
      const resp = await fetch('/api/history/export?as_of=' + day);
      if (!resp.ok) throw Object.assign(Error('导出失败，请重新核对岗位权限。'), {status:resp.status});
      return resp.blob();
    }, blob => {
      const a = node('a');
      a.href = URL.createObjectURL(blob);
      a.download = 'history-' + day + '.csv';
      a.click();
      setTimeout(() => URL.revokeObjectURL(a.href), 1000);
      showHistory();
    });
  };
  document.addEventListener('sg:account-switch', e => {
    if (e.detail.phase === 'pending') {
      epoch++;
      busy = false;
      el('teamCode').textContent = '';
    }
    if (e.detail.phase === 'success') clear();
  });
  window.TeamUI = {sync, clear, closeJoin};
})();
