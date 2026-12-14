// 工作区与当前五单分开渲染，查看历史时保留尚未提交的内容。
let workspaceRequest = 0;
let initialized = false;
let jobTimer, jobSequence = 0;
function updateBackground() {
  $('background').disabled = $('manual').checked;
  if ($('manual').checked) $('background').checked = false;
}
$('manual').addEventListener('change', updateBackground);
$('jobRefresh').onclick = () => refreshJobs();

async function jobAction(job) {
  const path = '/api/ingest/jobs/' + job.id;
  try {
    if (job.retryable) {
      if (!confirm('再次发送至智谱可能产生额外模型费用。应用内不重复扣页。确认重试一次？')) return;
      await workspaceAPI(path + '/retry', {});
      return refreshJobs();
    }
    const data = await workspaceAPI(path);
    const type = data.doc_type;
    if (DOCS[type] && !confirm('载入将替换当前同类单据及尚未保存的修改，是否继续？')) return;
    invalidate(type);
    $('sample').disabled = true;
    DOCS[type] = {sid: data.session_id, confirmed: false, edit: 0, revision: data.revision};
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
  } catch (err) { setMsg(err.message, true); }
}

async function refreshJobs() {
  const seq = ++jobSequence;
  clearTimeout(jobTimer);
  const list = $('jobList');
  const labels = {queued:'排队中', running:'识别中', done:'待载入', failed:'失败'};
  try {
    const rows = await workspaceAPI('/api/ingest/jobs');
    if (seq !== jobSequence) return;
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
    if (seq === jobSequence) list.textContent = '任务读取失败，请刷新任务。';
  }
}

async function workspaceAPI(url, body) {
  const response = await fetch(url, body ? {
    method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)
  } : {});
  const data = await response.json();
  if (!response.ok) throw Error(data.error || '工作区请求失败');
  return data;
}

async function refreshWorkspace() {
  const sequence = ++workspaceRequest;
  try {
    const info = await workspaceAPI('/api/workspace');
    if (sequence !== workspaceRequest) return;
    const company = info.company;
    if (info.audit_day) {
      bookToday = info.audit_day;
      $('bookDate').max = bookToday;
      if (!initialized) {
        $('bookDate').value = bookToday;
        if (!version && $('demoOptions').hidden) $('asOf').value = bookToday;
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
    if (!initialized || !info.ocr || !info.remaining) $('manual').checked = !info.ocr || !info.remaining;
    initialized = true;
    $('manual').disabled = !info.ocr || !info.remaining;
    $('ocrPolicy').textContent = info.ocr
      ? '自动识别会将图片或文本发送至智谱。按整份文件预扣页数，失败不返还。PDF 最多读取前 4 页。请先脱敏。'
      : '未配置模型，请对照原件填写。';
    $('book').hidden = !company || !$('demoOptions').hidden;
    $('jobPanel').hidden = !company;
    updateBackground();
    if (company) refreshJobs();
    $('archive').hidden = !company;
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
          $('savedTitle').textContent = title;
          renderResult(audit, $('savedBody'));
          $('saved').showModal();
        } catch (err) { $('accountError').textContent = err.message; }
      };
      $('reportList').append(button);
    }
  } catch (err) {
    $('accountError').textContent = err.message;
    $('spaceName').textContent = '工作区暂不可用';
  }
}
$('closeReport').onclick = () => $('saved').close();
function openAccount(create) {
  $('accountError').textContent = '';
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
async function switchAccount(path, data) {
  if (Object.keys(DOCS).length && !confirm('切换账号会清空当前页面上填写的单据。继续吗？')) return;
  $('submitAccount').disabled = true;
  try {
    await workspaceAPI(path, data);
    location.replace('/ingest');
  } catch (err) {
    $('accountError').textContent = err.message;
    $('submitAccount').disabled = false;
  }
}
$('loginForm').onsubmit = e => {
  e.preventDefault();
  switchAccount($('registration').hidden ? '/api/login' : '/api/register',
                Object.fromEntries(new FormData(e.target)));
};
$('logout').onclick = () => switchAccount('/api/logout', {});
refreshWorkspace();
