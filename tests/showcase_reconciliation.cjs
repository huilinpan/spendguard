// Offline DOM test for enterprise open items, bank entries import & match candidate manual review (SG-08 & SG-09).
const assert = require('node:assert/strict');
const fs = require('node:fs'), vm = require('node:vm'), path = require('node:path');
const base = path.join(__dirname, '../app/static');
const html = fs.readFileSync(path.join(base, 'ingest.html'), 'utf8');
const js = fs.readFileSync(path.join(base, 'reconciliation.js'), 'utf8');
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
  encodeURIComponent, refreshWorkspace() {},
  workspaceAPI: async (url, body) => {
    calls.push({ url, body });
    if (url === '/api/open-items') {
      return {
        version: 1, count: 1, payable_total: '36000.00', receivable_total: '0.00',
        items: [{ item_id: 'OI-1', direction: 'payable', source_type: 'payment_request', source_ref: 'PR-01', counterparty: '向远设备', original_amount: '36000.00', remaining_amount: '36000.00', due_on: '2026-04-10', contract_no: 'C-01' }],
      };
    }
    if (url === '/api/bank-entries') {
      return {
        version: 2, imported_count: 1, manual_review_count: 1, outflow_total: '30000.00', inflow_total: '0.00',
        entries: [
          { entry_id: 'BE-1', account_label: '工行基本户', bank_txn_id: 'TXN-01', direction: 'outflow', booked_on: '2026-04-01', amount: '30000.00', counterparty: '向远设备', status: 'imported', review_reason: '' },
          { entry_id: 'BE-2', account_label: '工行基本户', bank_txn_id: null, direction: 'outflow', booked_on: '2026-04-02', amount: '5000.00', counterparty: '向远设备', status: 'pending_identity', review_reason: '缺少稳定银行流水号' },
        ],
      };
    }
    if (url === '/api/bank-entries/preview') return {version:3,would_import:1,duplicate_count:1,manual_review_count:1};
    if (url === '/api/open-items/preview') return {version:1,would_import:1,duplicate_count:0,manual_review_count:0};
    if (url === '/api/bank-entries/import') {
      return {
        version: 3, imported_count: 1, manual_review_count: 2, outflow_total: '30000.00', inflow_total: '0.00',
        summary: { batch_id: body.batch_id, version: 3, imported_count: 0, duplicate_count: 1, manual_review_count: 1, total_count: 3 },
        entries: [
          { entry_id: 'BE-1', account_label: '工行基本户', bank_txn_id: 'TXN-01', direction: 'outflow', booked_on: '2026-04-01', amount: '30000.00', counterparty: '向远设备', status: 'imported', review_reason: '' },
          { entry_id: 'BE-2', account_label: '工行基本户', bank_txn_id: null, direction: 'outflow', booked_on: '2026-04-02', amount: '5000.00', counterparty: '向远设备', status: 'pending_identity', review_reason: '缺少稳定银行流水号' },
        ],
      };
    }
    if (url.startsWith('/api/reconciliation/candidates')) {
      return {
        decision_version: 0, total_candidates: 2, pending_count: 2, confirmed_count: 0, rejected_count: 0, ambiguous_count: 1,
        candidates: [
          {
            candidate_id: 'MC-1', kind: 'same_amount_ambiguous', status: 'pending', ambiguity_flag: true, score: 45,
            total_bank_amount: '30000.00', reasons: ['同额异主：银行流水对方与未结项对方不一致'],
            bank_summaries: [{ entry_id: 'BE-1', bank_txn_id: 'TXN-01', amount: '30000.00' }],
            item_summaries: [{ item_id: 'OI-2', source_ref: 'PR-02', counterparty: '甲公司', original_amount: '30000.00' }],
          },
          {
            candidate_id: 'MC-2', kind: 'split_1toN', status: 'pending', ambiguity_flag: false, score: 87,
            total_bank_amount: '50000.00', reasons: ['一对多拆分（1:2）：单笔流水等于 2 笔发票之和'],
            bank_summaries: [{ entry_id: 'BE-3', bank_txn_id: 'TXN-03', amount: '50000.00' }],
            item_summaries: [
              { item_id: 'OI-3', source_ref: 'AR-0610', counterparty: '海岚商贸', original_amount: '32000.00' },
              { item_id: 'OI-4', source_ref: 'AR-0620', counterparty: '海岚商贸', original_amount: '18000.00' },
            ],
          },
        ],
      };
    }
    if (url.startsWith('/api/reconciliation/decide')) {
      return {
        decision_version: 1, total_candidates: 2, pending_count: 1, confirmed_count: 0, rejected_count: 1, ambiguous_count: 1,
        candidates: [
          {
            candidate_id: 'MC-1', kind: 'same_amount_ambiguous', status: 'rejected', ambiguity_flag: true, score: 45,
            total_bank_amount: '30000.00', reasons: ['同额异主：银行流水对方与未结项对方不一致'],
            decision_by: 'CFO', decision_ref: 'REF-REJ-1',
            bank_summaries: [{ entry_id: 'BE-1', bank_txn_id: 'TXN-01', amount: '30000.00' }],
            item_summaries: [{ item_id: 'OI-2', source_ref: 'PR-02', counterparty: '甲公司', original_amount: '30000.00' }],
          },
          {
            candidate_id: 'MC-2', kind: 'split_1toN', status: 'pending', ambiguity_flag: false, score: 87,
            total_bank_amount: '50000.00', reasons: ['一对多拆分（1:2）：单笔流水等于 2 笔发票之和'],
            bank_summaries: [{ entry_id: 'BE-3', bank_txn_id: 'TXN-03', amount: '50000.00' }],
            item_summaries: [
              { item_id: 'OI-3', source_ref: 'AR-0610', counterparty: '海岚商贸', original_amount: '32000.00' },
              { item_id: 'OI-4', source_ref: 'AR-0620', counterparty: '海岚商贸', original_amount: '18000.00' },
            ],
          },
        ],
      };
    }
    if (url === '/api/reconciliation/allocations') {
      return {
        version: 1, count: 1, active_count: 1, reversal_count: 0,
        allocations: [{
          allocation_id: 'AL-1', kind: 'allocate', bank_entry_id: 'BE-1', open_item_id: 'OI-1',
          amount: '12000.00', reviewer: 'CFO', reference: 'REF-AL-1', evidence_note: '部分核销', is_reversed: false,
        }],
      };
    }
    if (url === '/api/reconciliation/allocations/reverse') {
      return {
        version: 2, count: 2, active_count: 0, reversal_count: 1,
        allocations: [
          { allocation_id: 'AL-1', kind: 'allocate', bank_entry_id: 'BE-1', open_item_id: 'OI-1', amount: '12000.00', reviewer: 'CFO', reference: 'REF-AL-1', is_reversed: true },
          { allocation_id: 'AL-2', kind: 'reverse', reverses_allocation_id: 'AL-1', bank_entry_id: 'BE-1', open_item_id: 'OI-1', amount: '12000.00', reviewer: 'AUDITOR', reference: 'REV-1', evidence_note: '冲销改配', is_reversed: false },
        ],
      };
    }
    throw new Error('Unexpected URL ' + url);
  },
};

vm.runInNewContext(js, { localPreview: true });
vm.runInNewContext(js, env);
const ui = window.ReconciliationUI;

(async () => {
  ui.enable(true);
  await $('reconRefresh').onclick();
  assert.equal(calls.length, 2);
  assert.match($('reconStatus').textContent, /未结项 1 条.*待核实 1 条/);
  const dumped = JSON.stringify($('reconBody').children);
  assert.match(dumped, /\[应付\] payment_request\/PR-01/);
  assert.match(dumped, /\[待人工核实·缺流水号\]/);

  $('reconBankBatch').value = 'BK-BATCH-02';
  $('reconBankCsv').value = '账户,银行流水号,方向,交易日,金额,对方户名,附言\n工行基本户,TXN-01,支出,2026-04-01,30000.00,向远设备,首期\n工行基本户,,支出,2026-04-03,1000.00,向远设备,无号';
  await $('reconBankForm').onsubmit({ preventDefault() {} });
  assert.equal(calls[2].url, '/api/bank-entries/import');
  assert.equal(calls[2].body.version, 2);
  assert.match($('reconStatus').textContent, /重复跳过 1 条，转人工核实 1 条/);

  // SG-09 候选生成与人工决定
  $('reconWindowDays').value = '30';
  await $('reconMatchBtn').onclick();
  assert.match($('reconStatus').textContent, /已生成 2 条对账候选（歧义 1 条）/);
  const candText = JSON.stringify($('reconCandidates').children);
  assert.match(candText, /歧义·禁自动入账/);
  assert.match(candText, /1:N 一对多拆分/);
  assert.equal($('reconDecideForm').hidden, false);

  $('reconCandSelect').value = 'MC-1';
  $('reconCandAction').value = 'reject';
  $('reconReviewer').value = 'CFO';
  $('reconReference').value = 'REF-REJ-1';
  $('reconNote').value = '经核实非同一主体';
  await $('reconDecideForm').onsubmit({ preventDefault() {} });
  assert.match($('reconStatus').textContent, /已记录人工拒绝.*MC-1.*v1/);
  assert.match(JSON.stringify($('reconCandidates').children), /已人工拒绝.*CFO\/REF-REJ-1/);

  // SG-10 核销台账与反向冲销
  await $('reconAllocRefresh').onclick();
  assert.match($('reconStatus').textContent, /核销台账 v1.*有效 1 条/);
  assert.equal($('reconReverseForm').hidden, false);
  $('reconRevSelect').value = 'AL-1';
  $('reconRevReviewer').value = 'AUDITOR';
  $('reconRevRef').value = 'REV-1';
  $('reconRevNote').value = '冲销改配';
  await $('reconReverseForm').onsubmit({ preventDefault() {} });
  assert.match($('reconStatus').textContent, /已完成反向冲销.*AL-1.*v2/);
  assert.match(JSON.stringify($('reconAllocBody').children), /反向冲销 → AL-1/);
  assert.equal($('reconReverseForm').hidden, true);

  await $('preflightBank').onclick();
  assert.match($('reconStatus').textContent,/预检通过，未保存.*可新增 1.*重复 1.*待核实 1/);
  $('reconOpenBatch').value = 'preview-open';
  $('reconOpenCsv').value = '合成';
  await $('preflightOpen').onclick();
  assert.equal(calls.at(-1).url, '/api/open-items/preview');
  assert.match($('reconStatus').textContent,/预检通过，未保存/);
  document['on' + 'sg:account-switch']({ detail: { phase: 'pending' } });
  assert.equal($('reconciliationPanel').hidden, true);
  assert.equal($('reconBody').children.length, 0);
  assert.equal($('reconCandidates').children.length, 0);
  assert.equal($('reconAllocBody').children.length, 0);
  assert.equal($('reconDecideForm').hidden, true);
  assert.equal($('reconReverseForm').hidden, true);
  console.log('PASS reconciliation panel (SG-08 + SG-09 + SG-10): imports, candidates, allocations, immutable reversal and account switch isolation');
})().catch(err => { console.error(err); process.exitCode = 1; });
