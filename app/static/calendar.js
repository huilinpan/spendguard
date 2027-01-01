// 企业付款日历与待补事项面板（SG-07）。汇总合同节点、在途与已承诺支出、暂缓申请、账户风险与预算占用。
(() => {
  if (localPreview) return;
  const panel = $('calendarPanel'), readBtn = $('calendarRead'), daysInput = $('calendarDays');
  const status = $('calendarStatus'), body = $('calendarBody');
  let seq = 0;

  function textEl(tag, text, cls) {
    const el = document.createElement(tag);
    el.textContent = text;
    if (cls) el.className = cls;
    return el;
  }

  function clearView() {
    seq++;
    body.replaceChildren();
    status.textContent = '';
    readBtn.disabled = false;
  }

  function enable(on, reset = false) {
    if (!on || reset) {
      clearView();
      panel.open = false;
    }
    panel.hidden = !on;
  }

  function moneyText(obj) {
    return '¥' + (obj && obj.amount !== undefined ? obj.amount : '0.00');
  }

  function show(data) {
    status.textContent = '审核日 ' + data.as_of + ' · 即将到期窗口 ' + data.upcoming_days + ' 天 · ' +
      '已承诺支出 ' + moneyText(data.committed_outflow) + ' · 暂缓申请 ' + moneyText(data.held_amount) +
      '（不计入已承诺支出）';
    status.dataset.error = 'false';
    body.replaceChildren();

    const cards = document.createElement('div');
    cards.className = 'bookNumbers';
    const metrics = [
      ['已到期节点', moneyText(data.due_total)],
      ['即将到期节点', moneyText(data.upcoming_total)],
      ['账本已付', moneyText(data.paid_amount)],
      ['账本在途', moneyText(data.in_flight_amount)],
      ['已承诺支出', moneyText(data.committed_outflow)],
      ['暂缓申请（不计承诺）', moneyText(data.held_amount)],
    ];
    for (const [k, v] of metrics) {
      const box = document.createElement('div');
      box.append(k, textEl('strong', v));
      cards.append(box);
    }
    body.append(cards);

    function section(title, items, format, emptyMsg, cls) {
      body.append(textEl('h4', title + '（' + items.length + ' 项）'));
      if (!items.length) {
        body.append(textEl('p', emptyMsg, 'note'));
        return;
      }
      const ul = document.createElement('ul');
      for (const item of items) ul.append(textEl('li', format(item), cls));
      body.append(ul);
    }

    section('已到期与即将到期合同节点', [...(data.due_nodes || []), ...(data.upcoming_nodes || [])],
      n => (n.bucket === 'due' ? '[已到期] ' : '[即将到期] ') + n.contract_no + ' · ' + n.node_id + ' ' + n.label +
        ' · ' + moneyText(n.amount) + ' · 到期日 ' + (n.due_on || '待触发') +
        (n.page ? ' · 版本 ' + n.doc_version + ' 第 ' + n.page + ' 页' : ''),
      '当前无已到期或即将到期的合同付款节点。');

    section('暂缓申请（已排除出已承诺支出）', data.held_requests || [],
      h => h.contract_no + ' / ' + h.request_no + ' · 申请 ' + moneyText(h.requested_amount) +
        (h.overage_amount ? ' · 超出可用额度 ' + moneyText(h.overage_amount) : '') +
        (h.in_flight_amount ? ' · 在途 ' + moneyText(h.in_flight_amount) : '') +
        ' · 原因：' + (h.hold_reasons || []).join('；'),
      '当前无暂缓付款申请。', 'err');

    section('待补事项清单', data.todos || [],
      t => '[' + (t.priority === 'high' ? '高优先' : '关注') + '] ' + t.title + ' — ' + t.action_required,
      '当前无待补事项。');

    section('供应商账户风险', data.account_risks || [],
      r => '[' + (r.severity === 'high' ? '高风险' : '提示') + '] ' + r.supplier + ' · ' + r.detail,
      '当前未发现账户备案风险。');

    section('预算占用摘要（与合同额度独立核算）', data.budgets || [],
      b => b.label + ' · 总额 ' + moneyText(b.limit_amount) + ' · 预占 ' + moneyText(b.reserved_amount) +
        ' · 已承诺 ' + moneyText(b.committed_amount) + ' · 可用 ' + moneyText(b.available_amount),
      '尚未配置企业预算。');

    for (const note of data.notes || []) body.append(textEl('p', note, 'note'));
  }

  async function refresh() {
    if (panel.hidden || accountSwitchPending || readBtn.disabled) return;
    const id = ++seq, epoch = identityEpoch, day = $('asOf').value;
    const days = Number(daysInput.value || 14);
    if (!day) {
      status.textContent = '请先选择审核日期。';
      return;
    }
    const current = () => id === seq && identityEpoch === epoch && !accountSwitchPending && !panel.hidden;
    readBtn.disabled = true;
    status.textContent = '正在汇总付款日历与待补事项…';
    try {
      const qs = new URLSearchParams({as_of: day, upcoming_days: String(days)});
      const data = await workspaceAPI('/api/calendar?' + qs);
      if (current()) show(data);
    } catch (err) {
      if (!current()) return;
      clearView();
      status.dataset.error = 'true';
      status.textContent = err.message;
    } finally {
      if (current()) readBtn.disabled = false;
    }
  }

  $('asOf').addEventListener('input', clearView);
  document.addEventListener('sg:account-switch', event => {
    if (event.detail.phase === 'pending') enable(false);
    if (event.detail.phase === 'failed') refreshWorkspace();
  });
  readBtn.onclick = () => refresh();
  window.CalendarUI = {enable, refresh};
})();
