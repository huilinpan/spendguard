// SG-70..73. All balances and scenario results come from the service as decimal strings.
(() => {
  if (document.body.dataset.preview) return;
  const el=id=>document.getElementById(id);
  const panel=el('hiPanel'),tabs=el('hiTabs'),filters=el('hiFilters'),status=el('hiStatus'),out=el('hiResults');
  const views={budget:'滚动预算',fx:'外币敞口',weekly:'周预测与回测',plans:'多账户调度',
    tools:'工具授权',qa:'问答与底稿',evaluation:'离线评测',policy:'接管与策略'};
  const api=(path,body)=>workspaceAPI('/api/'+path,body);
  const paths={budget:'budgets/rolling',fx:'fx/exposures',weekly:'cashflow/weekly-forecasts',plans:'treasury/plans/confirmations',
    tools:'assistant/tools',qa:'assistant/qa-workpapers',evaluation:'assistant/tools?purpose=offline_eval',policy:'policy/candidates'};
  let who,view,day,busy=false,epoch=0;
  const allowed=p=>who.permissions.includes(p);
  const enabled=()=>who && !busy && !accountSwitchPending;
  const controls=window.createDeskForms(out,enabled,message);
  const {node,note,button,fold,grid,stats,form,repeated}=controls;
  const ref=['reference','凭据号'],reason=['reason','变更依据'],yes=v=>v?'是':'否';
  const pairs=obj=>Object.entries(obj).map(([k,v])=>k+' '+v).join(' · ');
  const now=()=>new Date().toLocaleDateString('sv-SE');
  function message(text='',error=false) {
    status.textContent=text;
    status.dataset.error=String(error);
  }
  function pending(flag) {
    busy=flag;
    for(const part of [tabs,out,filters]) part.inert=flag;
    panel.setAttribute('aria-busy',String(flag));
  }
  function clear() {
    ++epoch;
    who=view=day=null;
    panel.hidden=true;
    panel.open=false;
    for(const part of [tabs,out,filters]) part.replaceChildren();
    pending(false);message();
  }
  function sync(account,visible) {
    if(!visible || !account?.actor || !account.company || !account.scope_context ||
       account.scope_restricted || !account.permissions.includes('read')) return clear();
    if(who?.scope_context===account.scope_context) return;
    clear();who=account;day=now();panel.hidden=false;
    for(const [key,label] of Object.entries(views)) {
      const b=button(label,()=>open(key));
      b.dataset.view=key;tabs.append(b);
    }
  }
  // Before displaying any response recheck the active session, even for a successful POST.
  async function run(task,render,writing=false) {
    if(!enabled()) return;
    const seq=++epoch,scope=who.scope_context;
    const live=()=>epoch===seq && who?.scope_context===scope && !accountSwitchPending;
    pending(true);
    message(writing?'正在登记，请勿重复提交…':'正在核对数据…');
    try {
      const data=await task();
      if(!live()) return;
      const fresh=await workspaceAPI('/api/workspace');
      if(!live()) return;
      if(fresh.scope_context!==scope || fresh.scope_restricted) {
        clear();await refreshWorkspace();return;
      }
      message('已读取 · '+views[view]);
      return render(data);
    } catch(error) {
      if(!live()) return;
      if([401,403,409].includes(error.status) || writing) out.replaceChildren();
      message((error.message||'请求未完成')+(writing?'。请刷新核实登记记录。':''),true);
    } finally {if(epoch===seq) pending(false);}
  }
  function save(path,body,label,after) {
    if(!confirm(label+' · '+(body.reference||body.case_ref||body.candidate_policy_version||'合成演练')+'\n仅登记在本企业合成环境，不发起资金划转。')) return;
    return run(()=>api(path,body),reply=>{
      pending(false);
      return load((reply.duplicate?'已处理过':'已登记')+' · '+label,after && (()=>after(reply)));
    },true);
  }
  function open(key) {
    if(!enabled() || !Object.hasOwn(views,key)) return;
    view=key;
    for(const b of tabs.children) b.setAttribute('aria-pressed',String(b.dataset.view===key));
    if(el('deskCrumb')?.parentElement===panel) el('deskTrail').textContent='资金与助手 / '+views[key];
    return load();
  }
  function load(success,after) {
    if(!enabled() || !view) return;
    out.replaceChildren();filters.replaceChildren();
    const dated=view==='budget'||view==='fx';
    if(dated) {
      const label=node('label','截止日'),date=node('input');
      date.type='date';date.name='as_of';date.value=day;
      date.onchange=()=>{if(date.value && enabled()){day=date.value;load();}};
      label.append(date);filters.append(label);
    }
    filters.append(button('刷新记录',()=>load()));
    return run(()=>Promise.all([api(paths[view]+(dated?'?as_of='+day:'')),
      view==='fx'?api('fx/rates?as_of='+day):view==='policy'?api('collab-review'):null]),([result,extra])=>{
      if(view==='budget') budget(result);
      else if(view==='fx') exposure(result,extra);
      else if(view==='weekly') forecast(result);
      else if(view==='plans') plans(result);
      else window.renderEvidence(view,result,extra,{...controls,api,save,run,allowed,who,out,ref,reason,yes,now,pairs,message});
      if(success) message(success);
      if(after) after();
    });
  }
  panel.addEventListener('toggle',()=>{if(panel.open && !view) open('budget');});
  document.addEventListener('sg:account-switch',e=>{if(e.detail.phase==='pending') clear();});
  window.PlanningUI={sync,clear,open};

  function budget(data) {
    const levels={company:'企业',department:'部门',project:'项目'};
    const types={transfer:'同级调剂',annual_target:'年度目标',monthly_rolling:'月度滚动'};
    const states={pending:'待审批',approved:'已生效',rejected:'已驳回'};
    const items=Object.values(data.tiers).flat(), options=items.map(b=>[b.budget_id,b.budget_id+' · '+(b.project||b.department||'企业')]);
    const bind={revision_version:data.revision_version,expected_budget_version:data.budget_version};
    const pending=data.pending_changes;
    stats([['企业在用 · 元',data.tiers.company.length?data.tier_totals.company.active:'未分配'],
      ['部门在用 · 元',data.tiers.department.length?data.tier_totals.department.active:'未分配'],['待审批',pending.length]]);
    note(out,'预算 v'+data.budget_version+' · 修订 v'+data.revision_version+'。各层独立，禁止相加。占用包括预占、承诺、实际及未返还退款。');
    for(const [k,label] of Object.entries(levels)) if(data.tiers[k].length)
      grid(label+'预算 · 元',['编号','部门 / 项目','期间','原预算','在用','占用','其中实际','可用','待调出','待下调','待增加'],
        data.tiers[k].map(b=>[b.budget_id,b.project||b.department,b.period,b.original_budget,b.active_budget,b.executed_amount,
          b.actual_amount,b.available_amount,b.pending_transfer_out,b.pending_reduction,b.pending_change_in]));
    if(!items.length) note(out,'该日期无有效预算。可在预算管理中先分配额度。');
    const describe=p=>p.kind==='transfer'?p.from_budget_id+' → '+p.to_budget_id+' · '+p.amount:p.target_budget_id+' → '+p.new_limit;
    grid('提案历史',['编号','类别','生效日','变更 · 元','依据版本','状态','凭据','原因','审批意见'],
      data.revision_history.map(p=>[p.proposal_id,types[p.kind],p.effective_on,describe(p),'v'+p.expected_budget_version,
        states[p.status],p.reference,p.reason,p.decision_note]));
    if(allowed('approve')) for(const p of pending) {
      const stale=p.expected_budget_version!==data.budget_version;
      const actions=stale?{reject:'驳回重提'}:{approve:'批准变更',reject:'驳回重提'};
      form(out,'审批提案 '+p.proposal_id,[['action','决定',actions],ref,reason],{},
        describe(p)+(stale?' · 原预算版本已失效。':' · 核对凭据和可用额度后操作。'))
        .submit('记录审批',v=>save('budgets/revisions/decide',{...bind,...v,proposal_id:p.proposal_id},actions[v.action]+' '+p.proposal_id));
    }
    if(!allowed('submit') || !items.length) return;
    const base=['proposal_id','提案编号'], effective=['effective_on','生效日','date'];
    const submit=v=>save('budgets/revisions',{...bind,...v},'提交预算提案 '+v.proposal_id);
    const units=options.filter(([id])=>items.some(b=>b.budget_id===id && b.scope_kind!=='company'));
    if(units.length>1) form(out,'同级调剂',[base,['from_budget_id','转出',units],['to_budget_id','转入',units],
      ['amount','调剂金额（元）','amount'],effective,ref,reason],{effective_on:day},'仅同期间、同层级预算可调剂。审批前额度不变。')
      .submit('提交调剂',v=>submit({...v,kind:'transfer'}));
    form(out,'修订额度',[base,['kind','类别',{annual_target:'年度目标',monthly_rolling:'月度滚动'}],
      ['target_budget_id','预算行',options],['new_limit','新额度（元）','amount'],effective,ref,reason],{effective_on:day})
      .submit('提交修订',submit);
  }

  function exposure(data,rates) {
    const rows=data.exposures, directions={receivable:'应收',payable:'应付',cash_holding:'持有'};
    stats([['逐笔估值合计 · 元',data.sum_of_rounded_valuation_cny??'缺汇率'],['估值变动 · 元',data.total_unrealized_valuation_change_cny],
      ['已实现差额 · 元',data.total_realized_fx_diff_cny],['账面尾差 · 元',data.total_book_rounding_adjustment_cny]]);
    note(out,'按登记原币正负号逐笔折算。应付方向单列，合计不代表净资产。仅做合成估值，不结售汇、不过账。');
    if(data.missing_rate_currencies.length) note(out,'缺汇率 · '+data.missing_rate_currencies.join('、'));
    grid('外币明细',['编号','来源','方向','对方','币种','确认日','原币','未结','确认汇率','原值','账面余额','估值汇率','期末估值','未实现变动','逐笔舍入差'],
      rows.map(r=>[r.exposure_id,r.source_ref,directions[r.direction],r.counterparty,r.currency,r.recognized_on,r.original_foreign,r.remaining_foreign,
        r.recognized_rate,r.original_cny_book_value,r.remaining_cny_book_value,r.valuation_rate,r.valuation_cny,r.unrealized_valuation_change_cny,r.line_rounding_diff_cny]));
    grid('结算记录',['编号','结算日','原币','汇率','快照','本位币','冲减账面','尾差','已实现差额','凭据'],
      rows.flatMap(r=>r.settlements.map(s=>[r.exposure_id,s.settled_on,s.settled_foreign,s.settled_rate,s.settled_rate_id,
        s.settled_cny,s.allocated_book_cny,s.book_rounding_adjustment_cny,s.realized_fx_diff_cny,s.reference])));
    const history=rates.history.filter(r=>r.rate_date<=day);
    const rateInfo=fold(out,'汇率依据与版本 · '+history.length+' 条');
    grid('估值来源',['敞口','确认来源','确认版本','确认快照','估值日','估值来源','版本','估值快照','同日版本数'],
      rows.map(r=>[r.exposure_id,r.recognized_rate_source,r.recognized_rate_version,r.recognized_rate_id,
        r.valuation_rate_date,r.valuation_rate_source,r.valuation_rate_version,r.valuation_rate_id,r.same_day_rate_versions]),rateInfo);
    grid('可用快照',['币种','日期','汇率','来源','版本','快照'],history.map(r=>[r.base_currency,r.rate_date,r.rate,r.source,r.source_version,r.rate_id]),rateInfo);
    if(!allowed('register')) return;
    const pin=['pin_rate_id','固定汇率快照',history.map(r=>[r.rate_id,[r.base_currency,r.rate_date,r.rate,r.source_version].join(' · ')]),true];
    const currency=Object.entries(data.currency_minor_units).filter(([c])=>c!=='CNY').map(([c,n])=>[c,c+' · '+n+' 位小数']);
    const hint='不指定版本时按业务日取最新汇率。新增快照请使用资金菜单下的账户、汇率与调拨。';
    form(out,'确认外币敞口',[['exposure_id','敞口编号'],['source_ref','原单号'],['counterparty','交易对方'],['direction','方向',directions],
      ['currency','原币',currency],['foreign_amount','原币金额'],['recognized_on','确认日','date'],pin,ref],{recognized_on:day},hint)
      .submit('登记原值',v=>save('fx/exposures',{...v,version:data.version},'登记 '+v.foreign_amount+' '+v.currency));
    const open=rows.filter(r=>!/^0([.]0+)?$/.test(r.remaining_foreign));
    if(open.length) form(out,'登记外币结算',[['exposure_id','未结项目',open.map(r=>[r.exposure_id,r.exposure_id+' · '+r.remaining_foreign+' '+r.currency])],
      ['settled_foreign_amount','结算原币金额'],['settled_on','结算日','date'],pin,ref],{settled_on:day},'金额与原值同号。')
      .submit('登记结算',v=>save('fx/exposures/settle',{...v,version:data.version},'登记结算 '+v.exposure_id));
  }

  function forecast(data) {
    const basis={legacy_unknown:'获知时点不明',captured:'同日冻结',simulation:'异日模拟',restated:'事后重述'};
    const modes={confirmed:'确认',expected:'预期',stress:'压力'};
    note(out,'同一截止日沿用首版可知信息。补录仅进入显式重述，重述和未知时点版本不评分。');
    if(allowed('register')) form(out,'冻结 13 周预测',[['forecast_as_of','预测基准日','date'],
      ['mode','信息范围',{as_known:'按首版获知边界',restated:'按最新资料重述'}],ref],{forecast_as_of:now(),mode:'as_known'})
      .submit('冻结快照',v=>save('cashflow/weekly-forecasts',{...v,version:data.version,horizon_weeks:13},'保存预测 '+v.forecast_as_of));
    const list=[...data.forecasts].reverse();
    if(!list.length) return note(out,'暂无已冻结的预测。出纳可先保存首版。');
    const versions=list.map(x=>[String(x.version),'v'+x.version+' · '+x.forecast_as_of+' · '+basis[x.knowledge_basis]]);
    const picker=form(out,'回放预测与回测',[['forecast_version','快照',versions],['scenario','回测情景',modes],
      ['source','实际余额来源',{none:'仅比较情景',manual:'手工合成样本',bank:'按合成流水推算'}],
      ['through','流水截止日','date',true]],{forecast_version:versions[0][0],scenario:'expected',source:'none',through:now()},
      '手工样本只填写已有实际值的周次。仅对有后验数据的完整周评分。');
    const lines=repeated(picker.f,'周末余额',[['week','周次','index'],['ending','余额（元，可为负）']],[],13);
    const report=node('div'),preview=node('div');
    out.append(report,preview);
    function render(x) {
      preview.replaceChildren();
      const {confirmed,expected,stress}=x.scenarios;
      stats([['期初余额 · 元',x.opening_balance_cny],['期末预期 · 元',expected.ending_balance],
        ['期末压力 · 元',stress.ending_balance],['首次预期缺口',expected.first_gap_week?'第 '+expected.first_gap_week+' 周':'未出现']],preview);
      note(preview,basis[x.knowledge_basis]+' · 依据 v'+(x.knowledge_version??'未知')+' · '+(x.captured_at||'时间未知')+' · '+x.reference);
      note(preview,'暂缓 '+x.frozen_held_requests_cny+' 元 · 争议应收 '+x.frozen_disputed_ar_cny+' 元 · '+pairs(x.frozen_source_versions));
      grid('情景对照 · 元',['周','起止日','确认期末','预期流入','预期流出','预期期末','压力期末','预期缺口','预期依据'],
        expected.weeks.map((w,i)=>[w.week_index,w.week_start+' 至 '+w.week_end,confirmed.weeks[i].ending_balance,
          w.inflow,w.outflow,w.ending_balance,stress.weeks[i].ending_balance,w.gap_amount,w.item_refs.join('、')]),preview);
      for(const s of Object.values(x.scenarios)) note(preview,modes[s.scenario]+' · '+s.assumptions.join(' '));
    }
    const selector=picker.group.querySelector('[name=forecast_version]');
    picker.f.addEventListener('input',()=>report.replaceChildren());
    selector.onchange=()=>render(list.find(x=>String(x.version)===selector.value));
    render(list[0]);
    picker.submit('计算偏差或情景差额',v=>{
      const request={forecast_version:Number(v.forecast_version),scenario:v.scenario};
      const samples=lines();
      if(samples.length && v.source!=='manual') throw Error('请选手工合成样本或移除周末余额。');
      if(v.source==='manual') {
        if(!samples.length || new Set(samples.map(x=>x.week)).size!==samples.length) throw Error('请填写不重复的周次与金额。');
        request.actual_weekly_endings=Object.fromEntries(samples.map(x=>[x.week,x.ending]));
      }
      if(v.source==='bank') {
        if(!v.through) throw Error('请指定实际流水截止日。');
        request.derive_from_bank_as_of=v.through;
      }
      report.replaceChildren();
      return run(()=>api('cashflow/weekly-forecasts/backtest',request),r=>{
        note(report,r.note);
        if(r.has_posterior_samples) {
          stats([['样本周数',r.evaluated_weeks],['平均绝对误差 · 元',r.mean_abs_balance_error],
            ['缺口漏报',r.gap_missed_count],['缺口误报',r.gap_false_alarm_count]],report);
          grid('周偏差',['周','预测','实际','绝对误差','漏报','误报'],r.weekly_backtest.map(w=>[w.week_index,w.predicted_ending,
            w.actual_ending,w.abs_balance_error,yes(w.gap_missed),yes(w.gap_false_alarm)]),report);
        } else grid('无评分 · 情景差额',['周','预期减确认','预期减压力'],
          r.scenario_spreads.map(w=>[w.week_index,w.expected_minus_confirmed,w.expected_minus_stress]),report);
      });
    });
  }

  function plans(data) {
    const sample={as_of:'2026-06-01',horizon_end:'2026-06-03',account_opening_balances:{A:'200.00',B:'100.00'},
      min_account_buffer:'0.00',transfer_fee_per_tx:'100.00',obligations:[
        {obligation_id:'W1',label:'合成工资',account_label:'A',category:'payroll',amount:'150.00',original_due_on:'2026-06-01',negotiable:false},
        {obligation_id:'S1',label:'合成货款',account_label:'A',category:'supplier',amount:'100.00',original_due_on:'2026-06-01',
          negotiable:true,latest_allowed_on:'2026-06-03',daily_late_fee_rate:'0.05',forfeited_discount:'0.00'}],
      inflows:[{inflow_id:'I1',label:'合成回款',account_label:'A',amount:'100.00',expected_on:'2026-06-02',certainty:'confirmed'}]};
    note(out,'可改动下方合成场景。日期组合在限制内穷举，调拨仍按既定规则模拟。仅可确认原候选中的可行项，不转账。');
    grid('已确认记录',['版本','依据','方案','费用','说明'],data.confirmations.map((c,i)=>[i+1,c.reference,c.confirmed_plan_summary.name,c.confirmed_plan_summary.total_cost,c.note]));
    const editor=form(out,'比较调度方案',[['max_states','最大日期组合数（1 至 20000）'],['verify','同时核验旧确认',
      data.confirmations.map((c,i)=>[String(i+1),'v'+(i+1)+' · '+c.reference]),true]],{max_states:'4096'});
    const label=node('label','合成场景 JSON · 人民币金额与费率均用字符串'),text=node('textarea'),result=node('div');
    text.name='scenario';text.required=true;text.spellcheck=false;text.value=JSON.stringify(sample,null,2);
    label.append(text);editor.f.append(label);out.append(result);
    editor.f.addEventListener('input',()=>{result.replaceChildren();message('已修改，须重新比较和核验。');});
    editor.submit('比较并核验',v=>{
      const raw=text.value;
      const scenario=JSON.parse(raw,(_,value)=>{
        if(typeof value==='number') throw Error('场景金额和费率请用十进制字符串。');
        return value;
      });
      if(!/^[1-9][0-9]{0,4}$/.test(v.max_states)) throw Error('组合上限须为正整数。');
      const max_states=Number(v.max_states);
      result.replaceChildren();
      return run(()=>Promise.all([api('treasury/plans/benchmark',{scenario,max_states}),
        v.verify?api('treasury/plans/verify-confirmation',{scenario,confirmation_version:Number(v.verify)}):null]),([r,valid])=>{
        if(text.value!==raw) return;
        if(valid) note(result,valid.valid?'旧确认仍有效':valid.invalidated_reason);
        const full=r.within_exhaustive_bounds;
        stats([['贪心最低费用',r.greedy_best_cost??'无可行项'],['有界参考费用',full?(r.exhaustive_best_cost??'无可行项'):'未穷举'],
          ['费用差 · 元',r.cost_gap],['漏选可行解',full?r.feasible_missed_by_greedy:null]],result);
        note(result,r.note||('组合 '+r.state_space_size+' · 可行 '+r.feasible_states_found+' · 锁定项移动 '+r.locked_items_moved+
          ' · 参考逐日无负越界 '+yes(r.daily_replay_no_negative_breach)));
        note(result,'贪心耗时 '+r.greedy_runtime_ms+' ms · 穷举耗时 '+(full?r.exhaustive_runtime_ms+' ms':'未运行'));
        if(!full) return;
        const c=r.greedy_comparison, options=[c.baseline,...c.candidates];
        grid('候选与参考',['方案','可行','最低单户余额','费用','最大缺口','期末余额'],
          [...options,r.exhaustive_best_plan].filter(Boolean).map(p=>[p.name,yes(p.feasible),p.min_account_balance.amount,
            p.total_cost.amount,p.total_gap.amount,p.ending_balance.amount]),result);
        for(const p of [...options,r.exhaustive_best_plan].filter(Boolean)) {
          const box=fold(result,p.name+' · 分户回放');
          grid('每日余额',['日期','分户','合计','缺口'],p.daily_series.map(d=>[d.day,pairs(d.account_balances),d.total_balance.amount,d.daily_gap.amount]),box);
          for(const t of [...p.assumptions,...p.conflicts,...p.transfer_suggestions.map(x=>x.reason),
            ...p.schedule_moves.map(x=>x.label+' → '+x.to_date+' · '+x.cost.amount+' 元 · '+x.reason)]) note(box,t);
        }
        const choices=options.filter(p=>p.feasible).map(p=>[p.plan_id,p.name]);
        if(allowed('approve') && choices.length) form(result,'记录调度确认',[['plan_id','可行方案',choices],ref,['note','复核说明']])
          .submit('仅留痕',x=>{
            if(raw!==text.value) throw Error('参数已变，请重新比较。');
            return save('treasury/plans/confirm',{...x,scenario,version:data.version,reviewer:who.actor},'确认方案 '+x.plan_id);
          });
      });
    });
  }
})();
