(() => {
  if (document.body.dataset.preview) return;
  const el=id=>document.getElementById(id);
  const panel=el('intakePanel'), state=el('intakeState'), preview=el('intakePreview');
  const groups=el('intakeGroups'), sources=el('intakeSources'), original=el('intakeOriginal');
  const labels={contract:'合同',purchase_order:'订单',goods_receipt:'收货单',invoice:'发票',payment_request:'付款申请'};
  const endpoint='/api/ingest/intake/';
  let context, epoch=0, sourceEpoch=0, saving=false;
  const node=(tag,text)=>{
    const n=document.createElement(tag);
    if(text!==undefined)n.textContent=text;
    return n;
  };
  function invalidate(){
    ++epoch; ++sourceEpoch; saving=false;
    state.textContent=original.textContent='';
    groups.replaceChildren(); sources.replaceChildren();
    preview.disabled=false;
    el('intakeMapLabel').hidden=el('intakeFormat').value!=='csv';
  }
  function clear(){
    context=null; panel.hidden=true;panel.open=false;
    el('intakeKey').value=el('intakeText').value='';
    el('intakeFormat').value='pages';
    el('intakeMap').value='page_no=页码\ntext=原文';
    invalidate();
  }
  function sync(info,visible){
    if(!visible || info.scope_restricted || !info.actor || !info.permissions.includes('submit')) return clear();
    const id=info.scope_context||info.actor;
    if(id===context) return;
    clear(); context=id;panel.hidden=false;
  }
  const live=n=>context && epoch===n && !accountSwitchPending;
  for(const id of ['intakeKey','intakeFormat','intakeMap','intakeText']) el(id).oninput=invalidate;
  el('intakeExample').onclick=()=>{
    if(el('intakeText').value && !confirm('替换当前预检文本？')) return;
    el('intakeKey').value='SYN-001'; el('intakeFormat').value='pages';
    const lines=['采购合同 合同编号：HT-A01 合同总金额：600.01','采购订单 订单编号：PO-A01 合同编号：HT-A01 订单总额：600.01',
      '收货验收单 订单编号：PO-A01 实收数量：1 验收合格','增值税专用发票 发票号码：INV-A01 订单编号：PO-A01 价税合计：600.01',
      '付款申请单 申请单号：REQ-A01 发票号码：INV-A01 本次申请金额：600.01'];
    el('intakeText').value=lines.map((s,i)=>'[[PAGE '+(i+1)+']]\n'+s).join('\n');
    invalidate();
  };
  function source(){
    const batch_key=el('intakeKey').value.trim(), text=el('intakeText').value;
    if(!batch_key || !text.trim()) throw Error('请填写批次号与合成资料。');
    if(el('intakeFormat').value==='csv'){
      const mapping=Object.create(null);
      for(const row of el('intakeMap').value.split(/\r?\n/).filter(s=>s.trim())){
        const [name,header,...extra]=row.split('=').map(s=>s.trim());
        if(!name||!header||extra.length||mapping[name])throw Error('请检查映射，每个字段只能填写一次。');
        mapping[name]=header;
      }
      return {batch_key,csv_text:text,mapping};
    }
    const parts=text.split(/\[\[\s*PAGE\s+(\d+)\s*\]\]/i);
    if(parts.shift().trim() || !parts.length) throw Error('第一页前请加 [[PAGE 1]]，后续页同样标记。');
    const pages=[];
    for(let i=0;i<parts.length;i+=2) pages.push({page_no:Number(parts[i]),text:parts[i+1].trim()});
    return {batch_key,pages};
  }
  function link(kind,doc,no,n){
    const button=node('button',labels[kind]+' · 第 '+no+' 页');
    button.type='button';
    button.onclick=async()=>{
      if(!live(n))return;
      const ticket=++sourceEpoch;
      original.textContent='';
      try {
        const result=await workspaceAPI(endpoint+'page?session_id='+encodeURIComponent(doc.session_id)+'&page_no='+no);
        if(live(n)&&ticket===sourceEpoch)original.textContent='第 '+no+' 页 · '+result.sha256.slice(0,12)+'\n'+result.text;
      } catch {
        if(live(n)&&ticket===sourceEpoch)original.textContent='无法读取该原页，请核对权限与有效期。';
      }
    };
    sources.append(button);
  }
  function install(data,n){
    sources.replaceChildren(); original.textContent=''; ++sourceEpoch;
    for(const [type] of TYPES){
      const doc=data.documents[type];
      nextUploadToken(type);
      replaceDocumentForUpload(type);
      const revision=rememberSessionRevision(type,doc.session_id,doc.revision);
      DOCS[type]={sid:doc.session_id,confirmed:false,edit:0,revision};
      renderFields(type,doc);
      if(type==='contract'&&doc.payment_terms){
        const custom=doc.payment_terms!=='验收后全额';
        el('terms').value=custom?'custom':doc.payment_terms;
        el('termsJson').hidden=!custom;
        if(custom)el('termsJson').value=doc.payment_terms;
      }
      for(const no of doc.pages)link(type,doc,no,n);
    }
    updateStates();
    state.textContent=(data.duplicate?'已恢复原草稿，未重复建单。':'已载入五份待确认草稿。')+'请逐份核对字段和来源。';
    const go=node('button','去核对五单');
    go.type='button';go.onclick=()=>el('docsTitle').scrollIntoView({block:'start'});
    sources.append(go);
  }
  function groupCard(group,body,result,n){
    const box=node('fieldset'), choices={};
    box.append(node('legend',group.procurement_key+' · '+group.group_id+(result.existing.includes(group.group_id)?' · 已建单':'')));
    for(const [type,label] of Object.entries(labels)){
      const row=node('label',label+'页码');
      const field=choices[type]=node('input');
      field.value=(group.pages_by_type[type]||[]).filter(no=>!result.duplicate_pages.includes(no)).join(',');
      field.placeholder='缺页，请补充后重新预检';
      row.append(field);box.append(row);
    }
    const review=node('label','我已逐页核实采购归属与续页');
    const check=node('input'); check.type='checkbox'; review.prepend(check);
    const note=node('input');note.placeholder='填写核对或修订说明';note.setAttribute('aria-label','核对或修订说明');
    const submit=node('button','载入待确认草稿');submit.type='button';submit.disabled=true;
    box.append(note,review,submit);
    for(const field of Object.values(choices))field.oninput=()=>{check.checked=false;submit.disabled=true;};
    note.oninput=check.onchange=()=>{submit.disabled=!(check.checked&&note.value.trim());};
    submit.onclick=async()=>{
      if(!live(n)||saving||!check.checked||!note.value.trim())return;
      const selection={};
      for(const [kind,field] of Object.entries(choices)){
        const values=field.value.split(/[,，]/).map(s=>s.trim());
        if(values.some(v=>!/^[1-9]\d{0,5}$/.test(v))){state.textContent='请先补齐五单页码。';return;}
        selection[kind]=values.map(Number);
      }
      if(Object.keys(DOCS).length && !confirm('替换工作台上当前五单和未保存的修改？'))return;
      const start=version, uploads=JSON.stringify(uploadToken);
      saving=true; box.disabled=true; state.textContent='正在建立或恢复草稿…';
      try {
        const data=await workspaceAPI(endpoint+'stage',{source:body,preview:result.preview,
          group_id:group.group_id,selection,verified:true,note:note.value.trim()});
        if(!live(n))return;
        if(start!==version||uploads!==JSON.stringify(uploadToken)){
          state.textContent='五单已变化，未替换。核对后可用原批次重试。';return;
        }
        install(data,n);
      } catch(e) {
        if(live(n)){
          ++sourceEpoch; original.textContent=''; sources.replaceChildren();
          state.textContent=e.message+' 请核对后重试。';
        }
      } finally { if(live(n)){saving=false;box.disabled=false;} }
    };
    groups.append(box);
  }
  preview.onclick=async()=>{
    if(!context||accountSwitchPending||saving)return;
    invalidate();
    const n=epoch;
    preview.disabled=true; state.textContent='正在预检…';
    try {
      const body=source(), result=await workspaceAPI(endpoint+'preview',body);
      if(!live(n))return;
      if(result.errors.length){
        state.textContent=result.errors.map(x=>'第 '+x.row+' 行 · '+x.field+' · '+x.reason).join('\n');return;
      }
      const pages=xs=>xs.join('、')||'无';
      state.textContent='候选 '+result.groups.length+' 组 · 已排除重复页 '+pages(result.duplicate_pages)+
        ' · 空白页 '+pages(result.blank_or_noise_pages)+' · 待人工判别 '+pages(result.unassigned_pages);
      for(const g of result.groups)groupCard(g,body,result,n);
    } catch(e){if(live(n))state.textContent=e.message;}
    finally{if(live(n))preview.disabled=false;}
  };
  document.addEventListener('sg:account-switch',e=>{if(e.detail.phase==='pending')clear();});
  window.IntakeUI={sync,clear};
})();
