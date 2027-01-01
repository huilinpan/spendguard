// Exercise the real client handlers with deterministic, isolated API replies.
const assert = require('node:assert/strict');
const fs = require('node:fs'), vm = require('node:vm'), path = require('node:path');
const file = name => fs.readFileSync(path.join(__dirname, '../app/static', name), 'utf8');
const html = file('ingest.html'), elements = new Map(), calls = [];
function element(tag) {
  return {tag, children: [], dataset: {}, value: '', hidden: false, disabled: false,
    append(...nodes) { this.children.push(...nodes); },
    replaceChildren(...nodes) { this.children = nodes; },
    addEventListener(name, fn) { this['on' + name] = fn; }};
}
function $(id) {
  assert.ok(html.includes('id="' + id + '"'));
  if (!elements.has(id)) elements.set(id, element(id));
  return elements.get(id);
}
const document = {...element('doc'), body: {dataset: {}}, getElementById: $, createElement: element};
const window = {};
const money = amount => ({amount, currency: 'CNY'});
const plan = feasible => ({name:'P', plan_id: feasible ? 'A' : 'B', feasible,
  total_cost:money('1.00'), total_gap:money('0.00'), ending_balance:money('149.00'),
  min_consolidated_balance:money('149.00'), min_account_balance:money('10.00'),
  daily_series:[], conflicts:[], transfer_suggestions:[], schedule_moves:[], assumptions:[]});
let exported, pending;
async function workspaceAPI(url, data) {
  calls.push({url, data});
  if (url.startsWith('/api/close/workpapers?')) {
    const qs = new URLSearchParams(url.split('?')[1]), v = Number(qs.get('version'));
    return {versions:[1,2].map(version => ({version,as_of:'2026-06-20'})),
      workpaper:{meta:{period:'2026-06', saved:!!v, version:v, as_of:'2026-06-20'},
        ready_for_close_review:true, formal_close_executed:false, cash_movement_report:{accounts:[]},
        open_variance_report:{blocking_close_count:0}, receivables_balance_report:{},
        payables_balance_report:{}, bank_reconciliation_report:{}, internal_transfer_report:{}}};
  }
  if (url.startsWith('/api/close/workpapers/compare?')) return {
    reversal_summary:'v1 至 v2', diffs:[{field:'closing',delta:'100.01'}]};
  if (url === '/api/treasury/plans/confirmations') return {version:4, confirmations:[]};
  if (url === '/api/treasury/plans/compare') return {
    baseline:plan(false), candidates:[plan(true)], recommended_plan_id:'A'};
  if (url === '/api/policies/docs') return {version:3, documents:[], restricted_count:0};
  if (url === '/api/collab-review') return {count:1,reviews:[{review_id:'T',case_ref:'R',version:3}]};
  if (url === '/api/alerts') return {version:2, alerts:[{alert_id:'X',title:'合成',status:'open'}]};
  if (url.startsWith('/api/policies/search?')) return new Promise(resolve => {pending = resolve;});
  if (data) return {version:4};
  throw new Error('Unexpected URL ' + url);
}
const context = {window,document,URLSearchParams,workspaceAPI,accountSwitchPending:false,
  location:{assign(url){exported=url;}}};
for (const name of ['treasury.js','assistant.js']) vm.runInNewContext(file(name),context);
const account = role => ({role,actor:role+'1',member_version:1,company:'同名合成企业',audit_day:'2026-06-20'});
const controls = () => $('asTools').children.flatMap(n => n.tag === 'label' ? n.children : [n]);
const button = text => controls().find(b => b.textContent === text);
const field = name => controls().find(c => c.name === name);
const as = window.AssistantUI;
async function mode(role, value) {
  $('asMode').value = value;
  as.sync(account(role),true);
  $('asMode').onchange();
  await as.runPrimary();
}
(async () => {
  $('trMode').value = 'workpaper';
  window.TreasuryUI.sync(account('auditor'),true);
  await window.TreasuryUI.load();
  $('trExport').onclick();
  assert.equal(exported,'/api/close/workpapers/export?period=2026-06&as_of=2026-06-20');
  $('trVersion').value = '1';
  await $('trVersion').onchange();
  assert.match(calls.at(-1).url,/period=2026-06&version=1$/);
  $('trExport').onclick();
  assert.equal(exported,'/api/close/workpapers/export?period=2026-06&version=1');
  await $('trCompare').onclick();
  assert.match(calls.at(-1).url,/from_version=1&to_version=2$/);
  assert.match(JSON.stringify($('trBody').children),/100\.01/);
  $('trAcctFilter').value = '合成甲';
  window.TreasuryUI.clear();
  assert.equal($('trVersion').children.length,0);
  assert.equal($('trAcctFilter').value,'');

  await mode('auditor','policy');
  assert.equal(button('发布制度新版本'),undefined);
  await mode('admin','policy');
  field('source_text').value = '[[PAGE 1]]\n1.1 合成';
  await button('发布制度新版本').onclick();
  assert.equal(calls.at(-2).data.version,3);
  assert.equal(calls.at(-2).data.allowed_roles.join(','),'admin');
  await mode('operator','alerts');
  await button('更新站内待办').onclick();
  assert.equal(calls.at(-2).data.action,'claim');
  assert.equal(calls.at(-2).data.alert_id,'X');
  await mode('auditor','plan');
  await button('只读比较方案').onclick();
  assert.equal(button('仅记录确认，不转账'),undefined);
  await mode('approver','plan');
  const confirm = button('仅记录确认，不转账');
  assert.ok(confirm.hidden);
  await button('只读比较方案').onclick();
  assert.equal(field('plan_id').children.length,1);
  const scenario = field('scenario');
  scenario.value += ' ';
  scenario.oninput();
  assert.ok(confirm.hidden);
  await button('只读比较方案').onclick();
  await confirm.onclick();
  assert.equal(calls.at(-2).url,'/api/treasury/plans/confirm');
  assert.equal(calls.at(-2).data.version,4);
  assert.equal(calls.at(-2).data.plan_id,'A');
  assert.equal(calls.at(-2).data.scenario.obligations[0].amount,'150.00');
  await mode('approver','collab');
  await button('接管并永久锁定裁决').onclick();
  assert.equal(calls.at(-2).data.version,3);
  assert.equal(calls.at(-2).data.final_disposition,'hold_manual');
  await mode('operator','collab');
  assert.equal(button('接管并永久锁定裁决'),undefined);
  const stale = button('发起离线复核');
  $('asMode').value = 'policy';
  $('asMode').onchange();
  $('asQuery').value = '旧企业';
  const old = as.runPrimary();
  as.sync(account('cashier'),true);
  pending({notice:'stale',hits:[],conflicts:[]});
  await old;
  const count = calls.length;
  await stale.onclick();
  assert.equal(calls.length,count);
  assert.equal($('asQuery').value,'');
  assert.equal($('asBody').children.length,0);
  assert.equal($('asTools').children.length,0);
  assert.doesNotMatch($('asStatus').textContent,/stale/);
  console.log('PASS finance review: preview, version, compare, CSV, role-specific actions, frozen scenario, stale UI isolation');
})().catch(err => {console.error(err);process.exitCode=1;});
