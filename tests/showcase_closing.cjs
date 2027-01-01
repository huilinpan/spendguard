// Offline DOM test for enterprise month-end close checklist, carry-forward AR, readonly voucher drafts & management metric bounds (SG-17).
const assert = require('node:assert/strict');
const fs = require('node:fs'), vm = require('node:vm'), path = require('node:path');
const base = path.join(__dirname, '../app/static');
const html = fs.readFileSync(path.join(base, 'ingest.html'), 'utf8');
const js = fs.readFileSync(path.join(base, 'closing.js'), 'utf8');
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
      period: '2026-06', as_of: '2026-06-30', company: '澄海设备有限公司',
      formal_close_executed: false, ready_for_close_review: true,
      blocking_count: 0, needs_evidence_count: 1, carry_forward_count: 2,
      unmatched_bank_total: { amount: '0.00' },
      carry_forward_ar_total: { amount: '50000.00' },
      carry_forward_ap_total: { amount: '0.00' },
      checklist: [
        { item_key: 'HELD-R-0624', kind: 'held_payment_request', disposition: 'needs_evidence', source_ref: 'R-0624', counterparty: '向远设备有限公司', amount: { amount: '20000.00' }, owner_role: '采购经办 / 业务负责人', dependency: '补齐验收单或补充协议', next_action: '核查暂缓申请 R-0624' },
        { item_key: 'CF-AR-1', kind: 'uncollected_receivable_carryforward', disposition: 'carry_forward_allowed', source_ref: 'AR-0610', counterparty: '海岚商贸', amount: { amount: '32000.00' }, owner_role: '应收会计 / 销售负责人', dependency: '跨期结转至下期账龄', next_action: '结转 ¥32000.00 并持续催收' },
        { item_key: 'CF-AR-2', kind: 'uncollected_receivable_carryforward', disposition: 'carry_forward_allowed', source_ref: 'AR-0620', counterparty: '海岚商贸', amount: { amount: '18000.00' }, owner_role: '应收会计 / 销售负责人', dependency: '跨期结转至下期账龄', next_action: '结转 ¥18000.00 并持续催收' },
      ],
      voucher_drafts: [
        {
          period: '2026-06', booked_on: '2026-06-24', source_allocation_id: 'AL-1',
          summary: '核销应付 R-0618（银行流水 B-0624）', status: 'draft_only', posted: false,
          lines: [
            { side: 'debit', account_code: '2202', account_name: '应付账款', amount: { amount: '30000.00' } },
            { side: 'credit', account_code: '1002', account_name: '银行存款-工行基本户', amount: { amount: '30000.00' } },
          ],
        },
      ],
      management_metrics: [
        { metric_id: 'monthly_profit', name: '月度净利润', status: 'uncomputable_missing_accounting_basis', value: null, missing_dependencies: ['完整会计科目表', '权责发生制收入成本结转凭证'] },
        { metric_id: 'gross_margin', name: '业务毛利率', status: 'uncomputable_missing_accounting_basis', value: null, missing_dependencies: ['分合同收入确认台账', '营业成本结转明细'] },
        { metric_id: 'tax_payable', name: '应交增值税与企业所得税', status: 'uncomputable_missing_accounting_basis', value: null, missing_dependencies: ['全量进销项认证台账', '纳税调整表'] },
        { metric_id: 'department_cost_allocation', name: '跨部门/项目经营分摊损益', status: 'uncomputable_missing_accounting_basis', value: null, missing_dependencies: ['费用分摊规则', '总账费用明细账'] },
      ],
      dependency_checklist: ['总账会计科目映射表', '银行月末对账单余额调节表'],
    };
  },
};

vm.runInNewContext(js, { localPreview: true });
vm.runInNewContext(js, env);
const ui = window.ClosingUI;

(async () => {
  ui.enable(true);
  $('asOf').value = '2026-06-30';
  $('closePeriod').value = '2026-06';
  await $('closeRefreshBtn').onclick();
  assert.equal(calls[0], '/api/close/month-end?period=2026-06&as_of=2026-06-30');
  assert.match($('closeStatus').textContent, /可进入月末复核.*formal_close_executed=false/);
  const dump = JSON.stringify($('closeBody').children);
  assert.match(dump, /允许跨期结转.*AR-0610.*32000\.00/);
  assert.match(dump, /draft_only\/posted=false.*借 2202 应付账款 ¥30000\.00 ｜ 贷 1002 银行存款-工行基本户 ¥30000\.00/);
  assert.match(dump, /月度净利润.*无法计算（缺会计依据）.*null/);
  assert.match(dump, /跨部门\/项目经营分摊损益.*无法计算（缺会计依据）/);

  document['on' + 'sg:account-switch']({ detail: { phase: 'pending' } });
  assert.equal($('closingPanel').hidden, true);
  assert.equal($('closeBody').children.length, 0);
  console.log('PASS month-end close panel (SG-17): accountable checklist, carry-forward AR, draft_only voucher, 4 uncomputable metrics and switch isolation');
})().catch(err => { console.error(err); process.exitCode = 1; });
