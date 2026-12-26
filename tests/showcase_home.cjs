// Exercise the actual homepage controller offline with DOM doubles.
const fs=require('node:fs'),path=require('node:path'),vm=require('node:vm');
const assert=require('node:assert/strict');
const read=name=>fs.readFileSync(path.join(__dirname,'../app/static',name),'utf8');
const html=read('index.html');
assert.ok(!html.includes('这笔款，<br>之前付过吗'));
const nodes=Object.fromEntries([...html.matchAll(/<[^>]+ id="([^"]+)"[^>]*>/g)].map(([tag,id])=>[id,{
  hidden:tag.includes(' hidden'),href:tag.match(/href="([^"]+)"/)?.[1]
}]));
const groups={};
for(const k of ['topic','book']){
  const pattern=new RegExp('<button data-'+k+'="([^"]+)"[^>]*aria-pressed="(true|false)"','g');
  groups['[data-'+k+']']=[...html.matchAll(pattern)].map(([,value,pressed])=>({
    dataset:{[k]:value},pressed,setAttribute(key,state){assert.equal(key,'aria-pressed');this.pressed=state}
  }));
}
const topics=groups['[data-topic]'], books=groups['[data-book]'];
assert.equal(topics.length,3);assert.equal(books.length,4);
vm.runInNewContext(html.split('<script>')[1].split('</script>')[0],{
  document:{querySelectorAll:selector=>groups[selector],getElementById:id=>nodes[id]}
});
const active=()=>topics.filter(b=>!nodes[b.dataset.topic].hidden).map(b=>b.dataset.topic);
assert.deepEqual(active(),['documents']);
for(const button of topics){
  button.onclick();
  assert.deepEqual(active(),[button.dataset.topic]);
  assert.equal(nodes.enter.href,button.dataset.topic==='terms'?'/contract-demo?case=P4-06&view=replay':button.dataset.topic==='history'?'/ingest?book=paid':'/ingest?book=empty');
  assert.equal(nodes.enterLabel.textContent, {documents:'核对五份单据',terms:'查看合同调查',history:'核查付款记录'}[button.dataset.topic]);
  assert.deepEqual(topics.filter(b=>b.pressed==='true'),[button]);
}
console.log('PASS 3 topic selectors, initial view and exclusive active/visible state');
for(const b of books){
  b.onclick();
  assert.deepEqual(books.filter(x=>x.pressed==='true'),[b]);
  const k=b.dataset.book;
  assert.match(nodes.match.textContent,{paid:/已付款/,in_flight:/处理中/,empty:/没有找到/,missing:/无法判断/}[k]);
  for(const id of ['enter','bookLink'])assert.equal(nodes[id].href,'/ingest?book='+k);
}
topics[0].onclick();
assert.equal(nodes.enter.href,'/ingest?book=empty');
assert.equal(nodes.docLink.href,'/ingest?book=empty');
topics[2].onclick();
assert.equal(nodes.enter.href,'/ingest?book=missing');
assert.ok(html.includes('/contract-demo?case=P4-06&amp;view=replay'));
const entries=JSON.parse(read('contract-demo.html').split('const data=')[1].split(/\r?\n/)[0].trim().replace(/;$/,''));
const ref=entries.find(r=>r.id==='P4-06');
assert.ok(ref.lines[0].includes('24日') && ref.lines[1].includes('15日'));
assert.deepEqual(ref.viewed,['c2','c1']);
console.log('PASS 4 ledger states, consistent links, contract evidence and replay');
