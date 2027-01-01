// SG-62..65. Ledger state, currency amounts and authority come from the server.
(() => {
  if(document.body.dataset.preview) return;
  const el=id=>document.getElementById(id);
  const panel=el('glPanel'), tabs=el('glTabs'), filters=el('glFilters'), out=el('glResults'), status=el('glStatus');
  const views={setup:'账套设置',opening:'期初余额',vouchers:'凭证处理',replay:'账簿回放',
    mappings:'来源映射',reconcile:'总分核对',close:'锁期与重开',statements:'管理样表'};
  const caps={prepare_voucher:'制单',review_voucher:'复核',post_voucher:'过账',confirm_opening:'期初确认',close_period:'关期'};
  const categories={asset:'资产',liability:'负债',equity:'权益',revenue:'收入',expense:'费用'};
  const sides={debit:'借',credit:'贷'}, dims={counterparty:'往来单位',department:'部门',project:'项目'};
  const kinds={normal:'普通',reversal:'全额冲销',partial_reversal:'部分冲销',replacement:'替代更正'};
  const states={draft:'待复核',reviewed:'待过账',posted:'已过账',rejected:'已驳回'};
  let info, view, ledgerId, period, busy=false, seq=0;
  const api=(path,data)=>workspaceAPI('/api/accounting/'+path,data);
  const allowed=p=>info.permissions.includes(p);
  const available=key=>key!=='statements'||allowed('read_statements');
  // Ledger and planning forms share display-only controls, never the active account or request state.
  window.createDeskForms = (out,enabled,message) => {
    const node=(tag,text,cls)=>{
      const e=document.createElement(tag);
      if(text!=null) e.textContent=text;
      if(cls) e.className=cls;
      return e;
    };
    function button(label,fn) {
      const b=node('button',label);
      b.type='button';
      b.onclick=()=>{if(b.isConnected && enabled()) return fn();};
      return b;
    }
    function note(parent,text) {parent.append(node('p',text,'note'));}
    function fold(parent,title,open=false) {
      const d=node('details');
      d.open=open;
      d.append(node('summary',title));
      parent.append(d);
      return d;
    }
    function stats(items,parent=out) {
      const box=node('div',null,'op-stats');
      for(const [key,value] of items) {
        const m=node('div');
        m.append(node('span',key),node('strong',value??'—'));
        box.append(m);
      }
      parent.append(box);
    }
    function grid(title,headers,rows,parent=out) {
      parent.append(node('h4',title));
      if(!rows.length) return note(parent,'暂无记录');
      const wrap=node('div',null,'op-scroll'),table=node('table'),tr=node('tr');
      wrap.tabIndex=0;
      wrap.setAttribute('aria-label',title);
      wrap.setAttribute('role','region');
      for(const label of headers) tr.append(node('th',label));
      table.createTHead().append(tr);
      const body=table.createTBody();
      for(const row of rows) {
        const line=node('tr');
        for(const v of row) line.append(node('td',v==null||v===''?'—':v));
        body.append(line);
      }
      wrap.append(table);
      parent.append(wrap);
    }
    // A field is [name, label, input type or options, optional]. Decimal values never pass through Number.
    function fields(parent,specs,initial={}) {
      const block=node('div',null,'op-fields');
      for(const [name,label,type='text',optional=false] of specs) {
        const wrap=node('label',label+(optional?'（选填）':''));
        const choices=typeof type==='object';
        const input=node(choices?'select':'input');
        input.name=name;
        input.required=!optional;
        input.autocomplete='off';
        if(choices) {
          input.append(new Option(optional?'不限或留空':'请选择',''));
          for(const [k,v] of Array.isArray(type)?type:Object.entries(type)) input.append(new Option(v,k));
        } else {
          input.type=['amount','index'].includes(type)?'text':type;
          input.maxLength=['reason','note'].includes(name)?300:128;
          if(type==='amount') {
            input.pattern='[0-9]{1,16}([.][0-9]{1,2})?';
            input.inputMode='decimal';
            input.title='金额最多两位小数';
          }
          if(type==='index') {input.pattern='[1-9][0-9]{0,2}';input.inputMode='numeric';}
        }
        if(initial[name]!=null) input.value=initial[name];
        wrap.append(input);
        block.append(wrap);
      }
      parent.append(block);
      return block;
    }
    function values(group) {
      return Object.fromEntries([...group.querySelectorAll('[name]')].map(e=>[e.name,e.value.trim()]).filter(([,v])=>v));
    }
    function choices(parent,labels,selected=[]) {
      const box=node('div',null,'gl-options');
      const checks=Object.entries(labels).map(([k,label])=>{
        const input=node('input'),wrap=node('label',label);
        input.type='checkbox'; input.value=k; input.checked=selected.includes(k);
        wrap.prepend(input);box.append(wrap);
        return input;
      });
      parent.append(box);
      return ()=>checks.filter(e=>e.checked).map(e=>e.value);
    }
    function repeated(parent,title,specs,initial,limit=200) {
      const box=node('div',null,'op-repeat');
      function add(item={}) {
        if(box.children.length>=limit) return message('本组最多 '+limit+' 行。',true);
        const row=fields(box,specs,item);
        row.append(button('移除',()=>{row.remove();parent.dispatchEvent(new Event('input',{bubbles:true}));}));
      }
      for(const item of initial) add(item);
      parent.append(node('h4',title),box,button('＋ 添加'+title,()=>{add(); parent.dispatchEvent(new Event('input',{bubbles:true}));}));
      return ()=>Array.from(box.children,values);
    }
    function form(parent,title,specs,initial={},hint='') {
      const f=node('form');
      f.append(node('h3',title));
      if(hint) note(f,hint);
      const group=fields(f,specs,initial);
      parent.append(f);
      return {f,group,submit(label,fn){
        const b=node('button',label,'primary');
        b.type='submit';
        f.append(b);
        f.onsubmit=e=>{
          e.preventDefault();
          if(!f.isConnected || !enabled()) return;
          try {return fn(values(group));} catch(err) {message(err.message,true);}
        };
      }};
    }
    return {node,button,note,fold,stats,grid,fields,values,choices,repeated,form};
  };
  const {node,button,note,fold,stats,grid,fields,values,choices,repeated,form}=window.createDeskForms(out,()=>info && !busy && !accountSwitchPending,message);
  const ref=['reference','凭据号'], reason=['note','原因与依据'];
  const dimsFields=Object.entries(dims).map(([k,v])=>[k,v,'text',true]);
  function message(text='',error=false) {status.textContent=text;status.dataset.error=String(error);}
  function pending(on) {
    busy=on;
    panel.setAttribute('aria-busy',String(on));
    for(const e of [filters,tabs,out]) e.inert=on;
  }
  function clear() {
    ++seq;
    info=view=ledgerId=period=null;
    panel.open=false;panel.hidden=true;
    pending(false);message();
    for(const e of [filters,tabs,out]) e.replaceChildren();
  }
  function sync(next,visible) {
    if(!visible || !next?.actor || !next.company || !next.scope_context || next.scope_restricted ||
       !next.permissions.includes('read')) return clear();
    if(info?.scope_context===next.scope_context) return;
    clear();info=next;panel.hidden=false;
    for(const [key,title] of Object.entries(views)) if(available(key)) {
      const b=button(title,()=>open(key));
      b.dataset.view=key;
      tabs.append(b);
    }
  }
  function open(key) {
    if(!info || busy || !Object.hasOwn(views,key) || !available(key)) return;
    view=key;
    for(const b of tabs.children) b.setAttribute('aria-pressed',String(b.dataset.view===key));
    if(el('deskCrumb')?.parentElement===panel) el('deskTrail').textContent='合成核算 / '+views[key];
    return load();
  }
  // Reject completed responses from a prior account, including a switch performed in another tab.
  async function run(request,render,writing=false) {
    if(busy || !info || accountSwitchPending) return;
    const id=++seq, actor=info.scope_context;
    const live=()=>id===seq && info?.scope_context===actor && !accountSwitchPending;
    pending(true);
    message(writing?'正在提交，请勿重复操作…':'正在核对账套…');
    try {
      const data=await request(live);
      if(!live()) return;
      const now=await workspaceAPI('/api/workspace');
      if(!live()) return;
      if(now.scope_context!==actor || now.scope_restricted) {
        clear();await refreshWorkspace();return;
      }
      message();
      return render(data);
    } catch(err) {
      if(!live()) return;
      if(writing || [401,403,409].includes(err.status)) out.replaceChildren();
      message((err.message||'操作失败')+(writing?'。请刷新核实凭据后再操作。':''),true);
    } finally {if(id===seq) pending(false);}
  }
  function save(path,body,title) {
    if(!confirm(title+' · '+body.ledger_id+' · '+body.reference+'\n仅写入独立合成账套。')) return;
    return run(()=>api(path,body),reply=>{
      pending(false);
      if(path==='ledgers') {ledgerId=body.ledger_id;period=null;}
      if(path==='statements/archive') return load({version:String(reply.statement_version)},'已归档 v'+reply.statement_version+' · '+body.reference);
      if(path==='periods') period=body.period;
      if(path==='mappings/source-revision') return load({},reply.posted_reversal_required_ids.length?
        '已过账凭证须冲销 · '+reply.posted_reversal_required_ids.join('、'):'待重新复核 '+reply.marked_stale_draft_ids.length+' 张');
      return load({},(reply.duplicate?'此前已登记':'已登记')+' · '+body.reference);
    },true);
  }
  function selector(name,title,items,value,change) {
    const wrap=node('label',title),s=node('select');
    s.name=name;
    for(const [key,label] of items) s.append(new Option(label,key));
    s.value=value;s.onchange=()=>change(s.value);
    wrap.append(s);
    filters.append(wrap);
  }
  function load(search={},success='') {
    if(busy || !info || accountSwitchPending) return;
    out.replaceChildren();
    return run(async live=>{
      const list=(await api('ledgers')).ledgers;
      if(!live()) return;
      const ledger=list.find(x=>x.ledger_id===ledgerId) || list[0];
      if(!ledger) return {list};
      const id=ledger.ledger_id;
      const periods=Object.values(ledger.periods).sort((a,b)=>b.start_date.localeCompare(a.start_date));
      const current=periods.find(x=>x.period===period)||periods[0];
      const args={ledger_id:id,...current && {period:current.period}};
      const get=(path,more={})=>api(path+'?'+new URLSearchParams({...args,...more}));
      const tasks={};
      if(view==='setup' && allowed('manage')) tasks.team=workspaceAPI('/api/team');
      if(view==='opening') tasks.detail=api('ledgers?'+new URLSearchParams({ledger_id:id}));
      if(current) {
        if(view==='opening') tasks.tb=get('trial-balance');
        if(['vouchers','mappings'].includes(view)) {
          tasks.book=api('vouchers?'+new URLSearchParams({ledger_id:id}));
          tasks.map=get('mappings');
        }
        if(view==='replay') tasks.replay=get('ledger-replay',search);
        if(view==='reconcile' || view==='close') tasks.recon=get('reconcile',search);
        if(view==='close' || view==='statements') tasks.close=get('period-close');
        if(view==='statements') tasks.report=get('statements',search);
      }
      const results=await Promise.all(Object.values(tasks));
      if(!live()) return;
      if(view==='opening' && tasks.detail) {
        const detail=await tasks.detail;
        const latest=(await api('ledgers')).ledgers.find(x=>x.ledger_id===id);
        if(!latest || latest.version!==ledger.version || detail.ledgers[0].version!==ledger.version)
          throw Error('账套或核算授权已变更，请刷新。');
      }
      return {list,ledger,periods,current,args,...Object.fromEntries(Object.keys(tasks).map((k,i)=>[k,results[i]]))};
    },data=>{
      const {list,ledger,periods,current}=data;
      filters.replaceChildren();
      ledgerId=ledger?.ledger_id;period=current?.period;
      if(ledger) selector('ledger_id','合成账套',list.map(x=>[x.ledger_id,x.name+' · '+x.ledger_id]),ledgerId,
        v=>{ledgerId=v;period=null;load();});
      if(current) selector('period','期间',periods.map(x=>[x.period,x.period+(x.status==='closed'?' · 已锁定':'')]),period,
        v=>{period=v;load();});
      filters.append(button('刷新账套',()=>load()));
      if(!ledger) {
        note(out,'暂无合成账套。管理员可在账套设置中创建，付款记录不会自动转入。');
        if(view==='setup' && allowed('manage')) createLedger();
      } else {
        const can=(...keys)=>keys.some(k=>ledger.current_capabilities.includes(k));
        const active=Object.values(ledger.accounts).filter(a=>a.active).map(a=>[a.code,a.code+' '+a.name]);
        const writable=ledger.enabled && current?.status==='open';
        const context={...data,can,writable,active};
        note(out,'人民币 CNY · 账套 v'+ledger.version+(ledger.enabled?' · 已启用':' · 未启用')+
          ' · 专项授权 '+(ledger.current_capabilities.map(c=>caps[c]).join('、')||'无'));
        if(view==='setup') setup(context);
        else if(!current) note(out,'请先在账套设置中登记会计期间。');
        else if(view==='opening') opening(context);
        else if(view==='vouchers') vouchers(context);
        else if(view==='replay') replay(context,search);
        else window.GLReports.render(view,context,search,{out,note,fold,grid,stats,form,repeated,save,load,
          allowed,info,ref,reason,dimsFields,trial});
      }
      message(success||'已读取 · '+views[view]);
    });
  }
  document.addEventListener('sg:identity-changed',clear);
  document.addEventListener('sg:account-switch',e=>{
    if(e.detail.phase==='pending') clear();
    if(e.detail.phase==='failed') refreshWorkspace();
  });
  panel.addEventListener('toggle',()=>{if(panel.open && !view) open('setup');});
  window.AccountingUI={sync,open,clear};
  function createLedger() {
    form(out,'创建合成账套',[['ledger_id','账套编号'],['name','账套名称'],ref],{},
      '本位币为人民币，创建后默认关闭。').submit('创建账套',data=>save('ledgers',data,'创建账套'));
  }
  function setup({ledger,periods,team}) {
    const admin=allowed('manage'), accounts=Object.values(ledger.accounts);
    const basis={ledger_id:ledgerId,version:ledger.version};
    stats([['科目',accounts.length],['会计期间',periods.length],['过账入口',ledger.enabled?'已启用':'已关闭']]);
    grid('科目表',['编码','科目','类别','余额方向','上级','必填维度','状态','版本'],accounts.map(a=>[
      a.code,a.name,categories[a.category],sides[a.normal_side],a.parent_code,a.required_dims.map(d=>dims[d]).join('、'),
      a.active?'启用':'停用',a.version]));
    grid('会计期间',['期间','开始日','结束日','状态'],periods.map(p=>[p.period,p.start_date,p.end_date,p.status==='closed'?'已锁定':'开放']));
    if(!admin) return;
    const list=team.members.filter(m=>m.active);
    const change=ledger.enabled?'关闭过账入口':'启用账套';
    form(out,change,[ref]).submit(change,data=>save('ledgers/toggle',{...basis,...data,enabled:!ledger.enabled},change));
    const accountFields=[['code','科目编码'],['name','名称'],['category','类别',categories],
      ['normal_side','余额方向',sides],['parent_code','上级编码','text',true],['active','状态',{yes:'启用',no:'停用'}],ref];
    function accountEdit(parent,a) {
      const title=a?'更新科目':'新增科目';
      const editor=form(parent,title,accountFields,{...a,active:a&&!a.active?'no':'yes'},'勾选必须填写的辅助核算维度。');
      if(a) editor.group.querySelector('[name=code]').readOnly=true;
      const checks=choices(editor.f,dims,a?.required_dims);
      editor.submit(title,data=>save('accounts',{...basis,...data,active:data.active==='yes',
        required_dims:checks(),is_update:!!a},title+' '+data.code));
    }
    accountEdit(out);
    if(accounts.length) {
      const d=fold(out,'修改或停用科目'),pick=node('select'),target=node('div');
      pick.setAttribute('aria-label','选择待修改科目');
      pick.append(new Option('选择待修改科目',''));
      for(const a of accounts) pick.append(new Option(a.code+' '+a.name,a.code));
      pick.onchange=()=>{target.replaceChildren(); if(pick.value) accountEdit(target,ledger.accounts[pick.value]);};
      d.append(pick,target);
    }
    form(out,'登记会计期间',[['period','期间','month'],['start_date','开始日','date'],['end_date','结束日','date'],ref])
      .submit('登记期间',data=>save('periods',{...basis,...data},'登记期间 '+data.period));
    grid('核算专项授权',['成员','岗位','成员版本','已授能力','授权状态'],list.map(m=>{
      const g=ledger.grants[m.actor];
      return [m.login,m.role,m.version,g?.capabilities.map(c=>caps[c]).join('、'),
        !g?.active?'未授权':(g.member_version||1)!==m.version?'须重新授权':'已授权'];
    }));
    const grant=form(out,'调整专项授权',[['actor','在职成员',list.map(m=>[m.actor,m.login+' · '+m.role])],
      ['active','操作',{grant:'按勾选更新全部能力',revoke:'撤销全部专项授权'}],ref],{},
      '独立于付款审批。请逐项核对，未勾选的旧能力将被收回。制单、复核、过账须由三人执行。');
    const selected=choices(grant.f,caps);
    grant.submit('保存授权',data=>{
      const active=data.active==='grant', capabilities=active?selected():[];
      if(active && !capabilities.length) throw Error('请勾选要授予的专项能力。');
      const name=list.find(m=>m.actor===data.actor).login;
      return save('grants',{...basis,...data,active,capabilities},name+' · '+(active?capabilities.map(k=>caps[k]).join('、'):'全部撤销'));
    });
    createLedger();
  }
  function trial(tb,parent=out) {
    const t=tb.totals;
    stats([['期末借方',t.ending_debit],['期末贷方',t.ending_credit],['试算',tb.balanced?'平衡':'不平衡']],parent);
    const cols=r=>[r.opening_debit,r.opening_credit,r.period_debit,r.period_credit,r.ending_debit,r.ending_credit];
    grid('科目余额表 · 仅计生效期初与已过账凭证',['编码','名称','期初借','期初贷','本期借','本期贷','期末借','期末贷'],
      [...tb.accounts.map(a=>[a.account_code,a.account_name,...cols(a)]),['合计','',...cols(t)]],parent);
  }
  function opening({detail,tb,can,writable,active,args,current}) {
    trial(tb);
    const review=detail.ledgers[0].opening_review;
    if(!review || review.confirmed) {
      note(out,tb.has_confirmed_opening?'期初已生效，调整请另制凭证。':'本期间尚无生效期初。');
      return;
    }
    for(const p of review.pending) {
      const d=fold(out,'待确认 · '+p.batch_id+' · '+p.period,true);
      note(d,'基准日 '+p.as_of+' · 提交人 '+p.actor+' · 依据 '+p.reference+' · 账套 v'+p.ledger_version);
      grid('待核对期初',['科目','方向','金额','往来','部门','项目'],p.lines.map(l=>
        [l.account_code,sides[l.side],l.amount.amount,l.counterparty,l.department,l.project]),d);
      note(d,'借 '+p.total_debit.amount+' · 贷 '+p.total_credit.amount+' · 摘要 '+p.digest);
      if(can('confirm_opening','review_voucher') && writable && p.actor!==info.actor && period===p.period)
        form(d,'独立确认 '+p.batch_id,[ref]).submit('确认期初',data=>save('openings/confirm',{...data,ledger_id:ledgerId,
          opening_id:p.opening_id,expected_digest:p.digest,opening_version:review.version},'确认期初 '+p.batch_id));
    }
    if(!writable || !can('prepare_voucher','confirm_opening')) return;
    const edit=form(out,'期初批次预检',[['as_of','基准日','date']],{as_of:current.start_date},
      '按科目逐行录入。须核实借贷、批次及维度，预检通过后由另一人确认。');
    const rows=repeated(edit.f,'期初行',[['account_code','科目',active],['side','方向',sides],
      ['amount','金额','amount'],...dimsFields],[{side:'debit'},{side:'credit'}],500);
    const check=node('div');
    out.append(check);
    edit.f.oninput=()=>check.replaceChildren();
    edit.submit('预检期初',data=>{
      const body={...args,...data,lines:rows()};
      check.replaceChildren();
      return run(()=>api('openings/preview',body),r=>{
        stats([['借方',r.total_debit],['贷方',r.total_credit],['差额',r.diff]],check);
        for(const issue of r.issues) note(check,issue);
        if(r.ok) form(check,'提交期初',[['batch_id','来源批次'],ref],{},'预检摘要 '+r.digest)
          .submit('提交待确认',meta=>save('openings/submit',{...body,...meta,opening_version:review.version},'提交期初 '+meta.batch_id));
        message(r.ok?'预检平衡，核实后提交。':'预检未通过。',!r.ok);
      });
    });
  }
  function vouchers({book,map,can,writable,active,args,current}) {
    const basis={ledger_id:ledgerId,voucher_version:book.voucher_version};
    const draft={...args,...basis,coa_version:book.coa_version};
    const scoped=book.vouchers.filter(v=>v.period===period);
    stats([['待复核',scoped.filter(v=>v.status==='draft').length],['待过账',scoped.filter(v=>v.status==='reviewed').length],
      ['已过账',scoped.filter(v=>v.status==='posted').length]]);
    note(out,'显示当前期间凭证的最新状态。净额包含后续冲销，历史时点请查账簿回放。');
    for(const v of scoped) {
      const title=(v.voucher_no||v.reference)+' · '+kinds[v.correction_kind]+' · '+states[v.status]+' · '+v.total_amount.amount;
      const d=fold(out,title,['draft','reviewed'].includes(v.status));
      note(d,v.voucher_date+' · '+v.voucher_id+' · 来源 '+v.source_event_key+' / '+v.source_version+' · 账套 v'+v.coa_version);
      note(d,'制单 '+v.preparer+' · 复核 '+(v.reviewer||'—')+' · 过账 '+(v.poster||'—'));
      if(v.note) note(d,v.note);
      if(v.reverses_voucher_id||v.replaces_voucher_id) note(d,'关联原凭证 '+(v.reverses_voucher_id||v.replaces_voucher_id));
      grid('分录',['行','原行','科目','借方','贷方','往来','部门','项目','摘要'],v.lines.map(l=>
        [l.line_no,l.original_line_no,l.account_code,l.debit,l.credit,l.counterparty,l.department,l.project,l.summary]),d);
      if(v.status==='posted') note(d,'已冲销 '+v.posted_reversed_amount.amount+' · 净额 '+v.net_amount.amount);
      const stale=v.coa_version!==book.coa_version || map.stale_vouchers.some(x=>x.voucher_id===v.voucher_id);
      if(stale && ['draft','reviewed'].includes(v.status)) note(d,'来源、映射或账套版本已变更，请驳回后重制。');
      if(!writable || info.actor===v.preparer) continue;
      const id={...basis,voucher_id:v.voucher_id};
      if((v.status==='draft'||(stale && v.status==='reviewed')) && can('review_voucher')) {
        const actions=stale?{reject:'驳回'}:{approve:'复核通过',reject:'驳回'};
        form(d,'复核凭证',[['action','复核结论',actions],ref,['note','说明','text',v.status!=='reviewed']])
          .submit('提交复核',data=>save('vouchers/review',{...id,...data},actions[data.action]+' '+v.reference));
      }
      if(!stale && v.status==='reviewed' && can('post_voucher') && info.actor!==v.reviewer)
        form(d,'人工过账',[ref]).submit('确认过账',data=>save('vouchers/post',{...id,...data},'过账 '+v.reference+' · '+v.total_amount.amount));
    }
    if(!writable || !can('prepare_voucher')) return;
    function create(kind,parent) {
      const correcting=kind!=='normal', partial=kind==='partial_reversal';
      const original=book.vouchers.filter(v=>v.status==='posted'&&v.period<=period&&v.correction_kind!=='reversal'&&v.correction_kind!=='partial_reversal');
      if(correcting && !original.length) return;
      const specs=correcting?[['reverses_voucher_id','原凭证',original.map(v=>[v.voucher_id,v.voucher_no+' · '+v.source_event_key+' · 净额 '+v.net_amount.amount])]]:[];
      specs.push(['voucher_date','凭证日期','date'],['source_event_key','新来源事件标识'],['source_version','来源版本'],ref);
      if(correcting) specs.push(reason);
      const title=correcting?kinds[kind]+'草稿':'新建凭证草稿';
      const edit=form(parent,title,specs,{voucher_date:current.start_date},kind==='reversal'?'按原分录自动反向。已部分冲销请按剩余金额逐行处理。':
        '借方和贷方每行只填一侧。提交草稿不会改变余额。');
      const lineFields=[['account_code','科目',active],['debit','借方','amount',true],['credit','贷方','amount',true],['summary','摘要'],...dimsFields];
      if(partial) lineFields.unshift(['original_line_no','原行号','index']);
      const rows=kind==='reversal'?null:repeated(edit.f,'分录',lineFields,[{},{}]);
      edit.submit('保存草稿',data=>{
        const body={...draft,...data};
        if(correcting) body.correction_kind=kind;
        if(rows) body.lines=rows().map((r,i)=>({...r,line_no:i+1,...(partial?{original_line_no:Number(r.original_line_no)}:{})}));
        return save('vouchers/'+(correcting?'reverse':'draft'),body,title);
      });
    }
    create('normal',out);
    if(book.vouchers.some(v=>v.status==='posted' && v.period<=period))
      for(const kind of ['partial_reversal','reversal','replacement']) create(kind,fold(out,kinds[kind]));
  }
  function replay({replay:r,ledger},search) {
    form(out,'按截止日回放',[['as_of','截止日','date',true],['account_code','科目',Object.values(ledger.accounts).map(a=>[a.code,a.code+' '+a.name]),true],
      ['source_event_key','来源事件','text',true],['voucher_no','凭证号','text',true]],search,
      '科目、来源和凭证号只筛选明细，余额表仍按整个账套和当前期间复算。').submit('回放',data=>load(data));
    trial(r.trial_balance);
    grid('已过账分录',['日期','凭证号','行','科目','借方','贷方','原金额','已冲销','凭证净额','来源','版本','摘要','部门','项目','往来','关联凭证','原行'],
      r.detail_entries.map(l=>[l.voucher_date,l.voucher_no,l.line_no,l.account_name,l.debit,l.credit,l.voucher_original_amount,
        l.voucher_posted_reversed_amount,l.voucher_net_amount,l.source_event_key,l.source_version,l.summary,l.department,l.project,l.counterparty,
        l.reverses_voucher_id||l.replaces_voucher_id,l.original_line_no]));
  }
})();
