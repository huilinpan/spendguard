// The browser must select existing server values, even beyond JS integer precision.
const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path');
const root=path.join(__dirname,'../app/static');
const {monthPair,monthText,stepMonth}=require(path.join(root,'studio.js'));
const months=Array.from({length:12},(_,i)=>({
  month:String(i+1).padStart(2,'0'),income:'9007199254740993.01',cost:'0.10'
}));
assert.deepEqual(monthPair(months,'12','auto'),[months[11],months[10]]);
assert.deepEqual(monthPair(months,'01','auto'),[months[0],null]);
assert.deepEqual(monthPair(months,'01','12'),[months[0],months[11]]);
assert.deepEqual(monthPair(months,'03','03'),[months[2],months[1]]);
assert.deepEqual(monthPair(months,'04','10'),[months[3],months[9]]);
assert.deepEqual(monthPair(months,'99','99'),[months[11],months[10]]);
assert.deepEqual(monthPair([months[0],months[2]],'03','auto'),[months[2],null]);
assert.equal(monthText(months[0]),'1 月 · 回款 9,007,199,254,740,993.01 元 · 支出 0.10 元');
assert.equal(stepMonth('ArrowLeft',0,12),0);
assert.equal(stepMonth('ArrowRight',11,12),11);
assert.equal(stepMonth('ArrowLeft',7,12),6);
assert.equal(stepMonth('ArrowRight',7,12),8);
assert.equal(stepMonth('Home',5,12),0);
assert.equal(stepMonth('End',5,12),11);
assert.equal(stepMonth('Tab',5,12),null);
const code=fs.readFileSync(path.join(root,'studio.js'),'utf8');
assert.doesNotMatch(code,/(?:Number|parseInt|parseFloat|BigInt)\([^)]*\.(?:income|cost|total|amount)\b/);
const html=fs.readFileSync(path.join(root,'studio.html'),'utf8');
for(const id of ['flowMonth','compareMonth','lineMode','barMode','trend','monthInfo'])
  assert.ok(html.includes('id="'+id+'"'));
