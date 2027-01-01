// Offline DOM verification for enterprise budget allocation, reserve, commit, release UI (SG-06).
const assert = require('node:assert/strict');
const fs = require('node:fs'), vm = require('node:vm'), path = require('node:path');
const base = path.join(__dirname, '../app/static');
const html = fs.readFileSync(path.join(base, 'ingest.html'), 'utf8');
const js = fs.readFileSync(path.join(base, 'budgets.js'), 'utf8');
const nodes = {};
function element(tag) {
  return {
    tag, children: [], value: '', hidden: false, disabled: false, dataset: {}, textContent: '',
    addEventListener(name, fn) { this['on' + name] = fn; },
    append(...items) { this.children.push(...items); },
    replaceChildren() { this.children = []; },
    reset() { this.formData = {}; },
  };
}
function $(id) {
  assert.ok(html.includes('id="' + id + '"'), 'Missing #' + id);
  return nodes[id] ||= element('div');
}
const document = { ...element('document'), createElement: element };
const window = {};
const calls = [];
let version = 0;
let reserved = '0.00', committed = '0.00', available = '100000.00';

const env = {
  window, document, $, localPreview: false, accountSwitchPending: false, identityEpoch: 0,
  URLSearchParams, confirm: () => true, invalidate() { env.invalidated = (env.invalidated || 0) + 1; },
  refreshWorkspace() {},
  FormData: function(form) { return Object.entries(form.formData || {}); },
  workspaceAPI: async (url, body) => {
    calls.push({ url, body });
    if (url.startsWith('/api/budgets/reserve')) {
      version++; reserved = '30000.00'; available = '70000.00';
    } else if (url.startsWith('/api/budgets/commit')) {
      version++; reserved = '0.00'; committed = '30000.00'; available = '70000.00';
    } else if (url.startsWith('/api/budgets/release')) {
      version++; reserved = '0.00'; committed = '0.00'; available = '100000.00';
    } else if (body) {
      version++;
    }
    return {
      version, as_of: '2026-03-15',
      independent_note: '预算额度与合同额度独立核算，不能相互替代。',
      budgets: version ? [{
        budget_id: 'BUD-2026Q1-RD', label: 'BUD-2026Q1-RD · 部门预算 · 部门 CC-IT-001 · 2026-Q1',
        period_start: '2026-01-01', period_end: '2026-03-31', active_on_day: true,
        limit_amount: '100000.00', reserved_amount: reserved, committed_amount: committed, available_amount: available,
      }] : [],
    };
  },
};

vm.runInNewContext(js, { localPreview: true });
vm.runInNewContext(js, env);
const ui = window.BudgetUI;
const tick = () => new Promise(resolve => setImmediate(resolve));

(async () => {
  ui.enable(true);
  $('asOf').value = '2026-03-15';
  await $('budgetRead').onclick();
  assert.match(calls[0].url, /\/api\/budgets\?as_of=2026-03-15/);
  assert.equal($('budgetAllocate').hidden, false);
  assert.equal($('budgetMutate').hidden, true);

  $('budgetAllocate').formData = {
    budget_id: 'BUD-2026Q1-RD', scope_kind: 'department', department: 'CC-IT-001', project: '',
    period: '2026-Q1', period_start: '2026-01-01', period_end: '2026-03-31',
    limit_amount: '100000.00', operator: 'FIN1', reference: 'B-ALLOC-1', note: 'Q1预算',
  };
  $('budgetAllocate').onsubmit({ preventDefault() {} });
  await tick();
  assert.equal(calls[1].body.version, 0);
  assert.equal($('budgetMutate').hidden, false);

  for (const [action, expectedAvail] of [['reserve', '70000.00'], ['commit', '70000.00'], ['release', '100000.00']]) {
    $('budgetMutate').formData = {
      budget_id: 'BUD-2026Q1-RD', action, request_no: 'PAY-01', contract_no: 'HT-01',
      amount: action === 'release' ? '' : '30000.00', operator: 'FIN1', reference: 'REF-' + action,
      idempotency_key: 'IDEM-' + action, reason: action,
    };
    $('budgetMutate').onsubmit({ preventDefault() {} });
    await tick();
    assert.ok(JSON.stringify($('budgetList').children).includes('可用 ¥' + expectedAvail));
  }

  assert.equal(ui.selection(), undefined);
  $('auditBudgetDept').value = 'CC-IT-001';
  $('auditBudgetProject').value = 'PRJ-01';
  const sel = ui.selection();
  assert.equal(sel.department, 'CC-IT-001');
  assert.equal(sel.project, 'PRJ-01');
  assert.equal(sel.budget_ids.length, 0);

  document['on' + 'sg:account-switch']({ detail: { phase: 'pending' } });
  assert.ok($('budgetBook').hidden && $('budgetAudit').hidden);
  assert.equal($('auditBudgetDept').value, '');
  console.log('PASS budget allocate, reserve, commit, release, independent note, audit selector and switch isolation');
})().catch(err => { console.error(err); process.exitCode = 1; });
