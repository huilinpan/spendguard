// Only server responses determine state, reviewer, amounts and available decisions.
function visibleCases(cases,filter,role) {
  return cases.filter(c=>!filter||(filter==='mine'?c.owner===role:filter==='active'?!!c.owner:!c.owner));
}
function timeline(caseData) {
  const steps=[['review','初审']];
  if(caseData.state==='returned') steps.unshift(['returned','补件']);
  if(caseData.elevated) steps.push(['elevated','加签']);
  steps.push(['checked','出纳核对'],['closed','归档']);
  if(['withdrawn','rejected'].includes(caseData.state)) return [[caseData.state,'流程结束']];
  return steps;
}
// Use the service's escalation flag. The report orders versions oldest first.
function firstRisk(elevated,events) {
  if(!elevated) return null;
  return events.find(event=>event.hits.length)||null;
}
if(typeof module!=='undefined') module.exports={visibleCases,timeline,firstRisk};
else window.StudioWorkflow=({$,el,button,api,task,notice,modal,inside,drawer,money,scenarios,get,reload})=>{
  let board,selected=null,draft=false,preset='split',preview=null,carried=null,revision=0;
  const form=$('wfForm');
  const fields=Object.fromEntries(['contract','invoice','first','second','third','note']
    .map(name=>[name,form.elements.namedItem('wf_'+name)]));
  const read=()=>Object.fromEntries(['contract','invoice','first','second','third'].map(k=>[k,fields[k].value]));
  const notes={submit:'按采购合同申请本期货款。',return:'请补充分批采购授权及金额说明。',resubmit:'已补充分批采购授权依据，请复核。',
    approve:'已核对合同、票面与申请依据。',reject:'现有材料无法证明本次申请合理。',withdraw:'申请有变，主动撤回。',finish:'已比对复核记录与本次申请，仅模拟归档。'};
  const amountLabels={invoice:'发票金额',first:'已付',second:'在途',third:'本次申请'};
  const makeStamp=()=>({revision:board.revision,stamp:board.stamp});
  function clearPreview() {
    preview=null;$('wfSubmit').disabled=true;
    $('wfPreviewText').replaceChildren();
  }
  function resetDraft(input) {
    const available=get().available.filter(a=>!board.cases.some(c=>c.owner&&c.payment.contract===a.ref));
    fields.contract.replaceChildren(...available.map(r=>new Option(r.ref+' · '+r.party+' · '+r.dept,r.ref)));
    fields.note.value=notes.submit;
    if(input) {
      if(input.revision!==board.revision||!available.some(r=>r.ref===input.contract)){
        notice('该合同已有流程或数据已更新，请重新选择。',true);input=null;
      } else fields.contract.value=input.contract;
    }
    preset=input?'':'split';
    fill(input||Object.fromEntries(Object.keys(amountLabels).map((k,i)=>[k,scenarios.split[i]])));
    $('wfPreview').disabled=!available.length;
    if(!available.length) $('wfPreviewText').textContent='没有可发起的合同，请先处理未结束的申请。';
  }
  function fill(input) {
    for(const key of Object.keys(amountLabels)) fields[key].value=input[key];
    for(const b of $('wfPresets').children) b.setAttribute('aria-pressed',String(b.dataset.scenario===preset));
    clearPreview();
  }
  function applyFilter() {
    const list=visibleCases(board.cases,$('wfFilter').value,board.role);
    const root=$('wfQueue');root.replaceChildren();
    for(const item of list) {
      const b=button('',()=>task(async()=>{
        selected=item.id;draft=false;await reload();
      }),'wf-link');
      b.setAttribute('aria-pressed',String(!draft&&item.id===selected));
      b.append(el('small',board.states[item.state]+' · '+item.payment.contract),
        el('b',item.assessment.supplier),el('span','¥ '+money(item.payment.third)+' · v'+item.version));
      root.append(b);
    }
    if(!list.length) root.append(el('p',board.cases.length?'当前筛选无匹配申请。':'还没有申请。选择一个情景开始。','note'));
  }
  $('wfFilter').onchange=()=>{
    const list=visibleCases(board.cases,$('wfFilter').value,board.role);
    if(!draft&&list.length&&!list.some(c=>c.id===selected)){
      selected=list[0].id;task(reload);
    } else if(!draft&&!list.length){
      $('wfCase').hidden=$('wfTrail').hidden=true;applyFilter();
    } else {
      if(!draft) $('wfCase').hidden=$('wfTrail').hidden=false;
      applyFilter();
    }
  };
  $('wfNew').onclick=()=>task(async()=>{draft=true;selected=null;revision=0;$('wfFilter').value='';await reload();});
  function switchTo(role) {
    task(async()=>{
      await api('/role',{role});await reload();
      notice('已切换至'+get().roles[role]+'。仅用于本机角色演练。');
    });
  }
  $('wfOperator').onclick=()=>switchTo('operator');
  for(const b of $('wfPresets').children) b.onclick=()=>{
    preset=b.dataset.scenario;
    fill(Object.fromEntries(Object.keys(amountLabels).map((k,i)=>[k,scenarios[preset][i]])));
  };
  form.oninput=()=>{
    clearPreview();preset='';
    for(const b of $('wfPresets').children) b.setAttribute('aria-pressed','false');
  };
  function displayRisk(target,assessment,blocker,summary) {
    target.replaceChildren(summary||el('span',assessment.title,'flag '+assessment.kind),el('p',assessment.detail));
    if(blocker) target.append(el('p',blocker,'wf-block'));
    const details=el('details');details.append(el('summary','查看规则依据与单据编号'));
    details.append(el('small',assessment.invoice_ref+'　'+assessment.refs.join('　')));
    for(const line of assessment.evidence) details.append(el('small',line));
    target.append(details);
  }
  form.onsubmit=e=>{
    e.preventDefault();clearPreview();
    task(async()=>{
      const payment=read(),note=fields.note.value.trim();
      if(!note) throw {public:'请填写合成申请说明。'};
      const result=await api('/preview',{...payment,revision:board.revision});
      displayRisk($('wfPreviewText'),result);
      preview=JSON.stringify({payment,note});
      $('wfSubmit').disabled=!board.can_submit;
    });
  };
  function change(payload) {
    task(async()=>{
      const result=await api('/flows',{...makeStamp(),...payload});
      selected=result.case.id;draft=false;clearPreview();form.reset();$('wfFilter').value='';
      await reload();
      notice('已记录「'+board.actions[payload.action]+'」，仅本会话生效。');
    });
  }
  $('wfSubmit').onclick=()=>{
    const body={payment:read(),note:fields.note.value.trim()};
    if(!board.can_submit||preview!==JSON.stringify(body)) return clearPreview();
    change({...body,action:'submit'});
  };
  $('wfClear').onclick=()=>{
    const payload=makeStamp();
    modal('清空当前会话流程');
    inside.append(el('p','所有演练申请、补件与报告都将移除。请先导出需要保留的报告。不会修改付款演练、导入资料或账本。'),
      button('取消',()=>drawer.close()),button('确认清空',()=>task(async()=>{
        await api('/flows/clear',{...payload,confirm:true});
        drawer.close();inside.replaceChildren();wipe();await reload();
        notice('已清空本会话的流程记录。');
      }),'primary'));
  };
  function renderAmounts(root,entry) {
    root.replaceChildren();
    for(const [key,label] of Object.entries(amountLabels)){
      const cell=el('div');cell.append(el('small',label),el('b',money(entry.payment[key])));root.append(cell);
    }
  }
  const riskNames={split:'拆单',large:'单笔达线',excess:'超发票余额'};
  function history(root,report,reverse) {
    root.replaceChildren();
    const events=[...report.events];if(reverse) events.reverse();
    for(const e of events) {
      const row=el('div','','wf-entry');
      if(reverse){row.dataset.version=e.version;row.tabIndex=-1;}
      row.append(el('b','v'+e.version+'　'+report.roles[e.role]+' · '+report.actions[e.action]),
        el('small',new Date(e.recorded_at).toLocaleString('zh-CN',{hour12:false})+'　'+report.states[e.state]),
        el('p',e.note),el('small','申请 ¥ '+money(e.amount)+'　累计 ¥ '+money(e.total)+(e.material?'　补件 '+e.material:'')),
        el('small',e.hits.length?'风险 · '+e.hits.map(k=>riskNames[k]).join('、'):'本次未命中三项规则'));
      root.append(row);
    }
  }
  async function reportFor(item) {
    return api('/flows/'+item.id+'/report?'+new URLSearchParams({revision:item.revision,version:item.version}));
  }
  function openReport(item) {
    task(async()=>{
      const report=await reportFor(item);
      const c=report.case;
      modal('模拟付款复核报告');
      const print=el('div','','wf-paper');
      const amounts=el('div','','wf-money'),trail=el('div');
      renderAmounts(amounts,c);history(trail,report,false);
      print.append(el('h2',report.company+' · '+report.states[c.state]),el('p',c.id+'　v'+c.version+'　'+c.assessment.supplier),
        el('small',c.payment.contract+'　'+c.assessment.invoice_ref+'　演示账本 v'+c.revision+'　人民币元'),
        amounts,el('p',c.assessment.detail),el('p',c.assessment.refs.join('　')),
        el('small','审批线 ¥ '+money(report.threshold)+' · '+report.window_days+' 天窗口 · 模拟业务日 '+report.as_of),
        ...c.assessment.evidence.map(line=>el('small',line)),
        el('small',c.elevated?'需管理员加签':'常规复核'),el('h2','办理记录'),trail,
        el('p',report.scope),el('small','报告摘要 SHA-256　'+report.digest));
      const bar=el('div','','buttons wf-tools');
      bar.append(button('打印 / 保存 PDF',()=>window.print()),button('导出 JSON',()=>{
        const url=URL.createObjectURL(new Blob([JSON.stringify(report,null,2)],{type:'application/json'}));
        const link=el('a');link.href=url;link.download=c.id+'-v'+c.version+'.json';link.click();
        setTimeout(()=>URL.revokeObjectURL(url),3000);
      },'primary'));
      inside.append(bar,print);
    });
  }
  function actionArea(item) {
    const root=$('wfAction');root.replaceChildren();
    if(!item.owner) {
      root.append(el('b',board.states[item.state]+' · 流程结束'),el('p','可查看本轮完整报告。没有执行任何付款。'));
      return;
    }
    if(item.owner!==board.role) {
      const name=get().roles[item.owner];
      root.append(el('p','下一步由'+name+'办理。'),button('切换至'+name+' →',()=>switchTo(item.owner),'primary'));
    }
    if(!item.actions.length) return;
    const form=el('form'),options=el('div','','buttons');
    const choice=el('select'),note=el('input'),material=el('input'),third=el('input');
    const add=(label,field)=>{
      const wrap=el('label',label);wrap.append(field);form.append(wrap);return wrap;
    };
    note.name='note';note.maxLength=180;note.required=true;
    note.placeholder='填写合成说明，勿输入真实账号或敏感资料';
    material.name='material';material.maxLength=40;material.placeholder='例如 AUTH-2026-01';
    third.name='wf_revision_amount';third.maxLength=10;third.value=item.payment.third;third.inputMode='decimal';
    const decision=el('button','','primary');decision.type='submit';decision.id='wfApply';
    choice.id='wfChoice';
    for(const a of item.actions) choice.append(new Option(board.actions[a],a));
    add('办理动作',choice);
    const materialRow=add('补件编号（模拟授权或说明）',material);
    const moneyRow=add('重新确认本次申请金额',third);
    add('办理意见',note);
    const example=button('填入示例意见',()=>{
      note.value=notes[choice.value];
      if(choice.value==='resubmit') material.value='AUTH-2026-'+item.version;
    },'link');
    choice.onchange=()=>{
      const required=choice.value==='resubmit';
      materialRow.hidden=moneyRow.hidden=!required;third.required=material.required=required;
      note.value='';decision.textContent='确认'+board.actions[choice.value];
    };
    choice.onchange();options.append(decision,example);form.append(options);
    form.onsubmit=e=>{
      e.preventDefault();
      const body={action:choice.value,case:item.id,version:item.version,note:note.value.trim()};
      if(choice.value==='resubmit') Object.assign(body,{material:material.value.trim(),third:third.value});
      change(body);
    };
    root.append(form);
  }
  function showReview(item,report) {
    const risk=$('wfRisk'),a=item.assessment,first=firstRisk(item.elevated,report.events);
    const pair=el('div',null,'wf-pair'),current=el('div'),route=el('div');
    current.append(el('small','本次风险 · v'+item.version),el('strong',a.title,'flag '+a.kind),
      el('p','累计 ¥ '+money(a.total)+'　审批线 ¥ '+money(a.line)));
    if(!a.hits.length&&item.state==='review') current.append(el('small','仍待初审，尚未获批。'));
    let label='未触发加签';
    if(item.elevated) {
      if(['withdrawn','rejected'].includes(item.state)) label='曾触发加签 · 流程已结束';
      else if(['checked','closed'].includes(item.state)) label='已完成加签';
      else if(item.state==='elevated') label='待加签';
      else label=a.hits.length?'需要加签':'保留历史加签要求';
    }
    route.append(el('small','历史加签'),el('strong',label));
    if(first) {
      const trigger=first.hits.map(k=>riskNames[k]).join('、');
      const link=button('查看 v'+first.version+' 首次命中 ↓',()=>{
        const row=$('wfEvents').querySelector('[data-version="'+first.version+'"]');
        if(row){row.focus({preventScroll:true});row.scrollIntoView({block:'center'});}
      },'link');
      route.append(el('p','v'+first.version+' '+trigger+' · 申请 ¥ '+money(first.amount)+' · 累计 ¥ '+money(first.total)),link);
    }
    pair.append(current,route);
    displayRisk(risk,a,item.blocker,pair);
  }
  function renderCase(item,report) {
    $('wfCompany').textContent=item.assessment.supplier;
    $('wfRef').textContent=item.id+' · '+item.payment.contract+' · v'+item.version+' · '+board.states[item.state];
    $('wfReport').onclick=()=>openReport(item);
    const stages=timeline(item),where=stages.findIndex(([key])=>key===item.state);
    $('wfSteps').replaceChildren(...stages.map(([,text],i)=>el('li',(i<where?'✓ ':i+1+'　')+text,i<where?'done':i===where?'current':'')));
    renderAmounts($('wfMoney'),item);
    showReview(item,report);
    const latest=report.events.at(-1);
    if(latest.action==='return'||latest.action==='resubmit'){
      $('wfRisk').append(el('p',(latest.material?'补件 '+latest.material:'退回意见')+' · '+latest.note));
    }
    actionArea(item);history($('wfEvents'),report,true);
  }
  function wipe() {
    board=preview=carried=selected=null;revision=0;draft=false;$('wfFilter').value='';
    if(inside.querySelector('.wf-paper')){drawer.close();inside.replaceChildren();}
    form.reset();clearPreview();
    for(const key of ['wfCompany','wfRef','wfQueue','wfEvents','wfAction','wfMoney','wfSteps','wfRisk']) $(key).replaceChildren();
    $('wfCase').hidden=$('wfTrail').hidden=true;
    $('wfReport').onclick=null;
  }
  drawer.addEventListener('close',()=>{if(!drawer.open&&inside.querySelector('.wf-paper')) inside.replaceChildren();});
  window.addEventListener('pagehide',wipe);
  return {
    carry(data){$('wfFilter').value='';carried=data;selected=null;draft=true;},
    async refresh(view) {
      if(view!=='workflow'){wipe();return;}
      $('sub').textContent='青屿智造 · 分岗复核演练 · 不执行付款';
      $('wfCase').hidden=$('wfTrail').hidden=$('wfDraft').hidden=true;
      $('wfQueue').replaceChildren();
      const data=await api('/flows');
      if(data.revision!==get().revision||data.role!==get().role) throw {public:'演示会话已变化，请刷新。'};
      board=data;
      if(revision!==board.revision||carried) {
        resetDraft(carried);revision=board.revision;carried=null;
        if(!board.cases.length) draft=true;
      }
      const list=visibleCases(board.cases,$('wfFilter').value,board.role);
      if(!draft&&list.length&&!list.some(c=>c.id===selected)) selected=list[0].id;
      const found=board.cases.find(c=>c.id===selected);
      if(selected&&!found){selected=null;draft=true;resetDraft();}
      const active=board.cases.filter(c=>c.owner).length;
      $('wfCounts').textContent='进行中 '+active+'　·　已结束 '+(board.cases.length-active)+'　·　当前岗位待办 '+
        visibleCases(board.cases,'mine',board.role).length;
      $('wfSize').textContent=board.cases.length+' / '+board.limit;
      $('wfClear').hidden=board.role!=='admin'||!board.cases.length;
      $('wfNew').disabled=board.cases.length>=board.limit;
      $('wfOperator').hidden=board.can_submit;
      $('wfSubmit').hidden=!board.can_submit;
      $('wfSubmit').disabled=!preview||!board.can_submit;
      if(!draft&&board.cases.length) {
        const item=found||board.cases[0];selected=item.id;
        const report=await reportFor(item);
        renderCase(item,report);
        $('wfCase').hidden=$('wfTrail').hidden=!list.length;
      } else $('wfDraft').hidden=false;
      applyFilter();
    }
  };
};
