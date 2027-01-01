// Keyboard navigation never executes form actions or sends search text.
const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path');
const root=path.join(__dirname,'../app/static');
const {matchDestinations,jumpShortcut}=require(path.join(root,'studio.js'));
const read=file=>fs.readFileSync(path.join(root,file),'utf8');
const html=read('studio.html'),nav=html.match(/<nav [\s\S]+?<\/nav>/)[0];
const items=[{label:'经营驾驶舱',keywords:'首页'},{label:'合同审查',keywords:'PDF 条款'},
  {label:'付款演练',keywords:'试算 拆单'}];
assert.deepEqual(matchDestinations(items,'   '),items);
assert.deepEqual(matchDestinations(items,' 合同 '),[items[1]]);
assert.deepEqual(matchDestinations(items,'pDf'),[items[1]]);
assert.deepEqual(matchDestinations(items,'拆单'),[items[2]]);
assert.deepEqual(matchDestinations(items,'<svg onload=x>'),[]);
assert.deepEqual(matchDestinations(items,'['),[]);
assert.ok(jumpShortcut({key:'K',ctrlKey:true}));
assert.ok(jumpShortcut({key:'k',metaKey:true}));
assert.ok(!jumpShortcut({key:'k',ctrlKey:true,isComposing:true}));
assert.ok(!jumpShortcut({key:'k',ctrlKey:true,altKey:true}));
assert.ok(!jumpShortcut({key:'k'}));
const views=[...nav.matchAll(/data-view="(\w+)"/g)].map(m=>m[1]);
assert.equal(views.length,8);
assert.equal(new Set(views).size,8);
for(const view of views) assert.ok(html.includes('<section id="'+view+'"'));
assert.ok(!/data-case=|id="(?:save|reset|prepEnd|prepDownload)"/.test(nav));
assert.equal((nav.match(/rel="noopener"/g)||[]).length,2);
assert.match(html,/aria-keyshortcuts="Control\+K Meta\+K"/);
assert.ok(read('studio.css').includes('prefers-reduced-motion'));
