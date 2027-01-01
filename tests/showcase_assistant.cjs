// Offline DOM test for SG-37..41 Controlled Finance Assistant panel (assistant.js).
const assert = require('node:assert/strict');
const fs = require('node:fs'), vm = require('node:vm'), path = require('node:path');
const base = path.join(__dirname, '../app/static');
const html = fs.readFileSync(path.join(base, 'ingest.html'), 'utf8');
const js = fs.readFileSync(path.join(base, 'assistant.js'), 'utf8');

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
const env = {
  window, document, encodeURIComponent, Date,
  accountSwitchPending: false,
  workspaceAPI: async (url, body) => {
    if (url.startsWith('/api/policies/search')) {
      return {
        missing_basis: false, notice: '命中 1 条有效制度条款，同时标注 1 项新旧版本覆盖变更对照。',
        hits: [{ doc_id: 'POL-PAY', doc_version: 'v2.0', clause_no: '2.1', page: 1, quote: '2.1 审批起点 5000 元', quote_sha256: 'a'.repeat(64) }],
        conflicts: [{ doc_id: 'POL-PAY', kind: 'version_override', old_version: 'v1.0', new_version: 'v2.0', explanation: '新版覆盖旧版' }],
      };
    }
    if (url === '/api/assistant/executive-qa') {
      if (body.question.includes('利润')) {
        return { refused: true, answer_summary: '缺少完整复式记账科目，不得推算净利润。', metric_citations: [] };
      }
      return { refused: false, answer_summary: '资金核查完成', metric_citations: [{ label: '可用资金', value: '152000.00', source_service: 'GET /api/cockpit/overview', recomputable_ref: 'cockpit' }] };
    }
    if (url === '/api/alerts') {
      return { open_count: 1, claimed_count: 0, closed_count: 0, alerts: [{ alert_id: 'ALT-1', category: 'due_payable', severity: 'high', title: '到期应付', status: 'open', assignee: null, evidence_ref: 'OI-1' }] };
    }
    if (url === '/api/alerts/scan') {
      return { created_count: 1, skipped_duplicates: 0, external_message_sent: false };
    }
    if (url === '/api/treasury/plans/confirmations') {
      return { auto_transfer_triggered: false, confirmations: [{ confirmation_id: 'TPC-1', plan_id: 'PLAN-TRANSFER-ONLY', as_of: '2026-06-25', horizon_end: '2026-06-30', reviewer: 'app1', reference: 'REF-1', confirmed_plan_summary: { locked_items_moved: 0 } }] };
    }
    if (url === '/api/collab-review') {
      return { count: 1, reviews: [{ review_id: 'CRV-1', case_ref: 'COL-01', version: 3, status: 'human_taken_over', recheck_count: 1, human_taken_over: true, human_reviewer: 'app1', late_attempts_blocked: [{ rejected: true }], final_disposition: 'hold_manual' }] };
    }
    throw new Error('Unexpected URL ' + url);
  },
};

vm.runInNewContext(js, { document: { body: { dataset: { preview: '1' } } } });
vm.runInNewContext(js, env);
const ui = window.AssistantUI;

(async () => {
  // 1. 审计岗：只读可见，无站内写动作按钮
  $('asMode').value = 'policy';
  ui.sync({ company: '澄海设备', actor: 'aud1', role: 'auditor', member_version: 1, audit_day: '2026-06-30' }, true);
  assert.equal($('assistantPanel').hidden, false);
  assert.equal($('asAction').hidden, true);
  $('asQuery').value = '审批起点';
  await $('asRun').onclick();
  assert.match($('asStatus').textContent, /新旧版本覆盖/);

  // 2. 主管问答拒绝无总账利润推算
  $('asMode').value = 'qa';
  $('asMode').onchange();
  $('asQuery').value = '本月净利润是多少？';
  await $('asRun').onclick();
  assert.equal($('asStatus').dataset.error, 'true');
  assert.match($('asStatus').textContent, /已拒绝无法核验请求/);

  // 3. 经办岗在待办视图可见扫描按钮，审计岗不可见
  $('asMode').value = 'alerts';
  $('asMode').onchange();
  assert.equal($('asAction').hidden, true);
  ui.sync({ company: '澄海设备', actor: 'op1', role: 'operator', member_version: 1, audit_day: '2026-06-30' }, true);
  assert.equal($('asAction').hidden, false);
  await $('asAction').onclick();
  assert.match($('asStatus').textContent, /站内风险待办/);

  // 4. 资金调度留痕（auto_transfer_triggered=false）与协同复核接管防覆盖
  $('asMode').value = 'plan';
  $('asMode').onchange();
  await $('asRun').onclick();
  assert.match($('asStatus').textContent, /auto_transfer_triggered=false/);

  $('asMode').value = 'collab';
  $('asMode').onchange();
  await $('asRun').onclick();
  assert.match(JSON.stringify($('asBody').children), /已接管\(app1\)/);

  // 5. 账户切换立即清空隐藏
  document['on' + 'sg:account-switch']({ detail: { phase: 'pending' } });
  assert.equal($('assistantPanel').hidden, true);
  assert.equal($('asBody').children.length, 0);
  console.log('PASS SG-37..41 assistant UI: policy conflict, refused profit QA, RBAC alerts, non-transfer plan, human takeover and switch isolation');
})().catch(err => { console.error(err); process.exitCode = 1; });
