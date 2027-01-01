// Static guide and formatted server totals. No payment or account data lives in browser storage.
const prepSteps=[
  ['home','经营驾驶舱','打开 12 月「流水」，选「采购支出」。','220,000.00 元支出可查到 30 笔流水',30],
  ['assistant','财务助手','问「最近三个月有哪些疑似拆单？」再追问「那技术研发部呢？」','全公司 10 笔，技术研发 2 笔。展开执行过程，点指标看来源',45],
  ['contract','合同审查','新页打开合成样本，问「验收后多久付尾款？」点引文。','第 3.2 条高亮，验收合格后 30 日内支付',60],
  ['inspection','表格查账','载入合成样表并查账。打开「疑似拆单」，定位原行。','第 2 至 4 行计入 53,000.00 元，第 5 行重复未计入',60],
  ['workflow','付款演练','依次试填 12,000.00 和 11,999.99 元，各核对一次。展开规则依据。','累计 50,000.00 元需复核，49,999.99 元未命中三项规则',105]
];
function prepSchedule(steps) {
  const clock=seconds=>Math.floor(seconds/60)+':'+String(seconds%60).padStart(2,'0');
  let end=0;
  return steps.map(([view,title,action,expected,duration])=>{
    const start=end;
    end+=duration;
    return {view,title,action,expected,time:clock(start)+'–'+clock(end),end};
  });
}
const prepLabels={studio:'演示页面',contracts:'合同工具',assistant:'财务助手',sheet:'查账与样表',workflow:'流程沙箱',
  references:'单据关联',payments:'已付与支出',cash:'资金流水',payable:'发票应付',budget:'预算与在途'};
function previewRows(plan,format) {
  return [['付款记录',plan.before.payments,plan.after.payments],['现场演练',plan.before.saved,plan.after.saved],
    ...[['cash','期末资金'],['ap','应付余额'],['pending','在途金额'],['spend','预算占用'],['risks','风险条数']]
      .map(([key,label])=>[label,format(plan.before.metrics[key]),format(plan.after.metrics[key])])];
}
if(typeof module!=='undefined') module.exports={prepSchedule,prepSteps,prepLabels,previewRows};
else window.StudioDelivery=({$,el,button,api,task,notice,modal,inside,drawer,money,get,navigate})=>{
  const file=$('prepFile');
  const channel=typeof BroadcastChannel==='function'?new BroadcastChannel('sg-interview-end'):null;
  if(channel) channel.onmessage=e=>{if(e.data==='end') location.reload();};
  const open=view=>()=>task(()=>navigate(view));
  prepSchedule(prepSteps).forEach(({view,title,action,expected,time},index)=>{
    const link=view==='contract',last=view==='workflow';
    const step=last?el('div'):link?el('a'):button('',open(view));
    if(link){
      step.href='/contract-review';step.target='_blank';step.rel='noopener';
    }
    step.className=last?'prep-stop prep-finish':'prep-stop prep-step';
    const heading=el('span');
    heading.append(el('b',title),el('small',time));
    const body=el('span',action,'prep-instruction');
    body.append(el('span',expected,'prep-expected'));
    step.append(el('span','0'+(index+1),'prep-num'),heading,body);
    if(last) {
      // Reuse the existing trial view. The sandbox stays available for follow-up questions.
      const payment=button('进入付款演练 →',open('lab'),'primary');
      payment.id='prepPayment';
      step.append(payment,button('选讲 · 流程沙箱 →',open(view),'prep-step link'));
    } else step.append(el('span',link?'↗':'→','prep-arrow'));
    $('prepGuide').append(step);
  });
  function discard() {
    file.value='';
    if(inside.querySelector('.prep-dialog')) inside.replaceChildren();
  }
  drawer.addEventListener('close',()=>{if(!drawer.open) discard();});
  window.addEventListener('pagehide',discard);
  $('prepCheck').onclick=()=>task(()=>navigate('delivery'));
  async function download() {
    const packet=await api('/delivery/backup',{revision:get().revision});
    const bytes=new Blob([JSON.stringify(packet,null,2)],{type:'application/json'});
    const a=el('a');a.download='SpendGuard-demo-v'+packet.revision+'.json';
    const url=URL.createObjectURL(bytes);a.href=url;a.click();
    setTimeout(()=>URL.revokeObjectURL(url),3000);
    notice('备份文件已生成，请在浏览器下载记录中确认保存。');
  }
  $('prepDownload').onclick=()=>task(download);
  $('prepPick').onclick=()=>{file.value='';file.click();};
  file.onchange=()=>{
    const selected=file.files[0];file.value='';
    if(!selected) return;
    task(async()=>{
      if(!/\.json$/i.test(selected.name)||!selected.size||selected.size>65536)
        throw {public:'请选择本工具导出的 JSON 备份，最大 64 KB。'};
      const revision=get().revision,content=await selected.text();
      const plan=await api('/delivery/restore',{revision,content});
      modal('预览恢复 · 人民币元');
      const root=el('div','','prep-dialog');
      root.append(el('p','当前版本 v'+revision+'　·　备份来源 v'+plan.source_revision),
        el('small','内容摘要 SHA-256　'+plan.digest));
      const grid=el('table');
      for(const [idx,values] of [['核对项目','当前','恢复后'],...previewRows(plan,money)].entries()){
        const row=el('tr');
        for(const value of values) row.append(el(idx?'td':'th',value));
        grid.append(row);
      }
      const agree=el('label'),box=el('input');box.type='checkbox';box.id='prepAgree';
      agree.append(box,el('span','我已核对备份来源，确认替换本机全部现场演练记录。'));
      const apply=button('确认替换',()=>task(async()=>{
        if(!box.checked) return;
        const result=await api('/delivery/restore',{revision,content,ticket:plan.ticket,confirm:true});
        drawer.close();discard();await navigate('delivery');
        notice('已恢复 '+result.restored+' 组现场演练。其他窗口请刷新后继续。');
      }),'primary');
      apply.disabled=true;apply.id='prepApply';box.onchange=()=>{apply.disabled=!box.checked;};
      const bar=el('div','','buttons');
      bar.append(button('取消',()=>drawer.close()),button('先备份当前记录',()=>task(download)),apply);
      root.append(grid,el('p','所有窗口的流程将失效，导入表与助手记录不会从文件还原。请先导出需要的报告。摘要只能检查文件内容是否一致。','prep-warn'),agree,bar);
      inside.append(root);
    });
  };
  $('prepEnd').onclick=()=>{
    const revision=get().revision;
    modal('清理本次会话');
    const root=el('div','','prep-dialog'),bar=el('div','','buttons');
    root.append(el('p','同一浏览器中的演示中心标签页将刷新。清除流程沙箱、助手对话与导入表格，未导出的临时内容会丢失。'),
      el('p','保留演示企业的现场记录和已下载文件。请单独关闭合同审查窗口。'));
    bar.append(button('取消',()=>drawer.close()),button('确认清理',()=>task(async()=>{
      await api('/delivery/end',{revision,confirm:true});
      drawer.close();discard();channel?.postMessage('end');location.reload();
    }),'primary'));
    root.append(bar);inside.append(root);
  };
  return {async refresh(view) {
    discard();
    if(view!=='delivery') return;
    $('sub').textContent='本机演示 · 环境检查与资料管理';
    $('prepAdmin').hidden=true;$('prepAccess').hidden=true;$('prepEnd').disabled=true;
    $('prepChanged').hidden=true;
    $('prepReady').textContent='正在核对本机环境…';
    for(const id of ['prepSummary','prepChecks','prepCount','prepSaved','prepMode']) $(id).replaceChildren();
    const data=await api('/delivery');
    if(data.revision!==get().revision||data.role!==get().role) throw {public:'演示版本或岗位已更新，请重新自检。'};
    $('prepReady').textContent=data.ready?'✓ 演示就绪':'有项目需要检查';
    $('prepReady').closest('article').classList.toggle('prep-fail',!data.ready);
    $('prepSummary').textContent='青屿智造 · 样本 v'+data.revision+' · '+money(data.payments)+' 笔付款记录 · 合成数据';
    $('prepChanged').hidden=!data.saved;
    $('prepSaved').textContent=data.saved+' 组现场记录';
    const keys=Object.keys(prepLabels);
    $('prepCount').textContent=keys.filter(key=>data.checks[key]).length+' / '+keys.length;
    for(const key of keys) $('prepChecks').append(el('li',(data.checks[key]?'✓  ':'×  ')+prepLabels[key],data.checks[key]?'':'prep-warn'));
    $('prepMode').textContent=(data.model_configured?'合同工具已配置可选本机模型':'离线规则 · 未配置模型')+
      ' · 未连接外部账本'+(data.ready?'':'。请恢复缺失的本机资源后重新自检。');
    $('prepAdmin').hidden=!data.can_manage;$('prepAccess').hidden=data.can_manage;$('prepEnd').disabled=false;
  }};
};
