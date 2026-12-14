const bookApi = '/api/ledger';
const bookHeader = '合同号,申请号,发票号,供应商,日期,状态,金额';
const bookToday = new Date().toISOString().slice(0,10);
$('bookTemplate').href = 'data:text/csv;charset=utf-8,' + encodeURIComponent('\ufeff' + bookHeader + '\r\n');
$('bookDate').value = $('bookDate').max = bookToday;
let currentBook = null, proposedBook = null, bookSeq = 0;

function bookTable(data, label) {
  return '<h3>' + esc(label) + '</h3>' +
    '<p>截至 ' + esc(data.as_of) + ' · ' + data.rows.length + ' 笔 · 已付 ¥' + esc(data.paid) +
    ' · 在途 ¥' + esc(data.in_flight) + '</p>' +
    (data.rows.length ? '<div class="bookTable"><table><thead><tr>' +
    bookHeader.split(',').map(s=>'<th>'+s+'</th>').join('') + '</tr></thead><tbody>' +
    data.rows.map(row=>'<tr>'+row.map(v=>'<td>'+esc(v)+'</td>').join('')+'</tr>').join('') +
    '</tbody></table></div>' : '<p>已核实为空，确认没有已付和在途记录。</p>');
}

function bookMessage(text, error=false) {
  $('bookMsg').className = error ? 'err' : 'note';
  $('bookMsg').textContent = text;
}
function clearPreview() {
  bookSeq++;
  proposedBook = null;
  $('bookDraft').replaceChildren();
  $('bookSave').hidden = true;
  bookMessage('');
}
for (const id of ['bookDate','bookComplete','bookFile']) $(id).onchange = clearPreview;

async function readBook(historical=false) {
  clearPreview();
  const seq = bookSeq;
  const v = $('bookVersion').value;
  if (historical && !/^[1-9][0-9]*$/.test(v)) return bookMessage('请填写版本号',true);
  try {
    const data = await workspaceAPI(bookApi + (historical ? '?version='+v : ''));
    if (seq !== bookSeq) return;
    if (!historical) {
      if (currentBook !== null && currentBook !== data.version) invalidate();
      currentBook = data.version;
      $('bookStatus').textContent = data.available ? '当前 v'+data.version+' · '+data.as_of : '未提供';
    }
    $('bookRows').innerHTML = data.available ? bookTable(data, (historical?'回看 v':'当前 v')+data.version) :
      '<p>尚无账本，涉及历史记录的检查需人工复核。</p>';
  } catch(e) { bookMessage(e.message,true); }
}
$('book').ontoggle = () => { if ($('book').open) readBook(); };
$('bookRead').onclick = () => readBook();
$('bookHistory').onclick = () => readBook(true);

$('bookPreview').onclick = async () => {
  clearPreview();
  const seq = bookSeq;
  try {
    if (currentBook === null) throw Error('请先刷新当前版');
    const file = $('bookFile').files[0];
    if (!file || file.size > 1000000) throw Error('请选择不超过 1 MB 的 UTF-8 CSV');
    if (!$('bookComplete').checked) throw Error('请核实并勾选完整性声明');
    const body = {version: currentBook, as_of:$('bookDate').value, complete:true,
      csv_text:new TextDecoder('utf-8',{fatal:true}).decode(await file.arrayBuffer())};
    const data = await workspaceAPI(bookApi+'/preview', body);
    if (seq !== bookSeq) return;
    proposedBook = body;
    $('bookDraft').innerHTML = bookTable(data,'待保存 · 尚未写入');
    $('bookSave').hidden = false;
  } catch(e) { if (seq === bookSeq) bookMessage(e.message,true); }
};
$('bookSave').onclick = async () => {
  if (!proposedBook || !confirm('确认保存预览中的完整账本？已登记的申请不能直接删除或修改金额。')) return;
  $('bookSave').disabled = true;
  try {
    const data = await workspaceAPI(bookApi, proposedBook);
    invalidate();
    $('bookFile').value = '';
    $('bookComplete').checked = false;
    await readBook();
    bookMessage('已保存 v'+data.version+'，请重新审核。');
  } catch(e) { bookMessage(e.message,true); }
  finally { $('bookSave').disabled = false; }
};

function ledgerMarkup(audit) {
  const info = audit.ledger;
  if (!info) return '';
  const title = info.demo ? '模拟账本' : info.version ? '企业账本 v'+info.version : '历史账本';
  if (!info.available) return '<p class="note">'+title+' · 无可用的当日记录，需人工复核</p>';
  const items = [['合同总额','total'],['已付','paid'],['在途','in_flight'],['当前剩余','remaining'],
    ['本次申请','requested'],['计入本次后剩余','projected']];
  const reserve = audit.report_id && !info.demo && info.enough && audit.can_pay && info.as_of === bookToday;
  return '<section class="card"><h3>'+title+' · '+esc(info.as_of)+'</h3><p>合同 '+esc(info.contract)+
    ' · '+info.count+' 笔历史申请</p><div class="bookNumbers">'+items.map(([name,k])=>
    '<div>'+name+'<strong'+(info[k].startsWith('-')?' class="err"':'')+'>¥'+esc(info[k])+'</strong></div>').join('')+
    '</div><p class="note">预计余额按同一申请只计算一次。审核不会自动登记，也不会执行付款。</p>'+
    (reserve?'<button id="reserveBook" class="primary" data-report="'+esc(audit.report_id)+'">登记为在途</button>':'')+'</section>';
}
$('result').addEventListener('click', async e => {
  if (e.target.id !== 'reserveBook' || !confirm('确认这笔申请已在途？将占用合同额度，之后只能转为已付。此操作不会发起付款。')) return;
  e.target.disabled = true;
  try {
    const data = await workspaceAPI(bookApi+'/reserve/'+e.target.dataset.report,{});
    invalidate();
    if ($('book').open) await readBook();
    setMsg('已登记在途，账本 v'+data.version+'。可在企业付款账本查看。');
  } catch(err) { setMsg(err.message,true); e.target.disabled=false; }
});
