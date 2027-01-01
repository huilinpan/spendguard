// 企业月末未达账项追责清单、跨期结转、只读凭证草稿与经营扩展边界面板（SG-17 · V4）。
(() => {
  if (localPreview) return;
  const panel = $('closingPanel'), periodInput = $('closePeriod');
  const refreshBtn = $('closeRefreshBtn'), status = $('closeStatus'), body = $('closeBody');
  let seq = 0;

  function textEl(tag, text, cls) {
    const el = document.createElement(tag);
    el.textContent = text;
    if (cls) el.className = cls;
    return el;
  }

  function clearView() {
    seq++;
    status.textContent = '';
    status.dataset.error = 'false';
    body.replaceChildren();
    refreshBtn.disabled = false;
  }

  function enable(on, reset = false) {
    if (!on || reset) {
      clearView();
      panel.open = false;
    }
    panel.hidden = !on;
  }

  const DISP_LABEL = {
    blocking_close: '阻断关账',
    needs_evidence: '待补证据',
    carry_forward_allowed: '允许跨期结转',
  };

  function renderClose(data) {
    body.replaceChildren();
    status.dataset.error = data.ready_for_close_review ? 'false' : 'true';
    status.textContent = '会计期间 ' + data.period + '（截止 ' + data.as_of + '）· ' +
      (data.ready_for_close_review ? '无阻断项，可进入月末复核' : '存在 ' + data.blocking_count + ' 项阻断关账事项') +
      ' · formal_close_executed=' + String(data.formal_close_executed) + '（仅只读核对与凭证草稿，不执行正式关账或过账）';

    const cards = document.createElement('div');
    cards.className = 'bookNumbers';
    for (const [k, v] of [
      ['阻断项数', String(data.blocking_count)],
      ['待补证据项', String(data.needs_evidence_count)],
      ['可跨期结转项', String(data.carry_forward_count)],
      ['未达银行流水', '¥' + (data.unmatched_bank_total ? data.unmatched_bank_total.amount : '0.00')],
      ['结转应收余额', '¥' + (data.carry_forward_ar_total ? data.carry_forward_ar_total.amount : '0.00')],
      ['结转应付余额', '¥' + (data.carry_forward_ap_total ? data.carry_forward_ap_total.amount : '0.00')],
    ]) {
      const box = document.createElement('div');
      box.append(k, textEl('strong', v));
      cards.append(box);
    }
    body.append(cards);

    // 1. 逐项追责清单
    const items = data.checklist || [];
    body.append(textEl('h4', '月末逐项追责清单（含允许跨期结转项）'));
    if (items.length) {
      const cUl = document.createElement('ul');
      for (const it of items) {
        const badge = DISP_LABEL[it.disposition] || it.disposition;
        const cls = it.disposition === 'blocking_close' ? 'err' : '';
        cUl.append(textEl('li',
          '[' + badge + '] ' + it.source_ref + ' · ' + it.counterparty +
          ' · ¥' + (it.amount ? it.amount.amount : '0.00') +
          ' · 责任人：' + it.owner_role +
          ' · 依赖：' + it.dependency +
          ' · 下一步：' + it.next_action, cls));
      }
      body.append(cUl);
    } else {
      body.append(textEl('p', '当期无未结追责或结转事项。', 'note'));
    }

    // 2. 借贷平衡只读凭证草稿
    const drafts = data.voucher_drafts || [];
    body.append(textEl('h4', '已确认核销只读凭证草稿（status=draft_only · posted=false）'));
    if (drafts.length) {
      const vUl = document.createElement('ul');
      for (const vd of drafts) {
        const linesText = (vd.lines || []).map(l =>
          (l.side === 'debit' ? '借 ' : '贷 ') + l.account_code + ' ' + l.account_name + ' ¥' + (l.amount ? l.amount.amount : '0.00')
        ).join(' ｜ ');
        vUl.append(textEl('li',
          vd.booked_on + ' · ' + vd.summary + ' · [' + vd.status + '/posted=' + String(vd.posted) + '] · ' + linesText));
      }
      body.append(vUl);
    } else {
      body.append(textEl('p', '当期尚无已确认且未冲销的核销凭证草稿。', 'note'));
    }

    // 3. 经营扩展边界（缺会计依据时诚实标无法计算）
    const metrics = data.management_metrics || [];
    body.append(textEl('h4', '经营扩展指标边界（缺会计依据显式标记无法计算）'));
    const mUl = document.createElement('ul');
    for (const m of metrics) {
      mUl.append(textEl('li',
        m.name + '（' + m.metric_id + '）· 状态：' +
        (m.status === 'uncomputable_missing_accounting_basis' ? '无法计算（缺会计依据）' : m.status) +
        ' · 数值：' + (m.value === null || m.value === undefined ? 'null' : String(m.value)) +
        ' · 缺失依据：' + (m.missing_dependencies || []).join('；')));
    }
    body.append(mUl);

    // 4. 上游依赖清单
    if ((data.dependency_checklist || []).length) {
      const dUl = document.createElement('ul');
      for (const d of data.dependency_checklist) dUl.append(textEl('li', d));
      body.append(textEl('h4', '正式月结前必需外部会计/税务依赖清单'), dUl);
    }
  }

  async function refresh() {
    if (panel.hidden || accountSwitchPending || refreshBtn.disabled) return;
    const day = $('asOf').value;
    const period = (periodInput.value || (day ? day.slice(0, 7) : '')).trim();
    if (!period) {
      status.dataset.error = 'true';
      status.textContent = '请先填写会计期间（YYYY-MM）或选择审核日期。';
      return;
    }
    const id = ++seq, epoch = identityEpoch;
    const current = () => id === seq && identityEpoch === epoch && !accountSwitchPending && !panel.hidden;
    refreshBtn.disabled = true;
    status.textContent = '正在汇总月末追责清单、凭证草稿与经营指标边界…';
    try {
      const qs = new URLSearchParams({ period });
      if (day) qs.set('as_of', day);
      const data = await workspaceAPI('/api/close/month-end?' + qs);
      if (current()) renderClose(data);
    } catch (err) {
      if (!current()) return;
      body.replaceChildren();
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
  window.ClosingUI = { enable, refresh };
})();
