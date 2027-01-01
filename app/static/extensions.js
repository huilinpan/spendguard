// 企业 V4.1 扩展分析工作台面板：混合扫描件拆页分类（SG-18）、预算偏差预警（SG-19）、历史价格与异常交易线索（SG-20）。
(() => {
  if (localPreview) return;
  const panel = $('extensionsPanel');
  const splitInput = $('extSplitText'), splitBtn = $('extSplitBtn'), splitStatus = $('extSplitStatus'), splitBody = $('extSplitBody');
  const varDept = $('extVarDept'), varBtn = $('extVarBtn'), varStatus = $('extVarStatus'), varBody = $('extVarBody');
  const cluePayload = $('extCluePayload'), clueBtn = $('extClueBtn'), clueStatus = $('extClueStatus'), clueBody = $('extClueBody');
  let seq = 0;

  function textEl(tag, text, cls) {
    const el = document.createElement(tag);
    el.textContent = text;
    if (cls) el.className = cls;
    return el;
  }

  function clearView() {
    seq++;
    for (const el of [splitStatus, varStatus, clueStatus]) {
      el.textContent = '';
      el.dataset.error = 'false';
    }
    splitBody.replaceChildren();
    varBody.replaceChildren();
    clueBody.replaceChildren();
    splitBtn.disabled = false;
    varBtn.disabled = false;
    clueBtn.disabled = false;
  }

  function enable(on, reset = false) {
    if (!on || reset) {
      clearView();
      panel.open = false;
    }
    panel.hidden = !on;
  }

  async function runSplit() {
    if (panel.hidden || accountSwitchPending || splitBtn.disabled) return;
    const raw = (splitInput.value || '').trim();
    if (!raw) {
      splitStatus.dataset.error = 'true';
      splitStatus.textContent = '请先粘贴含 [[PAGE N]] 标记的混合扫描文本。';
      return;
    }
    const id = ++seq, epoch = identityEpoch;
    const current = () => id === seq && identityEpoch === epoch && !accountSwitchPending && !panel.hidden;
    splitBtn.disabled = true;
    splitStatus.textContent = '正在执行混合多页扫描件只读拆页分类与跨采购归组…';
    try {
      const data = await workspaceAPI('/api/ingest/split-pages', { filename: 'mixed_bundle.pdf', bundled_text: raw });
      if (!current()) return;
      splitBody.replaceChildren();
      splitStatus.dataset.error = (data.ambiguous_pages || []).length ? 'true' : 'false';
      splitStatus.textContent = '共 ' + data.total_pages + ' 页 · 识别 ' + (data.groups || []).length +
        ' 个采购组 · 歧义退避 ' + (data.ambiguous_pages || []).length +
        ' 页 · auto_approved=' + String(data.auto_approved) + '（识别与审批独立）';
      const gUl = document.createElement('ul');
      for (const g of data.groups || []) {
        gUl.append(textEl('li',
          g.group_id + ' [' + g.procurement_key + '] · 页码 ' + (g.all_pages || []).join(',') +
          ' · 五单齐全：' + (g.complete_five_docs ? '是' : '否（缺 ' + (g.missing_doc_types || []).join('/') + '）') +
          ((g.conflict_flags || []).length ? ' · 冲突：' + g.conflict_flags.join('；') : ''),
          g.needs_manual_review ? 'err' : ''));
      }
      splitBody.append(textEl('h4', '跨采购归组建议'), gUl);
      if ((data.unassigned_pages || []).length) {
        splitBody.append(textEl('p', '待人工分拣/歧义退避页码：' + data.unassigned_pages.join('、'), 'err'));
      }
    } catch (err) {
      if (!current()) return;
      splitStatus.dataset.error = 'true';
      splitStatus.textContent = err.message;
    } finally {
      if (current()) splitBtn.disabled = false;
    }
  }

  async function runVariance() {
    if (panel.hidden || accountSwitchPending || varBtn.disabled) return;
    const day = $('asOf').value;
    if (!day) {
      varStatus.dataset.error = 'true';
      varStatus.textContent = '请先选择审核日期。';
      return;
    }
    const id = ++seq, epoch = identityEpoch;
    const current = () => id === seq && identityEpoch === epoch && !accountSwitchPending && !panel.hidden;
    varBtn.disabled = true;
    varStatus.textContent = '正在计算预算执行偏差与期末超支预警…';
    try {
      const qs = new URLSearchParams({ as_of: day });
      const dept = (varDept.value || '').trim();
      if (dept) qs.set('department', dept);
      const data = await workspaceAPI('/api/budgets/variance?' + qs);
      if (!current()) return;
      varBody.replaceChildren();
      varStatus.dataset.error = (data.over_budget_count || data.warning_count) ? 'true' : 'false';
      varStatus.textContent = '截止 ' + data.as_of + ' · 超支 ' + data.over_budget_count +
        ' · 预警 ' + data.warning_count + ' · 关注 ' + data.watch_count + ' · 正常 ' + data.normal_count +
        '（read_only=' + String(data.read_only) + ' · 与合同额度独立核算）';
      const ul = document.createElement('ul');
      for (const l of data.lines || []) {
        const cls = (l.alert_level === 'over_budget' || l.alert_level === 'warning') ? 'err' : '';
        ul.append(textEl('li',
          '[' + l.alert_level + '] ' + l.budget_id + '（' + (l.department || l.project || l.scope_kind) +
          '）· 执行率 ' + l.utilization_ratio + ' vs 时间进度 ' + l.elapsed_ratio +
          ' · 进度偏差 ¥' + l.pace_variance_amount +
          ' · 期末预计超支 ¥' + (l.projected_overrun_amount ? l.projected_overrun_amount.amount : '0.00') +
          ((l.alert_reasons || []).length ? ' · ' + l.alert_reasons.join('；') : ''), cls));
      }
      varBody.append(ul);
    } catch (err) {
      if (!current()) return;
      varStatus.dataset.error = 'true';
      varStatus.textContent = err.message;
    } finally {
      if (current()) varBtn.disabled = false;
    }
  }

  async function runClues() {
    if (panel.hidden || accountSwitchPending || clueBtn.disabled) return;
    let parsed;
    try {
      parsed = JSON.parse(cluePayload.value || '{}');
    } catch (_) {
      clueStatus.dataset.error = 'true';
      clueStatus.textContent = '价格/交易线索 JSON 格式无效。';
      return;
    }
    const day = $('asOf').value || undefined;
    const id = ++seq, epoch = identityEpoch;
    const current = () => id === seq && identityEpoch === epoch && !accountSwitchPending && !panel.hidden;
    clueBtn.disabled = true;
    clueStatus.textContent = '正在执行历史价格波动与异常交易只读线索检测…';
    try {
      const body = { ...parsed };
      if (day && !body.as_of) body.as_of = day;
      const data = await workspaceAPI('/api/analytics/price-clues', body);
      if (!current()) return;
      clueBody.replaceChildren();
      clueStatus.dataset.error = data.high_count > 0 ? 'true' : 'false';
      clueStatus.textContent = '检出高危线索 ' + data.high_count + ' 条 · 关注线索 ' + data.warn_count +
        ' 条 · advisory_only=' + String(data.advisory_only) + '（仅调查提醒，不自动阻断付款）';
      const ul = document.createElement('ul');
      for (const f of data.findings || []) {
        ul.append(textEl('li',
          '[' + f.severity + '/' + f.kind + '] ' + f.supplier + (f.sku ? ' · ' + f.sku : '') +
          ' · 当前 ' + f.current_value + ' vs 基线 ' + f.baseline_value +
          ' · ' + f.explanation, f.severity === 'high' ? 'err' : ''));
      }
      clueBody.append((data.findings || []).length ? ul : textEl('p', '未检出价格异常或可疑交易线索。', 'note'));
    } catch (err) {
      if (!current()) return;
      clueStatus.dataset.error = 'true';
      clueStatus.textContent = err.message;
    } finally {
      if (current()) clueBtn.disabled = false;
    }
  }

  $('asOf').addEventListener('input', clearView);
  document.addEventListener('sg:account-switch', event => {
    if (event.detail.phase === 'pending') enable(false);
    if (event.detail.phase === 'failed') refreshWorkspace();
  });
  splitBtn.onclick = () => runSplit();
  varBtn.onclick = () => runVariance();
  clueBtn.onclick = () => runClues();
  window.ExtensionsUI = { enable, runSplit, runVariance, runClues };
})();
