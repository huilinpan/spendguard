// SG-66..69. Display service snapshots and trace rows without recomputing their amounts.
(() => {
  const sources={payable_invoice:'应付发票',receivable_invoice:'应收发票',expense_claim:'费用报销',
    payment_settlement:'付款结算',receipt_allocation:'收款核销',refund:'退款',internal_transfer:'内部调拨'};
  const groups={accrual:'确认',settlement:'结算',refund:'退款',transfer:'调拨'};
  const sections={current_asset:'流动资产',non_current_asset:'非流动资产',current_liability:'流动负债',
    non_current_liability:'非流动负债',equity:'权益',revenue:'收入',cost_and_expense:'成本费用'};
  const categories={cash:'货币资金',operating:'经营',investing:'投资',financing:'筹资'};
  const stages={open:'开放',prechecked:'已预检',pending_review:'待独立复核',locked:'已锁定',reopened:'已重开'};
  const domains={receivables:'应收',payables:'应付',bank:'银行',budget:'预算',late_items:'迟到事项'};
  const dates=[['as_of','截止日','date',true]];
  function render(view,ctx,search,ui) {
    const {out,note,fold,grid,stats,form,repeated,save,load,allowed,info,ref,reason,dimsFields,trial}=ui;
    const {ledger,current,active,writable,can,args,map,book,recon,close,report}=ctx;
    const id={ledger_id:ledger.ledger_id};
    function classify(items,parent) {
      grid('报表分类',['科目','行名','所属类别','现金流分类'],items.map(x=>[
        x.account_code,x.line_label,sections[x.statement_section],categories[x.cashflow_category]]),parent);
    }
    if(view==='mappings') {
      const rules=Object.values(map.rules),classes=Object.values(map.classifications);
      const basis={...id,mapping_version:map.mapping_version};
      grid('未映射来源线索',['类别','业务标识','日期','金额','往来单位','原因'],map.unmapped_sources.map(x=>
        [sources[x.source_kind],x.economic_event_id,x.business_date,x.amount,x.counterparty,x.reason]));
      note(out,'线索仅覆盖往来、结算、调拨和费用等来源，费用须另核对日期。收款核销和退款请按原业务标识录入。');
      grid('来源更正待处理',['凭证','来源事件','新版本','凭据','原因'],map.stale_vouchers.map(x=>
        [x.voucher_id,x.source_event_key,x.new_source_version,x.reference,x.note]));
      if(writable && can('prepare_voucher') && rules.length)
        form(out,'来源生成草稿',[['source_kind','来源类别',rules.filter(r=>r.active).map(r=>[r.source_kind,sources[r.source_kind]])],
          ['economic_event_id','原业务标识'],['source_version','原始版本（如 v1）'],['amount','原金额','amount'],
          ['voucher_date','凭证日期','date'],...dimsFields,ref],{voucher_date:current.end_date},
          '按原始凭据录入，服务端核对版本、金额、往来和日期。仅生成待复核草稿，发票试制的付款预览不能过账。')
          .submit('生成待核对草稿',data=>save('mappings/generate',{...basis,...args,...data,
            coa_version:book.coa_version,voucher_version:book.voucher_version},'生成映射草稿'));
      const linked=[...new Set(book.vouchers.filter(v=>v.status!=='rejected').map(v=>v.source_event_key))];
      if(can('prepare_voucher','review_voucher') && linked.length && map.mapping_version)
        form(out,'登记来源更正',[['source_event_key','来源事件',linked.map(k=>[k,k])],['new_source_version','更新版本'],ref,reason],{},
          '影响本账套同来源草稿。已过账记录须另行冲销。').submit('登记更正',data=>save('mappings/source-revision',{...basis,...data},'登记来源更正'));
      grid('映射规则 · v'+map.rule_version,['类别','环节','借方','贷方','摘要模板','状态'],rules.map(r=>[
        sources[r.source_kind],groups[r.stage_group],r.debit_account,r.credit_account,r.summary_template,r.active?'启用':'停用']));
      classify(classes,out);
      if(!allowed('manage')) return;
      const editor=form(fold(out,'编辑整版映射及分类'),'保存整版规则',[ref],{},
        '本次保存替换整套规则和分类，移除行会影响后续报表。已映射未过账草稿须核对规则版本。');
      const all=Object.values(ledger.accounts).map(a=>[a.code,a.code+' '+a.name]);
      const ruleRows=repeated(editor.f,'映射规则',[['source_kind','来源',sources],['stage_group','环节',groups],
        ['debit_account','借方',active],['credit_account','贷方',active],['summary_template','摘要模板（{ref} 为原单号）'],
        ['active','状态',{yes:'启用',no:'停用'}]],rules.map(r=>({...r,active:r.active?'yes':'no'})),7);
      const classRows=repeated(editor.f,'科目分类',[['account_code','科目',all],['statement_section','所属类别',sections],
        ['cashflow_category','现金流类别',categories],['line_label','报表行名']],classes,all.length);
      editor.submit('保存整版',data=>{
        const rules=ruleRows().map(r=>({...r,active:r.active==='yes'})), classifications=classRows();
        return save('mappings/rules',{...basis,...data,rules,classifications},'覆盖整版 · '+rules.length+' 条规则及 '+classifications.length+' 项分类');
      });
      return;
    }
    if(view==='reconcile' || view==='close') {
      if(view==='reconcile') form(out,'按日核对',dates,search,'空白默认核对至期间末日。').submit('核对',data=>load(data));
      stats([['阻断差异',recon.blocking_discrepancy_count],['差异绝对额',recon.blocking_gross_abs_diff],['差异净额',recon.blocking_net_signed_diff]]);
      note(out,'截至 '+recon.as_of+' · '+(recon.trial_balance_balanced?'试算平衡':'试算不平衡')+
        ' · 未过账 '+recon.unposted_draft_count+' 张，其中来源待复核 '+recon.stale_draft_count+' 张');
      const d=recon.domain_summary,b=d.budget_vs_gl_expense;
      grid('总分核对',['模块','业务余额','总账余额','差异'],['receivables','payables','bank'].map(key=>
        [domains[key],d[key].subledger,d[key].gl,d[key].net_diff]));
      grid('逐笔差异 · 不抵消',['模块','阻断','原始依据','凭证','行','科目','业务金额','总账金额','有符号差额','责任岗位','说明'],
        recon.discrepancies.map(x=>[domains[x.domain],x.blocking?'是':'否',x.source_ref,x.voucher_no||x.voucher_id,x.line_no,
          x.account_code,x.subledger_amount.amount,x.gl_amount.amount,x.signed_diff,x.owner_role,x.basis]));
      grid('预算对照',['预算占用','预占与承诺','实际','本期总账费用'],[[b.budget_utilized,b.budget_reserved_and_committed,b.budget_actual,b.gl_expense_period]]);
      note(out,b.basis_note);
      if(view==='reconcile') return;
      const basis={...args,lock_book_version:close.lock_book_version};
      const history=[...close.prechecks,...close.reviews,...close.locks,...close.reopens].sort((a,b)=>b.version-a.version);
      const names={precheck:'预检',submit_close_review:'送审',lock:'锁期',reopen:'重开'};
      grid('期间状态 · '+stages[close.stage]+' · 锁期 v'+close.current_lock_version,
        ['记录','动作','截止日','锁期版本','阻断计数','操作人','凭据','原因'],history.map(e=>
          [e.version,names[e.action],e.as_of,e.lock_version,e.blocking_count,e.actor,e.reference,e.reason]));
      function action(key,title) {
        form(out,title,[ref,['reason','原因','text',key!=='reopen']],{},'仅操作本合成会计期间，不改业务流水日期。')
          .submit(title,data=>save('period-close/'+key,{...basis,...data},title+' '+args.period));
      }
      if(close.period_status==='open') {
        const ready=recon.trial_balance_balanced && !recon.blocking_discrepancy_count && !recon.unposted_draft_count && !recon.stale_draft_count;
        const pre=close.prechecks.at(-1), independent=(close.stage==='pending_review'?close.reviews:close.reopens).at(-1);
        if(can('prepare_voucher','close_period')) {
          action('precheck','登记全期预检');
          if(ready && pre?.as_of===current.end_date && pre.balanced && !pre.blocking_count) action('submit','提交关期复核');
        }
        if(ready && can('close_period') && ['pending_review','reopened'].includes(close.stage) && independent?.actor!==info.actor)
          action('lock','独立锁期');
        if(!ready) note(out,'存在阻断、未过账或不平衡事项，须处理后再送审。');
      } else if(can('close_period') && close.locks.at(-1)?.actor!==info.actor) action('reopen','授权重开');
      for(const e of [...close.locks].reverse()) {
        const root=fold(out,'锁期快照 v'+e.lock_version+' · '+e.reference);
        note(root,'摘要 '+e.snapshot_digest);
        if(e.snapshot_payload.trial_balance) trial(e.snapshot_payload.trial_balance,root);
        note(root,'凭证标识 '+(e.posted_voucher_ids.join('、')||'无'));
      }
      return;
    }
    if(view!=='statements') return;
    const st=report.statements, s=st.scope, bs=st.balance_sheet, inc=st.income_statement, cf=st.cashflow_statement;
    form(out,'报表版本',[...dates,['version','归档版本',report.archived_versions.map(x=>[
      String(x.statement_version),'v'+x.statement_version+' · '+x.as_of+' · '+x.reference]),true]],search,
      '查看实时样表可指定截止日。读取已归档版本时请留空截止日。').submit('查看样表',data=>{
        if(data.version && data.as_of) throw Error('归档版本自带截止日，请清空日期。');
        return load(data);
      });
    note(out,st.disclaimer);
    note(out,(report.saved?'已归档 v'+report.statement_version:'实时计算')+' · '+s.ledger_name+' · '+s.period+' 至 '+s.as_of+
      ' · '+stages[s.period_stage]+' · 锁期 v'+s.period_lock_version+' · 账套 v'+s.coa_version+' · 映射 v'+s.mapping_rule_version);
    const missing=part=>note(out,'不可计算 · '+part.missing_basis.join('。'));
    function reportLines(title,rows) {
      grid(title,['类别','科目','项目','金额','依据数'],rows.map(x=>[sections[x.section],x.account_code,x.label,x.amount,x.traces.length]));
      for(const row of rows) {
        if(!row.traces.length) continue;
        grid('来源分录',['类型','单号或批次','日期','行','来源事件','来源版本','借方','贷方','摘要'],row.traces.map(t=>
          [t.kind==='confirmed_opening'?'期初':'凭证',t.voucher_no||t.batch_id,t.voucher_date,t.line_no,t.source_event_key||t.opening_id,
           t.source_version,t.debit??(t.side==='debit'?t.amount:''),t.credit??(t.side==='credit'?t.amount:''),t.summary]),
          fold(out,'追溯 · '+row.label+' · '+row.amount));
      }
    }
    if(bs.computable) {
      stats([['资产合计',bs.total_assets],['负债合计',bs.total_liabilities],['权益合计',bs.total_equity],['平衡差额',bs.equation_diff]]);
      reportLines('资产负债样表',[...bs.assets,...bs.liabilities,...bs.equity]);
    } else {grid('资产负债样表',[],[]);missing(bs);}
    if(inc.computable) {
      const eq=inc.equity_movement;
      stats([['收入',inc.revenue_total],['成本费用',inc.cost_and_expense_total],['本期损益',inc.net_profit]]);
      reportLines('损益样表',inc.lines);
      grid('权益变动',['期初权益','资本及权益变动','本期损益','期末权益'],[[eq.opening_equity,eq.period_capital_and_equity_change,eq.period_net_profit,eq.ending_equity]]);
    } else {grid('损益样表',[],[]);missing(inc);}
    if(cf.computable) {
      grid('现金流样表',['期初现金','经营','投资','筹资','净变动','期末现金','核对差额'],
        [[cf.opening_cash,cf.operating_net,cf.investing_net,cf.financing_net,cf.net_cash_change,cf.ending_cash,cf.reconcile_diff]]);
      grid('现金流依据',['类别','凭证号','日期','来源','版本','行','金额','摘要'],cf.lines.map(l=>
        [categories[l.category],l.voucher_no,l.voucher_date,l.source_event_key,l.source_version,l.line_no,l.signed_cash_amount,l.summary]));
    } else {grid('现金流样表',[],[]);missing(cf);}
    classify(Object.values(st.account_classifications),fold(out,'编制依据与分类'));
    note(out,'样表摘要 '+st.statement_digest);
    if(!report.saved && can('review_voucher','close_period') && bs.computable && cf.computable && inc.computable &&
        bs.equation_balanced && cf.reconciled)
      form(out,'归档当前样表',[ref],{},'按本页摘要复核后归档。如依据已变化，请刷新后重新核对。')
        .submit('归档样表',data=>save('statements/archive',{...args,...data,as_of:s.as_of,
          lock_book_version:close.lock_book_version,expected_digest:st.statement_digest},'归档当前样表'));
  }
  window.GLReports={render};
})();
