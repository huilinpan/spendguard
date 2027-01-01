// The server owns all calculations. Prices and quantities remain decimal strings.
(() => {
  if (document.body.dataset.preview) return;
  const el = id => document.getElementById(id);
  const panel = el('operationsPanel'), tabs = el('opTabs'), controls = el('opControls');
  const status = el('opStatus'), results = el('opResults');
  const labels = {lines:'逐行核对', monthly:'月付计划', settle:'付款结算', statement:'客户对账', budget:'预算执行', closing:'关账复核'};
  let info, identity, active, generation=0, pending=false;
  const can = right => info?.permissions.includes(right);
  const node = (tag, text, cls) => {
    const n = document.createElement(tag);
    if (text !== undefined) n.textContent = text;
    if (cls) n.className = cls;
    return n;
  };
  function button(label, fn, primary=false) {
    const b=node('button',label,primary?'primary':'');
    b.type='button';
    b.onclick=()=>{ if(info && b.isConnected && !pending && !accountSwitchPending) return fn(); };
    return b;
  }
  function clear() {
    ++generation;
    identity=info=active=null;
    pending=panel.open=false;
    panel.hidden=true;
    for(const n of [tabs,controls,status,results]) n.replaceChildren();
  }
  function sync(account,visible) {
    if (!visible || !account?.company || !account.actor || !account.scope_context ||
        account.scope_restricted || !account.permissions.includes('read')) return clear();
    if (identity===account.scope_context) return;
    clear();
    info=account;
    identity=account.scope_context;
    panel.hidden=false;
    tabs.replaceChildren(...Object.entries(labels).map(([key,title])=>{
      const b=button(title,()=>open(key));
      b.dataset.view=key;
      return b;
    }));
  }
  function message(text='',error=false) {
    status.textContent=text;
    status.dataset.error=String(error);
  }
  function busy(value) {
    pending=value;
    panel.setAttribute('aria-busy',String(value));
    for(const n of [controls,results]) n.inert=value;
    for(const b of tabs.children) b.disabled=value;
  }
  function reset() {
    ++generation;
    busy(false);
    results.replaceChildren();
    message();
  }
  function open(key) {
    if (!info || pending || !Object.hasOwn(labels,key)) return;
    reset();
    active=key;
    if (el('deskTrail') && el('deskCrumb')?.parentElement===panel)
      el('deskTrail').textContent='履约与结算 / '+labels[key];
    controls.replaceChildren();
    for(const b of tabs.children) b.setAttribute('aria-pressed',String(b.dataset.view===key));
    if (key==='lines') lineEditor();
    else if (key==='monthly') monthlyEditor();
    else book(key);
  }
  panel.addEventListener('toggle',()=>{
    if (panel.open && !active) open('lines');
  });
  document.addEventListener('sg:account-switch',e=>{ if(e.detail.phase==='pending') clear(); else if(e.detail.phase==='failed') refreshWorkspace(); });
  document.addEventListener('sg:identity-changed',clear);
  window.OperationsUI={sync,clear,open};

  // Reject late results after a new query, a company switch, a role change or scope revocation.
  async function run(task, render, writing=false) {
    if (pending || !info || accountSwitchPending) return;
    const stamp=++generation;
    const live=()=>stamp===generation && info && !accountSwitchPending;
    busy(true);
    if(!writing) results.replaceChildren();
    message(writing?'正在登记，请勿重复提交…':'正在核对…');
    try {
      const data=await task();
      if (!live()) return;
      const check=await workspaceAPI('/api/workspace');
      if(!live()) return;
      if(check.scope_context!==identity || check.scope_restricted) {
        clear();
        await refreshWorkspace();
        return;
      }
      results.replaceChildren();
      message(writing?'已登记，以下为刷新后的记录。':'核对完成。');
      render(data);
    } catch(err) {
      if(!live()) return;
      if([401,403,409].includes(err.status) || writing) results.replaceChildren();
      message((err.message || '请求未完成')+(writing?'。请先重新查询，核实登记结果后再操作。':''),true);
    } finally {
      if (live()) busy(false);
    }
  }

  const fields = (parent, specs, values={}) => {
    const group=node('div',undefined,'op-fields');
    for(const [name,title,type='text',optional=false] of specs) {
      const label=node('label',title+(optional?'（选填）':''));
      const f=node(Array.isArray(type)?'select':'input');
      f.name=name;
      f.autocomplete='off';
      f.required=!optional;
      if(Array.isArray(type)) {
        for(const [value,text] of [['','请选择'],...type]) f.append(new Option(text,value));
      } else {
        f.type=['money','quantity','int'].includes(type)?'text':type;
        f.maxLength=name==='note'||name==='reason'?300:64;
        if(type==='int') {f.pattern='[0-9]{1,4}'; f.inputMode='numeric';}
        if(type==='money' || type==='quantity') {
          f.inputMode='decimal';
          f.pattern=type==='money'?'[0-9]{1,16}([.][0-9]{1,2})?':'[0-9]{1,8}([.][0-9]{1,4})?';
          f.title=type==='money'?'请填写最多两位小数的金额':'请填写最多四位小数的数量';
        }
      }
      if(values[name]!=null) f.value=values[name];
      label.append(f);
      group.append(label);
    }
    parent.append(group);
    return group;
  };
  function values(parent) {
    return Object.fromEntries(Array.from(parent.querySelectorAll('[name]'))
      .map(f=>[f.name,f.value.trim()]).filter(([,v])=>v));
  }
  function form(parent, title, hint, specs, defaults={}) {
    const f=node('form');
    f.autocomplete='off';
    f.append(node('h3',title),node('p',hint,'note'));
    const main=fields(f,specs,defaults);
    parent.append(f);
    return {f,main};
  }
  function submit({f,main},title,handler) {
    const b=node('button',title,'primary');
    b.type='submit';
    f.append(b);
    f.onsubmit=e=>{
      e.preventDefault();
      if(f.isConnected && info && !pending && !accountSwitchPending) return handler(values(main));
    };
  }
  function grid(title, headers, rows, root=results) {
    const table=node('table'), head=node('tr'), wrap=node('div',undefined,'op-scroll');
    wrap.tabIndex=0;
    wrap.setAttribute('role','region');
    wrap.setAttribute('aria-label',title);
    root.append(node('h4',title));
    if(!rows.length) {root.append(node('p','暂无记录','note'));return;}
    for(const label of headers) head.append(node('th',label));
    table.createTHead().append(head);
    const body=table.createTBody();
    for(const row of rows) {
      const tr=node('tr');
      for(const value of row) tr.append(node('td',value==null || value===''?'—':String(value)));
      body.append(tr);
    }
    wrap.append(table);
    root.append(wrap);
  }
  function stats(pairs) {
    const box=node('div',undefined,'op-stats');
    for(const [title,value] of pairs) {
      const metric=node('div');
      metric.append(node('span',title),node('strong',value ?? '—'));
      box.append(metric);
    }
    results.append(box);
  }
  function fold(title,expanded=false) {
    const d=node('details');
    d.open=expanded;
    d.append(node('summary',title));
    results.append(d);
    return d;
  }
  function repeat(f,title,specs,minimum,defaults={}) {
    const box=node('div',undefined,'op-repeat');
    function add(data={}) {
      if(box.children.length>=50) return message('每组最多 50 行。',true);
      const row=fields(box,specs,{...defaults,...data});
      row.append(button('移除',()=>{
        if(box.children.length>minimum) {row.remove(); if(controls.contains(box)) reset();}
        else message('请至少保留一行。',true);
      }));
    }
    const action=button('＋ 添加'+title,()=>{add(); if(controls.contains(box)) reset();});
    f.append(node('h4',title),box,action);
    const fill=rows=>{box.replaceChildren();rows.forEach(add);};
    if(minimum) add();
    return {fill,read:()=>Array.from(box.children,values)};
  }
  const ref=['reference','凭据号'];
  const amount=['amount','金额（元）','money'];
  const asOf=['as_of','截止日','date'];
  function lineEditor() {
    const editor=form(controls,'订单、收货与发票逐行核对','按物料或稳定的订单行标识核对。分批时请补全历史消耗。这里只试算数量和订单计价，不代替五单审核。',
      [['po_no','订单号'],['gr_no','收货单号'],['invoice_no','发票号'],['request_no','申请号'],
        ['mode','履约方式',[['all','整单'],['part','分批']]]],{mode:'all'});
    const f=editor.f;
    const base=[['line_id','本单行标识'],['sku','物料编码'],['unit','单位']];
    const link=['po_line_id','订单行标识'];
    const qty=['quantity','数量','quantity'];
    const price=['unit_price','单价（元）','money'];
    const orders=repeat(f,'订单行',[...base,qty,price],1);
    const receipts=repeat(f,'收货行',[...base,link,['qty_ordered','应收','quantity'],['qty_received','实收','quantity'],
      ['qty_rejected','拒收','quantity'],['qty_returned','退货','quantity']],1,{qty_rejected:'0',qty_returned:'0'});
    const invoices=repeat(f,'发票行',[...base,link,qty,price],1);
    const prior=repeat(f,'历史消耗',[['receipt_line_key','收货单号:行标识'],['po_line_key','订单行标识','text',true],qty,['request_no','历史申请号']],0);
    f.append(button('填入同总量错行示例',()=>{
      reset();
      for(const [key,v] of Object.entries({po_no:'PO-01',gr_no:'GR-01',invoice_no:'INV-01',request_no:'RQ-01',mode:'all'}))
        f.elements.namedItem(key).value=v;
      const rows=['A','B'].map((sku,i)=>({sku,line_id:sku,unit:'件',quantity:i?'4':'6',unit_price:'10.01'}));
      orders.fill(rows);
      receipts.fill(rows.map(r=>({...r,line_id:'G'+r.sku,po_line_id:r.sku,qty_received:r.quantity,qty_ordered:r.quantity})));
      invoices.fill(rows.map(r=>({...r,line_id:'I'+r.sku,po_line_id:r.sku,quantity:r.sku==='A'?'4':'6'})));
      prior.fill([]);
    }));
    f.oninput=reset;
    submit(editor,'核对明细',({mode,...data})=>run(()=>workspaceAPI('/api/procurement/lines',
      {...data,partial:mode==='part',orders:orders.read(),receipts:receipts.read(),invoices:invoices.read(),prior:prior.read()}),r=>{
      stats([['行级核对',r.findings.length?'存在差异':'数量一致'],['差异条数',r.findings.length],['本批订单计价（元）',r.expected_partial_amount]]);
      if(r.mapping_reason) results.append(node('p',r.mapping_reason));
      grid('逐行差异',['核对依据','预期','实际','处理'],r.findings.map(x=>[x.message,x.expected,x.actual,x.disposition==='manual'?'人工复核':'核实差异']));
    }));
  }
  function monthlyEditor() {
    const editor=form(controls,'月度合同计划','试算不会修改正式额度。起始日和期数或截止日须有合同依据，已确认条款请到合同义务中查阅。',
      [['total','合同总额（元）','money'],['planned','计划总额（元）','money'],['start','首期锚点','date',true],
       ['end','最后锚点','date',true],['count','期数','int',true],['days','触发后天数','int'],
       ['cap','总上限（元）','money',true],['per_cap','每期上限（元）','money',true],
       ['tail','尾差归属',[['last','末期'],['first','首期']]],asOf],{days:'0',tail:'last',as_of:info.audit_day});
    editor.f.oninput=reset;
    submit(editor,'展开月付计划',data=>{
      for(const key of ['count','days']) if(data[key]) data[key]=Number(data[key]);
      return run(()=>workspaceAPI('/api/procurement/monthly',data),r=>{
        if(!r.reliable) return message(r.reason || '依据不足，须人工复核。',true);
        stats([['计划总额',r.total_planned],['上限内金额',r.total_effective],['截止日累计到期',r.due_amount]]);
        grid('分期明细 · 人民币元',['期次','月度锚点','到期日','计划额','单期上限','有效额'],r.rows.map(x=>
          [x.period_index,x.period_date,x.due_on,x.planned_amount,x.cap_amount,x.effective_amount]));
      });
    });
  }
  function book(key) {
    const day=info.audit_day, period=day.slice(0,7);
    const defs={
      settle:['在途付款与银行扣款','部分结算不改写原账本。分配和反向更正按发生日计入。', [asOf]],
      statement:['客户往来对账','核销净收款冲减应收。承诺、催收草稿与争议不会代替收款。',[['start','起始日','date'],asOf,['counterparty','客户全称','text',true]]],
      budget:['预算转实、退款与归属','公司、部门与项目分层复算，各层不可相加。', [asOf]],
      closing:['跨模块关账复核','核对截止日差异、来源版本与逐日现金流。准备和正式关账分别登记。',[['period','核对期间','month'],asOf,
        ['ar_collection_on','假设收款日','date',true],['partial_ar_amount','假设部分回款（元）','money',true]]]
    };
    const editor=form(controls,...defs[key],{as_of:day,period,start:period+'-01'});
    editor.f.oninput=reset;
    submit(editor,'查询与刷新',filter=>{
      const dayQuery='?as_of='+filter.as_of;
      const read=()=>{
        const url='/api/'+({settle:'payment-settlements',statement:'receivables/statement',
          budget:'budgets/tiers',closing:'close/cross-check'})[key]+'?'+new URLSearchParams(filter);
        const requests=[workspaceAPI(url)];
        if(key==='budget') requests.push(workspaceAPI('/api/budgets'+dayQuery));
        if(key==='settle' && can('register') && filter.as_of===day) requests.push(workspaceAPI('/api/bank-entries'));
        return Promise.all(requests);
      };
      function save(path,payload,title) {
        if(!confirm(title+' · 凭据 '+payload.reference+'\n仅登记企业本地记录，不向银行发出指令。')) return;
        return run(async()=>{
          const reply=await workspaceAPI('/api/'+path,payload);
          if(reply.duplicate) throw Error('相同请求已登记，未重复写入');
          if(!info || !editor.f.isConnected || accountSwitchPending) return;
          return read();
        },display,true);
      }
      const display=([data,extra])=>{
        const custom=filter.ar_collection_on || filter.partial_ar_amount;
        const writer=filter.as_of===day && !custom ? save : null;
        if (!writer) results.append(node('p',custom?'自定义情景仅供测算，清空假设并重新查询后才可登记。':'所选日期仅支持查阅。登记操作请切回今日。','note'));
        ({settle:settlements,statement:statements,budget:budgets,closing:closeCheck})[key](data,writer,extra);
      };
      return run(read,display);
    });
  }

  function settlements(data,save,banks) {
    stats([['已付（元）',data.settled_paid],['在途（元）',data.remaining_in_flight],['合同占用（元）',data.contract_committed]]);
    results.append(node('p','结算 v'+data.version+' · 原账本 v'+data.ledger_version+' · 原已付 '+data.legacy_paid+' · 原在途 '+data.legacy_in_flight,'note'));
    grid('申请分配',['合同','申请','供应商','发票','已付','剩余在途','合同占用'],data.requests.map(r=>
      [r.contract_no,r.request_no,r.supplier,r.invoice_no,r.settled_paid,r.remaining_in_flight,r.contract_committed]));
    grid('结算轨迹',['日期','类型','凭据','分配标识','申请','银行流水标识','金额','来源版本','说明'],data.events.flatMap(e=>
      e.legs.map(l=>[e.settled_on,e.kind==='settle'?'扣款':'反向更正',e.reference,e.reverses_settlement_id||e.settlement_id,
        l.contract_no+' / '+l.request_no,l.bank_entry_id,l.amount.amount,'账本 v'+e.ledger_version+' · 流水 v'+e.bank_version,e.note])));
    if(!save || !can('register')) return;
    const rows=data.requests.filter(r=>r.legacy_status==='in_flight' && r.remaining_in_flight!=='0.00');
    const entries=banks.entries.filter(b=>b.status==='imported' && b.direction==='outflow' && b.currency==='CNY');
    if(rows.length && entries.length) {
      const editor=form(results,'确认银行扣款','同一次提交可分配多笔。流水下拉显示原额，实际可分配金额由服务端复核。',
        [['settled_on','扣款日期','date'],ref,['note','说明','text',true]],{settled_on:data.as_of});
      const legs=repeat(editor.f,'分配行',[
        ['request','在途申请',rows.map((r,i)=>[String(i),r.contract_no+' / '+r.request_no+' · '+r.remaining_in_flight])],
        ['bank_entry_id','银行流水',entries.map(e=>[e.entry_id,e.bank_txn_id+' · '+e.counterparty+' · '+e.amount])],
        amount,['open_item_id','应付未结项标识','text',true]],1);
      submit(editor,'确认结算',body=>save('payment-settlements',{...body,version:data.version,
        legs:legs.read().map(({request,...l})=>{
          const {contract_no,request_no}=rows[request];
          return {...l,contract_no,request_no};
        })},'确认结算'));
    } else results.append(node('p','登记需要在途申请和已导入的人民币支出流水。','note'));
    const reversed=new Set(data.events.map(e=>e.reverses_settlement_id));
    const options=data.events.filter(e=>e.kind==='settle'&&!reversed.has(e.settlement_id))
      .map(e=>[e.settlement_id,e.reference+' · '+e.settled_on]);
    if(options.length) {
      const reverse=form(results,'反向更正','整笔撤回所选分配，保留原始扣款证据。',
        [['settlement_id','原结算',options],['settled_on','更正日期','date'],ref,['note','更正依据']],{settled_on:data.as_of});
      submit(reverse,'登记反向更正',body=>save('payment-settlements/reverse',{...body,version:data.version},'反向更正'));
    }
  }

  function statements(data,save) {
    grid('往来汇总 · '+data.start+' 至 '+data.as_of,['客户','期初','新增','核销净额','其中冲销','未结','争议余额','承诺金额'],
      data.statements.map(r=>[r.counterparty,r.opening,r.additions,r.receipts,r.reversed_receipts,r.closing,r.disputed_balance,r.promised_amount]));
    grid('开票与来源',['客户','合同','发票','开票日','到期日','原额','未结','未结项标识'],data.items.map(i=>
      [i.counterparty,i.sales_contract_no,i.invoice_no,i.issued_on,i.due_on,i.original_amount,i.closing,i.item_id]));
    grid('收款核销与冲销 · 分配 v'+data.allocation_version,['日期','发票','流水','金额','凭据','核销标识','冲销原标识'],
      data.items.flatMap(i=>i.events.map(e=>[e.date,i.invoice_no,e.bank_txn_id,e.amount,e.reference,e.allocation_id,e.reverses])));
    grid('回款承诺变更',['登记日','客户','预计日','金额','状态','凭据','说明'],data.promise_timeline.map(r=>
      [r.recorded_on,r.counterparty,r.expected_on,r.promised_amount,r.active?'生效':r.superseded?'已更新':r.status,r.reference,r.note]));
    if(save && can('submit')) {
      const editor=form(results,'登记销售来源','核实合同与开票后，将同步建立人民币应收未结项。',
        [['counterparty','客户全称'],['sales_contract_no','销售合同号'],['invoice_no','销售发票号'],['billed_amount','开票金额（元）','money'],
         ['issued_on','开票日','date'],['due_on','到期日','date'],ref],{issued_on:data.as_of});
      submit(editor,'建立应收未结项',body=>save('receivables/sources',{...body,version:data.receivables_version},'登记销售来源'));
    }
  }

  function budgets(data,save,book) {
    if(book.version!==data.version) throw Error('预算已更新，请重新查询。');
    const titles={company:'公司',department:'部门',project:'项目'};
    grid('三级预算 · v'+data.version,['层级','归属','预算','额度','预占','承诺','实际','退款返还','退款不返还','可用'],
      Object.entries(data.tiers).flatMap(([k,list])=>list.map(r=>[titles[k],r.project||r.department||'全公司',r.budget_id,
        r.limit_amount,r.reserved_amount,r.committed_amount,r.actual_amount,r.refunded_returned_amount,r.refunded_unreturned_amount,r.available_amount])));
    const un=data.unassigned;
    grid('历史待归属',['缺失维度','合同','申请','供应商','金额'],['department','project'].flatMap(k=>
      un[k+'_missing_records'].map(r=>[titles[k],r.contract_no,r.request_no,r.supplier,r.amount])));
    const requests=book.budgets.flatMap(b=>b.active_requests.map(r=>({...r,budget_id:b.budget_id,currency:b.currency})));
    grid('申请明细',['预算','合同','申请','预占','承诺','实际','已返还','未返还'],requests.map(r=>
      [r.budget_id,r.contract_no,r.request_no,r.reserved_amount,r.committed_amount,r.actual_amount,r.refunded_returned,r.refunded_unreturned]));
    const actions={actualize:'转实际',refund:'退款',reattribute:'重归属',allocate:'建账',reserve:'预占',commit:'承诺',release:'释放'};
    grid('近期事件 · 最近 30 条中截至所选日发生的记录',['版本','日期','动作','预算','申请','金额','退款政策','依据','说明'],
      book.events.filter(e=>e.occurred_on<=data.as_of).map(e=>[e.version,e.occurred_on,actions[e.action],e.budget_id,e.request_no,e.amount,
        e.refund_policy==='return_to_budget'?'返还':e.refund_policy==='no_return'?'不返还':'',e.reference,e.reason]));
    if(!save || !requests.length) return;
    const choices=requests.map((r,i)=>[String(i),[r.budget_id,r.contract_no,r.request_no].filter(Boolean).join(' / ')]);
    function action(key,extra,hint) {
      const title=actions[key];
      const editor=form(results,title,hint,[['request','原预算与申请',choices],amount,...extra,ref,['reason','业务依据']]);
      submit(editor,'登记'+title,({request,...payload})=>{
        const {budget_id,contract_no,request_no,currency}=requests[request];
        const source=key==='reattribute'?{source_budget_id:budget_id}:{budget_id};
        return save('budgets/'+key,{...payload,...source,contract_no,request_no,currency,version:data.version,
          idempotency_key:'desk-'+key+'-'+payload.reference},'登记'+title);
      });
    }
    if(can('register')) {
      action('actualize',[],'只转换已预占或已承诺的金额，凭据号须唯一。');
      action('refund',[['refund_policy','返还政策',[['return_to_budget','返还预算'],['no_return','不返还预算']]],
        ['cause','处理原因',[['refund','实际退款'],['credit_note','票面红冲'],['cross_period_adjust','跨期调整']]]],
        '须明确选择政策和原因。凭据号用于识别重试。此处只调整预算，不发起退款。');
    }
    if(can('approve')) action('reattribute',[['target_budget_id','目标预算',book.budgets.map(b=>[b.budget_id,b.budget_id+' · '+b.label])]],
      '仅迁移未转实际的占用，保留来源和变更依据。');
  }
  function closeCheck(data,save) {
    const version=data.cross_close_version;
    stats([['实际截止日',data.cutoff],['待解释阻断',data.unexplained_blocking_count],['关账准入',data.formal_close_allowed?'可复核':'受阻']]);
    for(const reason of data.blocking_reasons) results.append(node('p',reason,'note'));
    grid('差异清单 · v'+version,['模块','差异说明','金额','状态','责任人','修正凭据','说明','来源'],
      data.discrepancies.map(d=>[d.module,d.description,d.amount.amount,
        ({open:'待处理',resolved:'已修正',explained:'已解释'})[d.status]||d.status,d.owner_person,d.correction_ref,d.correction_note,d.source_refs.join('、')]));
    grid('跨月轨迹',['发生日','来源','金额','说明','关联依据'],data.traces.map(t=>[t.event_date,t.source_ref,t.amount.amount,t.detail,t.related_refs.join('、')]));
    const match=data.match_verification, links=data.module_links;
    grid('匹配与核销',['已确认','已拒绝','有效核销笔数','核销金额','已冲销笔数'],[[
      match.confirmed_decision_count,match.rejected_decision_count,match.active_allocation_count,
      match.active_allocation_total,match.reversed_allocation_count]]);
    grid('台账与结算对照',['原账本已付','原账本在途','结算已付','结算后在途','未达调拨笔数','已存底稿版本'],[[
      links.payment_ledger.legacy_paid,links.payment_ledger.legacy_in_flight,links.payment_settlements.settled_paid,
      links.payment_settlements.remaining_in_flight,links.treasury.in_transit_transfer_count,links.workpapers.saved_versions.join('、')]]);
    const cash=data.cashflow_daily_replay;
    const scenarios=cash.accounts || Object.values(cash.scenarios || {});
    const daily=fold(cash.accounts?'分账户逐日复算':'现金情景逐日复算',true);
    if(!scenarios.length) daily.append(node('p','当前没有可回放的现金流数据。'));
    for(const scenario of scenarios) grid((scenario.label||scenario.account_label)+' · 期末 '+scenario.ending_balance,
      ['日期','期初','流入','流出','期末','来源'],scenario.daily.map(d=>
        [d.day,d.opening_balance,d.inflow,d.outflow,d.closing_balance,d.event_refs.join('、')]),daily);
    grid('关账留痕',['阶段','版本','截止日','凭据','底稿版本','说明'],[...data.prepare_records,...data.formal_close_records].map(r=>
      [r.action==='prepare'?'准备':'正式',r.version,r.as_of,r.reference,r.workpaper_version||'未绑定',r.note]));
    const evidence=fold('核对依据与快照摘要');
    evidence.append(node('p','SHA-256 '+data.snapshot_digest));
    grid('匹配候选依据',['决定','候选标识'],[
      ...match.confirmed_candidate_ids.map(id=>['确认',id]),...match.rejected_candidate_ids.map(id=>['拒绝',id])],evidence);
    grid('来源版本',['来源','版本'],Object.entries(data.source_versions),evidence);
    for(const text of data.notes) evidence.append(node('p',text));
    if(!save) return;
    const basis={version,period:data.period,as_of:data.as_of};
    if(can('approve') && data.discrepancies.length) {
      const edit=form(results,'登记差异处置','指派需填写责任人。解释或修正需凭据和说明，处置记录不会自动清除底层差额。',
        [['discrepancy_id','差异项',data.discrepancies.map(d=>[d.discrepancy_id,d.description])],
         ['action','动作',[['assign','指派'],['explain','解释'],['resolve','修正'],['reopen','重新打开']]],
         ['owner_person','责任人','text',true],['correction_ref','修正凭据','text',true],ref,['note','说明']]);
      submit(edit,'保存处置',body=>save('close/discrepancies',{...body,...basis},'登记差异处置'));
    }
    function stage(path,title) {
      const edit=form(results,title,'本地合成期间 '+data.period+'，底稿版本留空时使用当前可用版本。',
        [ref,['workpaper_version','月结底稿版本','int',true],['note','说明','text',true]]);
      submit(edit,title,body=>{
        if(body.workpaper_version) body.workpaper_version=Number(body.workpaper_version);
        return save('close/'+path,{...body,...basis},title);
      });
    }
    if(can('register')) stage('prepare','登记关账准备');
    if(can('approve') && data.formal_close_allowed && data.prepare_records.length) stage('formal','确认正式关账');
    else if(can('approve')) results.append(node('p','请先完成关账准备并核实所有阻断差额。','note'));
  }
})();
