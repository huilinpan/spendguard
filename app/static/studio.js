// Currency strings are formatted, never converted to JavaScript numbers.
const money = value => String(value).replace(/\B(?=(\d{3})+(?!\d))/g,',');
const scenarios = {
  split:['65000.00','20000','18000','15000'],
  large:['80000.00','1000','2000','52000'],
  excess:['12000.00','1000','2000','9000.01'],
  clear:['65000.00','20000','18000','10000']
};
const names = {departments:'部门',people:'员工',suppliers:'供应商',contracts:'采购合同',invoices:'采购发票',
  payments:'付款记录',flows:'资金流水',receivables:'应收单据',risks:'风险清单',cash:'期末资金',
  ar:'应收余额',ap:'应付余额',pending:'在途金额',budget:'年度预算',spend:'预算占用',opening:'期初资金'};
const palette={split:'#8064ed',large:'#f6aa39',excess:'#fa6c60'};
function matchDestinations(items,query) {
  const term=query.trim().toLowerCase();
  return items.filter(item=>(item.label+' '+item.keywords).toLowerCase().includes(term));
}
function jumpShortcut(e) {
  return !e.isComposing&&!e.altKey&&!e.shiftKey&&(e.ctrlKey||e.metaKey)&&e.key.toLowerCase()==='k';
}
// Match calendar keys only. Never infer a prior January balance from December.
const monthLabel=key=>key.replace(/^0/,'')+' 月';
function monthPair(months,selected,compare) {
  const current=months.find(m=>m.month===selected)||months.at(-1);
  const pinned=months.find(m=>m.month===compare&&m!==current);
  const previous=String(Number(current.month)-1).padStart(2,'0');
  return [current,pinned||months.find(m=>m.month===previous)||null];
}
function monthText(m) {
  return monthLabel(m.month)+' · 回款 '+money(m.income)+' 元 · 支出 '+money(m.cost)+' 元';
}
function stepMonth(key,index,count) {
  switch(key) {
    case 'ArrowLeft':return Math.max(0,index-1);
    case 'ArrowRight':return Math.min(count-1,index+1);
    case 'Home':return 0;
    case 'End':return count-1;
    default:return null;
  }
}
// These inputs have passed service validation. Pad cents for comparison only.
function paymentView(input,assessment,scenario) {
  const {contract,revision}=input;
  const amounts={};
  for(const key of ['invoice','first','second','third']) {
    const [units,cents='']=input[key].split('.');
    amounts[key]=units+'.'+cents.padEnd(2,'0');
  }
  amounts.total=assessment.total;
  amounts.line=assessment.line;
  return {contract,revision,scenario,amounts,assessment};
}
function comparable(previous,next) {
  return !!previous&&['scenario','contract','revision'].every(k=>previous[k]===next[k]);
}
if(typeof module!=='undefined') module.exports={paymentView,comparable,monthPair,monthText,stepMonth,money,scenarios,names,matchDestinations,jumpShortcut};
else (() => {
  const $=id=>document.getElementById(id);
  const all=sel=>[...document.querySelectorAll(sel)];
  const draw=(tag,attrs={})=>{
    const el=document.createElementNS('http://www.w3.org/2000/svg',tag);
    for(const [k,v] of Object.entries(attrs)) el.setAttribute(k,v);
    return el;
  };
  function el(tag,text,cls) {
    const node=document.createElement(tag);
    if(text!=null) node.textContent=text;
    if(cls) node.className=cls;
    return node;
  }
  function button(title,fn,cls) {
    const b=el('button',title,cls);b.type='button';b.onclick=fn;return b;
  }
  const paths={
    send:'M3 3l18 9L3 21l3-9z M6 12h15',
    checkShield:'M12 2 3 6v6q1 6 9 10 8-4 9-10V6Z M8 12l3 3 5-6',
    path:'M4 3h6v6H4z M14 15h6v6h-6z M10 6h7v5m-3-3 3 3 3-3 M14 18H7v-5m-3 3 3-3 3 3',
    line:'M3 3v18h18 M6 15l5-6 4 3 6-8',bars:'M3 21h18 M6 17V9 M12 17V3 M18 17v-5',
    panel:'M3 4h18v16H3z M9 4v16',
    menu:'M3 6h18 M3 12h18 M3 18h18',
    spark:'M10 4c0 6 3 9 8 9-5 0-8 3-8 9 0-6-3-9-8-9 5 0 8-3 8-9z M18 2v6 M15 5h6',
    search:'M17 10a7 7 0 1 1-14 0 7 7 0 0 1 14 0z M15 15l6 6',
    moon:'M20 15A9 9 0 0 1 9 3a9 9 0 1 0 11 12Z',
    sun:'M17 12a5 5 0 1 1-10 0 5 5 0 1 1 10 0 M12 2v2 M12 20v2 M2 12h2 M20 12h2 M5 5l1 1 M18 18l1 1 M5 19l1-1 M18 6l1-1',
    table:'M3 4h18v16H3z M3 9h18 M3 14h18 M9 9v11',
    checklist:'M6 4H4v17h16V4h-2 M9 2h6v5H9z M8 13l3 3 5-6',
    open:'M6 18 18 6 M7 6h11v11',
    grid:'M3 3h7v7H3z M14 3h7v7h-7z M3 14h7v7H3z M14 14h7v7h-7z',
    edit:'M12 4H4v16h16v-8 M18 3l3 3-9 9-4 1 1-4z',
    doc:'M5 2h10l4 4v16H5z M14 2v6h5 M9 12h6 M9 16h5',
    shield:'M12 2 3 6v6q1 6 9 10 8-4 9-10V6Z M12 8v4m0 4h.01',
    swap:'M3 7h17l-4-4M21 17H4l4 4',data:'M3 6a9 3 0 1 0 18 0 9 3 0 1 0-18 0v12a9 3 0 0 0 18 0V6M3 12a9 3 0 0 0 18 0',
    office:'M3 21h18 M5 21V3h10v18 M15 9h5v12 M8 7h4 M8 11h4 M8 15h4',
    layers:'M2 7l10-5 10 5-10 5z M2 12l10 5 10-5 M2 17l10 5 10-5',
    refresh:'M20 4v6h-6 M4 20v-6h6 M20 10A8 8 0 0 0 5 8 M4 14a8 8 0 0 0 15 2',
    cash:'M3 6h18v14H3zM3 6l14-4v4 M21 11h-6v4h6 M17 13h.1',
    ar:'M19 5 5 19M5 8v11h11',ap:'M5 19 19 5M19 16V5H8'
  };
  function icon(node,key) {
    const svg=draw('svg',{viewBox:'0 0 24 24','aria-hidden':'true'});
    svg.append(draw('path',{d:paths[key]}));node.append(svg);return node;
  }
  all('[data-icon]').forEach(n=>icon(n,n.dataset.icon));
  let state,view='home',busy=false,approved=null;
  const drawer=$('drawer'),inside=$('inside');
  // View preferences are transient. They never refresh a form or change the active role.
  const narrow=matchMedia('(max-width: 950px)');
  function toggleLabel(node,label) {
    node.title=label;node.setAttribute('aria-label',label);
  }
  function expandMenu(expand) {
    $('navigation').classList.toggle('expanded',expand);
    $('menuLabel').textContent=expand?'收起':'全部';
    $('menu').setAttribute('aria-expanded',String(expand));
    toggleLabel($('menu'),expand?'收起全部导航':'展开全部导航');
  }
  function showActiveTab() {
    if(!narrow.matches) return;
    const tab=document.querySelector('nav [aria-current=true]');
    if(tab) $('navigation').scrollLeft=tab.offsetLeft-25;
  }
  $('menu').onclick=()=>{expandMenu($('menu').getAttribute('aria-expanded')!=='true');showActiveTab();};
  $('navigation').addEventListener('click',()=>expandMenu(false));
  narrow.addEventListener('change',()=>{expandMenu(false);showActiveTab();});
  $('collapse').onclick=()=>{
    const compact=document.body.classList.toggle('compact');
    $('collapse').setAttribute('aria-expanded',String(!compact));
    toggleLabel($('collapse'),compact?'展开侧栏':'收起侧栏');
  };
  $('theme').onclick=()=>{
    const dark=document.documentElement.classList.toggle('dark');
    document.querySelector('[data-icon=moon]').hidden=dark;
    document.querySelector('[data-icon=sun]').hidden=!dark;
    toggleLabel($('theme'),dark?'切换至浅色':'切换至深色');
  };

  // Only mirror existing navigation. Do not enumerate form, save or reset controls.
  const destinations=all('nav button,nav a').map(node=>{
    const label=[...node.childNodes].filter(n=>n.nodeType===Node.TEXT_NODE).map(n=>n.textContent).join('').trim();
    const external=node.target==='_blank';
    node.title=label+(external?'（新窗口）':'');
    return {node,label,external,keywords:node.dataset.keywords||''};
  });
  const jump=$('jumpDialog'),query=$('jumpInput'),list=$('jumpList');
  function renderDestinations() {
    const items=matchDestinations(destinations,query.value);
    list.replaceChildren();
    for(const {node,label,external} of items) {
      const row=button('',()=>{
        jump.close();
        if(node.getAttribute('aria-current')!=='true') node.click();
      });
      row.append(node.querySelector('i').cloneNode(true),el('span',label));
      if(external) row.append(el('small','新窗口 ↗'));
      else if(node.getAttribute('aria-current')==='true') row.append(el('small','当前页面'));
      list.append(row);
    }
    if(!items.length) list.append(el('p','没有匹配的页面，请换个关键词。'));
    $('jumpCount').textContent=items.length+' 个入口';
    list.scrollTop=0;
  }
  function openJump() {
    if(busy||document.querySelector('dialog[open]')) return;
    query.value='';renderDestinations();jump.showModal();query.focus();
  }
  $('jump').onclick=openJump;
  $('jumpClose').onclick=()=>jump.close();
  jump.addEventListener('close',()=>{
    if(!jump.open) {query.value='';list.replaceChildren();}
  });
  query.oninput=renderDestinations;
  jump.addEventListener('keydown',e=>{
    if(e.isComposing) return;
    if(e.key==='Escape') {e.preventDefault();jump.close();return;}
    if(e.key==='Enter'&&e.target===query) {
      e.preventDefault();list.querySelector('button')?.click();return;
    }
    if(!['ArrowDown','ArrowUp'].includes(e.key)) return;
    e.preventDefault();
    const nodes=[query,...list.querySelectorAll('button')];
    const index=Math.max(0,nodes.indexOf(e.target));
    nodes[(index+(e.key==='ArrowDown'?1:-1)+nodes.length)%nodes.length].focus();
  });
  document.addEventListener('keydown',e=>{
    if(!jumpShortcut(e)||e.defaultPrevented) return;
    e.preventDefault();
    if(e.repeat) return;
    if(jump.open) jump.close();else openJump();
  });

  function notice(message='',error=false) {
    $('notice').hidden=!message;$('notice').className=error?'error':'';
    $('notice').textContent=message;
  }
  async function task(fn) {
    if(busy) return;
    busy=true;$('stage').setAttribute('aria-busy','true');
    for(const item of all('aside,header,#stage,dialog')) item.inert=true;
    notice();
    try {await fn();}
    catch(error) {
      if(drawer.open) drawer.close();
      notice(error.public||'本机服务连接失败，请检查启动窗口并刷新。',true);
      $('notice').scrollIntoView({block:'center'});
    } finally {
      for(const item of all('aside,header,#stage,dialog')) item.inert=false;
      busy=false;$('stage').setAttribute('aria-busy','false');
    }
  }
  async function api(path='',payload) {
    const opts={cache:'no-store',redirect:'error',credentials:'same-origin'};
    if(payload) Object.assign(opts,{method:'POST',headers:{'Content-Type':'application/json','X-Studio':'1'},body:JSON.stringify(payload)});
    const r=await fetch('/api/studio'+path,opts);
    const data=await r.json();
    if(!r.ok) throw {status:r.status,public:data.error||'操作未完成，请刷新后重试。'};
    return data;
  }
  function modal(title) {
    $('dtitle').textContent=title;inside.replaceChildren();
    if(!drawer.open) drawer.showModal();
    drawer.scrollTop=0;
  }
  $('close').onclick=()=>drawer.close();
  function details(ref,back) {
    task(async()=>{
      const fromFlow=flowOrigin;
      const r=await api('/row/'+encodeURIComponent(ref)+'?revision='+state.revision);
      if(fromFlow&&(!drawer.open||flowOrigin!==fromFlow)) return;
      modal('原始记录 · '+ref);
      if(back) inside.append(button('← 返回上一级',back,'link'));
      inside.append(el('strong',r.party),el('p',r.day+'　·　'+r.dept+'　·　'+r.status));
      if(r.amount!=='0.00') inside.append(el('h2','¥ '+money(r.amount)));
      if(r.detail) inside.append(el('p',r.detail));
      if(r.links.length) inside.append(el('p','关联单据','note'));
      for(const id of r.links) inside.append(button(id+' ↗',()=>details(id,()=>details(ref,back)),'ref'));
    });
  }
  // A drill-down is a read-only view over the same revision. Keep navigation state
  // in this tab only. Only the real API filters are sent with each request.
  let flowOrigin=null;
  function openFlows(month,control) {
    flowOrigin={control,scroll:window.scrollY};
    rows('flows',{month:month.month});
  }
  drawer.addEventListener('close',()=>{
    if(drawer.open||!flowOrigin) return;
    const origin=flowOrigin;flowOrigin=null;
    if(!origin.control.isConnected||view!=='home') return;
    origin.control.focus({preventScroll:true});
    if(origin.control.dataset.month) origin.control.classList.add('dismiss');
    window.scrollTo(0,origin.scroll);
  });
  function flowSummary(month,opt,d) {
    const block=el('div','','flow-summary');
    function field(label,value) {
      const cell=el('div');
      cell.append(el('small',label),el('strong','¥'+money(value)));
      block.append(cell);
    }
    field('当月回款',month.income);
    field('当月支出',month.cost);
    // A search changes the signed total. Never present a subset as a whole month.
    if(!opt.query?.trim()) field('净流入',d.total);
    inside.append(block);
    const shortcuts=el('div','','flow-filters');
    for(const term of ['','客户回款','采购支出']) {
      const b=button(term||'全部流水',()=>rows('flows',{month:month.month,query:term}));
      b.setAttribute('aria-pressed',String((opt.query||'').trim()===term));
      shortcuts.append(b);
    }
    inside.append(shortcuts);
  }
  async function rows(kind,opt={},position) {
    let restore;
    const monthly=kind==='flows'&&opt.month;
    const wasOpen=drawer.open;
    await task(async()=>{
      const params={kind,revision:state.revision,dept:state.dept,...opt};
      const d=await api('/rows?'+new URLSearchParams(params));
      if(monthly&&wasOpen&&!drawer.open) return;
      modal(names[kind]+' · '+(params.dept||'全公司')+(opt.month?' · '+opt.month+' 月':''));
      if(monthly) flowSummary(state.months.find(m=>m.month===opt.month),opt,d);
      const form=el('form'),q=el('input'),go=el('button','查询','primary');
      q.value=opt.query||'';q.placeholder='单号、往来方或状态';q.maxLength=60;
      q.setAttribute('aria-label','搜索记录');form.append(q,go);
      form.onsubmit=e=>{e.preventDefault();rows(kind,{...opt,page:1,query:q.value});};
      const showMoney=!['risks','departments','people','suppliers'].includes(kind);
      const summary=monthly?'结果净额':'合计';
      const showTotal=showMoney&&(!monthly||opt.query?.trim());
      inside.append(form,el('p',d.count+' 条记录'+(showTotal?'　·　'+summary+' ¥ '+money(d.total):'')));
      if(monthly&&!d.count) inside.append(el('p','没有匹配的流水，可清空搜索或选择全部流水。','note'));
      if(opt.category) inside.append(el('p',state.distribution.find(r=>r.key===opt.category).name,'flag '+opt.category));
      if(kind==='ap') inside.append(el('p','下表按未付余额汇总，点入发票查看票面金额及关联申请。','note'));
      if(kind==='cash') inside.append(el('p','期初与全部收支净额相加，支出为负数。','note'));
      for(const r of d.rows) {
        const b=button('',()=>{
          const bookmark=monthly?{ref:r.ref,scroll:drawer.scrollTop}:null;
          details(r.ref,()=>rows(kind,opt,bookmark));
        },'rowitem');
        if(monthly) {
          b.dataset.direction=r.amount.startsWith('-')?'out':'in';
          if(position?.ref===r.ref) restore=b;
        }
        const label=el('span',r.party+' · '+r.status);
        label.append(el('small',r.ref+'　'+r.day+'　'+r.dept));
        b.append(label,el('b',(r.amount!=='0.00'?money(r.amount)+'　':'')+'›'));
        inside.append(b);
      }
      const bar=el('div','','buttons'),prev=button('上一页',()=>rows(kind,{...opt,page:d.page-1})),
        next=button('下一页',()=>rows(kind,{...opt,page:d.page+1}));
      prev.disabled=d.page===1;next.disabled=d.page*25>=d.count;
      bar.append(prev,el('small',d.page+' / '+Math.max(1,Math.ceil(d.count/25))),next);inside.append(bar);
    });
    if(monthly&&!drawer.open) flowOrigin=null;
    if(restore&&drawer.open) {
      restore.focus({preventScroll:true});
      drawer.scrollTop=position.scroll;
    }
  }
  // The only scaled values used for drawing are the server's 0–1000 positions.
  // Use CSS pixels so that the axis and the pointer targets line up at any width.
  const trend=$('trend'),months=el('div','','months');
  const plot=draw('svg',{'aria-hidden':'true'});
  trend.append(plot,months);
  let selectedMonth,comparison='auto',bars=false;
  function paintTrend() {
    if(view!=='home'||!state||!trend.clientWidth) return;
    const width=months.clientWidth,step=width/state.months.length;
    const left=months.offsetLeft,top=9,base=trend.clientHeight-30;
    const x=i=>left+(i+.5)*step;
    const y=fraction=>base-(base-top)*fraction/1000;
    plot.replaceChildren();
    function text(x,y,value) {
      const t=draw('text',{x,y,'text-anchor':'end'});
      t.textContent=value;plot.append(t);
    }
    state.axis.forEach((value,i)=>{
      const cy=top+i*(base-top)/(state.axis.length-1);
      plot.append(draw('path',{d:'M'+left+' '+cy+'h'+width,stroke:'var(--line)','stroke-dasharray':i===4?'none':'3 4'}));
      text(left-7,cy+4,value);
    });
    const fill=draw('linearGradient',{id:'cashFade',x1:0,y1:0,x2:0,y2:1});
    fill.append(draw('stop',{offset:0,'stop-color':'var(--series)','stop-opacity':.2}),
      draw('stop',{offset:1,'stop-color':'var(--series)','stop-opacity':.01}));
    plot.append(fill);
    const barWidth=Math.min(17,step*.31);
    for(const [name,color] of [['incoming','var(--series)'],['outgoing','var(--flow)']]) {
      const points=state.months.map((m,i)=>[x(i),y(m[name])]);
      if(bars) {
        for(const [cx,cy] of points) plot.append(draw('rect',{
          x:cx+(name==='incoming'?-barWidth-1:1),y:cy,width:barWidth,height:base-cy,
          fill:color,rx:Math.min(3,barWidth/3)
        }));
        continue;
      }
      const path='M'+points.map(p=>p.join(' ')).join(' L');
      if(name==='incoming') plot.append(draw('path',{d:path+' V'+base+'H'+x(0)+'Z',fill:'url(#cashFade)'}));
      plot.append(draw('path',{d:path,fill:'none',stroke:color,'stroke-width':2.4,'stroke-linejoin':'round'}));
      points.forEach(([cx,cy],i)=>plot.append(draw('circle',{
        cx,cy,r:state.months[i].month===selectedMonth?4:2.7,stroke:color,fill:'var(--paper)','stroke-width':2
      })));
    }
  }
  new ResizeObserver(paintTrend).observe(trend);
  function setMode(columns) {
    bars=columns;
    $('barMode').setAttribute('aria-pressed',String(bars));
    $('lineMode').setAttribute('aria-pressed',String(!bars));
    paintTrend();
  }
  $('lineMode').onclick=()=>setMode(false);
  $('barMode').onclick=()=>setMode(true);

  function displayPeriod(key,m) {
    $(key+'Income').textContent=m?'¥'+money(m.income):'—';
    $(key+'Cost').textContent=m?'¥'+money(m.cost):'—';
    const open=$(key+'Open');
    open.disabled=!m;
    open.setAttribute('aria-label',m?'查看'+monthLabel(m.month)+'流水':'请选择对照月份');
    open.onclick=m?()=>openFlows(m,open):null;
  }
  function selectPeriod(key,compare=comparison) {
    const [current,other]=monthPair(state.months,key,compare);
    selectedMonth=current.month;
    comparison=other&&other.month===compare?compare:'auto';
    const previous=monthPair(state.months,selectedMonth,'auto')[1];
    $('flowMonth').value=selectedMonth;
    toggleLabel($('askMonth'),'带入'+(state.dept||'全公司')+' '+monthLabel(selectedMonth)+'收支问题');
    $('compareMonth').replaceChildren(
      new Option(previous?'上月 '+monthLabel(previous.month):'选对照月','auto'),
      ...state.months.filter(m=>m!==current).map(m=>new Option('对照 '+monthLabel(m.month),m.month))
    );
    $('compareMonth').value=comparison;
    displayPeriod('flow',current);
    displayPeriod('compare',other);
    $('periodNotice').textContent=monthText(current)+(other?'；对照 '+monthText(other):'，无上月数据');
    for(const b of months.children) {
      const active=b.dataset.month===selectedMonth;
      b.tabIndex=active?0:-1;
      b.setAttribute('aria-current',String(active));
      b.classList.toggle('reference',b.dataset.month===other?.month);
    }
    paintTrend();
  }
  $('flowMonth').onchange=()=>selectPeriod($('flowMonth').value);
  $('compareMonth').onchange=()=>selectPeriod(selectedMonth,$('compareMonth').value);
  function graph() {
    $('flowMonth').replaceChildren(...state.months.map(m=>new Option(monthLabel(m.month),m.month)));
    months.replaceChildren();
    state.months.forEach((m,i)=>{
      const b=button('',()=>{selectPeriod(m.month);openFlows(m,b);});
      b.dataset.month=m.month;
      b.setAttribute('aria-label',monthText(m)+'，查看流水');
      const tip=el('span','','flow-tip');
      tip.setAttribute('aria-hidden','true');
      tip.append(el('strong',monthLabel(m.month)+' · '+(state.dept||'全公司')),
        el('span','回款'),el('b','¥'+money(m.income)),el('span','支出'),el('b','¥'+money(m.cost)),
        el('small','查看当月流水 →'));
      b.append(el('span',String(i+1),'tick'),tip);
      b.onkeydown=e=>{
        if(e.key==='Escape') b.classList.add('dismiss');
        const next=stepMonth(e.key,i,months.children.length);
        if(next===null) return;
        e.preventDefault();
        selectPeriod(state.months[next].month);
        months.children[next].focus({preventScroll:true});
      };
      b.onmouseenter=b.onfocus=()=>b.classList.remove('dismiss');
      months.append(b);
    });
    selectPeriod(selectedMonth||state.as_of.slice(5,7));
  }
  function distribution() {
    const root=$('risk'),count=state.counts.risks;
    const svg=draw('svg',{viewBox:'0 0 120 120','aria-hidden':true});
    const arcs=new Map();
    let offset=0;
    for(const g of state.distribution) {
      const span=count?100*g.count/count:0;
      if(span>0) {
        const arc=draw('circle',{cx:60,cy:60,r:49,pathLength:100,'stroke-width':14,fill:'none',
          stroke:palette[g.key],transform:'rotate(-90 60 60)','data-category':g.key,
          'stroke-dasharray':Math.max(0,span-.7)+' 100','stroke-dashoffset':-offset});
        arcs.set(g.key,arc);svg.append(arc);
      }
      offset+=span;
    }
    for(const [y,label,size] of [[61,count,27],[80,'待复核',12]]) {
      const t=draw('text',{x:60,y,'text-anchor':'middle','font-size':size,'font-weight':600,fill:y===61?'var(--ink)':'var(--muted)'});
      t.textContent=label;svg.append(t);
    }
    root.replaceChildren(svg);
    const [value,caption]=svg.querySelectorAll('text');
    for(const g of state.distribution) {
      const b=button('',()=>rows('risks',{category:g.key}));
      const dot=draw('svg',{width:10,height:10});dot.append(draw('circle',{cx:5,cy:5,r:4,fill:palette[g.key]}));
      b.append(dot,el('span',g.name),el('b',g.count+' 笔'),el('small',count?(g.count*100/count).toFixed(1)+'%':'0%'));
      const arc=arcs.get(g.key);
      if(arc) {
        const highlight=active=>{
          value.textContent=active?g.count:count;
          caption.textContent=active?g.name:'待复核';
          b.classList.toggle('highlight',active);
          arc.setAttribute('stroke-width',active?'18':'14');
        };
        arc.onmouseenter=b.onmouseenter=b.onfocus=()=>highlight(true);
        arc.onmouseleave=b.onmouseleave=b.onblur=()=>highlight(false);
        arc.onclick=()=>b.click();
      }
      root.append(b);
    }
  }
  function home() {
    const m=state.metrics;
    $('metrics').replaceChildren();
    for(const [key,title,hint] of [['cash','期末资金','期初 '+money(m.opening)],['ar','应收余额',state.counts.ar+' 笔待回款'],
      ['ap','应付余额','含在途 '+money(m.pending)],['risks','待复核申请','查看风险与依据 →']]) {
      const b=button('',()=>rows(key));
      b.dataset.metric=key;
      if(key==='cash') {
        const pattern=draw('svg',{viewBox:'0 0 280 145',preserveAspectRatio:'none','aria-hidden':'true',class:'waves'});
        for(let i=0;i<17;i++) pattern.append(draw('path',{
          d:`M80 168 C165 ${75+i*6} 211 ${182-i*6} 299 ${26+i*4}`,fill:'none',stroke:'#fff','stroke-opacity':.17
        }));
        b.append(pattern);
      }
      const label=el('span',title+(key==='risks'?'（笔）':'（元）'));
      b.append(icon(el('i'),key==='risks'?'shield':key),label,icon(el('i','','corner'),'open'),
        el('strong',money(m[key])),el('small',hint));
      $('metrics').append(b);
    }
    graph();distribution();
    $('queue').replaceChildren();
    for(const r of state.queue) {
      const b=button('',()=>details(r.ref),'queue');
      b.append(el('span',r.party),el('small',r.links.at(-1)),el('b',money(r.amount)),el('span',r.status,'flag '+r.category));
      $('queue').append(b);
    }
    $('budgets').replaceChildren();
    for(const r of state.budgets) {
      const b=button('',()=>rows('spend',{dept:r.dept}),'budget');
      const p=el('progress');p.max=1000;p.value=r.ratio;
      if(r.ratio>=900) p.className='high';
      b.title=r.dept+' · 占用 '+money(r.used)+' / 年度预算 '+money(r.amount)+' 元';
      b.append(el('span',r.dept),p,el('b',(r.ratio/10).toFixed(1)+'%'));
      $('budgets').append(b);
    }
  }
  let exercise,lastCheck,editVersion=0;
  const paymentLabels={invoice:'发票金额',first:'已付',second:'在途',third:'本次申请',total:'累计占用',line:'审批线'};
  const hitLabels={excess:'超发票余额',large:'单笔达线',split:'疑似拆单'};
  function renderComparison(current,previous,reference) {
    const table=el('table'),head=table.createTHead().insertRow(),body=table.createTBody();
    const checks=previous?[previous,current]:[current];
    table.setAttribute('aria-label',previous?'上次与本次核对金额和规则':'付款核对金额和规则');
    const columns=['项目（元）'];
    if(previous) columns.push('上次核对');
    columns.push(reference?'上次核对':'本次核对');
    for(const label of columns) {
      const th=el('th',label);th.scope='col';head.append(th);
    }
    function row(label,changed) {
      const tr=body.insertRow(),th=el('th',label);
      th.scope='row';tr.append(th);
      if(changed) {
        tr.classList.add('changed');th.append(el('small','变更'));
      }
      return tr;
    }
    for(const [key,label] of Object.entries(paymentLabels)) {
      const tr=row(label,previous&&previous.amounts[key]!==current.amounts[key]);
      if(key==='total') tr.classList.add('lab-total');
      for(const check of checks) tr.insertCell().textContent=money(check.amounts[key]);
    }
    const rules=row('规则',previous&&previous.assessment.hits.join()!==current.assessment.hits.join());
    for(const {assessment:r} of checks) {
      const cell=rules.insertCell();
      for(const kind of r.hits.length?r.hits:['clear']) cell.append(el('span',hitLabels[kind]||r.title,'flag '+kind));
    }
    return table;
  }
  function renderProof(check) {
    const r=check.assessment,proof=el('details');
    proof.append(el('summary','查看规则依据与单据编号'),el('p',r.detail),
      el('small',r.supplier+' · 合同 '+check.contract+' · 发票 '+r.invoice_ref));
    r.refs.forEach((ref,i)=>{
      const key=['first','second','third'][i];
      proof.append(el('small',paymentLabels[key]+' · '+ref+' · ¥ '+money(check.amounts[key])));
    });
    for(const line of r.evidence) proof.append(el('small',line));
    return proof;
  }
  function renderCheck(check,previous=null,reference=false) {
    const r=check.assessment;
    const root=$('decision');
    root.classList.toggle('reference',reference);
    root.replaceChildren(renderComparison(check,previous,reference));
    if(reference) {
      root.append(el('p','请重新核对，再比较、带入或保存。'));return;
    }
    const prior=previous?.assessment;
    const wasAtLine=prior?.hits.includes('split')&&prior.total===prior.line;
    const reasons={
      split:r.total===r.line?'同一供应商 30 天累计恰好达到审批线，仍需人工复核。':'同一供应商 30 天内小额累计达线，需人工复核。',
      large:'本次单笔达到审批线，须升级审批。',
      excess:'累计超发票余额 '+money(r.excess)+' 元，暂停并核对。',
      clear:(wasAtLine?'上次累计恰好达线，需人工复核。':'')+'本次未命中三项规则，仍需核对其他材料，尚未获批。'
    };
    const over=r.kind!=='excess'&&r.excess!=='0.00'?'超审批线 '+money(r.excess)+' 元。':'';
    root.append(el('p',(r.hits.length?r.hits:['clear']).map(k=>reasons[k]).join('')+over),renderProof(check));
  }
  function invalidate(keep=false) {
    editVersion++;
    approved=null;$('save').disabled=true;$('wfCarry').disabled=true;
    if(!keep) lastCheck=null;
    if(lastCheck&&$('decision').classList.contains('reference')) return;
    $('labStatus').textContent=lastCheck?'待核对 · 上次仅供参考':'待核对';
    if(lastCheck) renderCheck(lastCheck,null,true);
    else {
      const help=el('div',null,'lab-help');
      help.append(el('strong',exercise==='split'?'少一分钱，还要复核吗？':'核对三笔申请'),
        el('p',exercise==='split'?'保留默认历史，先试填 12,000.00 元并核对，再试填 11,999.99 元并核对。':'核对后修改一项金额，再次核对即可查看变化。'),
        el('small','只对照最近两次有效试算。切换合同或场景会清除对照。'));
      $('decision').classList.remove('reference');
      $('decision').replaceChildren(help);
    }
    $('effects').textContent=state.can_save?'带入沙箱只填草稿。加入演示企业会新增 1 张发票、3 条付款记录和 1 条已付流水。':'带入沙箱只填草稿。当前岗位无法加入演示企业。';
  }
  function resetContracts() {
    $('contract').replaceChildren(...state.available.map(c=>new Option(c.ref+' · '+c.party+' · '+c.dept,c.ref)));
    for(const field of $('form').elements) field.disabled=false;
    $('preview').disabled=!state.available.length;
  }
  function preset(key) {
    if($('contract').disabled) resetContracts();
    exercise=key;
    $('tryAmounts').hidden=key!=='split';
    for(const b of all('[data-case]')) b.setAttribute('aria-pressed',String(b.dataset.case===key));
    ['invoice','first','second','third'].forEach((k,i)=>{$('form').elements[k].value=scenarios[key][i];});
    invalidate();
  }
  function payload() {
    return {...Object.fromEntries(new FormData($('form'))),revision:state.revision};
  }
  for(const b of all('#tryAmounts button')) b.onclick=()=>{
    const field=$('form').elements.third;
    field.value=b.dataset.amount;field.dispatchEvent(new Event('input',{bubbles:true}));
  };
  $('form').oninput=e=>invalidate(e.target!==$('contract'));
  // Restore a page from browser history only as a fresh exercise.
  window.addEventListener('pageshow',e=>{if(e.persisted&&view==='lab') task(()=>load('lab',''));});
  $('contract').onchange=()=>invalidate();
  $('form').onsubmit=e=>{
    e.preventDefault();
    const input=payload();
    invalidate(comparable(lastCheck,{...input,scenario:exercise}));
    const version=editVersion;
    task(async()=>{
      let r;
      try {r=await api('/preview',input);}
      catch(error) {
        if(error.status===409) invalidate();
        throw error;
      }
      if(version!==editVersion||JSON.stringify(payload())!==JSON.stringify(input)) return;
      const check=paymentView(input,r,exercise);
      renderCheck(check,lastCheck);
      $('labStatus').textContent=(lastCheck?'两次对照':'已核对')+' · '+r.title;
      lastCheck=check;approved=input;$('save').disabled=!state.can_save;$('wfCarry').disabled=false;
      if(matchMedia('(max-width:950px)').matches) $('labReview').scrollIntoView({block:'start'});
    });
  };
  $('save').onclick=()=>task(async()=>{
    if(!approved||JSON.stringify(approved)!==JSON.stringify(payload())) return invalidate();
    const input=approved;invalidate();
    const r=await api('/save',input);
    // Keep the saved amounts and selected vendor together until the next exercise.
    state=await api();
    $('riskCount').textContent=state.counts.risks;
    for(const field of $('form').elements) field.disabled=true;
    renderCheck(paymentView(input,r,exercise));
    $('labStatus').textContent='已加入演示企业';
    $('decision').append(button('查看新增发票 ↗',()=>details(r.invoice_ref),'link'));
    $('effects').textContent='已加入本机演示企业，原始样本未改变。';
    $('decision').append(el('p',''),button('下一组演练',()=>task(()=>load('lab',''))));
    notice('已保存到演示企业。返回驾驶舱即可查看最新金额。');
  });
  function status(checks) {
    $('checks').replaceChildren();
    const labels={references:'关联单据与编号',cash:'期末资金与流水',payments:'已付与支出',payable:'发票与应付余额',budget:'预算占用与在途'};
    for(const [key,name] of Object.entries(labels)) $('checks').append(el('p',(checks[key]?'✓  已核对　':'×  需检查　')+name));
  }
  function center() {
    $('tiles').replaceChildren();
    for(const k of ['people','departments','suppliers','contracts','invoices','payments','flows','risks','opening','pending','budget','receivables']) {
      const b=button(names[k]+' ↗',()=>rows(k));
      b.append(el('strong',money(state.counts[k])));$('tiles').append(b);
    }
    $('rev').textContent='本机版本 '+state.revision;
    $('saved').textContent='已保存 '+state.saved+' 组付款演练';
    $('reset').disabled=!state.can_reset;
    $('reset').textContent=state.can_reset?'恢复初始样本':'仅管理员可恢复';
    $('model').textContent=state.model_configured?'合同审查已配置本机模型，须在审查页另行勾选。驾驶舱使用离线规则。':'本机离线规则 · 未配置本地模型 · 未连接外部账本';
    status(state.checks);
  }
  $('check').onclick=()=>task(async()=>{
    const data=await api('/health');
    if(data.revision!==state.revision) await load('center','');
    status(data.checks);notice('已重新核对本机数据与单据关联。');
  });
  $('reset').onclick=()=>{
    modal('恢复初始样本');
    inside.append(el('p','将清除本机 '+state.saved+' 组现场演练记录，所有窗口的流程沙箱将失效。可先到演示准备下载备份并导出报告。'),
      button('取消',()=>drawer.close()),
      button('确认恢复',()=>task(async()=>{
        await api('/reset',{revision:state.revision,confirm:true});
        drawer.close();await load('center','');notice('已恢复初始样本。');
      }),'primary'));
  };
  const assistant=window.StudioCopilot({$,el,button,icon,api,task,notice,modal,drawer,inside,details,money,get:()=>state});
  $('askMonth').onclick=async()=>{
    const month=selectedMonth;
    await task(()=>load('assistant',state.dept));
    if(view==='assistant') assistant.prepare(month);
  };
  const inspection=window.StudioInspection({$,el,button,api,task,notice,modal,inside,drawer,details,money,
    get:()=>state,navigate:next=>load(next,'')});
  const delivery=window.StudioDelivery({$,el,button,api,task,notice,modal,inside,drawer,money,
    get:()=>state,navigate:next=>load(next,'')});
  const workflow=window.StudioWorkflow({$,el,button,api,task,notice,modal,inside,drawer,money,scenarios,
    get:()=>state,reload:()=>load('workflow','')});
  $('wfCarry').onclick=()=>task(async()=>{
    if(!approved||JSON.stringify(approved)!==JSON.stringify(payload())) return invalidate();
    workflow.carry(approved);await load('workflow','');
  });
  const views=['home','center','lab','assistant','inspection','review','workflow','delivery'];
  const deep=['lab','assistant','inspection','review','workflow','delivery'];
  const linked=()=>deep.includes(location.hash.slice(1))?location.hash.slice(1):'home';
  async function refreshView(next) {
    if(view==='lab'&&next!=='lab') invalidate();
    view=next;
    assistant.refresh(next);
    if(deep.includes(next)||linked()!=='home')
      history.replaceState(null,'',deep.includes(next)?'#'+next:location.pathname);
    for(const name of views) $(name).hidden=name!==view;
    for(const b of all('nav [data-view]')) b.setAttribute('aria-current',String(b.dataset.view===view));
    $('title').textContent={home:'经营驾驶舱',center:'演示数据中心',lab:'付款演练',assistant:'财务助手',inspection:'表格查账',review:'风险中心',workflow:'流程沙箱',delivery:'演示准备'}[view];
    $('sub').textContent='2026 年度 · 截至 '+state.as_of+' · 人民币 CNY';
    const focus={admin:['演示管理','center'],operator:['录入付款','lab'],approver:['查看待复核','risks'],cashier:['查看在途','pending'],auditor:['核查流水','flows']};
    const [label,key]=focus[state.role];
    $('focus').textContent=label;
    $('focus').hidden=view!=='home'||key==='lab';
    $('focus').onclick=()=>key==='center'?task(()=>load('center','')):rows(key);
    $('launch').hidden=['lab','inspection','review','workflow','delivery'].includes(view);
    if(view==='assistant') $('sub').textContent=(state.dept||'全公司')+' · 截至 '+state.as_of+' · 人民币 CNY';
    $('riskCount').textContent=state.counts.risks;
    $('dept').replaceChildren(new Option('全部部门',''),...state.departments.map(d=>new Option(d,d)));
    $('dept').value=state.dept;$('dept').hidden=view!=='home'&&view!=='assistant';
    $('role').replaceChildren(...Object.entries(state.roles).map(([k,v])=>new Option(v,k)));
    $('role').value=state.role;
    $('avatar').textContent=state.roles[state.role].replace(/^演示/,'').slice(0,1);
    document.title=$('title').textContent+' · SpendGuard';
    showActiveTab();
    await inspection.refresh(view);
    await workflow.refresh(view);
    await delivery.refresh(view);
    if(view==='home') home();
    if(view==='center') center();
    if(view==='lab') {
      resetContracts();
      preset('split');
      if(!state.available.length) notice('所有演练合同都已有记录，请先恢复初始样本。');
    }
    window.scrollTo(0,0);
  }
  async function load(next,dept) {
    assistant.cancel();
    state=await api('?'+new URLSearchParams({dept}));await refreshView(next);
  }
  $('role').onchange=()=>task(async()=>{
    await api('/role',{role:$('role').value});await load(view,state.dept);
    notice('已切换至'+state.roles[state.role]+'，仅影响本机演示权限。');
  });
  $('dept').onchange=()=>task(()=>load(view,$('dept').value));
  $('refresh').onclick=()=>task(()=>load(view,state?.dept||''));
  // The dashboard and the assistant share a department filter and a draft.
  function navigate(next) {
    const shared=next==='assistant'||(next==='home'&&view==='assistant');
    return task(()=>load(next,shared?state?.dept||'':''));
  }
  for(const b of all('[data-view]')) b.onclick=()=>navigate(b.dataset.view);
  for(const b of all('[data-kind]')) b.onclick=()=>rows(b.dataset.kind);
  for(const b of all('[data-case]')) b.onclick=()=>preset(b.dataset.case);
  task(()=>load(linked(),''));
  window.addEventListener('hashchange',()=>navigate(linked()));
})();
