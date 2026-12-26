// Execute the shipped page script with minimal elements and a real Blob. No browser or network.
const assert=require('node:assert/strict');
const fs=require('node:fs'), path=require('node:path'), vm=require('node:vm');
const site=path.join(__dirname,'..');
const html=fs.readFileSync(path.join(site,'app/static/evaluation.html'),'utf8');
const dataset=fs.readFileSync(path.join(site,'src/spendguard/app/assessment.json'),'utf8');
const source=html.split('<script>')[1].split('</script>')[0].replace('/*ASSESSMENT*/',dataset);
function element(tag){
  return {tag,children:[],dataset:{},attrs:{},append(...kids){this.children.push(...kids)},
    replaceChildren(...kids){this.children=kids},setAttribute(k,v){this.attrs[k]=String(v)}};
}
const nodes=Object.fromEntries([...html.matchAll(/ id="([^"]+)"/g)].map(m=>[m[1],element('div')]));
const buttons=[...html.matchAll(/data-filter="([^"]+)"/g)].map(m=>Object.assign(element('button'),{dataset:{filter:m[1]}}));
let file,revoked=0;
const document={getElementById:id=>nodes[id],querySelectorAll:q=>{assert.equal(q,'[data-filter]');return buttons},createElement:element};
const location={pathname:'/evaluation',search:''};
const history={replaceState:(_,__,path)=>{location.search=path.replace(location.pathname,'')}};
const context=()=>({document,Blob,history,location,URLSearchParams,URL:{createObjectURL(obj){file=obj;return 'blob:test'},revokeObjectURL(){revoked++}}});
vm.runInNewContext(source,context());
(async()=>{
  assert.equal(buttons.length,3);
  const all=nodes.items.children.slice(1).map(r=>r.href);
  assert.equal(new Set(all).size,9);
  for (const metric of nodes.metrics.children){
    const bars=metric.children[2].children;
    assert.deepEqual(bars.map(b=>b.href),all);
    assert.ok(bars.every(b=>b.title.includes(b.href.split('=')[1])));
  }
  for(const button of buttons){
    button.onclick();
    const key=button.dataset.filter;
    assert.equal(location.search,key==='all'?'':'?filter='+key);
    const csv=(await file.text()).split('\r\n');
    assert.equal(csv.length,{all:10,miss:2,fixed:3}[key]);
    assert.equal(nodes.items.children.length,csv.length);
    for(const [i,row] of csv.entries()){
      assert.equal(row.split(',').length,10);
      if(i) assert.ok(nodes.items.children[i].href.endsWith('='+row.split(',')[0]));
    }
    if(key==='miss')assert.match(csv[1],/^P4-06,.*否$/);
    if(key==='fixed')assert.deepEqual(csv.slice(1).map(s=>s.split(',')[0]).sort(),['P4-24','P4-28']);
    console.log('PASS',key,csv.length-1,'rows, CSV and page links match');
  }
  assert.equal(revoked,3);
  location.search='?filter=miss';
  vm.runInNewContext(source, context());
  assert.equal(nodes.items.children.length,2);
  assert.match(nodes.total.textContent,/1 \/ 9/);
  console.log('PASS restored filtered URL with 1/9 results');
  console.log('PASS 27 chart links in table order, three previous download URLs released');
})().catch(e=>{console.error(e);process.exitCode=1});
