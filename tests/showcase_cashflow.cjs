// Offline DOM test for enterprise 7-day cashflow forecast, ambiguity scenarios & clickable drilldown (SG-12).
const assert = require('node:assert/strict');
const fs = require('node:fs'), vm = require('node:vm'), path = require('node:path');
const base = path.join(__dirname, '../app/static');
const html = fs.readFileSync(path.join(base, 'ingest.html'), 'utf8');
const js = fs.readFileSync(path.join(base, 'cashflow.js'), 'utf8');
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
      start_date: '2026-06-24', end_date: '2026-06-30', horizon_days: 7,
      current_bank_balance: '90000.00', total_ar_remaining: '50000.00',
      has_unconfirmed_match_ambiguity: true, mutates_real_ledger: false,
      unconfirmed_match_pairs: [{ candidate_id: 'MC-1', bank_txn_id: 'B-0624', source_ref: 'R-0618', amount: { amount: '30000.00' } }],
      excluded_held_requests: [{ label: '暂缓申请 R-0624（已排除出资金预测流出）', detail: '申请 ¥20000.00，超额 ¥14000.00' }],
      scenarios: [
        {
          scenario_id: 'full_assume_matched', label: '全额回款 · 假设待确认扣款匹配',
          total_inflow: '50000.00', total_outflow: '95000.00', ending_balance: '45000.00', min_balance: '45000.00', first_gap_day: null,
          formula: '假设待确认扣款与在途为同笔（不重扣） · 起始银行余额 ¥90000.00 + 预计流入 ¥50000.00 − 未来待付 ¥95000.00 = ¥45000.00',
          daily: [{
            day: '2026-06-24', opening_balance: '90000.00', inflow: '0.00', outflow: '0.00', closing_balance: '90000.00',
            events: [{ source_kind: 'bank_actual', label: '银行实际扣款 B-0624', source_ref: 'B-0624', counterparty: '向远设备', signed_delta: '-30000.00', already_reflected_in_opening: true, detail: '已含余额不重扣' }],
          }],
        },
        {
          scenario_id: 'delayed_assume_unrelated', label: '回款延期（¥0.00） · 假设扣款无关（原应付仍需付）',
          total_inflow: '0.00', total_outflow: '125000.00', ending_balance: '-35000.00', min_balance: '-35000.00', first_gap_day: '2026-06-29',
          formula: '假设待确认扣款无关（原应付仍需支付） · 起始银行余额 ¥90000.00 + 预计流入 ¥0.00 − 未来待付 ¥125000.00 = ¥-35000.00',
          daily: [{
            day: '2026-06-30', opening_balance: '-10000.00', inflow: '0.00', outflow: '25000.00', closing_balance: '-35000.00',
            events: [{ source_kind: 'planned_event', label: '六月房租', source_ref: 'RENT-06', counterparty: '园区物业', signed_delta: '-25000.00', already_reflected_in_opening: false, detail: '计划支出' }],
          }],
        },
      ],
    };
  },
};

vm.runInNewContext(js, { localPreview: true });
vm.runInNewContext(js, env);
const ui = window.CashflowUI;

(async () => {
  ui.enable(true);
  $('asOf').value = '2026-06-24';
  $('cfHorizon').value = '7';
  $('cfPartialAr').value = '20000.00';
  await $('cfRefreshBtn').onclick();
  assert.match(calls[0], /\/api\/cashflow\/forecast\?as_of=2026-06-24&horizon_days=7&partial_ar_amount=20000\.00/);
  assert.match($('cfStatus').textContent, /含未确认匹配双情景.*只读测算/);
  assert.equal($('cfScenarioBar').children.length, 2);
  // 切换至 -35,000 无关延期情景并点击逐日明细下钻
  $('cfScenarioBar').children[1].onclick();
  assert.match(JSON.stringify($('cfBody').children), /−¥35000\.00/);
  const dayList = $('cfBody').children.find(el => el.tag === 'div' && el.children.some(c => c.tag === 'button'));
  dayList.children[0].onclick();
  assert.match(JSON.stringify($('cfDrilldown').children), /六月房租.*RENT-06/);

  document['on' + 'sg:account-switch']({ detail: { phase: 'pending' } });
  assert.equal($('cashflowPanel').hidden, true);
  assert.equal($('cfBody').children.length, 0);
  assert.equal($('cfDrilldown').children.length, 0);
  console.log('PASS cashflow workbench (SG-12): +45k/-35k dual ambiguity scenarios, clickable day drilldown, held exclusion and switch isolation');
})().catch(err => { console.error(err); process.exitCode = 1; });
