// Offline DOM test for SG-33..36 Treasury, FX, CFO Cockpit & Close Workpapers panel (treasury.js).
const assert = require('node:assert/strict');
const fs = require('node:fs'), vm = require('node:vm'), path = require('node:path');
const base = path.join(__dirname, '../app/static');
const html = fs.readFileSync(path.join(base, 'ingest.html'), 'utf8');
const js = fs.readFileSync(path.join(base, 'treasury.js'), 'utf8');

const nodes = {};
function element(tag) {
  return {
    tag, children: [], value: '', hidden: false, disabled: false, open: false, dataset: {}, textContent: '',
    addEventListener(name, fn) { this['on' + name] = fn; },
    append(...items) { this.children.push(...items); },
    replaceChildren() { this.children = []; },
  };
}
function $(id) {
  assert.ok(html.includes('id="' + id + '"'), 'Missing #' + id);
  return nodes[id] ||= element('div');
}
const document = { ...element('document'), body: { dataset: {} }, getElementById: $, createElement: element };
const window = {};
let assignedUrl = '';
const calls = [];
const env = {
  window, document, URLSearchParams, encodeURIComponent,
  accountSwitchPending: false,
  location: { assign(u) { assignedUrl = u; } },
  workspaceAPI: async (url, body) => {
    calls.push([url, body || null]);
    if (url.startsWith('/api/treasury/balances')) {
      return {
        as_of: '2026-06-30', cny_only_total_balance: '110000.00', consolidated_cny_available: true,
        consolidated_cny_total: '182000.00', cny_paired_transfer_net: '0.00',
        accounts: [{ account_label: '工行基本户', currency: 'CNY', opening_balance: '120000.00', external_inflow: '0.00', external_outflow: '40000.00', internal_transfer_in: '0.00', internal_transfer_out: '20000.00', closing_balance: '60000.00', cny_equivalent: '60000.00' }],
        in_transit_transfers: [],
      };
    }
    if (url === '/api/treasury/accounts') return { version: 2, accounts: [] };
    if (url.startsWith('/api/fx/rates')) return { version: 1, effective_rates: {}, history: [] };
    if (url.startsWith('/api/fx/summary')) {
      return {
        as_of: '2026-06-30', consolidated_cny_available: false, missing_rate_currencies: ['EUR'],
        rows: [{ label: '中行EUR', original_amount: { amount: '1000.00', currency: 'EUR' }, applied_rate: null, converted_cny: null }],
      };
    }
    if (url.startsWith('/api/cockpit/overview')) {
      return {
        as_of: '2026-06-30', total_cash_cny: '182000.00', consolidated_cny_available: true,
        available_cash_cny: '152000.00', available_cash_formula: '总余额 - 在途',
        paid_amount: '0.00', in_flight_amount: '30000.00', due_payables: '40000.00', overdue_receivables: '25000.00',
        budget_utilized: '30000.00', budget_available: '70000.00', budget_utilization_ratio: '0.3000',
        projected_cash_gap: '130000.00', open_risk_case_count: 1, excluded_held_total: '20000.00',
        paired_transfer_net_cny: '0.00', in_transit_transfer_net_cny: '0.00',
        unattributed_items: [{ module: 'budget', item_ref: 'ALL', label: '公司级预算', detail: '单列', amount: '30000.00', currency: 'CNY' }],
        reconciliation_checks: [{ metric: 'total_cash_cny', headline_value: '182000.00', recomputed_from_items: '182000.00', matched: true, formula: 'SUM' }],
      };
    }
    if (url.startsWith('/api/close/workpapers?')) {
      return {
        workpaper: {
          meta: { period: '2026-06', version: 2, saved: true }, formal_close_executed: false, ready_for_close_review: true,
          cash_movement_report: { cny_only_closing_balance: '110000.00', cny_external_inflow: '0.00', cny_external_outflow: '40000.00' },
          receivables_balance_report: { opening_total: '0.00', additions_total: '25000.00', net_allocated_total: '0.00', closing_total: '25000.00' },
          payables_balance_report: { opening_total: '0.00', net_additions_total: '40000.00', net_allocated_total: '0.00', closing_total: '40000.00' },
          bank_reconciliation_report: { unmatched_bank_total: '0.00', period_reversal_count: 1, period_reversal_amount: '40000.00' },
          internal_transfer_report: { paired_net_cny: '0.00', in_transit_count: 0, in_transit_net_cny: '0.00' },
          open_variance_report: { blocking_close_count: 0 },
          uncomputable_accounting_metrics: [{ name: '月度净利润', explanation: '缺总账过账' }],
        },
      };
    }
    throw new Error('Unexpected URL ' + url);
  },
};

vm.runInNewContext(js, { document: { body: { dataset: { preview: '1' } } } });
vm.runInNewContext(js, env);
const ui = window.TreasuryUI;

(async () => {
  // 1. 审计岗：只读可见、无写入表单，但在月结底稿模式显示导出按钮
  $('trMode').value = 'accounts';
  ui.sync({ company: '澄海设备', actor: 'a1', role: 'auditor', member_version: 1, audit_day: '2026-06-30' }, true);
  assert.equal($('treasuryPanel').hidden, false);
  assert.equal($('trForm').hidden, true);
  await $('trRefresh').onclick();
  assert.match($('trStatus').textContent, /成对内部调拨净额 ¥0\.00/);

  // 2. 多币种缺汇率拦截提示
  $('trMode').value = 'fx';
  $('trMode').onchange();
  await $('trRefresh').onclick();
  assert.equal($('trStatus').dataset.error, 'true');
  assert.match($('trStatus').textContent, /缺失汇率：EUR/);

  // 3. 驾驶舱逐笔复算 + 未归属项目单列
  $('trMode').value = 'cockpit';
  $('trMode').onchange();
  await $('trRefresh').onclick();
  assert.match($('trStatus').textContent, /逐笔复算校验：全部一致/);
  assert.match(JSON.stringify($('trBody').children), /无法归属当前筛选维度的单列项目/);

  // 4. 月结工作底稿：审计岗允许导出，出纳岗显示写表单但禁止导出
  $('trMode').value = 'workpaper';
  $('trMode').onchange();
  assert.equal($('trExport').hidden, false);
  $('trExport').onclick();
  assert.equal(assignedUrl, '/api/close/workpapers/export?period=2026-06');
  await $('trRefresh').onclick();
  assert.match($('trStatus').textContent, /formal_close_executed=false/);

  ui.sync({ company: '澄海设备', actor: 'c1', role: 'cashier', member_version: 1, audit_day: '2026-06-30' }, true);
  assert.equal($('trForm').hidden, false);
  assert.equal($('trExport').hidden, true);

  // 5. 账户切换立即清空隐藏
  document['on' + 'sg:account-switch']({ detail: { phase: 'pending' } });
  assert.equal($('treasuryPanel').hidden, true);
  assert.equal($('trBody').children.length, 0);
  console.log('PASS SG-33..36 treasury/fx/cockpit/workpaper UI: RBAC forms, missing FX guard, cockpit checks, export role and switch isolation');
})().catch(err => { console.error(err); process.exitCode = 1; });
