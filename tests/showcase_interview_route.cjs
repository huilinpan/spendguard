'use strict';
const assert=require('node:assert/strict');
const {prepSteps,prepLabels,prepSchedule}=require('../app/static/prep.js');
const steps=prepSchedule(prepSteps);
assert.deepEqual(steps.map(x=>x.time),['0:00–0:30','0:30–1:15','1:15–2:15','2:15–3:15','3:15–5:00']);
assert.deepEqual(steps.map(x=>x.view),['home','assistant','contract','inspection','workflow']);
assert.deepEqual(steps.map(x=>x.title),['经营驾驶舱','财务助手','合同审查','表格查账','付款演练']);
for(const [i,mark] of ['30 笔','技术研发','3.2','第 5 行','49,999.99'].entries()) {
  assert.ok(steps[i].action.length>5);
  assert.ok(steps[i].expected.includes(mark));
}
assert.deepEqual(prepSchedule(prepSteps),steps);
assert.equal(steps.at(-1).end,300);
assert.deepEqual(prepSchedule([['x','x','do','result',61]]).map(x=>x.time),['0:00–1:01']);
assert.equal(Object.keys(prepLabels).length,10);
console.log('Five steps, 300 seconds, ten existing readiness checks.');
