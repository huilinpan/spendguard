// 企业七日资金预测与匹配歧义工作台面板（SG-12 · V2.2）。
(() => {
  if (localPreview) return;
  const panel = $('cashflowPanel'), refreshBtn = $('cfRefreshBtn');
  const status = $('cfStatus'), scenBar = $('cfScenarioBar');
  const body = $('cfBody'), drill = $('cfDrilldown');
  let seq = 0;
  let forecastData = null;
  let activeScenarioId = null;

  function textEl(tag, text, cls) {
    const el = document.createElement(tag);
    el.textContent = text;
    if (cls) el.className = cls;
    return el;
  }

  function signedYuan(str) {
    const s = String(str || '0.00');
    return s.startsWith('-') ? '−¥' + s.slice(1) : '¥' + s;
  }

  function clearView() {
    seq++;
    forecastData = null;
    activeScenarioId = null;
    scenBar.replaceChildren();
    body.replaceChildren();
    drill.replaceChildren();
    status.textContent = '';
    status.dataset.error = 'false';
    refreshBtn.disabled = false;
  }

  function enable(on, reset = false) {
    if (!on || reset) {
      clearView();
      panel.open = false;
    }
    panel.hidden = !on;
  }

  function showDayDrilldown(point) {
    drill.replaceChildren();
    drill.append(textEl('h4', point.day + ' 资金明细下钻（期初 ' + signedYuan(point.opening_balance) +
      ' · 流入 ¥' + point.inflow + ' · 流出 ¥' + point.outflow + ' · 期末 ' + signedYuan(point.closing_balance) + '）'));
    const evs = point.events || [];
    if (!evs.length) {
      drill.append(textEl('p', '当日无资金变动事件。', 'note'));
      return;
    }
    const ul = document.createElement('ul');
    for (const ev of evs) {
      const flag = ev.already_reflected_in_opening ? '[已计入期初余额·不重扣] ' : '';
      ul.append(textEl('li',
        flag + '[' + ev.source_kind + '] ' + ev.label + ' · 来源 ' + ev.source_ref +
        ' · ' + ev.counterparty + ' · 变动 ' + signedYuan(ev.signed_delta) +
        (ev.detail ? ' · ' + ev.detail : ''),
        String(ev.signed_delta).startsWith('-') && !ev.already_reflected_in_opening ? 'err' : ''));
    }
    drill.append(ul);
  }

  function renderScenario(scen) {
    activeScenarioId = scen.scenario_id;
    body.replaceChildren();
    drill.replaceChildren();

    const cards = document.createElement('div');
    cards.className = 'bookNumbers';
    for (const [k, v] of [
      ['当前银行余额', signedYuan(forecastData.current_bank_balance)],
      ['情景预计流入', '¥' + scen.total_inflow],
      ['未来待付流出', '¥' + scen.total_outflow],
      ['期末预计结余', signedYuan(scen.ending_balance)],
      ['期间最低结余', signedYuan(scen.min_balance)],
      ['首次缺口日', scen.first_gap_day || '无缺口'],
    ]) {
      const box = document.createElement('div');
      box.append(k, textEl('strong', v));
      cards.append(box);
    }
    body.append(cards);
    body.append(textEl('p', scen.formula, 'note'));

    if (forecastData.has_unconfirmed_match_ambiguity) {
      body.append(textEl('p',
        '存在 ' + (forecastData.unconfirmed_match_pairs || []).length +
        ' 组未确认银行扣款匹配，已在上方并排提供「假设匹配」与「假设无关」双情景（确认前绝不自动核销）。', 'err'));
    }

    body.append(textEl('h4', '逐日结余（点击任意日期下钻流水、发票与计划明细）'));
    const list = document.createElement('div');
    for (const pt of scen.daily || []) {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.textContent = pt.day + ' · 流入 ¥' + pt.inflow + ' · 流出 ¥' + pt.outflow +
        ' · 结余 ' + signedYuan(pt.closing_balance) + '（' + (pt.events || []).length + ' 笔明细）';
      btn.onclick = () => showDayDrilldown(pt);
      list.append(btn);
    }
    body.append(list);

    if ((forecastData.excluded_held_requests || []).length) {
      body.append(textEl('h4', '已排除的暂缓申请（不计入预测流出）'));
      const hUl = document.createElement('ul');
      for (const h of forecastData.excluded_held_requests) {
        hUl.append(textEl('li', h.label + ' · ' + h.detail));
      }
      body.append(hUl);
    }
  }

  function renderAll(data) {
    forecastData = data;
    status.dataset.error = 'false';
    status.textContent = '预测区间 ' + data.start_date + ' 至 ' + data.end_date +
      ' · 当前银行余额 ' + signedYuan(data.current_bank_balance) +
      ' · 真实未结应收 ¥' + data.total_ar_remaining +
      (data.has_unconfirmed_match_ambiguity ? ' · 含未确认匹配双情景' : ' · 已核实口径') +
      '（只读测算，不改真实账本）';
    scenBar.replaceChildren();
    const scenarios = data.scenarios || [];
    for (const s of scenarios) {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.dataset.scenarioId = s.scenario_id;
      btn.textContent = s.label + '（期末 ' + signedYuan(s.ending_balance) + '）';
      btn.onclick = () => renderScenario(s);
      scenBar.append(btn);
    }
    if (scenarios.length) renderScenario(scenarios[0]);
  }

  async function refresh() {
    if (panel.hidden || accountSwitchPending || refreshBtn.disabled) return;
    const id = ++seq, epoch = identityEpoch, day = $('asOf').value;
    if (!day) {
      status.textContent = '请先选择审核日期。';
      return;
    }
    const horizon = Number($('cfHorizon').value || 7);
    const partial = $('cfPartialAr').value.trim();
    const current = () => id === seq && identityEpoch === epoch && !accountSwitchPending && !panel.hidden;
    refreshBtn.disabled = true;
    status.textContent = '正在计算七日资金预测与匹配歧义情景…';
    try {
      const qs = new URLSearchParams({ as_of: day, horizon_days: String(horizon) });
      if (partial) qs.set('partial_ar_amount', partial);
      const data = await workspaceAPI('/api/cashflow/forecast?' + qs);
      if (current()) renderAll(data);
    } catch (err) {
      if (!current()) return;
      clearView();
      status.dataset.error = 'true';
      status.textContent = err.message;
    } finally {
      if (current()) refreshBtn.disabled = false;
    }
  }

  $('asOf').addEventListener('input', clearView);
  document.addEventListener('sg:account-switch', event => {
    if (event.detail.phase === 'pending') enable(false);
    if (event.detail.phase === 'failed') refreshWorkspace();
  });
  refreshBtn.onclick = () => refresh();
  window.CashflowUI = { enable, refresh };
})();
