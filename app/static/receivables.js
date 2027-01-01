// 企业应收账龄、争议工单、回款承诺与本地催收草稿面板（SG-11 · V2.2）。
(() => {
  if (localPreview) return;
  const panel = $('receivablesPanel'), refreshBtn = $('arRefreshBtn');
  const status = $('arStatus'), body = $('arBody');
  const draftForm = $('arDraftForm'), custSelect = $('arDraftCustomer');
  let seq = 0;
  let arVersion = 0;

  function textEl(tag, text, cls) {
    const el = document.createElement(tag);
    el.textContent = text;
    if (cls) el.className = cls;
    return el;
  }

  function clearView() {
    seq++;
    arVersion = 0;
    body.replaceChildren();
    custSelect.replaceChildren();
    draftForm.hidden = true;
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

  function m(obj) {
    return '¥' + (obj && obj.amount !== undefined ? obj.amount : '0.00');
  }

  function render(data) {
    arVersion = data.receivables_version || 0;
    status.dataset.error = 'false';
    status.textContent = '截止日 ' + data.as_of + ' · 真实未结应收 ' + m(data.total_remaining) +
      '（逾期 ' + m(data.total_overdue) + ' · 争议 ' + m(data.total_disputed) +
      ' · 客户承诺 ' + m(data.total_promised) + '，承诺不冲减真实应收）';
    body.replaceChildren();
    custSelect.replaceChildren();

    const cards = document.createElement('div');
    cards.className = 'bookNumbers';
    for (const [k, v] of [
      ['应收原额', m(data.total_original)],
      ['已核销回款', m(data.total_allocated)],
      ['真实剩余应收', m(data.total_remaining)],
      ['已逾期应收', m(data.total_overdue)],
      ['争议金额', m(data.total_disputed)],
      ['承诺回款（不冲应收）', m(data.total_promised)],
    ]) {
      const box = document.createElement('div');
      box.append(k, textEl('strong', v));
      cards.append(box);
    }
    body.append(cards);

    body.append(textEl('h4', '账龄分桶'));
    const bUl = document.createElement('ul');
    for (const b of data.buckets || []) {
      bUl.append(textEl('li', b.label + '：' + b.count + ' 笔 · 未结 ' + m(b.remaining_amount) + ' · 争议 ' + m(b.disputed_amount)));
    }
    body.append(bUl);

    body.append(textEl('h4', '客户应收与发票明细（' + (data.invoices || []).length + ' 张）'));
    if (!(data.invoices || []).length) {
      body.append(textEl('p', '当前暂无应收未结项。', 'note'));
    } else {
      const iUl = document.createElement('ul');
      for (const inv of data.invoices) {
        const tag = inv.settled ? '[已结清] ' : (inv.overdue_days > 0 ? '[逾期 ' + inv.overdue_days + ' 天] ' : '[未逾期] ');
        iUl.append(textEl('li',
          tag + inv.counterparty + ' · ' + inv.source_ref + ' · 原额 ' + m(inv.original_amount) +
          ' · 已收 ' + m(inv.allocated_amount) + ' · 真实未结 ' + m(inv.remaining_amount) +
          (inv.disputed_amount && inv.disputed_amount.amount !== '0.00' ? ' · 争议 ' + m(inv.disputed_amount) : '') +
          (inv.broken_promise ? ' · [承诺已违约]' : ''),
          inv.broken_promise || inv.overdue_days > 0 ? 'err' : ''));
      }
      body.append(iUl);
    }

    let unpaidCustomers = 0;
    for (const c of data.customers || []) {
      if (c.remaining_total && c.remaining_total.amount !== '0.00') {
        const opt = document.createElement('option');
        opt.value = c.counterparty;
        opt.textContent = c.counterparty + ' · 未结 ' + m(c.remaining_total);
        custSelect.append(opt);
        unpaidCustomers++;
      }
    }
    draftForm.hidden = unpaidCustomers === 0;

    const drafts = data.drafts || [];
    body.append(textEl('h4', '已保存本地催收草稿（' + drafts.length + ' 份 · 均未发送）'));
    if (drafts.length) {
      const dUl = document.createElement('ul');
      for (const dr of drafts) {
        dUl.append(textEl('li', '[本地草稿·未发送] ' + dr.subject + ' · 经办 ' + dr.author + ' · ' + dr.created_on));
      }
      body.append(dUl);
    }
  }

  async function refresh() {
    if (panel.hidden || accountSwitchPending || refreshBtn.disabled) return;
    const id = ++seq, epoch = identityEpoch, day = $('asOf').value;
    if (!day) {
      status.textContent = '请先选择审核日期。';
      return;
    }
    const current = () => id === seq && identityEpoch === epoch && !accountSwitchPending && !panel.hidden;
    refreshBtn.disabled = true;
    status.textContent = '正在汇总应收账龄与争议承诺…';
    try {
      const data = await workspaceAPI('/api/receivables/aging?as_of=' + encodeURIComponent(day));
      if (current()) render(data);
    } catch (err) {
      if (!current()) return;
      clearView();
      status.dataset.error = 'true';
      status.textContent = err.message;
    } finally {
      if (current()) refreshBtn.disabled = false;
    }
  }

  async function saveDraft() {
    if (panel.hidden || accountSwitchPending) return;
    const id = ++seq, epoch = identityEpoch, day = $('asOf').value;
    const current = () => id === seq && identityEpoch === epoch && !accountSwitchPending && !panel.hidden;
    const counterparty = custSelect.value;
    const author = $('arDraftAuthor').value.trim();
    const note = $('arDraftNote').value.trim();
    const customBody = $('arDraftBody').value;
    if (!counterparty || !author) {
      status.dataset.error = 'true';
      status.textContent = '请选择客户并填写经办人。';
      return;
    }
    status.dataset.error = 'false';
    status.textContent = '正在保存本地催收草稿（不发送）…';
    try {
      const data = await workspaceAPI('/api/receivables/drafts?as_of=' + encodeURIComponent(day), {
        version: arVersion, counterparty, as_of: day || null, author,
        custom_body: customBody.trim() || null, note,
      });
      if (current()) {
        render(data);
        status.textContent = '已保存本地催收草稿（sent=false，未发送至任何外部渠道）。';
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
  refreshBtn.onclick = () => refresh();
  draftForm.onsubmit = e => { e.preventDefault(); return saveDraft(); };
  window.ReceivablesUI = { enable, refresh };
})();
