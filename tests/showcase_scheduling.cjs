// Offline DOM test for enterprise constrained payment scheduling & offline policy signoff panel (SG-16).
const assert = require('node:assert/strict');
const fs = require('node:fs'), vm = require('node:vm'), path = require('node:path');
const base = path.join(__dirname, '../app/static');
const html = fs.readFileSync(path.join(base, 'ingest.html'), 'utf8');
const js = fs.readFileSync(path.join(base, 'scheduling.js'), 'utf8');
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
let simCallCount = 0;
const env = {
  window, document, $, localPreview: false, accountSwitchPending: false, identityEpoch: 0,
  refreshWorkspace() {},
  workspaceAPI: async (url, body) => {
    calls.push([url, body || null]);
    if (url === '/api/scheduling/simulate') {
      simCallCount++;
      if (simCallCount === 1) {
        return {
          feasible: true, simulation_only: true, requires_human_confirmation: true,
          baseline_min_balance: '5000.00', simulated_min_balance: '15000.00',
          total_schedule_cost: { amount: '330.00', currency: 'CNY' },
          locked_constraints: ['OB-PAY 六月工资（payroll）¥40000.00 锁定 2026-06-29'],
          infeasibility_reasons: [],
          uncertainty_warnings: ['方案依赖未确认预计回款 ¥50000.00（存在不确定性风险）'],
          moves: [
            { obligation_id: 'OB-PAY', label: '六月工资', category: 'payroll', amount: { amount: '40000.00' }, original_due_on: '2026-06-29', scheduled_on: '2026-06-29', shifted_days: 0, estimated_cost: { amount: '0.00' }, locked: true, reason: '刚性锁定' },
            { obligation_id: 'OB-SUP', label: '设备尾款', category: 'supplier', amount: { amount: '30000.00' }, original_due_on: '2026-06-25', scheduled_on: '2026-06-27', shifted_days: 2, estimated_cost: { amount: '330.00' }, locked: false, reason: '协商窗口内最小成本延后 2 天' },
          ],
        };
      }
      return {
        feasible: false, simulation_only: true, requires_human_confirmation: true,
        baseline_min_balance: '-5000.00', simulated_min_balance: '-5000.00',
        total_schedule_cost: { amount: '0.00', currency: 'CNY' },
        locked_constraints: ['OB-PAY 六月工资 锁定'],
        infeasibility_reasons: ['2026-06-30 预计最低结余 ¥-5000.00，低于安全底线 ¥0.00（缺口 ¥5000.00），刚性支出已锁定无法通过延期消除'],
        uncertainty_warnings: [], moves: [],
      };
    }
    if (url === '/api/policy/candidates') {
      return {
        version: 3,
        active_policy: { policy_version: 'POL-v1.0', split_threshold_cny: '2000.00', split_window_days: 30, require_independent_review: false },
        policy_history: [],
        candidates: [
          { candidate_id: 'PC-RELAX', proposed_policy_version: 'POL-v1.1-RELAX', status: 'rejected_relaxation', relaxes_any_rule: true, regression_passed: true, holdout_passed: true, defect_attribution: { true_policy_defect: 1 }, auto_published: false },
          { candidate_id: 'PC-GOOD', proposed_policy_version: 'POL-v2.0', status: 'draft_readonly', relaxes_any_rule: false, regression_passed: true, holdout_passed: true, defect_attribution: { true_policy_defect: 1 }, auto_published: false },
        ],
      };
    }
    if (url === '/api/policy/signoff') {
      assert.equal(body.version, 3);
      assert.equal(body.candidate_id, 'PC-GOOD');
      return {
        version: 5,
        active_policy: { policy_version: 'POL-v2.0', split_threshold_cny: '1500.00', split_window_days: 45, require_independent_review: true },
        policy_history: [
          { policy_version: 'POL-v2.0', split_threshold_cny: '1500.00', split_window_days: 45, signed_off_by: 'CRO-LI', reference: 'POL-SIGN-20', signed_on: '2026-06-24' },
        ],
        candidates: [
          { candidate_id: 'PC-GOOD', proposed_policy_version: 'POL-v2.0', status: 'published', relaxes_any_rule: false, regression_passed: true, holdout_passed: true, defect_attribution: { true_policy_defect: 1 }, auto_published: false },
        ],
      };
    }
    throw new Error('Unexpected URL ' + url);
  },
};

vm.runInNewContext(js, { localPreview: true });
vm.runInNewContext(js, env);
const ui = window.SchedulingUI;

(async () => {
  ui.enable(true);
  $('asOf').value = '2026-06-24';
  $('schedHorizonEnd').value = '2026-06-30';
  $('schedOpening').value = '35000.00';
  $('schedBuffer').value = '10000.00';
  $('schedPayload').value = JSON.stringify({ obligations: [{ obligation_id: 'OB-PAY', label: '六月工资', counterparty: '员工', category: 'payroll', amount: '40000.00', original_due_on: '2026-06-29', negotiable: false }], inflows: [] });

  // 1. 可行排程模拟：锁工资 + 延后 2 天成本 330 + 不确定性警示
  await $('schedSimBtn').onclick();
  assert.match($('schedStatus').textContent, /simulation_only=true/);
  assert.match(JSON.stringify($('schedBody').children), /¥330\.00/);
  assert.match(JSON.stringify($('schedBody').children), /不确定性风险/);

  // 2. 不可行排程模拟：展示明确缺口原因
  await $('schedSimBtn').onclick();
  assert.equal($('schedStatus').dataset.error, 'true');
  assert.match(JSON.stringify($('schedBody').children), /缺口 ¥5000\.00/);

  // 3. 策略候选读取 + 人工签发发布并保留历史
  await $('polRefreshBtn').onclick();
  assert.equal($('polSignForm').hidden, false);
  assert.match(JSON.stringify($('polBody').children), /PC-RELAX.*禁止发布/);

  $('polSignSelect').value = 'PC-GOOD';
  $('polSignAction').value = 'publish';
  $('polSignReviewer').value = 'CRO-LI';
  $('polSignRef').value = 'POL-SIGN-20';
  $('polSignNote').value = '双验证通过';
  await $('polSignForm').onsubmit({ preventDefault() {} });
  assert.match($('polStatus').textContent, /POL-v2\.0.*¥1500\.00/);
  assert.match(JSON.stringify($('polBody').children), /已保留历史生效版本/);

  // 4. 账户切换隔离
  document['on' + 'sg:account-switch']({ detail: { phase: 'pending' } });
  assert.equal($('schedulingPanel').hidden, true);
  assert.equal($('schedBody').children.length, 0);
  assert.equal($('polBody').children.length, 0);
  console.log('PASS scheduling & offline policy panel (SG-16): locked payroll, cost/uncertainty, infeasible diag, manual signoff and switch isolation');
})().catch(err => { console.error(err); process.exitCode = 1; });
