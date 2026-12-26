// 两个审核入口共用后端给出的规则范围，命中项和资料缺口优先展示。
function coverageMarkup(checks) {
  const panel = document.createElement('details');
  panel.className = 'coverage';
  const order = ['partial', 'needs_data', 'not_run', 'checked', 'not_applicable'];
  const counts = ['checked', 'partial', 'needs_data', 'not_run', 'not_applicable'].map(status => {
    const group = checks.filter(c => c.status === status);
    return group.length ? group[0].label + ' ' + group.length : '';
  });
  const summary = document.createElement('summary');
  summary.textContent = '检查范围　' + counts.filter(Boolean).join(' · ');
  panel.append(summary);
  const table = document.createElement('table');
  table.className = 'table coverage-table';
  const header = table.createTHead().insertRow();
  for (const title of ['规则', '状态', '结果与范围']) {
    const th = document.createElement('th');
    th.textContent = title;
    header.append(th);
  }
  const body = table.createTBody();
  const rank = c => c.hit ? -1 : order.indexOf(c.status);
  for (const check of [...checks].sort((a,b) => rank(a) - rank(b))) {
    const row = body.insertRow();
    row.insertCell().textContent = check.title;
    const status = row.insertCell();
    status.className = 'coverage-status';
    status.textContent = check.label;
    if (['partial','needs_data','not_run'].includes(check.status)) status.classList.add('coverage-status--warn');
    const detail = row.insertCell();
    detail.className = 'coverage-detail';
    detail.textContent = [check.hit ? '命中' : '', check.reason].filter(Boolean).join('，') || '未命中';
    if (check.hit) detail.classList.add('coverage-hit');
  }
  panel.append(table);
  return panel.outerHTML;
}
