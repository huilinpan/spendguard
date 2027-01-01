// Offline DOM verification for enterprise contract obligations and supplement UI (SG-05).
const assert = require('node:assert/strict');
const fs = require('node:fs'), vm = require('node:vm'), path = require('node:path');
const base = path.join(__dirname, '../app/static');
const html = fs.readFileSync(path.join(base, 'ingest.html'), 'utf8');
const js = fs.readFileSync(path.join(base, 'obligations.js'), 'utf8');
const nodes = {};
function element(tag) {
  return {
    tag, children: [], value: '', hidden: false, disabled: false, dataset: {}, textContent: '',
    querySelectorAll(name) { return this.children.flatMap(c => c.tag === name ? [c] : c.querySelectorAll(name)); },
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
let stateVersion = 0;
let docStatus = 'suggested';

const env = {
  window, document, $, localPreview: false, accountSwitchPending: false, identityEpoch: 0,
  URLSearchParams, confirm: () => true, invalidate() { env.invalidated = (env.invalidated || 0) + 1; },
  refreshWorkspace() {},
  FormData: function(form) { return Object.entries(form.formData || {}); },
  workspaceAPI: async (url, body) => {
    calls.push({ url, body });
    if (url.startsWith('/api/obligations/extract')) {
      stateVersion += 1;
      docStatus = 'suggested';
    } else if (url.startsWith('/api/obligations/confirm')) {
      stateVersion += 1;
      docStatus = body.action === 'revoke' ? 'revoked' : 'confirmed';
    }
    const active = docStatus === 'confirmed' ? [{
      node_id: 'N1', label: '预付款', source_doc_version: 'SUPP-01', amount: '60000.00', ratio: '0.5000',
      evidence: { page: 2, clause_no: '补充第1条', quote: '预付款调整为50% <script>' },
    }] : [];
    return {
      contract_no: 'HT-2026-0042', supplier: '合成供应商', version: stateVersion, as_of: '2026-03-15',
      documents: stateVersion ? [{
        version: stateVersion, proposal_id: 'a'.repeat(24), doc_version: 'SUPP-01', doc_role: 'supplement',
        effective_from: '2026-03-15', total_amount: '120000.00', status: docStatus, issues: [],
        confirmation: docStatus === 'suggested' ? null : {
          confirmed_on: '2026-03-15', reviewer: 'R1', reference: 'OB-REF-' + stateVersion,
        },
      }] : [],
      schedule: {
        confirmed_versions: docStatus === 'confirmed' ? ['V1.0', 'SUPP-01'] : ['V1.0'],
        pending_versions: docStatus === 'suggested' && stateVersion ? ['SUPP-01'] : [],
        not_yet_effective_versions: [],
        effective_total: '120000.00',
        active_obligations: active,
        diffs: docStatus === 'confirmed' ? [{
          node_id: 'N1', from_version: 'V1.0', to_version: 'SUPP-01',
          field_changes: ['比例 30% → 50%'], before_summary: '30%', after_summary: '50%',
        }] : [],
        pending_diffs: docStatus === 'suggested' && stateVersion ? [{
          node_id: 'N1', to_version: 'SUPP-01', field_changes: ['比例 30% → 50%'], after_summary: '50%',
        }] : [],
        conflicts: [],
        warnings: docStatus === 'suggested' && stateVersion ? ['存在待人工确认建议，未影响正式额度'] : [],
      },
    };
  },
};

vm.runInNewContext(js, { localPreview: true });
vm.runInNewContext(js, env);
const ui = window.ObligationUI;
const tick = () => new Promise(resolve => setImmediate(resolve));

(async () => {
  ui.enable(true);
  $('asOf').value = '2026-03-15';
  $('obContractNo').value = 'HT-2026-0042';
  await $('obRead').onclick();
  assert.match(calls[0].url, /contract_no=HT-2026-0042&as_of=2026-03-15/);
  assert.equal($('obSubmit').hidden, false);
  assert.equal($('obDecision').hidden, true);

  $('obSubmit').formData = {
    supplier: '合成供应商', doc_version: 'SUPP-01', doc_role: 'supplement', source_file: 'supp.txt',
    signed_on: '2026-03-10', effective_from: '2026-03-15', total_amount: '120000.00',
    source_text: '[[PAGE 2]]\n补充第1条 替代N1 预付款50%',
  };
  $('obSubmit').onsubmit({ preventDefault() {} });
  await tick();
  assert.equal(calls[1].body.version, 0);
  assert.equal(calls[1].body.contract_no, 'HT-2026-0042');
  assert.equal($('obDecision').hidden, false);
  assert.match($('obStatus').textContent, /待确认建议 1 份/);
  assert.equal($('obProposalId').children.length, 1);

  $('obDecision').formData = {
    proposal_id: 'a'.repeat(24), action: 'confirm', reviewer: 'R1', reference: 'OB-REF-2', note: '核对无误',
  };
  $('obDecision').onsubmit({ preventDefault() {} });
  await tick();
  assert.equal(calls[2].body.version, 1);
  assert.equal(calls[2].body.action, 'confirm');
  assert.match($('obStatus').textContent, /V1\.0 → SUPP-01/);
  const scheduleTexts = JSON.stringify($('obSchedule').children);
  assert.match(scheduleTexts, /第 2 页 · 补充第1条/);
  assert.match(scheduleTexts, /比例 30% → 50%/);

  $('obDecision').formData = {
    proposal_id: 'a'.repeat(24), action: 'revoke', reviewer: 'R1', reference: 'OB-REF-3', note: '作废重审',
  };
  $('obDecision').onsubmit({ preventDefault() {} });
  await tick();
  assert.equal(calls[3].body.action, 'revoke');
  assert.equal($('obDecision').hidden, true);
  assert.match($('obDocs').children[0].textContent, /已撤销/);

  const inflight = $('obRead').onclick();
  document['on' + 'sg:account-switch']({ detail: { phase: 'pending' } });
  await inflight;
  assert.equal($('obligationBook').hidden, true);
  assert.equal($('obDocs').children.length, 0);
  assert.equal($('obSchedule').children.length, 0);
  console.log('PASS contract obligation lookup, offline extract, confirm, revoke, diff display and switch isolation');
})().catch(err => { console.error(err); process.exitCode = 1; });
