// SG-37..41 受控财务助手工作台：制度库检索、财务主管问答简报、主动风险待办、资金调度比较、多智能体协同复核与接管。
// 零 innerHTML、服务端五岗权限显隐分离、绝不自动转账/外发消息、账户切换立即清空隔离。
(() => {
  if (document.body.dataset.preview) return;
  const el = id => document.getElementById(id);
  const panel = el('assistantPanel'), modeEl = el('asMode'), statusEl = el('asStatus'), bodyEl = el('asBody');
  const queryEl = el('asQuery'), asOfEl = el('asAsOf'), runBtn = el('asRun'), actionBtn = el('asAction');
  const node = (tag, text, cls) => {
    const n = document.createElement(tag);
    if (text !== undefined) n.textContent = text;
    if (cls) n.className = cls;
    return n;
  };
  let info = null, seq = 0, busy = false;
  const isCurrent = n => n === seq && info && !panel.hidden && !accountSwitchPending;
  const canSubmit = () => info && ['operator', 'solo'].includes(info.role);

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

  const tools = el('asTools');
  const canApprove = () => ['approver', 'solo'].includes(info.role);
  const canManage = () => ['admin', 'solo'].includes(info.role);
  const actor = () => info.actor || 'solo';

  function clearTools() {
    tools.replaceChildren();
    tools.hidden = true;
  }

  function field(name, title, type = 'text', value = '') {
    const label = node('label', title);
    const choices = Array.isArray(type);
    const control = node(choices || type === 'select' ? 'select' : type === 'textarea' ? 'textarea' : 'input');
    control.name = name;
    control.autocomplete = 'off';
    if (choices) {
      for (const [id, text] of type) {
        const opt = node('option', text);
        opt.value = id;
        control.append(opt);
      }
    } else if (type === 'select') control.value = '';
    else if (type !== 'textarea') control.type = type;
    else control.rows = 5;
    control.value = choices ? type[0][0] : value;
    label.append(control);
    tools.append(label);
    tools.hidden = false;
    return control;
  }

  function operation(title, task) {
    const btn = node('button', title);
    btn.type = 'button';
    const n = seq;
    btn.onclick = async () => {
      if (busy || !isCurrent(n)) return;
      busy = btn.disabled = true;
      try { await task(n); }
      catch (err) {
        if (isCurrent(n)) { statusEl.dataset.error = 'true'; statusEl.textContent = err.message; }
      } finally {
        if (isCurrent(n)) busy = btn.disabled = false;
      }
    };
    tools.append(btn);
    return btn;
  }

  async function record(n, path, body, message) {
    const result = await workspaceAPI(path, body);
    if (!isCurrent(n)) return;
    busy = false;
    if (modeEl.value === 'policy') queryEl.value = '';
    await runPrimary();
    if (isCurrent(n + 1)) statusEl.textContent = message + ' · ' + statusEl.textContent;
    return result;
  }

  function policyTools(docs, day) {
    if (!canManage()) return;
    const id = field('doc_id', '制度编号'), title = field('title', '制度名称');
    const revision = field('doc_version', '本次版本'), prior = field('supersedes_version', '承接旧版（可选）');
    const start = field('effective_from', '生效日', 'date', day);
    const end = field('effective_to', '失效日（可选）', 'date');
    const visibility = field('allowed_roles', '查阅范围', [
      ['admin', '仅管理岗'], ['admin,approver,auditor', '管理、审批、审计'],
      ['admin,operator,approver,cashier,auditor,solo', '全企业']]);
    const text = field('source_text', '原文（含页码）', 'textarea');
    text.placeholder = '[[PAGE 1]]\n1.1 制度原文';
    const ref = field('reference', '发布凭据号');
    operation('发布制度新版本', n => record(n, '/api/policies/docs', {
      version: docs.version, doc_id: id.value, title: title.value, doc_version: revision.value,
      supersedes_version: prior.value || null, effective_from: start.value, effective_to: end.value || null,
      source_text: text.value, allowed_roles: visibility.value.split(','), reference: ref.value, operator: actor(),
    }, '制度已发布'));
  }

  function alertTools(result) {
    if (!canSubmit()) return;
    const choices = [];
    for (const a of result.alerts) {
      const allow = a.status === 'closed' ? [['reopen', '重开']] : a.status === 'open'
        ? [['claim', '认领'], ['close', '关闭']] : a.assignee === actor() ? [['close', '关闭']] : [];
      for (const [id, label] of allow) choices.push([id + ':' + a.alert_id, label + ' · ' + a.title + ' · ' + a.alert_id]);
    }
    if (!choices.length) return;
    const which = field('alert', '选择待办与操作', choices);
    const basis = field('evidence_note', '关闭或重开依据'), ref = field('reference', '处理凭据号');
    operation('更新站内待办', n => {
      const action = which.value.split(':')[0];
      return record(n, '/api/alerts/action', { version: result.version, action,
        alert_id: which.value.slice(action.length + 1), operator: actor(), reference: ref.value,
        evidence_note: basis.value }, '待办已更新');
    });
  }

  function collabTools(result, day) {
    if (canSubmit()) {
      const ref = field('case_ref', '合成案例编号'), amount = field('amount', '申请金额（元）');
      const rule = field('rule', '规则结论', [['manual_review', '人工复核'], ['block', '拦截'], ['pass', '通过']]);
      const evidence = field('source_evidence_ref', '原始凭据索引'), discrepancy = field('discrepancy', '源单差异（可选）');
      operation('发起离线复核', n => record(n, '/api/collab-review/run', {
        case_ref: ref.value, as_of: day, rule_disposition: rule.value, requested_amount: amount.value,
        source_evidence_ref: evidence.value, source_discrepancy: discrepancy.value || null,
        needs_recheck: Boolean(discrepancy.value),
      }, '复核结果已归档'));
    }
    const pending = result.reviews.filter(r => !r.human_taken_over);
    if (!canApprove() || !pending.length) return;
    const which = field('review_id', '待接管记录', pending.map(r => [r.review_id, r.case_ref + ' · v' + r.version + ' · ' + r.review_id]));
    const decision = field('decision', '人工裁决', [['hold_manual', '暂缓'], ['reject_manual', '拒绝'], ['approve_manual', '人工通过']]);
    const note = field('note', '裁决依据'), ref = field('reference', '接管凭据号');
    operation('接管并永久锁定裁决', n => {
      const r = pending.find(item => item.review_id === which.value);
      return record(n, '/api/collab-review/takeover', { review_id: r.review_id, version: r.version,
        final_disposition: decision.value, note: note.value, reviewer: actor(), reference: ref.value }, '已接管锁定');
    });
  }

  function planTools(result, day) {
    const scenario = field('scenario', '合成调度场景（JSON，人民币金额使用字符串）', 'textarea',
      JSON.stringify({ as_of: day, horizon_end: day, account_opening_balances: { A: '100.00', B: '200.00' },
        min_account_buffer: '10.00', transfer_fee_per_tx: '1.00', obligations: [
          { obligation_id: 'W1', label: '合成工资', account_label: 'A', category: 'payroll',
            amount: '150.00', original_due_on: day, negotiable: false }], inflows: [] }, null, 2));
    scenario.rows = 10;
    let last = null;
    operation('只读比较方案', async n => {
      const raw = scenario.value;
      last = null;
      if (confirm) confirm.hidden = true;
      bodyEl.replaceChildren();
      if (which) which.replaceChildren();
      let input;
      try { input = JSON.parse(raw); } catch { throw new Error('场景 JSON 格式有误，请检查引号与逗号'); }
      const comp = await workspaceAPI('/api/treasury/plans/compare', input);
      if (!isCurrent(n) || raw !== scenario.value) return;
      const plans = [comp.baseline, ...comp.candidates];
      bodyEl.replaceChildren();
      statusEl.dataset.error = comp.recommended_plan_id ? 'false' : 'true';
      statusEl.textContent = comp.recommended_plan_id ? '建议方案 ' + comp.recommended_plan_id + ' · 未转账' : '没有可行方案，请核对以下冲突';
      table('方案比较（元）', ['方案', '可行', '最低余额', '单户最低', '最大缺口', '费用', '期末'],
        plans.map(p => [p.name, p.feasible ? '是' : '否', p.min_consolidated_balance.amount,
          p.min_account_balance.amount, p.total_gap.amount, p.total_cost.amount, p.ending_balance.amount]));
      for (const p of plans) {
        table(p.name, ['日期', '分户余额', '合计', '缺口'], p.daily_series.map(d => [d.day,
          Object.entries(d.account_balances).map(([k, v]) => k + ' ' + v).join(' / '), d.total_balance.amount, d.daily_gap.amount]));
        for (const text of [...p.assumptions, ...p.transfer_suggestions.map(t => t.from_account_label + ' → ' + t.to_account_label + ' · ' + t.reason),
          ...p.schedule_moves.map(s => s.label + ' → ' + s.to_date + ' · ' + s.reason), ...p.conflicts]) bodyEl.append(node('p', text, 'note'));
      }
      if (confirm && comp.recommended_plan_id) {
        which.replaceChildren();
        for (const p of plans.filter(p => p.feasible)) {
          const option = node('option', p.name);
          option.value = p.plan_id;
          which.append(option);
        }
        which.value = comp.recommended_plan_id;
        last = { raw, input };
        confirm.hidden = false;
      }
    });
    let which, confirm;
    if (canApprove()) {
      which = field('plan_id', '比较后选择可行方案', 'select');
      const ref = field('reference', '确认凭据号'), note = field('note', '复核说明');
      confirm = operation('仅记录确认，不转账', n => {
        if (!last || scenario.value !== last.raw) throw new Error('场景已修改，请重新比较');
        return record(n, '/api/treasury/plans/confirm', { version: result.version, plan_id: which.value,
          scenario: last.input, reviewer: actor(), reference: ref.value, note: note.value }, '已留痕，未转账');
      });
      confirm.hidden = true;
    }
    scenario.oninput = () => {
      last = null;
      if (confirm) confirm.hidden = true;
      if (which) which.replaceChildren();
      bodyEl.replaceChildren();
      statusEl.textContent = '场景已更改，请重新比较';
    };
  }

  function syncControls() {
    const m = modeEl.value;
    queryEl.disabled = !['policy', 'qa'].includes(m);
    actionBtn.hidden = !(canSubmit() && (m === 'alerts' || m === 'qa'));
    actionBtn.textContent = m === 'alerts' ? '扫描并创建站内待办（不外发）' : '保存为可编辑简报草稿';
    queryEl.placeholder = m === 'policy' && canManage() ? '留空查询以发布制度' : '制度关键词或主管问题';
    runBtn.textContent = {
      policy: '按岗位与生效日检索制度',
      qa: '发起受控主管问答',
      alerts: '刷新站内风险待办',
      plan: '载入调度测算与确认记录',
      collab: '查看协同复核与人工接管',
    }[m];
  }

  function clear() {
    seq++;
    info = null;
    busy = false;
    panel.open = false;
    panel.hidden = true;
    statusEl.textContent = '';
    statusEl.dataset.error = 'false';
    bodyEl.replaceChildren();
    actionBtn.hidden = true;
    clearTools();
    queryEl.value = asOfEl.value = '';
  }

  async function runPrimary() {
    if (busy || !info || panel.hidden || accountSwitchPending) return;
    const n = ++seq, m = modeEl.value, day = asOfEl.value || info.audit_day;
    const q = queryEl.value.trim();
    clearTools();
    busy = true;
    statusEl.textContent = '正在加载受控助手结果…';
    bodyEl.replaceChildren();
    try {
      if (m === 'policy') {
        if (!q) {
          const docs = await workspaceAPI('/api/policies/docs');
          if (!isCurrent(n)) return;
          statusEl.dataset.error = 'false';
          statusEl.textContent = '当前岗位（' + docs.role + '）可见制度 ' + docs.documents.length + ' 份，受限拦截 ' + docs.restricted_count + ' 份';
          policyTools(docs, day);
          table('本企业授权制度文档', ['编号', '名称', '版本', '生效日', '允许岗位', '条款数'],
            docs.documents.map(d => [d.doc_id, d.title, d.doc_version, d.effective_from, d.allowed_roles.join('/'), d.clauses.length]));
        } else {
          const res = await workspaceAPI('/api/policies/search?query=' + encodeURIComponent(q) + '&as_of=' + encodeURIComponent(day));
          if (!isCurrent(n)) return;
          statusEl.dataset.error = res.missing_basis || res.conflicts.length ? 'true' : 'false';
          statusEl.textContent = res.notice;
          table('授权制度条款命中', ['制度', '版本', '条款号', '页码', '原文引文', 'SHA256 前8位'],
            res.hits.map(h => [h.doc_id, h.doc_version, h.clause_no, 'P' + h.page, h.quote, h.quote_sha256.slice(0, 8)]));
          if (res.conflicts.length) {
            table('新旧版本冲突与覆盖对照', ['制度', '冲突类型', '旧版 -> 新版', '说明'],
              res.conflicts.map(c => [c.doc_id, c.kind, c.old_version + ' -> ' + c.new_version, c.explanation]));
          }
        }
      } else if (m === 'qa') {
        const res = await workspaceAPI('/api/assistant/executive-qa', {
          question: q || '请汇总当前可用资金、预算偏差与逾期应收',
          as_of: day,
          horizon_days: 7,
        });
        if (!isCurrent(n)) return;
        statusEl.dataset.error = res.refused ? 'true' : 'false';
        statusEl.textContent = (res.refused ? '[已拒绝无法核验请求] ' : '[授权指标已核验] ') + res.answer_summary;
        table('可回查授权指标引用', ['指标', '数值', '来源接口', '复算索引'],
          (res.metric_citations || []).map(c => [c.label, c.value, c.source_service, c.recomputable_ref]));
        if (res.policy_citations?.length) table('制度依据', ['制度', '版本', '条款', '页码', '原文'],
          res.policy_citations.map(c => [c.doc_id, c.doc_version, c.clause_no, c.page, c.quote]));
      } else if (m === 'alerts') {
        const res = await workspaceAPI('/api/alerts');
        if (!isCurrent(n)) return;
        statusEl.dataset.error = res.open_count > 0 ? 'true' : 'false';
        statusEl.textContent = '站内风险待办（不外发消息）：待认领 ' + res.open_count + ' · 处理中 ' + res.claimed_count + ' · 已关闭 ' + res.closed_count;
        alertTools(res);
        table('站内风险跟进待办', ['待办ID', '类别', '级别', '标题', '状态', '处理人', '证据引用'],
          res.alerts.map(a => [a.alert_id, a.category, a.severity, a.title, a.status, a.assignee || '未认领', a.evidence_ref]));
      } else if (m === 'plan') {
        const res = await workspaceAPI('/api/treasury/plans/confirmations');
        if (!isCurrent(n)) return;
        statusEl.dataset.error = 'false';
        statusEl.textContent = '资金调度人工确认留痕 ' + res.confirmations.length + ' 条 · auto_transfer_triggered=' + String(res.auto_transfer_triggered);
        planTools(res, day);
        table('已确认资金调度方案（绝不自动转账）', ['确认ID', '方案ID', '规划窗口', '复核人', '凭据号', '锁定位移'],
          res.confirmations.map(c => [c.confirmation_id, c.plan_id, c.as_of + ' ~ ' + c.horizon_end, c.reviewer, c.reference, String(c.confirmed_plan_summary?.locked_items_moved ?? 0)]));
      } else {
        const res = await workspaceAPI('/api/collab-review');
        if (!isCurrent(n)) return;
        statusEl.dataset.error = 'false';
        statusEl.textContent = '多智能体协同复核记录 ' + res.count + ' 条（三角色最小权限、补查上限 1 次、人工接管防覆盖）';
        collabTools(res, day);
        table('协同复核与人工接管台账', ['复核ID', '案例', '版本', '状态', '补查次数', '人工接管', '拦截迟到数', '最终结论'],
          res.reviews.map(r => [r.review_id, r.case_ref, 'v' + r.version, r.status, r.recheck_count + '/1',
            r.human_taken_over ? '已接管(' + r.human_reviewer + ')' : '否', (r.late_attempts_blocked || []).length, r.final_disposition]));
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

  async function runAction() {
    if (busy || !canSubmit() || accountSwitchPending || panel.hidden) return;
    const n = ++seq, m = modeEl.value, day = asOfEl.value || info.audit_day;
    busy = true;
    try {
      if (m === 'alerts') {
        const r = await workspaceAPI('/api/alerts/scan', {
          as_of: day, horizon_days: 7, min_cash_threshold: '50000.00',
          operator: info.actor || 'solo', reference: 'SCAN-' + Date.now(),
        });
        if (!isCurrent(n)) return;
        statusEl.dataset.error = 'false';
        statusEl.textContent = '站内扫描完成：新建 ' + r.created_count + ' 条，去重跳过 ' + r.skipped_duplicates + ' 条（external_message_sent=false）';
      } else if (m === 'qa') {
        const r = await workspaceAPI('/api/assistant/briefings', {
          period: day.slice(0, 7), as_of: day, horizon_days: 7,
          title: queryEl.value.trim(), editor_note: '工作台生成可编辑草稿',
          author: info.actor || 'solo', reference: 'BRF-' + Date.now(),
        });
        if (!isCurrent(n)) return;
        statusEl.dataset.error = 'false';
        statusEl.textContent = '已保存可编辑经营简报草稿 v' + r.version + '（auto_sent=false）';
      }
      if (isCurrent(n)) {
        busy = false;
        await runPrimary();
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
    asOfEl.value = account.audit_day || '';
    syncControls();
  }

  modeEl.onchange = () => {
    seq++; busy = false; clearTools(); bodyEl.replaceChildren();
    queryEl.value = statusEl.textContent = ''; syncControls();
  };
  asOfEl.onchange = () => {
    seq++; busy = false; clearTools(); bodyEl.replaceChildren(); statusEl.textContent = '日期已更改，请重新查询';
  };
  runBtn.onclick = () => runPrimary();
  actionBtn.onclick = () => runAction();
  document.addEventListener('sg:account-switch', e => { if (e.detail.phase === 'pending') clear(); });
  window.AssistantUI = { sync, runPrimary, clear };
})();
