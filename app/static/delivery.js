// SG-79/80. Pass the original file text to the service. Never parse amounts in JS.
(() => {
  if(document.body.dataset.preview) return;
  const el=id=>document.getElementById(id);
  const panel=el('deliveryPanel'),tabs=el('deliveryTabs'),status=el('deliveryStatus'),out=el('deliveryResults');
  const views={exchange:'离线预检与导入',export:'授权导出',runtime:'运行与恢复'};
  const permits={exchange:'read',export:'export',runtime:'audit'};
  const datasets={open_items:'未结项',bank_entries:'合成流水'};
  const currencies=['CNY','USD','EUR','HKD','JPY'].map(k=>[k,k]);
  const common=[['dataset','数据集',datasets],['format','文件格式',{csv:'CSV',json:'JSON'}]];
  const api=(path,body)=>workspaceAPI('/api/'+path,body);
  let who,view,busy=false,epoch=0;
  const enabled=()=>who&&!busy&&!accountSwitchPending;
  const allowed=p=>who.permissions.includes(p);
  const {node,button,note,fold,grid,stats,form,values}=window.createDeskForms(out,enabled,message);
  function message(text='',bad=false) {
    status.textContent=text;status.dataset.error=String(bad);
  }
  function pending(on) {
    busy=on;out.inert=tabs.inert=on;panel.setAttribute('aria-busy',String(on));
  }
  function clear() {
    ++epoch;who=view=null;
    panel.hidden=true;panel.open=false;tabs.replaceChildren();out.replaceChildren();
    pending(false);message();
  }
  function sync(account,visible) {
    if(!visible||!account?.actor||!account.company||!account.scope_context||
       account.scope_restricted||!account.permissions.includes('read')) return clear();
    if(who?.scope_context===account.scope_context) return;
    clear();who=account;panel.hidden=false;
    for(const [key,label] of Object.entries(views)) if(allowed(permits[key])) {
      const b=button(label,()=>open(key));
      b.dataset.view=key;tabs.append(b);
    }
  }
  async function run(task,render,write=false) {
    if(!enabled()) return;
    const seq=++epoch,scope=who.scope_context;
    const live=()=>epoch===seq && who?.scope_context===scope && !accountSwitchPending;
    pending(true);message(write?'正在处理，请勿重复提交…':'正在核对数据…');
    try {
      const result=await task();
      if(!live()) return;
      const account=await workspaceAPI('/api/workspace');
      if(!live()) return;
      if(account.scope_context!==scope||account.scope_restricted) {
        clear();await refreshWorkspace();return;
      }
      message(views[view]+' · 已就绪');
      render(result);
    } catch(e) {
      if(!live()) return;
      if([401,403].includes(e.status)) out.replaceChildren();
      message((e.message||'请求未完成')+(write?'。请重新查询，核实后再操作。':''),true);
    } finally {if(epoch===seq) pending(false);}
  }
  function open(key) {
    if(!enabled()||!Object.hasOwn(views,key)||!allowed(permits[key])) return;
    view=key;out.replaceChildren();
    for(const b of tabs.children) b.setAttribute('aria-pressed',String(b.dataset.view===key));
    if(el('deskCrumb')?.parentElement===panel) el('deskTrail').textContent='离线运维 / '+views[key];
    if(key==='runtime') return run(()=>api('ops/runtime'),runtime);
    return run(()=>api('exchange/schema'),key==='exchange'?exchange:exportsForm);
  }
  function runtime(m) {
    const q=m.queue,r=m.retention;
    stats([['队列总数',q.total_jobs],['租约超时',q.stale_running_lease_expired],
      ['失败且重试用尽',q.failed_at_retry_limit],['有效登录',r.active_sessions]]);
    note(out,'观测时间 '+m.observed_at_utc+' · 租约 '+q.lease_seconds+' 秒 · 最多尝试 '+q.retry_limit+' 次');
    note(out,'任务保存 '+q.ttl_seconds+' 秒，待清理 '+r.expired_jobs_pending+' 条。草稿保存 '+r.draft_ttl_seconds+' 秒，待清理 '+r.expired_drafts_pending+' 条。');
    out.append(button('刷新监测',()=>open('runtime')));
    const receipt=node('div');
    if(allowed('manage')) out.append(button('接管超时任务并清理',()=>{
      if(!confirm('仅当前企业。回队可接管任务，标记其余超时任务失败，删除过期任务、草稿、邀请及失效会话。继续吗？')) return;
      receipt.replaceChildren();
      return run(()=>api('ops/recover-jobs',{}),x=>{
        message('已处理 · 上方为处理前快照，请刷新监测');
        stats([['回队',x.requeued_timeout_jobs],['转失败',x.failed_timeout_jobs],
          ['删除任务',x.deleted_expired_jobs],['删除草稿',x.deleted_expired_drafts],
          ['过期会话',x.purged_expired_logins],['停用会话',x.purged_revoked_logins],
          ['过期邀请',x.purged_expired_invites],['新增扣额',x.duplicate_charges_incurred],
          ['恢复的失效会话',x.resurrected_sessions]],receipt);
        note(receipt,'处理截止 '+x.recoverable_as_of_utc+' · 用时 '+x.recovery_elapsed_ms+' 毫秒');
      },true);
    }));
    out.append(receipt);
    grid('任务分布',['状态','数量'],Object.entries(q.by_state));
    grid('近期异常',['操作及状态码','次数'],Object.entries(m.anomaly_summary));
    grid('请求追踪',['操作','岗位','响应','追踪号'],m.request_traces_recent.map(x=>[x.operation,x.role,x.status,x.trace_id]));
    note(out,'诊断仅留在本机，业务审计独立保存。任务清理不替代数据库恢复。');
  }
  function exchange(schema) {
    const spec=[...common,['schema_version','协议版本',schema.supported_versions.map(v=>[v,v])],
      ['expected_currency','预期币种',currencies],['batch_id','批次号']];
    const entry=form(out,'导入前检查',spec,{dataset:'open_items',format:'csv',schema_version:'v2',expected_currency:'CNY'},
      '仅使用合成数据。每批限一个币种。CSV 首行填表头，JSON 使用记录数组，金额请用十进制字符串。');
    const label=node('label','粘贴文件内容'),text=node('textarea'),result=node('div');
    text.name='payload';text.required=true;text.maxLength=500000;text.spellcheck=false;text.autocomplete='off';
    label.append(text);entry.f.append(label);
    const invalidate=()=>result.replaceChildren();
    entry.f.addEventListener('input',invalidate);entry.f.addEventListener('change',invalidate);
    const payload=()=>{const data=values(entry.group);return {...data,[data.format==='csv'?'csv_text':'records_text']:text.value};};
    entry.submit('只读预检',()=>{
      invalidate();
      const body=payload();
      return run(()=>api('exchange/preflight',body),x=>{
        if(JSON.stringify(payload())!==JSON.stringify(body)) return message('内容已变，请重新预检。',true);
        if(!x.ok) {
          message('预检未通过，整批未写入。',true);
          grid('错误回执',['行号','字段','原因'],x.errors.slice(0,100).map(e=>[e.row_no||'整批',e.field,e.message]),result);
          if(x.errors.length>100) note(result,'仅显示前 100 项错误');
          return;
        }
        message('预检通过 · 尚未写入');
        stats([['预计新增',x.would_insert],['重复跳过',x.duplicate_skipped],['转人工核实',x.manual_review_count]],result);
        if(!allowed('register')||!x.would_insert) return;
        result.append(button('确认整批导入',()=>{
          if(JSON.stringify(payload())!==JSON.stringify(body)) {invalidate();return message('内容已变，请重新预检。',true);}
          if(!confirm('导入 '+body.batch_id+' · '+body.expected_currency+' · 预计新增 '+x.would_insert+' 条。服务将重新检查全批。')) return;
          invalidate();
          return run(()=>api('exchange/import',body),r=>{
            message('已完成 · '+r.batch_id+' · 版本 '+r.new_version);
            stats([['实际新增',r.inserted_count],['重复跳过',r.duplicate_skipped],['转人工核实',r.manual_review_count]],result);
          },true);
        }));
      });
    });
    out.append(result);
    if(!allowed('register')) note(out,'当前岗位仅可预检。导入由出纳或单人企业执行。');
    const dict=fold(out,'字段字典和合成样例');
    for(const [key,d] of Object.entries(schema.datasets)) {
      dict.append(node('h4',datasets[key]));
      note(dict,'v1 表头 · '+d.csv_header_v1);note(dict,'v2 表头 · '+d.csv_header_v2);
      note(dict,'JSON · '+d.v1_fields.join(', ')+' · v2 可选 '+d.v2_optional_fields.join(', '));
    }
    note(dict,'合成未结项 v1 数据行');
    note(dict,'应付,发票,DEMO-01,DEMO-C,合成企业,100.01,2026-06-01,2026-07-01,演练');
    note(dict,schema.dangerous_cell_policy);
  }
  function exportsForm() {
    const entry=form(out,'按币种导出',[...common,['currency','币种',currencies]],
      {dataset:'open_items',format:'json',currency:'CNY'},'下载仅包含所选币种的 v2 数据。摘要按服务端规范记录计算，CSV 危险前缀会转义。');
    const result=node('div');
    entry.f.addEventListener('input',()=>result.replaceChildren());
    entry.submit('读取导出记录',x=>{
      result.replaceChildren();
      const path='exchange/export?'+new URLSearchParams({dataset:x.dataset,fmt:x.format,currency:x.currency});
      const load=()=>api(path);
      return run(load,r=>{
        stats([['币种',r.currency],['记录数',r.record_count],['来源版本',r.source_version]],result);
        note(result,'记录摘要 SHA-256 · '+r.content_sha256);
        if(!r.record_count) return;
        const serialize=data=>data.format==='csv'?data.csv_text:JSON.stringify(data.records,null,2);
        const preview=node('textarea');preview.readOnly=true;
        preview.setAttribute('aria-label','导出预览');preview.value=serialize(r);
        result.append(preview,button('下载已核对文件',()=>run(load,fresh=>{
          if(fresh.source_version!==r.source_version||fresh.content_sha256!==r.content_sha256) {
            result.replaceChildren();return message('来源已变，请重新读取。',true);
          }
          const a=node('a'),url=URL.createObjectURL(new Blob([serialize(fresh)],{type:'application/octet-stream'}));
          a.href=url;a.download='SG-'+r.dataset+'-'+r.currency+'-v2.'+r.format;
          a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);
        })));
      });
    });
    out.append(result);
  }
  document.addEventListener('sg:account-switch',e=>{if(e.detail.phase==='pending') clear();});
  window.DeliveryUI={sync,open,clear};
})();
