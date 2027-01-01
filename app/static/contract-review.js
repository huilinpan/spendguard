// Browser search is a literal lookup within each extracted page. Offsets shared
// with the server count Unicode code points, not JavaScript UTF-16 units.
function findText(pages,term) {
  const query=term.trim(),hits=[];
  if(!query) return hits;
  const size=Array.from(query).length;
  for(const {number:page,text} of pages) {
    let cursor=0,point=0,index;
    while((index=text.indexOf(query,cursor))!==-1) {
      const start=point+Array.from(text.slice(cursor,index)).length;
      point=start+size;
      hits.push({page,start,end:point,quote:query});
      cursor=index+query.length;
    }
  }
  return hits;
}

function outline(pages) {
  const headings=[];
  for(const {number:page,text} of pages) {
    let point=0;
    for(const line of text.split('\n')) {
      const quote=line.trim();
      const match=/^(第[一二三四五六七八九十百零〇两0-9]{1,8}[条款章]|\d{1,3}(?:\.\d{1,3}){1,3}(?=[ 、．）)]|[\u4e00-\u9fff]|$))/.exec(quote);
      if(match&&!/^\d+(?:\.\d+)?\s*(?:元|万元|人民币|%|％|个月|天|日|年)/.test(quote)) {
        const start=point+line.length-line.trimStart().length;
        headings.push({page,start,end:start+Array.from(quote).length,quote,label:match[1]});
      }
      point+=Array.from(line).length+1;
    }
  }
  return headings;
}

const sourcePoints=new WeakMap();
function checkedQuote(data,f) {
  const p=data.pages.find(row=>row.number===f?.page);
  if(!p||p.kind!==f.kind||f.sha256!==data.sha256||!Number.isSafeInteger(f.start)||
     !Number.isSafeInteger(f.end)||f.start<0||f.end<=f.start||typeof f.quote!=='string') return false;
  if(!sourcePoints.has(p)) sourcePoints.set(p,Array.from(p.text));
  const chars=sourcePoints.get(p);
  return f.end<=chars.length&&chars.slice(f.start,f.end).join('')===f.quote;
}

function checkedAnswer(data,a,prior) {
  if(a.sha256!==data.sha256||!Array.isArray(a.citations)||a.citations.length>5||
     !['offline','local','fallback'].includes(a.mode)||typeof a.followup!=='boolean'||
     (a.followup&&!prior)||!a.citations.every(f=>checkedQuote(data,f))) return false;
  const first=a.citations[0];
  if(!first) return ['insufficient','refused'].includes(a.status)&&a.context===null;
  const matches=c=>c?.sha256===first.sha256&&c.page===first.page&&c.start===first.start;
  return ['grounded','risk'].includes(a.status)&&matches(a.context)&&(!a.followup||matches(prior));
}

if(typeof module!=='undefined'&&module.exports) module.exports={findText,outline,checkedQuote,checkedAnswer};
else (() => {
  const $=id=>document.getElementById(id);
  const main=$('main-content');
  const example=`[[PAGE 1]]
设备采购合同　｜　示例 SG-K-01

第一条　交易双方
甲方为示例采购公司，乙方为合成设备厂。

第二条　合同总价
设备共 10 台，含税合同总价为人民币 120000.00 元。

第三条　付款安排
3.1 合同签订后，买方支付合同总额的 60% 作为预付款。
3.2 剩余 40% 尾款在验收合格后 30 日内支付。

[[PAGE 2]]
第四条　交付与验收
4.1 乙方应当在合同生效之日起 15 日内送货。
4.2 甲方到货后 3 日内未提出书面异议，视为验收合格。

第五条　质保与维修
5.1 自验收合格之日起，设备质保期为 24 个月。

第六条　违约责任
6.1 逾期交付的，每日按未交付设备价款的 0.05% 支付违约金。`;
  const amendment=`[[PAGE 1]]
设备采购补充协议　｜　示例 SG-K-01-B
3.2 剩余 40% 尾款在验收合格后 15 日内支付。
5.1 自验收合格之日起，设备质保期为 36 个月。
7.1 收款账户变更必须经过双方书面确认。`;
  let docs={},context=null,activeTask=null,epoch=0,turns=0;
  let current=null,returnTo=null,hits=[],hitIndex=-1,headings=[];
  const pageName=p=>(p.kind==='section'?'文本段 ':p.kind==='marker'?'标记页 ':'第 ')+(p.number??p.page)+(p.kind==='pdf'?' 页':'');
  const locationOf=f=>pageName(f)+(f.clause?' · '+f.clause:'');
  const ref=f=>({sha256:f.sha256,page:f.page,start:f.start});
  const narrow=()=>matchMedia('(max-width:840px)').matches;
  function item(tag,text,cls) {
    const e=document.createElement(tag);
    if(text!=null) e.textContent=text;
    if(cls) e.className=cls;
    return e;
  }
  function action(text,handler,cls) {
    const b=item('button',text,cls);
    b.type='button';b.onclick=handler;return b;
  }
  function message(text='',bad=false) {
    $('notice').textContent=text;
    $('notice').dataset.error=String(bad);
  }
  function busy(on) {
    main.setAttribute('aria-busy',String(on));
    for(const el of [$('landing'),$('workspace')]) el.inert=on;
    $('clear').hidden=!on&&!docs.main;
  }
  async function run(task) {
    if(activeTask) return;
    const seq=++epoch;
    activeTask=new AbortController();
    message('正在本机核对原文…');busy(true);
    try {
      const apply=await task(activeTask.signal);
      if(seq!==epoch) return;
      message();apply();
    } catch(e) {
      if(seq!==epoch) return;
      message(e.public||'读取失败，请检查文件和本机服务。',true);
      $('notice').scrollIntoView({block:'center'});
    } finally {
      if(seq===epoch){activeTask=null;busy(false);}
    }
  }
  function fail(text) {throw Object.assign(new Error(),{public:text});}
  async function api(path,data,signal) {
    const r=await fetch('/api/contract-review/'+path,{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify(data),signal,credentials:'omit',cache:'no-store',redirect:'error'});
    const result=await r.json();
    if(!r.ok) fail(result.error||'请求未完成，请核对文件。');
    return result;
  }
  async function load(file,signal) {
    if(!file||file.size>6291456||!file.size) fail('请选择非空且不超过 6 MiB 的文件。');
    const bytes=new Uint8Array(await file.arrayBuffer());
    const hash=Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256',bytes)),x=>x.toString(16).padStart(2,'0')).join('');
    let raw='';
    for(let i=0;i<bytes.length;i+=32768) raw+=String.fromCharCode(...bytes.subarray(i,i+32768));
    const source={filename:file.name,content_b64:btoa(raw)};
    const data=await api('read',{source},signal);
    if(data.sha256!==hash) fail('原件摘要不一致，请重新读取。');
    return {source,data};
  }
  function setAnchor(f,origin='') {
    context=f?ref(f):null;
    $('anchor').textContent=f?'追问依据 · '+origin+' · '+locationOf(f):'独立提问';
    $('detach').hidden=!f;
    $('question').placeholder=f?'继续追问这条引文，或换个话题…':'例如，尾款何时支付？';
  }
  function emptyChat() {
    turns=0;setAnchor(null);
    $('question').value='';
    const welcome=item('div',null,'intro');
    welcome.append(item('h3','想核对哪一条约定？'),item('p','可以直接提问，也可以输入条款号。点引文查看上下文，再就这一条追问。'));
    const list=item('div',null,'starters');
    for(const [topic,q] of [['付款','验收后多久付尾款？'],['金额','合同总价是多少？'],['验收','验收有什么要求？'],['风险','有哪些风险？']]) {
      const b=action(null,()=>propose(q));
      b.append(item('b',topic),item('span',q));list.append(b);
    }
    welcome.append(list);
    $('dialog').replaceChildren(welcome);
  }
  function releaseOrigin() {
    if(returnTo) returnTo.removeAttribute('aria-current');
    returnTo=null;$('back').hidden=true;
  }
  function clearLookup() {
    hits=[];hitIndex=-1;$('find').value='';$('matches').textContent='';
    $('earlier').disabled=$('later').disabled=true;
    $('outline').value='';$('askClause').hidden=true;
  }
  function reset() {
    ++epoch;activeTask?.abort();activeTask=null;docs={};current=null;headings=[];
    releaseOrigin();clearLookup();
    for(const key of ['text','gaps','hash','scope','filename','page','findings','changes','riskCount','outline','changeKind']) $(key).replaceChildren();
    for(const key of ['sourceFile','otherFile','raw']) $(key).value='';
    $('filename').title='';$('askClause').hidden=true;$('changeKind').onchange=null;$('diffTools').hidden=true;
    $('zoom').setAttribute('aria-pressed','false');$('zoom').textContent='A+';
    $('text').dataset.zoom='false';$('which').value='main';
    $('local').checked=false;$('paste').open=false;$('otherOption').disabled=true;
    $('workspace').hidden=true;$('landing').hidden=false;
    emptyChat();busy(false);message();
  }
  const asText=(value,name)=>new File([value],name+'.txt',{type:'text/plain'});
  function start(file,isExample=false) {
    return run(async signal=>{
      const d=await load(file,signal);
      if(!d.data.risks.every(r=>checkedQuote(d.data,r.citation))) fail('风险引文不匹配，请重新读取。');
      return ()=>{
        docs={main:d};$('raw').value='';$('landing').hidden=true;$('workspace').hidden=false;
        $('exampleOther').hidden=!isExample;$('localOption').hidden=!d.data.local_available;
        emptyChat();tab('qa');readSource('main');renderRisks(d.data);
        message('已读取 '+d.data.pages.length+' 页或段 · 离线检索已就绪');
        main.querySelector('.mast').scrollIntoView({block:'start'});
      };
    });
  }
  function readSource(key,page,mark,origin) {
    const doc=docs[key],{source,data}=doc;
    $('which').value=key;
    clearLookup();
    if(current!==doc) {
      current=doc;
      $('filename').textContent=source.filename;
      $('filename').title=source.filename;
      $('scope').textContent=data.pages.length+' 页或段 · '+data.fragments+' 段原文 · 文件摘要';
      $('hash').textContent='SHA-256  '+data.sha256;
      $('gaps').hidden=!data.unread.length;
      $('gaps').textContent='未读页或段 '+data.unread.join('、')+'，请另行核对。';
      $('page').replaceChildren(...data.pages.map(p=>new Option(pageName(p),p.number)));
      headings=outline(data.pages);
      const menu=$('outline');
      menu.disabled=!headings.length;
      menu.replaceChildren(new Option(headings.length?'条款目录 · '+headings.length:'无编号条款',''));
      headings.forEach((h,i)=>{
        const label=Array.from(h.quote).slice(0,30).join('');
        const p=data.pages.find(row=>row.number===h.page);
        menu.add(new Option(pageName(p)+'　'+label,String(i)));
      });
    }
    if(page!=null) $('page').value=String(page);
    paint(mark);
    if(origin) {
      returnTo=origin;origin.setAttribute('aria-current','true');
      $('back').hidden=false;
    }
  }
  function centerMark() {
    const text=$('text'),mark=text.querySelector('mark');
    if(mark) text.scrollTop+=mark.getBoundingClientRect().top-text.getBoundingClientRect().top-text.clientHeight/3;
  }
  function paint(mark) {
    releaseOrigin();
    const pages=current.data.pages,i=$('page').selectedIndex,p=pages[i];
    $('prev').disabled=i===0;$('next').disabled=i===pages.length-1;
    const text=$('text');text.replaceChildren();text.scrollTop=0;
    if(!mark) {
      text.textContent=p.text||'此页未读取到正文，不能用于核对。';
      return;
    }
    const chars=Array.from(p.text),highlight=item('mark',mark.quote);
    text.append(document.createTextNode(chars.slice(0,mark.start).join('')),highlight,document.createTextNode(chars.slice(mark.end).join('')));
    centerMark();
  }
  function jump(delta) {
    if(!hits.length) return;
    hitIndex=(hitIndex+delta+hits.length)%hits.length;
    const hit=hits[hitIndex];
    $('matches').textContent=(hitIndex+1)+' / '+hits.length;
    $('page').value=String(hit.page);
    paint(hit);
  }
  $('find').oninput=()=>{
    const q=$('find').value.trim();
    hits=findText(current.data.pages,q);hitIndex=0;
    $('outline').value='';$('askClause').hidden=true;
    $('earlier').disabled=$('later').disabled=hits.length<2;
    if(hits.length) jump(0);
    else {$('matches').textContent=q?'未找到':'';paint();}
  };
  $('find').onkeydown=e=>{
    if(e.key==='Enter'&&!e.isComposing){e.preventDefault();jump(e.shiftKey?-1:1);}
  };
  $('earlier').onclick=()=>jump(-1);
  $('later').onclick=()=>jump(1);
  $('outline').onchange=()=>{
    const choice=$('outline').value;
    clearLookup();$('outline').value=choice;
    if(!choice) return paint();
    const heading=headings[Number(choice)];
    $('page').value=String(heading.page);paint(heading);
    $('askClause').hidden=current!==docs.main||!/^第|^\d{1,3}(?:\.\d{1,3}){1,2}$/.test(heading.label);
  };
  $('askClause').onclick=()=>{
    if(current!==docs.main||!$('outline').value) return;
    const label=headings[Number($('outline').value)].label;
    tab('qa');
    if(!$('question').value.trim()) {
      setAnchor(null);
      $('question').value=label.startsWith('第')?label+'的内容是什么？':label+' 条';
    } else message('已保留问题草稿。清空后可再次带入条款号。');
    $('question').focus();
  };
  $('zoom').onclick=()=>{
    const on=$('text').dataset.zoom!=='true';
    $('text').dataset.zoom=String(on);$('zoom').setAttribute('aria-pressed',String(on));
    $('zoom').textContent=on?'A−':'A+';centerMark();
  };
  $('back').onclick=()=>{
    if(returnTo?.isConnected) {
      returnTo.focus({preventScroll:true});
      returnTo.scrollIntoView({block:'center'});
    }
  };
  function locate(f,key,b) {
    readSource(key,f.page,f,b);
    if(narrow()) main.querySelector('.source').scrollIntoView({block:'start'});
  }
  function cite(f,key='main',origin='') {
    const b=action(null,()=>{
      if(!b.isConnected||!docs[key]||!checkedQuote(docs[key].data,f)) return;
      locate(f,key,b);
      if(origin) setAnchor(f,origin);
    },'cite');
    b.append(item('small',(key==='main'?'主合同':'对照文件')+' · '+locationOf(f)+'　定位原文 ↗'),document.createTextNode(f.quote));
    return b;
  }
  function tab(view) {
    for(const b of $('views').children) {
      const show=b.dataset.view===view;
      b.setAttribute('aria-pressed',String(show));$(b.dataset.view).hidden=!show;
    }
    // Only the comparison tab may open the second document.
    $('which').disabled=view!=='diff'||!docs.other;
    if(view!=='qa'&&$('outline').value) {clearLookup();paint();}
    if(view!=='diff'&&$('which').value==='other') readSource('main');
    if(returnTo?.closest('[hidden]')) paint();
  }
  function renderRisks(data) {
    $('riskCount').textContent=data.risk_count;
    const parent=$('findings');parent.replaceChildren();
    if(!data.risk_count) parent.append(item('p','已读范围内未命中当前筛查规则，仍需人工复核。'));
    if(data.risk_count>100) parent.append(item('p','仅展示前 100 条。'));
    for(const risk of data.risks) {
      const card=item('div',null,'card'),f=risk.citation;
      card.append(item('b',risk.title),cite(f),item('p',risk.suggestion));
      if(risk.code!=='instruction') card.append(action('就这条提问',()=>{
        tab('qa');setAnchor(f,'风险清单');readSource('main',f.page,f);
        $('question').focus();
      },'ask-risk'));
      parent.append(card);
    }
  }
  const labels={changed:'内容变化',new:'仅对照文件列出',unpaired:'仅主合同列出',ambiguous:'同号或同主题多处，需人工配对'};
  function renderChanges(other,result) {
    const changes=result.changes;
    if(result.main_sha256!==docs.main.data.sha256||result.other_sha256!==other.data.sha256||
       !changes.every(x=>Object.hasOwn(labels,x.kind)&&(x.before||x.after)&&
         (!x.before||checkedQuote(docs.main.data,x.before))&&(!x.after||checkedQuote(other.data,x.after))))
      fail('文件版本或引文不符，请重新选择对照文件。');
    docs.other=other;$('otherOption').disabled=false;$('which').disabled=false;
    readSource('main');
    const parent=$('changes'),filter=$('changeKind');
    $('diffTools').hidden=false;
    filter.replaceChildren(new Option('全部记录 · '+changes.length,''));
    for(const [kind,label] of Object.entries(labels)) {
      const count=changes.filter(x=>x.kind===kind).length;
      if(count) filter.add(new Option(label+' · '+count,kind));
    }
    filter.onchange=()=>{
      if(returnTo) {clearLookup();paint();}
      const rows=changes.filter(x=>!filter.value||x.kind===filter.value);
      parent.replaceChildren(item('p',other.source.filename+' · '+rows.length+' 条待核对记录','fine'));
      if(result.unread_main.length||result.unread_other.length) parent.append(item('p','存在未读页，差异仅限可读文字。'));
      if(!rows.length) parent.append(item('p','已读文字未检出差异，请核对未读页和原件。'));
      let cursor=0;
      function more() {
        const end=Math.min(cursor+25,rows.length);
        for(;cursor<end;cursor++) {
          const x=rows[cursor],card=item('div',null,'card');
          card.dataset.kind=x.kind;
          card.append(item('b',labels[x.kind]));
          if(x.before) card.append(cite(x.before));
          if(x.after) card.append(cite(x.after,'other'));
          parent.append(card);
        }
        if(cursor<rows.length) parent.append(action('再看 25 条',e=>{e.currentTarget.remove();more();}));
      }
      more();$('diff').scrollTop=0;
    };
    filter.onchange();
  }
  function compare(file) {
    return run(async signal=>{
      const other=await load(file,signal);
      if(signal.aborted) return;
      const result=await api('compare',{source:docs.main.source,other:other.source},signal);
      return ()=>renderChanges(other,result);
    });
  }
  function propose(q) {
    const input=$('question');
    if(input.value.trim()&&input.value.trim()!==q) {
      message('已保留草稿，请先发送或清空再选择问题。');input.focus();return;
    }
    input.value=q;return ask();
  }
  function ask() {
    const question=$('question').value.trim(),prior=context;
    if(!question||!docs.main) return;
    return run(async signal=>{
      const a=await api('ask',{source:docs.main.source,question,previous:prior,use_local:$('local').checked},signal);
      return ()=>{
        if(!checkedAnswer(docs.main.data,a,prior)) fail('回答与原文不一致，请重新提问。');
        const thread=$('dialog'),entry=item('div',null,'cr-answer'),round='第 '+(++turns)+' 轮';
        entry.dataset.status=a.status;
        const quotes=a.citations.map(c=>cite(c,'main',round));
        if(turns===1) thread.replaceChildren();
        const mode={offline:'离线原文检索',local:'本机模型排序',fallback:'本机排序不可用，已退回离线检索'}[a.mode];
        const status={grounded:'已定位 '+quotes.length+' 条引文',refused:'已拒绝',insufficient:'依据不足',risk:'需人工复核'}[a.status];
        const meta=item('div',null,'meta row');
        meta.append(item('b',round),item('span',a.followup?'承接上一条引文':'独立检索'),item('small',status));
        entry.append(item('p',question,'bubble'),meta,item('p',a.summary,'cr-summary'));
        if(a.unread.length) entry.append(item('p','有未读页或段，无法确认全部约定。','fine'));
        entry.append(...quotes);thread.append(entry);
        if(thread.children.length>20) thread.firstElementChild.remove();
        setAnchor(a.citations[0],round);$('question').value='';
        if(quotes.length) readSource('main',a.citations[0].page,a.citations[0],quotes[0]);
        else {clearLookup();paint();}
        thread.scrollTop+=entry.getBoundingClientRect().top-thread.getBoundingClientRect().top;
        message(round+' · '+mode+' · 最近保留 20 轮');
      };
    });
  }
  for(const b of $('views').children) b.onclick=()=>tab(b.dataset.view);
  for(const b of $('presets').children) b.onclick=()=>propose(b.textContent);
  $('ask').onsubmit=e=>{e.preventDefault();ask();};
  $('question').onkeydown=e=>{if(!e.isComposing&&e.key==='Enter'&&!e.shiftKey){e.preventDefault();ask();}};
  $('pick').onclick=()=>$('sourceFile').click();
  $('chooseOther').onclick=()=>$('otherFile').click();
  for(const [id,fn] of [['sourceFile',start],['otherFile',compare]]) $(id).onchange=()=>{
    const f=$(id).files[0];$(id).value='';if(f) fn(f);
  };
  $('sample').onclick=()=>start(asText(example,'设备采购合同'),true);
  $('editSample').onclick=()=>{$('paste').open=true;if(!$('raw').value.trim()) $('raw').value=example;else message('已保留粘贴内容。清空后可再次编辑样本。');$('raw').focus();};
  $('useText').onclick=()=>start(asText($('raw').value,'粘贴原文'));
  $('exampleOther').onclick=()=>compare(asText(amendment,'补充协议'));
  $('newChat').onclick=()=>{emptyChat();clearLookup();paint();message();};
  $('detach').onclick=()=>{setAnchor(null);$('question').focus();};
  $('clear').onclick=reset;
  $('which').onchange=()=>readSource($('which').value);
  $('page').onchange=()=>{clearLookup();paint();};
  $('prev').onclick=()=>{$('page').selectedIndex--;$('page').onchange();};
  $('next').onclick=()=>{$('page').selectedIndex++;$('page').onchange();};
  $('drop').ondragover=e=>{e.preventDefault();$('drop').dataset.over='true';};
  $('drop').ondragleave=()=>{$('drop').dataset.over='false';};
  $('drop').ondrop=e=>{
    e.preventDefault();$('drop').dataset.over='false';
    if(e.dataTransfer.files.length===1) start(e.dataTransfer.files[0]);
    else message('请一次选择一个主合同。',true);
  };
  window.addEventListener('pagehide',reset);
  reset();
})();
