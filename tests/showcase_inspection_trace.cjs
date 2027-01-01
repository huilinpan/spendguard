// Evidence comes from the service. A later status can supersede an earlier source.
const assert=require('node:assert/strict');
const {tracePage,excludedReplays,compareBooks}=require('../app/static/inspection.js');
const rows=[2,5,9,19].map(row=>({row,amount:'9007199254740993.01',raw:{amount:'9007199254740993.01'}}));
assert.equal(tracePage(rows,9,2),1);
assert.equal(tracePage(rows,19,2),1);
assert.equal(tracePage(rows,3,2),-1);
const split={row:5,key:'split',sources:[2,5]},copy={row:9,key:'replay',sources:[5,9]};
const excess={row:19,key:'excess',sources:[19]};
const first={sheet:'第一张',digest:'A',mapping:{amount:4,ref:0},rows,findings:[split,copy,excess]};
assert.deepEqual(excludedReplays(first,split),[copy]);
assert.deepEqual(excludedReplays(first,copy),[]);
assert.deepEqual(excludedReplays(first,excess),[]);
assert.deepEqual(excludedReplays({...first,findings:[{...copy,key:'duplicate'}]},split),[]);
const after={...first,rows:rows.map(r=>r.row===19?{row:19,amount:'9007199254740993.00',raw:{amount:'9007199254740993'}}:r),
  findings:[copy,split]};
const delta=compareBooks(first,after);
assert.deepEqual(delta.edits,[{row:19,key:'amount',before:'9007199254740993.01',after:'9007199254740993.00'}]);
assert.deepEqual(delta.removed,[excess]);
assert.deepEqual(delta.kept,[copy,split]);
assert.deepEqual(delta.added,[]);
assert.deepEqual(compareBooks(after,first).added,[excess]);
assert.equal(compareBooks(null,after),null);
assert.equal(compareBooks(first,first),null);
for(const changes of [{sheet:'第二张'},{digest:'B'},{mapping:{amount:5,ref:0}},{mapping:{ref:0}}]){
  assert.equal(compareBooks(first,{...after,...changes}),null);
}
const different={...after,findings:[{...excess,row:9},split,{...copy,key:'duplicate'}]};
assert.deepEqual(compareBooks(first,different).removed,[copy,excess]);
assert.deepEqual(compareBooks(first,different).kept,[split]);
assert.equal(first.rows.at(-1).raw.amount,'9007199254740993.01');
console.log('Inspection trace and revision checks passed');
