// Offline DOM test for V4.1 extension analytics panel: mixed-PDF page split (SG-18), budget variance (SG-19), price & tx clues (SG-20).
const assert = require('node:assert/strict');
const fs = require('node:fs'), vm = require('node:vm'), path = require('node:path');
const base = path.join(__dirname, '../app/static');
const html = fs.readFileSync(path.join(base, 'ingest.html'), 'utf8');
const js = fs.readFileSync(path.join(base, 'extensions.js'), 'utf8');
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
  workspaceAPI: async (url, body) => {
    calls.push([url, body || null]);
    if (url === '/api/ingest/split-pages') {
      return {
        total_pages: 3, auto_approved: false,
        groups: [{ group_id: 'GRP-01', procurement_key: 'HT-A01', all_pages: [1, 2], complete_five_docs: false, missing_doc_types: ['goods_receipt', 'invoice', 'payment_request'], conflict_flags: [], needs_manual_review: true }],
        ambiguous_pages: [3], unassigned_pages: [3],
      };
    }
    if (url.startsWith('/api/budgets/variance?')) {
      return {
        as_of: '2026-05-15', read_only: true, over_budget_count: 0, warning_count: 1, watch_count: 0, normal_count: 0,
        lines: [{ budget_id: 'BUD-ERP', department: null, project: 'PRJ-ERP', scope_kind: 'project', utilization_ratio: '0.8000', elapsed_ratio: '0.4945', pace_variance_amount: '30550.00', projected_overrun_amount: { amount: '61777.78' }, alert_level: 'warning', alert_reasons: ['消耗进度超前'] }],
      };
    }
    if (url === '/api/analytics/price-clues') {
      return {
        advisory_only: true, high_count: 1, warn_count: 0, info_count: 0,
        findings: [{ kind: 'price_spike', severity: 'high', supplier: '供应商甲', sku: 'SKU-SRV', current_value: '¥14000.00', baseline_value: '同供应商中位价 ¥10000.00', explanation: '上浮 40.00%' }],
      };
    }
    throw new Error('Unexpected URL ' + url);
  },
};

vm.runInNewContext(js, { localPreview: true });
vm.runInNewContext(js, env);
const ui = window.ExtensionsUI;

(async () => {
  ui.enable(true);
  $('asOf').value = '2026-05-15';

  // 1. SG-18 拆页分类
  $('extSplitText').value = '[[PAGE 1]]\n采购合同 合同编号：HT-A01';
  await $('extSplitBtn').onclick();
  assert.match($('extSplitStatus').textContent, /auto_approved=false.*识别与审批独立/);
  assert.match(JSON.stringify($('extSplitBody').children), /HT-A01/);
  assert.match(JSON.stringify($('extSplitBody').children), /待人工分拣\/歧义退避页码：3/);

  // 2. SG-19 预算偏差预警
  $('extVarDept').value = 'IT部';
  await $('extVarBtn').onclick();
  assert.match(calls[1][0], /\/api\/budgets\/variance\?as_of=2026-05-15/);
  assert.match($('extVarStatus').textContent, /预警 1.*read_only=true/);
  assert.match(JSON.stringify($('extVarBody').children), /BUD-ERP.*61777\.78/);

  // 3. SG-20 历史价格与异常交易线索
  $('extCluePayload').value = JSON.stringify({ candidate_prices: [], candidate_transactions: [] });
  await $('extClueBtn').onclick();
  assert.match($('extClueStatus').textContent, /高危线索 1 条.*advisory_only=true/);
  assert.match(JSON.stringify($('extClueBody').children), /price_spike.*SKU-SRV.*上浮 40\.00%/);

  // 4. 账户切换隔离
  document['on' + 'sg:account-switch']({ detail: { phase: 'pending' } });
  assert.equal($('extensionsPanel').hidden, true);
  assert.equal($('extSplitBody').children.length, 0);
  assert.equal($('extVarBody').children.length, 0);
  assert.equal($('extClueBody').children.length, 0);
  console.log('PASS V4.1 extensions panel (SG-18/19/20): mixed-PDF split, budget variance alert, price clues and switch isolation');
})().catch(err => { console.error(err); process.exitCode = 1; });
