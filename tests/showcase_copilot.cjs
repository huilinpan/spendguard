const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict');
const root=path.resolve(__dirname,'../app/static');
const {readEvents,examples}=require(path.join(root,'copilot.js'));
const js=fs.readFileSync(path.join(root,'copilot.js'),'utf8');
const html=fs.readFileSync(path.join(root,'studio.html'),'utf8');
for(const [,id] of js.matchAll(/\$\('([^']+)'\)/g)) assert.ok(html.includes('id="'+id+'"'),id);
assert.ok(!/innerHTML|insertAdjacentHTML|localStorage|sessionStorage|eval\(/.test(js));
assert.equal(new Set(examples).size,6);
const plan={event:'plan',tools:[{key:'cash',label:'核对资金'}]};
const start={event:'start',key:'cash'},finish={event:'finish',key:'cash'};
const verified={event:'verified'},answer={event:'answer',summary:'期末资金'};
const valid=[plan,start,finish,verified,answer];
async function parse(events,extra='') {
  const text=events.map((e,i)=>JSON.stringify({run:'a',seq:i+1,...e})+'\n').join('')+extra;
  const bytes=new TextEncoder().encode(text);
  const stream=new ReadableStream({start(c){
    for(const b of bytes) c.enqueue(Uint8Array.of(b));
    c.close();
  }});
  const received=[];
  try {await readEvents(stream,e=>received.push(e));}
  finally {assert.equal(stream.locked,false);}
  return received;
}
(async()=>{
  assert.equal((await parse(valid)).at(-1).summary,'期末资金');
  assert.equal((await parse([{event:'refused'}])).length,1);
  assert.equal((await parse([plan,start,{event:'error'}])).length,3);
  for(const bad of [[],[answer],[plan,start],[plan,verified,answer],[plan,finish,verified,answer],
      [plan,{...start,run:'b'},finish,verified,answer],[plan,start,{...finish,seq:4},verified,answer],
      [plan,start,finish,answer],[...valid,answer],[plan,start,{...finish,key:'ar'},verified,answer]]) {
    await assert.rejects(parse(bad));
  }
  await assert.rejects(parse(valid,'{'));
  console.log('copilot streaming and wiring passed');
})().catch(e=>{console.error(e);process.exitCode=1;});
