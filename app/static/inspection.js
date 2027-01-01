// Local interview workspace. Nothing is persisted between reloads.
function findChecks(items,rule,status,query) {
  const key=query.trim().toLowerCase();
  return items.filter(r=>(!rule||r.key===rule)&&(!status||r.state===status)&&
    [r.ref,r.party,r.invoice,r.contract,r.title].join(' ').toLowerCase().includes(key));
}
function encoded(bytes) {
  let text='';
  for(let i=0;i<bytes.length;i+=16384) text+=String.fromCharCode(...bytes.subarray(i,i+16384));
  return btoa(text);
}
// Source numbers need not be consecutive (blank lines and workbook gaps).
function tracePage(rows,number,pageSize) {
  const index=rows.findIndex(r=>r.row===number);
  return index<0?-1:Math.floor(index/pageSize);
}
function excludedReplays(book,hit) {
  if(hit.key!=='split') return [];
  const sources=new Set(hit.sources);
  return book.findings.filter(f=>f.key==='replay'&&!sources.has(f.row)&&f.sources.some(n=>sources.has(n)));
}
function sameSheet(a,b) {
  return a&&a.digest===b.digest&&a.sheet===b.sheet&&
    Object.keys(a.mapping).length===Object.keys(b.mapping).length&&
    Object.keys(a.mapping).every(k=>a.mapping[k]===b.mapping[k]);
}
// Compare two confirmed results by physical row and rule. Never recompute a monetary value.
function compareBooks(previous,current) {
  if(!sameSheet(previous,current)) return null;
  const oldRows=new Map(previous.rows.map(r=>[r.row,r]));
  const edits=[];
  for(const r of current.rows) {
    const old=oldRows.get(r.row);
    if(!old) return null;
    for(const key of Object.keys(r.raw)) {
      if(old.raw[key]===r.raw[key]) continue;
      const normalized=(key==='amount'||key==='face')&&old[key]!==r[key];
      edits.push({row:r.row,key,before:normalized?old[key]:old.raw[key],after:normalized?r[key]:r.raw[key]});
    }
  }
  if(!edits.length) return null;
  const id=f=>f.row+'-'+f.key;
  const before=new Set(previous.findings.map(id)),after=new Set(current.findings.map(id));
  return {edits,prior:previous.findings.length,
    removed:previous.findings.filter(f=>!after.has(id(f))),
    added:current.findings.filter(f=>!before.has(id(f))),
    kept:current.findings.filter(f=>before.has(id(f)))};
}
if(typeof module!=='undefined') module.exports={findChecks,encoded,tracePage,excludedReplays,compareBooks};
else window.StudioInspection=({$,el,button,api,task,notice,modal,inside,drawer,details,money,get,navigate})=>{
  let identity='',source,preview,book,filename='',dirty=false,sample,origin='demo';
  let marks=new Map(),page=0,listPage=0;
  let trace=null,previous=null,delta=null;
  const rowsPerPage=12;
  function resetSheet() {
    discardResults();
    inside.replaceChildren();
    $('runInspection').disabled=true;
    source=preview=book=null;filename='';dirty=false;page=0;origin='demo';
    $('sheetFile').value='';
    for(const key of ['sheetGrid','sheetPager','tableChecks','sheetInfo','sheetName','sheetTab','fieldMap','riskList','riskSummary','riskScope','riskRule','mapLabel']) $(key).replaceChildren();
    $('riskSearch').value='';
    $('riskCount').textContent=get()?.counts.risks??'';
    $('riskState').value='';
    $('riskPager').replaceChildren();
    $('previewCard').hidden=true;
    $('uploadCard').hidden=$('requiredCard').hidden=false;
  }
  function reset() {
    resetSheet();sample=null;marks.clear();
    if(drawer.open) drawer.close();
    inside.replaceChildren();
  }
  function pager(host,total,current,draw) {
    const pages=Math.max(1,Math.ceil(total/rowsPerPage));
    const prev=button('上一页',()=>draw(current-1)),next=button('下一页',()=>draw(current+1));
    prev.disabled=current===0;next.disabled=current+1===pages;
    host.replaceChildren(prev,el('small',(current+1)+' / '+pages),next);
    host.hidden=pages===1;
  }
  function discardResults(editing=false) {
    clearTrace();
    previous=editing?(book||previous):null;
    book=delta=null;origin='demo';
    $('riskCount').textContent=get()?.counts.risks??'';
    $('fromSheet').disabled=true;
    for(const id of ['riskList','riskSummary','riskScope','riskPager','sheetDelta']) $(id).replaceChildren();
    $('sheetDelta').hidden=true;
    for(const key of marks.keys()) if(key.startsWith('sheet-')) marks.delete(key);
  }
  async function inspect(packet) {
    try {return await api('/inspection',packet);}
    catch(error) {
      if(error.status===409) resetSheet();
      throw error;
    }
  }
  async function prepare(packet,editing=false) {
    const data=await inspect(packet);
    discardResults(editing&&sameSheet(preview,data));preview=data;source=packet;dirty=false;
    $('uploadCard').hidden=$('requiredCard').hidden=true;
    $('previewCard').hidden=false;
    $('sheetName').textContent=filename;
    $('sheetInfo').textContent=(data.sheet?data.size+' 行明细 · '+data.headers.length+' 列':data.sheets.length+' 张可见工作表')+' · 文件摘要 '+data.digest.slice(0,12);
    $('sheetTab').replaceChildren(...data.sheets.map(name=>new Option(name,name)));
    if(!data.sheet) $('sheetTab').prepend(new Option('请选择工作表',''));
    $('mappingBox').hidden=!data.sheet;
    $('sheetTab').value=data.sheet;$('sheetTab').disabled=data.sheets.length===1;
    const fields=$('fieldMap');fields.replaceChildren();
    for(const [field,label] of Object.entries(data.fields)) {
      const wrap=el('label',label+(data.required.includes(field)?' *':''));
      const input=el('select');
      input.dataset.field=field;
      input.append(new Option('未选择','-1'),...data.headers.map((name,i)=>new Option((i+1)+' · '+name,String(i))));
      input.value=String(data.mapping[field]);wrap.append(input);fields.append(wrap);
    }
    const ignored=data.headers.filter((_,i)=>!Object.values(data.mapping).includes(i));
    $('mapLabel').textContent='列匹配　'+Object.values(data.mapping).filter(i=>i>=0).length+' / 9 个字段'+
      (ignored.length?'　未使用列：'+ignored.join('、'):'')+'　·　展开调整';
    $('mappingBox').open=Boolean(data.problems.length);
    $('runInspection').disabled=!data.ticket;
    const checks=$('tableChecks');
    checks.replaceChildren();
    checks.className=data.ticket?'valid':'invalid';
    if(data.ticket) {
      checks.append(el('b','✓ 全部行已通过格式检查。'),
        el('span',' 按人民币元计算。'+(data.mapping.face<0?'缺票面列，跳过超票面检查。':'')+
          (packet.edits.length?'已修订 '+packet.edits.length+' 项。':'')+'确认后核对重复、审批线与累计金额。'));
    }
    for(const issue of data.problems) checks.append(el('p',issue));
    if(data.errors.length) {
      checks.append(el('b',data.errors.length+' 处需修正，整表暂停查账。点击问题可在此页修订。'));
      for(const error of data.errors) {
        const line=data.rows.find(r=>r.row===error.row);
        checks.append(button('第 '+error.row+' 行 · '+data.fields[error.field]+'　'+error.message,
          ()=>edit(line,error.field),'issue'));
      }
    }
    if(previous) checks.append(el('p','上次查账有 '+previous.findings.length+' 条提示。'+
      (data.ticket?'确认并查账后可对照变化。':'修正错误并重新查账后可对照变化。'),'awaiting-check'));
    if(data.sheet) drawGrid(data.errors.length?tracePage(data.rows,data.errors[0].row,rowsPerPage):0);
    else {$('sheetGrid').replaceChildren();$('sheetPager').hidden=true;}
  }
  function drawGrid(index) {
    page=index;
    const keys=Object.keys(preview.fields).filter(k=>preview.mapping[k]>=0);
    const table=el('table'),head=table.createTHead().insertRow(),body=table.createTBody();
    const raw=preview.problems.length>0;
    if(raw) {
      $('sheetGrid').replaceChildren(el('p','请先完成列匹配。列名顺序与原表相同。','note'),
        el('p',preview.headers.map((n,i)=>(i+1)+' · '+n).join('　')));
      $('sheetPager').hidden=true;return;
    }
    head.append(...['行号',...keys.map(k=>preview.fields[k]),'操作'].map(v=>el('th',v)));
    for(const r of preview.rows.slice(page*rowsPerPage,(page+1)*rowsPerPage)) {
      const tr=body.insertRow();
      tr.dataset.row=r.row;tr.tabIndex=-1;
      if(trace?.number===r.row) tr.classList.add('located');
      tr.insertCell().textContent=r.row;
      for(const key of keys) {
        const cell=tr.insertCell();
        const amount=['amount','face'].includes(key);
        cell.textContent=key in r?(amount?money(r[key]):r[key]):r.raw[key]||'缺失';
        if(amount) cell.classList.add('num');
        if(!(key in r)) cell.classList.add('wrong');
        if(key in r.original){cell.classList.add('amended');cell.title='原值 '+r.original[key];}
      }
      tr.insertCell().append(button('修订',()=>edit(r),'link'));
    }
    $('sheetGrid').replaceChildren(table);
    for(const b of $('sheetTrace').querySelectorAll('[data-line]')) {
      b.setAttribute('aria-pressed',String(!!body.querySelector('.located')&&b.dataset.line===String(trace?.number)));
    }
    pager($('sheetPager'),preview.rows.length,page,drawGrid);
  }
  function edit(r,focus) {
    if(dirty){notice('请先应用列匹配。',true);return;}
    modal('修订第 '+r.row+' 行');
    inside.append(el('p','仅修改页面副本。币种须在源表核对。保存后请重新查账，比较提示变化。','note'));
    const grid=el('div','','edit-grid'), inputs=[];
    for(const [k,text] of Object.entries(r.raw)) {
      const label=el('label',preview.fields[k]),input=el('input');
      input.name=k;input.value=text;input.maxLength=120;input.disabled=k==='currency';
      label.append(input);
      if(k in r.original) label.append(el('small','原值 '+r.original[k]));
      inputs.push(input);grid.append(label);
    }
    inside.append(grid,button('保存并重新校验',()=>task(async()=>{
      const edits=source.edits.filter(e=>e.row!==r.row);
      for(const input of inputs) {
        const field=input.name;
        if(input.value!==(r.original[field]??r.raw[field])) edits.push({row:r.row,field,value:input.value});
      }
      const old=page;
      await prepare({...source,edits},true);
      if(!preview.errors.length) drawGrid(old);
      drawer.close();inside.replaceChildren();
      $('tableChecks').scrollTop=0;
      $('previewCard').scrollIntoView({block:'start'});
    }),'primary'));
    inputs.find(n=>n.name===focus)?.focus();
  }
  async function openFile(file,name) {
    resetSheet();
    if(!file||!file.size||file.size>2097152||!/[.](csv|xlsx)$/i.test(name)) throw {public:'请选择 2 MB 以内的 .xlsx 或 .csv 付款表。'};
    filename=name;
    await prepare({kind:name.toLowerCase().endsWith('.csv')?'csv':'xlsx',
      revision:get().revision,content:encoded(new Uint8Array(await file.arrayBuffer())),edits:[]});
  }
  $('chooseSheet').onclick=()=>$('sheetFile').click();
  $('sheetFile').onchange=e=>{
    const file=e.target.files[0];if(file)task(()=>openFile(file,file.name));
  };
  const zone=$('uploadZone');
  zone.ondragover=e=>{e.preventDefault();zone.classList.add('over');};
  zone.ondragleave=()=>zone.classList.remove('over');
  zone.ondrop=e=>{
    e.preventDefault();zone.classList.remove('over');
    const files=e.dataTransfer.files;
    if(files.length!==1){notice('每次请选择一个文件。',true);return;}
    const file=files[0];task(()=>openFile(file,file.name));
  };
  $('sampleSheet').onclick=()=>task(async()=>{
    const r=await fetch('/interview/payment-sample.xlsx',{cache:'no-store',redirect:'error'});
    if(!r.ok) throw {public:'样表加载失败，请检查启动版本。'};
    await openFile(await r.blob(),'合成付款明细.xlsx');
  });
  $('sheetTab').onchange=()=>task(async()=>{
    const choice=$('sheetTab').value;
    if(!choice) return;
    $('sheetTab').value=preview.sheet;
    discardResults();
    await prepare({...source,sheet:choice,mapping:{},edits:[]});
  });
  $('fieldMap').onchange=()=>{
    dirty=true;discardResults();$('runInspection').disabled=true;
    $('tableChecks').className='invalid';
    $('tableChecks').textContent='匹配已变更。应用后重新读取原表，原先的手动修订和核查结果会清空。';
    $('sheetGrid').replaceChildren();$('sheetPager').hidden=true;
  };
  $('applyMap').onclick=()=>task(async()=>{
    const mapping=Object.fromEntries([...$('fieldMap').querySelectorAll('select')].map(s=>[s.dataset.field,Number(s.value)]));
    await prepare({...source,mapping,edits:dirty?[]:source.edits});
  });
  $('discardSheet').onclick=()=>{resetSheet();inside.replaceChildren();notice('已移除导入表格与核查结果。');};
  $('runInspection').onclick=()=>task(async()=>{
    if(!preview?.ticket||dirty) return;
    const result=await inspect({...source,ticket:preview.ticket});
    if(!sameSheet(preview,result)||!result.summary) {
      resetSheet();
      throw {public:'来源不一致，请重新预览。'};
    }
    clearTrace();
    if(!book) delta=compareBooks(previous,result);
    previous=null;
    $('tableChecks').querySelector('.awaiting-check')?.remove();
    book=result;origin='sheet';await navigate('review');
  });

  async function loadDemo() {
    const rows=[];
    for(let p=1;p<=500;p++) {
      const d=await api('/rows?kind=risks&revision='+get().revision+'&page='+p);
      rows.push(...d.rows);
      if(rows.length===d.count) break;
    }
    sample=rows.map(r=>({id:'demo-'+r.ref,key:r.category,title:r.status,detail:r.detail,party:r.party,day:r.day,
      ref:r.links.at(-1),invoice:r.links[0],contract:r.links[1],amount:r.amount,original:r.ref,sources:r.links}));
  }
  function entries() {
    return (origin==='demo'?sample:book.findings.map(hit=>{
      const row=book.rows.find(r=>r.row===hit.row);
      return {...row,...hit,id:'sheet-'+hit.row+'-'+hit.key};
    })).map(r=>({...r,state:marks.get(r.id)||'待复核'}));
  }
  function clearTrace() {
    trace=null;
    $('sheetTrace').hidden=true;
    $('sheetTrace').replaceChildren();
    $('sheetGrid').querySelector('.located')?.classList.remove('located');
  }
  function focusRow(number) {
    const row=$('sheetGrid').querySelector('tr[data-row="'+number+'"]');
    if(!row) return;
    row.focus({preventScroll:true});
    row.scrollIntoView({block:'nearest',inline:'nearest'});
  }
  function jumpRow(number) {
    const index=tracePage(preview.rows,number,rowsPerPage);
    if(index<0) return;
    trace.number=number;
    drawGrid(index);
    const host=$('sheetTrace');
    const line=book.rows.find(r=>r.row===number);
    const replay=trace.excluded.includes(number);
    const info=el('div');
    info.append(el('b',trace.title+' · 第 '+number+' 行'+(replay?' · 重复未计入':'')),
      el('small',line.contract+' · '+line.ref+' · '+line.status+' ¥ '+money(line.amount)));
    const links=el('div',null,'trace-links');
    for(const n of [...trace.sources,...trace.excluded]) {
      const b=button('第 '+n+' 行'+(trace.excluded.includes(n)?' · 重复':''),()=>jumpRow(n));
      b.dataset.line=n;b.setAttribute('aria-pressed',String(number===n));
      links.append(b);
    }
    host.replaceChildren(info,button('← 返回风险详情',returnToRisk,'link'),links);
    host.hidden=false;
    $('sheetGrid').scrollLeft=0;
    host.scrollIntoView({block:'nearest'});
    focusRow(number);
  }
  async function locate(r,number) {
    const position={id:r.id,title:r.title,sources:r.sources,excluded:excludedReplays(book,r).map(f=>f.row),
      rule:$('riskRule').value,state:$('riskState').value,query:$('riskSearch').value,
      page:listPage,scroll:window.scrollY,offset:drawer.scrollTop,number};
    await task(async()=>{
      drawer.close();
      await navigate('inspection');
      if(book&&origin==='sheet') trace=position;
    });
    if(trace===position) jumpRow(number);
  }
  async function returnToRisk() {
    const position=trace;
    await task(()=>navigate('review'));
    if(!position||!book||origin!=='sheet'||$('review').hidden) return;
    const selected=$('riskList').querySelector('[aria-current="true"]');
    if(!selected||selected.dataset.risk!==position.id) return;
    selected.focus({preventScroll:true});
    window.scrollTo(0,position.scroll);
    selected.click();
    inside.querySelector('[data-source="'+position.number+'"]')?.focus({preventScroll:true});
    drawer.scrollTop=position.offset;
  }
  function sourceLink(hit,line,excluded=false) {
    const b=button('',()=>locate(hit,line.row),excluded?'trace-replay':'source-line');
    b.dataset.source=line.row;
    const main=el('span');
    main.append(el('b','第 '+line.row+' 行　'+line.ref+'　'+line.status+'　¥ '+money(line.amount)),
      el('small',line.day+'　'+line.party+'　'+line.contract+'　'+line.invoice));
    if(line.face) main.append(el('small','票面 '+money(line.face)+' 元'));
    for(const [field,value] of Object.entries(line.original))
      main.append(el('small',book.fields[field]+' 已修订　'+value+' → '+line.raw[field]));
    b.append(main,el('span','定位原行 →'));
    return b;
  }
  function showSources(hit) {
    const rows=new Map(book.rows.map(line=>[line.row,line]));
    const isSplit=hit.key==='split';
    const heading=isSplit?'计入累计的 '+hit.sources.length+' 行':'核查依据 · '+hit.sources.length+' 行';
    inside.append(el('b',heading,'trace-heading'),el('small',book.sheet+' · 文件摘要 '+book.digest.slice(0,12)));
    for(const n of hit.sources) inside.append(sourceLink(hit,rows.get(n)));
    const excluded=excludedReplays(book,hit);
    if(excluded.length) {
      const group=el('div',null,'trace-excluded');
      group.append(el('b','重复记录 · 未再计入'));
      for(const copy of excluded) group.append(el('small',copy.detail),sourceLink(hit,rows.get(copy.row),true));
      inside.append(group);
    }
  }
  function renderDelta() {
    const root=$('sheetDelta');
    root.replaceChildren();
    root.hidden=origin!=='sheet'||!delta;
    if(root.hidden) return;
    const value=(key,text)=>['amount','face'].includes(key)&&/^\d+\.\d{2}$/.test(text)?money(text):text;
    const change=e=>'第 '+e.row+' 行 · '+book.fields[e.key]+'　'+value(e.key,e.before)+' → '+value(e.key,e.after);
    const summary=el('div',null,'delta-summary');
    summary.append(el('b','修订前后 · 提示 '+delta.prior+' 条 → '+book.findings.length+' 条'),
      el('span',change(delta.edits[0])+(delta.edits.length>1?' 等 '+delta.edits.length+' 项':'')));
    const tags=el('div',null,'delta-tags');
    const label=f=>'第 '+f.row+' 行 '+f.title;
    const more=el('details');
    more.append(el('summary','查看全部修订与提示变化'));
    for(const e of delta.edits) more.append(el('p',change(e)));
    for(const [key,title] of [['removed','不再提示'],['added','新增'],['kept','仍有']]) {
      const list=delta[key];
      if(!list.length) continue;
      const example=list.find(f=>f.key==='split')||list[0];
      tags.append(el('span',title+' · '+label(example)+(list.length>1?' 等 '+list.length+' 条':''),'flag '+key));
      more.append(el('b',title+' '+list.length+' 条'));
      for(const hit of list) more.append(el('p',label(hit)+'　'+hit.detail));
    }
    more.append(el('small','按原表行号和规则类型对照前后两次查账。保留提示的依据以本次为准。'));
    root.append(summary,tags,more);
  }
  function openRisk(r) {
    modal(r.title+' · '+r.ref);
    inside.append(el('small',r.party+'　'+r.day),el('h2','¥ '+money(r.amount)),
      el('p',r.detail,'risk-detail'),el('p',r.action||'核查以下单据及审批依据。'));
    if(origin==='demo') {
      inside.append(button('查看原始风险记录 ↗',()=>details(r.original,()=>openRisk(r)),'link'));
      for(const ref of r.sources) inside.append(button(ref+' ↗',()=>details(ref,()=>openRisk(r)),'ref'));
    } else {
      showSources(r);
    }
    const bar=el('div','','buttons');
    for(const label of ['待复核','待补件','已核对']) {
      bar.append(button(label,()=>{marks.set(r.id,label);drawer.close();renderList(0);},r.state===label?'primary':''));
    }
    inside.append(el('p','本页跟进状态 · 不代表审批','note'),bar);
  }
  function renderList(index) {
    const list=findChecks(entries(),$('riskRule').value,$('riskState').value,$('riskSearch').value);
    index=Math.max(0,Math.min(index,Math.ceil(list.length/rowsPerPage)-1));
    listPage=index;
    $('resultSize').textContent='复核清单　'+list.length+' 条';
    const dest=$('riskList');dest.replaceChildren();
    if(!list.length) dest.append(el('p','当前范围没有匹配的记录。未命中规则不能证明付款安全。','note'));
    for(const r of list.slice(index*rowsPerPage,(index+1)*rowsPerPage)) {
      const b=button('',()=>openRisk(r),'risk-row');
      b.dataset.risk=r.id;
      if(r.id===trace?.id) b.setAttribute('aria-current','true');
      const name=el('span',r.party);
      name.append(el('small',(r.row?'第 '+r.row+' 行 · ':'')+r.ref+' · '+r.day));
      b.append(el('span',r.title,'flag '+r.key),name,el('b','¥ '+money(r.amount)),el('small',r.state+'　›'));
      dest.append(b);
    }
    pager($('riskPager'),list.length,listPage,renderList);
  }
  function renderCenter() {
    const imported=origin==='sheet';
    $('riskCount').textContent=imported?book.findings.length:sample.length;
    $('fromSheet').disabled=!book;
    $('fromSheet').setAttribute('aria-pressed',String(imported));
    $('fromDemo').setAttribute('aria-pressed',String(!imported));
    $('backSheet').textContent=preview?'返回表格':'导入明细';
    renderDelta();
    const metrics=$('riskSummary');metrics.replaceChildren();
    const info=book?.summary;
    const blocks=imported?[['独立申请',info.unique+' 笔'],['已付',money(info.paid)],['在途',money(info.pending)],
      ['待审',money(info.requested)],['涉及申请额',money(info.exposure)]]:
      [['待复核申请',sample.length+' 笔'],...get().distribution.map(d=>[d.name,d.count+' 笔'])];
    for(const [name,value] of blocks) {
      const block=el('div');block.append(el('small',name),el('strong',value));metrics.append(block);
    }
    $('riskScope').textContent=imported?filename+' / '+book.sheet+' · '+book.size+' 行，'+
      (book.size-info.unique)+' 行合并。涉及 '+info.affected+' 笔申请，按合同与申请号去重，重复记录不计入。'+
      (info.face_checked?'':'缺票面列，未查超票面。')+' 同日按行号先后核对，待审不作已付或在途历史。':
      '青屿智造 · 演示账本全部部门，按主要原因归类。点击记录可沿发票、申请和流水逐笔核对。';
    $('riskRule').replaceChildren(new Option('全部类型',''),...[...new Map(entries().map(r=>[r.key,r.title]))].map(([k,v])=>new Option(v,k)));
    const saved=imported&&trace;
    $('riskRule').value=saved?saved.rule:'';
    $('riskState').value=saved?saved.state:'';
    $('riskSearch').value=saved?saved.query:'';
    renderList(saved?saved.page:0);
    clearTrace();
  }
  $('fromSheet').onclick=()=>{if(book){origin='sheet';renderCenter();}};
  $('fromDemo').onclick=()=>task(async()=>{await loadDemo();origin='demo';renderCenter();});
  $('backSheet').onclick=()=>task(()=>navigate('inspection'));
  for(const id of ['riskRule','riskState','riskSearch']) $(id).oninput=()=>renderList(0);
  $('exportChecks').onclick=()=>{
    const record={source:origin,role:get().role,revision:get().revision,currency:'CNY',statusScope:'本机临时跟进，不代表审批',
      findings:entries()};
    if(origin==='sheet') Object.assign(record,{sheet:book.sheet,digest:book.digest,summary:book.summary,
      headers:book.headers,mapping:book.mapping,rows:book.rows});
    const url=URL.createObjectURL(new Blob([JSON.stringify(record,null,2)],{type:'application/json'}));
    const a=el('a');a.download='SpendGuard-'+origin+'-review.json';a.href=url;a.click();
    setTimeout(()=>URL.revokeObjectURL(url),3000);
  };
  window.addEventListener('pagehide',reset);
  return {async refresh(view) {
    const key=JSON.stringify([get().role,get().revision]);
    if(identity!==key){reset();identity=key;}
    if(view!=='inspection'&&view!=='review') clearTrace();
    if(view==='inspection'){
      $('sub').textContent='付款明细导入 · 校验字段与原始行';
      if(origin==='sheet'&&book) $('riskCount').textContent=book.findings.length;
    }
    if(view==='review'){
      $('sub').textContent='审批线 50,000 元 · 拆单窗口 30 天 · 人民币元';
      if(!book) origin='demo';
      if(origin==='demo') await loadDemo();
      renderCenter();
    }
  }};
};
