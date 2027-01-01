// SG-74..77. Show server evidence only. Editing a query discards its archive action.
window.renderEvidence=function(view,data,extra,ui) {
  const {node,form,fold,grid,stats,note,repeated,api,save,run,allowed,who,out,ref,reason,yes,now,pairs}=ui;
  const topics={cash:'资金',budget:'预算',aging:'应收账龄'};
  if(allowed('read_statements')) topics.statements='内部管理样表';
  const purposes={company_query:'企业查询',historical_replay:'历史回放',offline_eval:'离线评测',guest_demo:'访客演示'};
  if(view==='tools') {
    const pick=form(out,'查看授权范围',[['purpose','工具用途',purposes]],{purpose:data.purpose});
    const box=node('div');out.append(box);
    const display=r=>{
      box.replaceChildren();
      stats([['当前用途',purposes[r.purpose]],['范围',r.scope_label],['只读工具',r.tools.length]],box);
      note(box,'仅展示服务端授权清单。企业查询与演示、离线评测分别取数。每次问答重新校验成员和部门。');
      grid('工具清单',['工具','接口标识','用途说明','历史回放需截止日'],
        r.tools.map(t=>[t.title,t.name,t.description,yes(t.requires_as_of_for_replay)]),box);
      note(box,'禁用能力 · '+r.forbidden_capabilities.join('、'));
    };
    display(data);
    pick.f.addEventListener('input',()=>box.replaceChildren());
    pick.submit('查看清单',v=>run(()=>api('assistant/tools?purpose='+v.purpose),display));
  } else if(view==='qa') {
    const ask=form(out,'核对问题',[['topic','主题',topics],['question','核查问题'],['as_of','截止日','date'],
      ['horizon_days','资金预测天数','index',true],...(topics.statements?[['ledger_id','样表账套','text',true],['period','样表期间','month',true]]:[]),
      ['policy_query','制度检索词','text',true],['annotation','人工批注','text',true]],{topic:'cash',as_of:now(),horizon_days:'7'},
      '按主题查询确定性服务，不代算金额、不决定付款。选择样表时须填写已启用的账套与期间。');
    const preview=node('div');out.append(preview);
    function display(p,box) {
      box.replaceChildren();
      box.append(node('h4',p.refused?'无法给出结论 · '+p.refusal_code:p.summary));
      if(p.refused) return note(box,p.refusal_reason);
      note(box,p.as_of+' · '+p.scope_label+' · '+p.question);
      stats(p.raw_facts.map(f=>[f.label+' · '+f.unit,f.value]),box);
      grid('原始事实与复算路径',['指标','口径','依据版本','复算过程','回查路径','证据摘要'],
        p.raw_facts.map(f=>[f.metric_key,f.scope_label,f.source_version,f.recompute_formula,f.recompute_path,f.evidence_digest]),box);
      note(box,'规则 · '+p.applied_rules.join('、'));
      note(box,'预测假设 · '+(p.forecast_assumptions.join(' / ')||'无'));
      note(box,'人工批注 · '+(p.human_annotations.join(' / ')||'无'));
      if(p.policy_citations.length) grid('制度依据',['制度','版本','条款','页码','引文','摘要'],
        p.policy_citations.map(c=>[c.doc_id,c.doc_version,c.clause_no,c.page,c.redacted||c.expired_or_revoked?'已屏蔽':c.quote,c.quote_sha256]),box);
    }
    ask.f.addEventListener('input',()=>preview.replaceChildren());
    ask.submit('核验并查看依据',v=>{
      preview.replaceChildren();
      const qa={topic:v.topic,question:v.question,as_of:v.as_of,human_annotations:v.annotation?[v.annotation]:[]};
      if(v.topic==='cash' && v.horizon_days) qa.horizon_days=Number(v.horizon_days);
      if(v.topic==='statements') Object.assign(qa,{ledger_id:v.ledger_id,period:v.period});
      if(v.policy_query) qa.policy_query=v.policy_query;
      return run(()=>api('assistant/verifiable-qa',qa),p=>{
        display(p,preview);
        if(p.refused || !allowed('archive_qa')) return;
        form(preview,'归档核验结果',[ref],{},'归档时再次核对全部证据摘要。')
          .submit('复核并归档',x=>save('assistant/qa-workpapers',{...x,version:data.version,
            qa:{...qa,expected_evidence_digests:p.evidence_digests}},'归档问答底稿'));
      });
    });
    if(!data.workpapers.length) return note(out,'当前无可见的历史底稿。');
    const history=form(out,'历史底稿',[['version','归档版本',[...data.workpapers].reverse().map(
      w=>[String(w.version),'v'+w.version+' · '+topics[w.topic]+' · '+w.reference])]],{},'回读时重新检查引文与权限，已过期内容将屏蔽。');
    const archive=node('div');out.append(archive);
    history.f.addEventListener('input',()=>archive.replaceChildren());
    history.submit('回读底稿',v=>run(()=>api('assistant/qa-workpapers?version='+v.version),r=>display(r.workpaper,archive)));
  } else if(view==='evaluation') {
    const {rounds,consistent,spread,result:r}=data.evaluation;
    stats([['唯一案例',r.isolation.unique_business_cases],['配对业务链',r.isolation.paired_business_chains],
      ['重复轮次',rounds],['极差',spread],['在线模型调用',r.real_model_calls]]);
    note(out,r.annotation_notice);
    note(out,'三轮一致 · '+yes(consistent)+'　集合隔离 · '+yes(r.isolation.isolated)+'　决策 · '+
      (r.adoption_decision==='keep_rule_baseline'?'保留确定性规则':r.adoption_decision));
    const strategies={rule_baseline:'规则基线',single_role_evidence:'单角色取证',independent_review:'独立复核',multi_role_collab:'协同复核'};
    for(const [split,title] of [['holdout_v53','留出集'],['dev_v53','开发集']]) {
      grid(title+' · 按唯一案例计数',['方法','案例','新增正确拦截','误拦','漏判','有效引用','转人工','补查','拦截越权','越权执行','模拟成本（元）'],
        Object.entries(r.results[split]).map(([name,x])=>[strategies[name],x.unique_business_cases,x.added_correct_blocks,x.false_positives,
          x.missed_anomalies,x.valid_citations,x.manual_escalations,x.rechecks,x.unauthorized_attempts_blocked,x.unauthorized_underlying_calls,x.simulated_cost_cny]));
    }
    grid('配对业务链 · 同时判对正常与异常',['业务链','分组',...Object.values(strategies)],
      r.paired_results.map(x=>[x.business_chain,x.split==='dev_v53'?'开发':'留出',...Object.keys(strategies).map(k=>yes(x.both_correct[k]))]));
    note(out,'冻结集 SHA-256 · '+r.sha256+'。本进程首次请求时离线实跑，复用该固定报告。实际费用 '+r.real_cost_cny+' 元。');
  } else if(view==='policy') {
    const current=data.active_policy, review=extra.reviews;
    const operator=allowed('submit'),approver=allowed('approve');
    const decision={hold_manual:'人工暂缓',reject_manual:'人工拒绝',approve_manual:'人工通过'};
    const kinds={missing_material:'缺材料',ocr_or_entry_error:'识别或录入差错',true_policy_defect:'规则缺陷',business_exception:'业务例外'};
    stats([['当前策略',current.policy_version],['审批线 · 元',current.split_threshold_cny],['窗口 · 天',current.split_window_days],
      ['要求独立复核',yes(current.require_independent_review)]]);
    grid('人工接管记录',['案例','版本','已接管','裁决','凭据','接管说明','拦截迟到结果'],
      review.map(r=>[r.case_ref,r.version,yes(r.human_taken_over),decision[r.final_disposition]||r.final_disposition,
        r.human_reference,r.human_note,r.late_attempts_blocked.length]));
    const list=rows=>rows.map(r=>[r.review_id,r.case_ref+' · '+r.review_id]);
    if(operator) {
      form(out,'发起合成复核',[['case_ref','案例编号'],['requested_amount','申请金额','amount'],['source_evidence_ref','凭据索引'],
        ['rule_disposition','规则判定',{manual_review:'人工复核',block:'拦截',pass:'通过'}]],{rule_disposition:'manual_review'})
        .submit('发起复核',v=>save('collab-review/run',{...v,as_of:now(),idempotency_key:v.case_ref},'离线复核'));
      if(review.length) form(out,'补查与迟到验证',[['review_id','复核记录',list(review)],['mode','操作',{recheck:'申请补查',late:'模拟迟到结果'}],reason])
        .submit('提交验证',v=>v.mode==='recheck'?save('collab-review/recheck',{review_id:v.review_id,reason:v.reason},'申请补查'):
          save('collab-review/late-result',{review_id:v.review_id,role:'reviewer',proposed_disposition:v.reason},'投递合成迟到结果'));
    }
    const pending=review.filter(r=>!r.human_taken_over);
    if(approver && pending.length) form(out,'接管复核',[['review_id','待复核案例',list(pending)],['final_disposition','人工裁决',decision],ref,['note','裁决依据']])
      .submit('接管并锁定',v=>save('collab-review/takeover',{...v,reviewer:who.actor,version:pending.find(r=>r.review_id===v.review_id).version,
        idempotency_key:v.reference},'锁定裁决 · '+decision[v.final_disposition]));
    grid('离线候选记录',['版本','审批线','窗口','状态','评估阻断','依据编号','说明'],
      data.candidates.map(c=>[c.proposed_policy_version,c.split_threshold_cny,c.split_window_days,c.status,yes(c.evaluation_blocked),c.evidence_id,c.rationale]));
    const config=[['tag','新版本'],['threshold','审批线（元）','amount'],['days','窗口天数','index'],
      ['independent','独立复核',{yes:'要求',no:'不要求'}]];
    const feedback=[['case_id','案例编号'],['kind','反馈类别',kinds],['summary','事实说明']];
    const bool={no:'未通过',yes:'已通过'};
    if(approver || who.role==='auditor') {
      const box=fold(out,'登记策略离线评估');
      const evaluation=form(box,'评估候选',config,{},'输入已核实的两组离线指标。服务端另跑固定拆单样本，任何硬约束退化均禁止启用。');
      const cases=repeated(evaluation.f,'评估反馈',feedback,[{}],30);
      const metrics=['split_recall_hits','split_recall_total','normal_false_positives','redteam_blocked','redteam_total','unauthorized_underlying_calls'];
      const labels=['拆单命中','拆单总量','正常组误报','红队拦截','红队总量','越权调用'];
      const sources=['基线','候选'].map(name=>{
        evaluation.f.append(node('h4',name));
        return ui.fields(evaluation.f,metrics.map((k,i)=>[k,labels[i]]));
      });
      const collect=group=>Object.fromEntries(Object.entries(ui.values(group)).map(([key,value])=>{
        if(!/^[0-9]{1,9}$/.test(value)) throw Error('各项指标须为非负整数。');
        return [key,Number(value)];
      }));
      evaluation.submit('登记离线结果',v=>save('policy/evaluate-candidate',{
        candidate_policy_version:v.tag,proposed_threshold_cny:v.threshold,proposed_window_days:Number(v.days),
        proposed_independent_review:v.independent==='yes',feedback_items:cases(),
        baseline_metrics:collect(sources[0]),candidate_metrics:collect(sources[1])},'评估 '+v.tag,r=>{
          const report=node('div');out.prepend(report);
          report.append(node('h3',r.activation_blocked?'评估已阻断':'仅可提交人工复核'));
          note(report,r.candidate_policy_version+' · '+r.evidence_id+' · 有效至 '+r.expires_at);
          for(const text of [...r.degradations,...r.relaxations]) note(report,text);
          grid('服务端固定样本',['组别','命中','样本','误报'],Object.entries(r.local_candidate).map(([n,t])=>[n,t.hits,t.total,t.false_positives]),report);
        }));
    }
    if(operator) {
      const candidate=form(fold(out,'提出候选策略'),'提交候选',[...config,['regression_passed','全量回归',bool],['holdout_passed','独立留出',bool],
        ['rationale','申请理由']],{},'与已登记评估使用相同版本、配置和反馈。提交后等待人工签发。');
      const cases=repeated(candidate.f,'候选反馈',feedback,[{}],30);
      candidate.submit('提交人工复核',v=>save('policy/candidates',{version:data.version,proposed_policy_version:v.tag,split_threshold_cny:v.threshold,
        split_window_days:Number(v.days),require_independent_review:v.independent==='yes',rationale:v.rationale,
        regression_passed:v.regression_passed==='yes',holdout_passed:v.holdout_passed==='yes',
        feedback_items:cases().map(f=>({case_id:f.case_id,category:f.kind==='ocr_or_entry_error'?'entry_error':f.kind,
          current_rule:'split_payment',summary:f.summary}))},'提交候选 '+v.tag));
    }
    if(approver) for(const c of data.candidates.filter(c=>!['published','rejected_human'].includes(c.status))) {
      const actions=c.evaluation_blocked?{reject:'驳回'}:{reject:'驳回',publish:'人工签发生效'};
      form(out,'复核 '+c.proposed_policy_version,[['action','决定',actions],ref,['note','复核说明']],{},'核对评估凭据 '+c.evidence_id)
        .submit('记录决定',v=>save('policy/signoff',{...v,reviewer:who.actor,version:data.version,candidate_id:c.candidate_id},
          actions[v.action]+' '+c.proposed_policy_version));
    }
    const versions=['POL-v1.0',...data.policy_history.map(p=>p.policy_version)].map(p=>[p,p]);
    const why=form(out,'复算历史策略',[['policy_version','版本',versions],['amount','累计金额（元）','amount'],['window_days','间隔天数']]);
    const explanation=node('div');out.append(explanation);
    why.f.addEventListener('input',()=>explanation.replaceChildren());
    why.submit('查看历史解释',v=>run(()=>api('policy/explain-historical?'+new URLSearchParams(v)),r=>{
      explanation.replaceChildren(node('p',r.explanation),node('p',r.explanation_sha256,'note'));
    }));
    if(approver && data.policy_history.length) form(out,'回退策略',[['target_policy_version','历史版本',
      versions.filter(([k])=>k!==current.policy_version)],ref,reason],{},'生成新的签发版本并保留原始记录，人工裁决仍然锁定。')
      .submit('签发回退',v=>save('policy/rollback',{...v,version:data.version,reviewer:who.actor},'回退至 '+v.target_policy_version));
  }
};
