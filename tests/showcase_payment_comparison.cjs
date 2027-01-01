// Q5 uses only accepted decimal strings. No business decision is made here.
const assert=require('node:assert/strict');
const {paymentView,comparable}=require('../app/static/studio.js');
const {firstRisk}=require('../app/static/workflow.js');
const input={contract:'HT-001',revision:1,invoice:'65000',first:'20000.0',second:'18000',third:'12000'};
const assessment={total:'50000.00',line:'50000.00',hits:['split']};
const view=paymentView(input,assessment,'split');
assert.equal(view.amounts.third,'12000.00');
assert.equal(view.amounts.first,'20000.00');
assert.equal(view.amounts.second,'18000.00');
assert.equal(view.amounts.invoice,'65000.00');
assert.equal(view.amounts.total,assessment.total);
assert.equal(view.amounts.line,assessment.line);
assert.equal(paymentView({...input,third:'9007199254740993.01'},assessment,'split').amounts.third,'9007199254740993.01');
for(const key of ['first','second','third','invoice']) {
  const next=paymentView({...input,[key]:'11999.99'},assessment,'split');
  assert.ok(comparable(view,next));
  assert.notEqual(view.amounts[key],next.amounts[key]);
}
assert.ok(!comparable(null,view));
assert.ok(!comparable(view,paymentView(input,assessment,'clear')));
assert.ok(!comparable(view,paymentView({...input,revision:2},assessment,'split')));
assert.ok(!comparable(view,paymentView({...input,contract:'HT-002'},assessment,'split')));
const events=[{version:1,hits:[]},{version:2,hits:['excess','split']},{version:3,hits:[]}];
assert.equal(firstRisk(false,events),null);
assert.equal(firstRisk(true,[]),null);
assert.equal(firstRisk(true,[events[0]]),null);
assert.equal(firstRisk(true,events),events[1]);
assert.equal(firstRisk(true,[...events,{version:4,hits:['large']}]),events[1]);
assert.deepEqual(events.map(e=>e.version),[1,2,3]);
console.log('Q5 payment comparison and historical review OK');
