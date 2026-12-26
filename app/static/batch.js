'use strict';
// File names only suggest a category. Ambiguous names always require a choice.
function suggestPaper(name) {
  const stem = name.toLowerCase().replace(/\.[^.]+$/, '');
  const matches = TYPE_RULES.filter(([, keys]) => keys.some(key =>
    /[^a-z_]/.test(key) ? stem.includes(key) :
      new RegExp('(^|[^a-z])' + key + '([^a-z]|$)').test(stem)));
  return matches.length === 1 ? matches[0][0] : '';
}

function enableBatchImport() {
  const queue = [];
  const panel = $('localImport'), picker = $('localFiles'), drop = $('batchDrop');
  const list = $('batchList'), hint = $('batchHint'), error = $('batchError');
  const submit = $('importFiles'), clear = $('clearFiles');
  const bar = document.querySelector('.wb-actionbar'), docs = document.querySelector('.wb-docs');
  let busy = false;
  panel.hidden = false;
  $('startCard').hidden = docs.hidden = bar.hidden = true;
  $('sample').disabled = true;
  $('demoHistory').value = 'missing';
  $('stepConfirm').lastElementChild.textContent = '上传与确认';
  $('stepInvestigate').hidden = true;
  $('sampleLink').onclick = event => {
    if ((queue.length || DOCS.contract) && !confirm('切换到示例将清空本次上传和修改，继续吗？')) event.preventDefault();
  };
  const show = () => {
    const missing = [], repeated = [];
    for (const [type, label] of TYPES) {
      const count = queue.filter(x => x.type === type).length;
      if (!count) missing.push(label);
      if (count > 1) repeated.push(label);
    }
    const unknown = queue.some(x => !x.type);
    const issues = [];
    if (unknown) issues.push('请为未分类的文件选择类型');
    if (repeated.length) issues.push('重复的类型有' + repeated.join('、'));
    if (missing.length) issues.push('还缺' + missing.join('、'));
    hint.textContent = busy ? '正在导入示例，请稍候…' : queue.length ?
      issues.join('。') || '五份已齐，请核对文件分类后导入。' : '尚未选择文件，每类单据各需一份。';
    $('queueCount').textContent = queue.length + ' / 5 份';
    $('pickFiles').textContent = queue.length ? '继续添加文件' : '选择多个文件';
    clear.hidden = !queue.length;
    clear.disabled = busy;
    picker.disabled = $('pickFiles').disabled = busy || queue.length >= 5;
    submit.disabled = busy || issues.length > 0;
    submit.textContent = busy ? '正在导入…' : '导入并核对';
    list.replaceChildren(...queue.map(({file, type}, i) => {
      const row = document.createElement('div');
      const name = document.createElement('span');
      name.textContent = file.name;
      const select = document.createElement('select');
      select.setAttribute('aria-label', file.name + ' 的单据类型');
      select.add(new Option('请选择类型', ''));
      for (const [key, label] of TYPES) select.add(new Option(label, key));
      select.value = type;
      select.setAttribute('aria-invalid', String(!type || queue.filter(x => x.type === type).length > 1));
      select.onchange = () => {
        queue[i].type = select.value;
        error.textContent = '';
        show();
        list.children[i].querySelector('select').focus();
      };
      const remove = document.createElement('button');
      remove.textContent = '移除';
      remove.setAttribute('aria-label', '移除' + file.name);
      remove.onclick = () => {
        queue.splice(i, 1);
        error.textContent = '';
        show();
        (list.children[i]?.querySelector('button') || $('pickFiles')).focus();
      };
      select.disabled = remove.disabled = busy;
      row.append(name, select, remove);
      return row;
    }));
  };
  function add(files) {
    if (busy || panel.hidden || !files.length) return;
    error.textContent = '';
    if (queue.length + files.length > 5) {
      error.textContent = '一次最多五份。本次选择未加入，请先移除多余的文件。';
      return;
    }
    const problems = [];
    for (const file of files) {
      if (!/\.(txt|pdf|docx|png|jpe?g)$/i.test(file.name)) problems.push(file.name + ' 格式不支持，请先解压压缩包或更换格式');
      else if (!file.size || file.size > 3 * 1024 * 1024) problems.push(file.name + ' 为空或超过 3 MB');
      else if (file.name.length > 180) problems.push('文件名过长，请缩短至 180 字以内');
      else queue.push({file, type: suggestPaper(file.name)});
    }
    if (problems.length) error.textContent = '未加入的文件 · ' + problems.join('。');
    show();
    if (queue.length === 5) {
      const invalid = queue.findIndex(x => !x.type || queue.filter(y => y.type === x.type).length > 1);
      (invalid < 0 ? submit : list.children[invalid].querySelector('select')).focus();
    }
    if (problems.length) error.scrollIntoView({block:'center'});
    else if (queue.length && queue.length < 5) drop.scrollIntoView({block:'start'});
    else if (queue.length === 5 && !submit.disabled) submit.scrollIntoView({block:'nearest'});
  }
  $('pickFiles').onclick = () => picker.click();
  picker.onchange = () => { add(Array.from(picker.files)); picker.value = ''; };
  clear.onclick = () => {
    if (busy || !queue.length || !confirm('清空已选择的 ' + queue.length + ' 份文件？原文件不会被删除。')) return;
    queue.length = 0;
    error.textContent = '';
    show();
    $('pickFiles').focus();
  };
  for (const type of ['dragover', 'drop']) {
    window.addEventListener(type, event => {
      if (event.dataTransfer?.types.includes('Files')) event.preventDefault();
    });
  }
  drop.ondragover = event => { event.preventDefault(); if (!busy) drop.classList.add('drag'); };
  drop.ondragleave = () => drop.classList.remove('drag');
  drop.ondrop = event => {
    event.preventDefault();
    drop.classList.remove('drag');
    add(Array.from(event.dataTransfer.files));
  };
  submit.onclick = async () => {
    if (busy || submit.disabled || panel.hidden) return;
    busy = true;
    error.textContent = '';
    show();
    try {
      const files = await Promise.all(queue.map(async ({file, type}) => ({
        doc_type: type, filename: file.name, content_b64: await fileToBase64(file)
      })));
      const response = await fetch('/api/preview/batch', {
        method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({files})
      });
      const data = await response.json();
      if (!response.ok) throw Error(data.error || '请检查文件格式和分类。');
      if (!TYPES.every(([type]) => {
        const doc = data.documents?.[type];
        return validExtractPayload(doc) && doc.doc_type === type && doc.draft?.fields.length &&
          ['manual', 'template'].includes(doc.provider);
      })) throw Error('返回的单据不完整，请重新导入。');
      let filled = 0;
      for (const [type] of TYPES) {
        const draft = data.documents[type];
        DOCS[type] = {sid: draft.session_id, confirmed: false, edit: 0};
        renderFields(type, draft);
        if (draft.provider === 'template') filled++;
      }
      const terms = data.documents.contract.terms;
      if (terms === '验收后全额') $('terms').value = terms;
      else if (terms) {
        $('terms').value = 'custom';
        $('termsJson').hidden = false;
        $('termsJson').value = terms;
      }
      queue.length = 0;
      panel.hidden = true;
      docs.hidden = bar.hidden = false;
      $('sampleDate').hidden = false;
      $('docsTitle').textContent = '已导入 5 份 · ' + filled + ' 份按模板预填';
      docs.querySelector('.wb-section-head .note').textContent = '请逐份核对并确认。未接入历史账本，已付和在途金额需另行核实。';
      $('reset').textContent = '重新上传';
      updateStates();
      $('docsTitle').tabIndex = -1;
      $('docsTitle').focus({preventScroll:true});
      $('docsTitle').scrollIntoView({block:'start'});
    } catch (err) {
      error.textContent = '导入未完成。' + (err.message || '请检查文件是否仍可读取。') + ' 清单已保留，可移除后补选。';
      error.tabIndex = -1;
      error.focus();
    } finally {
      busy = false;
      show();
    }
  };
  show();
}
