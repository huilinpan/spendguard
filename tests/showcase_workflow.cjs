'use strict';
const assert=require('node:assert/strict');
const fs=require('node:fs');
const {visibleCases,timeline}=require('../app/static/workflow.js');
const items=Object.freeze([{owner:'operator'},{owner:'approver'},{owner:null}]);
assert.deepEqual(visibleCases(items,'mine','operator'),[items[0]]);
assert.deepEqual(visibleCases(items,'active','admin'),items.slice(0,2));
assert.deepEqual(visibleCases(items,'ended','admin'),[items[2]]);
assert.deepEqual(visibleCases(items,'mine','auditor'),[]);
assert.deepEqual(visibleCases(items,'','cashier'),items);
const steps=(state,elevated)=>timeline({state,elevated}).map(([k])=>k);
assert.deepEqual(steps('returned',true),['returned','review','elevated','checked','closed']);
assert.deepEqual(steps('checked',false),['review','checked','closed']);
for(const state of ['rejected','withdrawn']) assert.deepEqual(steps(state,true),[state]);
const source=fs.readFileSync(require.resolve('../app/static/workflow.js'),'utf8');
const page=fs.readFileSync(require.resolve('../app/static/studio.html'),'utf8');
for(const [,id] of source.matchAll(/\$\('(wf\w+)'\)/g)) assert.equal(page.split('id="'+id+'"').length,2,id);
assert.doesNotMatch(source,/innerHTML|insertAdjacentHTML|localStorage|sessionStorage|parseFloat|\bNumber\(|\/save\b|\/reset\b/);
assert.match(page,/id="wfSubmit"[^>]+disabled/);
assert.match(page,/id="wfCarry" disabled/);
for(const key of ['contract','invoice','first','second','third']){
  assert.equal(page.split('name="'+key+'"').length,2,'original payment control '+key);
  assert.equal(page.split('name="wf_'+key+'"').length,2,'workflow control '+key);
}
