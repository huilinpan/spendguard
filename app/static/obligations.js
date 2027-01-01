// 企业合同付款义务与补充协议管理（SG-05）。未确认建议仅作只读展示，不影响正式额度。
(() => {
  if (localPreview) return;
  const panel = $('obligationBook'), contractInput = $('obContractNo'), readBtn = $('obRead');
  const status = $('obStatus'), scheduleBox = $('obSchedule'), docsList = $('obDocs');
  const submitForm = $('obSubmit'), decisionForm = $('obDecision'), proposalSelect = $('obProposalId');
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
    scheduleBox.replaceChildren();
    docsList.replaceChildren();
    proposalSelect.replaceChildren();
    submitForm.reset();
    decisionForm.reset();
    submitForm.hidden = decisionForm.hidden = true;
    status.textContent = '';
    readBtn.disabled = contractInput.disabled = false;
  }

  function enable(on, reset = false) {
    if (!on || reset) {
      clearSelection();
      contractInput.value = '';
      panel.open = false;
    }
    panel.hidden = !on;
  }

  function show(data) {
    snapshot = data;
    const sch = data.schedule || {};
    const confirmed = (sch.confirmed_versions || []).join(' → ') || '尚无已确认版本';
    const total = sch.effective_total ? '生效合同额 ¥' + sch.effective_total : '未确定正式总额';
    const pendingCount = (sch.pending_versions || []).length;
    const futureCount = (sch.not_yet_effective_versions || []).length;
    status.textContent = data.contract_no + ' · 审核日 ' + data.as_of + ' · 版本 v' + data.version +
      ' · ' + confirmed + ' · ' + total +
      (pendingCount ? ' · 待确认建议 ' + pendingCount + ' 份' : '') +
      (futureCount ? ' · 未生效协议 ' + futureCount + ' 份' : '');
    status.dataset.error = 'false';

    scheduleBox.replaceChildren();
    const active = sch.active_obligations || [];
    if (active.length) {
      scheduleBox.append(textEl('h4', '已确认生效付款节点（正式额度依据）'));
      const list = document.createElement('ol');
      for (const n of active) {
        const ev = n.evidence || {};
        const loc = ev.page ? '第 ' + ev.page + ' 页 · ' + (ev.clause_no || '') : '缺页码';
        const line = n.node_id + ' · ' + n.label + ' · 来源 ' + n.source_doc_version +
          ' · 金额 ¥' + (n.amount || '—') + (n.ratio ? '（比例 ' + n.ratio + '）' : '') +
          ' · ' + loc + (ev.quote ? ' · 引文「' + ev.quote + '」' : '');
        const entry = textEl('li', line);
        const plan = n.monthly_plan;
        if (plan) {
          const detail = textEl('details','');
          detail.append(textEl('summary',plan.reliable ? '月度计划 · 截至当日到期 ¥'+plan.due_amount :
            plan.reason || '月付依据不足或超出合同，须人工复核'));
          for (const r of plan.rows) detail.append(textEl('p',r.due_on+' · 计划 ¥'+r.planned_amount+
            ' · 单期上限 '+(r.cap_amount ?? '未设')+' · 有效 ¥'+r.effective_amount+' · 来源 '+r.source_doc_version));
          entry.append(detail);
        }
        list.append(entry);
      }
      scheduleBox.append(list);
    } else {
      scheduleBox.append(textEl('p', '截至审核日尚无已确认生效的付款节点。', 'note'));
    }

    const diffs = sch.diffs || [];
    if (diffs.length) {
      scheduleBox.append(textEl('h4', '主合同与补充协议变更对照'));
      const list = document.createElement('ul');
      for (const d of diffs) {
        const detail = (d.field_changes || []).join('；');
        const line = d.node_id + '（' + (d.from_version || '新增') + ' → ' + d.to_version + '）：' + detail +
          (d.before_summary ? '｜改前：' + d.before_summary : '') +
          (d.after_summary ? '｜改后：' + d.after_summary : '');
        list.append(textEl('li', line));
      }
      scheduleBox.append(list);
    }

    const pendingDiffs = sch.pending_diffs || [];
    if (pendingDiffs.length) {
      scheduleBox.append(textEl('h4', '待人工确认变更（尚未生效，不影响正式额度）'));
      const list = document.createElement('ul');
      for (const d of pendingDiffs) {
        const line = d.node_id + '（建议 ' + d.to_version + '）：' + (d.field_changes || []).join('；') +
          (d.after_summary ? '｜建议值：' + d.after_summary : '');
        list.append(textEl('li', line));
      }
      scheduleBox.append(list);
    }

    const conflicts = sch.conflicts || [];
    if (conflicts.length) {
      scheduleBox.append(textEl('h4', '冲突与缺证事项（需人工核实）'));
      const list = document.createElement('ul');
      for (const c of conflicts) list.append(textEl('li', c.doc_version + ' · ' + c.message, 'err'));
      scheduleBox.append(list);
    }

    const warnings = sch.warnings || [];
    if (warnings.length) {
      const list = document.createElement('ul');
      for (const w of warnings) list.append(textEl('li', w, 'note'));
      scheduleBox.append(list);
    }

    docsList.replaceChildren();
    proposalSelect.replaceChildren();
    const stateLabel = {suggested: '待人工确认', confirmed: '已确认', revoked: '已撤销'};
    const roleLabel = {main: '主合同', supplement: '补充协议'};
    const actionable = [];
    for (const d of [...(data.documents || [])].reverse()) {
      const conf = d.confirmation
        ? ' · ' + d.confirmation.confirmed_on + ' · ' + d.confirmation.reviewer + ' · 凭据 ' + d.confirmation.reference
        : '';
      const issueText = d.issues && d.issues.length ? ' · 问题：' + d.issues.join('；') : '';
      const summary = 'v' + d.version + ' · ' + d.doc_version + '（' + (roleLabel[d.doc_role] || d.doc_role) + '）· ' +
        (stateLabel[d.status] || d.status) + ' · 生效 ' + d.effective_from +
        (d.effective_to ? ' 至 ' + d.effective_to : ' 起') +
        (d.total_amount ? ' · 总额 ¥' + d.total_amount : '') + conf + issueText;
      docsList.append(textEl('li', summary));
      if (d.status === 'suggested' || d.status === 'confirmed') {
        actionable.push(d);
        const opt = document.createElement('option');
        opt.value = d.proposal_id;
        opt.textContent = d.doc_version + '（' + (stateLabel[d.status] || d.status) + '）';
        proposalSelect.append(opt);
      }
    }
    submitForm.hidden = false;
    decisionForm.hidden = actionable.length === 0;
  }

  async function request(path, body) {
    if (panel.hidden || accountSwitchPending || readBtn.disabled) return;
    const id = ++seq, epoch = identityEpoch, day = $('asOf').value;
    const key = contractInput.value.trim();
    if (!key || !day) {
      status.textContent = '请先填写合同编号和审核日期。';
      return;
    }
    const current = () => id === seq && identityEpoch === epoch && !accountSwitchPending && !panel.hidden;
    readBtn.disabled = contractInput.disabled = true;
    submitForm.hidden = decisionForm.hidden = true;
    status.textContent = '正在核对合同付款义务…';
    try {
      const query = new URLSearchParams({contract_no: key, as_of: day});
      if (body) {
        if (!snapshot) throw Error('请先查询最新合同版本。');
        invalidate();
        const data = await workspaceAPI(path + '?' + new URLSearchParams({as_of: day}), {
          ...body, contract_no: key, version: snapshot.version,
        });
        if (!current()) return;
        submitForm.reset();
        decisionForm.reset();
        show(data);
        return;
      }
      const data = await workspaceAPI('/api/obligations?' + query);
      if (current()) show(data);
    } catch (err) {
      if (!current()) return;
      clearSelection();
      status.dataset.error = 'true';
      status.textContent = err.message + ' 请重新查询并核对最新版本。';
    } finally {
      if (current()) readBtn.disabled = contractInput.disabled = false;
    }
  }

  contractInput.addEventListener('input', clearSelection);
  $('asOf').addEventListener('input', clearSelection);
  document.addEventListener('sg:account-switch', event => {
    if (event.detail.phase === 'pending') enable(false);
    if (event.detail.phase === 'failed') refreshWorkspace();
  });
  readBtn.onclick = () => request('/api/obligations');
  submitForm.onsubmit = event => {
    event.preventDefault();
    const values = Object.fromEntries(new FormData(submitForm));
    if (!confirm('确认提交该合同/补充协议原文进行离线规则提取？结果默认处于待人工确认状态，不影响正式额度。')) return;
    const payload = {
      supplier: (values.supplier || '').trim(),
      doc_version: (values.doc_version || '').trim(),
      doc_role: values.doc_role || 'main',
      source_file: (values.source_file || 'contract.txt').trim(),
      source_text: values.source_text || '',
      signed_on: values.signed_on,
      effective_from: values.effective_from,
      effective_to: values.effective_to || null,
      total_amount: (values.total_amount || '').trim() || null,
      supersedes: (values.supersedes || '').trim() || null,
    };
    request('/api/obligations/extract', payload);
  };
  decisionForm.onsubmit = event => {
    event.preventDefault();
    const values = Object.fromEntries(new FormData(decisionForm));
    const verb = values.action === 'revoke' ? '撤销已确认版本' : '人工确认生效';
    if (!confirm('确认对该合同版本执行「' + verb + '」？操作将追加不可变审计版本。')) return;
    request('/api/obligations/confirm', {
      proposal_id: values.proposal_id,
      action: values.action,
      reviewer: (values.reviewer || '').trim(),
      reference: (values.reference || '').trim(),
      note: (values.note || '').trim(),
    });
  };
  window.ObligationUI = {enable};
})();
