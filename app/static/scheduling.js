// 企业受限付款排程模拟与离线策略签发治理工作台面板（SG-16 · V3.2）。
(() => {
  if (localPreview) return;
  const panel = $('schedulingPanel');
  const openInput = $('schedOpening'), bufInput = $('schedBuffer');
  const endInput = $('schedHorizonEnd'), payloadInput = $('schedPayload');
  const simBtn = $('schedSimBtn'), simStatus = $('schedStatus'), simBody = $('schedBody');
  const polRefreshBtn = $('polRefreshBtn'), polStatus = $('polStatus'), polBody = $('polBody');
  const signForm = $('polSignForm'), signSelect = $('polSignSelect');
  const signAction = $('polSignAction'), signReviewer = $('polSignReviewer');
  const signRef = $('polSignRef'), signNote = $('polSignNote');
  let seq = 0;
  let policyVersion = 0;

  function textEl(tag, text, cls) {
    const el = document.createElement(tag);
    el.textContent = text;
    if (cls) el.className = cls;
    return el;
  }

  function signedYuan(str) {
    const s = String(str ?? '0.00');
    return s.startsWith('-') ? '−¥' + s.slice(1) : '¥' + s;
  }

  function clearView() {
    seq++;
    policyVersion = 0;
    simStatus.textContent = '';
    simStatus.dataset.error = 'false';
    simBody.replaceChildren();
    polStatus.textContent = '';
    polStatus.dataset.error = 'false';
    polBody.replaceChildren();
    signSelect.replaceChildren();
    signForm.hidden = true;
    simBtn.disabled = false;
    polRefreshBtn.disabled = false;
  }

  function enable(on, reset = false) {
    if (!on || reset) {
      clearView();
      panel.open = false;
    }
    panel.hidden = !on;
  }

  function renderSimulation(data) {
    simBody.replaceChildren();
    simStatus.dataset.error = data.feasible ? 'false' : 'true';
    simStatus.textContent = (data.feasible ? '可行排程方案已生成' : '排程不可行（已保留全部锁定刚性约束）') +
      ' · simulation_only=' + String(data.simulation_only) +
      ' · 须人工确认，绝不改写账本或发起付款。';

    const cards = document.createElement('div');
    cards.className = 'bookNumbers';
    for (const [k, v] of [
      ['排程可行性', data.feasible ? '可行' : '不可行'],
      ['基线最低结余', signedYuan(data.baseline_min_balance)],
      ['模拟最低结余', signedYuan(data.simulated_min_balance)],
      ['模拟延期总成本', '¥' + (data.total_schedule_cost ? data.total_schedule_cost.amount : '0.00')],
    ]) {
      const box = document.createElement('div');
      box.append(k, textEl('strong', v));
      cards.append(box);
    }
    simBody.append(cards);

    if ((data.locked_constraints || []).length) {
      const lUl = document.createElement('ul');
      for (const c of data.locked_constraints) lUl.append(textEl('li', c));
      simBody.append(textEl('h4', '已锁定刚性约束（工资/税款/不可协商项）'), lUl);
    }

    if ((data.infeasibility_reasons || []).length) {
      const rUl = document.createElement('ul');
      for (const r of data.infeasibility_reasons) rUl.append(textEl('li', r, 'err'));
      simBody.append(textEl('h4', '不可行原因诊断'), rUl);
    }

    if ((data.uncertainty_warnings || []).length) {
      const wUl = document.createElement('ul');
      for (const w of data.uncertainty_warnings) wUl.append(textEl('li', w, 'err'));
      simBody.append(textEl('h4', '回款不确定性警示'), wUl);
    }

    const moves = data.moves || [];
    if (moves.length) {
      const mUl = document.createElement('ul');
      for (const m of moves) {
        const tag = m.locked ? '[锁定不动]' : (m.shifted_days > 0 ? '[延后 ' + m.shifted_days + ' 天]' : '[按原期]');
        mUl.append(textEl('li',
          tag + ' ' + m.obligation_id + ' · ' + m.label + '（' + m.category + '）· ¥' +
          (m.amount ? m.amount.amount : '0.00') + ' · ' + m.original_due_on + ' → ' + m.scheduled_on +
          ' · 成本 ¥' + (m.estimated_cost ? m.estimated_cost.amount : '0.00') + ' · ' + m.reason));
      }
      simBody.append(textEl('h4', '逐笔排程明细'), mUl);
    }
  }

  function renderPolicies(data) {
    policyVersion = Number(data.version || 0);
    polBody.replaceChildren();
    const active = data.active_policy || {};
    polStatus.dataset.error = 'false';
    polStatus.textContent = '策略台账 v' + policyVersion +
      ' · 当前生效版本 ' + (active.policy_version || '—') +
      '（拆单线 ¥' + (active.split_threshold_cny || '—') +
      ' · 窗口 ' + (active.split_window_days || '—') + ' 天' +
      ' · 强制独立复核：' + (active.require_independent_review ? '是' : '否') + '）';

    const hist = data.policy_history || [];
    if (hist.length) {
      const hUl = document.createElement('ul');
      for (const p of hist) {
        hUl.append(textEl('li',
          p.policy_version + ' · 审批线 ¥' + p.split_threshold_cny + ' · 窗口 ' + p.split_window_days +
          ' 天 · 签发人 ' + p.signed_off_by + '（' + p.reference + ' · ' + p.signed_on + '）'));
      }
      polBody.append(textEl('h4', '已保留历史生效版本（不可覆盖删除）'), hUl);
    }

    const cands = data.candidates || [];
    signSelect.replaceChildren();
    const pending = [];
    if (cands.length) {
      const cUl = document.createElement('ul');
      for (const c of cands) {
        const attr = c.defect_attribution || {};
        const attrText = Object.entries(attr).map(([k, v]) => k + '=' + v).join(', ') || '无归因';
        const cls = c.relaxes_any_rule ? 'err' : '';
        cUl.append(textEl('li',
          c.candidate_id + ' → ' + c.proposed_policy_version +
          ' [' + c.status + '] · 放宽拦截：' + (c.relaxes_any_rule ? '是（禁止发布）' : '否') +
          ' · 回归/留出：' + (c.regression_passed ? '过' : '未过') + '/' + (c.holdout_passed ? '过' : '未过') +
          ' · 归因（' + attrText + '）· 自动发布=' + String(c.auto_published), cls));
        if (c.status === 'draft_readonly' || c.status === 'rejected_relaxation') {
          pending.push(c);
          const opt = document.createElement('option');
          opt.value = c.candidate_id;
          opt.textContent = c.candidate_id + '（' + c.proposed_policy_version + ' · ' + c.status + '）';
          signSelect.append(opt);
        }
      }
      polBody.append(textEl('h4', '离线只读策略候选列表'), cUl);
    } else {
      polBody.append(textEl('p', '当前暂无离线策略候选。', 'note'));
    }
    signForm.hidden = pending.length === 0;
  }

  async function simulate() {
    if (panel.hidden || accountSwitchPending || simBtn.disabled) return;
    const day = $('asOf').value;
    const endDay = endInput.value || day;
    if (!day) {
      simStatus.dataset.error = 'true';
      simStatus.textContent = '请先选择审核日期。';
      return;
    }
    let parsed;
    try {
      parsed = JSON.parse(payloadInput.value || '{}');
    } catch (_) {
      simStatus.dataset.error = 'true';
      simStatus.textContent = '排程约束 JSON 格式无效，请检查 obligations 与 inflows。';
      return;
    }
    const id = ++seq, epoch = identityEpoch;
    const current = () => id === seq && identityEpoch === epoch && !accountSwitchPending && !panel.hidden;
    simBtn.disabled = true;
    simStatus.textContent = '正在运行受限付款排程只读模拟…';
    try {
      const data = await workspaceAPI('/api/scheduling/simulate', {
        as_of: day,
        horizon_end: endDay,
        opening_balance: (openInput.value || '0.00').trim(),
        min_cash_buffer: (bufInput.value || '0.00').trim(),
        obligations: Array.isArray(parsed.obligations) ? parsed.obligations : [],
        inflows: Array.isArray(parsed.inflows) ? parsed.inflows : [],
      });
      if (current()) renderSimulation(data);
    } catch (err) {
      if (!current()) return;
      simBody.replaceChildren();
      simStatus.dataset.error = 'true';
      simStatus.textContent = err.message;
    } finally {
      if (current()) simBtn.disabled = false;
    }
  }

  async function refreshPolicies() {
    if (panel.hidden || accountSwitchPending || polRefreshBtn.disabled) return;
    const id = ++seq, epoch = identityEpoch;
    const current = () => id === seq && identityEpoch === epoch && !accountSwitchPending && !panel.hidden;
    polRefreshBtn.disabled = true;
    polStatus.textContent = '正在读取风控策略版本与离线候选…';
    try {
      const data = await workspaceAPI('/api/policy/candidates');
      if (current()) renderPolicies(data);
    } catch (err) {
      if (!current()) return;
      polStatus.dataset.error = 'true';
      polStatus.textContent = err.message;
    } finally {
      if (current()) polRefreshBtn.disabled = false;
    }
  }

  async function submitSignoff(event) {
    if (event) event.preventDefault();
    if (panel.hidden || accountSwitchPending) return;
    const id = ++seq, epoch = identityEpoch;
    const current = () => id === seq && identityEpoch === epoch && !accountSwitchPending && !panel.hidden;
    polStatus.textContent = '正在提交策略人工签发决定…';
    try {
      const data = await workspaceAPI('/api/policy/signoff', {
        version: policyVersion,
        candidate_id: signSelect.value,
        action: signAction.value,
        reviewer: signReviewer.value.trim(),
        reference: signRef.value.trim(),
        note: (signNote.value || '').trim(),
      });
      if (current()) renderPolicies(data);
    } catch (err) {
      if (!current()) return;
      polStatus.dataset.error = 'true';
      polStatus.textContent = err.message;
    }
  }

  $('asOf').addEventListener('input', clearView);
  document.addEventListener('sg:account-switch', event => {
    if (event.detail.phase === 'pending') enable(false);
    if (event.detail.phase === 'failed') refreshWorkspace();
  });
  simBtn.onclick = () => simulate();
  polRefreshBtn.onclick = () => refreshPolicies();
  signForm.onsubmit = event => submitSignoff(event);
  window.SchedulingUI = { enable, simulate, refreshPolicies, submitSignoff };
})();
