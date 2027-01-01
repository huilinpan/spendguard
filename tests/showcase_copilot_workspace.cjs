// Front-end only. Validate query families, context boundaries and proof binding.
const assert=require('node:assert/strict');
const {examples,alternate,followUps,chartQuestion,validAnswer,proofMatches}=require('../app/static/copilot.js');
assert.equal(new Set([...examples,...alternate]).size,12);
assert.equal(chartQuestion('11','技术研发'),'技术研发 11 月收支');
assert.equal(chartQuestion('01',''),'全公司 1 月收支');
const run='a'.repeat(24);
const state={revision:2,role:'auditor'};
const f={value:'9007199254740993.01',count:1,source_service:'risks',metric_key:'risks',scope_label:'全公司 · 2026-12',
  source_version:'2',as_of:'2026-12-31',evidence_digest:'a'.repeat(64),recompute_path:'/api/studio/proof/'+run+'/risks'};
const answer={run,event:'answer',facts:[f],scope:f.scope_label,calls:1,model_calls:0,tokens:0,cost:'0.00'};
const plan={run,scope:answer.scope,version:2,role:'auditor',tools:[{key:'risks'}]};
assert.ok(followUps(answer,'').includes('那技术研发部呢？'));
assert.ok(followUps(answer,'').includes('那11月呢？'));
assert.ok(!followUps(answer,'市场营销').some(q=>/技术研发|全公司/.test(q)));
assert.ok(followUps({...answer,scope:'技术研发 · 2026-12'},'').includes('那全公司呢？'));
for(const key of ['ap','pending','ar','budget','remaining','projected']) {
  const prompts=followUps({...answer,facts:[{...f,metric_key:key}]},'');
  assert.ok(prompts.length>0&&!prompts.some(q=>q.includes('11月')));
}
assert.ok(!followUps({...answer,facts:[{...f,as_of:'2026-01-31'}]},'').some(q=>/0月|12月/.test(q)));
assert.ok(validAnswer(answer,plan,1,state));
for(const patch of [{scope:'不匹配'},{calls:0},{facts:[f,f]},{facts:[]},{model_calls:1}])
  assert.ok(!validAnswer({...answer,...patch},plan,1,state));
for(const patch of [{scope_label:'其他部门'},{source_version:'1'},{recompute_path:'/api/studio/forget'},
  {source_service:'flows'},{recompute_path:'/api/studio/proof/'+run+'/cash'},{count:-1}])
  assert.ok(!validAnswer({...answer,facts:[{...f,...patch}]},plan,1,state));
assert.ok(!validAnswer(answer,plan,2,state));
assert.ok(!validAnswer(answer,plan,1,{...state,role:'admin'}));
const result={page:1,value:f.value,digest:f.evidence_digest,count:1,rows:[{}]};
assert.ok(proofMatches(f,result,1));
for(const patch of [{page:2},{value:'9007199254740993.00'},{count:2},{digest:'b'.repeat(64)},{rows:[]}])
  assert.ok(!proofMatches(f,{...result,...patch},1));
