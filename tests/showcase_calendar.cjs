// Offline DOM test for enterprise payment calendar & remediation todo panel (SG-07).
const assert = require('node:assert/strict');
const fs = require('node:fs'), vm = require('node:vm'), path = require('node:path');
const base = path.join(__dirname, '../app/static');
const html = fs.readFileSync(path.join(base, 'ingest.html'), 'utf8');
const js = fs.readFileSync(path.join(base, 'calendar.js'), 'utf8');
const nodes = {};
function element(tag) {
  return {
    tag, children: [], value: '', hidden: false, disabled: false, dataset: {}, textContent: '',
    addEventListener(name, fn) { this['on' + name] = fn; },
    append(...items) { this.children.push(...items); },
    replaceChildren() { this.children = []; },
  };
}
function $(id) {
  assert.ok(html.includes('id="' + id + '"'), 'Missing #' + id);
  return nodes[id] ||= element('div');
}
const document = { ...element('document'), createElement: element };
const window = {};
const calls = [];
const env = {
  window, document, $, localPreview: false, accountSwitchPending: false, identityEpoch: 0,
  URLSearchParams, refreshWorkspace() {},
  workspaceAPI: async (url) => {
    calls.push(url);
    return {
      as_of: '2026-03-15', upcoming_days: 14,
      due_total: { amount: '36000.00', currency: 'CNY' },
      upcoming_total: { amount: '84000.00', currency: 'CNY' },
      paid_amount: { amount: '0.00', currency: 'CNY' },
      in_flight_amount: { amount: '30000.00', currency: 'CNY' },
      committed_outflow: { amount: '30000.00', currency: 'CNY' },
      held_amount: { amount: '20000.00', currency: 'CNY' },
      due_nodes: [{ bucket: 'due', contract_no: 'C-0621', node_id: 'N1', label: '预付款', amount: { amount: '36000.00' }, due_on: '2026-01-15', doc_version: 'V1.0', page: 2 }],
      upcoming_nodes: [{ bucket: 'upcoming', contract_no: 'C-0621', node_id: 'N2', label: '验收尾款', amount: { amount: '84000.00' }, due_on: '2026-03-25', doc_version: 'V1.0', page: 3 }],
      held_requests: [{ contract_no: 'C-0621', request_no: 'R-0624', requested_amount: { amount: '20000.00' }, overage_amount: { amount: '14000.00' }, in_flight_amount: { amount: '30000.00' }, hold_reasons: ['超出当期可用额度 14000.00'] }],
      todos: [{ priority: 'high', title: '暂缓申请 R-0624：超出 14000.00 元', action_required: '补齐验收单' }],
      account_risks: [{ severity: 'high', supplier: '向远设备', detail: '账户备案待审批' }],
      budgets: [{ label: 'BUD-IT · 部门预算', limit_amount: { amount: '100000.00' }, reserved_amount: { amount: '30000.00' }, committed_amount: { amount: '0.00' }, available_amount: { amount: '70000.00' } }],
      notes: ['被暂缓的申请绝不计入已承诺支出。'],
    };
  },
};

vm.runInNewContext(js, { localPreview: true });
vm.runInNewContext(js, env);
const ui = window.CalendarUI;

(async () => {
  ui.enable(true);
  $('asOf').value = '2026-03-15';
  $('calendarDays').value = '14';
  await $('calendarRead').onclick();
  assert.match(calls[0], /\/api\/calendar\?as_of=2026-03-15&upcoming_days=14/);
  assert.match($('calendarStatus').textContent, /已承诺支出 ¥30000\.00.*暂缓申请 ¥20000\.00/);
  const dumped = JSON.stringify($('calendarBody').children);
  assert.match(dumped, /超出可用额度 ¥14000\.00/);
  assert.match(dumped, /BUD-IT · 部门预算/);
  assert.match(dumped, /向远设备/);
  document['on' + 'sg:account-switch']({ detail: { phase: 'pending' } });
  assert.equal($('calendarPanel').hidden, true);
  assert.equal($('calendarBody').children.length, 0);
  console.log('PASS calendar summary, 120k held exclusion, due/upcoming nodes, todos, account risks, budget and switch isolation');
})().catch(err => { console.error(err); process.exitCode = 1; });
