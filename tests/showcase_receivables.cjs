// Offline DOM test for enterprise AR aging, promises, disputes & local collection draft panel (SG-11).
const assert = require('node:assert/strict');
const fs = require('node:fs'), vm = require('node:vm'), path = require('node:path');
const base = path.join(__dirname, '../app/static');
const html = fs.readFileSync(path.join(base, 'ingest.html'), 'utf8');
const js = fs.readFileSync(path.join(base, 'receivables.js'), 'utf8');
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
const sampleResp = {
  as_of: '2026-06-24', receivables_version: 2, allocation_version: 0,
  total_original: { amount: '50000.00' }, total_allocated: { amount: '0.00' },
  total_remaining: { amount: '50000.00' }, total_overdue: { amount: '50000.00' },
  total_disputed: { amount: '8000.00' }, total_promised: { amount: '50000.00' },
  promises_reduce_real_ar: false,
  buckets: [{ bucket: '1_30', label: '逾期 1–30 天', count: 2, remaining_amount: { amount: '50000.00' }, disputed_amount: { amount: '8000.00' } }],
  customers: [{ counterparty: '海岚商贸', remaining_total: { amount: '50000.00' } }],
  invoices: [
    { source_ref: 'AR-0610', counterparty: '海岚商贸', overdue_days: 14, settled: false, original_amount: { amount: '32000.00' }, allocated_amount: { amount: '0.00' }, remaining_amount: { amount: '32000.00' }, disputed_amount: { amount: '8000.00' }, broken_promise: false },
    { source_ref: 'AR-0620', counterparty: '海岚商贸', overdue_days: 4, settled: false, original_amount: { amount: '18000.00' }, allocated_amount: { amount: '0.00' }, remaining_amount: { amount: '18000.00' }, disputed_amount: { amount: '0.00' }, broken_promise: false },
  ],
  drafts: [],
};
const env = {
  window, document, $, localPreview: false, accountSwitchPending: false, identityEpoch: 0,
  encodeURIComponent, refreshWorkspace() {},
  workspaceAPI: async (url, body) => {
    calls.push({ url, body });
    if (url.startsWith('/api/receivables/aging')) return sampleResp;
    if (url.startsWith('/api/receivables/drafts')) {
      return {
        ...sampleResp,
        receivables_version: 3,
        drafts: [{ draft_id: 'CD-1', subject: '【对账与回款确认·本地草稿】海岚商贸', author: 'AR01', created_on: '2026-06-24', sent: false }],
      };
    }
    throw new Error('Unexpected URL ' + url);
  },
};

vm.runInNewContext(js, { localPreview: true });
vm.runInNewContext(js, env);
const ui = window.ReceivablesUI;

(async () => {
  ui.enable(true);
  $('asOf').value = '2026-06-24';
  await $('arRefreshBtn').onclick();
  assert.match($('arStatus').textContent, /真实未结应收 ¥50000\.00.*承诺不冲减真实应收/);
  assert.match(JSON.stringify($('arBody').children), /\[逾期 14 天\].*AR-0610/);
  assert.equal($('arDraftForm').hidden, false);

  $('arDraftCustomer').value = '海岚商贸';
  $('arDraftAuthor').value = 'AR01';
  await $('arDraftForm').onsubmit({ preventDefault() {} });
  assert.match($('arStatus').textContent, /sent=false，未发送/);
  assert.match(JSON.stringify($('arBody').children), /本地草稿·未发送/);

  document['on' + 'sg:account-switch']({ detail: { phase: 'pending' } });
  assert.equal($('receivablesPanel').hidden, true);
  assert.equal($('arBody').children.length, 0);
  assert.equal($('arDraftForm').hidden, true);
  console.log('PASS receivables panel (SG-11): aging buckets, promise non-offset, local draft (unsent) and switch isolation');
})().catch(err => { console.error(err); process.exitCode = 1; });
