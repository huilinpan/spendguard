// Offline DOM test for enterprise financial metrics dictionary & controlled readonly Q&A panel (SG-13).
const assert = require('node:assert/strict');
const fs = require('node:fs'), vm = require('node:vm'), path = require('node:path');
const base = path.join(__dirname, '../app/static');
const html = fs.readFileSync(path.join(base, 'ingest.html'), 'utf8');
const js = fs.readFileSync(path.join(base, 'metrics.js'), 'utf8');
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
const versions = {
  company: '澄海设备有限公司', ledger_version: 2, open_item_version: 3, bank_entry_version: 2,
  allocation_version: 1, decision_version: 1, receivables_version: 1, cashflow_version: 3, budget_version: 2,
};
const env = {
  window, document, $, localPreview: false, accountSwitchPending: false, identityEpoch: 0,
  URLSearchParams, refreshWorkspace() {},
  workspaceAPI: async (url, body) => {
    calls.push([url, body || null]);
    if (url === '/api/metrics/catalog') {
      return {
        company: '澄海设备有限公司', permission_scope: 'enterprise_readonly', count: 2,
        metrics: [
          { metric_id: 'cashflow_7d_gap', name: '七日预计期末结余与资金缺口', formula: '银行余额 + 流入 - 流出', scope_rules: '暂缓申请排除出流出' },
          { metric_id: 'receivable_aging_summary', name: '客户真实未结应收与账龄汇总', formula: 'SUM(原额-已核销)', scope_rules: '承诺不冲减真实应收' },
        ],
      };
    }
    if (url.startsWith('/api/metrics/query?')) {
      return {
        metric_id: 'cashflow_7d_gap', metric_name: '七日预计期末结余与资金缺口',
        as_of: '2026-06-24', horizon_days: 7, scope_company: '澄海设备有限公司',
        versions, formula: '起始余额 ¥90000.00 + 流入 ¥0.00 − 待付 ¥95000.00 = ¥-5000.00',
        summary_value: '-5000.00', recomputed_from_items: '-5000.00',
        breakdown: { current_bank_balance: '90000.00', ending_balance: '-5000.00', first_gap_day: '2026-06-30' },
        items: [
          { item_ref: 'OPENING-BAL', label: '当前银行起始余额', counterparty: '澄海设备有限公司', category: 'opening_balance', amount: '90000.00', evidence_note: '不重扣' },
          { item_ref: 'PAY-06', label: '六月工资', counterparty: '员工', category: 'planned_event', amount: '-70000.00', evidence_note: '已承诺' },
          { item_ref: 'RENT-06', label: '六月房租', counterparty: '物业', category: 'planned_event', amount: '-25000.00', evidence_note: '已承诺' },
        ],
      };
    }
    if (url === '/api/assistant/ask') {
      if (body.question.includes('利润')) {
        return {
          question: body.question, routed_intent: 'unsupported_action', refused: true,
          refusal_reason: '未接入完整会计科目、期间与已过账凭证前，禁止从银行流水直接推导利润。',
          as_of: '2026-06-24', scope_company: '澄海设备有限公司', versions,
          answer_summary: '已拒绝执行：禁止从流水推导利润。',
        };
      }
      return {
        question: body.question, routed_intent: 'cash_gap_why', refused: false,
        as_of: '2026-06-24', scope_company: '澄海设备有限公司', versions,
        answer_summary: '期末结余 ¥-5000.00，首次缺口日 2026-06-30，全部金额由指标层逐项重算。',
        evidence_refs: ['OPENING-BAL', 'PAY-06', 'RENT-06'],
      };
    }
    throw new Error('Unexpected URL ' + url);
  },
};

vm.runInNewContext(js, { localPreview: true });
vm.runInNewContext(js, env);
const ui = window.MetricsUI;

(async () => {
  ui.enable(true);
  $('asOf').value = '2026-06-24';
  $('metricsHorizon').value = '7';
  await $('metricsCatalogBtn').onclick();
  assert.equal($('metricsSelect').children.length, 2);
  assert.match($('metricsStatus').textContent, /enterprise_readonly/);

  $('metricsSelect').value = 'cashflow_7d_gap';
  await $('metricsQueryBtn').onclick();
  assert.match(calls[1][0], /\/api\/metrics\/query\?metric_id=cashflow_7d_gap&as_of=2026-06-24&horizon_days=7/);
  assert.match(JSON.stringify($('metricsQueryBody').children), /−¥5000\.00/);
  assert.match(JSON.stringify($('metricsQueryBody').children), /账本 v2.*核销 v1/);

  // 正常受控问答
  $('qaInput').value = '为什么预计月底缺钱？';
  await $('qaForm').onsubmit({ preventDefault() {} });
  assert.match(JSON.stringify($('qaAnswerBody').children), /cash_gap_why/);
  assert.match(JSON.stringify($('qaAnswerBody').children), /PAY-06/);

  // 越权/无依据利润问题拦截
  $('qaInput').value = '帮我算本月净利润';
  await $('qaForm').onsubmit({ preventDefault() {} });
  assert.equal($('metricsStatus').dataset.error, 'true');
  assert.match(JSON.stringify($('qaAnswerBody').children), /已拒绝.*unsupported_action.*禁止从银行流水直接推导利润/);

  // 账户切换隔离
  document['on' + 'sg:account-switch']({ detail: { phase: 'pending' } });
  assert.equal($('metricsPanel').hidden, true);
  assert.equal($('metricsQueryBody').children.length, 0);
  assert.equal($('qaAnswerBody').children.length, 0);
  console.log('PASS metrics & controlled QA panel (SG-13): catalog, recomputed query, routed QA, profit refusal and switch isolation');
})().catch(err => { console.error(err); process.exitCode = 1; });
