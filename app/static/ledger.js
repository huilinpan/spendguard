const bookApi = '/api/ledger';
const bookHeader = '合同号,申请号,发票号,供应商,日期,状态,金额';
let bookToday = $('asOf').value;
$('bookTemplate').href = 'data:text/csv;charset=utf-8,' + encodeURIComponent('\ufeff' + bookHeader + '\r\n');
$('bookDate').value = $('bookDate').max = bookToday;
let currentBook = null, displayedBook = null, proposedBook = null, bookSeq = 0, bookView = 'current';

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

function currentReportLedgerReference() {
  const result = $('result');
  if (!result || !result.querySelector('.report-head')) return null;
  if ((result.dataset.reportMode || '') === 'sample') return null;
  // 只有真实企业账本报告建立了可比较的版本引用；无账本 v0、demo、sample 不参与版本失效，
  // 与 reportOutdatedAgainstKnownBook 的独立语义保持一致。
  if (result.dataset.ledgerTracked !== '1') return null;
  const raw = result.dataset.ledgerVersion;
  if (raw === undefined || raw === '') return null;
  const version = Number(raw);
  return Number.isInteger(version) && version >= 1 ? version : null;
}
function invalidateStaleReport(version) {
  // 只按“当前报告引用的账本版本”判断是否过期；不能仅因缓存从 v1 变为 v2 就清除已引用 v2 的新报告。
  const reference = currentReportLedgerReference();
  if (reference === null || !Number.isInteger(version)) return false;
  if (reference < version) { invalidate(); return true; }
  return false;
}
function noteReportBookVersion(version) {
  if (!Number.isInteger(version) || version < 1) return;
  currentBook = Math.max(currentBook === null ? 0 : currentBook, version);
  if (displayedBook && displayedBook.version < currentBook) {
    $('bookStatus').textContent = '账本已更新到 v' + currentBook + '，请刷新当前版';
  }
}

function resetLedgerForIdentityChange() {
  bookSeq++;
  currentBook = null;
  displayedBook = null;
  proposedBook = null;
  bookView = 'current';
  $('bookDraft').replaceChildren();
  $('bookSave').hidden = true;
  $('bookSave').disabled = false;
  $('bookRows').replaceChildren();
  $('bookMsg').textContent = '';
  $('bookMsg').className = 'note';
  $('bookStatus').textContent = '';
  $('bookVersion').value = '';
  $('bookFile').value = '';
  $('bookComplete').checked = false;
  $('bookDate').value = $('bookDate').max = $('asOf').value;
}
function reportOutdatedAgainstKnownBook(audit) {
  // 仅企业真实账本报告参与；sample/demo/模拟账本/无账本/历史归档不受此限制。
  if (!audit || audit.mode === 'sample' || audit.mode === 'demo') return null;
  const info = audit.ledger;
  if (!info || typeof info !== 'object' || info.demo || info.available === false) return null;
  if (!Number.isInteger(info.version) || info.version < 1 || !Number.isInteger(currentBook)) return null;
  return info.version < currentBook ? {version: info.version, latest: currentBook} : null;
}

async function readBook(historical=false) {
  clearPreview();
  const seq = bookSeq;
  const startEpoch = identityEpoch;
  const v = $('bookVersion').value;
  if (historical && !/^[1-9][0-9]*$/.test(v)) { bookMessage('请填写版本号',true); return {ok:false, error:Error('请填写版本号')}; }
  try {
    const data = await workspaceAPI(bookApi + (historical ? '?version='+v : ''));
    if (seq !== bookSeq || identityEpoch !== startEpoch) return {ok:false, cancelled:true};
    if (!historical) {
      const reported = data && Number.isInteger(data.version) ? data.version : null;
      const known = currentBook === null ? 0 : currentBook;
      if (reported !== null && reported < known) {
        // 当前版 GET 返回比已知最新更旧的快照：丢弃，不标为“当前 vN”，也不改写 currentBook。
        bookMessage('账本已更新到 v' + known + '，本次返回的是旧快照 v' + reported + '，已忽略；请刷新当前版。', true);
        if (!displayedBook || displayedBook.version < known) {
          displayedBook = null;
          if (bookView !== 'historical') {
            $('bookRows').replaceChildren();
            $('bookStatus').textContent = '请刷新当前版（已知最新 v' + known + '）';
          }
        }
        return {ok:false, stale:true, reported, known};
      }
      if (reported !== null) currentBook = Math.max(known, reported);
      invalidateStaleReport(currentBook === null ? 0 : currentBook);
      bookView = 'current';
      const available = Boolean(data && data.available);
      // 已查看的当前版“尚无账本 v0”是合法的首次建账起点；与未读/读取失败/历史视图区分。
      if (reported !== null && (available || reported === 0)) {
        displayedBook = {version: reported, data, empty: !available};
      } else {
        displayedBook = null;
      }
      $('bookStatus').textContent = available ? '当前 v'+data.version+' · '+data.as_of
        : (reported === 0 ? '尚无账本（v0，可首次导入）' : '未提供');
      $('bookRows').innerHTML = available ? bookTable(data, '当前 v'+data.version) :
        '<p>尚无账本，涉及历史记录的检查需人工复核。</p>';
      return {ok:true, data};
    } else {
      // 回看历史版本只切换当前视图，不污染 currentBook / 已展示的当前版快照。
      bookView = 'historical';
      $('bookRows').innerHTML = data.available ? bookTable(data, '回看 v'+data.version) :
        '<p>尚无账本，涉及历史记录的检查需人工复核。</p>';
      return {ok:true, historical:true, data};
    }
  } catch(e) {
    if (seq === bookSeq && identityEpoch === startEpoch) bookMessage(e.message,true);
    return {ok:false, error:e};
  }
}
$('book').ontoggle = () => { if ($('book').open) readBook(); };
$('bookRead').onclick = () => readBook();
$('bookHistory').onclick = () => readBook(true);

$('bookPreview').onclick = async () => {
  clearPreview();
  const seq = bookSeq;
  const startEpoch = identityEpoch;
  try {
    if (!displayedBook || bookView !== 'current') throw Error('请先刷新并查看当前版账本');
    if (currentBook !== null && displayedBook.version !== currentBook) {
      throw Error('账本已更新到 v' + currentBook + '，当前显示的是 v' + displayedBook.version +
        '；请先刷新当前版并重新核对');
    }
    const file = $('bookFile').files[0];
    if (!file || file.size > 1000000) throw Error('请选择不超过 1 MB 的 UTF-8 CSV');
    if (!$('bookComplete').checked) throw Error('请核实并勾选完整性声明');
    // 预览/保存始终基于用户实际查看并核对的当前账本快照版本，而不是仅取最大已知版本。
    const viewVersion = displayedBook.version;
    const csv_text = new TextDecoder('utf-8',{fatal:true}).decode(await file.arrayBuffer());
    if (identityEpoch !== startEpoch || seq !== bookSeq) return;
    // 读文件期间若报告把已知版本推进（或账本刷新改变了视图），在途预览必须作废，不能按旧版本发出。
    if (!displayedBook || bookView !== 'current' || displayedBook.version !== viewVersion
        || (currentBook !== null && displayedBook.version !== currentBook)) {
      throw Error('账本已更新到 v' + (currentBook === null ? '?' : currentBook) + '，当前显示的是 v' + viewVersion +
        '；请先刷新当前版并重新核对');
    }
    const body = {version: viewVersion, as_of:$('bookDate').value, complete:true, csv_text};
    const data = await workspaceAPI(bookApi+'/preview', body);
    if (identityEpoch !== startEpoch || seq !== bookSeq) return;
    // 收到预览响应后再复核一次：期间版本变化时不得显示可保存按钮。
    if (!displayedBook || bookView !== 'current' || displayedBook.version !== body.version
        || (currentBook !== null && displayedBook.version !== currentBook)) {
      bookMessage('账本版本已变化，请刷新当前版并重新校验后再预览/保存。', true);
      return;
    }
    proposedBook = body;
    const counts = data.preflight;
    const summary = counts ? ' · 新增 ' + counts.new + ' · 未变 ' + counts.unchanged + ' · 转已付 ' + counts.settled : '';
    $('bookDraft').innerHTML = bookTable(data,'待保存 · 尚未写入' + summary);
    $('bookSave').hidden = false;
  } catch(e) { if (seq === bookSeq && identityEpoch === startEpoch) bookMessage(e.message,true); }
};
$('bookSave').onclick = async () => {
  if (!proposedBook) return;
  if (!displayedBook || bookView !== 'current' || proposedBook.version !== displayedBook.version
      || (currentBook !== null && displayedBook.version !== currentBook)) {
    clearPreview();
    bookMessage('账本版本已变化，请刷新当前版并重新校验后再保存。', true);
    return;
  }
  if (!confirm('确认保存预览中的完整账本？已登记的申请不能直接删除或修改金额。')) return;
  const startEpoch = identityEpoch;
  $('bookSave').disabled = true;
  try {
    const data = await workspaceAPI(bookApi, proposedBook);
    if (identityEpoch !== startEpoch) return;
    const savedVersion = data && typeof data === 'object' && Number.isInteger(data.version) && data.version >= 1
      ? data.version : null;
    if (savedVersion === null) {
      // 保存可能已落库但响应缺合法版本：先作废旧预览，再刷新核对；不得让 readBook 清掉这条提示。
      proposedBook = null;
      $('bookDraft').replaceChildren();
      $('bookSave').hidden = true;
      const outcome = await readBook();
      if (identityEpoch !== startEpoch) return;
      if (outcome && outcome.error) {
        bookMessage('保存结果未知，请刷新账本核对；账本刷新失败：' + String(outcome.error.message || outcome.error) + '。', true);
      } else if (outcome && outcome.stale) {
        bookMessage('保存结果未知，请刷新账本核对；' + $('bookMsg').textContent, true);
      } else {
        bookMessage('保存结果未知，请刷新账本核对后再审核。', true);
      }
      return;
    }
    // 保存成功即单调推进已知版本；旧展示快照/旧预览立即失效。读刷新失败或返回旧 v1 时，
    // 不得把状态退回“当前 v1”，也不得让旧报告继续被渲染。
    currentBook = Math.max(currentBook === null ? 0 : currentBook, savedVersion);
    displayedBook = null;
    proposedBook = null;
    $('bookDraft').replaceChildren();
    $('bookSave').hidden = true;
    $('bookStatus').textContent = '账本已更新到 v' + currentBook + '，请刷新当前版';
    invalidateStaleReport(currentBook);
    const afterInvalidation = reportEpoch;
    $('bookFile').value = '';
    $('bookComplete').checked = false;
    const outcome = await readBook();
    if (identityEpoch !== startEpoch) return;
    if (reportEpoch !== afterInvalidation) return;
    if (outcome && outcome.error) {
      bookMessage('已保存 v' + savedVersion + '，请重新审核；账本刷新失败：' + String(outcome.error.message || outcome.error) + '。', true);
    } else if (outcome && outcome.stale) {
      bookMessage('已保存 v' + savedVersion + '，请重新审核；' + $('bookMsg').textContent, true);
    } else {
      bookMessage('已保存 v' + savedVersion + '，请重新审核。');
    }
  } catch(e) { if (identityEpoch === startEpoch) bookMessage(e.message,true); }
  finally { $('bookSave').disabled = false; }
};

function ledgerMarkup(audit) {
  const info = audit.ledger;
  if (!info || typeof info !== 'object') return '';
  const title = info.demo ? '模拟账本' : info.version ? '企业账本 v'+info.version : '历史账本';
  if (!info.available) return '<p class="note">'+esc(title)+' · 无可用的当日记录，需人工复核</p>';
  const items = [['合同总额','total'],['已付','paid'],['在途','in_flight'],['当前剩余','remaining'],
    ['本次申请','requested'],['计入本次后剩余','projected']];
  const reserve = audit.report_id && !info.demo && info.enough && audit.can_pay && info.as_of === bookToday;
  return '<section class="card"><h3>'+esc(title)+' · '+esc(info.as_of)+'</h3><p>合同 '+esc(info.contract)+
    ' · '+esc(info.count)+' 笔历史申请</p><div class="bookNumbers">'+items.map(([name,k])=>{
      const value = String(info[k] ?? '');
      return '<div>'+name+'<strong'+(value.startsWith('-')?' class="err"':'')+'>¥'+esc(value)+'</strong></div>';
    }).join('')+
    '</div><p class="note">预计余额按同一申请只计算一次。审核不会自动登记，也不会执行付款。</p>'+
    (reserve?'<button id="reserveBook" class="primary" data-report="'+esc(audit.report_id)+'">登记为在途</button><p class="note reserve-feedback" data-reserve-msg role="status" aria-live="polite" hidden></p>':'')+'</section>';
}
function reserveErrorText(err) {
  const raw = String(err && err.message ? err.message : err || '');
  const status = err && Number.isInteger(err.status) ? err.status : 0;
  if (status === 409) return '账本或报告状态已更新：请刷新账本并重新审核后再登记。' + (raw ? ' ' + raw : '');
  if (!status || status === 408 || status >= 500 || /响应格式异常/.test(raw)) {
    return '登记在途结果未知，请先核对账本最新状态，不要重复提交；确认后再试。' + (raw && !/响应格式异常/.test(raw) ? ' ' + raw : '');
  }
  return raw || '登记在途失败，请刷新账本并重新审核后再试。';
}
function validReserveResponse(data) {
  // 仅登记接口使用：成功必须是对象且带合法正版本号；{}/null/数组/缺版本/非法版本均视为结果未知。
  return Boolean(data) && typeof data === 'object' && !Array.isArray(data)
    && Number.isInteger(data.version) && data.version > 0
    && (data.available === undefined || data.available === true);
}
$('result').addEventListener('click', async e => {
  const button = e.target.closest && e.target.closest('#reserveBook');
  if (!button || !confirm('确认这笔申请已在途？将占用合同额度，并同步预占适用预算。登记后只能转为已付。此操作不会发起付款。')) return;
  const startEpoch = identityEpoch;
  const root = button.closest('#result');
  const stillCurrent = () => Boolean(root && root.contains(button) && button.isConnected);
  const feedback = button.closest('.card') && button.closest('.card').querySelector('[data-reserve-msg]');
  if (feedback) {
    feedback.hidden = false;
    feedback.className = 'note reserve-feedback';
    feedback.textContent = '正在登记在途…';
  }
  button.disabled = true;
  try {
    const data = await workspaceAPI(bookApi+'/reserve/'+button.dataset.report,{});
    if (identityEpoch !== startEpoch) return;
    const wasCurrent = stillCurrent();
    if (!validReserveResponse(data)) {
      // 验证发生在清除报告、显示成功或刷新账本之前；保留报告，不自动重发。
      if (!wasCurrent) return;
      const text = '登记结果未知，请先核对最新账本，不要重复提交。';
      if (feedback) {
        feedback.hidden = false;
        feedback.className = 'note reserve-feedback err';
        feedback.textContent = text;
      }
      setMsg(text, true);
      button.disabled = false;
      return;
    }
    // 成功响应先单调推进已知版本（即使原按钮已随旧报告脱离 DOM），再按当前报告的真实账本引用
    // 决定是否失效报告；同版或更新报告保留。旧 DOM 归属只影响提示，不得让旧版本停留在“当前”。
    const previousBook = currentBook;
    currentBook = Math.max(currentBook === null ? 0 : currentBook, data.version);
    if (displayedBook && displayedBook.version < currentBook) {
      $('bookStatus').textContent = '账本已更新到 v' + currentBook + '，请刷新当前版';
    } else if (previousBook === null || previousBook < currentBook) {
      $('bookStatus').textContent = '账本已更新到 v' + currentBook + '，请刷新当前版';
    }
    invalidateStaleReport(currentBook);
    const afterInvalidation = reportEpoch;
    if ($('book').open) await readBook();
    if (identityEpoch !== startEpoch) return;
    // 刷新期间若已生成/切换新报告或开始新上传，旧登记操作不得再写入提示。
    if (reportEpoch !== afterInvalidation) return;
    if (wasCurrent) setMsg('已登记在途，账本 v'+data.version+'。可在企业付款账本查看。');
  } catch(err) {
    if (identityEpoch !== startEpoch || !stillCurrent()) return;
    const text = reserveErrorText(err);
    if (feedback) {
      feedback.hidden = false;
      feedback.className = 'note reserve-feedback err';
      feedback.textContent = text;
    }
    setMsg(text, true);
    button.disabled = false;
  }
});
