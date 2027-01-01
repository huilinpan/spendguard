// NDJSON events are read as they arrive. Only the API can mark a tool complete.
async function readEvents(stream, receive) {
  const reader=stream.getReader(), decoder=new TextDecoder('utf-8',{fatal:true});
  let tools,executing=false,verified=false;
  let pending='',seq=0,run=null,terminal=false;
  try {
    while(true) {
      const {value,done}=await reader.read();
      pending+=decoder.decode(value,{stream:!done});
      const lines=pending.split('\n');
      pending=lines.pop();
      for(const line of lines) {
        const e=JSON.parse(line);
        if(terminal||!e.run||e.seq!==++seq||(run&&e.run!==run)) throw Error('Invalid events');
        run=e.run;
        if(e.event==='plan'&&seq===1) {
          tools=e.tools.map(t=>t.key);
          if(!tools.length||tools.length>5||tools.some(k=>!k)||new Set(tools).size!==tools.length) throw Error('Invalid plan');
        } else if(e.event==='start'&&tools?.length&&!executing&&e.key===tools[0]) {
          executing=true;
        } else if(e.event==='finish'&&executing&&e.key===tools[0]) {
          executing=false;tools.shift();
        } else if(e.event==='verified'&&tools?.length===0&&!verified) {
          verified=true;
        } else if(!(e.event==='answer'&&verified||e.event==='refused'&&seq===1||e.event==='error')) {
          throw Error('Invalid event order');
        }
        terminal=['answer','error','refused'].includes(e.event);
        receive(e);
      }
      if(done) break;
    }
    if(pending||!terminal) throw Error('Stream ended early');
  } finally {
    reader.releaseLock();
  }
}
const examples=[
  '帮我看看公司这个月的资金情况','为什么这个月的支出增加了？','最近三个月有哪些疑似拆单？',
  '年度预算执行情况','未来30天有没有资金缺口？','帮我直接批准这笔付款'
];
const alternate=[
  '这个月的净流入是多少？','应付和在途分别是多少？','近三个月单笔达线的申请有哪些？',
  '近三个月有哪些超发票余额的申请？','12月末应收款是多少？','近三个月的实付支出是多少？'
];
const topics=[
  [['资金概览','cash'],['支出环比','line'],['供应商风险','shield'],['预算占用','bars'],['资金预测','spark'],['权限演示','checkShield']],
  [['现金流','swap'],['付款进度','doc'],['大额付款','shield'],['发票余额','table'],['客户回款','ar'],['采购支出','bars']]
];
function chartQuestion(month,dept) {
  return (dept||'全公司')+' '+month.replace(/^0/,'')+' 月收支';
}
function followUps(answer,dept) {
  const keys=new Set(answer.facts.map(f=>f.metric_key));
  if(keys.has('projected')) {
    const rate=answer.assumptions?.some(t=>/下降\s*30(?:\.0+)?%/.test(t))?'50':'30';
    return ['如果回款下降'+rate+'%呢？','未来30天基准预测','本月收支'];
  }
  const suggestions=[];
  if(!dept&&!keys.has('top_cost')) suggestions.push(answer.scope.startsWith('全公司')?'那技术研发部呢？':'那全公司呢？');
  const month=Number(answer.facts[0].as_of.slice(5,7));
  if((keys.has('risks')||keys.has('net'))&&month>1&&!['ap','ar','pending','budget','delta'].some(k=>keys.has(k)))
    suggestions.push('那'+(month-1)+'月呢？');
  if(keys.has('risks')) suggestions.push('本月有哪些待复核申请？','本月收支','年度预算执行情况');
  else if(keys.has('budget')||keys.has('remaining')) suggestions.push('应付和在途分别是多少？','本月收支','近三个月实付支出');
  else suggestions.push('最近三个月有哪些疑似拆单？','未来30天资金缺口','年度预算执行情况');
  return suggestions.slice(0,3);
}
// Bind every displayed fact to the completed, verified run and its immutable scope.
function validAnswer(answer,plan,verified,state) {
  if(!plan||answer.run!==plan.run||plan.version!==state.revision||plan.role!==state.role||
    answer.scope!==plan.scope||answer.calls!==plan.tools.length||answer.model_calls!==0||
    answer.tokens!==0||answer.cost!=='0.00'||!verified||verified!==answer.facts.length) return false;
  const services=new Set(answer.facts.map(f=>f.source_service));
  return plan.tools.every(t=>services.has(t.key))&&services.size===plan.tools.length&&
    new Set(answer.facts.map(f=>f.metric_key)).size===verified&&
    answer.facts.every(f=>f.scope_label===plan.scope&&f.source_version===String(plan.version)&&
      Number.isSafeInteger(f.count)&&f.count>=0&&/^[a-z_]+$/.test(f.metric_key)&&
      f.recompute_path==='/api/studio/proof/'+answer.run+'/'+f.metric_key);
}
function proofMatches(f,d,page) {
  return d.page===page&&d.digest===f.evidence_digest&&d.value===f.value&&d.count===f.count&&
    Array.isArray(d.rows)&&d.rows.length===Math.min(25,d.count-(page-1)*25);
}
if(typeof module!=='undefined') module.exports={readEvents,examples,alternate,followUps,chartQuestion,validAnswer,proofMatches};
else window.StudioCopilot=({$,el,button,icon,api,task,notice,modal,drawer,inside,details,money,get})=>{
  let active,identity='',previous=null,serial=0,inspected=null,origin=null;
  const messages=$('messages'),trace=$('trace'),question=$('question');
  const shown=f=>money(f.value)+(f.unit==='CNY'?' 元':' 笔');
  const glyph=name=>icon(el('i'),name);
  const scope=()=>get()?.dept||'全公司';
  function controls(on) {
    $('send').disabled=on;$('send').hidden=on;$('stop').hidden=!on;
    $('composer').setAttribute('aria-busy',String(on));
    $('ideas').inert=on;$('activity').disabled=on;$('detach').disabled=on;
    for(const b of messages.querySelectorAll('button')) b.disabled=on;
  }
  function lengthHint() {
    $('lengthHint').hidden=question.value.length<240;
    $('lengthHint').textContent=question.value.length+' / 300';
  }
  question.oninput=lengthHint;
  function propose(q) {
    if(active) return;
    // Keep unfinished drafts intact when a different suggestion is clicked.
    if(question.value.trim()&&question.value.trim()!==q) {
      notice('输入框中还有草稿。请先发送或清空，再选择示例。');
      question.focus();return;
    }
    question.value=q;$('composer').requestSubmit();
  }
  function ideas(list) {
    $('ideas').replaceChildren(...list.map(q=>button(q,()=>propose(q))));
    $('ideas').scrollLeft=0;
  }
  function context(turn) {
    previous=turn;
    $('reference').hidden=!turn;
    $('referenceText').textContent=turn?'接续第 '+turn.number+' 轮 · '+turn.answer.scope:'';
    $('follow').textContent=turn?'Enter 追问 · Shift + Enter 换行':'Enter 发送 · Shift + Enter 换行';
    question.placeholder=turn?'继续追问，或切换为独立提问…':'输入问题，例如「应付和在途分别是多少？」';
    ideas(turn?followUps(turn.answer,get().dept):[examples[0],examples[2],examples[4]]);
  }
  $('detach').onclick=()=>{context(null);question.focus();};
  function showIntro() {
    const intro=el('div','','intro'),hero=el('div','','ask-welcome');
    const copy=el('div');
    copy.append(el('h2','今天想核对哪笔资金？'),el('p','选一个问题直接查询，或在下方输入自己的问题。'));
    hero.append(glyph('spark'),copy);
    const bar=el('div','','example-bar'),cards=el('div','','question-cards');
    let group=0;
    function fill() {
      const questions=group?alternate:examples;
      cards.replaceChildren();
      for(const [i,[label,symbol]] of topics[group].entries()) {
        const b=button('',()=>propose(questions[i]));
        const title=el('strong');
        title.append(glyph(symbol),el('span',label),glyph('open'));
        b.append(title,el('span',questions[i]));cards.append(b);
      }
    }
    const swap=button('',()=>{group=1-group;fill();},'link');
    swap.append(glyph('refresh'),el('span','换一组'));
    bar.append(el('b','试试这些问题'),swap);
    fill();intro.append(hero,bar,cards);messages.replaceChildren(intro);
  }
  function reset() {
    cancel();serial=0;inspected=null;origin=null;question.value='';lengthHint();
    showIntro();context(null);ideas([]);
    $('runScope').textContent='等待提问';
    $('standby').hidden=false;$('runMeta').hidden=true;$('backAnswer').hidden=true;
    $('roundNo').textContent='';$('runState').textContent='';
    trace.replaceChildren();$('usage').replaceChildren();controls(false);
    const s=get();
    if(!s) return;
    $('sourceScope').textContent=scope()+' · 样本版本 '+s.revision;
    $('sourceCounts').replaceChildren();
    for(const [key,label] of [['flows','资金流水'],['payments','付款记录'],['invoices','采购发票'],['risks','待复核申请']]) {
      $('sourceCounts').append(el('dt',label),el('dd',money(s.counts[key])+' 条'));
    }
  }
  function prepare(month) {
    const q=chartQuestion(month,get().dept);
    if(question.value.trim()&&question.value.trim()!==q) {
      notice('已保留草稿。清空输入框后可点击「'+q+'」提问。');
      const b=button(q,()=>{
        if(question.value.trim()) {question.focus();return;}
        context(null);question.value=q;lengthHint();question.focus();
      });
      $('ideas').replaceChildren(b);
    } else {
      context(null);question.value=q;lengthHint();
    }
    question.focus();
  }
  drawer.addEventListener('close',()=>{
    if(drawer.open||!origin) return;
    const focus=origin;origin=null;
    if(focus.isConnected) focus.focus({preventScroll:true});
  });
  async function proof(f,page=1,position) {
    let restore;
    const opened=drawer.open;
    await task(async()=>{
      const d=await api(f.recompute_path.replace(/^\/api\/studio/,'')+'?page='+page);
      if(opened&&!drawer.open) return;
      if(!proofMatches(f,d,page)) throw {public:'证据与回答不一致，请重新查询。'};
      modal(f.label+' · 核对依据');
      const panel=el('div','','proof-panel');
      panel.append(el('small',f.scope_label+' · 版本 '+f.source_version),
        el('strong',shown(f)),el('p',f.recompute_formula),
        el('span',(f.estimate?'情景估算':'已复算')+' · '+d.count+' 条记录 · '+f.source_service,'flag clear'));
      inside.append(panel);
      const hash=el('details'),title=el('summary','查看证据摘要');
      hash.append(title,el('small','SHA-256 '+d.digest));hash.open=Boolean(position?.expanded);
      inside.append(hash);
      if(!d.count) inside.append(el('p','这个范围没有匹配的来源记录。','note'));
      for(const r of d.rows) {
        const b=button('',()=>{
          const bookmark={ref:r.ref,scroll:drawer.scrollTop,expanded:hash.open};
          details(r.ref,()=>proof(f,page,bookmark));
        },'rowitem');
        if(position?.ref===r.ref) restore=b;
        const desc=el('span',r.party+' · '+r.status);
        desc.append(el('small',r.ref+'　'+r.day+'　'+r.dept));
        if(r.detail) desc.append(el('small',r.detail));
        b.append(desc,el('b',money(r.amount)+' ›'));inside.append(b);
      }
      if(d.count>25) {
        const bar=el('div','','buttons'),prev=button('上一页',()=>proof(f,page-1)),next=button('下一页',()=>proof(f,page+1));
        prev.disabled=page===1;next.disabled=page*25>=d.count;
        bar.append(prev,el('small',page+' / '+Math.ceil(d.count/25)),next);inside.append(bar);
      }
    });
    if(!drawer.open) origin=null;
    if(restore&&drawer.open) {
      restore.focus({preventScroll:true});
      drawer.scrollTop=position.scroll;
    }
  }
  function proofLink(f,short=false) {
    const b=button('',()=>{origin=b;proof(f);},short?'trace-fact':f.estimate?'estimate':'');
    if(short) {
      b.textContent=f.label+' ↗';
    } else {
      b.dataset.metricKey=f.metric_key;
      const label=el('small');
      label.append(el('span',f.label),el('span',f.count+' 条 ↗'));
      b.append(label,el('strong',shown(f)));
    }
    b.setAttribute('aria-label',f.label+' '+shown(f)+'，核对 '+f.count+' 条来源');
    return b;
  }
  function status(text,kind) {
    $('runState').textContent=text;$('runState').className=kind;
  }
  function showTurn(turn) {
    const dy=turn.box.getBoundingClientRect().top-messages.getBoundingClientRect().top;
    messages.scrollTop+=dy;
  }
  $('backAnswer').onclick=()=>{
    if(!inspected) return;
    showTurn(inspected);inspected.box.focus({preventScroll:true});
    if(matchMedia('(max-width:800px)').matches) messages.scrollIntoView({block:'start'});
  };
  function startMonitor(turn) {
    inspected=turn;
    $('standby').hidden=true;$('runMeta').hidden=false;
    $('backAnswer').hidden=true;
    $('roundNo').textContent='第 '+turn.number+' 轮';
    status('查询中','pending');
    $('runScope').textContent='正在确认查询范围…';
    trace.replaceChildren();$('usage').replaceChildren();
  }
  function progress(e) {
    if(e.event==='plan') {
      $('runScope').textContent=e.scope+' · 版本 '+e.version;
      for(const t of e.tools) {
        const li=el('li');
        li.dataset.tool=t.key;
        li.append(el('b',t.label),el('small','等待执行'));trace.append(li);
      }
    }
    if(e.event==='start'||e.event==='finish') {
      const li=Array.from(trace.children).find(n=>n.dataset.tool===e.key);
      if(!li) throw Error('unplanned step');
      li.className=e.event;
      li.lastElementChild.textContent=e.event==='start'?'正在读取':e.records+' 条来源 · '+e.elapsed_ms+' ms';
    }
    if(e.event==='verified') trace.append(el('li',e.metrics+' 个指标已核对','finish'));
  }
  function showResult(turn) {
    const e=turn.answer;
    $('backAnswer').hidden=false;
    if(e.event==='answer') {
      status('已核对','verified');
      for(const li of trace.querySelectorAll('[data-tool]')) {
        const facts=e.facts.filter(f=>f.source_service===li.dataset.tool);
        const group=el('details'),summary=el('summary');
        summary.append(...Array.from(li.childNodes));
        summary.append(el('span',facts.length+' 项','tool-size'));
        group.append(summary,el('small',li.dataset.tool+' · 查看指标依据'));
        for(const f of facts) group.append(proofLink(f,true));
        li.append(group);
      }
    } else {
      status(e.event==='refused'?'已拒绝':'未完成','blocked');
      $('runScope').textContent=e.event==='refused'?'未执行 · 请求被拒绝':'已中止 · 请重新提问';
      for(const li of trace.querySelectorAll('li:not(.finish)')) {
        li.lastElementChild.textContent=li.className==='start'?'未收到完成事件':'未执行';
        li.className='aborted';
      }
    }
    $('usage').replaceChildren(el('strong',e.calls+' 次工具调用　·　'+e.elapsed_ms+' ms'),
      el('small','模型调用 '+e.model_calls+'　·　Token '+e.tokens+'　·　¥ '+e.cost),
      el('small','记录 '+e.run.slice(0,12)));
  }
  function inspect(turn) {
    if(active) return;
    startMonitor(turn);
    for(const e of turn.events) progress(e);
    showResult(turn);
    if(matchMedia('(max-width:800px)').matches) $('monitor').scrollIntoView({block:'start'});
  }
  function replyHeader(turn) {
    const bar=el('div','','answer-bar');
    const inspectButton=button('查看过程',()=>inspect(turn),'link inspect');
    bar.append(glyph('spark'),el('b','第 '+turn.number+' 轮'),inspectButton);
    if(turn.answer.event==='answer') {
      bar.append(button('接着问',()=>{
        context(turn);showTurn(turn);inspect(turn);question.focus({preventScroll:true});
        if(matchMedia('(max-width:800px)').matches) $('composer').scrollIntoView({block:'nearest'});
      },'link resume'));
    }
    turn.box.append(bar);
  }
  function completed(e,turn) {
    const {box,events}=turn;
    if(e.event==='answer'&&!validAnswer(e,events[0],events.at(-1)?.metrics,get())) throw Error('Unverified answer');
    turn.answer=e;
    replyHeader(turn);
    if(e.event==='answer') {
      const link=e.followup&&turn.parent?(turn.parent===turn.number-1?' · 承接上轮':' · 承接第 '+turn.parent+' 轮'):'';
      box.append(el('small',e.scope+link,'answer-scope'),el('p',e.summary,'reply'));
      const actual=el('div','','fact-list'),estimated=el('div','','fact-list forecast');
      for(const f of e.facts) (f.estimate?estimated:actual).append(proofLink(f));
      if(estimated.childElementCount) {
        box.append(el('b','未来 30 天 · 情景估算','fact-title'),estimated);
        const assumptions=el('div','','assumptions');
        for(const t of e.assumptions) assumptions.append(el('p',t,'assumption'));
        box.append(assumptions,el('b','实际数据 · 点击核对来源','fact-title'));
      } else box.append(el('b','指标依据 · 点击核对来源','fact-title'));
      box.append(actual);
      context(turn);
    } else {
      box.append(el('p',e.reason,'refused'));context(null);
    }
    showResult(turn);showTurn(turn);
  }
  function interrupted(turn,reason,stopped=false) {
    turn.box.append(el('p',reason,'refused'));
    $('runScope').textContent=stopped?'已停止接收本次结果':'未收到可核对的完整回答';
    status(stopped?'已停止':'未完成','blocked');
    trace.replaceChildren();$('usage').replaceChildren();
    context(null);showTurn(turn);
  }
  function cancel() {
    if(!active) return;
    const abandoned=active;
    active=null;abandoned.controller.abort();
    interrupted(abandoned,'已停止接收。已执行的只读查询可能已完成。',true);
    controls(false);
  }
  $('composer').onsubmit=async event=>{
    event.preventDefault();
    const q=question.value.trim();
    if(!q||active) return;
    const controller=new AbortController(),box=el('div','','turn');
    const turn=active={controller,box,number:++serial,parent:previous?.number,events:[]};
    const packet={question:q,revision:get().revision,previous:previous?.answer.run||null,dept:get().dept};
    if(messages.querySelector('.intro')) messages.replaceChildren();
    box.tabIndex=-1;
    box.append(el('p',q,'ask-user'));messages.append(box);
    if(messages.children.length>20) messages.firstElementChild.remove();
    messages.scrollTop=messages.scrollHeight;
    controls(true);question.value='';lengthHint();notice();startMonitor(turn);
    try {
      const response=await fetch('/api/studio/ask',{method:'POST',cache:'no-store',redirect:'error',credentials:'same-origin',
        headers:{'Content-Type':'application/json','X-Studio':'1'},signal:controller.signal,
        body:JSON.stringify(packet)});
      if(!response.ok) throw {public:(await response.json()).error};
      let last;
      await readEvents(response.body,e=>{
        if(active!==turn) return;
        if(['answer','refused','error'].includes(e.event)) last=e;
        else {turn.events.push(e);progress(e);}
      });
      if(active===turn) completed(last,turn);
    } catch(err) {
      if(active!==turn) return;
      interrupted(turn,err.public||'连接中断或回答校验失败，请刷新后重试。');
    } finally {
      if(active===turn){active=null;controls(false);}
    }
  };
  question.onkeydown=e=>{
    if(!e.isComposing&&e.key==='Enter'&&!e.shiftKey){e.preventDefault();$('composer').requestSubmit();}
  };
  $('stop').onclick=cancel;
  $('forget').onclick=()=>{reset();task(async()=>{await api('/forget',{});notice('已清空当前演示会话与执行记录。');});};
  $('activity').onclick=()=>task(async()=>{
    const data=await api('/activity');
    modal('最近执行记录');
    inside.append(el('p','本会话最近 20 次。只保存执行摘要，不保留原始问题。','note'));
    if(!data.items.length) inside.append(el('p','尚无记录。'));
    for(const r of data.items) {
      const tag={answer:'已核对',refused:'已拒绝',error:'未完成'}[r.status];
      const item=el('div','','activity-entry');
      item.append(el('span',tag,'flag '+(r.status==='answer'?'clear':'large')),
        el('b',get().roles[r.role]+' · 版本 '+r.revision),
        el('p',r.calls+' 次调用 · '+r.elapsed_ms+' ms'),
        el('small',r.run.slice(0,12)+'　'+r.tools.join(' → ')));
      inside.append(item);
    }
  });
  window.addEventListener('pagehide',reset);
  return {cancel,prepare,refresh(){
    const s=get(),key=JSON.stringify([s.revision,s.role,s.dept]);
    if(identity!==key){reset();identity=key;}
  }};
};
