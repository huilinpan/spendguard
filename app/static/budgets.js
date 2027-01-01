// 企业预算准入、预占、转承诺与释放管理（SG-06）。预算额度与合同额度独立核算，不能相互替代。
(() => {
  if (localPreview) return;
  const panel = $('budgetBook'), auditBox = $('budgetAudit');
  const readBtn = $('budgetRead'), status = $('budgetStatus'), listBox = $('budgetList');
  const allocForm = $('budgetAllocate'), mutateForm = $('budgetMutate'), targetSelect = $('budgetTargetId');
  const deptInput = $('auditBudgetDept'), projInput = $('auditBudgetProject');
  let snapshot = null, seq = 0;

  function textEl(tag, text, cls) {
    const el = document.createElement(tag);
    el.textContent = text;
    if (cls) el.className = cls;
    return el;
  }

  function clearSelection() {
    seq++;
    snapshot = null;
    listBox.replaceChildren();
    targetSelect.replaceChildren();
    allocForm.reset();
    mutateForm.reset();
    allocForm.hidden = mutateForm.hidden = true;
    status.textContent = '';
    readBtn.disabled = false;
  }

  function enable(on, reset = false) {
    if (!on || reset) {
      clearSelection();
      deptInput.value = '';
      projInput.value = '';
      panel.open = auditBox.open = false;
    }
    panel.hidden = auditBox.hidden = !on;
  }

  function show(data) {
    snapshot = data;
    const rows = data.budgets || [];
    status.textContent = '审核日 ' + data.as_of + ' · 预算台账 v' + data.version +
      ' · 共 ' + rows.length + ' 条预算 · ' + (data.independent_note || '预算与合同额度独立核算');
    status.dataset.error = 'false';

    listBox.replaceChildren();
    targetSelect.replaceChildren();
    if (!rows.length) {
      listBox.append(textEl('p', '尚未配置企业、部门或项目预算。', 'note'));
    } else {
      const ul = document.createElement('ul');
      for (const b of rows) {
        const active = b.active_on_day ? '期内有效' : '非当前期间';
        const line = b.label + '（' + b.period_start + ' 至 ' + b.period_end + '，' + active + '）· 总额 ¥' +
          b.limit_amount + ' · 预占 ¥' + b.reserved_amount + ' · 已承诺 ¥' + b.committed_amount +
          ' · 可用 ¥' + b.available_amount;
        ul.append(textEl('li', line));
        const opt = document.createElement('option');
        opt.value = b.budget_id;
        opt.textContent = b.budget_id + '（可用 ¥' + b.available_amount + '）';
        targetSelect.append(opt);
      }
      listBox.append(ul);
    }
    allocForm.hidden = false;
    mutateForm.hidden = rows.length === 0;
  }

  async function request(path, body) {
    if (panel.hidden || accountSwitchPending || readBtn.disabled) return;
    const id = ++seq, epoch = identityEpoch, day = $('asOf').value;
    if (!day) {
      status.textContent = '请先选择审核日期。';
      return;
    }
    const current = () => id === seq && identityEpoch === epoch && !accountSwitchPending && !panel.hidden;
    readBtn.disabled = true;
    allocForm.hidden = mutateForm.hidden = true;
    status.textContent = '正在核对预算台账…';
    try {
      const qs = new URLSearchParams({as_of: day});
      if (body) {
        if (!snapshot) throw Error('请先查询最新预算台账。');
        invalidate();
        const data = await workspaceAPI(path + '?' + qs, {...body, version: snapshot.version});
        if (!current()) return;
        allocForm.reset();
        mutateForm.reset();
        show(data);
        return;
      }
      const data = await workspaceAPI('/api/budgets?' + qs);
      if (current()) show(data);
    } catch (err) {
      if (!current()) return;
      clearSelection();
      status.dataset.error = 'true';
      status.textContent = err.message + ' 请重新查询最新预算台账。';
    } finally {
      if (current()) readBtn.disabled = false;
    }
  }

  $('asOf').addEventListener('input', clearSelection);
  auditBox.addEventListener('input', () => invalidate());
  document.addEventListener('sg:account-switch', event => {
    if (event.detail.phase === 'pending') enable(false);
    if (event.detail.phase === 'failed') refreshWorkspace();
  });
  readBtn.onclick = () => request('/api/budgets');
  allocForm.onsubmit = event => {
    event.preventDefault();
    const v = Object.fromEntries(new FormData(allocForm));
    if (!confirm('确认保存该预算额度配置？预算变更将追加不可变审计版本。')) return;
    request('/api/budgets', {
      budget_id: (v.budget_id || '').trim(),
      scope_kind: v.scope_kind || 'department',
      department: (v.department || '').trim() || null,
      project: (v.project || '').trim() || null,
      period: (v.period || '').trim(),
      period_start: v.period_start,
      period_end: v.period_end,
      limit_amount: (v.limit_amount || '').trim(),
      operator: (v.operator || '').trim(),
      reference: (v.reference || '').trim(),
      note: (v.note || '').trim(),
    });
  };
  mutateForm.onsubmit = event => {
    event.preventDefault();
    const v = Object.fromEntries(new FormData(mutateForm));
    const action = v.action || 'reserve';
    const labels = {reserve: '预占', commit: '转承诺', release: '释放'};
    if (!confirm('确认对预算执行「' + (labels[action] || action) + '」？转承诺不重复占用，释放保留审计记录。')) return;
    request('/api/budgets/' + action, {
      budget_id: v.budget_id,
      request_no: (v.request_no || '').trim(),
      contract_no: (v.contract_no || '').trim() || null,
      amount: (v.amount || '').trim() || null,
      operator: (v.operator || '').trim(),
      reference: (v.reference || '').trim(),
      reason: (v.reason || '').trim(),
      idempotency_key: (v.idempotency_key || '').trim() || null,
    });
  };
  window.BudgetUI = {
    enable,
    selection() {
      if (auditBox.hidden) return undefined;
      const department = deptInput.value.trim() || null;
      const project = projInput.value.trim() || null;
      return department || project ? {department, project, budget_ids: []} : undefined;
    },
  };
})();
