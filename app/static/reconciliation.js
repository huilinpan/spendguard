// 企业应收应付未结项、银行流水导入及对账匹配候选人工确认面板（SG-08 & SG-09 · V2.1）。
(() => {
  if (localPreview) return;
  const panel = $('reconciliationPanel'), refreshBtn = $('reconRefresh');
  const status = $('reconStatus'), body = $('reconBody');
  const openForm = $('reconOpenItemForm'), bankForm = $('reconBankForm');
  const matchBtn = $('reconMatchBtn'), candBox = $('reconCandidates');
  const decideForm = $('reconDecideForm'), candSelect = $('reconCandSelect');
  const allocBtn = $('reconAllocRefresh'), allocBox = $('reconAllocBody');
  const revForm = $('reconReverseForm'), revSelect = $('reconRevSelect');
  const KIND_LABELS = {
    exact_1to1: '1:1 精确候选',
    same_amount_ambiguous: '同额异主/多候选歧义',
    split_1toN: '1:N 一对多拆分',
    combine_Nto1: 'N:1 多对一合并',
    partial_candidate: '部分核销候选',
  };
  const STATUS_LABELS = { pending: '待人工确认', confirmed: '已人工确认', rejected: '已人工拒绝' };
  let seq = 0;
  let openVersion = null;
  let bankVersion = null;
  let decisionVersion = 0;
  let allocVersion = 0;
  let openData = null;
  let bankData = null;
  let candData = null;
  let allocData = null;

  function textEl(tag, text, cls) {
    const el = document.createElement(tag);
    el.textContent = text;
    if (cls) el.className = cls;
    return el;
  }

  function clearView() {
    seq++;
    openVersion = null;
    bankVersion = null;
    decisionVersion = 0;
    allocVersion = 0;
    openData = null;
    bankData = null;
    candData = null;
    allocData = null;
    body.replaceChildren();
    candBox.replaceChildren();
    candSelect.replaceChildren();
    allocBox.replaceChildren();
    revSelect.replaceChildren();
    decideForm.hidden = true;
    revForm.hidden = true;
    status.textContent = '';
    status.dataset.error = 'false';
    refreshBtn.disabled = false;
    matchBtn.disabled = false;
    allocBtn.disabled = false;
  }

  function enable(on, reset = false) {
    if (!on || reset) {
      clearView();
      panel.open = false;
    }
    panel.hidden = !on;
  }

  function render() {
    body.replaceChildren();
    const o = openData || { version: 0, count: 0, payable_total: '0.00', receivable_total: '0.00', items: [] };
    const b = bankData || { version: 0, imported_count: 0, manual_review_count: 0, outflow_total: '0.00', inflow_total: '0.00', entries: [] };

    const cards = document.createElement('div');
    cards.className = 'bookNumbers';
    const metrics = [
      ['未结项总计', String(o.count) + ' 条（v' + o.version + '）'],
      ['应付未结总额', '¥' + o.payable_total],
      ['应收未结总额', '¥' + o.receivable_total],
      ['可对账银行流水', String(b.imported_count) + ' 条（v' + b.version + '）'],
      ['缺标识待人工核实', String(b.manual_review_count) + ' 条'],
      ['流水流出 / 流入', '¥' + b.outflow_total + ' / ¥' + b.inflow_total],
    ];
    for (const [k, v] of metrics) {
      const box = document.createElement('div');
      box.append(k, textEl('strong', v));
      cards.append(box);
    }
    body.append(cards);

    body.append(textEl('h4', '未结项明细（' + (o.items || []).length + ' 条）'));
    if (!(o.items || []).length) {
      body.append(textEl('p', '当前尚未导入未结项。', 'note'));
    } else {
      const ul = document.createElement('ul');
      for (const item of o.items) {
        const dir = item.direction === 'payable' ? '应付' : '应收';
        ul.append(textEl('li',
          '[' + dir + '] ' + item.source_type + '/' + item.source_ref + ' · ' + item.counterparty +
          ' · 原额 ¥' + item.original_amount + ' · 剩余 ¥' + item.remaining_amount +
          ' · 到期日 ' + item.due_on + (item.contract_no ? ' · 合同 ' + item.contract_no : '')));
      }
      body.append(ul);
    }

    body.append(textEl('h4', '银行流水明细（' + (b.entries || []).length + ' 条）'));
    if (!(b.entries || []).length) {
      body.append(textEl('p', '当前尚未导入银行流水。', 'note'));
    } else {
      const ul = document.createElement('ul');
      for (const entry of b.entries) {
        const dir = entry.direction === 'outflow' ? '支出' : '收入';
        const tag = entry.status === 'pending_identity' ? '[待人工核实·缺流水号] ' : '[已入账] ';
        const cls = entry.status === 'pending_identity' ? 'err' : '';
        ul.append(textEl('li',
          tag + entry.account_label + ' · 流水号 ' + (entry.bank_txn_id || '缺失') +
          ' · ' + dir + ' ¥' + entry.amount + ' · ' + entry.booked_on + ' · ' + entry.counterparty +
          (entry.review_reason ? ' · ' + entry.review_reason : ''), cls));
      }
      body.append(ul);
    }
  }

  function renderCandidates() {
    candBox.replaceChildren();
    candSelect.replaceChildren();
    if (!candData) {
      decideForm.hidden = true;
      return;
    }
    candBox.append(textEl('p',
      '匹配候选共 ' + candData.total_candidates + ' 条（待确认 ' + candData.pending_count +
      ' · 已确认 ' + candData.confirmed_count + ' · 已拒绝 ' + candData.rejected_count +
      ' · 歧义 ' + candData.ambiguous_count + ' · 决定版本 v' + candData.decision_version + '）', 'note'));
    const list = candData.candidates || [];
    if (!list.length) {
      candBox.append(textEl('p', '当前日期窗口内暂无可匹配候选。', 'note'));
      decideForm.hidden = true;
      return;
    }
    const ul = document.createElement('ul');
    let pendingCount = 0;
    for (const c of list) {
      const kindText = KIND_LABELS[c.kind] || c.kind;
      const stText = STATUS_LABELS[c.status] || c.status;
      const ambTag = c.ambiguity_flag ? ' [歧义·禁自动入账]' : '';
      const banks = (c.bank_summaries || []).map(x => (x.bank_txn_id || x.entry_id) + ' ¥' + x.amount).join(' + ');
      const items = (c.item_summaries || []).map(x => x.source_ref + '(' + x.counterparty + ') ¥' + x.original_amount).join(' + ');
      const line = '[' + stText + '] [' + kindText + ambTag + '] ' + c.candidate_id +
        ' · 流水 ' + banks + ' ⇄ 未结项 ' + items + ' · 分值 ' + c.score +
        ' · 说明：' + (c.reasons || []).join('；') +
        (c.decision_ref ? ' · 复核 ' + c.decision_by + '/' + c.decision_ref : '');
      ul.append(textEl('li', line, c.ambiguity_flag ? 'err' : ''));
      if (c.status === 'pending') {
        const opt = document.createElement('option');
        opt.value = c.candidate_id;
        opt.textContent = c.candidate_id + ' · ' + kindText + ' · ¥' + c.total_bank_amount;
        candSelect.append(opt);
        pendingCount++;
      }
    }
    candBox.append(ul);
    decideForm.hidden = pendingCount === 0;
  }

  function renderAllocations() {
    allocBox.replaceChildren();
    revSelect.replaceChildren();
    if (!allocData) {
      revForm.hidden = true;
      return;
    }
    allocBox.append(textEl('p',
      '核销台账 v' + allocData.version + ' · 有效核销 ' + allocData.active_count +
      ' 条 · 反向冲销 ' + allocData.reversal_count + ' 条（原交易永久保留）', 'note'));
    const list = allocData.allocations || [];
    if (!list.length) {
      allocBox.append(textEl('p', '当前尚无核销或冲销记录。', 'note'));
      revForm.hidden = true;
      return;
    }
    const ul = document.createElement('ul');
    let activeCount = 0;
    for (const a of list) {
      const tag = a.kind === 'reverse'
        ? '[反向冲销 → ' + a.reverses_allocation_id + '] '
        : (a.is_reversed ? '[已冲销·保留原记录] ' : '[有效核销] ');
      ul.append(textEl('li',
        tag + a.allocation_id + ' · 流水 ' + a.bank_entry_id + ' ⇄ 未结项 ' + a.open_item_id +
        ' · ¥' + a.amount + ' · 复核 ' + a.reviewer + '/' + a.reference +
        (a.evidence_note ? ' · ' + a.evidence_note : ''),
        a.kind === 'reverse' ? 'err' : ''));
      if (a.kind === 'allocate' && !a.is_reversed) {
        const opt = document.createElement('option');
        opt.value = a.allocation_id;
        opt.textContent = a.allocation_id + ' · ¥' + a.amount + ' (' + a.open_item_id + ')';
        revSelect.append(opt);
        activeCount++;
      }
    }
    allocBox.append(ul);
    revForm.hidden = activeCount === 0;
  }

  async function loadAllocations() {
    if (panel.hidden || accountSwitchPending || allocBtn.disabled) return;
    const id = ++seq, epoch = identityEpoch;
    const current = () => id === seq && identityEpoch === epoch && !accountSwitchPending && !panel.hidden;
    allocBtn.disabled = true;
    status.dataset.error = 'false';
    status.textContent = '正在加载核销与冲销台账…';
    try {
      const data = await workspaceAPI('/api/reconciliation/allocations');
      if (!current()) return;
      allocData = data;
      allocVersion = data.version;
      status.textContent = '已加载核销台账 v' + data.version + '（有效 ' + data.active_count + ' 条，冲销 ' + data.reversal_count + ' 条）。';
      renderAllocations();
    } catch (err) {
      if (!current()) return;
      status.dataset.error = 'true';
      status.textContent = err.message;
    } finally {
      if (current()) allocBtn.disabled = false;
    }
  }

  async function submitReversal() {
    if (panel.hidden || accountSwitchPending) return;
    const id = ++seq, epoch = identityEpoch;
    const current = () => id === seq && identityEpoch === epoch && !accountSwitchPending && !panel.hidden;
    const allocationId = revSelect.value;
    const reviewer = $('reconRevReviewer').value.trim();
    const reference = $('reconRevRef').value.trim();
    const evidenceNote = $('reconRevNote').value.trim();
    if (!allocationId || !reviewer || !reference || !evidenceNote) {
      status.dataset.error = 'true';
      status.textContent = '请填写冲销目标、复核人、凭据号及依据说明。';
      return;
    }
    status.dataset.error = 'false';
    status.textContent = '正在追加反向冲销记录…';
    try {
      const data = await workspaceAPI('/api/reconciliation/allocations/reverse', {
        version: allocVersion, allocation_id: allocationId,
        reviewer, reference, evidence_note: evidenceNote,
      });
      if (!current()) return;
      allocData = data;
      allocVersion = data.version;
      status.textContent = '已完成反向冲销（保留原记录 ' + allocationId + '，版本 v' + data.version + '）。';
      renderAllocations();
    } catch (err) {
      if (!current()) return;
      status.dataset.error = 'true';
      status.textContent = err.message;
    }
  }

  async function refresh() {
    if (panel.hidden || accountSwitchPending || refreshBtn.disabled) return;
    const id = ++seq, epoch = identityEpoch;
    const current = () => id === seq && identityEpoch === epoch && !accountSwitchPending && !panel.hidden;
    refreshBtn.disabled = true;
    status.textContent = '正在加载未结项与银行流水…';
    status.dataset.error = 'false';
    try {
      const [o, b] = await Promise.all([
        workspaceAPI('/api/open-items'),
        workspaceAPI('/api/bank-entries'),
      ]);
      if (!current()) return;
      openData = o;
      bankData = b;
      openVersion = o.version;
      bankVersion = b.version;
      status.textContent = '已加载未结项 ' + o.count + ' 条、银行流水 ' +
        (b.imported_count + b.manual_review_count) + ' 条（其中待核实 ' + b.manual_review_count + ' 条）。';
      render();
    } catch (err) {
      if (!current()) return;
      clearView();
      status.dataset.error = 'true';
      status.textContent = err.message;
    } finally {
      if (current()) refreshBtn.disabled = false;
    }
  }

  async function loadCandidates() {
    if (panel.hidden || accountSwitchPending || matchBtn.disabled) return;
    const id = ++seq, epoch = identityEpoch;
    const current = () => id === seq && identityEpoch === epoch && !accountSwitchPending && !panel.hidden;
    const days = Number($('reconWindowDays').value || 30);
    matchBtn.disabled = true;
    status.dataset.error = 'false';
    status.textContent = '正在生成确定性对账候选（绝不自动入账）…';
    try {
      const data = await workspaceAPI('/api/reconciliation/candidates?window_days=' + encodeURIComponent(String(days)));
      if (!current()) return;
      candData = data;
      decisionVersion = data.decision_version;
      status.textContent = '已生成 ' + data.total_candidates + ' 条对账候选（歧义 ' + data.ambiguous_count + ' 条），均待人工核实。';
      renderCandidates();
    } catch (err) {
      if (!current()) return;
      status.dataset.error = 'true';
      status.textContent = err.message;
    } finally {
      if (current()) matchBtn.disabled = false;
    }
  }

  async function submitDecision() {
    if (panel.hidden || accountSwitchPending) return;
    const id = ++seq, epoch = identityEpoch;
    const current = () => id === seq && identityEpoch === epoch && !accountSwitchPending && !panel.hidden;
    const candidateId = candSelect.value;
    const action = $('reconCandAction').value;
    const reviewer = $('reconReviewer').value.trim();
    const reference = $('reconReference').value.trim();
    const note = $('reconNote').value.trim();
    const days = Number($('reconWindowDays').value || 30);
    if (!candidateId || !reviewer || !reference) {
      status.dataset.error = 'true';
      status.textContent = '请选择候选并填写复核人代号与审批凭据号。';
      return;
    }
    status.dataset.error = 'false';
    status.textContent = '正在提交人工决定…';
    try {
      const payload = {
        version: decisionVersion,
        candidate_id: candidateId,
        action,
        reviewer,
        reference,
        note,
      };
      const data = await workspaceAPI('/api/reconciliation/decide?window_days=' + encodeURIComponent(String(days)), payload);
      if (!current()) return;
      candData = data;
      decisionVersion = data.decision_version;
      status.textContent = '已记录人工' + (action === 'confirm' ? '确认' : '拒绝') +
        '（候选 ' + candidateId + '，版本 v' + data.decision_version + '）。';
      renderCandidates();
    } catch (err) {
      if (!current()) return;
      status.dataset.error = 'true';
      status.textContent = err.message;
    }
  }

  async function submitImport(kind, preview = false) {
    if (panel.hidden || accountSwitchPending) return;
    const id = ++seq, epoch = identityEpoch;
    const current = () => id === seq && identityEpoch === epoch && !accountSwitchPending && !panel.hidden;
    const isBank = kind === 'bank';
    const batchId = $(isBank ? 'reconBankBatch' : 'reconOpenBatch').value.trim();
    const csvText = $(isBank ? 'reconBankCsv' : 'reconOpenCsv').value;
    if (!batchId || !csvText.trim()) {
      status.dataset.error = 'true';
      status.textContent = '请填写批次号并粘贴 CSV 内容。';
      return;
    }
    status.dataset.error = 'false';
    status.textContent = isBank ? '正在导入银行流水…' : '正在导入未结项…';
    try {
      const payload = { batch_id: batchId, csv_text: csvText };
      if (isBank && bankVersion !== null) payload.version = bankVersion;
      if (!isBank && openVersion !== null) payload.version = openVersion;
      const base = isBank ? '/api/bank-entries/' : '/api/open-items/';
      const res = await workspaceAPI(base + (preview ? 'preview' : 'import'), payload);
      if (!current()) return;
      if (preview) {
        if (isBank) bankVersion = res.version;
        else openVersion = res.version;
        status.textContent = '预检通过，未保存 · v' + res.version + ' · 可新增 ' + res.would_import +
          ' 条，重复 ' + res.duplicate_count + ' 条，待核实 ' + res.manual_review_count + ' 条。提交时重新校验。';
        return;
      }
      if (isBank) {
        bankData = res;
        bankVersion = res.version;
      } else {
        openData = res;
        openVersion = res.version;
      }
      const s = res.summary || {};
      status.textContent = (isBank ? '银行流水导入完成：' : '未结项导入完成：') +
        '新增 ' + (s.imported_count || 0) + ' 条，重复跳过 ' + (s.duplicate_count || 0) +
        ' 条，转人工核实 ' + (s.manual_review_count || 0) + ' 条（版本 v' + res.version + '）。';
      render();
    } catch (err) {
      if (!current()) return;
      status.dataset.error = 'true';
      status.textContent = err.message;
    }
  }

  document.addEventListener('sg:account-switch', event => {
    if (event.detail.phase === 'pending') enable(false);
    if (event.detail.phase === 'failed') refreshWorkspace();
  });
  refreshBtn.onclick = () => refresh();
  matchBtn.onclick = () => loadCandidates();
  allocBtn.onclick = () => loadAllocations();
  $('preflightOpen').onclick = () => submitImport('open', true);
  $('preflightBank').onclick = () => submitImport('bank', true);
  openForm.onsubmit = e => { e.preventDefault(); return submitImport('open'); };
  bankForm.onsubmit = e => { e.preventDefault(); return submitImport('bank'); };
  decideForm.onsubmit = e => { e.preventDefault(); return submitDecision(); };
  revForm.onsubmit = e => { e.preventDefault(); return submitReversal(); };
  window.ReconciliationUI = { enable, refresh, loadCandidates, loadAllocations };
})();
