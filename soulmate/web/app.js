(() => {
  'use strict';

  const $ = (selector, root = document) => root.querySelector(selector);
  const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));
  const ROLES = ['wake', 'asr', 'llm', 'tts', 'avatar'];
  const ROLE_SHORT = { wake: 'KWS', asr: 'ASR', llm: 'Animus', tts: 'CosyVoice', avatar: 'Avatar' };
  const STAGE_LABEL = { input: '语音输入', asr: 'ASR 转写', llm: '大模型对话', tts: '语音合成' };
  const ORIGIN_LABEL = {
    announcement: '条件播报', kws: 'KWS 唤醒', panel_audio: '面板语音', panel_text: '文本',
    api_audio: 'API 音频', api_text: 'API 文本', api_performance: 'API 表演'
  };
  const TERMINAL = ['succeeded', 'failed'];
  const STATE_LABEL = {
    ready: '在线', ok: '在线', local: '本地', loading: '加载中', disabled: '已停用',
    offline: '离线', error: '异常', watching: '监听中', starting: '启动中',
    queued: '排队中', running: '进行中', succeeded: '已完成', failed: '失败', skipped: '已跳过'
  };
  const VIEW_META = {
    overview: ['总览', '语音链路与运行状态'],
    studio: ['语音实验', '说一句话，或打一行字，看看声音怎样穿过语音链路。'],
    output: ['语音输出', '统一管理对话回复和条件播报的语音合成与播放。'],
    modules: ['模块管理', '统一管理五个项目的连接、参数与远端设置。'],
    announcements: ['条件语句', '在服务启动/退出与 CosyVoice 显存搬运时，播放你为每个条件配置的语句。'],
    api: ['API 管理', '管理外部调用的访问权限、密钥和调用记录。'],
    runs: ['运行记录', '每一次语音的来龙去脉都保存在本地。']
  };
  const state = {
    view: 'overview', config: null, adapters: null, server: null, status: null,
    runs: [], runsSummary: null, selectedRole: 'wake', drafts: {}, remote: {},
    remoteErrors: {}, moduleLaunch: {}, moduleLaunchErrors: {}, moduleBusy: {}, bulkBusy: false, activeRun: null, activeTimer: null, seenKws: new Set(),
    seenRuns: new Set(), autoplayed: new Set(), mic: null, micTimer: null,
    recording: false, micStart: 0, runsSignature: '', loaded: false, autoPlay: false,
    offloadBusy: false, editorBusy: false, editorIdle: true, editor: null,
    eventOptions: [], announcementPolling: false, lastAnnouncementAudio: '', lastAnnouncementObjectUrl: ''
  };
  let toastTimer = null;
  let bulkNoticeTimer = null;
  let pollingStarted = false;
  let announcementUnlockArmed = false;

  function esc(value) {
    return String(value ?? '').replace(/[&<>"']/g, (ch) => (
      { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch]
    ));
  }

  const clone = (value) => JSON.parse(JSON.stringify(value));

  function lines(value) {
    return esc(value).replace(/\n/g, '<br>');
  }

  function isTerminal(status) {
    return TERMINAL.includes(status);
  }

  function formatTime(value) {
    if (!value) return '—';
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return '—';
    return date.toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit' });
  }

  function stageDuration(stage) {
    if (!stage || !stage.started_at || !stage.finished_at) return '';
    const ms = new Date(stage.finished_at).getTime() - new Date(stage.started_at).getTime();
    if (Number.isNaN(ms) || ms < 0) return '';
    if (ms < 1000) return Math.round(ms) + ' ms';
    return (ms / 1000).toFixed(ms < 10000 ? 1 : 0) + ' s';
  }

  function token() {
    return localStorage.getItem('soulmate_token') || '';
  }

  function authHeaders(extra = {}) {
    const headers = { ...extra };
    if (token()) headers['X-SoulMate-Token'] = token();
    return headers;
  }

  function toast(message, kind) {
    const el = $('#toast');
    el.textContent = message;
    el.className = 'toast is-visible' + (kind === 'error' ? ' is-error' : '');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.remove('is-visible'), 4500);
  }

  function openTokenModal(message) {
    $('#token-message').textContent = message || '这个 SoulMate 实例设置了访问令牌。';
    $('#token-modal').hidden = false;
    $('#token-input').value = token();
    setTimeout(() => $('#token-input').focus(), 30);
  }

  function closeTokenModal() {
    $('#token-modal').hidden = true;
  }

  async function request(path, options = {}) {
    const headers = authHeaders(options.headers || {});
    let body = options.body;
    if (body && !(body instanceof FormData) && typeof body !== 'string') {
      headers['Content-Type'] = 'application/json';
      body = JSON.stringify(body);
    }
    const response = await fetch(path, { ...options, headers, body });
    if (response.status === 401) {
      openTokenModal('这个 SoulMate 实例需要访问令牌。');
      throw new Error('需要访问令牌');
    }
    const text = await response.text();
    let data = null;
    try { data = text ? JSON.parse(text) : null; } catch { data = text; }
    if (!response.ok) {
      const detail = data && data.detail ? data.detail : (typeof data === 'string' ? data : response.statusText);
      const error = new Error(detail || `请求失败 (${response.status})`);
      error.status = response.status;
      throw error;
    }
    return data;
  }

  function roleMeta(role) {
    return state.adapters ? state.adapters.find((item) => item.role === role) : null;
  }

  function kindMeta(role, kind) {
    const meta = roleMeta(role);
    return meta ? meta.kinds.find((item) => item.kind === kind) : null;
  }

  function defaultOptions(meta) {
    const options = {};
    if (meta) {
      meta.option_fields.forEach((field) => { options[field.key] = clone(field.default); });
    }
    return options;
  }

  function healthFor(role) {
    return state.status && state.status.modules ? state.status.modules.find((item) => item.role === role) : null;
  }

  function ttsOffloadInfo() {
    const item = healthFor('tts');
    const offload = item && item.info && item.info.offload;
    return { item, offload: offload && typeof offload === 'object' ? offload : null };
  }

  function updateOffloadToggle() {
    const button = $('#sidebar-offload-toggle');
    if (!button) return;
    const label = $('#sidebar-offload-state');
    const { item, offload } = ttsOffloadInfo();
    const setText = (text) => { if (label) label.textContent = text; };
    button.classList.remove('is-on');
    button.setAttribute('aria-pressed', 'false');
    if (!item) {
      setText('未检测到 CosyVoice');
      button.disabled = true;
      button.title = '还没有 TTS 模块状态';
      return;
    }
    if (!item.enabled) {
      setText('CosyVoice 已停用');
      button.disabled = true;
      button.title = 'TTS 模块已停用';
      return;
    }
    if (!item.ok) {
      setText('CosyVoice 离线');
      button.disabled = true;
      button.title = 'CosyVoice 服务当前不可达';
      return;
    }
    if (!offload) {
      setText('当前 TTS 不支持显存搬运');
      button.disabled = true;
      button.title = '当前适配器没有提供显存搬运接口';
      return;
    }
    const loaded = !!offload.loaded;
    const paused = !!offload.paused;
    const active = Number(offload.active_requests || 0);
    const stateName = offload.state || '';
    let text;
    let disabled = !!state.offloadBusy;
    if (state.offloadBusy) text = '正在搬运…';
    else if (stateName === 'loading') { text = '正在加载到显存…'; disabled = true; }
    else if (stateName === 'offloading') { text = '正在释放显存…'; disabled = true; }
    else if (paused && !loaded) { text = '游戏保护中 · 暂不加载'; disabled = true; }
    else if (loaded) text = active ? '合成中 · 点击释放显存' : '已占用显存 · 点击释放';
    else if (stateName === 'error') text = '状态异常 · 点击重试加载';
    else text = '已换出到内存 · 点击加载';
    button.disabled = disabled;
    button.classList.toggle('is-on', loaded);
    button.setAttribute('aria-pressed', loaded ? 'true' : 'false');
    button.title = disabled ? text : (loaded ? '点击把模型释放到内存' : '点击把模型加载到显存');
    setText(text);
  }

  function healthDot(item) {
    if (!item || item.status === 'disabled') return '';
    if (item.ok) return 'is-ok';
    return ['starting', 'loading'].includes(item.status) ? 'is-warn' : 'is-err';
  }

  function healthText(item) {
    if (!item) return '等待检测';
    if (!item.enabled) return '已停用';
    if (item.ok) return STATE_LABEL[item.status] || '在线';
    return STATE_LABEL[item.status] || '离线';
  }

  function initDraft(role) {
    const module = state.config && state.config.modules ? state.config.modules[role] : null;
    if (!module) return;
    state.drafts[role] = {
      kind: module.kind,
      enabled: module.enabled,
      base_url: module.base_url,
      options: clone(module.options || {}),
      launch: clone(module.launch || {}),
      api_key: '',
      clear_api_key: false,
      has_api_key: module.has_api_key,
      api_key_preview: module.api_key_preview,
      wake_words: role === 'wake' ? ((state.config.wake_words || []).join('\n')) : ''
    };
  }

  function initDrafts() {
    ROLES.forEach(initDraft);
  }

  function setVersion() {
    const version = state.server && state.server.version ? state.server.version : '0.1.0';
    $('#sidebar-version').textContent = 'v' + version;
  }

  function showBootError(message) {
    $('#top-status').innerHTML = '<span class="status-dot is-err"></span><span>无法连接 SoulMate</span>';
    $('#overview-feedback').innerHTML = `<div class="card"><div class="empty-state"><div class="empty-orb"></div><h3>还没有连上 SoulMate</h3><p>${esc(message)}</p><button class="btn btn-primary" data-retry-boot>重试</button></div></div>`;
  }

  function updateTopStatus() {
    const modules = (state.status && state.status.modules) || [];
    const active = modules.filter((item) => item.enabled);
    const ok = active.filter((item) => item.ok).length;
    const dot = $('#top-status .status-dot');
    const label = $('#top-status span:last-child');
    if (!dot || !label) return;
    dot.className = 'status-dot ' + (active.length && ok === active.length ? 'is-ok' : (ok > 0 ? 'is-warn' : 'is-err'));
    const starting = active.some(item => ['starting', 'loading'].includes(item.status));
    label.textContent = !active.length ? '没有启用的模块' : (ok === active.length ? `SoulMate 在线 · ${ok}/${active.length} 模块就绪` : `${starting ? '模块启动中' : '部分模块离线'} · ${ok}/${active.length} 就绪`);
  }

  function updateStudioWatch() {
    const badge = $('#studio-watch-badge');
    if (!badge) return;
    const watcher = state.status && state.status.watcher ? state.status.watcher : {};
    const name = watcher.state || 'disabled';
    badge.textContent = name === 'watching' ? 'KWS 监听中' : (name === 'error' ? 'KWS 异常' : (name === 'starting' ? 'KWS 启动中' : 'KWS 未监听'));
  }

  function updateModuleDots() {
    $$('.module-tab').forEach((tab) => {
      const dot = tab.querySelector('.status-dot');
      if (!dot) return;
      dot.className = 'status-dot ' + healthDot(healthFor(tab.dataset.moduleTab));
    });
    const badge = $('#module-form-wrap .module-head .badge');
    if (badge) {
      const health = healthFor(state.selectedRole);
      badge.className = `badge ${health?.ok ? 'ok' : 'muted'}`;
      badge.textContent = healthText(health);
    }
  }

  async function boot() {
    try {
      const configData = await request('/api/config');
      state.config = configData.config;
      state.server = configData.server;
      const adaptersData = await request('/api/adapters');
      const statusData = await request('/api/status');
      const runsData = await request('/api/runs?limit=50');
      state.adapters = adaptersData.roles || [];
      state.eventOptions = configData.event_options || [];
      state.status = statusData;
      state.runs = runsData.runs || [];
      state.runsSummary = runsData.summary || null;
      state.seenKws = new Set(state.runs.filter((run) => run.origin === 'kws').map((run) => run.id));
      state.seenRuns = new Set(state.runs.filter(run => isTerminal(run.status)).map(run => run.id));
      initDrafts();
      setVersion();
      updateTopStatus();
      updateOffloadToggle();
      updateStudioWatch();
      closeTokenModal();
      state.loaded = true;
      navigate(state.view || 'overview');
      startPolling();
    } catch (err) {
      if (err.message !== '需要访问令牌') showBootError(err.message || '无法连接');
    }
  }

  function startPolling() {
    if (pollingStarted) return;
    pollingStarted = true;
    setInterval(refreshStatus, 5000);
    setInterval(pollRuns, 3000);
    setInterval(pollReportAccess, 5000);
    setInterval(pollAnnouncements, 1000);
    pollAnnouncements();
  }

  async function refreshStatus() {
    if (!state.loaded) return;
    try {
      state.status = await request('/api/status');
      updateTopStatus();
      updateOffloadToggle();
      updateStudioWatch();
      updateModuleDots();
      renderAvatarDisplay();
      if (state.view === 'overview') renderOverview();
      if (state.view === 'modules' && state.selectedRole === 'avatar') loadRemote('avatar');
      if (state.view === 'modules' && state.selectedRole === 'tts' && $('#cosy-editor')) refreshEditor();
    } catch (err) {
      /* keep the last known status */
    }
  }

  function navigate(view) {
    if (state.view === 'modules' && view === 'output') captureModuleForm(state.selectedRole);
    if (state.view === 'api' && view !== 'api') resetReportAccess();
    state.view = VIEW_META[view] ? view : 'overview';
    $$('.nav-btn').forEach((btn) => {
      const active = btn.dataset.view === state.view;
      btn.classList.toggle('is-active', active);
      if (active) btn.setAttribute('aria-current', 'page');
      else btn.removeAttribute('aria-current');
    });
    $$('[data-view-panel]').forEach((panel) => panel.classList.toggle('is-active', panel.dataset.viewPanel === state.view));
    const meta = VIEW_META[state.view];
    $('#page-title').textContent = meta[0];
    $('#page-subtitle').textContent = meta[1];
    if (state.view === 'overview') renderOverview();
    if (state.view === 'studio') {
      renderStudioRecent();
      updateStudioWatch();
    }
    if (state.view === 'modules') {
      renderModuleTabs();
      renderModuleForm();
      renderPipelinePanel();
      loadRemote(state.selectedRole);
    }
    if (state.view === 'output' && state.loaded) renderOutput();
    if (state.view === 'announcements' && !$('#announcement-rows').childElementCount) renderAnnouncements();
    if (state.view === 'api') {
      $('#report-base').textContent = window.location.origin;
      pollReportAccess();
    }
    if (state.view === 'runs') renderRuns();
    if (window.scrollY > 0) $('#main').scrollIntoView({ behavior: 'instant' });
  }

  const reportKinds = ['audio', 'text', 'performance'];
  let reportPending = null;
  let reportForbidden = false;

  function resetReportAccess() {
    reportPending = null; // Invalidate late responses, including one-time keys.
    reportForbidden = false;
    $('#report-key').textContent = '';
    $('#report-secret').hidden = true;
    $('#report-preview').textContent = '—';
    $('#report-state').textContent = '正在读取…';
    $('#report-enabled').checked = false;
    $('#report-enabled').disabled = $('#report-rotate').disabled = true;
    $('#report-refresh').disabled = false;
    $('#report-error').hidden = true;
    $('#report-recent').replaceChildren();
    for (const kind of reportKinds) $(`#report-${kind}`).textContent = '—';
  }

  function renderReportAccess(data) {
    $('#report-enabled').checked = data.enabled;
    $('#report-enabled').disabled = false;
    $('#report-state').textContent = data.enabled ? '已开启' : '已关闭';
    $('#report-rotate').disabled = !data.key_preview;
    // The full key lives only in this view, never in a poll response or storage.
    if (data.key || data.key_preview !== $('#report-preview').textContent) {
      $('#report-key').textContent = data.key || '';
      $('#report-secret').hidden = !data.key;
    }
    $('#report-preview').textContent = data.key_preview || '尚未生成';
    for (const kind of reportKinds) $(`#report-${kind}`).textContent = data.counts[kind];
    $('#report-recent').innerHTML = data.recent.map(run => `
      <div class="report-entry">
        <span>${esc(ORIGIN_LABEL[`api_${run.kind}`] || run.kind)}</span>
        <time>${esc(formatTime(run.created_at))}</time>
        <span>来源 IP：${esc(run.client)}</span>
        <code>ID：${esc(run.id)}</code>
        <span class="badge status-${esc(run.status)}">${esc(STATE_LABEL[run.status] || run.status)}</span>
      </div>`).join('') || '<div class="empty-state"><p>暂无外部调用记录。</p></div>';
  }

  function pollReportAccess() {
    if (state.view === 'api' && !document.hidden && !reportForbidden) updateReportAccess();
  }

  async function updateReportAccess(action = 'refresh') {
    const toggle = $('#report-enabled');
    const rotate = $('#report-rotate');
    const refresh = $('#report-refresh');
    const error = $('#report-error');
    const writing = action !== 'refresh';
    if (reportPending && !writing) return;
    if (action === 'rotate' && !window.confirm('确定重置 API 密钥？旧密钥将立即失效，所有调用方都需要更新密钥。')) return;
    const options = { cache: 'no-store' };
    if (action === 'toggle') Object.assign(options, { method: 'PUT', body: { enabled: toggle.checked } });
    if (action === 'rotate') options.method = 'POST';
    refresh.disabled = true;
    const canRotate = !rotate.disabled;
    if (writing) toggle.disabled = rotate.disabled = true;
    const pending = request(action === 'rotate' ? '/api/report-access/rotate' : '/api/report-access', options);
    reportPending = pending; // A write supersedes any older poll.
    try {
      const data = await pending;
      if (reportPending !== pending) return;
      reportForbidden = false;
      error.hidden = true;
      renderReportAccess(data);
      if (writing) toast(action === 'rotate' ? 'API 密钥已重置' : (data.enabled ? '已开启外部调用' : '已关闭外部调用'));
    } catch (err) {
      if (reportPending !== pending) return;
      if (err.status === 403) {
        resetReportAccess();
        reportForbidden = true;
        $('#report-state').textContent = '仅限本机';
        error.textContent = '只能在运行 SoulMate 的设备上管理 API。请在该设备上通过本机地址打开面板。';
      } else {
        if (action === 'toggle') toggle.checked = !toggle.checked;
        if (writing) { toggle.disabled = false; rotate.disabled = !canRotate; }
        if (toggle.disabled) $('#report-state').textContent = '无法读取';
        error.textContent = `无法${writing ? '更新' : '读取'} API 设置：${err.message}`;
        if (writing) toast(error.textContent, 'error');
      }
      error.hidden = false;
    } finally {
      if (reportPending === pending) {
        reportPending = null;
        refresh.disabled = false;
      }
    }
  }

  async function copyReportKey() {
    try {
      await navigator.clipboard.writeText($('#report-key').textContent);
      toast('密钥已复制');
    } catch {
      toast('浏览器未允许复制，请选中完整密钥后手动复制。', 'error');
    }
  }

  async function pollRuns() {
    if (!state.loaded) return;
    try {
      const data = await request('/api/runs?limit=50');
      const newKws = (data.runs || []).filter((run) => run.origin === 'kws' && !state.seenKws.has(run.id));
      state.runs = data.runs || [];
      state.runsSummary = data.summary || null;
      state.runs.forEach((run) => state.seenKws.add(run.id));
      for (const run of [...state.runs].reverse()) {
        if (!['api_audio', 'api_text', 'api_performance'].includes(run.origin)) continue;
        if (!isTerminal(run.status) || state.seenRuns.has(run.id)) continue;
        state.seenRuns.add(run.id);
        if (run.status === 'succeeded' && run.output_audio_url && run.audio_output === 'browser' && state.autoPlay) {
          reportPlayback = reportPlayback.then(() => playReportAudio(run));
        }
      }
      if (state.view === 'studio') {
        renderStudioRecent();
        if (newKws.length && (!state.activeRun || isTerminal(state.activeRun.status))) {
          setActiveRun(newKws[0], true);
        }
      }
      if (state.view === 'overview') renderOverview();
      if (state.view === 'runs') {
        const signature = state.runs.map((run) => `${run.id}:${run.status}`).join('|');
        if (signature !== state.runsSignature) renderRuns();
      }
    } catch (err) {
      /* the next poll will retry */
    }
  }

  function playbackBadges(run) {
    const badges = [];
    if (run.audio_output === 'system') badges.push('<span class="tiny-badge">系统播放</span>');
    if (run.audio_output === 'avatar') badges.push('<span class="tiny-badge">Avatar 播放</span>');
    if (run.origin === 'announcement') badges.push(`<span class="tiny-badge">${esc(eventDef(run.event)?.label || run.event)}</span>`);
    if (run.audio_output === 'manual') badges.push('<span class="tiny-badge">手动回放</span>');
    if (run.tts_streaming) badges.push('<span class="tiny-badge">流式合成</span>');
    if (Number.isFinite(run.tts_first_pcm_ms)) badges.push(`<span class="tiny-badge">首包 ${run.tts_first_pcm_ms} ms</span>`);
    if (run.tts_live) {
      badges.push(`<span class="tiny-badge">边生成边说 · ${run.avatar?.segments?.length || 0} 段</span>`);
    } else if (run.avatar?.segments?.length) {
      badges.push(`<span class="tiny-badge">表演时间线 · ${run.avatar.segments.length} 段</span>`);
    } else if (run.tts_segmented) {
      const count = Number(run.tts_segments);
      badges.push(count > 1 ? `<span class="tiny-badge">分句合成 ${count} 段</span>` : '<span class="tiny-badge">分句合成</span>');
    }
    if (run.avatar_active) badges.push('<span class="tiny-badge">虚拟形象</span>');
    if (run.avatar && Array.isArray(run.avatar.actions) && run.avatar.actions.length) {
      const names = run.avatar.actions
        .slice(0, 3)
        .map((item) => (item && item.name ? esc(item.name) : ''))
        .filter(Boolean)
        .join(' / ');
      if (names) badges.push(`<span class="tiny-badge">动作 ${names}</span>`);
    }
    return badges.join('');
  }

  function runSummaryHtml(run) {
    const transcript = run.transcript || (run.input && run.input.text) || run.transcript_raw || '';
    const reply = run.reply || run.partial_reply || '';
    const title = transcript ? transcript.slice(0, 38) : '等待转写…';
    const replyHtml = reply ? `<div class="run-body"><div class="message-box reply"><span class="message-label">SoulMate</span><div class="reply-text">${lines(reply.slice(0, 180))}</div></div></div>` : '';
    return `<div class="run-card"><div class="run-head"><div class="run-title"><span class="badge origin ${esc(run.origin)}">${esc(ORIGIN_LABEL[run.origin] || run.origin)}</span><strong>${esc(title)}</strong><span class="run-id">${esc(run.id)}</span></div><span class="run-time">${esc(formatTime(run.created_at))}</span></div><div class="run-meta"><span class="badge status-${esc(run.status)}">${esc(STATE_LABEL[run.status] || run.status)}</span>${playbackBadges(run)}</div>${replyHtml}</div>`;
  }

  const moduleIcons = {
    wake: 'M9 5a10 10 0 0 0 0 14M15 5a10 10 0 0 1 0 14M10 9a4 4 0 0 0 0 6M14 9a4 4 0 0 1 0 6M12 12h.1',
    asr: 'M3 10v4m4-8v12m5-16v20m5-15v10m4-7v4',
    llm: 'M12 2Q13 11 22 12Q13 13 12 22Q11 13 2 12Q11 11 12 2ZM19 3v4m-2-2h4',
    tts: 'M3 9h4l6-5v16l-6-5H3ZM16 9q3 3 0 6M19 6q6 6 0 12',
    avatar: 'M16 8a4 4 0 1 1-8 0 4 4 0 0 1 8 0ZM4 21a8 6 0 0 1 16 0Z'
  };

  function updatePipeline() {
    const grid = $('.pipeline-grid');
    if (!grid.childElementCount) {
      grid.innerHTML = ROLES.map((role, i) => `
        <button class="pipe-step" data-goto-role="${role}">
          <span class="pipe-top"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="${moduleIcons[role]}"/></svg>
            <span class="pipe-name">${ROLE_SHORT[role]}</span><span class="pipe-num">0${i + 1}</span>
          </span>
          <span class="pipe-kind"></span>
          <span class="pipe-kind startup-time" hidden></span>
          <span class="pipe-foot"><span class="pipe-status"><span class="status-dot"></span><span></span></span><span class="latency"></span></span>
        </button>`).join('');
    }
    for (const button of grid.children) {
      const role = button.dataset.gotoRole;
      const item = healthFor(role);
      const kind = item?.kind || state.config.modules[role]?.kind;
      const name = ROLE_SHORT[role];
      const label = (roleMeta(role)?.label || '').replace(name, '').trim();
      const adapter = kind?.toLowerCase() === name.toLowerCase() ? '' : kind;
      $('.pipe-kind', button).textContent = [label, adapter].filter(Boolean).join(' · ') || kind || '—';
      $('.status-dot', button).className = 'status-dot ' + healthDot(item);
      $('.pipe-status span:last-child', button).textContent = healthText(item);
      const timing = $('.startup-time', button);
      const stages = item?.info?.startup_ms;
      const seconds = ms => (ms / 1000).toFixed(1) + ' 秒';
      const measured = Number.isFinite(stages?.total) ? stages.total : null;
      timing.textContent = item?.ok && measured !== null ? `初始化 ${seconds(measured)}` :
        item?.ok && Number.isFinite(item.launch_ms) ? `检测就绪 ${seconds(item.launch_ms)}` :
        ['starting', 'loading'].includes(item?.status) && Number.isFinite(item.waiting_ms) ? `已等待 ${seconds(item.waiting_ms)}` : '';
      timing.hidden = !timing.textContent;
      timing.title = Object.entries(stages || {}).filter(([, ms]) => Number.isFinite(ms))
        .map(([key, ms]) => `${key}: ${Math.round(ms)} ms`).join(' · ');
      $('.latency', button).textContent = item?.latency_ms == null ? '—' : `${Math.round(item.latency_ms)} ms`;
    }
  }

  function renderOverview() {
    if (!state.loaded) return;
    const watcher = (state.status && state.status.watcher) || {};
    const summary = (state.status && state.status.summary) || state.runsSummary || { total: 0, active: 0, succeeded: 0, failed: 0 };
    const watcherText = watcher.state === 'watching' ? '监听中' : ({ error: '异常', starting: '启动中', disabled: '未启用', stopped: '已停止' }[watcher.state] || '未监听');
    const recent = state.runs.slice(0, 3).map(runSummaryHtml).join('') || '<div class="empty-state"><p>还没有对话记录。</p></div>';
    $('#overview-feedback').hidden = true;
    $('#overview-content').hidden = false;
    updatePipeline();
    const stats = [['累计运行', summary.total], ['已完成', summary.succeeded], ['失败', summary.failed], ['进行中', summary.active]];
    $('.stat-row').innerHTML = stats.map(([title, value]) => `
      <div class="stat-card"><span>${title}</span><strong>${Number(value || 0)}</strong></div>`).join('');
    $('#watch-state').textContent = watcherText;
    $('.watcher-lines').innerHTML = `
      <div><span>最近轮询</span><strong>${esc(formatTime(watcher.last_poll_at))}</strong></div>
      <div><span>已触发对话</span><strong>${Number(watcher.triggered || 0)}</strong></div>
      <div><span>最近错误</span><strong>${esc(watcher.last_error || '无')}</strong></div>`;
    $('.recent-block').innerHTML = recent;
  }

  function stageHtml(run, compact = false) {
    const items = (run.stages || []).map((stage) => {
      const detail = stage.error || stage.detail || '';
      const time = stageDuration(stage);
      return `<div class="stage-pill ${esc(stage.status)}" title="${esc(detail)}"><span class="stage-label">${esc(STAGE_LABEL[stage.key] || stage.key)}${time ? `<span class="stage-time">${esc(time)}</span>` : ''}</span><span class="stage-detail">${esc(detail)}</span></div>`;
    }).join('');
    return `<div class="stage-flow${compact ? ' compact' : ''}">${items}</div>`;
  }

  function timelineHtml(run) {
    const parts = run.avatar?.segments;
    if (!Array.isArray(parts) || !parts.length || !run.output_audio_url) return '';
    const rows = parts.map((part) => {
      const ms = Number(part.start_ms) || 0;
      const stamp = `${Math.floor(ms / 60000)}:${String(Math.floor(ms / 1000) % 60).padStart(2, '0')}.${String(ms % 1000).padStart(3, '0')}`;
      const cues = [part.voice, part.speed && `${part.speed}×`, ...(part.actions || []).map(a => a.name)];
      return `<button type="button" data-beat-ms="${ms}" title="从这里回放语音">
        <time>${stamp}</time><span>${esc(part.text)}</span><small>${esc(cues.filter(Boolean).join(' · '))}</small>
      </button>`;
    }).join('');
    return `<details class="performance"><summary>表演时间线 · ${parts.length} 段</summary>${rows}</details>`;
  }

  function runCardHtml(run) {
    const transcript = run.transcript || run.transcript_raw || (run.input && run.input.text) || '';
    const reply = run.reply || run.partial_reply || '';
    const outputAudio = run.output_audio_url ? `<div class="run-audio"><span class="message-label">合成语音</span><audio class="output-audio" controls preload="none" data-audio-url="${esc(run.output_audio_url)}"></audio></div>` : '';
    const inputUrl = run.input && run.input.audio_url ? run.input.audio_url : '';
    const inputAudio = inputUrl ? `<div class="run-audio"><span class="message-label">输入音频</span><audio class="input-audio" controls preload="none" data-audio-url="${esc(inputUrl)}"></audio></div>` : '';
    const audio = outputAudio + inputAudio;
    const body = [];
    const inputLabel = run.origin === 'announcement' ? '播报语句' : ['panel_text', 'api_text', 'api_performance'].includes(run.origin) ? '输入' : '识别';
    if (transcript || !isTerminal(run.status)) body.push(`<div class="message-box prompt"><span class="message-label">${inputLabel}</span><div class="transcript-text">${transcript ? lines(transcript) : '等待转写…'}</div></div>`);
    if (reply || !isTerminal(run.status)) body.push(`<div class="message-box reply"><span class="message-label">SoulMate</span><div class="reply-text${run.reply ? '' : ' partial'}">${reply ? lines(reply) : '等待回复…'}</div></div>`);
    if (run.error) body.push(`<div class="run-error">${esc(run.error)}</div>`);
    return `<article class="run-card"><div class="run-head"><div class="run-title"><span class="badge origin ${esc(run.origin)}">${esc(ORIGIN_LABEL[run.origin] || run.origin)}</span><strong>${esc((transcript || '等待输入').slice(0, 44))}</strong><span class="run-id">${esc(run.id)}</span></div><span class="run-time">${esc(formatTime(run.created_at))}</span></div><div class="run-meta"><span class="badge status-${esc(run.status)}">${esc(STATE_LABEL[run.status] || run.status)}</span>${run.model ? `<span class="tiny-badge">${esc(run.model)}</span>` : ''}${playbackBadges(run)}</div>${stageHtml(run, true)}${body.join('')}${timelineHtml(run)}${audio}</article>`;
  }

  async function loadAudio(el, url) {
    if (el._audioLoad) return el._audioLoad;
    if (!url || el.dataset.loaded === '1') return;
    el.dataset.loaded = '1';
    el._audioLoad = (async () => {
      try {
        const response = await fetch(url, { headers: authHeaders() });
        if (!response.ok) throw new Error('audio');
        const blob = await response.blob();
        el.src = URL.createObjectURL(blob);
      } catch (err) {
        el.src = url;
      } finally {
        el._audioLoad = null;
      }
    })();
    return el._audioLoad;
  }

  function hydrateAudio(root) {
    $$('audio[data-audio-url]', root).forEach((el) => loadAudio(el, el.dataset.audioUrl));
  }

  function renderRuns() {
    const list = $('#runs-list');
    const summary = state.runsSummary || (state.status && state.status.summary) || {};
    $('#runs-summary').innerHTML = `<span class="badge">全部 ${Number(summary.total || state.runs.length)}</span><span class="badge">已完成 ${Number(summary.succeeded || 0)}</span><span class="badge">失败 ${Number(summary.failed || 0)}</span><span class="badge">进行中 ${Number(summary.active || 0)}</span>`;
    state.runsSignature = state.runs.map((run) => `${run.id}:${run.status}`).join('|');
    if (!state.runs.length) {
      list.innerHTML = '<div class="card"><div class="empty-state"><p>还没有运行记录。去语音实验说第一句话吧。</p></div></div>';
      return;
    }
    list.innerHTML = state.runs.map(runCardHtml).join('');
    hydrateAudio(list);
  }

function renderModuleTabs() {
    const wrap = $('#module-tabs');
    wrap.innerHTML = ROLES.map((role) => {
      const meta = roleMeta(role);
      const active = state.selectedRole === role ? ' is-active' : '';
      return `<button class="module-tab${active}" role="tab" aria-selected="${state.selectedRole === role}" data-module-tab="${role}"><span class="status-dot ${healthDot(healthFor(role))}"></span><span>${esc(meta ? meta.label : role)}</span></button>`;
    }).join('');
  }

  function renderModuleForm() {
    const role = state.selectedRole;
    const meta = roleMeta(role);
    const draft = state.drafts[role];
    const kind = kindMeta(role, draft ? draft.kind : '');
    const health = healthFor(role);
    if (!meta || !draft) return;
    const kinds = meta.kinds.map((item) => `<option value="${esc(item.kind)}" ${item.kind === draft.kind ? 'selected' : ''}>${esc(item.label)}</option>`).join('');
    const options = JSON.stringify(draft.options || {}, (key, value) =>
      (role === 'tts' && ['voice', 'speed'].includes(key)) || (draft.kind === 'asr' && key === 'backend') ? undefined : value, 2);
    const apiHint = draft.has_api_key ? `已保存：${esc(draft.api_key_preview || '')}。留空保持不变。` : '未设置。仅在反向代理要求鉴权时填写。';
    const manual = draft.kind === 'manual';
    const launch = draft.launch || {};
    const launchInfo = kind && kind.launch ? kind.launch : { supported: false, project_hint: '', host_supported: false };
    const launchable = !!launchInfo.supported;
    const launchNote = launchable && !launchInfo.host_supported ? '<div class="launch-note">该模块的启动脚本固定监听 0.0.0.0；绑定 IP 仅用于同步上面的服务地址。</div>' : '';
    const wakeWordsSection = role === 'wake' ? `
        <div class="launch-section lexicon-section">
          <div class="launch-head">
            <div><span class="eyebrow">WAKE WORDS</span><h3>唤醒词词表</h3></div>
            <span class="tiny-badge">${draft.kind === 'kws' ? '可同步到 KWS' : '仅用于剥离转写前缀'}</span>
          </div>
          <div class="field is-full">
            <span class="field-label">唤醒词（每行一个）</span>
            <textarea name="wake_words" rows="3" spellcheck="false" placeholder="你好小智">${esc(draft.wake_words || '')}</textarea>
            <div class="help">SoulMate 用这份词表剥离转写开头的唤醒词。KWS 自己的关键词文件不会自动跟随这里；点击“同步并重启 KWS”会写入本地 KWS 项目的 <code>config/keywords_raw.txt</code>、重建关键词，并完整重启 KWS 服务进程（KWS 的“重启内核”会复用旧的关键词检测器，不会重载词表）。</div>
          </div>
          <div class="module-actions">
            <button class="btn btn-ghost" type="button" id="wake-sync-btn" ${draft.kind === 'kws' ? '' : 'disabled'}>同步并重启 KWS</button>
            <span class="spacer"></span>
            <span class="hint">请先在“本地服务管理”中填写 KWS 项目路径</span>
          </div>
          <div class="process-status" id="wake-sync-result"></div>
        </div>` : '';
    const html = `
      <div class="module-head">
        <div><span class="eyebrow">MODULE / ${esc(role.toUpperCase())}</span><h2>${esc(meta.label)}</h2><p>${esc(meta.description)}</p></div>
        <span class="badge ${health && health.ok ? 'ok' : 'muted'}">${esc(healthText(health))}</span>
      </div>
      ${role === 'avatar' ? '<div id="avatar-display" class="remote-block"></div>' : ''}
      <form id="module-form" class="module-form">
        <div class="form-grid">
          <div class="field">
            <span class="field-label">适配器</span>
            <select name="kind">${kinds}</select>
            <div class="help">${esc(kind ? kind.description : '')}</div>
          </div>
          <div class="field">
            <span class="field-label">服务地址（Base URL）</span>
            <input type="url" name="base_url" value="${esc(draft.base_url || '')}" placeholder="${esc(kind ? kind.default_base_url : '')}" ${manual ? 'disabled' : ''}>
            <div class="help">${manual ? '手动模式不需要服务地址。' : '切换适配器会重置为新类型的默认地址与选项。'}</div>
          </div>
          <div class="field is-full">
            <label class="check-line"><input type="checkbox" name="enabled" ${draft.enabled ? 'checked' : ''}><span>启用此模块</span><small>停用后管线会在对应阶段失败；KWS 停用会停止监听。</small></label>
          </div>
          <div class="field is-full">
            <span class="field-label">API Key（可选）</span>
            <input type="password" name="api_key" value="${esc(draft.api_key || '')}" autocomplete="off" placeholder="留空保持不变">
            <div class="help">${apiHint}</div>
            <label class="check-line"><input type="checkbox" name="clear_api_key" ${draft.clear_api_key ? 'checked' : ''}><span>清除已保存的密钥</span></label>
          </div>
          ${draft.kind === 'asr' ? `<label class="field is-full"><span class="field-label">本地推理后端</span>
            <select name="asr_backend">${selectOptions({funasr: 'FunASR（默认）', onnx_cpu: 'ONNX · CPU', onnx_cuda: 'ONNX · CUDA', onnx_int8: 'ONNX · CPU INT8（实验）'}, draft.options.backend || 'funasr')}</select>
            <small class="help">切换后需保存并重启 ASR。请先导出 ONNX 权重；下方远端状态显示实际使用的后端。</small></label>` : ''}
          <div class="field is-full">
            <span class="field-label">管线选项（JSON）</span>
            <textarea name="options_json" spellcheck="false">${esc(options)}</textarea>
            ${role === 'tts' ? '<button type="button" class="text-btn" data-view="output">在语音输出中设置音色、语速和播放方式 →</button>' : '<div class="help">字段和取值随适配器变化，保存时会按当前适配器校验。</div>'}
          </div>
        </div>
        <div class="module-actions">
          <button class="btn btn-primary" type="submit">保存配置</button>
          <button class="btn btn-ghost" type="button" id="module-test-btn">测试连接</button>
          <span class="spacer"></span>
          <span class="hint" id="module-dirty-hint"></span>
        </div>
        <div id="module-test-result" class="test-result" hidden></div>
        ${wakeWordsSection}
      </form>`;
    $('#module-form-wrap').innerHTML = html;
    $('#launch-panel').innerHTML = `
      <div class="launch-head">
        <div><span class="eyebrow">LOCAL SERVICE</span><h3>本地服务管理</h3></div>
        <span class="tiny-badge">${launchable ? '本地进程' : '当前适配器不支持'}</span>
      </div>
      <div class="form-grid">
        <div class="field is-full">
          <span class="field-label">项目路径</span>
          <input type="text" form="module-form" name="launch_project_path" value="${esc(launch.project_path || '')}" placeholder="${esc(launchable ? (launchInfo.project_hint || '项目根目录') : '当前适配器不支持本地启动')}" ${launchable ? '' : 'disabled'}>
          <div class="help">${launchable ? '记录该模块项目的仓库根目录；启动时会使用该项目自带的启动脚本。' : '当前适配器没有对应的本地项目。'}</div>
        </div>
        <div class="field">
          <span class="field-label">绑定 IP</span>
          <input type="text" form="module-form" name="launch_host" value="${esc(launch.host || '127.0.0.1')}" data-launch-sync ${launchable ? '' : 'disabled'}>
        </div>
        <div class="field">
          <span class="field-label">绑定端口</span>
          <input type="number" form="module-form" name="launch_port" min="1" max="65535" value="${esc(launch.port ?? '')}" data-launch-sync ${launchable ? '' : 'disabled'}>
        </div>
        <div class="field is-full">
          <span class="field-label">运行时路径（可选）</span>
          <input type="text" form="module-form" name="launch_runtime_path" value="${esc(launch.runtime_path || '')}" placeholder="Animus / Avatar 需要 Node.js；留空则从 PATH 查找 node" ${launchable ? '' : 'disabled'}>
          <div class="help">KWS / ASR / CosyVoice 的启动脚本会自行寻找 Python；Animus 与 Avatar 需要 Node.js，系统 PATH 中没有 node 时可填写 node.exe 的完整路径。</div>
        </div>
      </div>
      ${launchNote}
      <div class="module-actions service-controls">
        <button class="btn btn-primary" type="button" id="module-start-btn" data-service="launch"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6 4v16l14-8Z"/></svg><span>启动</span></button>
        <button class="btn btn-ghost" type="button" id="module-restart-btn" data-service="restart"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3 4v6h6M3 10a9 9 0 1 1 2 8"/></svg><span>重启</span></button>
        <button class="btn btn-danger" type="button" id="module-stop-btn" data-service="stop"><svg viewBox="0 0 24 24" aria-hidden="true"><rect x="5" y="5" width="14" height="14" rx="2"/></svg><span>关闭</span></button>
      </div>
      <div class="process-status" id="module-launch-result" role="status"></div>`;
    renderModuleLaunch();
  }

  function captureModuleForm(role) {
    const form = $('#module-form');
    const draft = state.drafts[role];
    if (!form || !draft) return;
    const field = (name) => form.elements.namedItem(name);
    draft.kind = field('kind') ? field('kind').value : draft.kind;
    draft.base_url = field('base_url') ? field('base_url').value.trim() : draft.base_url;
    draft.enabled = !!(field('enabled') && field('enabled').checked);
    draft.api_key = field('api_key') ? field('api_key').value : '';
    draft.clear_api_key = !!(field('clear_api_key') && field('clear_api_key').checked);
    draft.launch = draft.launch || {};
    if (field('launch_project_path')) draft.launch.project_path = field('launch_project_path').value.trim();
    if (field('launch_host')) draft.launch.host = field('launch_host').value.trim();
    if (field('launch_port')) draft.launch.port = Number(field('launch_port').value);
    if (field('launch_runtime_path')) draft.launch.runtime_path = field('launch_runtime_path').value.trim();
    if (role === 'wake' && field('wake_words')) draft.wake_words = field('wake_words').value;
    const optionsText = field('options_json') ? field('options_json').value : '{}';
    try {
      const parsed = JSON.parse(optionsText || '{}');
      if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
        if (role === 'tts') {
          delete parsed.voice;
          delete parsed.speed;
        }
        if (draft.kind === 'asr' && field('asr_backend')) parsed.backend = field('asr_backend').value;
        draft.options = parsed;
      }
    } catch (err) {
      toast('管线选项不是有效 JSON，已保留上一次的值。', 'error');
    }
  }

  async function saveModule(quiet = false) {
    const role = state.selectedRole;
    captureModuleForm(role);
    const draft = state.drafts[role];
    if (!draft) return false;
    const module = { kind: draft.kind, enabled: draft.enabled, base_url: draft.base_url, options: draft.options, launch: draft.launch };
    if (draft.api_key) module.api_key = draft.api_key;
    if (draft.clear_api_key) module.clear_api_key = true;
    const payload = { modules: { [role]: module } };
    if (role === 'wake') {
      payload.wake_words = String(draft.wake_words || '').split(/\r?\n/).map((item) => item.trim()).filter(Boolean);
    }
    try {
      const data = await request('/api/config', { method: 'PUT', body: payload });
      state.config = data.config;
      initDraft(role);
      renderModuleTabs();
      renderModuleForm();
      renderPipelinePanel();
      delete state.remote[role];
      state.remoteErrors[role] = '';
      renderRemotePanel();
      loadRemote(role);
      if (!quiet) toast('模块配置已保存，热切换完成');
      refreshStatus();
      return true;
    } catch (err) {
      if (err.message !== '需要访问令牌') toast(err.message, 'error');
      return false;
    }
  }

  async function syncWakeWords() {
    if (!(await saveModule(true))) return;
    const button = $('#wake-sync-btn');
    const box = $('#wake-sync-result');
    if (button) { button.disabled = true; button.textContent = '同步中…'; }
    if (box) box.innerHTML = '<div class="launch-note">正在写入 KWS 关键词并重建，请稍候…</div>';
    try {
      const data = await request('/api/wake-words/sync', { method: 'POST' });
      const sync = data.sync || {};
      if (box) {
        const words = (sync.wake_words || []).map(esc).join(' / ');
        const pids = (sync.pids || []).join(', ');
        const badge = sync.restarted ? '已重建并重启 KWS 服务' : '已写入词表，服务未重启';
        const badgeClass = sync.restarted ? (sync.warning ? 'warn' : 'ok') : 'warn';
        box.innerHTML = `<div class="process-head"><span class="badge ${badgeClass}">${badge}</span><span class="process-meta">${words}${pids ? ` · 停止 PID ${esc(pids)}` : ''}</span></div>${sync.warning ? `<div class="error-banner">${esc(sync.warning)}</div>` : ''}<div class="launch-note">raw：<code>${esc(sync.raw_file || '')}</code><br>generated：<code>${esc(sync.keywords_file || '')}</code></div>${sync.output ? `<pre class="process-log">${esc(sync.output)}</pre>` : ''}`;
      }
      if (sync.restarted) {
        toast(sync.warning ? 'KWS 服务已重启，但尚未确认就绪，请查看提示' : '唤醒词已同步并重启 KWS 服务', sync.warning ? 'error' : undefined);
        loadRemote('wake');
        refreshStatus();
      } else {
        toast('唤醒词已写入 KWS，但服务未重启，请查看提示', 'error');
      }
    } catch (err) {
      if (box) box.innerHTML = `<div class="error-banner">${esc(err.message)}</div>`;
      if (err.message !== '需要访问令牌') toast(err.message, 'error');
    } finally {
      if (button) { button.disabled = false; button.textContent = '同步并重启 KWS'; }
    }
  }

  async function testModule() {
    const role = state.selectedRole;
    if (!(await saveModule(true))) return;
    const box = $('#module-test-result');
    if (!box) return;
    try {
      const data = await request(`/api/modules/${role}/test`, { method: 'POST' });
      const module = data.module || {};
      const parts = [module.ok ? '连接成功' : '连接失败', module.status || '', module.latency_ms != null ? Math.round(module.latency_ms) + ' ms' : '', module.detail || ''].filter(Boolean);
      box.hidden = false;
      box.className = 'test-result ' + (module.ok ? 'ok' : 'err');
      box.textContent = parts.join(' · ');
    } catch (err) {
      box.hidden = false;
      box.className = 'test-result err';
      box.textContent = err.message;
    }
  }

  function remoteKwsHtml(remote) {
    const settings = remote.settings || {};
    const kernel = remote.kernel || {};
    return `<form id="kws-remote-form" class="remote-block">
      <div class="remote-title">唤醒内核 <span class="badge ${kernel.running ? 'ok' : 'muted'}">${esc(kernel.state || '未知')}</span></div>
      <div class="form-grid">
        <div class="field"><span class="field-label">说话人阈值</span><input type="number" name="speaker_threshold" min="0" max="1" step="0.01" value="${esc(settings.speaker_threshold ?? '')}"></div>
        <div class="field"><span class="field-label">唤醒阈值</span><input type="number" name="wake_threshold" min="0" max="1" step="0.01" value="${esc(settings.wake_threshold ?? '')}"></div>
        <div class="field is-full"><label class="check-line"><input type="checkbox" name="auto_transcribe" ${settings.auto_transcribe ? 'checked' : ''}><span>KWS 录音后自动转写</span><small>建议关闭：SoulMate 管线会调用 ASR。</small></label></div>
      </div>
      <div class="remote-actions">
        <button class="btn btn-ghost btn-sm" type="submit">保存 KWS 设置</button>
        <button class="btn btn-ghost btn-sm" type="button" data-kernel-action="restart">重启内核</button>
        <button class="btn btn-ghost btn-sm" type="button" data-kernel-action="${kernel.enabled ? 'disable' : 'enable'}">${kernel.enabled ? '暂停监听' : '启用监听'}</button>
      </div>
    </form>`;
  }

  function remoteAnimusHtml(remote) {
    const personas = remote.personas || [];
    const providers = remote.providers || [];
    const active = remote.active_persona || '';
    const personaOptions = personas.map((item) => `<option value="${esc(item.id)}" ${item.id === active ? 'selected' : ''}>${esc(item.name)}</option>`).join('');
    let modelOptions = '';
    providers.forEach((provider) => {
      (provider.models || []).forEach((model) => {
        const value = provider.id + '::' + model.id;
        const selected = remote.default && remote.default.providerId === provider.id && remote.default.modelId === model.id;
        modelOptions += `<option value="${esc(value)}" ${selected ? 'selected' : ''}>${esc(provider.name + ' / ' + (model.name || model.id))}</option>`;
      });
    });
    const providerList = providers.map((item) => `<div class="provider-item"><span class="provider-name">${esc(item.name)}</span><span class="provider-meta">${esc(item.baseURL || '')} · ${item.hasKey ? '已配置密钥' : '无密钥'}</span></div>`).join('');
    return `<div class="remote-block">
      <div class="remote-title">Animus 人格与模型</div>
      <div class="form-grid">
        <div class="field"><span class="field-label">当前人格</span><select id="animus-persona">${personaOptions}</select></div>
        <div class="field"><span class="field-label">默认模型</span><select id="animus-default-model">${modelOptions}</select></div>
      </div>
      <div class="remote-actions">
           <button class="btn btn-ghost btn-sm" type="button" id="animus-switch-persona">切换人格</button>
        <button class="btn btn-ghost btn-sm" type="button" id="animus-set-default">设为默认模型</button>
        <button class="btn btn-ghost btn-sm" type="button" id="animus-reset-session">重置最近会话</button>
      </div>
      <div class="provider-list">${providerList}</div>
    </div>`;
  }

  function renderAvatarDisplay() {
    const box = $('#avatar-display');
    if (!box || !state.config) return;
    const module = state.config.modules.avatar;
    const health = healthFor('avatar');
    const info = health?.info || {};
    const busy = state.moduleBusy.avatar;
    const desktop = info.display_mode === 'desktop';
    const ready = desktop ? info.desktop_ready : (info.web_ready ?? info.ready_clients) > 0;
    const current = !module.enabled ? '已停用' : !health?.ok ? '未连接' :
      `${desktop ? '桌面' : 'Web'} · ${ready ? '已就绪' : '未就绪'}`;
    const result = state.status?.avatar_display;
    const note = result?.ok && result.applied ? '' : result?.message;
    const controls = [['web', 'Web 网页'], ['desktop', '桌面悬浮窗']].map(([mode, label]) => {
      const saved = module.display_mode === mode;
      return `<button type="button" class="btn ${saved ? 'btn-primary' : 'btn-ghost'}" data-display="${mode}" aria-pressed="${saved}" ${busy || state.bulkBusy ? 'disabled' : ''}>${label}${saved ? ' ✓' : ''}</button>`;
    });
    const html = `<div class="remote-title">形象显示模式 <span class="badge ${health?.ok && ready ? 'ok' : 'muted'}">${current}</span></div>
      <div class="remote-actions">${controls.join('')}</div>
      <div class="help">点击即保存并切换，再点已选模式可重新打开。使用已保存的服务地址；离线或停用时仅保存偏好。桌面模式需要本机新版 Avatar。</div>
      <div role="status" class="${!busy && result?.ok === false ? 'error-banner' : 'remote-note'}">${esc(busy === 'display' ? '正在应用显示模式…' : note || '')}</div>`;
    if (box.dataset.content !== html) {
      box.innerHTML = html;
      box.dataset.content = html;
    }
  }

  async function switchAvatarDisplay(mode) {
    if (state.moduleBusy.avatar || state.bulkBusy) return;
    state.moduleBusy.avatar = 'display';
    renderModuleLaunch();
    try {
      const result = await request('/api/modules/avatar/display', { method: 'POST', body: { mode } });
      state.config.modules.avatar.display_mode = result.mode;
      if (state.status) state.status.avatar_display = result;
      toast(result.message);
    } catch (err) {
      if (state.status) state.status.avatar_display = { ok: false, message: err.message };
      toast(err.message, 'error');
    } finally {
      delete state.moduleBusy.avatar;
      renderModuleLaunch();
      refreshStatus();
    }
  }

  function remoteAvatarHtml(remote) {
    const current = remote.state || {};
    const ready = Number(remote.ready_clients || 0) > 0;
    const phase = String(remote.phase || current.phase || 'hidden');
    const phaseLabel = {
      hidden: '隐藏', peeking: '探出头', entering: '进入界面',
      idle: '待机', speaking: '说话', leaving: '退场'
    }[phase] || phase;
    const actions = Array.isArray(remote.actions) ? remote.actions : [];
    const disabled = ready ? '' : ' disabled';
    const actionOptions = actions
      .map((action) => `<option value="${esc(action.name)}">${esc(action.name)}${action.type ? ' · ' + esc(action.type) : ''}</option>`)
      .join('');
    const actionBlock = actions.length ? `
      <div class="form-grid">
        <div class="field is-full">
          <span class="field-label">动作</span>
          <select id="avatar-action-select"${disabled}>${actionOptions}</select>
          <div class="help">动作名称来自 Avatar 项目的 avatar.config.json；Animus 回复时也会按名称调用这些动作。</div>
        </div>
      </div>` : `<div class="remote-note">Avatar 还没有上报可用动作。</div>`;
    return `<div class="remote-block" id="avatar-remote-block">
      <div class="remote-title">虚拟形象状态
        <span class="badge ${ready ? 'ok' : 'muted'}">${esc(phaseLabel)}</span>
        <span class="badge ${remote.visible ? 'ok' : 'muted'}">${remote.visible ? '已在界面中' : '未出现'}</span>
      </div>
      <div class="remote-health">
        <span class="badge muted">模型 ${esc(remote.model || current.model || '-')}</span>
        <span class="badge ${ready ? 'ok' : 'warn'}">显示端 ${Number(remote.ready_clients || 0)}/${Number(remote.clients || 0)}</span>
      </div>
      ${actionBlock}
      <div class="remote-actions">
        <button class="btn btn-ghost btn-sm" type="button" id="avatar-enter-btn"${disabled}>探出头 · 进入</button>
        <button class="btn btn-ghost btn-sm" type="button" id="avatar-action-send"${disabled}>发送动作</button>
        <button class="btn btn-ghost btn-sm" type="button" id="avatar-leave-btn"${disabled}>退场</button>
      </div>
      <div class="remote-note">“探出头 · 进入”会强制重播从侧边出现并进入的动画；“退场”会播放告别动作、走出界面。开启口型同步和动作后，启动与退出播报会触发入场和退场。</div>
    </div>`;
  }

  function remoteGenericHtml(remote) {
    const note = remote.note || '当前适配器没有专属远端设置。';
    return `<div class="remote-block"><div class="remote-note">${esc(note)}</div></div>`;
  }

  const OFFLOAD_STATE_LABEL = {
    loaded: '已加载到显存', offloaded: '已换出到内存', loading: '正在加载到显存…',
    offloading: '正在释放显存…', error: '显存状态异常'
  };

  function remoteOffloadHtml(remote) {
    const off = remote.offload;
    if (!off) {
      return `<div class="remote-block"><div class="remote-note">当前 CosyVoice 服务未提供显存搬运接口；升级到带换出管理的版本后，这里会出现控制按钮。</div></div>`;
    }
    const loaded = !!off.loaded;
    const paused = !!off.paused;
    const idle = Number(off.idle_seconds || 0);
    const timeout = Number(off.idle_timeout_seconds || 0);
    const active = Number(off.active_requests || 0);
    const torch = Number(off.torch_vram_allocated_mb || 0);
    const label = OFFLOAD_STATE_LABEL[off.state] || off.state || '未知';
    const badges = [
      `<span class="badge ${loaded ? 'ok' : 'muted'}">${esc(label)}</span>`,
       paused
        ? `<span class="badge warn">游戏保护 · ${esc(off.game_process || '全屏应用')}</span>`
        : (off.gaming_guard ? '<span class="badge muted">游戏保护已开启</span>' : '<span class="badge muted">游戏保护已关闭</span>'),
      `<span class="badge muted">空闲 ${Math.round(idle)}s${timeout > 0 ? ' / 阈值 ' + Math.round(timeout) + 's' : ' / 自动换出关闭'}</span>`,
    ];
    if (active) badges.push(`<span class="badge warn">进行中请求 ${active}</span>`);
    if (off.process_vram_mb != null) badges.push(`<span class="badge muted">进程显存 ${Math.round(Number(off.process_vram_mb))} MB</span>`);
    badges.push(`<span class="badge muted">PyTorch 已分配 ${Math.round(torch)} MB</span>`);
    return `<div class="remote-block" id="tts-offload-block">
      <div class="remote-title">显存搬运 <span class="tiny-badge">VRAM ⇄ RAM</span></div>
      <div class="remote-health">${badges.join('')}</div>
      <div class="remote-note">使用左侧边栏的「显存搬运」开关一键切换；释放后下一次语音合成会自动搬回显存。${paused ? ' 当前检测到全屏应用，游戏退出前暂停加载。' : ''}</div>
    </div>`;
  }

  const editorPath = '/api/modules/tts/studio';
  let editorRequest = 0;

  function editorHtml() {
    const info = state.editor || {};
    const ready = info.state === 'ready';
    const waiting = state.editorBusy || ['starting', 'stopping'].includes(info.state);
    const labels = { starting: '启动中…', stopping: '关闭中…', stopped: '未启动', ready: '已就绪' };
    const health = state.remote.tts?.health;
    const full = health?.ok && (!health.info?.mode || health.info.mode === 'full');
    const legacy = full && !ready;
    const idle = info.idle_seconds ? `闲置 ${info.idle_seconds} 秒后关闭` : '不自动关闭';
    const note = legacy ? '使用合成服务自带的 WebUI，不启动独立 Studio。' :
      ready ? `当前${idle}。更改开关需关闭后重新打开。` : '使用已保存的本机项目设置，关闭 Studio 不会关闭合成服务。';
    return `<div class="remote-title">音色管理 <span class="badge ${ready ? 'ok' : 'muted'}">${legacy ? 'Full' : info.busy ? '使用中' : labels[info.state] || 'Studio'}</span></div>
      <div class="remote-actions">
        <button class="btn btn-primary btn-sm" type="button" data-editor="open" ${waiting ? 'disabled' : ''}>${legacy ? '打开 WebUI' : '打开 Studio'}</button>
        ${legacy ? '' : `<button class="btn btn-ghost btn-sm" type="button" data-editor="stop" ${waiting || !ready || info.busy ? 'disabled' : ''}>关闭 Studio</button>`}
      </div>
      ${legacy ? '' : `<label class="check-line"><input type="checkbox" id="editor-idle" ${state.editorIdle ? 'checked' : ''} ${waiting ? 'disabled' : ''}>下次启动时启用闲置 10 分钟自动关闭</label>`}
      <div class="remote-note" role="status">${esc(note)}</div>
      ${info.message && !legacy ? `<div class="error-banner">${esc(info.message)}</div>` : ''}`;
  }

  function updateEditor(info) {
    state.editor = info;
    const box = $('#cosy-editor');
    if (box) box.innerHTML = editorHtml();
  }

  async function refreshEditor() {
    if (state.editorBusy) return;
    const seq = ++editorRequest;
    try {
      const info = await request(editorPath);
      if (seq === editorRequest && JSON.stringify(info) !== JSON.stringify(state.editor)) updateEditor(info);
    } catch (err) {
      if (seq === editorRequest) updateEditor({ message: err.message });
    }
  }

  async function controlEditor(action) {
    if (state.editorBusy) return;
    ++editorRequest;
    state.editorBusy = true;
    updateEditor(state.editor);
    // Reserve a tab on the user gesture. Only navigate it once a verified editor is ready.
    const tab = action === 'open' ? window.open('about:blank', '_blank') : null;
    try {
      if (tab) {
        tab.opener = null;
        tab.document.body.textContent = '正在等待 CosyVoice 音色管理服务就绪…';
      }
      const body = action === 'open' ? { idle_seconds: state.editorIdle ? 600 : 0 } : {};
      let info = await request(`${editorPath}/${action}`, { method: 'POST', body });
      const until = Date.now() + 95000;
      while (action === 'open' && info.state === 'starting' && Date.now() < until) {
        updateEditor(info);
        await new Promise(resolve => setTimeout(resolve, 1000));
        info = await request(editorPath);
      }
      updateEditor(info);
      if (action === 'open') {
        if (!info.url) throw new Error(info.message || 'Studio 未就绪，请检查启动日志');
        if (!tab) throw new Error('请允许此站点打开新标签页，然后再次点击打开');
        if (!tab.closed) tab.location.replace(info.url);
      } else {
        toast(info.state === 'stopping' ? 'Studio 正在关闭' : 'Studio 未运行');
      }
    } catch (err) {
      if (tab && !tab.closed) tab.close();
      updateEditor({ message: err.message });
      toast(err.message, 'error');
    } finally {
      state.editorBusy = false;
      updateEditor(state.editor);
    }
  }

  function remoteVoicesHtml(remote) {
    const voices = (remote.voices || []).filter(v => typeof v === 'string' && v);
    const error = state.remoteErrors.tts || remote.errors?.join('；');
    const list = voices.map(v => `<button class="voice-chip" type="button" data-preview-voice="${esc(v)}">▶ 试听 · ${esc(v)}</button>`).join('');
    return `<div class="remote-block" id="cosy-editor">${editorHtml()}</div>
      <div class="remote-block">
        <div class="remote-title">已保存音色 · ${voices.length}<button class="text-btn" type="button" id="editor-refresh">刷新音色</button></div>
        <div class="voice-chips">${error ? esc(error) : list || (remote.health?.ok ? '请先在音色管理页保存音色，再刷新。' : '合成服务未就绪。')}</div>
        <button class="text-btn" type="button" data-view="output">前往语音输出选择默认音色 →</button>
      </div>${remoteOffloadHtml(remote)}`;
  }

  async function loadRemote(role) {
    try {
      state.remote[role] = await request(`/api/modules/${role}/remote`);
      state.remoteErrors[role] = '';
    } catch (err) {
      state.remoteErrors[role] = err.message;
    }
    if (state.selectedRole === role) {
      renderRemotePanel();
      if (role === 'tts' && $('#cosy-editor')) refreshEditor();
    }
  }

  function renderRemotePanel() {
    const role = state.selectedRole;
    const remote = state.remote[role];
    const wrap = $('#remote-panel');
    if (!remote) {
      wrap.innerHTML = `<div class="empty-state"><p>${esc(state.remoteErrors[role] || '正在读取远端设置…')}</p></div>`;
      return;
    }
    const health = remote.health || {};
    const badge = `<span class="badge ${health.ok ? 'ok' : 'err'}">${health.ok ? '服务可达' : '不可达'}</span>`;
    let body = remoteGenericHtml(remote);
    if (role === 'asr' && health.info?.backend) {
      const off = remote.offload;
      const label = off?.paused ? '游戏保护中' : off?.enabled ? (off.loaded ? '显存' : '已换出') : 'CPU';
      const vram = health.info.backend === 'funasr' ? off?.torch_vram_allocated_mb : off?.process_vram_mb;
      body = `<div class="remote-block"><div class="remote-title">${esc(health.info.backend)} · ${esc(health.info.device)}
        <span class="tiny-badge">${label}${Number.isFinite(vram) ? ` · ${Math.round(vram)} MB` : ''}</span></div>
        ${health.info.backend_error ? `<div class="error-banner">${esc(health.info.backend_error)}</div>` : ''}
        ${off?.enabled ? `<button class="btn btn-ghost" type="button" data-asr-memory="${off.loaded ? 'offload' : 'load'}" ${off.active_requests ? 'disabled' : ''}>${off.loaded ? '释放识别显存' : '加载识别模型'}</button>` : ''}</div>`;
    }
    if (role === 'wake' && remote.capabilities && remote.capabilities.settings) body = remoteKwsHtml(remote);
    if (role === 'llm' && remote.capabilities && remote.capabilities.personas) body = remoteAnimusHtml(remote);
    if (role === 'tts' && remote.capabilities && remote.capabilities.voices) body = remoteVoicesHtml(remote);
    if (role === 'avatar' && remote.capabilities && remote.capabilities.display) body = remoteAvatarHtml(remote);
    const detail = health.detail ? `<div class="error-banner">${esc(health.detail)}</div>` : '';
    wrap.innerHTML = `<div class="card-head"><div><span class="eyebrow">REMOTE</span><h2>远端状态与设置</h2></div>${badge}</div>${detail}${body}`;
  }

  function selectOptions(options, selected) {
    return Object.entries(options).map(([value, label]) =>
      `<option value="${esc(value)}" ${selected === value ? 'selected' : ''}>${esc(label)}</option>`).join('');
  }

  function renderPipelinePanel() {
    if (!state.config) return;
    const p = state.config.pipeline || {};
    const wrap = $('#pipeline-panel');
    wrap.innerHTML = `<div class="card-head"><div><span class="eyebrow">PIPELINE</span><h2>管线偏好</h2></div></div>
      <form id="pipeline-form" class="form-grid">
        <div class="field"><span class="field-label">保留运行记录数</span><input type="number" name="retain_runs" min="1" max="1000" value="${esc(p.retain_runs)}"></div>
        <div class="field"><span class="field-label">最大音频 (MB)</span><input type="number" name="max_audio_mb" min="1" max="200" value="${esc(p.max_audio_mb)}"></div>
        <div class="field"><span class="field-label">最大输入文本长度</span><input type="number" name="max_text_chars" min="100" max="20000" value="${esc(p.max_text_chars)}"></div>
        <div class="field"><button class="btn btn-ghost" type="button" data-view="output">语音输出设置 →</button></div>
        <div class="field is-full"><label class="check-line"><input type="checkbox" name="auto_launch_modules" ${p.auto_launch_modules ? 'checked' : ''}><span>启动 SoulMate 时自动拉起未运行的本地模块</span><small>只处理已启用、支持本地启动且配置了项目路径的模块；端口已在监听时不会重复启动。</small></label></div>
        <label class="field is-full"><span class="field-label">退出 SoulMate 后</span>
          <select name="residency">${selectOptions({keep: '后台常驻（默认）', eco: '节能常驻', stop: '关闭本次启动的模块', custom: '逐模块设置'}, p.residency)}</select>
          <small class="help">节能常驻：换出本机 ASR 和 CosyVoice，保留 Animus，关闭本次启动的 KWS 和 Avatar。关闭操作不接管外部进程。</small></label>
        <div class="field is-full" id="exit-options" ${p.residency === 'custom' ? '' : 'hidden'}>
          ${ROLES.map(role => `<label class="check-line"><span>${ROLE_SHORT[role]}</span><select name="exit_${role}">${selectOptions({keep: '保留', stop: '关闭', ...(['asr', 'tts'].includes(role) ? {offload: '换出显存'} : {})}, p.exit_actions?.[role])}</select></label>`).join('')}
        </div>
        <div class="field is-full"><label class="check-line"><input type="checkbox" name="asr_game_guard" ${p.asr_game_guard ? 'checked' : ''}><span>识别模型联动游戏保护</span><small>主控运行时，跟随本机 CosyVoice 的游戏状态暂停并恢复 GPU 识别。</small></label></div>
        <div class="field is-full"><div class="module-actions">
          <button class="btn btn-ghost" type="button" data-memory="offload">释放语音显存</button>
          <button class="btn btn-ghost" type="button" data-memory="load">加载语音模型</button>
        </div><small class="help">按顺序操作本机 ASR 和 CosyVoice，不触发语音播报；忙碌或不支持的模型不会强制搬运。</small></div>
        <div class="field is-full"><button class="btn btn-primary" type="submit">保存管线偏好</button></div>
      </form>`;
  }

  const serviceLabels = { launch: '启动', restart: '重启', stop: '关闭' };

  function renderModuleLaunch() {
    renderAvatarDisplay();
    const role = state.selectedRole;
    const box = $('#module-launch-result');
    if (!box) return;
    const saved = state.config.modules[role];
    const draft = state.drafts[role];
    const supported = kindMeta(role, draft.kind)?.launch?.supported;
    const busy = state.moduleBusy[role];
    const bulkDisabled = state.bulkBusy || Object.keys(state.moduleBusy).length > 0;
    $('#start-all-modules-btn').disabled = bulkDisabled;
    $('#stop-all-modules-btn').disabled = bulkDisabled;
    for (const button of $$('[data-service]')) {
      const action = button.dataset.service;
      button.disabled = !supported || !!busy || state.bulkBusy || (action !== 'launch' && draft.kind !== saved.kind);
      $('span', button).textContent = serviceLabels[action] + (action === busy ? '中…' : '');
    }
    if (!supported) {
      box.innerHTML = '<div class="launch-note">当前适配器不支持本地服务管理。</div>';
      return;
    }
    const result = state.moduleLaunch[role];
    const error = state.moduleLaunchErrors[role];
    const hint = draft.kind !== saved.kind ? '请先保存适配器更改，再重启或关闭。' :
      `启动会先保存配置；重启和关闭使用已保存的端口 ${saved.launch.port}。`;
    box.innerHTML = `<div class="launch-note">${esc(hint)}</div>`;
    if (busy) return;
    if (error) {
      box.insertAdjacentHTML('beforeend', `<div class="error-banner">${esc(error)}</div>`);
      return;
    }
    if (!result) return;
    if (result.message) {
      box.insertAdjacentHTML('beforeend', `<div class="launch-note">${esc(result.message)}</div>`);
      return;
    }
    const running = result.state === 'running';
    const bits = [];
    if (result.pid) bits.push('PID ' + result.pid);
    if (result.exit_code != null) bits.push('退出码 ' + result.exit_code);
    if (result.started_at) bits.push('启动于 ' + formatTime(result.started_at));
    const logs = (result.log || []).slice(-20);
    box.insertAdjacentHTML('beforeend', `<div class="process-head"><span class="badge ${running ? 'ok' : 'err'}">${running ? '已拉起' : '已退出'}</span><span class="process-meta">${esc(bits.join(' · '))}</span></div><div class="launch-note">日志：<code>${esc(result.log_path || '')}</code></div>${logs.length ? `<pre class="process-log">${esc(logs.join('\n'))}</pre>` : ''}`);
  }

  async function controlModule(action) {
    const role = state.selectedRole;
    if (state.moduleBusy[role] || state.bulkBusy) return;
    const label = serviceLabels[action];
    const name = ROLE_SHORT[role];
    const saved = state.config.modules[role].launch;
    if (action !== 'launch') {
      const note = action === 'restart' ? '将按已保存的配置启动，未运行时直接启动。' : '不会修改模块配置。';
      if (!window.confirm(`确定${label}本地 ${name}（${saved.host}:${saved.port}）？\n可能中断当前任务。${note}`)) return;
    }
    state.moduleBusy[role] = action;
    renderModuleLaunch();
    try {
      if (action === 'launch' && !(await saveModule(true))) return;
      const data = await request(`/api/modules/${role}/${action}`, { method: 'POST' });
      state.moduleLaunch[role] = data.launch || data;
      state.moduleLaunchErrors[role] = '';
      if (data.launch?.state === 'exited') {
        toast(`${name} 进程启动后退出，请查看日志`, 'error');
      } else if (data.display) {
        if (!data.display.ok) state.moduleLaunchErrors[role] = data.display.message;
        toast(`${name} 进程已启动：${data.display.message}`, data.display.ok ? undefined : 'error');
      } else if (action === 'stop') {
        if (!data.ok) state.moduleLaunchErrors[role] = data.message;
        toast(`${name}：${data.message}`, data.ok ? undefined : 'error');
      } else {
        const verb = data.stop?.state === 'stopped' ? '重启' : '启动';
        toast(`${name} 已${verb}，服务正在加载`);
      }
    } catch (err) {
      state.moduleLaunch[role] = null;
      if (err.message !== '需要访问令牌') {
        state.moduleLaunchErrors[role] = err.message;
        toast(`${name} ${label}失败：${err.message}`, 'error');
      }
    } finally {
      delete state.moduleBusy[role];
      renderModuleLaunch();
      refreshStatus();
      delete state.remote[role];
      if (state.view === 'modules' && state.selectedRole === role) {
        renderRemotePanel();
        loadRemote(role);
      }
    }
  }

  function hideBulkNotice() {
    if (bulkNoticeTimer) {
      clearTimeout(bulkNoticeTimer);
      bulkNoticeTimer = null;
    }
    const notice = $('#bulk-notice');
    if (notice) notice.classList.remove('is-visible', 'is-error');
  }

  function renderBulkModuleResults(results, action) {
    const notice = $('#bulk-notice');
    if (!notice) return;
    const title = action === 'start' ? '一键启动' : '一键关闭';
    const items = results || [];
    const failed = items.filter((item) => !item.ok && !item.skipped);
    const skipped = items.filter((item) => item.skipped).length;
    const succeeded = items.filter((item) => item.ok && !item.skipped).length;
    const failedNames = failed.map((item) => ROLE_SHORT[item.role] || item.role).join('、');
    const parts = [`${title}完成：成功 ${succeeded} 个`];
    if (skipped) parts.push(`跳过 ${skipped} 个`);
    if (failed.length) parts.push(`失败 ${failed.length} 个${failedNames ? `（${failedNames}）` : ''}`);
    notice.textContent = parts.join('，');
    notice.classList.toggle('is-error', failed.length > 0);
    notice.classList.add('is-visible');
    if (bulkNoticeTimer) clearTimeout(bulkNoticeTimer);
    bulkNoticeTimer = setTimeout(hideBulkNotice, 3000);
  }

  async function runBulkModuleAction(action) {
    if (state.bulkBusy || Object.keys(state.moduleBusy).length) return;
    state.bulkBusy = true;
    renderModuleLaunch();
    const start = action === 'start';
    const endpoint = start ? '/api/modules/start-all' : '/api/modules/stop-all';
    const button = $(start ? '#start-all-modules-btn' : '#stop-all-modules-btn');
    const other = $(start ? '#stop-all-modules-btn' : '#start-all-modules-btn');
    const original = button ? button.textContent : '';
    if (button) { button.disabled = true; button.textContent = start ? '启动中…' : '关闭中…'; }
    if (other) other.disabled = true;
    try {
      const data = await request(endpoint, { method: 'POST' });
      const results = data.results || [];
      results.forEach((item) => {
        state.moduleLaunchErrors[item.role] = item.ok ? '' : item.message;
        state.moduleLaunch[item.role] = item.launch || item;
      });
      renderBulkModuleResults(results, action);
      refreshStatus();
      if (state.view === 'modules') {
        renderModuleTabs();
        loadRemote(state.selectedRole);
      }
    } catch (err) {
      if (err.message !== '需要访问令牌') toast(err.message, 'error');
    } finally {
      if (button) { button.disabled = false; button.textContent = original; }
      state.bulkBusy = false;
      renderModuleLaunch();
    }
  }

  async function shutdownService() {
    if (!window.confirm('确定要退出 SoulMate 服务吗？正在进行的语音对话可能会被中断。')) return;
    const button = $('#shutdown-service-btn');
    if (!button) return;
    const original = button.textContent;
    button.disabled = true;
    button.textContent = '退出中…';
    try {
      await request('/api/shutdown', { method: 'POST' });
      toast('SoulMate 正在退出，页面连接即将断开');
      // Keep polling until the server delivers the farewell and receives its ACK.
      button.textContent = '正在退出…';
    } catch (err) {
      if (err.message !== '需要访问令牌') toast(err.message, 'error');
      button.disabled = false;
      button.textContent = original;
    }
  }

function writeString(view, offset, text) {
    for (let i = 0; i < text.length; i += 1) view.setUint8(offset + i, text.charCodeAt(i));
  }

  function encodeWav(samples, sampleRate) {
    const buffer = new ArrayBuffer(44 + samples.length * 2);
    const view = new DataView(buffer);
    writeString(view, 0, 'RIFF');
    view.setUint32(4, 36 + samples.length * 2, true);
    writeString(view, 8, 'WAVE');
    writeString(view, 12, 'fmt ');
    view.setUint32(16, 16, true);
    view.setUint16(20, 1, true);
    view.setUint16(22, 1, true);
    view.setUint32(24, sampleRate, true);
    view.setUint32(28, sampleRate * 2, true);
    view.setUint16(32, 2, true);
    view.setUint16(34, 16, true);
    writeString(view, 36, 'data');
    view.setUint32(40, samples.length * 2, true);
    let offset = 44;
    for (let i = 0; i < samples.length; i += 1) {
      const sample = Math.max(-1, Math.min(1, samples[i]));
      view.setInt16(offset, sample < 0 ? sample * 0x8000 : sample * 0x7fff, true);
      offset += 2;
    }
    return new Blob([buffer], { type: 'audio/wav' });
  }

  class MicRecorder {
    async start() {
      if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) throw new Error('浏览器不支持麦克风录音');
      this.stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      this.ctx = new (window.AudioContext || window.webkitAudioContext)();
      this.rate = this.ctx.sampleRate;
      this.source = this.ctx.createMediaStreamSource(this.stream);
      this.processor = this.ctx.createScriptProcessor(4096, 1, 1);
      this.chunks = [];
      this.length = 0;
      this.processor.onaudioprocess = (event) => {
        const data = event.inputBuffer.getChannelData(0);
        const copy = new Float32Array(data.length);
        copy.set(data);
        this.chunks.push(copy);
        this.length += copy.length;
      };
      this.mute = this.ctx.createGain();
      this.mute.gain.value = 0;
      this.source.connect(this.processor);
      this.processor.connect(this.mute);
      this.mute.connect(this.ctx.destination);
      if (this.ctx.state === 'suspended') await this.ctx.resume();
    }

    async stop() {
      const duration = this.rate ? this.length / this.rate : 0;
      if (this.stream) this.stream.getTracks().forEach((track) => track.stop());
      if (this.ctx) { try { await this.ctx.close(); } catch (err) { /* ignore */ } }
      if (duration < 0.3) throw new Error('录音太短，请至少说半秒钟再停止。');
      const merged = new Float32Array(this.length);
      let offset = 0;
      for (const chunk of this.chunks) { merged.set(chunk, offset); offset += chunk.length; }
      let samples = merged;
      if (this.rate !== 16000) {
        const length = Math.max(1, Math.ceil(merged.length * 16000 / this.rate));
        const offline = new (window.OfflineAudioContext || window.webkitOfflineAudioContext)(1, length, 16000);
        const buffer = offline.createBuffer(1, merged.length, this.rate);
        buffer.copyToChannel(merged, 0);
        const source = offline.createBufferSource();
        source.buffer = buffer;
        source.connect(offline.destination);
        source.start();
        const rendered = await offline.startRendering();
        samples = rendered.getChannelData(0);
      }
      return encodeWav(samples, 16000);
    }
  }

function renderStudioRecent() {
    const list = $('#studio-recent-list');
    if (!list) return;
    if (!state.runs.length) {
      list.innerHTML = '<div class="empty-state"><p>还没有记录。</p></div>';
      return;
    }
    list.innerHTML = state.runs.slice(0, 4).map(runSummaryHtml).join('');
  }

  function renderStudioRun(run) {
    const box = $('#studio-run');
    const empty = $('#studio-run-empty');
    const badge = $('#studio-run-badge');
    empty.hidden = true;
    box.hidden = false;
    badge.textContent = STATE_LABEL[run.status] || run.status;
    box.innerHTML = runCardHtml(run);
    hydrateAudio(box);
  }

  function shouldAutoplay(output) {
    return state.autoPlay && (!output || output === 'browser');
  }

  // Several external runs can finish between polls. Play them one at a time.
  let reportPlayback = Promise.resolve();
  async function playReportAudio(run) {
    if (!shouldAutoplay(run.audio_output)) return;
    let url;
    try {
      const blob = await fetchAudioBlob(run.output_audio_url);
      if (!state.autoPlay) return;
      url = URL.createObjectURL(blob);
      const audio = new Audio(url);
      if (run.playback_resume_seconds) audio.currentTime = run.playback_resume_seconds;
      await new Promise((resolve, reject) => {
        audio.onended = resolve;
        audio.onerror = reject;
        audio.play().catch(reject);
      });
    } catch {
      toast('API 音频未能自动播放，可在「运行记录」中手动播放。', 'error');
    } finally {
      if (url) URL.revokeObjectURL(url);
    }
  }

  async function maybeAutoplay(run) {
    if (!run || run.status !== 'succeeded' || !run.output_audio_url) return;
    if (!shouldAutoplay(run.audio_output)) return;
    if (state.view !== 'studio') return;
    if (state.autoplayed.has(run.id)) return;
    const audio = $('#studio-run audio.output-audio');
    if (!audio) return;
    state.autoplayed.add(run.id);
    try {
      await loadAudio(audio, run.output_audio_url);
      if (run.playback_resume_seconds) audio.currentTime = run.playback_resume_seconds;
      await audio.play();
    } catch (err) {
      toast('浏览器阻止了自动播放，请点击音频的播放按钮。');
    }
  }

  function eventDef(key) {
    return state.eventOptions.find((item) => item.key === key) || null;
  }

  function phraseRowHtml(eventKey, phrase) {
    const item = phrase || {};
    return `<div class="phrase-row" data-phrase-row>
      <div class="phrase-row-head">
        <label class="check-line"><input type="checkbox" data-field="enabled" ${item.enabled === false ? '' : 'checked'}><span>启用</span></label>
        <div class="phrase-row-actions">
          <button class="btn btn-ghost btn-sm" type="button" data-preview-phrase>试听</button>
          <button class="text-btn" type="button" data-remove-phrase>删除</button>
        </div>
      </div>
      <div class="field phrase-text-field">
        <textarea rows="2" maxlength="500" data-field="text" placeholder="例如：SoulMate 已启动，随时待命。">${esc(item.text || '')}</textarea>
      </div>
    </div>`;
  }

  function renderAnnouncements() {
    const wrap = $('#announcement-rows');
    if (!wrap || !state.config) return;
    if (!state.eventOptions.length) {
      wrap.innerHTML = '<div class="empty-state"><p>没有可用的固定条件。</p></div>';
      return;
    }
    const phrases = state.config.event_phrases || [];
    wrap.innerHTML = state.eventOptions.map((def) => {
      const items = phrases.filter((item) => item.event === def.key);
      const rows = items.length
        ? items.map((item) => phraseRowHtml(def.key, item)).join('')
        : '<div class="empty-state compact"><p>还没有语句，点击“新增语句”添加。</p></div>';
      return `<section class="phrase-group" data-phrase-group="${esc(def.key)}">
        <div class="phrase-group-head">
          <div><h3>${esc(def.label)}</h3><p class="help">${esc(def.detail)}</p></div>
          <button class="btn btn-ghost btn-sm" type="button" data-add-phrase="${esc(def.key)}">新增语句</button>
        </div>
        <div class="phrase-group-rows" data-phrase-rows="${esc(def.key)}">${rows}</div>
      </section>`;
    }).join('');
  }

  function appendPhraseRow(eventKey) {
    const key = eventDef(eventKey) ? eventKey : (state.eventOptions[0] ? state.eventOptions[0].key : 'service_start');
    const group = $(`[data-phrase-group="${key}"]`);
    if (!group) return;
    const rowsBox = $('[data-phrase-rows]', group);
    if (!rowsBox) return;
    const empty = $('.empty-state', rowsBox);
    if (empty) empty.remove();
    rowsBox.insertAdjacentHTML('beforeend', phraseRowHtml(key, { text: '', enabled: true }));
    const rows = $$('[data-phrase-row]', rowsBox);
    const row = rows[rows.length - 1];
    const textarea = row ? row.querySelector('[data-field="text"]') : null;
    if (textarea) textarea.focus();
  }

  async function saveAnnouncements() {
    const form = $('#announcement-form');
    if (!form) return;
    const phrases = [];
    let missing = false;
    $$('[data-phrase-group]', form).forEach((group) => {
      const eventKey = group.dataset.phraseGroup || '';
      $$('[data-phrase-row]', group).forEach((row) => {
        const textField = row.querySelector('[data-field="text"]');
        const enabledField = row.querySelector('[data-field="enabled"]');
        const text = textField ? textField.value.trim() : '';
        row.classList.toggle('is-invalid', !text);
        if (!text) { missing = true; return; }
        phrases.push({
          event: eventKey,
          text,
          enabled: !!(enabledField && enabledField.checked)
        });
      });
    });
    if (missing) { toast('请填写每条语句的文本，或删除空行', 'error'); return; }
    try {
      const data = await request('/api/config', { method: 'PUT', body: { event_phrases: phrases } });
      state.config = data.config;
      renderAnnouncements();
      toast('条件语句已保存');
    } catch (err) {
      if (err.message !== '需要访问令牌') toast(err.message, 'error');
    }
  }

  async function previewPhrase(button) {
    const row = button.closest('[data-phrase-row]');
    const field = row ? row.querySelector('[data-field="text"]') : null;
    const voice = button.dataset.previewVoice;
    const text = voice ? '你好，很高兴见到你。这是我的声音。' : field?.value.trim();
    if (!text) { toast('先填写要试听的语句', 'error'); if (field) field.focus(); return; }
    const original = button.textContent;
    button.disabled = true;
    button.textContent = '合成中…';
    try {
      const response = await fetch('/api/announcements/preview', {
        method: 'POST',
        headers: authHeaders({ 'Content-Type': 'application/json' }),
        body: JSON.stringify({ text, voice })
      });
      if (response.status === 401) { openTokenModal('这个 SoulMate 实例需要访问令牌。'); throw new Error('需要访问令牌'); }
      if (!response.ok) {
        let detail = `请求失败 (${response.status})`;
        try { const data = await response.json(); if (data && data.detail) detail = data.detail; } catch (err) { /* ignore */ }
        throw new Error(detail);
      }
      const blob = await response.blob();
      const url = URL.createObjectURL(blob);
      const audio = new Audio(url);
      audio.addEventListener('ended', () => URL.revokeObjectURL(url));
      await audio.play();
    } catch (err) {
      if (err.message !== '需要访问令牌') toast(err.message, 'error');
    } finally {
      button.disabled = false;
      button.textContent = original;
    }
  }

  function showAnnouncementBar(text) {
    const bar = $('#announcement-bar');
    const label = $('#announcement-text');
    if (!bar || !label) return;
    label.textContent = text || '';
    bar.hidden = false;
  }

  async function fetchAudioBlob(url) {
    const response = await fetch(url, { headers: authHeaders() });
    if (response.status === 401) { openTokenModal('这个 SoulMate 实例需要访问令牌。'); throw new Error('需要访问令牌'); }
    if (!response.ok) throw new Error(`音频请求失败 (${response.status})`);
    return response.blob();
  }

  function setAnnouncementHint(blocked) {
    const hint = $('#announcement-hint');
    if (hint) hint.hidden = !blocked;
  }

  function disarmAnnouncementUnlock() {
    if (!announcementUnlockArmed) return;
    announcementUnlockArmed = false;
    document.removeEventListener('pointerdown', onAnnouncementUnlock, true);
    document.removeEventListener('keydown', onAnnouncementUnlock, true);
  }

  function onAnnouncementUnlock(event) {
    const target = event && event.target;
    disarmAnnouncementUnlock();
    if (target && target.closest && target.closest('#announcement-replay, #announcement-dismiss')) return;
    playAnnouncementAudio().then((ok) => {
      if (!ok) toast('仍无法播放，请点击顶部“重播”或检查浏览器音频权限', 'error');
    });
  }

  function armAnnouncementUnlock() {
    if (announcementUnlockArmed) return;
    announcementUnlockArmed = true;
    document.addEventListener('pointerdown', onAnnouncementUnlock, true);
    document.addEventListener('keydown', onAnnouncementUnlock, true);
  }

  async function playAnnouncementAudio(start = 0) {
    const audio = state.lastAnnouncementAudio;
    if (!audio) return false;
    try {
      audio.currentTime = start;
      await audio.play();
      $('#announcement-replay').textContent = '重播';
      disarmAnnouncementUnlock();
      setAnnouncementHint(false);
      return true;
    } catch (err) {
      setAnnouncementHint(true);
      armAnnouncementUnlock();
      return false;
    }
  }

  async function handleAnnouncement(item) {
    disarmAnnouncementUnlock();
    const replay = $('#announcement-replay');
    replay.textContent = '播放';
    replay.disabled = true;
    showAnnouncementBar(item.text || '');
    setAnnouncementHint(false);
    if (item.audio_url) {
      try {
        const blob = await fetchAudioBlob(item.audio_url);
        if (state.lastAnnouncementObjectUrl) URL.revokeObjectURL(state.lastAnnouncementObjectUrl);
        const url = URL.createObjectURL(blob);
        state.lastAnnouncementObjectUrl = url;
        state.lastAnnouncementAudio = new Audio(url);
        replay.disabled = false;
        if (shouldAutoplay(item.output) && !(await playAnnouncementAudio(item.playback_resume_seconds || 0))) {
          toast('浏览器拦截了自动播放，点击页面任意位置播放提示。');
        }
      } catch (err) {
        if (err.message !== '需要访问令牌') toast('条件播报播放失败：' + err.message, 'error');
      }
    } else {
      state.lastAnnouncementAudio = null;
      if (item.error) toast('条件播报合成失败：' + item.error, 'error');
    }
    try { await request(`/api/announcements/${item.id}/ack`, { method: 'POST' }); } catch (err) { /* best effort */ }
  }

  function replayAnnouncement() {
    disarmAnnouncementUnlock();
    playAnnouncementAudio().then((ok) => {
      if (!ok) toast('无法播放，请检查浏览器音频权限', 'error');
    });
  }

  async function pollAnnouncements() {
    if (!state.loaded || state.announcementPolling) return;
    state.announcementPolling = true;
    try {
      const data = await request('/api/announcements');
      for (const item of (data.events || [])) await handleAnnouncement(item);
    } catch (err) {
      /* keep polling; token modal already handles 401 */
    } finally {
      state.announcementPolling = false;
    }
  }

  function setActiveRun(run, allowAutoplay = false) {
    clearInterval(state.activeTimer);
    state.activeTimer = null;
    state.activeRun = run;
    renderStudioRun(run);
    if (!isTerminal(run.status)) {
      state.activeTimer = setInterval(pollActiveRun, 400);
    } else if (allowAutoplay) {
      maybeAutoplay(run);
    }
  }

  async function pollActiveRun() {
    const current = state.activeRun;
    if (!current) return;
    try {
      const data = await request(`/api/runs/${current.id}`);
      const run = data.run;
      const changed = ['status', 'reply', 'partial_reply', 'transcript', 'error'].some((key) => run[key] !== current[key]);
      state.activeRun = run;
      if (changed) renderStudioRun(run);
      if (isTerminal(run.status)) {
        clearInterval(state.activeTimer);
        state.activeTimer = null;
        renderStudioRun(run);
        if (run.status === 'succeeded') {
          await maybeAutoplay(run);
          pollRuns();
        } else {
          toast(run.error || '生成失败', 'error');
        }
      }
    } catch (err) {
      /* next tick */
    }
  }

  async function submitAudio(blob, filename) {
    const form = new FormData();
    form.append('file', blob, filename);
    $('#studio-run-badge').textContent = '上传中…';
    try {
      const data = await request('/api/pipeline/audio', { method: 'POST', body: form });
      setActiveRun(data.run, true);
    } catch (err) {
      if (err.message !== '需要访问令牌') toast(err.message, 'error');
    }
  }

  async function submitText(value) {
    const text = String(value || '').trim();
    if (!text) {
      toast('先输入一句话', 'error');
      return;
    }
    $('#studio-run-badge').textContent = '发送中…';
    try {
      const data = await request('/api/pipeline/text', { method: 'POST', body: { text } });
      setActiveRun(data.run, true);
    } catch (err) {
      if (err.message !== '需要访问令牌') toast(err.message, 'error');
    }
  }

  async function toggleMic() {
    const button = $('#mic-button');
    const label = $('#mic-label');
    const status = $('#mic-status');
    const timer = $('#mic-timer');
    if (!state.recording) {
      try {
        state.mic = new MicRecorder();
        await state.mic.start();
      } catch (err) {
        toast(err.message || '无法打开麦克风', 'error');
        return;
      }
      state.recording = true;
      state.micStart = Date.now();
      button.classList.add('is-recording');
      button.setAttribute('aria-pressed', 'true');
      label.textContent = '正在聆听…再点一次停止';
      status.textContent = '录音会在停止后自动上传并进入管线。';
      clearInterval(state.micTimer);
      state.micTimer = setInterval(() => {
        const seconds = Math.floor((Date.now() - state.micStart) / 1000);
        timer.textContent = String(Math.floor(seconds / 60)).padStart(2, '0') + ':' + String(seconds % 60).padStart(2, '0');
      }, 250);
    } else {
      state.recording = false;
      clearInterval(state.micTimer);
      state.micTimer = null;
      button.classList.remove('is-recording');
      button.setAttribute('aria-pressed', 'false');
      label.textContent = '处理录音…';
      try {
        const blob = await state.mic.stop();
        label.textContent = '点击开始说话';
        await submitAudio(blob, 'voice-input.wav');
      } catch (err) {
        label.textContent = '开始说话';
        toast(err.message || '录音失败', 'error');
      }
    }
  }

async function remoteAction(role, payload, successText = '操作已完成') {
    try {
      await request(`/api/modules/${role}/actions`, { method: 'POST', body: payload });
      toast(successText);
      await refreshStatus();
      await loadRemote(role);
    } catch (err) {
      if (err.message !== '需要访问令牌') toast(err.message, 'error');
    }
  }

  async function moveVoiceMemory(action) {
    const buttons = $$('[data-memory]');
    buttons.forEach(button => button.disabled = true);
    try {
      const result = await request('/api/voice/memory', { method: 'POST', body: { action } });
      toast(result.results.map(item => `${ROLE_SHORT[item.role]}：${item.message || (item.changed ? '已搬运' : '状态未变')}`).join('；'), result.ok ? 'success' : 'error');
      await refreshStatus();
      if (['asr', 'tts'].includes(state.selectedRole)) await loadRemote(state.selectedRole);
    } catch (err) {
      toast(err.message, 'error');
    } finally {
      buttons.forEach(button => button.disabled = false);
    }
  }

  async function toggleOffload() {
    const button = $('#sidebar-offload-toggle');
    const { item, offload } = ttsOffloadInfo();
    if (!button || button.disabled || state.offloadBusy || !item || !item.enabled || !item.ok || !offload) return;
    const action = offload.loaded ? 'offload' : 'load';
    state.offloadBusy = true;
    updateOffloadToggle();
    try {
      await remoteAction(
        'tts',
        { action },
        action === 'offload' ? '已释放到内存' : '已加载到显存'
      );
    } finally {
      state.offloadBusy = false;
      updateOffloadToggle();
    }
  }

  const outputRules = {
    voice: [
      ['tts_dynamic_voice', '允许动态音色', 'Animus 可在可用音色中选择，关闭后固定使用默认音色。'],
      ['tts_dynamic_speed', '允许动态语速', '按台词调整语速，关闭后统一使用默认语速。'],
    ],
    playback: [
      ['autoplay', '面板自动播放（备用）', '仅此浏览器 · 自动播放转给面板的条件播报、语音实验回复和 API 音频。'],
      ['tts_live', '边生成边说', '仅 Animus + 系统播放。按正文句末提前开口，保留 Avatar 口型；对话不请求表演时间线、动作或动态音色和语速。'],
      ['tts_streaming', '优先使用 PCM 流式播放', 'CosyVoice 系统播放、1× 语速且未同步形象时，单句或对话首段可边合成边播放。'],
    ],
    synthesis: [
      ['tts_timeline', '表演时间线', 'Animus 按语意编排，条件语句按换行分段。边生成边说时仅影响条件语句。'],
      ['tts_prefetch', '提前合成下一段', '播放当前段时准备下一段，减少段间等待。'],
      ['clean_tts_text', '清理朗读文本', '合成前移除 Markdown、HTML 等标记。'],
    ],
    avatar: [
      ['tts_avatar', '同步 Avatar 口型', '显示端就绪时，把每段台词和音频发送给虚拟形象。'],
      ['tts_actions', '允许表情与动作', '关闭后只同步台词与口型，不执行对话动作和启动、退出表演。'],
    ],
  };
  const outputFlags = Object.values(outputRules).flat().map(([key]) => key).filter(key => key !== 'autoplay');
  let voicesRequest = 0;

  function initOutputControls() {
    for (const [group, rules] of Object.entries(outputRules)) {
      $(`#${group}-rules`).innerHTML = rules.map(([key, label, help]) => `
        <label class="switch-row output-rule">
          <span><strong>${label}</strong><small>${help}</small></span>
          <input type="checkbox" name="${key}" ${key === 'autoplay' ? 'id="autoplay-toggle"' : ''}>
          <span class="switch-ui" aria-hidden="true"></span>
        </label>`).join('');
    }
    $('#output-form').addEventListener('input', () => updateOutput(true));
    $('#output-reset').addEventListener('click', () => renderOutput(true));
    $('#refresh-voices').addEventListener('click', loadOutputVoices);
  }

  function renderOutput(reset = false) {
    const form = $('#output-form');
    const { pipeline, modules: { tts } } = state.config;
    if (!reset && form.dataset.dirty && form.dataset.kind === tts.kind) {
      updateOutput();
      return;
    }
    delete form.dataset.dirty;
    form.dataset.kind = tts.kind;
    const fields = form.elements;
    for (const key of outputFlags) fields[key].checked = pipeline[key];
    fields.tts_playback.value = pipeline.tts_playback;
    fields.voice.value = tts.options.voice || '';
    fields.speed.value = tts.options.speed ?? 1;
    fields.autoplay.checked = state.autoPlay;
    $('#output-engine').textContent = (tts.kind === 'cosyvoice' ? 'CosyVoice' : 'OpenAI TTS') + (tts.enabled ? '' : ' · 已停用');
    updateOutput();
    loadOutputVoices();
  }

  async function loadOutputVoices() {
    const id = ++voicesRequest;
    const chips = $('#output-chips');
    const list = $('#output-voices');
    const button = $('#refresh-voices');
    list.replaceChildren();
    button.hidden = state.config.modules.tts.kind !== 'cosyvoice';
    if (button.hidden) {
      chips.textContent = '输入服务支持的音色名，留空使用 alloy。';
      return;
    }
    button.disabled = true;
    chips.textContent = '正在读取音色…';
    try {
      const remote = await request('/api/modules/tts/remote');
      if (id !== voicesRequest) return;
      const voices = (remote.voices || []).filter(v => typeof v === 'string' && v);
      if (voices.length) {
        list.innerHTML = voices.map(v => `<option value="${esc(v)}"></option>`).join('');
        chips.innerHTML = voices.map(v => `<button class="voice-chip" type="button" data-voice="${esc(v)}">${esc(v)}</button>`).join('');
        updateOutput();
      } else {
        chips.textContent = remote.health?.ok === false || remote.errors?.length
          ? '音色服务暂不可用，仍可手动输入并保存。'
          : '暂无可用音色，请先在 CosyVoice 中保存音色。';
      }
    } catch (err) {
      if (id === voicesRequest) chips.textContent = '无法读取音色，仍可手动输入。';
    } finally {
      if (id === voicesRequest) button.disabled = false;
    }
  }

  function updateOutput(dirty = false) {
    const form = $('#output-form');
    if (dirty) form.dataset.dirty = '1';
    const f = form.elements;
    const mode = f.tts_playback.value;
    const manual = mode === 'manual';
    const avatarEnabled = state.config.modules.avatar.enabled;
    const sync = !manual && avatarEnabled && f.tts_avatar.checked;
    const pcm = mode === 'system' && form.dataset.kind === 'cosyvoice';
    f.tts_live.disabled = mode !== 'system' || state.config.modules.llm.kind !== 'animus';
    const live = !f.tts_live.disabled && f.tts_live.checked;
    f.tts_dynamic_voice.disabled = live;
    f.tts_dynamic_speed.disabled = live;
    f.tts_streaming.disabled = !pcm;
    f.tts_prefetch.disabled = (!live && !f.tts_timeline.checked) || manual || (mode === 'browser' && !sync);
    f.tts_avatar.disabled = manual || !avatarEnabled;
    f.tts_actions.disabled = !sync;
    f.autoplay.disabled = manual;
    $('#output-reset').disabled = !form.dataset.dirty;
    $('#output-state').textContent = form.dataset.dirty ? '尚未保存' : '';
    $('#speed-value').textContent = `${Number(f.speed.value).toFixed(2)}×`;
    for (const chip of $$('#output-chips [data-voice]')) {
      const selected = chip.dataset.voice === f.voice.value;
      chip.classList.toggle('is-selected', selected);
      chip.setAttribute('aria-pressed', String(selected));
    }
    const destination = {system: '系统扬声器', browser: '浏览器', manual: '手动回放'}[mode];
    const timeline = f.tts_timeline.checked && (state.config.modules.llm.kind === 'animus' || sync);
    let format = '完整 WAV';
    const stream = pcm && f.tts_streaming.checked && Number(f.speed.value) === 1;
    if (live || timeline) {
      format = (live ? '边生成边说' : '表演时间线') + (stream && !sync ? ' · 首段 PCM' : ' · 分段 WAV');
    } else if (stream) format = sync ? 'WAV / PCM 自动选择' : '优先流式 PCM';
    $('#output-route').textContent = `${format}  →  ${destination}${sync ? '  +  Avatar' : ''}`;
    $('#playback-note').textContent = manual ? '只生成录音，不自动出声或驱动形象。在运行记录中手动播放。' :
      mode === 'system' ? '由运行 SoulMate 的设备出声。系统播放失败时可由面板接续播放。' :
      sync ? '优先由 Avatar 显示页播放。未就绪时由面板播放合并后的录音。' : '面板接收完整录音。需要自动出声时，请打开下方开关。';
    $('#avatar-note').textContent = manual ? '手动回放模式不驱动虚拟形象。' : !avatarEnabled ? '请先在模块管理启用 Avatar。' :
      sync ? '需要打开 Avatar 网页或桌面形象。未就绪时仍会正常生成语音。' : '仅输出语音，条件播报也不会驱动 Avatar。';
  }

  async function saveOutput(form) {
    const f = form.elements;
    const pipeline = {tts_playback: f.tts_playback.value};
    for (const key of outputFlags) pipeline[key] = f[key].checked;
    const options = {voice: f.voice.value.trim(), speed: Number(f.speed.value)};
    const autoplay = f.autoplay.checked;
    const submit = $('button[type="submit"]', form);
    if (submit.disabled) return;
    // A local autoplay change must not reinitialize the server's adapters and watcher.
    const body = {};
    if (Object.keys(pipeline).some(key => pipeline[key] !== state.config.pipeline[key])) body.pipeline = pipeline;
    if (Object.keys(options).some(key => options[key] !== state.config.modules.tts.options[key])) {
      body.modules = {tts: {options}};
    }
    submit.disabled = true;
    form.inert = true;
    try {
      if (Object.keys(body).length) {
        const data = await request('/api/config', {method: 'PUT', body});
        state.config = data.config;
      }
      state.autoPlay = autoplay;
      let message = '语音输出已保存';
      try { localStorage.setItem('soulmate_autoplay', autoplay ? '1' : '0'); }
      catch { message = '语音输出已保存，浏览器自动播放偏好仅本次有效'; }
      renderOutput(true);
      toast(message);
      refreshStatus();
    } catch (err) {
      if (err.message !== '需要访问令牌') toast(err.message, 'error');
    } finally {
      form.inert = false;
      submit.disabled = false;
    }
  }

  function switchModule(role) {
    if (!ROLES.includes(role)) return;
    if (state.view === 'modules') captureModuleForm(state.selectedRole);
    state.selectedRole = role;
    renderModuleTabs();
    renderModuleForm();
    renderRemotePanel();
    loadRemote(role);
  }

  async function playFromBeat(button) {
    const audio = button.closest('.run-card').querySelector('.output-audio');
    if (!audio) return;
    try {
      await loadAudio(audio, audio.dataset.audioUrl);
      audio.currentTime = Number(button.dataset.beatMs) / 1000;
      await audio.play();
    } catch {
      toast('无法从这一段回放，请使用下方播放器。', 'error');
    }
  }

  function onClick(event) {
    const beat = event.target.closest('[data-beat-ms]');
    if (beat) { playFromBeat(beat); return; }
    const viewTarget = event.target.closest('[data-view]');
    if (viewTarget) { navigate(viewTarget.dataset.view); return; }
    if (event.target.closest('#sidebar-offload-toggle')) { toggleOffload(); return; }
    const memory = event.target.closest('[data-memory]');
    if (memory) { moveVoiceMemory(memory.dataset.memory); return; }
    const asrMemory = event.target.closest('[data-asr-memory]');
    if (asrMemory) { remoteAction('asr', { action: asrMemory.dataset.asrMemory }); return; }
    const gotoRole = event.target.closest('[data-goto-role]');
    if (gotoRole) { state.selectedRole = gotoRole.dataset.gotoRole; navigate('modules'); return; }
    const tab = event.target.closest('[data-module-tab]');
    if (tab) { switchModule(tab.dataset.moduleTab); return; }
    if (event.target.closest('[data-retry-boot]')) { boot(); return; }
    if (event.target.closest('#module-test-btn')) { testModule(); return; }
    const service = event.target.closest('[data-service]');
    if (service) { controlModule(service.dataset.service); return; }
    if (event.target.closest('#start-all-modules-btn')) { runBulkModuleAction('start'); return; }
    if (event.target.closest('#stop-all-modules-btn')) { runBulkModuleAction('stop'); return; }
    if (event.target.closest('#shutdown-service-btn')) { shutdownService(); return; }
    if (event.target.closest('#wake-sync-btn')) { syncWakeWords(); return; }
    const addPhrase = event.target.closest('[data-add-phrase]');
    if (addPhrase) { appendPhraseRow(addPhrase.dataset.addPhrase); return; }
    const removePhrase = event.target.closest('[data-remove-phrase]');
    if (removePhrase) {
      const row = removePhrase.closest('[data-phrase-row]');
      const group = removePhrase.closest('[data-phrase-group]');
      if (row) row.remove();
      const rowsBox = group ? group.querySelector('[data-phrase-rows]') : null;
      if (rowsBox && !rowsBox.querySelector('[data-phrase-row]')) {
        rowsBox.innerHTML = '<div class="empty-state compact"><p>还没有语句，点击“新增语句”添加。</p></div>';
      }
      return;
    }
    const editor = event.target.closest('[data-editor]');
    if (editor) { controlEditor(editor.dataset.editor); return; }
    const refreshVoices = event.target.closest('#editor-refresh');
    if (refreshVoices) { refreshVoices.disabled = true; loadRemote('tts'); return; }
    const previewBtn = event.target.closest('[data-preview-phrase], [data-preview-voice]');
    if (previewBtn) { previewPhrase(previewBtn); return; }
    if (event.target.closest('#announcement-replay')) { replayAnnouncement(); return; }
    if (event.target.closest('#announcement-dismiss')) {
      disarmAnnouncementUnlock();
      const bar = $('#announcement-bar');
      if (bar) bar.hidden = true;
      return;
    }
    const kernel = event.target.closest('[data-kernel-action]');
    if (kernel) { remoteAction('wake', { action: kernel.dataset.kernelAction }); return; }
    if (event.target.closest('#animus-switch-persona')) {
      const select = $('#animus-persona');
      if (select) remoteAction('llm', { action: 'switch_persona', id: select.value });
      return;
    }
    if (event.target.closest('#animus-set-default')) {
      const select = $('#animus-default-model');
      if (select) {
        const parts = String(select.value).split('::');
        remoteAction('llm', { action: 'set_default_model', providerId: parts[0], modelId: parts.slice(1).join('::') });
      }
      return;
    }
    if (event.target.closest('#animus-reset-session')) { remoteAction('llm', { action: 'reset_latest_session' }); return; }
    const displayButton = event.target.closest('[data-display]');
    if (displayButton) { switchAvatarDisplay(displayButton.dataset.display); return; }
    if (event.target.closest('#avatar-enter-btn')) { remoteAction('avatar', { action: 'enter' }, 'Avatar 正在探出头'); return; }
    if (event.target.closest('#avatar-leave-btn')) { remoteAction('avatar', { action: 'leave' }, 'Avatar 正在退场'); return; }
    if (event.target.closest('#avatar-action-send')) {
      const select = $('#avatar-action-select');
      if (select && select.value) remoteAction('avatar', { action: 'action', name: select.value }, '已向 Avatar 发送动作');
      return;
    }
    const voice = event.target.closest('[data-voice]');
    if (voice) { $('#output-form').elements.voice.value = voice.dataset.voice; updateOutput(true); return; }
    if (event.target.closest('#refresh-runs')) { pollRuns(); return; }
    if (event.target.closest('#studio-refresh-runs')) { pollRuns(); renderStudioRecent(); return; }
  }

async function onSubmit(event) {
    const form = event.target;
    if (form.id === 'token-form') {
      event.preventDefault();
      const value = $('#token-input').value.trim();
      if (value) localStorage.setItem('soulmate_token', value);
      else localStorage.removeItem('soulmate_token');
      closeTokenModal();
      boot();
      return;
    }
    if (form.id === 'text-form') {
      event.preventDefault();
      const input = $('#text-input');
      const text = input.value.trim();
      if (!text) { toast('先输入一句话', 'error'); return; }
      input.value = '';
      await submitText(text);
      return;
    }
    if (form.id === 'module-form') {
      event.preventDefault();
      await saveModule();
      return;
    }
    if (form.id === 'announcement-form') {
      event.preventDefault();
      await saveAnnouncements();
      return;
    }
    if (form.id === 'kws-remote-form') {
      event.preventDefault();
      const payload = {
        speaker_threshold: Number(form.elements.speaker_threshold.value),
        wake_threshold: Number(form.elements.wake_threshold.value),
        auto_transcribe: form.elements.auto_transcribe.checked,
      };
      try {
        await request('/api/modules/wake/remote', { method: 'PUT', body: payload });
        toast('KWS 运行时设置已更新');
        loadRemote('wake');
        refreshStatus();
      } catch (err) {
        if (err.message !== '需要访问令牌') toast(err.message, 'error');
      }
      return;
    }
    if (form.id === 'output-form') {
      event.preventDefault();
      await saveOutput(form);
      return;
    }
    if (form.id === 'pipeline-form') {
      event.preventDefault();
      const payload = {
        retain_runs: Number(form.elements.retain_runs.value),
        max_audio_mb: Number(form.elements.max_audio_mb.value),
        max_text_chars: Number(form.elements.max_text_chars.value),
        auto_launch_modules: form.elements.auto_launch_modules.checked,
        residency: form.elements.residency.value,
        asr_game_guard: form.elements.asr_game_guard.checked,
        exit_actions: Object.fromEntries(ROLES.map(role => [role, form.elements[`exit_${role}`].value])),
      };
      try {
        const data = await request('/api/config', { method: 'PUT', body: { pipeline: payload } });
        state.config = data.config;
        renderPipelinePanel();
        toast('管线偏好已保存');
        refreshStatus();
      } catch (err) {
        if (err.message !== '需要访问令牌') toast(err.message, 'error');
      }
    }
  }

  function onChange(event) {
    const target = event.target;
    if (target.matches('#pipeline-form select[name="residency"]')) {
      $('#exit-options').hidden = target.value !== 'custom';
    }
    if (target.id === 'editor-idle') { state.editorIdle = target.checked; return; }
    if (target.matches('#module-form select[name="kind"]')) {
      const role = state.selectedRole;
      captureModuleForm(role);
      const nextKind = target.value;
      const meta = kindMeta(role, nextKind);
      const draft = state.drafts[role];
      draft.kind = nextKind;
      draft.base_url = meta ? meta.default_base_url : '';
      draft.options = defaultOptions(meta);
      draft.api_key = '';
      draft.clear_api_key = false;
      renderModuleForm();
      return;
    }
    if (target.matches('[data-launch-sync]')) {
      const form = $('#module-form');
      const role = state.selectedRole;
      const draft = state.drafts[role];
      const meta = draft ? kindMeta(role, draft.kind) : null;
      if (form && meta && meta.launch && meta.launch.supported) {
        const hostField = form.elements.namedItem('launch_host');
        const portField = form.elements.namedItem('launch_port');
        const baseField = form.elements.namedItem('base_url');
        const hostText = hostField ? hostField.value.trim() : '';
        const portText = portField ? portField.value.trim() : '';
        if (baseField && hostText && portText) {
          const connectHost = (hostText === '0.0.0.0' || hostText === '::') ? '127.0.0.1' : hostText;
          const hostPart = connectHost.includes(':') && !connectHost.startsWith('[') ? '[' + connectHost + ']' : connectHost;
          baseField.value = 'http://' + hostPart + ':' + portText;
        }
      }
    }
    if (target.form?.id === 'module-form') {
      const hint = $('#module-dirty-hint');
      if (hint) hint.textContent = '有未保存的更改';
    }
    if (target.id === 'audio-upload') {
      const file = target.files && target.files[0];
      target.value = '';
      if (file) submitAudio(file, file.name || 'upload.wav');
    }
  }

  function onKeydown(event) {
    if (event.key === 'Escape' && !$('#token-modal').hidden) {
      closeTokenModal();
      return;
    }
    if (event.key !== 'Enter' && event.key !== ' ') return;
    const step = event.target.closest ? event.target.closest('.pipe-step[role="button"]') : null;
    if (step) {
      event.preventDefault();
      step.click();
    }
  }

  function onAuxClick(event) {
    if (event.target.closest('#sidebar-token-btn')) {
      openTokenModal('输入访问令牌。');
      return;
    }
    if (event.target.closest('#token-cancel') || event.target === $('#token-modal')) {
      closeTokenModal();
    }
  }

  function restoreAutoplay() {
    const toggle = $('#autoplay-toggle');
    if (!toggle) return;
    let saved = '';
    try { saved = localStorage.getItem('soulmate_autoplay') || ''; } catch (err) { saved = ''; }
    toggle.checked = saved === '1';
    state.autoPlay = toggle.checked;
  }

  function bindEvents() {
    document.addEventListener('click', onClick);
    document.addEventListener('click', onAuxClick);
    document.addEventListener('submit', onSubmit);
    document.addEventListener('change', onChange);
    document.addEventListener('keydown', onKeydown);
    $('#mic-button').addEventListener('click', toggleMic);
    $('#report-enabled').addEventListener('change', () => updateReportAccess('toggle'));
    $('#report-rotate').addEventListener('click', () => updateReportAccess('rotate'));
    $('#report-refresh').addEventListener('click', () => updateReportAccess());
    $('#report-copy').addEventListener('click', copyReportKey);
    document.addEventListener('visibilitychange', pollReportAccess);
    window.addEventListener('pagehide', resetReportAccess);
    window.addEventListener('pageshow', event => { if (event.persisted) pollReportAccess(); });
  }

  initOutputControls();
  restoreAutoplay();
  bindEvents();
  boot();
})();
