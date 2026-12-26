/* SpendGuard 智能调查工作台（A08 返修）
 * - 真实 SSE + 真实后端契约；不渲染模型 HTML/Markdown；不落本地存储；
 * - 报告/账户/模式切换时：中止旧请求、清理表单与授权、丢弃迟到回调；
 * - 回放只读隔离：不展示在线表单/重试/合同/旧问题，不调用调查 API；
 * - SSE 连续断流降级为每 3 秒查询；终态后停止一切自动请求（仅一次有界补尾）；
 * - 追问/补件受理后自动选中新轮次；用户手动回看旧轮后刷新尊重选择；
 * - 终态提供“新建调查”与历史调查切换，不要求刷新或改 DOM。
 */
(function () {
  'use strict';
  const API = '/api/investigations';
  const REPLAY_URL = '/replay/investigation-replay.json';
  const $ = (id) => document.getElementById(id);
  const TERMINAL = new Set(['completed', 'waiting_input', 'degraded', 'failed', 'cancelled']);
  const TOOL_LABELS = {
    inspect_report: '读取审核报告', read_field: '读取单据确认值', lookup_ledger: '查询企业账本',
    trace_payment: '核实相关付款记录', search_contract: '检索合同条款', fetch_clause: '回查合同原文',
  };
  const CLAIM_LABELS = {
    finding: '已核实事实', contract_quote: '合同原文引用', payment_status: '付款状态',
    balance: '额度核对', coverage_gap: '材料缺口',
  };
  const EVIDENCE_LABELS = {
    contract: '合同条款', quota: '账本额度', payment: '付款记录', finding: '审核发现',
    gap: '材料缺口', verdict: '审核结论', ledger: '账本', report: '审核报告',
  };
  const GAP_LABELS = {
    ledger_unavailable: '企业账本未接入或版本不可用，无法核实历史付款',
    contract_source: '缺少可核实的合同原件',
    not_found: '已读范围内未找到相关材料或记录',
    unread_scope: '合同存在未读取页，无法确认完整履约条件',
    contract_unverified: '合同原件与归档不一致或无法验证',
    budget_exhausted: '本轮预算已耗尽，未能完成后续核实',
  };
  const STATUS_LABELS = {
    queued: '排队中', running: '调查中', completed: '已完成', waiting_input: '等待补充材料',
    degraded: '已降级', failed: '失败', cancelled: '已取消',
  };
  const EVENT_LABELS = {
    queued: '排队等待', started: '开始调查', tool_started: '调用工具', tool_finished: '工具完成',
    completed: '调查完成', waiting_input: '等待补充材料', degraded: '调查降级', failed: '调查失败',
    cancelled: '已取消', budget_exhausted: '预算已耗尽',
  };
  const QUICK_QUESTIONS = [
    '这张发票是否存在重复付款风险？', '当前付款申请是否符合合同约定？',
    '这笔付款目前还缺少哪些关键证据？', '企业账本中是否存在关联的在途申请？',
  ];
  const state = {
    epoch: 0, mode: 'online', capabilities: null, providerLabel: '',
    allReports: [], reports: [], runs: [], reportId: '', reportLabel: '', reportAsOf: '',
    runId: '', selectedRunId: '', detail: null, events: [], cursor: 0,
    selectedTurn: null, userSelectedTurn: null, composing: false,
    reportLoading: false, accountSnapshot: null, accountSwitchRequestId: 0,
    invalidatedReportCleared: false,
    streamController: null, actionController: null, reconnectTimer: null, pollTimer: null,
    dropCount: 0, polling: false, pollInFlight: false, pollTick: null,
    pending: {}, lastFailed: null, busy: false,
    replay: null, replayScenario: null, drawerTrigger: null, eventsEpoch: 0,
    detailSeq: 0, drawerRef: '', pendingFocusRef: '',
  };

  // ---------------------------------------------------------------- DOM helpers
  function node(tag, attrs, ...children) {
    const el = document.createElement(tag);
    if (attrs) {
      for (const [key, value] of Object.entries(attrs)) {
        if (value === null || value === undefined || value === false) continue;
        if (key === 'class') el.className = value;
        else if (key === 'text') el.textContent = value;
        else if (key.startsWith('on') && typeof value === 'function') el.addEventListener(key.slice(2), value);
        else if (key === 'dataset') Object.assign(el.dataset, value);
        else el.setAttribute(key, value === true ? '' : String(value));
      }
    }
    for (const child of children.flat()) {
      if (child === null || child === undefined || child === false) continue;
      el.append(child instanceof Node ? child : document.createTextNode(String(child)));
    }
    return el;
  }
  function clear(el) { if (el) while (el.firstChild) el.removeChild(el.firstChild); return el; }
  function setText(id, text) { const el = $(id); if (el) el.textContent = text; }
  function toolLabel(name) { return TOOL_LABELS[name] || name || '未知工具'; }
  function claimLabel(kind) { return CLAIM_LABELS[kind] || kind || '结论'; }
  function evidenceLabel(kind) { return EVIDENCE_LABELS[kind] || kind || '证据'; }
  function gapLabel(code) { return GAP_LABELS[code] || code || '材料不足'; }
  function activeTurn() {
    if (!state.detail || !state.detail.turns.length) return null;
    return state.detail.turns[state.detail.turns.length - 1];
  }
  function isTerminal(turn) { return Boolean(turn && TERMINAL.has(turn.status)); }
  function randomKey() {
    if (window.crypto && crypto.getRandomValues) {
      const bytes = new Uint8Array(16);
      crypto.getRandomValues(bytes);
      return Array.from(bytes, b => b.toString(16).padStart(2, '0')).join('');
    }
    return 'k-' + Date.now().toString(36) + '-' + Math.random().toString(36).slice(2, 12);
  }
  async function digest(text) {
    try {
      if (window.crypto && crypto.subtle) {
        const data = new TextEncoder().encode(text);
        const hash = await crypto.subtle.digest('SHA-256', data);
        return Array.from(new Uint8Array(hash), b => b.toString(16).padStart(2, '0')).join('');
      }
    } catch (_) { /* non-secure context fallback */ }
    return String(text).length + ':' + String(text).slice(0, 64);
  }
  async function fileFingerprint(file) {
    if (!file) return '';
    const buffer = await file.arrayBuffer();
    try {
      if (window.crypto && crypto.subtle) {
        const hash = await crypto.subtle.digest('SHA-256', new Uint8Array(buffer));
        return Array.from(new Uint8Array(hash), b => b.toString(16).padStart(2, '0')).join('');
      }
    } catch (_) { /* fallback */ }
    return file.name + ':' + file.size + ':' + file.lastModified;
  }
  async function bytesBase64(arrayBuffer) {
    const bytes = new Uint8Array(arrayBuffer);
    let binary = '';
    const step = 0x8000;
    for (let i = 0; i < bytes.length; i += step) {
      binary += String.fromCharCode.apply(null, bytes.subarray(i, i + step));
    }
    return btoa(binary);
  }
  function friendlyError(error) {
    const status = error && error.status;
    if (!status) return '网络连接中断或请求超时。未确认是否送达；如为创建/追问/补件，可点击“重试原请求”沿用同一幂等键，不会重复创建。';
    if (status === 400) return error.message || '请求格式有误，请检查输入。';
    if (status === 401) return '登录已失效，请重新登录后再继续。';
    if (status === 403) return '当前为访客或无权访问该调查；请使用企业账户登录。';
    if (status === 404) return '调查不存在、已过期，或不属于当前企业。';
    if (status === 409) return error.message || '当前状态冲突（期望轮次不一致、材料不一致或幂等键已用于不同请求）。';
    if (status === 413) return '附件超过 15 MiB 上限。';
    if (status === 429) return '预算不足：请求未受理。请等待额度恢复或联系管理员。';
    if (status === 503) return '调查服务未启用（当前未配置模型或服务未启动）。';
    return error.message || '请求失败，请稍后重试。';
  }
  async function api(path, options = {}) {
    let response;
    try {
      response = await fetch(path, { credentials: 'same-origin', ...options });
    } catch (err) {
      if (err && err.name === 'AbortError') { const abort = new Error('aborted'); abort.aborted = true; throw abort; }
      const failure = new Error('network');
      failure.network = true;
      throw failure;
    }
    let data = null;
    try { data = await response.json(); } catch (_) { data = null; }
    if (!response.ok) {
      const failure = new Error((data && data.error) || '请求失败');
      failure.status = response.status;
      throw failure;
    }
    return data;
  }

  // ---------------------------------------------------------------- 清理与模式切换
  function abortActions() {
    if (state.actionController) {
      try { state.actionController.abort(); } catch (_) { /* ignore */ }
      state.actionController = null;
    }
  }
  function stopStream() {
    if (state.streamController) {
      try { state.streamController.abort(); } catch (_) { /* ignore */ }
      state.streamController = null;
    }
    if (state.reconnectTimer) { clearTimeout(state.reconnectTimer); state.reconnectTimer = null; }
  }
  function stopPolling() {
    if (state.pollTimer) { clearTimeout(state.pollTimer); state.pollTimer = null; }
    state.polling = false;
    state.pollTick = null;
  }
  function stopSubscriptions() {
    stopStream();
    stopPolling();
    state.dropCount = 0;
  }
  function resetForms() {
    abortActions();
    const set = (id, value) => { const el = $(id); if (el) el.value = value; };
    set('invQuestion', ''); set('invFollowupText', '');
    for (const id of ['invConsent', 'invFollowupConsent', 'invSourceConsent']) {
      const box = $(id); if (box) box.checked = false;
    }
    for (const id of ['invSource', 'invSourceResume']) {
      const input = $(id); if (input) { try { input.value = ''; } catch (_) { /* ignore */ } }
    }
    setText('invSourceName', ''); setText('invSourceResumeName', '');
    setText('invMsg', ''); setText('invSourceMsg', ''); setText('invFollowupMsg', '');
    state.pending = {};
    state.lastFailed = null;
  }
  function resetReportView() {
    state.epoch += 1;
    stopSubscriptions();
    abortActions();
    resetForms();
    state.runId = ''; state.selectedRunId = ''; state.runs = []; state.detail = null;
    state.reportAsOf = '';
    state.detailSeq += 1;
    state.pendingFocusRef = '';
    state.events = []; state.cursor = 0; state.selectedTurn = null; state.userSelectedTurn = null;
    state.composing = false; state.busy = false; state.dropCount = 0; state.reportLoading = false;
    closeDrawerSilently();
  }
  function closeDrawerSilently() {
    const dialog = $('invDrawer');
    if (dialog && dialog.open) dialog.close();
  }
  function beginAction() {
    abortActions();
    state.actionController = new AbortController();
    return state.actionController.signal;
  }
  function contextChanged(epoch) { return epoch !== state.epoch; }
  function handleActionError(err, entry, fingerprint, op) {
    if (err && (err.aborted || err.name === 'AbortError')) return;
    setMessage(friendlyError(err));
    if (entry && (err.network || err.status === 429 || err.status >= 500)) showRetry(entry);
    else if (fingerprint) clearPending(op, fingerprint);
  }

  // ---------------------------------------------------------------- 上下文 / 报告 / 运行列表
  async function loadWorkspace() {
    const myEpoch = state.epoch;
    try {
      const info = await api(document.body.dataset.preview ? '/api/preview/workspace' : '/api/workspace');
      if (contextChanged(myEpoch)) return;
      state.capabilities = info.capabilities || {};
      state.providerLabel = info.provider_label || '';
      state.allReports = info.reports || [];
      state.reports = state.allReports.filter(row => row.mode === 'uploaded');
      renderMode();
      renderReportPicker();
      if (!state.reportId && state.reports.length && !state.invalidatedReportCleared) {
        const latest = state.reports[0];
        await openReport(latest.id, latest.case_id || latest.id);
      } else {
        renderAll();
      }
    } catch (err) {
      if (contextChanged(myEpoch)) return;
      setMessage('无法读取工作区状态：' + friendlyError(err));
      renderMode();
    }
  }
  function renderMode() {
    const badge = $('invMode');
    if (!badge) return;
    const online = Boolean(state.capabilities && state.capabilities.investigation);
    let text = '模型未启用';
    if (state.mode === 'replay') text = '已录制，仅供演示';
    else if (online && state.providerLabel === 'scripted-offline') text = '本地脚本模型（离线）';
    else if (online && state.providerLabel && state.providerLabel !== 'disabled') text = '在线模型';
    badge.textContent = text;
    badge.className = 'inv-badge' + (state.mode === 'replay' ? ' rec' : online ? ' ok' : ' muted');
  }
  function renderReportPicker() {
    const select = $('invReportSelect');
    if (!select) return;
    clear(select);
    if (!state.reports.length) {
      select.append(node('option', { value: '' }, '暂无可调查的上传报告'));
      select.disabled = true;
      return;
    }
    select.disabled = state.busy || state.mode === 'replay';
    for (const row of state.reports) {
      const label = (row.case_id || row.id) + ' · ' + new Date(row.created).toLocaleString('zh-CN');
      const option = node('option', { value: row.id }, label);
      if (row.id === state.reportId) option.selected = true;
      select.append(option);
    }
  }
  function renderRunPicker() {
    const select = $('invRunSelect');
    if (!select) return;
    clear(select);
    if (state.reportLoading) {
      select.append(node('option', { value: '' }, '正在加载调查记录…'));
      select.disabled = true;
      return;
    }
    if (!state.runs.length) {
      select.append(node('option', { value: '' }, '暂无调查记录'));
      select.disabled = true;
      return;
    }
    select.disabled = state.busy || state.mode === 'replay';
    if (state.composing && !state.runId && !state.selectedRunId) {
      select.append(node('option', { value: '', disabled: true, selected: true }, '新建调查中 · 选择历史记录可返回'));
    }
    for (const run of state.runs) {
      const label = new Date(run.created * 1000).toLocaleString('zh-CN') + ' · ' +
        (STATUS_LABELS[run.status] || run.status) + ' · 第 ' + (run.turn || 1) + ' 轮';
      const option = node('option', { value: run.id }, label);
      if (run.id === (state.runId || state.selectedRunId)) option.selected = true;
      select.append(option);
    }
  }
  async function fetchRuns(reportId, myEpoch) {
    const listed = await api(API + '?report_id=' + encodeURIComponent(reportId));
    if (contextChanged(myEpoch)) return null;
    state.runs = listed.runs || [];
    renderRunPicker();
    return state.runs;
  }
  function refreshRunsQuietly(myEpoch) {
    if (!state.reportId || state.mode !== 'online') return;
    fetchRuns(state.reportId, myEpoch).catch(() => { /* 列表刷新失败不影响当前详情 */ });
  }
  async function openReport(reportId, label) {
    const eligible = state.reports.find(row => row.id === reportId);
    if (!eligible) {
      resetReportView();
      state.reportId = ''; state.reportLabel = '';
      renderAll();
      return;
    }
    state.invalidatedReportCleared = false;
    resetReportView();
    state.reportId = reportId;
    state.reportLabel = label || eligible.case_id || reportId;
    state.reportAsOf = eligible.as_of || '';
    state.selectedRunId = '';
    state.mode = 'online'; state.replayScenario = null;
    state.reportLoading = true;
    setMessage('正在加载该报告的调查记录…');
    renderMode(); renderReportPicker(); renderRunPicker();
    // 切换报告后立即清空上一份报告的任务、结论、证据、进度、历史与用量，
    // 不等待网络返回；加载期间不开放创建/取消/追问等旧操作。
    renderAll();
    const myEpoch = state.epoch;
    if (!(state.capabilities && state.capabilities.investigation)) {
      state.reportLoading = false; setMessage(''); renderAll(); return;
    }
    try {
      const runs = await fetchRuns(reportId, myEpoch);
      if (runs === null) return;
      if (runs.length) {
        state.selectedRunId = runs[0].id;
        await loadRun(runs[0].id, { after: 0, resetEvents: true });
        if (contextChanged(myEpoch)) return;
        state.reportLoading = false;
        setMessage('');
        renderAll();
      } else {
        state.reportLoading = false;
        setMessage('');
        renderAll();
      }
    } catch (err) {
      if (contextChanged(myEpoch)) return;
      state.reportLoading = false;
      setMessage('无法读取该报告的历史调查：' + friendlyError(err));
      renderAll();
    }
  }
  function enterNewInvestigation() {
    if (state.mode !== 'online') return;
    state.epoch += 1;
    stopSubscriptions();
    abortActions();
    resetForms();
    state.runId = ''; state.selectedRunId = ''; state.detail = null;
    state.events = []; state.cursor = 0; state.selectedTurn = null; state.userSelectedTurn = null;
    state.composing = true; state.busy = false; state.reportLoading = false;
    closeDrawerSilently();
    renderAll();
    if ($('invQuestion')) $('invQuestion').focus();
  }
  async function selectRun(runId) {
    if (!runId || state.busy || state.mode !== 'online') return;
    state.epoch += 1;
    stopSubscriptions();
    abortActions();
    resetForms();
    state.composing = false;
    state.selectedRunId = runId;
    state.runId = ''; state.detail = null; state.events = []; state.cursor = 0;
    state.selectedTurn = null; state.userSelectedTurn = null;
    state.reportLoading = true;
    setMessage('正在加载调查详情…');
    renderAll();
    const myEpoch = state.epoch;
    try {
      await loadRun(runId, { after: 0, resetEvents: true });
      if (!contextChanged(myEpoch)) renderRunPicker();
    } catch (err) {
      if (contextChanged(myEpoch)) return;
      state.reportLoading = false;
      setMessage(friendlyError(err));
      renderAll();
    }
  }

  // ---------------------------------------------------------------- 运行详情 / SSE
  async function loadRun(runId, options = {}) {
    const myEpoch = state.epoch;
    const seq = ++state.detailSeq;
    const detail = await api(API + '/' + encodeURIComponent(runId));
    if (contextChanged(myEpoch) || seq !== state.detailSeq) return;
    state.runId = runId;
    state.selectedRunId = runId;
    state.detail = detail;
    state.reportLoading = false;
    if (options.resetEvents !== false) {
      state.events = []; state.cursor = 0; state.dropCount = 0;
    }
    state.userSelectedTurn = null;
    state.selectedTurn = detail.turn || null;
    state.composing = false;
    renderAll();
    connectStream(runId, options.after !== undefined ? options.after : 0);
  }
  async function refreshRun(runId, myEpoch) {
    const seq = ++state.detailSeq;
    const detail = await api(API + '/' + encodeURIComponent(runId));
    if (contextChanged(myEpoch) || seq !== state.detailSeq) return null;
    state.detail = detail;
    if (state.userSelectedTurn !== null && detail.turns.some(t => t.turn === state.userSelectedTurn)) {
      state.selectedTurn = state.userSelectedTurn;
    } else if (state.selectedTurn === null || !detail.turns.some(t => t.turn === state.selectedTurn)) {
      state.selectedTurn = detail.turn;
    }
    renderAll();
    return detail;
  }
  function parseSseChunk(text) {
    let id = null, event = 'message', data = '';
    for (const line of text.split('\n')) {
      if (!line || line.startsWith(':')) continue;
      if (line.startsWith('id:')) id = Number(line.slice(3).trim());
      else if (line.startsWith('event:')) event = line.slice(6).trim();
      else if (line.startsWith('data:')) data += line.slice(5).trim();
    }
    if (id === null || !Number.isFinite(id)) return null;
    let payload = {};
    try { payload = data ? JSON.parse(data) : {}; } catch (_) { payload = {}; }
    return { id, event, payload };
  }
  function applyEvent(runId, myEpoch, ev) {
    if (ev.id <= state.cursor) return;
    state.cursor = ev.id;
    state.events.push(ev);
    if (TERMINAL.has(ev.event)) {
      // 不乐观改写状态：终态事件到达后由流结束路径拉取详情，保证"状态、结论、证据"
      // 与后端一致地一起出现（避免先显示已完成/已取消、答案区却仍是执行中）。
      renderEvents();
      setMessage(ev.event === 'completed' ? '调查完成，正在加载结论…'
        : ev.event === 'cancelled' ? '已取消，正在确认最终状态…'
        : ev.event === 'waiting_input' ? '等待补充材料…' : '调查已结束，正在加载状态…');
      return;
    }
    renderEvents();
    renderStatusBadge();
  }
  function connectStream(runId, after) {
    stopStream();
    stopPolling();
    const myEpoch = state.epoch;
    const controller = new AbortController();
    state.streamController = controller;
    let sawEvent = false;
    fetch(API + '/' + encodeURIComponent(runId) + '/events?after=' + encodeURIComponent(after), {
      credentials: 'same-origin', headers: { Accept: 'text/event-stream' }, signal: controller.signal,
    }).then(async (response) => {
      if (contextChanged(myEpoch)) return;
      if (response.status === 401 || response.status === 403 || response.status === 404) {
        setMessage(response.status === 401 ? '登录已失效，请重新登录。' :
          response.status === 403 ? '无权订阅该调查。' : '调查不存在或已过期。');
        renderAll();
        return;
      }
      if (!response.ok || !response.body) throw new Error('stream');
      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let buffer = '';
      while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        if (contextChanged(myEpoch)) { try { await reader.cancel(); } catch (_) { /* ignore */ } return; }
        buffer += decoder.decode(value, { stream: true });
        let index;
        while ((index = buffer.indexOf('\n\n')) >= 0) {
          const chunk = buffer.slice(0, index);
          buffer = buffer.slice(index + 2);
          const ev = parseSseChunk(chunk);
          if (!ev) continue;
          sawEvent = true;
          state.dropCount = 0;
          applyEvent(runId, myEpoch, ev);
        }
      }
      if (contextChanged(myEpoch)) return;
      await finalizeAfterStream(runId, myEpoch, sawEvent);
    }).catch((err) => {
      if (err && err.name === 'AbortError') return;
      if (contextChanged(myEpoch)) return;
      handleStreamDrop(runId, myEpoch);
    });
  }
  async function fetchTailEvents(runId, myEpoch) {
    // 终态补尾：只尝试一次，失败即停止（不回到自动重连或轮询循环）
    stopStream();
    const controller = new AbortController();
    state.streamController = controller;
    const timer = setTimeout(() => { try { controller.abort(); } catch (_) { /* ignore */ } }, 2500);
    try {
      const response = await fetch(API + '/' + encodeURIComponent(runId) + '/events?after=' +
        encodeURIComponent(state.cursor), {
        credentials: 'same-origin', headers: { Accept: 'text/event-stream' }, signal: controller.signal,
      });
      if (!response.ok || !response.body || contextChanged(myEpoch)) return;
      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let buffer = '';
      let idle = 0;
      while (idle < 6) {
        const { value, done } = await reader.read();
        if (done) break;
        if (contextChanged(myEpoch)) { try { await reader.cancel(); } catch (_) { /* ignore */ } return; }
        idle = 0;
        buffer += decoder.decode(value, { stream: true });
        let index;
        while ((index = buffer.indexOf('\n\n')) >= 0) {
          const chunk = buffer.slice(0, index);
          buffer = buffer.slice(index + 2);
          const ev = parseSseChunk(chunk);
          if (ev) applyEvent(runId, myEpoch, ev);
        }
        await new Promise(resolve => setTimeout(resolve, 50));
        idle += 1;
      }
      try { await reader.cancel(); } catch (_) { /* ignore */ }
    } catch (_) { /* 补尾失败：保留已收到事件，不循环 */ }
    finally { clearTimeout(timer); if (state.streamController === controller) state.streamController = null; }
  }
  async function finalizeAfterStream(runId, myEpoch, sawEvent) {
    let detail = null;
    try { detail = await refreshRun(runId, myEpoch); } catch (err) {
      if (contextChanged(myEpoch)) return;
      if (err.status === 401 || err.status === 403 || err.status === 404) {
        setMessage(err.status === 401 ? '登录已失效，请重新登录。' : '调查不存在或已过期。');
        renderAll();
        return;
      }
      handleStreamDrop(runId, myEpoch);
      return;
    }
    if (detail === null || contextChanged(myEpoch)) return;
    const active = detail.turns[detail.turns.length - 1];
    if (isTerminal(active) && state.cursor >= (detail.latest_seq || 0)) {
      stopSubscriptions();
      setMessage('');
      refreshRunsQuietly(myEpoch);
      return;
    }
    if (sawEvent) state.dropCount = 0;
    handleStreamDrop(runId, myEpoch);
  }
  async function handleStreamDrop(runId, myEpoch) {
    if (contextChanged(myEpoch) || state.mode !== 'online') return;
    stopStream();
    // 先看是否已终态：终态直接停在当前详情，仅作一次有界补尾
    let detail = null;
    try { detail = await refreshRun(runId, myEpoch); } catch (_) { /* 网络错误继续降级流程 */ }
    if (contextChanged(myEpoch)) return;
    if (detail) {
      const active = detail.turns[detail.turns.length - 1];
      if (isTerminal(active)) {
        stopPolling();
        if (state.cursor < (detail.latest_seq || 0)) await fetchTailEvents(runId, myEpoch);
        stopSubscriptions();
        setMessage('');
        refreshRunsQuietly(myEpoch);
        return;
      }
    }
    state.dropCount += 1;
    if (state.dropCount >= 2) {
      setMessage('实时事件流连续中断，已改为每 3 秒查询调查状态。');
      startPolling(runId, myEpoch);
      return;
    }
    setMessage('实时事件流已断开，正在尝试续传…');
    state.reconnectTimer = setTimeout(() => {
      state.reconnectTimer = null;
      if (!contextChanged(myEpoch) && state.mode === 'online') connectStream(runId, state.cursor);
    }, 700);
  }
  function startPolling(runId, myEpoch) {
    stopStream();
    stopPolling();
    state.polling = true;
    const pollOnce = async () => {
      if (contextChanged(myEpoch) || state.mode !== 'online') { stopPolling(); return; }
      if (state.pollInFlight) return;
      state.pollInFlight = true;
      try {
        const detail = await refreshRun(runId, myEpoch);
        if (detail === null || contextChanged(myEpoch)) return;
        const active = detail.turns[detail.turns.length - 1];
        if (isTerminal(active)) {
          stopPolling();
          if (state.cursor < (detail.latest_seq || 0)) {
            setMessage('正在补齐终态事件…');
            await fetchTailEvents(runId, myEpoch);
          }
          stopSubscriptions();
          setMessage('');
          refreshRunsQuietly(myEpoch);
          return;
        }
        setMessage('实时事件流中断，每 3 秒查询状态中…');
      } catch (err) {
        if (contextChanged(myEpoch)) return;
        if (err.status === 401 || err.status === 403 || err.status === 404) {
          stopPolling();
          setMessage(err.status === 401 ? '登录已失效，请重新登录。' : '调查不存在或已过期。');
          renderAll();
          return;
        }
      } finally {
        state.pollInFlight = false;
        if (state.polling && !contextChanged(myEpoch) && state.mode === 'online') {
          state.pollTimer = setTimeout(pollOnce, 3000);
        }
      }
    };
    pollOnce();
  }

  // ---------------------------------------------------------------- 操作提交
  function showRetry(entry) {
    state.lastFailed = entry;
    renderCompose();
  }
  function pendingKey(op, fingerprint) {
    const existing = state.pending[op];
    if (existing && existing.fingerprint === fingerprint) {
      existing.attempts += 1;
      return existing.key;
    }
    const key = randomKey();
    state.pending[op] = { key, fingerprint, attempts: 1 };
    return key;
  }
  function clearPending(op, fingerprint) {
    const existing = state.pending[op];
    if (existing && existing.fingerprint === fingerprint) delete state.pending[op];
  }
  function setBusy(busy) { state.busy = busy; renderCompose(); }
  async function readSource(inputId, signal) {
    const file = $(inputId) && $(inputId).files && $(inputId).files[0];
    if (!file) return { file: null, payload: null, fingerprint: '' };
    if (file.size > 15 * 1024 * 1024) throw Object.assign(new Error('附件超过 15 MiB'), { status: 413 });
    const buffer = await file.arrayBuffer();
    if (signal.aborted) throw Object.assign(new Error('aborted'), { name: 'AbortError' });
    return {
      file, fingerprint: await fileFingerprint(file),
      payload: { filename: file.name, content_b64: await bytesBase64(buffer) },
    };
  }
  function payloadSource(payload) { return { filename: payload.filename, content_b64: payload.content_b64 }; }
  async function startInvestigation() {
    if (state.mode !== 'online' || state.busy || !state.reportId) return;
    const reportId = state.reportId;
    const myEpoch = state.epoch;
    const question = ($('invQuestion').value || '').trim();
    if (!question) { setMessage('请先填写要核实的问题。'); $('invQuestion').focus(); return; }
    if (!$('invConsent').checked) { setMessage('开始调查前需要勾选同意发送范围。'); $('invConsent').focus(); return; }
    const signal = beginAction();
    setBusy(true); showRetry(null); setMessage('正在提交调查请求…');
    let source = null;
    try {
      source = await readSource('invSource', signal);
      if (contextChanged(myEpoch)) return;
    } catch (err) {
      if (err && err.name === 'AbortError') return;
      setMessage(friendlyError(err)); setBusy(false); return;
    }
    // 指纹包含报告 ID、问题与附件实际字节摘要：切报告/改问题/换附件都会生成新键
    const fingerprint = await digest(reportId + '|' + question + '|' + source.fingerprint);
    if (contextChanged(myEpoch)) return;
    const key = pendingKey('create', fingerprint);
    const body = { report_id: reportId, question, consent: true };
    if (source.payload) body.source = payloadSource(source.payload);
    try {
      const created = await api(API, {
        method: 'POST', headers: { 'Content-Type': 'application/json', 'Idempotency-Key': key },
        body: JSON.stringify(body), signal,
      });
      if (contextChanged(myEpoch)) return;
      clearPending('create', fingerprint);
      // 本次授权仅覆盖刚受理的创建请求
      if ($('invConsent')) $('invConsent').checked = false;
      if ($('invSource')) $('invSource').value = '';
      setText('invSourceName', '');
      state.lastFailed = null;
      // 幂等重放可能返回当前活动轮次，不能假定 turn=1：按 ID 重新拉取详情与历史
      state.runId = created.id; state.selectedRunId = created.id;
      state.composing = false;
      state.events = []; state.cursor = 0; state.selectedTurn = null; state.userSelectedTurn = null;
      state.dropCount = 0;
      setMessage('调查已受理，正在读取详情与事件流…');
      try { await fetchRuns(reportId, myEpoch); } catch (_) { /* ignore */ }
      await loadRun(created.id, { after: 0, resetEvents: true });
      if (!contextChanged(myEpoch)) setMessage('');
    } catch (err) {
      if (contextChanged(myEpoch)) return;
      setMessage(friendlyError(err));
      if (err.network || err.status === 429 || err.status >= 500) {
        showRetry({ op: 'create', body, key, fingerprint });
      } else {
        clearPending('create', fingerprint);
      }
    } finally {
      if (!contextChanged(myEpoch)) setBusy(false);
    }
  }
  async function sendFollowup() {
    if (state.mode !== 'online' || state.busy || !state.runId || !state.detail) return;
    const runId = state.runId;
    const myEpoch = state.epoch;
    const question = ($('invFollowupText').value || '').trim();
    if (!question) { setMessage('请填写追问内容。'); $('invFollowupText').focus(); return; }
    if (!$('invFollowupConsent').checked) { setMessage('追问前需要勾选同意发送范围。'); $('invFollowupConsent').focus(); return; }
    const expected = state.detail.turn;
    const signal = beginAction();
    const fingerprint = await digest(runId + '|' + expected + '|' + question);
    if (contextChanged(myEpoch)) return;
    const key = pendingKey('turn', fingerprint);
    const body = { expected_turn: expected, question, consent: true };
    setBusy(true); showRetry(null); setMessage('正在提交追问…');
    try {
      const result = await api(API + '/' + encodeURIComponent(runId) + '/turns', {
        method: 'POST', headers: { 'Content-Type': 'application/json', 'Idempotency-Key': key },
        body: JSON.stringify(body), signal,
      });
      if (contextChanged(myEpoch)) return;
      clearPending('turn', fingerprint);
      $('invFollowupText').value = '';
      $('invFollowupConsent').checked = false;
      state.lastFailed = null;
      state.dropCount = 0;
      // 追问受理后自动选中新轮次；后续刷新尊重用户手动选择
      state.userSelectedTurn = null;
      state.selectedTurn = result.turn;
      setMessage('追问已受理（第 ' + result.turn + ' 轮），等待执行事件…');
      await refreshRun(runId, myEpoch);
      if (contextChanged(myEpoch)) return;
      connectStream(runId, state.cursor);
      setMessage('');
    } catch (err) {
      if (contextChanged(myEpoch)) return;
      setMessage(friendlyError(err));
      if (err.network || err.status === 429 || err.status >= 500) showRetry({ op: 'turn', body, key, fingerprint });
      else clearPending('turn', fingerprint);
    } finally {
      if (!contextChanged(myEpoch)) setBusy(false);
    }
  }
  async function submitSource() {
    if (state.mode !== 'online' || state.busy || !state.runId || !state.detail) return;
    const runId = state.runId;
    const myEpoch = state.epoch;
    const input = $('invSourceResume');
    const file = input && input.files && input.files[0];
    if (!file) { setMessage('请选择与归档一致的合同原件。'); return; }
    if (!$('invSourceConsent').checked) { setMessage('补件会恢复模型发送，请先勾选同意。'); $('invSourceConsent').focus(); return; }
    const expected = state.detail.turn;
    const signal = beginAction();
    let source = null;
    try { source = await readSource('invSourceResume', signal); } catch (err) {
      if (err && err.name === 'AbortError') return;
      setMessage(friendlyError(err)); return;
    }
    if (contextChanged(myEpoch)) return;
    const fingerprint = await digest(runId + '|' + expected + '|' + source.fingerprint);
    if (contextChanged(myEpoch)) return;
    const key = pendingKey('source', fingerprint);
    const body = { expected_turn: expected, consent: true, source: payloadSource(source.payload) };
    setBusy(true); showRetry(null); setMessage('正在校验并提交合同原件…');
    try {
      const result = await api(API + '/' + encodeURIComponent(runId) + '/source', {
        method: 'POST', headers: { 'Content-Type': 'application/json', 'Idempotency-Key': key },
        body: JSON.stringify(body), signal,
      });
      if (contextChanged(myEpoch)) return;
      clearPending('source', fingerprint);
      input.value = '';
      $('invSourceConsent').checked = false;
      state.lastFailed = null; state.dropCount = 0;
      state.userSelectedTurn = null;
      state.selectedTurn = expected;
      setMessage(result.reused ? '该补件请求已受理，正在恢复事件流…' : '补件已受理，正在恢复同轮调查…');
      await refreshRun(runId, myEpoch);
      if (contextChanged(myEpoch)) return;
      connectStream(runId, state.cursor);
      setMessage('');
    } catch (err) {
      if (contextChanged(myEpoch)) return;
      setMessage(friendlyError(err));
      if (err.network || err.status === 429 || err.status >= 500) showRetry({ op: 'source', body, key, fingerprint });
      else clearPending('source', fingerprint);
    } finally {
      if (!contextChanged(myEpoch)) setBusy(false);
    }
  }
  async function cancelRun() {
    if (state.mode !== 'online' || state.busy || !state.runId || !state.detail) return;
    const runId = state.runId;
    const myEpoch = state.epoch;
    const expected = state.detail.turn;
    const fingerprint = runId + '|' + expected;
    const key = pendingKey('cancel', fingerprint);
    const signal = beginAction();
    setBusy(true); showRetry(null); setMessage('正在发送取消请求…');
    try {
      await api(API + '/' + encodeURIComponent(runId) + '/cancel', {
        method: 'POST', headers: { 'Content-Type': 'application/json', 'Idempotency-Key': key },
        body: JSON.stringify({ expected_turn: expected }), signal,
      });
      if (contextChanged(myEpoch)) return;
      clearPending('cancel', fingerprint);
      state.lastFailed = null; state.dropCount = 0;
      setMessage('已请求取消；正在确认最终状态与事件…');
      await refreshRun(runId, myEpoch);
      if (contextChanged(myEpoch)) return;
      connectStream(runId, state.cursor);
      setMessage('');
    } catch (err) {
      if (contextChanged(myEpoch)) return;
      setMessage(friendlyError(err));
      if (err.network || err.status >= 500) {
        showRetry({ op: 'cancel', body: { expected_turn: expected }, key, fingerprint });
      }
    } finally {
      if (!contextChanged(myEpoch)) setBusy(false);
    }
  }
  async function retryFailed() {
    const entry = state.lastFailed;
    if (state.mode !== 'online' || !entry || state.busy || !state.runId && entry.op !== 'create') return;
    const myEpoch = state.epoch;
    const signal = beginAction();
    setBusy(true); showRetry(null); setMessage('正在沿用原幂等键重试…');
    try {
      if (entry.op === 'create') {
        const created = await api(API, {
          method: 'POST', headers: { 'Content-Type': 'application/json', 'Idempotency-Key': entry.key },
          body: JSON.stringify(entry.body), signal,
        });
        if (contextChanged(myEpoch)) return;
        clearPending('create', entry.fingerprint);
        if ($('invConsent')) $('invConsent').checked = false;
        if ($('invSource')) $('invSource').value = '';
        setText('invSourceName', '');
        state.lastFailed = null; state.composing = false;
        state.runId = created.id; state.selectedRunId = created.id;
        state.events = []; state.cursor = 0; state.selectedTurn = null; state.userSelectedTurn = null;
        setMessage('重试成功，正在读取详情与事件流…');
        try { await fetchRuns(state.reportId, myEpoch); } catch (_) { /* ignore */ }
        await loadRun(created.id, { after: 0, resetEvents: true });
        if (!contextChanged(myEpoch)) setMessage('');
      } else {
        const runId = state.runId;
        const suffix = entry.op === 'turn' ? '/turns' : entry.op === 'source' ? '/source' : '/cancel';
        await api(API + '/' + encodeURIComponent(runId) + suffix, {
          method: 'POST', headers: { 'Content-Type': 'application/json', 'Idempotency-Key': entry.key },
          body: JSON.stringify(entry.body), signal,
        });
        if (contextChanged(myEpoch)) return;
        clearPending(entry.op, entry.fingerprint);
        state.lastFailed = null; state.dropCount = 0;
        if (entry.op === 'turn') {
          $('invFollowupText').value = ''; $('invFollowupConsent').checked = false;
          state.userSelectedTurn = null;
          state.selectedTurn = entry.body.expected_turn + 1;
        } else if (entry.op === 'source') {
          if ($('invSourceResume')) $('invSourceResume').value = '';
          $('invSourceConsent').checked = false;
          state.userSelectedTurn = null;
          state.selectedTurn = entry.body.expected_turn;
        }
        setMessage('重试已受理，正在恢复事件流…');
        await refreshRun(runId, myEpoch);
        if (contextChanged(myEpoch)) return;
        connectStream(runId, state.cursor);
        setMessage('');
      }
    } catch (err) {
      if (contextChanged(myEpoch)) return;
      setMessage(friendlyError(err));
      showRetry(entry);
    } finally {
      if (!contextChanged(myEpoch)) setBusy(false);
    }
  }

  // ---------------------------------------------------------------- 渲染
  function renderAll() {
    const drawerOpen = Boolean($('invDrawer') && $('invDrawer').open);
    const active = document.activeElement;
    const activeRef = active && active.dataset ? active.dataset.ref : '';
    const preserveRef = activeRef || state.pendingFocusRef;
    if (activeRef) state.pendingFocusRef = activeRef;
    renderHeader();
    renderCompose();
    renderResult();
    renderHistory();
    renderUsage();
    renderEvents();
    renderReplay();
    renderMode();
    renderReportPicker();
    renderRunPicker();
    // 详情刷新/终态刷新可能重建证据按钮：若焦点正落在证据引用上（或刚从抽屉恢复），
    // 重建后把焦点还给同一稳定引用的按钮，避免焦点掉到 body。
    if (!drawerOpen && preserveRef) {
      const current = document.activeElement;
      const lost = !current || current === document.body;
      if (lost) {
        const buttons = Array.from(document.querySelectorAll('.inv-ref'));
        const target = buttons.find(button => button.dataset && button.dataset.ref === preserveRef);
        if (target) {
          target.focus();
          state.pendingFocusRef = '';
        }
      }
    }
  }
  function renderHeader() {
    const detail = state.detail;
    const active = activeTurn();
    let context = '尚未选择可调查的报告。';
    if (state.mode === 'replay') {
      context = '离线回放：使用已录制数据，不读取企业报告、不调用后端调查接口。';
    } else if (state.reportId) {
      const meta = (detail && detail.report) || {};
      const caseId = meta.case_id || state.reportLabel || '';
      const asOf = meta.as_of || state.reportAsOf || '';
      const parts = [];
      if (caseId) parts.push('报告 ' + caseId);
      if (asOf) parts.push('审核日 ' + asOf);
      if (meta.ledger_version !== undefined && meta.ledger_version !== null) parts.push('账本 v' + meta.ledger_version);
      context = parts.length ? parts.join(' · ') : '当前报告已选择';
    }
    setText('invContext', context);
    const status = $('invStatus');
    if (status) {
      if (state.mode === 'replay') {
        status.textContent = state.replayScenario ? '回放 · ' + state.replayScenario.title : '回放未开始';
        status.className = 'inv-badge rec';
      } else if (state.reportLoading) {
        status.textContent = '加载中'; status.className = 'inv-badge live';
      } else if (active) {
        status.textContent = STATUS_LABELS[active.status] || active.status;
        status.className = 'inv-badge ' + (active.status === 'completed' ? 'ok' : TERMINAL.has(active.status) ? 'warn' : 'live');
      } else {
        status.textContent = '未开始'; status.className = 'inv-badge muted';
      }
    }
    const online = Boolean(state.capabilities && state.capabilities.investigation);
    const unavailable = $('invUnavailable');
    if (unavailable) {
      let message = '';
      if (state.mode === 'replay') message = '';
      else if (state.reportLoading) message = '';
      else if (!online) message = '调查服务当前未启用（模型未配置或后台服务未开启）。你仍可查看“演示回放（已录制）”。';
      else if (!state.reports.length) {
        message = state.allReports.some(row => row.mode === 'sample')
          ? '当前只有模拟报告。模拟审核仅用于演示、不产生可调查归档；请上传五单并完成审核后再发起真实调查。'
          : '当前没有已归档的企业报告。请先完成五单上传审核（需企业账户登录），再开始调查。';
      } else if (!state.reportId) message = '请选择一份可调查的上传报告。';
      unavailable.hidden = !message;
      unavailable.textContent = message;
    }
  }
  function showCreateForm() {
    if (state.mode === 'replay') return false;
    if (state.reportLoading) return false;
    const online = Boolean(state.capabilities && state.capabilities.investigation);
    if (!online || !state.reportId) return false;
    if (state.composing) return true;
    return !(state.runId && state.detail);
  }
  function renderCompose() {
    const online = Boolean(state.capabilities && state.capabilities.investigation);
    const replay = state.mode === 'replay';
    const hasRun = Boolean(state.runId && state.detail);
    const detail = state.detail;
    const active = activeTurn();
    const actions = (state.detail && state.detail.actions) || {};
    const create = showCreateForm();
    const onlineTools = $('invOnlineTools');
    if (onlineTools) onlineTools.hidden = replay;
    const compose = $('invCompose');
    if (compose) compose.hidden = !create;
    if ($('invQuestion')) $('invQuestion').disabled = state.busy || !create;
    if ($('invStart')) {
      $('invStart').hidden = !create;
      $('invStart').disabled = state.busy || !state.reportId;
      $('invStart').textContent = state.busy ? '提交中…' : '开始调查';
    }
    if ($('invSource')) $('invSource').disabled = state.busy || !create;
    if ($('invConsent')) $('invConsent').disabled = state.busy || !create;
    if ($('invReplayOpen')) $('invReplayOpen').hidden = replay;
    // 在线工具区
    if ($('invReportSelect')) $('invReportSelect').disabled = state.busy || replay;
    const newButton = $('invNew');
    if (newButton) {
      const canNew = online && !replay && !state.reportLoading && hasRun && isTerminal(active) && !state.composing;
      newButton.hidden = !canNew;
      newButton.disabled = state.busy || !canNew;
      newButton.textContent = '新建调查';
    }
    const runLabel = $('invRunLabel');
    if (runLabel) runLabel.hidden = replay || !(state.runs.length || state.reportLoading);
    // 任务摘要
    const taskBar = $('invTaskBar');
    if (taskBar) {
      taskBar.hidden = replay || !hasRun || create;
      if (hasRun && !create) {
        clear(taskBar);
        const chosen = selectedAnswer();
        const reviewing = Boolean(chosen && chosen.turn && detail && chosen.turnNo !== detail.turn);
        const current = (reviewing ? chosen.turn : active) || {};
        taskBar.append(
          node('span', { class: 'inv-task-label' }, reviewing ? '回看第 ' + chosen.turnNo + ' 轮' : '当前调查任务'),
          node('span', { class: 'inv-task-question', text: current.question || '' }),
          node('span', { class: 'note' }, (reviewing ? '历史结果 · ' : '') + '第 ' + (current.turn || 1) +
            ' 轮 · ' + (STATUS_LABELS[current.status] || current.status)),
        );
      }
    }
    // 快捷问题
    const quick = $('invQuick');
    if (quick && !quick.childNodes.length) {
      for (const q of QUICK_QUESTIONS) {
        quick.append(node('button', {
          type: 'button', class: 'inv-chip',
          onclick: () => { $('invQuestion').value = q; $('invQuestion').focus(); },
        }, q));
      }
    }
    const sourceFile = $('invSource') && $('invSource').files && $('invSource').files[0];
    setText('invSourceName', sourceFile ? '已选择：' + sourceFile.name + '（' + Math.ceil(sourceFile.size / 1024) + ' KB）' : '');
    const waiting = Boolean(active && active.status === 'waiting_input');
    const sourceBlock = $('invSourceBlock');
    if (sourceBlock) sourceBlock.hidden = !(online && !replay && waiting && hasRun);
    if ($('invResume')) {
      $('invResume').hidden = !(online && !replay && waiting);
      $('invResume').disabled = state.busy || !waiting;
      $('invResume').textContent = state.busy ? '提交中…' : '补充合同并恢复';
    }
    if ($('invSourceResume')) $('invSourceResume').disabled = state.busy || !waiting;
    if ($('invSourceConsent')) $('invSourceConsent').disabled = state.busy || !waiting;
    // 取消与重试位于创建表单之外的公共操作区：表单折叠、运行中、追问失败时仍真实可见可点
    const cancelVisible = Boolean(online && !replay && !state.reportLoading && actions.can_cancel);
    if ($('invCancel')) {
      $('invCancel').hidden = !cancelVisible;
      $('invCancel').disabled = state.busy || !cancelVisible;
    }
    const retry = $('invRetry');
    const retryVisible = Boolean(online && !replay && state.lastFailed);
    if (retry) {
      retry.hidden = !retryVisible;
      retry.disabled = state.busy;
      retry.textContent = '重试原请求';
    }
    const actionBar = $('invActionBar');
    if (actionBar) actionBar.hidden = replay || !(cancelVisible || retryVisible);
    const followup = $('invFollowup');
    if (followup) followup.hidden = !(online && !replay && hasRun && actions.can_ask);
    if ($('invFollowupText')) $('invFollowupText').disabled = state.busy || replay || !actions.can_ask;
    if ($('invFollowupSend')) {
      $('invFollowupSend').disabled = state.busy || replay || !actions.can_ask;
      $('invFollowupSend').textContent = state.busy ? '发送中…' : '发送追问';
    }
    if ($('invFollowupConsent')) $('invFollowupConsent').disabled = state.busy || replay || !actions.can_ask;
  }
  function answerRefMap(answer) {
    const map = {};
    for (const item of (answer && answer.evidence) || []) {
      const stableId = item.id || '';
      const match = /^t\d+-(e\d+)$/.exec(stableId);
      const internal = item.internal_id || (match ? match[1] : '');
      if (internal) map[internal] = stableId;
    }
    return map;
  }
  function localizeRefs(text, map) {
    if (!text) return text;
    return String(text).replace(/(^|[^A-Za-z0-9_-])(e\d+)(?![A-Za-z0-9_-])/g, (whole, prefix, ref) =>
      map[ref] ? prefix + map[ref] : whole);
  }
  function evidenceChip(ref) {
    return node('button', {
      type: 'button', class: 'inv-ref', title: '查看证据 ' + ref, dataset: { ref },
      onclick: (event) => openEvidence(ref, event.currentTarget),
    }, ref);
  }
  function claimList(answer, map) {
    if (!answer || !answer.claims || !answer.claims.length) return null;
    const list = node('ul', { class: 'inv-claims' });
    for (const claim of answer.claims) {
      const refs = (claim.refs || []).map(ref => evidenceChip(ref));
      list.append(node('li', null,
        node('span', { class: 'inv-claim-kind' }, claimLabel(claim.kind)),
        node('span', { class: 'inv-claim-text', text: localizeRefs(claim.display || '', map) }),
        refs.length ? node('span', { class: 'inv-refs' }, refs) : null,
      ));
    }
    return list;
  }
  function gapsList(gaps) {
    if (!gaps || !gaps.length) return null;
    const list = node('ul', { class: 'inv-gaps' });
    for (const gap of gaps) list.append(node('li', null, gapLabel(gap)));
    return node('div', { class: 'inv-gap-box' }, node('strong', null, '待补充 / 无法确认'), list);
  }
  function selectedAnswer() {
    const detail = state.detail;
    if (!detail) return null;
    const turnNo = state.selectedTurn || detail.turn;
    const turn = detail.turns.find(t => t.turn === turnNo) || activeTurn();
    const answer = (detail.history || []).find(item => item.turn === turnNo) ||
      (detail.answers || []).find(item => item.turn === turnNo) || null;
    return { turnNo, turn, answer };
  }
  function renderResult() {
    const panel = $('invAnswer');
    if (!panel) return;
    clear(panel);
    if (state.mode === 'replay') { renderReplayResult(panel); return; }
    const detail = state.detail;
    if (!detail) {
      if (state.reportLoading) {
        panel.append(node('p', { class: 'note', role: 'status' }, '正在加载该报告的历史调查…'));
        return;
      }
      const online = Boolean(state.capabilities && state.capabilities.investigation);
      panel.append(node('p', { class: 'note' },
        online ? '提交问题后，这里显示后端已核验的结论、证据引用与材料缺口。原始审核结论不会被修改。'
          : '当前调查服务未启用。可点击“演示回放（已录制）”查看离线录制流程。'));
      return;
    }
    const { turnNo, turn, answer } = selectedAnswer();
    const map = answerRefMap(answer);
    if (turn && turn.question) {
      panel.append(node('div', { class: 'inv-question-line' },
        node('span', { class: 'inv-question-turn' }, '第 ' + turnNo + ' 轮'),
        node('span', { class: 'inv-question-text', text: turn.question })));
    }
    if (turn && turn.status === 'waiting_input') {
      panel.append(node('div', { class: 'inv-waiting' },
        node('strong', null, '等待补充同一份合同原件'),
        node('p', null, '本轮已暂停。请上传与归档摘要一致的合同原件（PDF/TXT，≤15 MiB），后端会校验原件一致性；通过后恢复本轮调查，模型/工具/时间预算不重置。'),
        node('p', { class: 'note' }, '缺少材料：' + ((answer && answer.gaps && answer.gaps.map(gapLabel).join('；')) || '缺少可核实的合同原件')),
      ));
    } else if (turn && (turn.status === 'degraded' || turn.status === 'failed')) {
      panel.append(node('div', { class: 'inv-warn-box' },
        node('strong', null, turn.status === 'failed' ? '调查执行失败' : '调查已降级，未生成可发布结论'),
        node('p', null, '可查看执行过程与缺口说明；如因预算耗尽或模型不可用，请稍后发起追问或新建调查。'),
      ));
    } else if (turn && turn.status === 'cancelled') {
      panel.append(node('div', { class: 'inv-warn-box' },
        node('strong', null, '调查已取消'),
        node('p', null, '已取消的轮次不会展示结论；已知模型用量已按实际结算，未知用量保留预留。可新建调查重新开始。'),
      ));
    } else if (turn && (turn.status === 'running' || turn.status === 'queued')) {
      panel.append(node('p', { class: 'note' }, '调查正在执行，结论尚未生成；请查看右侧执行过程。'));
    }
    if (answer && answer.answer) {
      panel.append(node('div', { class: 'inv-answer' },
        node('div', { class: 'inv-answer-head' },
          node('h4', null, '第 ' + answer.turn + ' 轮调查结论'),
          node('span', { class: 'inv-badge ' + (answer.status === 'completed' ? 'ok' : 'warn') },
            STATUS_LABELS[answer.status] || answer.status)),
        node('p', { class: 'inv-answer-text', text: localizeRefs(answer.answer, map) }),
      ));
    } else if (!(turn && turn.status === 'completed')) {
      if (!(turn && ['cancelled', 'failed', 'degraded', 'waiting_input'].includes(turn.status))) {
        panel.append(node('p', { class: 'note' }, '本轮尚未生成可核验的结论。'));
      }
    }
    const review = answer && answer.review;
    if (review && review.returned > 0) {
      panel.append(node('p', { class: 'note', text:
        '合同候选 ' + review.returned + ' · 已回查 ' + review.checked + ' · 正式引用 ' + review.cited +
        ' · 待核关联 ' + review.pending + ' · 纠正 ' + review.corrections + ' 次' }));
    }
    const claims = claimList(answer, map);
    if (claims) panel.append(node('div', { class: 'inv-block' }, node('h4', null, '已核实事实与引用'), claims));
    const gaps = gapsList(answer && review && review.abstain && review.checked > 0
      ? (answer.gaps || []).filter(g => g !== 'not_found') : answer && answer.gaps);
    if (gaps) panel.append(gaps);
    if (answer && answer.evidence && answer.evidence.length) {
      panel.append(node('div', { class: 'inv-block' },
        node('h4', null, '关联证据（点击查看来源与局部原文）'),
        node('div', { class: 'inv-evidence-row' },
          answer.evidence.map(item => node('span', { class: 'inv-evidence-item' },
            evidenceChip(item.id),
            node('span', { class: 'inv-evidence-kind', text: evidenceLabel(item.kind) })))),
      ));
    }
    panel.append(node('p', { class: 'note inv-disclaimer' },
      '结论仅来自已核验证据；原始审核报告与字段保持原样，调查不会修改单据或发起付款。'));
  }
  function renderHistory() {
    const box = $('invHistory');
    if (!box) return;
    clear(box);
    if (state.mode === 'replay') {
      const scenario = state.replayScenario;
      if (scenario) box.append(node('span', { class: 'note' }, '已录制回放 · 第 ' + scenario.answer.turn + ' 轮结论（演示数据）'));
      return;
    }
    const detail = state.detail;
    if (!detail && state.reportLoading) {
      box.append(node('span', { class: 'note' }, '正在加载历史轮次…'));
      return;
    }
    if (!detail || !detail.turns || detail.turns.length < 1) {
      box.append(node('span', { class: 'note' }, '历史轮次将在这里显示。'));
      return;
    }
    box.append(node('span', { class: 'inv-history-label' }, '历史轮次'));
    for (const turn of detail.turns) {
      const selected = (state.selectedTurn || detail.turn) === turn.turn;
      box.append(node('button', {
        type: 'button', class: 'inv-turn-tab' + (selected ? ' active' : ''),
        'aria-pressed': selected ? 'true' : 'false', title: turn.question || '',
        onclick: () => {
          state.selectedTurn = turn.turn;
          state.userSelectedTurn = turn.turn;
          renderResult();
          renderHistory();
          renderCompose();
        },
      }, '第 ' + turn.turn + ' 轮 · ' + (STATUS_LABELS[turn.status] || turn.status) +
        (turn.model_calls ? ' · 模型 ' + turn.model_calls + ' / 工具 ' + (turn.tool_calls || 0) : '')));
    }
  }
  function renderUsage() {
    const el = $('invUsage');
    if (!el) return;
    if (state.reportLoading && state.mode === 'online') { el.textContent = '正在加载调查用量…'; return; }
    if (state.mode === 'replay') {
      const scenario = state.replayScenario;
      if (scenario) {
        const u = scenario.usage || {};
        el.textContent = '已录制演示 · 模型调用 ' + (u.model_calls || 0) + ' 次 · 工具调用 ' + (u.tool_calls || 0) +
          ' 次 · 已知 token ' + (u.reported_tokens || 0) + '（不估算人民币费用）';
      } else el.textContent = '已录制，仅供演示：不调用真实模型、不写入企业调查记录。';
      return;
    }
    const detail = state.detail;
    if (!detail) { el.textContent = '本次调查用量：尚未开始。未知价格不估算人民币费用。'; return; }
    const inv = (detail.usage && detail.usage.investigation) || {};
    const company = (detail.usage && detail.usage.company) || {};
    const global = (detail.usage && detail.usage.global) || {};
    el.textContent = '本次调查：模型 ' + (inv.model_calls || 0) + ' 次 · 工具 ' + (inv.tool_calls || 0) +
      ' 次 · 已知 token ' + (inv.reported_tokens || 0) + '  ｜  企业每日额度：调用 ' + (company.calls || 0) +
      ' · 预留 ' + (company.reserved_tokens || 0) + ' · 已报 ' + (company.reported_tokens || 0) +
      '  ｜  全局预算桶调用 ' + (global.calls || 0) + '（仅预算控制，不计为本次调查成本）';
  }
  function eventSummary(ev) {
    const d = ev.payload || {};
    if (ev.event === 'tool_started') return { label: '调用 ' + toolLabel(d.tool), detail: '工具 ' + (d.tool || '?') + ' · 进行中' };
    if (ev.event === 'tool_finished') {
      const status = d.status === 'ok' ? '完成' : d.status === 'empty' ? '无匹配' :
        d.status === 'unavailable' ? '不可用' : d.status || '完成';
      return { label: '完成 ' + toolLabel(d.tool),
        detail: '工具 ' + (d.tool || '?') + ' · ' + status + (d.elapsed_ms !== undefined && d.elapsed_ms !== null ? ' · ' + d.elapsed_ms + ' ms' : '') };
    }
    if (ev.event === 'started') return { label: '开始调查', detail: '第 ' + (d.turn || '?') + ' 轮开始执行' };
    if (ev.event === 'queued') return { label: d.resumed ? '补件后恢复排队' : '排队等待',
      detail: '第 ' + (d.turn || '?') + ' 轮' + (d.resumed ? ' · 恢复同一轮调查' : '') };
    if (ev.event === 'completed') return { label: '调查完成', detail: '第 ' + (d.turn || '?') + ' 轮已生成可核验结论' };
    if (ev.event === 'waiting_input') return { label: '等待补充材料', detail: '第 ' + (d.turn || '?') + ' 轮暂停，等待用户补件' };
    if (ev.event === 'degraded') return { label: '调查降级', detail: '第 ' + (d.turn || '?') + ' 轮未能完成，详见状态说明' };
    if (ev.event === 'failed') return { label: '调查失败', detail: '第 ' + (d.turn || '?') + ' 轮执行失败' };
    if (ev.event === 'cancelled') return { label: '已取消', detail: '第 ' + (d.turn || '?') + ' 轮已取消' };
    if (ev.event === 'budget_exhausted') return { label: '预算已耗尽', detail: '第 ' + (d.turn || '?') + ' 轮停止执行' };
    return { label: '事件 ' + ev.event, detail: '后端返回的未识别事件类型，按原样展示' };
  }
  function renderEvents() {
    const list = $('invEvents');
    const rawBox = $('invRawEvents');
    if (!list) return;
    clear(list);
    const events = state.mode === 'replay' && state.replayScenario
      ? state.replayScenario.events.map(item => ({ id: item.seq, event: item.event, payload: item.data }))
      : state.events;
    if (rawBox) rawBox.textContent = events.length ? JSON.stringify(events.map(e => ({ seq: e.id, event: e.event, data: e.payload })), null, 2) : '';
    const note = $('invProcessNote');
    if (!events.length) {
      if (note) note.textContent = state.mode === 'replay' ? '选择上方回放场景后显示已录制步骤。'
        : document.body.dataset.preview === 'local' ? '等待播放已录制的步骤。'
        : state.reportLoading ? '正在加载该报告的调查记录…' : '等待开始调查；以下步骤来自后端实时事件。';
      return;
    }
    if (note) {
      note.textContent = state.mode === 'replay'
        ? '以下为离线录制的真实工具执行步骤（不是实时模型）。'
        : (state.polling ? '实时流中断，每 3 秒查询状态中。' : '事件由后端实时返回；不支持的类型原样标注。');
    }
    const sorted = events.slice().sort((a, b) => a.id - b.id);
    for (const ev of sorted) {
      const summary = eventSummary(ev);
      const d = ev.payload || {};
      const refs = (d.refs || []).map(ref => evidenceChip(ref));
      list.append(node('li', { class: 'inv-event inv-event-' + ev.event },
        node('span', { class: 'inv-event-icon', 'aria-hidden': 'true' },
          ev.event === 'tool_finished' || ev.event === 'completed' ? '✓' :
          ev.event === 'tool_started' ? '▸' : ev.event === 'waiting_input' ? '!' : '·'),
        node('div', { class: 'inv-event-body' },
          node('div', { class: 'inv-event-title' }, summary.label, node('span', { class: 'inv-event-seq' }, '#' + ev.id)),
          node('div', { class: 'inv-event-detail', text: summary.detail }),
          refs.length ? node('div', { class: 'inv-refs' }, refs) : null,
        ),
      ));
    }
  }
  function renderStatusBadge() {
    if (state.mode === 'replay') return;
    const active = activeTurn();
    const status = $('invStatus');
    if (status && active) {
      status.textContent = STATUS_LABELS[active.status] || active.status;
      status.className = 'inv-badge ' + (active.status === 'completed' ? 'ok' : TERMINAL.has(active.status) ? 'warn' : 'live');
    }
  }
  function setMessage(text) { setText('invMsg', text || ''); }

  // ---------------------------------------------------------------- 证据抽屉
  async function openEvidence(ref, trigger) {
    const dialog = $('invDrawer');
    const body = $('invDrawerBody');
    if (!dialog || !body) return;
    state.drawerTrigger = trigger || document.activeElement;
    state.drawerRef = ref;
    const myEpoch = state.epoch;
    const mode = state.mode;
    clear(body);
    setText('invDrawerTitle', '证据 ' + ref);
    body.append(node('p', { class: 'note', role: 'status' }, '正在按稳定引用回查证据…'));
    if (!dialog.open) dialog.showModal();
    try {
      let evidence;
      if (mode === 'replay') {
        evidence = state.replayScenario && state.replayScenario.evidence[ref];
        if (!evidence) throw Object.assign(new Error('未找到证据'), { status: 404 });
      } else {
        const runId = state.runId;
        if (!runId) throw Object.assign(new Error('尚无调查'), { status: 404 });
        evidence = await api(API + '/' + encodeURIComponent(runId) + '/evidence/' + encodeURIComponent(ref));
      }
      if (contextChanged(myEpoch) || mode !== state.mode) return;
      renderEvidence(body, ref, evidence);
    } catch (err) {
      if (contextChanged(myEpoch) || mode !== state.mode) return;
      clear(body);
      body.append(node('div', { class: 'inv-warn-box' },
        node('strong', null, '无法读取该证据'),
        node('p', null, friendlyError(err)),
        node('p', { class: 'note' }, '不会用其他轮次或猜测内容替代；请确认调查未过期且引用属于当前调查。')));
    }
  }
  function renderEvidence(body, ref, evidence) {
    clear(body);
    const rows = [];
    function add(label, value) {
      if (value === null || value === undefined || value === '') return;
      rows.push(node('tr', null, node('th', null, label), node('td', { text: String(value) })));
    }
    add('稳定引用', evidence.id || ref);
    add('轮次', evidence.turn ? '第 ' + evidence.turn + ' 轮' : '');
    add('证据类型', evidenceLabel(evidence.kind));
    add('来源定位', evidence.locator);
    add('摘要', evidence.digest);
    if (evidence.location) {
      const loc = evidence.location;
      add('原文位置', (loc.page ? '第 ' + loc.page + ' 页' : '') +
        (loc.line_range ? ' · 第 ' + loc.line_range[0] + '–' + loc.line_range[1] + ' 行' : ''));
    }
    if (rows.length) body.append(node('table', { class: 'inv-evidence-table' }, node('tbody', null, rows)));
    if (evidence.excerpt) {
      body.append(node('h4', null, '合同原文片段（已核验，逐字摘录）'));
      body.append(node('pre', { class: 'inv-excerpt', text: evidence.excerpt }));
    }
    if (evidence.claims && evidence.claims.length) {
      body.append(node('h4', null, '关联的已核验事实'));
      const list = node('ul', { class: 'inv-claims' });
      for (const claim of evidence.claims) list.append(node('li', { text: claim }));
      body.append(list);
    }
    if (evidence.gaps && evidence.gaps.length) {
      body.append(node('h4', null, '材料缺口'));
      const list = node('ul', { class: 'inv-gaps' });
      for (const gap of evidence.gaps) list.append(node('li', { text: gapLabel(gap) }));
      body.append(list);
    }
    body.append(node('p', { class: 'note' },
      '证据按调查与轮次授权回查；此处只展示后端返回字段，不拼接其他轮次内容，也不返回完整企业账本。'));
  }
  function closeDrawer() {
    const dialog = $('invDrawer');
    if (dialog && dialog.open) dialog.close();
  }

  // ---------------------------------------------------------------- 账户切换 / 退出登录
  function clearInvestigationForAccountSwitch(action) {
    if (state.accountSnapshot) return;
    state.accountSnapshot = {
      mode: state.mode, reportId: state.reportId, reportLabel: state.reportLabel,
      reportAsOf: state.reportAsOf, runId: state.runId, selectedRunId: state.selectedRunId,
      runs: state.runs.slice(), reports: state.reports.slice(), allReports: state.allReports.slice(),
      replayScenarioId: state.replayScenario ? state.replayScenario.id : '',
    };
    state.epoch += 1;
    stopSubscriptions();
    abortActions();
    resetForms();
    closeDrawerSilently();
    state.runId = ''; state.selectedRunId = ''; state.runs = []; state.detail = null;
    state.events = []; state.cursor = 0; state.selectedTurn = null; state.userSelectedTurn = null;
    state.composing = false; state.busy = false; state.reportLoading = false;
    state.reportId = ''; state.reportLabel = ''; state.reportAsOf = '';
    state.reports = []; state.allReports = [];
    state.replayScenario = null;
    state.detailSeq += 1;
    clear($('invAnswer')); clear($('invEvents')); clear($('invHistory')); clear($('invRawEvents'));
    renderAll();
    setMessage(action === 'logout' ? '正在退出登录并清理调查状态…' : '正在切换账户并清理调查状态…');
  }
  function restoreAfterAccountFailure(action) {
    const snap = state.accountSnapshot || {};
    if (!state.accountSnapshot) return;
    state.accountSnapshot = null;
    state.epoch += 1;
    stopSubscriptions();
    abortActions();
    resetForms();
    state.reports = snap.reports || [];
    state.allReports = snap.allReports || [];
    state.reportId = snap.reportId || '';
    state.reportLabel = snap.reportLabel || '';
    state.reportAsOf = snap.reportAsOf || '';
    state.runs = snap.runs || [];
    state.runId = snap.runId || '';
    state.selectedRunId = snap.selectedRunId || '';
    state.detail = null; state.events = []; state.cursor = 0;
    state.selectedTurn = null; state.userSelectedTurn = null;
    state.composing = false; state.busy = false; state.reportLoading = false;
    const label = action === 'logout' ? '退出登录失败' : '切换账户失败';
    if (snap.mode === 'replay') {
      state.mode = 'replay';
      state.replayScenario = state.replay && (state.replay.scenarios || [])
        .find(item => item.id === snap.replayScenarioId) || null;
      renderAll();
      setMessage(label + '，已恢复回放视图。');
      return;
    }
    state.mode = 'online';
    if (snap.reportId) {
      openReport(snap.reportId, snap.reportLabel || '').then(async () => {
        if (snap.runId && state.runId !== snap.runId && state.runs.some(item => item.id === snap.runId)) {
          await selectRun(snap.runId);
        }
      }).then(() => {
        if (state.mode !== 'online') return;
        const invalidated = state.invalidatedReportCleared
          || (typeof pendingReplayInvalidation !== 'undefined' && pendingReplayInvalidation
          && pendingReplayInvalidation.reportId === snap.reportId);
        if (invalidated || state.reportId !== snap.reportId) {
          setMessage(label + '；原报告已因编辑失效，未恢复其调查。');
        } else {
          setMessage(label + '，已恢复当前调查。');
        }
      }).catch(() => setMessage(label + '，请重新选择报告后重试。'));
    } else {
      loadWorkspace().then(() => setMessage(label + '，请重试。'));
    }
  }

  // ---------------------------------------------------------------- 回放（只读隔离）
  async function openReplay() {
    if (state.mode === 'replay') return;
    state.mode = 'replay';
    state.epoch += 1;
    stopSubscriptions();
    abortActions();
    resetForms();
    closeDrawerSilently();
    state.busy = false;
    state.replayScenario = null;
    renderAll();
    const myEpoch = state.epoch;
    if (!state.replay) {
      try {
        const replay = await api(REPLAY_URL);
        if (contextChanged(myEpoch) || state.mode !== 'replay') return;
        state.replay = replay;
      } catch (err) {
        if (contextChanged(myEpoch)) return;
        setMessage('回放文件暂不可用：' + friendlyError(err));
        return;
      }
    }
    renderReplay();
    const picker = $('invReplayPicker');
    if (picker && picker.querySelector('.inv-scenario')) picker.querySelector('.inv-scenario').focus();
  }
  function exitReplay() {
    if (state.mode !== 'replay') return;
    state.mode = 'online';
    state.epoch += 1;
    state.replayScenario = null;
    closeDrawerSilently();
    resetForms();
    state.busy = false;
    renderAll();
    const myEpoch = state.epoch;
    if (state.runId) {
      // 返回在线后按明确的报告上下文恢复原调查（重建详情与事件流）
      loadRun(state.runId, { after: 0, resetEvents: true }).catch((err) => {
        if (!contextChanged(myEpoch)) setMessage(friendlyError(err));
      });
    } else if (state.reportId) {
      openReport(state.reportId, state.reportLabel);
    } else if (!state.invalidatedReportCleared) {
      loadWorkspace();
    }
  }

  function resetForAccountIdentityChange() {
    // 另一标签页切换企业：旧企业的调查上下文、回放与缓存一次性清空，随后只加载新工作区。
    state.accountSnapshot = null;
    state.accountSwitchRequestId = 0;
    state.epoch += 1;
    stopSubscriptions();
    abortActions();
    resetForms();
    closeDrawerSilently();
    state.mode = 'online';
    state.replayScenario = null;
    state.busy = false;
    state.reportLoading = false;
    state.reportId = '';
    state.reportLabel = '';
    state.reportAsOf = '';
    state.runId = '';
    state.selectedRunId = '';
    state.runs = [];
    state.detail = null;
    state.events = [];
    state.cursor = 0;
    state.selectedTurn = null;
    state.userSelectedTurn = null;
    state.composing = false;
    state.dropCount = 0;
    state.reports = [];
    state.allReports = [];
    state.invalidatedReportCleared = false;
    state.detailSeq += 1;
    clear($('invAnswer')); clear($('invEvents')); clear($('invHistory')); clear($('invRawEvents'));
    setMessage('');
    renderAll();
    loadWorkspace();
  }
  function renderReplay() {
    const bar = $('invReplayBar');
    const picker = $('invReplayPicker');
    if (!bar || !picker) return;
    const active = state.mode === 'replay';
    bar.hidden = !active;
    picker.hidden = !active;
    if (!active) return;
    clear(picker);
    const replay = state.replay;
    if (!replay) { picker.append(node('p', { class: 'note' }, '正在载入已录制回放…')); return; }
    setText('invReplayNote', (replay.label || '已录制，仅供演示') + ' · ' + (replay.note || ''));
    const row = node('div', { class: 'inv-replay-row', role: 'group', 'aria-label': '选择回放场景' });
    for (const scenario of replay.scenarios || []) {
      const selected = state.replayScenario && state.replayScenario.id === scenario.id;
      row.append(node('button', {
        type: 'button', class: 'inv-scenario' + (selected ? ' active' : ''),
        'aria-pressed': selected ? 'true' : 'false',
        onclick: () => { state.replayScenario = scenario; renderAll(); },
      }, scenario.title));
    }
    row.append(node('button', { type: 'button', class: 'inv-exit-replay', onclick: exitReplay },
      document.body.dataset.preview ? '退出回放' : '返回在线调查'));
    picker.append(row);
    const scenario = state.replayScenario;
    if (scenario) {
      picker.append(node('p', { class: 'note' },
        '场景问题：' + scenario.question + ' · 合成报告 ' + (scenario.report.case_id || '') +
        (scenario.report.as_of ? ' · 审核日 ' + scenario.report.as_of : '') +
        (scenario.resumed_from_waiting ? ' · 含等待补件与恢复步骤' : ' · 完整执行步骤')));
    }
  }
  function renderReplayResult(panel) {
    const scenario = state.replayScenario;
    if (!scenario) {
      panel.append(node('p', { class: 'note' }, '选择上方回放场景，查看离线录制结论与证据。'));
      return;
    }
    const answer = scenario.answer;
    const map = answerRefMap(answer);
    panel.append(node('div', { class: 'inv-replay-answer' },
      node('div', { class: 'inv-replay-banner' }, '已录制，仅供演示 · 非实时模型输出'),
      node('h4', null, scenario.title + ' · 第 ' + answer.turn + ' 轮'),
      node('p', { class: 'inv-answer-text', text: localizeRefs(answer.answer || '', map) }),
    ));
    const claims = claimList(answer, map);
    if (claims) panel.append(node('div', { class: 'inv-block' }, node('h4', null, '已核实事实与引用'), claims));
    const gaps = gapsList(answer.gaps);
    if (gaps) panel.append(gaps);
    panel.append(node('div', { class: 'inv-block' },
      node('h4', null, '关联证据（点击查看已录制局部原文）'),
      node('div', { class: 'inv-evidence-row' },
        (answer.evidence || []).map(item => node('span', { class: 'inv-evidence-item' },
          evidenceChip(item.id), node('span', { class: 'inv-evidence-kind', text: evidenceLabel(item.kind) }))))));
  }

  // ---------------------------------------------------------------- 绑定与初始化
  function bind() {
    $('invStart').addEventListener('click', startInvestigation);
    $('invFollowupSend').addEventListener('click', sendFollowup);
    $('invFollowup').addEventListener('submit', (event) => { event.preventDefault(); sendFollowup(); });
    $('invResume').addEventListener('click', submitSource);
    $('invCancel').addEventListener('click', cancelRun);
    $('invRetry').addEventListener('click', retryFailed);
    $('invNew').addEventListener('click', enterNewInvestigation);
    $('invReplayOpen').addEventListener('click', openReplay);
    $('invReportSelect').addEventListener('change', (event) => {
      const row = state.reports.find(item => item.id === event.target.value);
      if (row) openReport(row.id, row.case_id || row.id);
    });
    $('invRunSelect').addEventListener('change', (event) => selectRun(event.target.value));
    $('invSource').addEventListener('change', renderCompose);
    $('invSourceResume').addEventListener('change', () => {
      const file = $('invSourceResume').files && $('invSourceResume').files[0];
      setText('invSourceResumeName', file ? '已选择：' + file.name + '（' + Math.ceil(file.size / 1024) + ' KB）' : '');
    });
    $('invDrawerClose').addEventListener('click', closeDrawer);
    const drawer = $('invDrawer');
    drawer.addEventListener('close', () => {
      const ref = state.drawerRef;
      state.pendingFocusRef = ref;
      // 若刷新重建了证据按钮，原触发节点可能已脱离 DOM：回退到同一稳定引用的新按钮
      let target = state.drawerTrigger;
      let connected = false;
      for (let node = target; node; node = node.parentNode) {
        if (node === document) { connected = true; break; }
      }
      if (!connected) {
        target = Array.from(document.querySelectorAll('.inv-ref'))
          .find(button => button.dataset && button.dataset.ref === ref) || null;
      }
      if (target && typeof target.focus === 'function') {
        try { target.focus(); } catch (_) { /* ignore */ }
      }
      state.drawerTrigger = null;
    });
    drawer.addEventListener('click', (event) => { if (event.target === drawer) closeDrawer(); });
    window.addEventListener('beforeunload', () => { stopSubscriptions(); abortActions(); });
    window.addEventListener('pagehide', () => { stopSubscriptions(); abortActions(); });
    document.addEventListener('sg:report', (event) => {
      if (state.mode === 'replay') return;
      const detail = event.detail || {};
      if (!detail.reportId || detail.mode !== 'uploaded') {
        if (detail.reason === 'invalidation') state.invalidatedReportCleared = true;
        // 模拟报告或空报告：清空调查上下文，不提供开始调查；回放仍可用
        resetReportView();
        state.reportId = ''; state.reportLabel = '';
        state.runs = [];
        renderAll();
        return;
      }
      state.invalidatedReportCleared = false;
      const known = state.reports.some(item => item.id === detail.reportId);
      if (!known) {
        state.reports = [{ id: detail.reportId, case_id: detail.caseId || detail.reportId,
          mode: 'uploaded', created: Date.now() }, ...state.reports];
      }
      openReport(detail.reportId, detail.caseId || detail.reportId);
    });
    // 账户切换/退出确认由 workspace.js 统一触发：仅确认后清理；取消保持原视图与订阅；
    // 退出请求失败则恢复原报告/当前调查。
    document.addEventListener('sg:account-switch', (event) => {
      const detail = event.detail || {};
      if (detail.phase === 'pending') {
        if (state.accountSnapshot) return;
        state.accountSwitchRequestId = detail.requestId || 0;
        clearInvestigationForAccountSwitch(detail.action || 'login');
      } else if (detail.phase === 'failed') {
        if (!state.accountSnapshot) return;
        if (detail.requestId && state.accountSwitchRequestId && detail.requestId !== state.accountSwitchRequestId) return;
        state.accountSwitchRequestId = 0;
        restoreAfterAccountFailure(detail.action || 'login');
      } else if (detail.phase === 'success') {
        if (detail.requestId && state.accountSwitchRequestId && detail.requestId !== state.accountSwitchRequestId) return;
        state.accountSwitchRequestId = 0;
        state.accountSnapshot = null;
      }
    });
    document.addEventListener('sg:identity-changed', () => resetForAccountIdentityChange());
  }
  function expose() {
    window.InvestigationUI = {
      available() { return Boolean(state.capabilities && state.capabilities.investigation); },
      openReport(reportId, label) {
        if (!reportId) return;
        if (state.mode === 'replay') {
          state.mode = 'online'; state.replayScenario = null;
        }
        const known = state.reports.find(row => row.id === reportId);
        openReport(reportId, label || (known ? known.case_id : ''));
      },
      currentReportId() { return state.reportId; },
    };
    document.dispatchEvent(new CustomEvent('investigation:ready'));
  }
  function init() {
    if (!$('investigation')) return;
    $('investigation').hidden = false;
    bind();
    expose();
    loadWorkspace();
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();
})();
