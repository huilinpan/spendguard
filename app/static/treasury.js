// SG-33..36 企业资金中心：多账户与内部调拨、多币种汇率快照、财务负责人驾驶舱与月结工作底稿。
// 全程字符串金额、零 innerHTML、服务端五岗权限与切换隔离。
(() => {
  if (document.body.dataset.preview) return;
  const el = id => document.getElementById(id);
  const panel = el('treasuryPanel'), modeEl = el('trMode'), statusEl = el('trStatus'), bodyEl = el('trBody');
  const formEl = el('trForm'), fieldsEl = el('trFields'), saveBtn = el('trSave'), exportBtn = el('trExport');
  const node = (tag, text, cls) => {
    const n = document.createElement(tag);
    if (text !== undefined) n.textContent = text;
    if (cls) n.className = cls;
    return n;
  };
  let info = null, seq = 0, busy = false, currentVersion = 0, inputs = {};
  const isCurrent = n => n === seq && info && !panel.hidden && !accountSwitchPending;
  const canRegister = () => info && (info.role === 'cashier' || info.role === 'solo');
  const canExport = () => info && ['admin', 'auditor', 'solo'].includes(info.role);

  function table(title, heads, rows) {
    bodyEl.append(node('h4', title + ' · ' + rows.length));
    if (!rows.length) {
      bodyEl.append(node('p', '暂无记录。', 'note'));
      return;
    }
    const wrap = node('div', undefined, 'team-scroll');
    wrap.tabIndex = 0;
    const t = node('table'), trH = node('tr');
    for (const h of heads) trH.append(node('th', h));
    t.append(trH);
    for (const r of rows) {
      const tr = node('tr');
      for (const cell of r) tr.append(node('td', cell === null || cell === undefined ? '—' : String(cell)));
      t.append(tr);
    }
    wrap.append(t);
    bodyEl.append(wrap);
  }

  const archive = el('trArchive'), version = el('trVersion'), from = el('trFrom'), to = el('trTo');
  let shown = null;
  function resetArchive() {
    archive.hidden = true;
    shown = null;
    for (const menu of [version, from, to]) {
      menu.replaceChildren();
      menu.value = '';
    }
  }
  function versions(data) {
    shown = data.workpaper.meta;
    const saved = data.versions || [];
    archive.hidden = false;
    for (const menu of [version, from, to]) {
      menu.replaceChildren();
      if (menu === version) {
        const preview = node('option', '实时预览');
        preview.value = '';
        menu.append(preview);
      }
      for (const v of saved) {
        const opt = node('option', 'v' + v.version + ' · ' + v.as_of);
        opt.value = String(v.version);
        menu.append(opt);
      }
      menu.disabled = menu !== version && saved.length < 2;
    }
    version.value = shown.saved ? String(shown.version) : '';
    from.value = String(saved.at(-2)?.version || '');
    to.value = String(saved.at(-1)?.version || '');
    el('trCompare').disabled = saved.length < 2;
    exportBtn.textContent = shown.saved ? '导出 v' + shown.version + ' CSV' : '按截止日重新生成并导出 CSV';
  }

  async function compare() {
    if (busy || !info || !shown || accountSwitchPending || !from.value || !to.value) return;
    if (Number(from.value) >= Number(to.value)) {
      statusEl.textContent = '请选择较早的起点版本和较新的终点版本';
      statusEl.dataset.error = 'true';
      return;
    }
    const n = ++seq;
    busy = true;
    try {
      const params = new URLSearchParams({ period: shown.period, from_version: from.value, to_version: to.value });
      const result = await workspaceAPI('/api/close/workpapers/compare?' + params);
      if (!isCurrent(n)) return;
      bodyEl.replaceChildren();
      renderWorkpaper(currentPaper);
      table(result.reversal_summary, ['分节', '项目', '原值', '新值', '差额', '依据'],
        result.diffs.map(d => [d.section, d.field, d.from_value, d.to_value, d.delta, d.explanation]));
      if (result.new_reversals?.length) table('新增冲销', ['日期', '凭据', '说明'],
        result.new_reversals.map(r => [r.decided_on, r.reference, r.explanation]));
      statusEl.textContent += result.identical ? ' · 两版内容一致' : ' · 差异 ' + result.diffs.length + ' 项';
    } catch (err) {
      if (isCurrent(n)) { statusEl.dataset.error = 'true'; statusEl.textContent = err.message; }
    } finally { if (isCurrent(n)) busy = false; }
  }

  let currentPaper = null;
  function buildForm() {
    inputs = {};
    fieldsEl.replaceChildren();
    const m = modeEl.value;
    exportBtn.textContent = '导出最近归档或月末预览 CSV';
    exportBtn.hidden = !(m === 'workpaper' && canExport());
    const writable = canRegister() && ['accounts', 'fx', 'workpaper'].includes(m);
    formEl.hidden = !writable;
    if (!writable) return;
    const specs = {
      accounts: [
        ['account_label', '账户简称'], ['bank_name', '开户行'], ['masked_no', '脱敏尾号'],
        ['currency', '币种', ['CNY', 'USD', 'EUR', 'HKD', 'JPY']],
        ['account_kind', '账户性质', ['basic', 'general', 'special', 'fx']],
        ['reference', '登记凭据号'],
      ],
      fx: [
        ['base_currency', '外币币种', ['USD', 'EUR', 'HKD', 'JPY']],
        ['rate', '合成汇率（6位小数）'], ['rate_date', '汇率日期', 'date'],
        ['source', '汇率来源'], ['source_version', '来源版本'], ['reference', '凭据号'],
      ],
      workpaper: [
        ['period', '会计期间（YYYY-MM）'], ['reference', '底稿凭据号'], ['note', '备注'],
      ],
    }[m] || [];
    for (const [k, label, opt] of specs) {
      const l = node('label', label);
      const ctrl = node(Array.isArray(opt) ? 'select' : 'input');
      if (Array.isArray(opt)) {
        for (const v of opt) {
          const o = node('option', v);
          o.value = v;
          ctrl.append(o);
        }
      } else if (opt === 'date') {
        ctrl.type = 'date';
        ctrl.value = info?.audit_day || '';
      } else if (k === 'period') {
        ctrl.readOnly = true;
        ctrl.value = (el('trAsOf').value || info?.audit_day || '').slice(0, 7);
      }
      ctrl.name = k;
      l.append(ctrl);
      fieldsEl.append(l);
      inputs[k] = ctrl;
    }
    saveBtn.textContent = {
      accounts: '新增/更新资金账户',
      fx: '追加合成汇率快照',
      workpaper: '保存不可变月结底稿新版本',
    }[m];
  }

  function clear() {
    seq++;
    info = null;
    busy = false;
    currentVersion = 0;
    currentPaper = null;
    inputs = {};
    resetArchive();
    for (const id of ['trAcctFilter', 'trDeptFilter', 'trSupFilter', 'trAsOf']) el(id).value = '';
    panel.open = false;
    panel.hidden = true;
    statusEl.textContent = '';
    statusEl.dataset.error = 'false';
    bodyEl.replaceChildren();
    fieldsEl.replaceChildren();
    formEl.hidden = true;
    exportBtn.hidden = true;
  }

  function renderAccounts(bal, accts) {
    currentVersion = Number(accts.version || 0);
    statusEl.dataset.error = bal.in_transit_transfers.length || !bal.consolidated_cny_available ? 'true' : 'false';
    statusEl.textContent = '截止 ' + bal.as_of + ' · 人民币合计 ¥' + bal.cny_only_total_balance +
      ' · 折算总资金 ' + (bal.consolidated_cny_available ? '¥' + bal.consolidated_cny_total : '缺外币汇率暂不可合并') +
      ' · 成对内部调拨净额 ¥' + bal.cny_paired_transfer_net + ' · 单边未达 ' + bal.in_transit_transfers.length + ' 笔';
    table('分账户余额与收支明细', ['账户', '币种', '期初', '外部入', '外部出', '调拨入', '调拨出', '期末原币', '折人民币'],
      bal.accounts.map(a => [a.account_label, a.currency, a.opening_balance, a.external_inflow,
        a.external_outflow, a.internal_transfer_in, a.internal_transfer_out, a.closing_balance,
        a.cny_equivalent ?? '缺汇率']));
    table('单边未达内部调拨', ['调拨号', '转出账户', '转入账户', '金额', '状态', '企业净影响'],
      bal.in_transit_transfers.map(t => [t.transfer_id, t.from_account_label, t.to_account_label,
        t.amount.amount + ' ' + t.amount.currency, t.effective_status_as_of, t.enterprise_net_effect]));
  }

  function renderFx(rates, summary) {
    currentVersion = Number(rates.version || 0);
    statusEl.dataset.error = summary.consolidated_cny_available ? 'false' : 'true';
    statusEl.textContent = '截止 ' + summary.as_of + ' · 汇率台账 v' + rates.version +
      (summary.consolidated_cny_available
        ? ' · 分行舍入合计 ¥' + summary.sum_of_rounded_lines_cny + ' · 舍入差额 ¥' + summary.rounding_adjustment_cny
        : ' · 缺失汇率：' + summary.missing_rate_currencies.join('、') + '（拒绝跨币直接相加）');
    table('多币种折算明细（原币 + 汇率来源版本 + 舍入差额）', ['账户', '原币', '汇率', '汇率日', '来源', '折人民币', '行舍入差'],
      summary.rows.map(r => [r.label, r.original_amount.amount + ' ' + r.original_amount.currency,
        r.applied_rate || '缺失', r.rate_date || '—',
        r.rate_source ? r.rate_source + ' ' + (r.rate_source_version || '') : '—',
        r.converted_cny ?? '无法折算', r.rounding_diff_cny || '—']));
  }

  function renderCockpit(ov) {
    statusEl.dataset.error = Number(ov.projected_cash_gap) > 0 || !ov.consolidated_cny_available ? 'true' : 'false';
    const checksOk = (ov.reconciliation_checks || []).every(c => c.matched);
    statusEl.textContent = '驾驶舱截止 ' + ov.as_of + ' · 总资金 ' +
      (ov.total_cash_cny !== null ? '¥' + ov.total_cash_cny : '缺外币汇率') +
      ' · 可用资金 ' + (ov.available_cash_cny !== null ? '¥' + ov.available_cash_cny : '—') +
      ' · 到期应付 ¥' + ov.due_payables + ' · 逾期应收 ¥' + ov.overdue_receivables +
      ' · 预计缺口 ¥' + ov.projected_cash_gap + ' · 逐笔复算校验：' + (checksOk ? '全部一致' : '存在偏差');
    table('核心经营与资金指标（严禁跨模块重复计入）', ['指标', '金额/数值', '口径说明'], [
      ['资金总余额（折人民币）', ov.total_cash_cny ?? '缺外币汇率', '分账户原币折算汇总'],
      ['可用资金', ov.available_cash_cny ?? '—', ov.available_cash_formula],
      ['账本已付 / 在途', '¥' + ov.paid_amount + ' / ¥' + ov.in_flight_amount, '企业付款账本历史快照'],
      ['到期应付 / 逾期应收', '¥' + ov.due_payables + ' / ¥' + ov.overdue_receivables, '往来子账与核销推导'],
      ['预算已占 / 可用（执行率）', '¥' + ov.budget_utilized + ' / ¥' + ov.budget_available + ' (' + ov.budget_utilization_ratio + ')', '与合同额度独立核算'],
      ['未来预计缺口 / 高风险未闭案', '¥' + ov.projected_cash_gap + ' / ' + ov.open_risk_case_count + ' 项', '暂缓申请 ¥' + ov.excluded_held_total + ' 已排除'],
      ['成对调拨净额 / 单边未达', '¥' + ov.paired_transfer_net_cny + ' / ¥' + ov.in_transit_transfer_net_cny, '成对调拨净额恒为零'],
    ]);
    if ((ov.unattributed_items || []).length) {
      table('无法归属当前筛选维度的单列项目', ['模块', '单据/编码', '说明', '金额'],
        ov.unattributed_items.map(u => [u.module, u.item_ref, u.label + ' · ' + u.detail, u.amount + ' ' + u.currency]));
    }
    table('逐笔复算自校验', ['指标', '汇总值', '明细复算值', '是否一致', '公式'],
      (ov.reconciliation_checks || []).map(c => [c.metric, c.headline_value, c.recomputed_from_items, c.matched ? '一致' : '不一致', c.formula]));
  }

  function renderWorkpaper(data) {
    const wp = data.workpaper;
    statusEl.dataset.error = wp.ready_for_close_review ? 'false' : 'true';
    statusEl.textContent = '期间 ' + wp.meta.period + ' · 版本 v' + wp.meta.version +
      (wp.meta.saved ? '（已不可变归档）' : '（实时预览未保存）') +
      ' · 阻断项 ' + wp.open_variance_report.blocking_close_count +
      ' · formal_close_executed=' + String(wp.formal_close_executed);
    table('月结核心管理报表汇总', ['报表', '关键余额/指标', '说明'], [
      ['月度资金变动表', 'CNY ¥' + wp.cash_movement_report.cny_only_closing_balance, '外部入 ¥' + wp.cash_movement_report.cny_external_inflow + ' / 外部出 ¥' + wp.cash_movement_report.cny_external_outflow],
      ['应收余额表', '期末 ¥' + wp.receivables_balance_report.closing_total, '期初 ¥' + wp.receivables_balance_report.opening_total + ' / 新增 ¥' + wp.receivables_balance_report.additions_total + ' / 净核销 ¥' + wp.receivables_balance_report.net_allocated_total],
      ['应付余额表', '期末 ¥' + wp.payables_balance_report.closing_total, '期初 ¥' + wp.payables_balance_report.opening_total + ' / 净新增 ¥' + wp.payables_balance_report.net_additions_total + ' / 净核销 ¥' + wp.payables_balance_report.net_allocated_total],
      ['银行流水核对表', '未达 ¥' + wp.bank_reconciliation_report.unmatched_bank_total, '当期冲销 ' + wp.bank_reconciliation_report.period_reversal_count + ' 笔（¥' + wp.bank_reconciliation_report.period_reversal_amount + '）'],
      ['内部调拨核对', '成对净额 ¥' + wp.internal_transfer_report.paired_net_cny, '单边未达 ' + wp.internal_transfer_report.in_transit_count + ' 笔（¥' + wp.internal_transfer_report.in_transit_net_cny + '）'],
    ]);
    if (wp.cash_movement_report.accounts) table('账户资金变动', ['账户', '币种', '期初', '本期流入', '本期流出', '余额调整', '期末'],
      wp.cash_movement_report.accounts.map(a => [a.account_label, a.currency, a.opening_balance, a.total_inflow, a.total_outflow, a.balance_adjustment, a.closing_balance]));
    if (wp.budget_execution_report) table('预算执行', ['预算', '限额', '占用', '可用', '状态'],
      wp.budget_execution_report.lines.map(r => [r.budget_id, r.limit_amount.amount, r.total_utilized.amount, r.available_amount.amount, r.alert_level]));
    if (wp.fx_translation_report) table('原币与折算', ['账户', '原币', '金额', '汇率', '来源版本', '折人民币', '舍入差'],
      wp.fx_translation_report.rows.map(r => [r.label, r.original_amount.currency, r.original_amount.amount, r.applied_rate, r.rate_source_version, r.converted_cny, r.rounding_diff_cny]));
    if (wp.open_variance_report.items) table('未结差异', ['出处', '性质', '处置', '跟进'],
      wp.open_variance_report.items.map(r => [r.source_ref, r.kind, r.disposition, r.next_action]));
    table('暂不可计算的会计与报表指标（缺科目/复式记账/总账过账）', ['指标', '状态', '说明'],
      (wp.uncomputable_accounting_metrics || []).map(m => [m.name, '无法计算', m.explanation]));
  }

  async function load() {
    if (busy || !info || panel.hidden || accountSwitchPending) return;
    const n = ++seq, m = modeEl.value, day = el('trAsOf').value || info.audit_day;
    busy = true;
    statusEl.textContent = '正在加载只读财务汇总…';
    bodyEl.replaceChildren();
    try {
      if (m === 'accounts') {
        const [bal, accts] = await Promise.all([
          workspaceAPI('/api/treasury/balances?as_of=' + encodeURIComponent(day)),
          workspaceAPI('/api/treasury/accounts'),
        ]);
        if (isCurrent(n)) renderAccounts(bal, accts);
      } else if (m === 'fx') {
        const [rates, summary] = await Promise.all([
          workspaceAPI('/api/fx/rates?as_of=' + encodeURIComponent(day)),
          workspaceAPI('/api/fx/summary?as_of=' + encodeURIComponent(day)),
        ]);
        if (isCurrent(n)) renderFx(rates, summary);
      } else if (m === 'cockpit') {
        const qs = new URLSearchParams({ as_of: day });
        if (el('trAcctFilter').value.trim()) qs.set('account_label', el('trAcctFilter').value.trim());
        if (el('trDeptFilter').value.trim()) qs.set('department', el('trDeptFilter').value.trim());
        if (el('trSupFilter').value.trim()) qs.set('supplier', el('trSupFilter').value.trim());
        const ov = await workspaceAPI('/api/cockpit/overview?' + qs);
        if (isCurrent(n)) renderCockpit(ov);
      } else {
        const period = day.slice(0, 7);
        const selected = version.value;
        const params = new URLSearchParams(selected ? { period, version: selected } : { period, as_of: day });
        shown = currentPaper = null;
        exportBtn.disabled = true;
        const data = await workspaceAPI('/api/close/workpapers?' + params);
        if (isCurrent(n)) {
          currentPaper = data;
          versions(data);
          renderWorkpaper(data);
          exportBtn.disabled = false;
        }
      }
    } catch (err) {
      if (isCurrent(n)) {
        statusEl.dataset.error = 'true';
        statusEl.textContent = err.message;
      }
    } finally {
      if (isCurrent(n)) busy = false;
    }
  }

  async function submitForm(ev) {
    ev.preventDefault();
    if (busy || !canRegister()) return;
    const n = ++seq, m = modeEl.value;
    const vals = Object.fromEntries(Object.entries(inputs).map(([k, ctrl]) => [k, ctrl.value.trim()]));
    busy = true;
    try {
      if (m === 'accounts') {
        await workspaceAPI('/api/treasury/accounts', {
          version: currentVersion, account_label: vals.account_label, bank_name: vals.bank_name,
          masked_no: vals.masked_no, currency: vals.currency, account_kind: vals.account_kind,
          operator: info.actor || 'solo', reference: vals.reference,
        });
      } else if (m === 'fx') {
        await workspaceAPI('/api/fx/rates', {
          version: currentVersion, base_currency: vals.base_currency, rate: vals.rate,
          rate_date: vals.rate_date, source: vals.source, source_version: vals.source_version,
          operator: info.actor || 'solo', reference: vals.reference,
        });
      } else if (m === 'workpaper') {
        const saved = await workspaceAPI('/api/close/workpapers', {
          period: vals.period, as_of: el('trAsOf').value || info.audit_day,
          operator: info.actor || 'solo', reference: vals.reference, note: vals.note || '',
        });
        if (isCurrent(n)) {
          const added = node('option', 'v' + saved.workpaper.meta.version);
          added.value = String(saved.workpaper.meta.version);
          version.append(added);
          version.value = added.value;
        }
      }
      if (isCurrent(n)) {
        busy = false;
        await load();
      }
    } catch (err) {
      if (isCurrent(n)) {
        statusEl.dataset.error = 'true';
        statusEl.textContent = err.message;
        busy = false;
      }
    }
  }

  function sync(account, visible) {
    if (!visible || !account || !account.company) return clear();
    if (info?.company === account.company && info?.actor === account.actor && info?.role === account.role && info?.member_version === account.member_version) return;
    clear();
    info = account;
    panel.hidden = false;
    el('trAsOf').value = account.audit_day || '';
    buildForm();
  }

  modeEl.onchange = () => {
    seq++; busy = false; currentPaper = null; currentVersion = 0; resetArchive();
    bodyEl.replaceChildren(); statusEl.textContent = ''; exportBtn.disabled = false;
    buildForm();
    if (panel.open) return load();
  };
  el('trAsOf').onchange = modeEl.onchange;
  version.onchange = () => { seq++; busy = false; return load(); };
  el('trCompare').onclick = compare;
  el('trRefresh').onclick = () => load();
  formEl.onsubmit = e => submitForm(e);
  exportBtn.onclick = () => {
    if (busy || !canExport() || accountSwitchPending || modeEl.value !== 'workpaper' || exportBtn.disabled) return;
    const p = (el('trAsOf').value || info?.audit_day || '').slice(0, 7);
    const suffix = shown?.saved ? '&version=' + shown.version : shown ? '&as_of=' + encodeURIComponent(shown.as_of) : '';
    location.assign('/api/close/workpapers/export?period=' + encodeURIComponent(shown?.period || p) + suffix);
  };
  document.addEventListener('sg:account-switch', e => { if (e.detail.phase === 'pending') clear(); });
  window.TreasuryUI = { sync, load, clear };
})();
