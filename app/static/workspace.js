// 工作区与当前五单分开渲染，查看历史时保留尚未提交的内容。
let workspaceRequest = 0;
let initialized = false;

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
