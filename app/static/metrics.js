// 企业财务指标字典与受控只读财务问答工作台面板（SG-13 · V3.0）。
(() => {
  if (localPreview) return;
  const panel = $('metricsPanel'), catalogBtn = $('metricsCatalogBtn');
  const select = $('metricsSelect'), horizonInput = $('metricsHorizon');
  const queryBtn = $('metricsQueryBtn'), status = $('metricsStatus');
  const catalogBody = $('metricsCatalogBody'), metricBody = $('metricsQueryBody');
  const qaForm = $('qaForm'), qaInput = $('qaInput'), qaBody = $('qaAnswerBody');
  let seq = 0;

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

  function versionStampText(v) {
    if (!v || typeof v !== 'object') return '无版本戳';
    return '企业 ' + (v.company || '—') +
      ' · 账本 v' + v.ledger_version +
      ' · 未结项 v' + v.open_item_version +
      ' · 流水 v' + v.bank_entry_version +
      ' · 核销 v' + v.allocation_version +
      ' · 应收 v' + v.receivables_version +
      ' · 预测 v' + v.cashflow_version +
      ' · 预算 v' + v.budget_version;
  }

  function clearView() {
    seq++;
    status.textContent = '';
    status.dataset.error = 'false';
    catalogBody.replaceChildren();
    metricBody.replaceChildren();
    qaBody.replaceChildren();
    catalogBtn.disabled = false;
    queryBtn.disabled = false;
  }

  function enable(on, reset = false) {
    if (!on || reset) {
      clearView();
      panel.open = false;
    }
    panel.hidden = !on;
  }

  function renderCatalog(data) {
    catalogBody.replaceChildren();
    const list = data.metrics || [];
    select.replaceChildren();
    for (const m of list) {
      const opt = document.createElement('option');
      opt.value = m.metric_id;
      opt.textContent = m.name + '（' + m.metric_id + '）';
      select.append(opt);
    }
    status.dataset.error = 'false';
    status.textContent = '已加载 ' + list.length + ' 项受控只读指标（权限：' +
      (data.permission_scope || 'enterprise_readonly') + ' · 企业：' + (data.company || '') + '）';
    const ul = document.createElement('ul');
    for (const m of list) {
      ul.append(textEl('li', m.name + ' [' + m.metric_id + '] · 公式：' + m.formula + ' · 口径：' + m.scope_rules));
    }
    catalogBody.append(ul);
  }

  function renderMetric(data) {
    metricBody.replaceChildren();
    metricBody.append(textEl('h4', data.metric_name + '（' + data.metric_id + '）'));
    const cards = document.createElement('div');
    cards.className = 'bookNumbers';
    for (const [k, v] of [
      ['汇总金额', signedYuan(data.summary_value)],
      ['明细逐项重算', signedYuan(data.recomputed_from_items)],
      ['截止日期', data.as_of || '—'],
      ['明细条数', String((data.items || []).length)],
    ]) {
      const box = document.createElement('div');
      box.append(k, textEl('strong', v));
      cards.append(box);
    }
    metricBody.append(cards);
    metricBody.append(textEl('p', '计算公式：' + (data.formula || ''), 'note'));
    metricBody.append(textEl('p', '只读版本戳：' + versionStampText(data.versions), 'note'));

    const bd = data.breakdown || {};
    const bdKeys = Object.keys(bd);
    if (bdKeys.length) {
      const bUl = document.createElement('ul');
      for (const k of bdKeys) {
        bUl.append(textEl('li', k + '：' + bd[k]));
      }
      metricBody.append(textEl('h4', '口径拆解'), bUl);
    }

    const items = data.items || [];
    if (items.length) {
      const iUl = document.createElement('ul');
      for (const it of items) {
        iUl.append(textEl('li',
          '[' + it.category + '] ' + it.item_ref + ' · ' + it.label +
          ' · ' + it.counterparty + ' · ' + signedYuan(it.amount) +
          (it.evidence_note ? ' · ' + it.evidence_note : '')));
      }
      metricBody.append(textEl('h4', '可重算明细下钻'), iUl);
    } else {
      metricBody.append(textEl('p', '当前范围内无明细项。', 'note'));
    }
  }

  function renderQA(data) {
    qaBody.replaceChildren();
    if (data.refused) {
      qaBody.append(textEl('p', '已拒绝（' + data.routed_intent + '）：' + (data.refusal_reason || data.answer_summary), 'err'));
      qaBody.append(textEl('p', '版本戳：' + versionStampText(data.versions), 'note'));
      return;
    }
    qaBody.append(textEl('p', '路由意图：' + data.routed_intent + ' · 截止日 ' + data.as_of + ' · 企业 ' + data.scope_company, 'note'));
    qaBody.append(textEl('p', data.answer_summary));
    qaBody.append(textEl('p', '底层版本戳：' + versionStampText(data.versions), 'note'));
    const refs = data.evidence_refs || [];
    if (refs.length) {
      qaBody.append(textEl('p', '追溯单据/明细引用：' + refs.join('、'), 'note'));
    }
  }

  async function loadCatalog() {
    if (panel.hidden || accountSwitchPending || catalogBtn.disabled) return;
    const id = ++seq, epoch = identityEpoch;
    const current = () => id === seq && identityEpoch === epoch && !accountSwitchPending && !panel.hidden;
    catalogBtn.disabled = true;
    status.textContent = '正在加载企业财务指标字典…';
    try {
      const data = await workspaceAPI('/api/metrics/catalog');
      if (current()) renderCatalog(data);
    } catch (err) {
      if (!current()) return;
      status.dataset.error = 'true';
      status.textContent = err.message;
    } finally {
      if (current()) catalogBtn.disabled = false;
    }
  }

  async function queryMetric() {
    if (panel.hidden || accountSwitchPending || queryBtn.disabled) return;
    const metricId = select.value || 'cashflow_7d_gap';
    const day = $('asOf').value;
    if (!day) {
      status.textContent = '请先选择审核日期。';
      return;
    }
    const horizon = Number(horizonInput.value || 7);
    const id = ++seq, epoch = identityEpoch;
    const current = () => id === seq && identityEpoch === epoch && !accountSwitchPending && !panel.hidden;
    queryBtn.disabled = true;
    status.textContent = '正在按只读权限逐项重算指标…';
    try {
      const qs = new URLSearchParams({
        metric_id: metricId,
        as_of: day,
        horizon_days: String(horizon),
      });
      const data = await workspaceAPI('/api/metrics/query?' + qs);
      if (current()) {
        status.dataset.error = 'false';
        status.textContent = '已完成指标重算：' + data.metric_name + '（' + signedYuan(data.summary_value) + '）';
        renderMetric(data);
      }
    } catch (err) {
      if (!current()) return;
      status.dataset.error = 'true';
      status.textContent = err.message;
    } finally {
      if (current()) queryBtn.disabled = false;
    }
  }

  async function askQuestion(event) {
    if (event) event.preventDefault();
    if (panel.hidden || accountSwitchPending) return;
    const qText = (qaInput.value || '').trim();
    if (!qText) {
      status.dataset.error = 'true';
      status.textContent = '请输入具体的只读财务问题。';
      return;
    }
    const day = $('asOf').value || undefined;
    const horizon = Number(horizonInput.value || 7);
    const id = ++seq, epoch = identityEpoch;
    const current = () => id === seq && identityEpoch === epoch && !accountSwitchPending && !panel.hidden;
    status.textContent = '正在路由至受控只读指标层…';
    try {
      const payload = { question: qText, horizon_days: horizon };
      if (day) payload.as_of = day;
      const data = await workspaceAPI('/api/assistant/ask', payload);
      if (current()) {
        status.dataset.error = data.refused ? 'true' : 'false';
        status.textContent = data.refused ? '问题已被受控规则拦截（只读边界保护）。' : '受控只读问答已完成，全部数字由指标层重算。';
        renderQA(data);
      }
    } catch (err) {
      if (!current()) return;
      status.dataset.error = 'true';
      status.textContent = err.message;
    }
  }

  $('asOf').addEventListener('input', clearView);
  document.addEventListener('sg:account-switch', event => {
    if (event.detail.phase === 'pending') enable(false);
    if (event.detail.phase === 'failed') refreshWorkspace();
  });
  catalogBtn.onclick = () => loadCatalog();
  queryBtn.onclick = () => queryMetric();
  qaForm.onsubmit = event => askQuestion(event);
  window.MetricsUI = { enable, loadCatalog, queryMetric, askQuestion };
})();
