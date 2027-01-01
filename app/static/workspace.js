// 工作区与当前五单分开渲染，查看历史时保留尚未提交的内容。
let workspaceRequest = 0;
let initialized = false;
let workspaceIdentity = null;
let workspaceContext = '';
let jobTimer, jobSequence = 0;
let accountSwitchSeq = 0;
let accountSwitchActive = 0;
function updateBackground() {
  $('background').disabled = $('manual').checked;
  if ($('manual').checked) $('background').checked = false;
}
$('manual').addEventListener('change', updateBackground);
$('manual').addEventListener('change', () => {
  // 切回手工即撤销自动/后台授权；之后重新开启只对之后选择的文件生效。
  if ($('manual').checked && typeof revokeAutoAndBackgroundPermission === 'function') {
    revokeAutoAndBackgroundPermission();
  }
});
$('background').addEventListener('change', () => {
  if (!$('background').checked && typeof revokeBackgroundPermission === 'function') {
    revokeBackgroundPermission();
  }
});
$('jobRefresh').onclick = () => refreshJobs();

async function jobAction(job) {
  if (typeof accountSwitchPending !== 'undefined' && accountSwitchPending) {
    setMsg('账户切换中，请等待完成后再载入草稿。', true);
    return;
  }
  const startAccountEpoch = accountEpoch;
  const path = '/api/ingest/jobs/' + job.id;
  const typeHint = job.doc_type;
  // 同类草稿以“最新有效选择”为准：点击时即推进类型序号，旧响应不得抢先占用槽位或弹出过期确认。
  const startToken = typeHint && !job.retryable ? nextUploadToken(typeHint)
    : (typeHint ? (uploadToken[typeHint] || 0) : 0);
  try {
    if (job.retryable) {
      if (!confirm('再次发送至智谱可能产生额外模型费用。应用内不重复扣页。确认重试一次？')) return;
      await workspaceAPI(path + '/retry', {});
      if (accountSwitchPending || accountEpoch !== startAccountEpoch) return;
      return refreshJobs();
    }
    const data = await workspaceAPI(path);
    // 账户切换/身份变化可能在 GET 在途时开始：返回后必须重新确认账户代次与 pending，不得写入 DOCS。
    if (accountSwitchPending || accountEpoch !== startAccountEpoch) return;
    const type = data.doc_type || typeHint;
    if (!type) return;
    if (typeHint && type === typeHint && (uploadToken[type] || 0) !== startToken) return;
    if (DOCS[type] && !confirm('载入将替换当前同类单据及尚未保存的修改，是否继续？')) return;
    uploadEpoch++;
    nextUploadToken(type);
    invalidate(type);
    $('sample').disabled = true;
    const sid = data.session_id;
    const knownRevision = typeof knownSessionRevision === 'function'
      ? knownSessionRevision(type, sid) : 0;
    const revision = Math.max(Number.isInteger(data.revision) ? data.revision : 0, knownRevision);
    if (typeof rememberSessionRevision === 'function') rememberSessionRevision(type, sid, data.revision);
    DOCS[type] = {sid, confirmed: false, edit: 0, revision};
    renderFields(type, data);
    if (type === 'contract' && data.payment_terms) {
      const custom = data.payment_terms !== '验收后全额';
      $('terms').value = custom ? 'custom' : data.payment_terms;
      $('termsJson').hidden = !custom;
      if (custom) $('termsJson').value = data.payment_terms;
    }
    updateStates();
    setMsg('已载入草稿，请核对并重新确认。');
    $('card-' + type).scrollIntoView({block: 'start'});
  } catch (err) {
    if (accountSwitchPending || accountEpoch !== startAccountEpoch) return;
    // 旧草稿载入失败时若同类已有更新选择，不能再覆盖当前上传的提示。
    if (typeHint && (uploadToken[typeHint] || 0) !== startToken) return;
    setMsg(err.message, true);
  }
}

async function refreshJobs() {
  const seq = ++jobSequence;
  const startAccount = accountEpoch;
  clearTimeout(jobTimer);
  const list = $('jobList');
  const labels = {queued:'排队中', running:'识别中', done:'待载入', failed:'失败'};
  try {
    const rows = await workspaceAPI('/api/ingest/jobs');
    if (seq !== jobSequence || accountSwitchPending || accountEpoch !== startAccount) return;
    const panel = document.createDocumentFragment();
    let active = false;
    for (const job of rows) {
      const row = document.createElement('p');
      const label = TYPES.find(t => t[0] === job.doc_type)[1];
      const expiry = new Date(job.expires * 1000).toLocaleTimeString('zh-CN');
      row.textContent = [label, job.filename, labels[job.state], job.message,
        '预扣 ' + job.pages + ' 页', expiry + ' 到期'].filter(Boolean).join(' · ') + ' ';
      if (job.retryable || job.state === 'done') {
        const btn = document.createElement('button');
        btn.textContent = job.retryable ? '重试一次' : '载入草稿';
        btn.onclick = () => jobAction(job);
        row.append(btn);
      }
      if (job.state === 'queued' || job.state === 'running') active = true;
      panel.append(row);
    }
    list.replaceChildren(panel);
    if (active) jobTimer = setTimeout(() => refreshJobs().then(done => {
      if (done) refreshWorkspace();
    }), 3000);
    return !active;
  } catch (err) {
    if (seq === jobSequence && !accountSwitchPending && accountEpoch === startAccount) {
      list.textContent = '任务读取失败，请刷新任务。';
    }
  }
}

function invalidateWorkspaceAccess() {
  ++workspaceRequest;
  const previous = workspaceIdentity;
  workspaceIdentity = null;
  workspaceContext = '';
  window.OperationsUI?.clear();
  window.AccountingUI?.clear();
  window.PlanningUI?.clear();
  window.DeliveryUI?.clear();
  window.DeskUI?.clear();
  window.IntakeUI?.clear();
  window.ScopeUI?.clear();
  window.TeamUI?.clear();
  window.ApprovalUI?.clear();
  window.FinanceUI?.clear();
  window.TreasuryUI?.clear();
  window.AssistantUI?.clear();
  for (const name of ['Payee', 'Obligation', 'Budget', 'Calendar', 'Reconciliation', 'Receivables',
                      'Cashflow', 'Metrics', 'Scheduling', 'Closing', 'Extensions']) {
    window[name + 'UI']?.enable(false, true);
  }
  for (const id of ['archive', 'jobPanel', 'book', 'logout']) $(id).hidden = true;
  $('spaceName').textContent = '工作区暂不可用';
  $('loginOpen').hidden = false;
  $('quota').textContent = '';
  if (previous && typeof resetForAccountIdentityChange === 'function') resetForAccountIdentityChange();
}

async function workspaceAPI(url, body) {
  const actor = workspaceIdentity, switchSeq = accountSwitchSeq;
  const headers = {};
  if (workspaceContext && !['/api/workspace','/api/login','/api/logout','/api/register','/api/team/join'].includes(url)) {
    headers['X-SG-Context'] = workspaceContext;
  }
  if (body) headers['Content-Type'] = 'application/json';
  const response = await fetch(url, body ? {method: 'POST', headers, body: JSON.stringify(body)} : {headers});
  const current = actor && actor === workspaceIdentity && switchSeq === accountSwitchSeq && !accountSwitchActive;
  if (current && response.status === 401) {
    // 已失效会话的首个业务请求即清空旧企业数据，作废仍在途的工作区加载。
    invalidateWorkspaceAccess();
  } else if (current && response.status === 403 && headers['X-SG-Context'] && url !== '/api/ingest/jobs') {
    // 角色变更仍可能持有有效会话。以服务端当前成员版本决定是否重置。
    await refreshWorkspace();
  }
  let data;
  try {
    data = await response.json();
  } catch (_) {
    const error = Error('响应格式异常');
    error.status = response.status;
    throw error;
  }
  if (!response.ok) {
    const error = Error(data.error || '工作区请求失败');
    error.status = response.status;
    throw error;
  }
  // A response accepted before revocation may arrive after another tab changed the session.
  if (headers['X-SG-Context'] && /^\/api\/(approvals|invoices|obligations)(?:[/?]|$)/.test(url)) {
    if (!current || workspaceIdentity !== actor) throw Error('工作区已切换');
    const check = await workspaceAPI('/api/workspace');
    if (check.scope_context !== headers['X-SG-Context'] || actor !== workspaceIdentity ||
        switchSeq !== accountSwitchSeq || accountSwitchActive) {
      if (actor === workspaceIdentity && !accountSwitchActive) await refreshWorkspace();
      throw Error('授权已变更，请重新查询');
    }
  }
  return data;
}

async function refreshWorkspace() {
  const sequence = ++workspaceRequest;
  try {
    const info = await workspaceAPI(document.body.dataset.preview ? '/api/preview/workspace' : '/api/workspace');
    if (sequence !== workspaceRequest) return;
    const company = info.company;
    workspaceContext = info.scope_context || '';
    const identity = workspaceContext || (info.actor ? info.actor + '/' + info.member_version : String(company || ''));
    let identityChanged = false;
    if (initialized && workspaceIdentity !== null && identity !== workspaceIdentity) {
      // 账户身份变化时立即清空旧企业工作台（DOCS、报告、账本显示/预览、确认与文件选择），
      // 丢弃旧代次回调；不能继续用旧企业的预览/确认在新企业提交。
      // initialized 之后的任何身份变化（含访客↔企业、会话过期→访客）都必须整页客户端重置；
      // 只有首次加载（initialized=false / workspaceIdentity=null）不在此列。
      identityChanged = true;
      for (const name of ['Team','Approval','Finance','Treasury','Assistant','Scope','Desk','Intake','Operations','Accounting','Planning','Delivery']) window[name+'UI']?.clear();
      if (typeof resetForAccountIdentityChange === 'function') {
        resetForAccountIdentityChange();
      } else {
        if (typeof bumpUploadAccountEpoch === 'function') bumpUploadAccountEpoch();
        if (typeof clearSessionRevisions === 'function') clearSessionRevisions();
        $('manual').checked = true;
      }
    }
    workspaceIdentity = identity;
    if (info.audit_day) {
      bookToday = info.audit_day;
      $('bookDate').max = bookToday;
      if (!initialized || identityChanged) {
        $('bookDate').value = bookToday;
        if ((!version || identityChanged) && $('demoOptions').hidden) $('asOf').value = bookToday;
      }
    }
    $('spaceName').textContent = company || '访客演示';
    $('loginOpen').hidden = Boolean(company) || !info.accounts;
    $('registerOpen').hidden = Boolean(company) || !info.signup;
    $('logout').hidden = !company;

    $('privacy').textContent = company
      ? '审核后保存五单字段、修改记录和报告。草稿有效期 30 分钟。'
      : '草稿有效期 30 分钟，访客不保存历史报告。' + (info.accounts ? '请先登录再上传需要留存的单据。' : '');
    $('quota').textContent = info.ocr
      ? (company ? '企业' : '访客共享') + '识别余额 ' + info.remaining + ' / ' + info.limit + ' 页 · UTC 零点重置'
      : '当前仅支持手工录入';
    // 页面默认手工；OCR 可用与额度只代表能力可用，不得自动取消用户的手工选择。
    // 只有能力不可用/额度为 0 时才强制回到手工。
    if (!info.ocr || !info.remaining) {
      $('manual').checked = true;
      if (typeof revokeAutoAndBackgroundPermission === 'function') revokeAutoAndBackgroundPermission();
    }
    initialized = true;
    $('manual').disabled = !info.ocr || !info.remaining;
    $('ocrPolicy').textContent = info.ocr
      ? '自动识别会将图片或文本发送至智谱。按整份文件预扣页数，失败不返还。PDF 最多读取前 4 页。请先脱敏。'
      : '未配置模型，请对照原件填写。';
    const fullView = !!company && !info.scope_restricted && $('demoOptions').hidden;
    window.ScopeUI?.sync(info, $('demoOptions').hidden);
    $('book').hidden = !fullView;
    window.PayeeUI?.enable(fullView, identityChanged);
    window.ObligationUI?.enable(fullView, identityChanged);
    window.BudgetUI?.enable(fullView, identityChanged);
    window.CalendarUI?.enable(fullView, identityChanged);
    window.ReconciliationUI?.enable(fullView, identityChanged);
    window.ReceivablesUI?.enable(fullView, identityChanged);
    window.CashflowUI?.enable(fullView, identityChanged);
    window.MetricsUI?.enable(fullView, identityChanged);
    window.SchedulingUI?.enable(fullView, identityChanged);
    window.ClosingUI?.enable(fullView, identityChanged);
    window.ExtensionsUI?.enable(fullView, identityChanged);
    window.TeamUI?.sync(info, fullView);
    window.ApprovalUI?.sync(info, fullView);
    window.FinanceUI?.sync(info, $('demoOptions').hidden);
    window.TreasuryUI?.sync(info, fullView);
    window.AssistantUI?.sync(info, fullView);
    $('jobPanel').hidden = !company || info.scope_restricted;
    updateBackground();
    if (company && !info.scope_restricted) refreshJobs();
    $('archive').hidden = !company || info.scope_restricted;
    window.IntakeUI?.sync(info, fullView);
    window.OperationsUI?.sync(info, fullView);
    window.AccountingUI?.sync(info, fullView);
    window.PlanningUI?.sync(info, fullView);
    window.DeliveryUI?.sync(info, fullView);
    window.DeskUI?.sync(info, $('demoOptions').hidden);
    $('archive').querySelector('summary').textContent = '最近审核（显示 ' + info.reports.length + ' 条，最多 20 条）';
    $('reportList').replaceChildren();
    if (!info.reports.length) $('reportList').textContent = '完成一次五单审核后，可在此查看报告。';
    for (const row of info.reports) {
      const button = document.createElement('button');
      const title = (row.mode === 'sample' ? '模拟' : '上传') + ' · ' + row.case_id +
                    ' · ' + new Date(row.created).toLocaleString('zh-CN');
      button.textContent = title;
      button.onclick = async () => {
        try {
          const audit = await workspaceAPI('/api/reports/' + row.id);
          if (workspaceIdentity !== identity || accountSwitchPending) return;
          $('savedTitle').textContent = title;
          renderResult(audit, $('savedBody'));
          const investigate = $('investigateSaved');
          if (investigate) {
            const ready = Boolean(window.InvestigationUI && window.InvestigationUI.available &&
              window.InvestigationUI.available() && row.mode !== 'sample');
            investigate.hidden = !ready;
            investigate.onclick = () => {
              if (!window.InvestigationUI) return;
              $('saved').close();
              window.InvestigationUI.openReport(row.id, row.case_id || row.id);
            };
          }
          $('saved').showModal();
        } catch (err) { $('accountError').textContent = err.message; }
      };
      $('reportList').append(button);
    }
  } catch (err) {
    if (sequence !== workspaceRequest) return;
    $('accountError').textContent = err.message;
    $('spaceName').textContent = '工作区暂不可用';
    if (err.status === 401 || err.status === 403) {
      invalidateWorkspaceAccess();
    }
  }
}
$('closeReport').onclick = () => $('saved').close();
function openAccount(create) {
  if (accountSwitchPending) {
    setMsg('账户切换中，请等待完成后再登录或注册。', true);
    return;
  }
  $('accountError').textContent = '';
  window.TeamUI?.closeJoin();
  $('registration').hidden = $('registration').disabled = !create;
  $('loginForm').hidden = false;
  $('loginForm').elements.password.autocomplete = create ? 'new-password' : 'current-password';
  $('submitAccount').textContent = create ? '创建并登录' : '登录';
}
$('loginOpen').onclick = () => openAccount(false);
$('registerOpen').onclick = () => openAccount(true);
$('cancelAccount').onclick = () => {
  $('loginForm').reset();
  $('loginForm').hidden = true;
  $('accountError').textContent = '';
};
function notifyAccountSwitch(phase, action, requestId) {
  document.dispatchEvent(new CustomEvent('sg:account-switch', {
    detail: {phase, action, requestId: requestId || accountSwitchActive || 0},
  }));
}
async function switchAccount(path, data) {
  // 所有账户入口共用单次执行保护：任一退出/登录未决时不得再发第二个请求或重新进入 pending。
  if (accountSwitchActive) return;
  const action = path === '/api/logout' ? 'logout' : 'login';
  if (Object.keys(DOCS).length && !confirm('切换账号会清空当前页面上填写的单据。继续吗？')) return;
  const requestId = ++accountSwitchSeq;
  accountSwitchActive = requestId;
  notifyAccountSwitch('pending', action);
  $('logout').disabled = true;
  $('submitAccount').disabled = true;
  try {
    await workspaceAPI(path, data);
    if (accountSwitchActive !== requestId) return;
    notifyAccountSwitch('success', action);
    location.replace('/enterprise');
  } catch (err) {
    if (accountSwitchActive !== requestId) return;
    $('accountError').textContent = err.message;
    notifyAccountSwitch('failed', action);
  } finally {
    if (accountSwitchActive === requestId) {
      accountSwitchActive = 0;
      $('logout').disabled = false;
      $('submitAccount').disabled = false;
    }
  }
}
$('loginForm').onsubmit = e => {
  e.preventDefault();
  switchAccount($('registration').hidden ? '/api/login' : '/api/register',
                Object.fromEntries(new FormData(e.target)));
};
$('logout').onclick = () => switchAccount('/api/logout', {});
refreshWorkspace();
