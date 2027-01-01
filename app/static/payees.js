// 企业收款备案。五单账户只在本次审核时按单独字段提交，不写入通用草稿。
(() => {
  if (localPreview) return;
  const book = $('payeeBook'), audit = $('payeeAudit'), supplier = $('payeeSupplier');
  const proposal = $('payeeProposal'), decision = $('payeeDecision'), read = $('payeeRead');
  const status = $('payeeStatus'), versions = $('payeeVersions');
  const documents = {contract: $('contractAccount'), payment_request: $('requestAccount')};
  const fields = [['bank_name','开户行',100],['account_name','户名',200],['account_no','合成账号（8–32 位）',32]];
  let snapshot = null, seq = 0;

  for (const group of [$('proposedAccount'), ...Object.values(documents)]) {
    for (const [name, title, max] of fields) {
      const label = document.createElement('label'), input = document.createElement('input');
      label.textContent = title;
      input.name = name;
      input.maxLength = max;
      input.autocomplete = 'off';
      input.required = group === $('proposedAccount');
      if (name === 'account_no') {
        input.type = 'password';
        input.inputMode = 'numeric';
        input.pattern = '[0-9]{8,32}';
        input.autocomplete = 'new-password';
      }
      label.append(input);
      group.append(label);
    }
  }

  function readAccount(group) {
    const values = {};
    for (const el of group.querySelectorAll('input')) values[el.name] = el.value.trim();
    if (!Object.values(values).some(Boolean)) return null;
    if (!Object.values(values).every(Boolean) || !/^[0-9]{8,32}$/.test(values.account_no)) {
      audit.open = true;
      throw Error('请补齐已填写的开户行、户名和 8–32 位合成账号。');
    }
    return values;
  }

  function clearDocument(kind) {
    for (const el of documents[kind].querySelectorAll('input')) el.value = '';
  }

  function clearSelection() {
    seq++;
    snapshot = null;
    versions.replaceChildren();
    proposal.reset();
    decision.reset();
    proposal.hidden = decision.hidden = true;
    status.textContent = '';
    read.disabled = supplier.disabled = false;
  }

  function enable(on, reset = false) {
    if (!on || reset) {
      clearSelection();
      supplier.value = '';
      for (const kind of Object.keys(documents)) clearDocument(kind);
      book.open = audit.open = false;
    }
    book.hidden = audit.hidden = !on;
  }

  function show(data) {
    snapshot = data;
    const active = data.effective_version ? '有效备案 v' + data.effective_version : '无有效备案';
    status.textContent = data.supplier + ' · ' + data.as_of + ' · ' + active;
    status.dataset.error = 'false';
    versions.replaceChildren();
    for (const r of [...data.records].reverse()) {
      const item = document.createElement('li');
      const state = {pending:'待审批',approved:'已批准',rejected:'已驳回'}[r.status];
      item.textContent = 'v' + r.version + ' · ' + r.masked + ' · ' + state +
        ' · ' + r.effective_from + ' 至 ' + (r.effective_to || '长期') +
        (r.contract_no ? ' · 合同 ' + r.contract_no + ' 变更自 v' + r.replaces : '') +
        (r.decided_on ? ' · ' + r.decided_on + ' · ' + r.reviewer + ' · 凭据 ' + r.reference : '');
      versions.append(item);
    }
    const pending = data.records.at(-1)?.status === 'pending';
    proposal.hidden = pending;
    decision.hidden = !pending;
  }

  async function submit(path, body) {
    if (book.hidden || accountSwitchPending || read.disabled) return;
    const id = ++seq, epoch = identityEpoch, day = $('asOf').value;
    const key = supplier.value.trim();
    if (!key || !day) {
      status.textContent = '请先填写供应商全称和审核日期。';
      return;
    }
    const current = () => id === seq && identityEpoch === epoch && !accountSwitchPending && !book.hidden;
    read.disabled = supplier.disabled = true;
    proposal.hidden = decision.hidden = true;
    status.textContent = '正在核对备案…';
    try {
      if (body) {
        if (!snapshot) throw Error('请先查询最新备案。');
        invalidate();
        await workspaceAPI(path, {...body, supplier:key, version:snapshot.version});
        if (!current()) return;
        proposal.reset();
        decision.reset();
      }
      const query = new URLSearchParams({supplier:key,as_of:day});
      const data = await workspaceAPI('/api/payees?' + query);
      if (current()) show(data);
    } catch (err) {
      if (!current()) return;
      clearSelection();
      status.dataset.error = 'true';
      status.textContent = err.message + ' 请重新查询并核对最新记录。';
    } finally {
      if (current()) read.disabled = supplier.disabled = false;
    }
  }

  supplier.addEventListener('input', clearSelection);
  $('asOf').addEventListener('input', clearSelection);
  audit.addEventListener('input', () => invalidate());
  document.addEventListener('sg:account-switch', event => {
    if (event.detail.phase === 'pending') enable(false);
    if (event.detail.phase === 'failed') refreshWorkspace();
  });
  read.onclick = () => submit('/api/payees');
  proposal.onsubmit = event => {
    event.preventDefault();
    const values = Object.fromEntries(new FormData(proposal));
    const {effective_from, effective_to, contract_no, account_no, account_name, bank_name} = values;
    if (!confirm('确认提交新的待审批备案？仅使用合成资料。')) return;
    submit('/api/payees', {effective_from, effective_to:effective_to || null,
      contract_no:contract_no.trim() || null, account:{account_no,account_name,bank_name}});
  };
  decision.onsubmit = event => {
    event.preventDefault();
    if (!confirm('已对照外部审批记录核实该账户、合同及审批结果？登记后将保留此版本。')) return;
    if (!snapshot?.records.at(-1)) return;
    submit('/api/payees/decision', {...Object.fromEntries(new FormData(decision)),
      proposal_id: snapshot.records.at(-1).proposal_id});
  };
  window.PayeeUI = {enable, clearDocument, documents() {
    if (audit.hidden) return undefined;
    const contract = readAccount(documents.contract), payment_request = readAccount(documents.payment_request);
    return contract || payment_request ? {contract, payment_request} : undefined;
  }};
})();
