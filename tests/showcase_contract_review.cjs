// Browser-independent control checks. The separate Edge run exercises the actual HTTP service.
const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path'),vm=require('node:vm');
const read=name=>fs.readFileSync(path.join(__dirname,'../app/static/contract-review.'+name),'utf8');
const js=read('js'),html=read('html');
assert.doesNotMatch(js,/innerHTML|outerHTML|insertAdjacentHTML|localStorage|sessionStorage|indexedDB|eval\(/);
const layout=new Set([...html.matchAll(/ id="([^"]+)"/g)].map(m=>m[1]));
for(const m of js.matchAll(/\$\('([^']+)'\)/g)) assert.ok(layout.has(m[1]),m[1]);
class El {
  constructor(){this.children=[];this.dataset={};}
  append(...args){this.children.push(...args);}
  replaceChildren(...args){this.children=args;}
  setAttribute(k,v){this[k]=v;}
  scrollIntoView(){}
  focus(){}
}
const fields={};
const el=k=>fields[k]??=new El();
const events={},jobs=[];
const ctx={document:{getElementById:el,createElement:()=>new El()},
  window:{addEventListener:(k,v)=>events[k]=v},File,AbortController,crypto:require('node:crypto').webcrypto,btoa,
  fetch:(url,options)=>new Promise(resolve=>jobs.push({url,options,resolve}))};
vm.runInNewContext(js,ctx);
(async()=>{
  assert.ok(el('workspace').hidden);
  el('editSample').onclick();
  const text=el('raw').value;
  assert.ok(text.includes('30 日'));
  el('raw').value=text.replace('30 日','37 日');
  const sent=el('useText').onclick();
  for(let i=0;i<100&&!jobs.length;i++) await new Promise(r=>setTimeout(r,5));
  const {url,options,resolve}=jobs[0];
  assert.equal(url,'/api/contract-review/read');
  assert.equal(options.credentials,'omit');assert.equal(options.redirect,'error');
  const source=JSON.parse(options.body).source;
  assert.ok(Buffer.from(source.content_b64,'base64').toString().includes('37 日'));
  el('useText').onclick();
  assert.equal(jobs.length,1);
  events.pagehide();
  assert.equal(el('raw').value,'');assert.ok(options.signal.aborted);
  resolve({ok:true,json:async()=>({sha256:'invalid'})});
  await sent;
  assert.ok(el('workspace').hidden&&!el('notice').textContent);
  assert.equal(el('text').children.length,0);
  console.log('Contract controls, isolated transport, duplicate and stale responses passed');
})().catch(e=>{console.error(e);process.exitCode=1;});
