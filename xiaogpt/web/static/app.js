(function () {
  'use strict';

  var $ = function (id) { return document.getElementById(id); };

  var state = {
    status: null,
    config: null,
    providers: null,
    session: { recent: [], history: [] },
    editingProfileId: null,
    qr: null,
    qrTimer: null,
    eventSource: null,
    pollTimer: null,
    refreshing: false,
    activeTab: 'overview'
  };

  var TAB_TITLES = {
    overview: '总览',
    models: '模型 API',
    chat: '对话接管',
    wake: '唤醒词与提示词',
    tts: '语音 TTS',
    system: '系统与安全'
  };

  var VENDORS = {
    deepseek: {
      label: 'DeepSeek', provider: 'deepseek', apiBase: '', apiFormat: '',
      models: ['deepseek-chat', 'deepseek-reasoner'],
      tokenLimit: 5000000,
      quotaHint: '参考 DeepSeek 新用户约 500 万 tokens 免费额度（以官网实际到账为准，可自行修改；0 = 不限）。',
      hint: '模型填 deepseek-chat（快速）或 deepseek-reasoner（思考）；也可以在下面“思考模式”里切换。'
    },
    doubao: {
      label: '豆包（火山方舟）', provider: 'doubao', apiBase: '', apiFormat: '',
      models: ['doubao-seed-1-6-250615', 'doubao-seed-1-6-flash-250615'],
      tokenLimit: 500000,
      quotaHint: '参考火山方舟新用户每模型 50 万 tokens 免费额度（另有每日协作奖励，以控制台为准，可自行修改；0 = 不限）。',
      hint: '模型填火山方舟的模型 ID 或接入点 ep-xxxx；支持“思考模式”开关。'
    },
    qwen: {
      label: '通义千问（阿里云百炼）', provider: 'openai',
      apiBase: 'https://dashscope.aliyuncs.com/compatible-mode/v1', apiFormat: 'chat',
      models: ['qwen-plus', 'qwen-turbo', 'qwen3-max'],
      tokenLimit: 1000000,
      quotaHint: '参考阿里云百炼新用户每模型 100 万 tokens 免费额度（90 天有效，以控制台为准，可自行修改；0 = 不限）。',
      hint: '已自动填好百炼兼容地址；“思考模式”会映射为 enable_thinking。'
    },
    openai: {
      label: 'OpenAI', provider: 'openai', apiBase: '', apiFormat: '',
      models: ['gpt-4o-mini', 'gpt-5-mini', 'gpt-5'],
      tokenLimit: 0,
      quotaHint: 'OpenAI 官方 API 无默认免费额度（按量计费），默认 0 = 不限；如需控制花费可自行填写限额。',
      hint: 'OpenAI 推理模型支持“思考模式”；gpt-4o 等普通模型会忽略该开关。'
    },
    moonshot: {
      label: '月之暗面 Kimi', provider: 'moonshot',
      apiBase: 'https://api.moonshot.cn/v1', apiFormat: '',
      models: ['kimi-k2-0905-preview', 'kimi-latest'],
      tokenLimit: 3000000,
      quotaHint: '参考 Kimi 新用户 15 元代金券/约 300 万 tokens 测试额度（以控制台为准，可自行修改；0 = 不限）。',
      hint: '已填好国内站地址，可在“高级配置”里修改。'
    },
    zai: {
      label: '智谱 GLM', provider: 'zai',
      apiBase: 'https://open.bigmodel.cn/api/paas/v4', apiFormat: '',
      models: ['glm-4.6'],
      tokenLimit: 0,
      quotaHint: '智谱部分 Flash 模型免费、GLM-4.6 等按量计费，没有统一免费额度（默认 0 = 不限，可自行填写限额）。',
      hint: '已填好智谱开放平台地址，可在“高级配置”里修改。'
    },
    custom: {
      label: '自定义（自己填 provider:model）', provider: '', apiBase: '', apiFormat: '',
      models: [],
      tokenLimit: 0,
      quotaHint: '自定义服务商默认 0 = 不限；可按平台免费额度自行填写 Token 总量限额。',
      hint: '模型栏直接填完整格式 provider:model，例如 ollama:llama3。'
    }
  };

  var THINKING_LABELS = { '': '默认（跟随模型）', 'off': '快速模式（关闭思考）', 'on': '思考模式（开启推理）' };

  var TTS_PROVIDERS = {
    mi: {
      label: '小米 API 语音（mi 引擎，小爱朗读）', engine: 'mi',
      hint: '直接调用小米接口让小爱音箱朗读文本，无需任何密钥，和顶部“小爱自带语音”是同一个 mi 引擎。',
      fields: []
    },
    mimo: {
      label: '小米 MiMo TTS（自定义音色/风格）', engine: 'mimo',
      hint: '调用小米 MiMo 语音大模型（mimo-v2.5-tts 等）合成音频再播放，需要 MiMo API Key；可选音色：mimo_default、冰糖、茉莉、苏打、白桦、Mia、Chloe、Milo、Dean。',
      fields: [
        { key: 'api_key', label: 'MiMo API Key（必填）', secret: true },
        { key: 'model', label: '模型 ID（可选）', placeholder: 'mimo-v2.5-tts' },
        { key: 'voice', label: '音色 ID（可选）', placeholder: 'mimo_default / 冰糖 / 茉莉 ...' },
        { key: 'style', label: '风格描述（可选，自然语言）', placeholder: '温柔知性的女声，语速稍慢' }
      ]
    },
    edge: {
      label: '微软 Edge 语音（免费）', engine: 'edge',
      hint: '无需密钥，直接可用；音色不填默认 zh-CN-XiaoxiaoNeural。',
      fields: [{ key: 'voice', label: '音色（可选）', placeholder: 'zh-CN-XiaoxiaoNeural' }]
    },
    openai: {
      label: 'OpenAI TTS', engine: 'openai',
      hint: '需要 OpenAI API Key，也支持填 OpenAI 兼容的语音服务地址。',
      fields: [
        { key: 'api_key', label: 'API Key', secret: true },
        { key: 'voice', label: '音色（可选）', placeholder: 'alloy' },
        { key: 'api_base', label: 'API 地址（可选）', placeholder: 'https://api.openai.com/v1' },
        { key: 'model', label: '模型（可选）', placeholder: 'tts-1' }
      ]
    },
    volc: {
      label: '火山引擎语音', engine: 'volc',
      hint: '在火山引擎语音技术控制台创建应用后可拿到这三项。',
      fields: [
        { key: 'access_key', label: 'Access Key', secret: true },
        { key: 'secret_key', label: 'Secret Key', secret: true },
        { key: 'app_key', label: 'App Key', secret: true },
        { key: 'voice', label: '音色（可选）', placeholder: 'zh_female_qingxin' }
      ]
    },
    azure: {
      label: '微软 Azure 语音', engine: 'azure',
      hint: '在 Azure 语音服务里获取密钥和区域（例如 eastasia）。',
      fields: [
        { key: 'speech_key', label: 'Speech Key', secret: true },
        { key: 'speech_region', label: '区域 Region', placeholder: 'eastasia' },
        { key: 'voice', label: '音色（可选）', placeholder: 'zh-CN-XiaoxiaoNeural' }
      ]
    },
    minimax: {
      label: 'MiniMax 语音', engine: 'minimax',
      hint: '填 MiniMax 开放平台的 API Key 和 Group ID。',
      fields: [
        { key: 'api_key', label: 'API Key', secret: true },
        { key: 'group_id', label: 'Group ID' },
        { key: 'voice', label: '音色（可选）' }
      ]
    },
    baidu: {
      label: '百度语音', engine: 'baidu',
      hint: '填百度智能云语音技术的 API Key 和 Secret Key。',
      fields: [
        { key: 'api_key', label: 'API Key', secret: true },
        { key: 'secret_key', label: 'Secret Key', secret: true },
        { key: 'voice', label: '音色（可选）' }
      ]
    },
    fish: {
      label: 'Fish Audio', engine: 'fish',
      hint: '填 Fish Audio 的 API Key，音色可填官方音色 ID。',
      fields: [
        { key: 'api_key', label: 'API Key', secret: true },
        { key: 'voice', label: '音色（可选）' }
      ]
    },
    google: {
      label: 'Google 语音', engine: 'google',
      hint: '需要本机具备 Google 应用凭据（GOOGLE_APPLICATION_CREDENTIALS），一般用户无需选择。',
      fields: [{ key: 'voice', label: '音色（可选）', placeholder: 'cmn-CN-Wavenet-A' }]
    },
    custom: {
      label: '其他（自己在高级配置里填 JSON）', engine: '', hint: '在下方高级配置里直接填写引擎标识和 JSON 参数。', fields: []
    }
  };

  function esc(value) {
    return String(value === null || value === undefined ? '' : value).replace(/[&<>"']/g, function (ch) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch];
    });
  }

  function getCookie(name) {
    var parts = ('; ' + document.cookie).split('; ' + name + '=');
    if (parts.length === 2) return parts.pop().split(';').shift();
    return '';
  }

  function fmtTime(value, short) {
    if (value === null || value === undefined || value === '') return '-';
    var date = typeof value === 'number' ? new Date(value * 1000) : new Date(value);
    if (isNaN(date.getTime())) return String(value);
    var pad = function (n) { return String(n).padStart(2, '0'); };
    var text = pad(date.getMonth() + 1) + '-' + pad(date.getDate()) + ' ' + pad(date.getHours()) + ':' + pad(date.getMinutes()) + ':' + pad(date.getSeconds());
    if (short) return text;
    return date.getFullYear() + '-' + text;
  }

  function fmtUptime(seconds) {
    var s = Number(seconds) || 0;
    var d = Math.floor(s / 86400);
    var h = Math.floor((s % 86400) / 3600);
    var m = Math.floor((s % 3600) / 60);
    if (d > 0) return d + '天 ' + h + '小时 ' + m + '分';
    if (h > 0) return h + '小时 ' + m + '分';
    return m + '分钟';
  }

  function toast(message, type) {
    var box = $('toasts');
    var el = document.createElement('div');
    el.className = 'toast ' + (type || 'ok');
    el.textContent = message;
    box.appendChild(el);
    setTimeout(function () {
      if (el.parentNode) el.parentNode.removeChild(el);
    }, type === 'err' ? 5200 : 3200);
  }

  function setBusy(button, busy) {
    if (!button) return;
    button.disabled = !!busy;
  }

  function stopEventStream() {
    if (state.eventSource) {
      state.eventSource.close();
      state.eventSource = null;
    }
    if (state.pollTimer) {
      clearInterval(state.pollTimer);
      state.pollTimer = null;
    }
  }

  async function api(path, options) {
    options = options || {};
    var method = options.method || 'GET';
    var headers = { 'Accept': 'application/json' };
    var init = { method: method, headers: headers, credentials: 'same-origin' };
    if (options.body !== undefined) {
      headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(options.body);
    }
    if (method !== 'GET' && method !== 'HEAD') {
      headers['X-Xiaogpt-Request'] = '1';
      headers['X-Xiaogpt-CSRF'] = getCookie('xiaogpt_csrf');
    }
    var response;
    try {
      response = await fetch(path, init);
    } catch (err) {
      throw new Error('网络连接失败，请检查服务是否在线');
    }
    var json = null;
    try { json = await response.json(); } catch (err) { json = null; }
    if (response.status === 401 && path !== '/api/auth/login' && path !== '/api/auth/status') {
      stopEventStream();
      showLogin('登录已过期，请重新登录');
      var unauth = new Error('请先登录');
      unauth.handled = true;
      throw unauth;
    }
    if (!response.ok || !json || json.ok === false) {
      var message = (json && json.error && json.error.message) ? json.error.message : ('请求失败（HTTP ' + response.status + '）');
      var error = new Error(message);
      error.status = response.status;
      error.code = (json && json.error && json.error.code) || '';
      throw error;
    }
    return json.data;
  }

  /* ------------------------------------------------------------------ auth */

  function showLogin(hint) {
    $('app-view').classList.add('hidden');
    $('login-view').classList.remove('hidden');
    $('login-password').value = '';
    $('login-error').classList.add('hidden');
    var hintEl = $('login-hint');
    if (hint) {
      hintEl.textContent = hint;
      hintEl.classList.remove('hidden');
    } else {
      hintEl.classList.add('hidden');
    }
    setTimeout(function () { $('login-password').focus(); }, 50);
  }

  function showApp() {
    $('login-view').classList.add('hidden');
    $('app-view').classList.remove('hidden');
  }

  async function onLoginSubmit(event) {
    event.preventDefault();
    var button = $('btn-login');
    var errorEl = $('login-error');
    errorEl.classList.add('hidden');
    var password = $('login-password').value;
    if (!password) {
      errorEl.textContent = '请输入密码';
      errorEl.classList.remove('hidden');
      return;
    }
    setBusy(button, true);
    try {
      // Ensure CSRF cookie exists even if the initial status call failed.
      if (!getCookie('xiaogpt_csrf')) {
        await api('/api/auth/status');
      }
      await api('/api/auth/login', { method: 'POST', body: { password: password } });
      $('login-password').value = '';
      showApp();
      await loadAll();
      toast('登录成功');
    } catch (err) {
      errorEl.textContent = err.message || '登录失败';
      errorEl.classList.remove('hidden');
    } finally {
      setBusy(button, false);
    }
  }

  async function onLogout() {
    try {
      await api('/api/auth/logout', { method: 'POST', body: {} });
    } catch (err) { /* ignore */ }
    stopEventStream();
    showLogin('已退出登录');
  }

  /* -------------------------------------------------------------- data load */

  async function loadAll() {
    var results = await Promise.all([
      api('/api/status'),
      api('/api/config'),
      api('/api/providers'),
      api('/api/session')
    ]);
    state.status = results[0];
    state.config = results[1];
    state.providers = results[2];
    state.session = results[3] || { recent: [], history: [] };
    renderStatus();
    fillConfigForms(true);
    renderProviders();
    renderSession();
    connectEvents();
    startPolling();
    refreshQrState();
  }

  async function refreshAll(silent) {
    if (state.refreshing) return;
    state.refreshing = true;
    try {
      var results = await Promise.all([
        api('/api/status'),
        api('/api/config'),
        api('/api/providers'),
        api('/api/session')
      ]);
      state.status = results[0];
      state.config = results[1];
      state.providers = results[2];
      state.session = results[3] || { recent: [], history: [] };
      renderStatus();
      fillConfigForms(false);
      renderProviders();
      renderSession();
    } catch (err) {
      if (!err.handled && !silent) toast(err.message, 'err');
    } finally {
      state.refreshing = false;
    }
  }

  async function refreshStatus() {
    try {
      state.status = await api('/api/status');
      renderStatus();
    } catch (err) {
      if (!err.handled) { /* transient poll errors are ignored */ }
    }
  }

  async function refreshConfigAndStatus() {
    var results = await Promise.all([api('/api/status'), api('/api/config'), api('/api/providers')]);
    state.status = results[0];
    state.config = results[1];
    state.providers = results[2];
    renderStatus();
    fillConfigForms(true);
    renderProviders();
  }

  async function refreshSession() {
    try {
      state.session = await api('/api/session');
      renderSession();
    } catch (err) { /* ignore */ }
  }

  /* ------------------------------------------------------------- rendering */

  function renderStatus() {
    var s = state.status;
    if (!s) return;
    $('side-version').textContent = '版本 ' + (s.version || '-');
    $('top-sub').textContent = '设备 ' + (s.hardware || '-') + ' · ' + (s.mi_did || '未选择设备') + ' · 模型 ' + (s.model || '-');

    var badge = $('pause-badge');
    var toggleBtn = $('btn-toggle-pause');
    if (s.paused) {
      badge.textContent = '已暂停';
      badge.className = 'badge paused';
      toggleBtn.textContent = '恢复接管';
    } else {
      badge.textContent = '运行中';
      badge.className = 'badge';
      toggleBtn.textContent = '暂停接管';
    }

    $('ov-state').textContent = s.paused ? '已暂停接管' : (s.in_conversation ? '持续对话中' : '运行中');
    $('ov-state-sub').textContent = '版本 ' + (s.version || '-') + (s.logged_in ? ' · 已登录小米' : '');
    $('ov-model').textContent = s.model || '-';
    var providerName = '';
    if (s.active_provider && state.providers) {
      var active = (state.providers.providers || []).filter(function (p) { return p.id === s.active_provider; })[0];
      providerName = active ? active.name : s.active_provider;
    }
    $('ov-provider-sub').textContent = (providerName ? ('档案：' + providerName) : ('档案数：' + (s.providers_count || 0))) + ' · ' + (THINKING_LABELS[(state.config && state.config.thinking) || ''] || THINKING_LABELS['']);
    $('ov-tts').textContent = s.tts || '-';
    $('ov-keyword').textContent = (s.keyword || []).join(' / ') || '-';
    var auth = s.auth || {};
    if (s.logged_in) {
      $('ov-login').textContent = '已登录';
    } else if (auth.reauth_required) {
      $('ov-login').textContent = '已失效';
    } else {
      $('ov-login').textContent = (s.token && s.token.configured) ? '已保存凭据' : '未登录';
    }
    var tokenSub = s.token && s.token.configured
      ? ('token ' + (s.token.encrypted ? '已加密' : '未加密') + ' · ' + fmtTime(s.token.updated_at))
      : '请到「系统与安全」扫码登录';
    if (auth.last_refresh_error) tokenSub = '续期失败：' + auth.last_refresh_error;
    $('ov-token-sub').textContent = tokenSub;
    $('ov-device').textContent = s.mi_did || '未指定';
    $('ov-hardware-sub').textContent = (s.hardware || '-') + (s.device_id ? (' · ' + s.device_id) : '');
    $('ov-poll').textContent = fmtTime(s.last_poll_at);
    $('ov-uptime').textContent = '已运行 ' + fmtUptime(s.uptime);
    $('ov-error').textContent = s.last_error || '无';
    $('ov-error').title = s.last_error || '';

    renderQaInto($('ov-lastqa'), s.last_qa ? [s.last_qa] : [], '暂无问答记录');

    // Chat tab status
    $('chat-paused').textContent = s.paused ? '已暂停' : '运行中';
    $('chat-inconv').textContent = s.in_conversation ? '是' : '否';
    $('chat-poll').textContent = fmtTime(s.last_poll_at);
    $('chat-last-error').textContent = s.last_error || '无';

    renderUsage();
    renderMiLogin();
  }

  /* ---------------------------------------------------------- usage quota */

  function fmtTokens(n) {
    return Number(n || 0).toLocaleString('zh-CN');
  }

  function renderUsage() {
    var s = state.status || {};
    var u = s.usage;
    if (!u) return;
    var badge = $('usage-badge');
    var pausedForQuota = !!u.paused_for_quota;
    if (u.blocked && pausedForQuota) {
      badge.textContent = '已达限额，已停止接管';
      badge.className = 'badge paused';
    } else if (u.blocked && u.override) {
      badge.textContent = '手动恢复中（已超限）';
      badge.className = 'badge paused';
    } else if (u.blocked) {
      badge.textContent = '已达限额';
      badge.className = 'badge paused';
    } else {
      badge.textContent = '正常';
      badge.className = 'badge';
    }
    $('usage-model').textContent = u.model || '-';
    var scopes = [['每日', 'daily'], ['每周', 'weekly'], ['每月', 'monthly'], ['总量', 'total']];
    $('usage-current').innerHTML = scopes.map(function (pair) {
      var used = (u.used && u.used[pair[1]]) || 0;
      var limit = (u.limits && u.limits[pair[1]]) || 0;
      var suffix = limit > 0
        ? (' / ' + fmtTokens(limit) + '（' + Math.min(100, Math.round(used / limit * 100)) + '%）')
        : ' / 不限';
      return '<div><strong>' + pair[0] + '：</strong>' + fmtTokens(used) + suffix + '</div>';
    }).join('');
    var resets = u.resets || {};
    var resetText = '周期重置：每日 ' + (resets.daily || '-') + '，每周 ' + (resets.weekly || '-') + '，每月 ' + (resets.monthly || '-') + '（按本机时间）';
    if (u.reason) resetText += '。当前触发：' + u.reason;
    if (u.override) resetText += '。已手动恢复，本周期内不再自动拦截';
    $('usage-reset').textContent = resetText;
    $('btn-usage-resume').classList.toggle('hidden', !(u.blocked || pausedForQuota));
    if (!isEditing($('usage-form'))) {
      var limits = u.limits || {};
      $('ul-daily').value = limits.daily || 0;
      $('ul-weekly').value = limits.weekly || 0;
      $('ul-monthly').value = limits.monthly || 0;
      $('ul-total').value = limits.total || 0;
    }
    var models = u.models || [];
    $('usage-models').textContent = models.length > 1
      ? ('各模型今日 / 累计：' + models.map(function (m) {
          return m.model + ' 今日 ' + fmtTokens(m.daily) + '，累计 ' + fmtTokens(m.total);
        }).join('；'))
      : '';
  }

  async function onSaveUsageLimits(event) {
    event.preventDefault();
    var button = $('btn-save-usage-limits');
    function readNum(id) {
      var value = parseInt($(id).value, 10);
      return isNaN(value) || value < 0 ? 0 : value;
    }
    var payload = {
      token_limit_daily: readNum('ul-daily'),
      token_limit_weekly: readNum('ul-weekly'),
      token_limit_monthly: readNum('ul-monthly'),
      token_limit_total: readNum('ul-total')
    };
    setBusy(button, true);
    try {
      await api('/api/config', { method: 'PATCH', body: payload });
      toast('Token 限额已保存');
      await refreshConfigAndStatus();
    } catch (err) {
      if (!err.handled) toast(err.message, 'err');
    } finally {
      setBusy(button, false);
    }
  }

  async function onUsageResume() {
    var button = $('btn-usage-resume');
    setBusy(button, true);
    try {
      await api('/api/runtime/resume', { method: 'POST', body: {} });
      toast('已手动恢复接管（本周期内继续使用）');
      await refreshStatus();
    } catch (err) {
      if (!err.handled) toast(err.message, 'err');
    } finally {
      setBusy(button, false);
    }
  }

  function renderQaInto(container, items, emptyText) {
    container.innerHTML = '';
    if (!items || !items.length) {
      var empty = document.createElement('div');
      empty.className = 'qa-empty muted';
      empty.textContent = emptyText || '暂无记录';
      container.appendChild(empty);
      return;
    }
    items.forEach(function (item) {
      if (!item) return;
      var card = document.createElement('div');
      card.className = 'qa-item';
      var q = document.createElement('div');
      q.className = 'qa-q';
      q.textContent = '问：' + (item.query || '');
      var a = document.createElement('div');
      a.className = 'qa-a';
      a.textContent = '答：' + (item.answer || '');
      var t = document.createElement('div');
      t.className = 'qa-time';
      t.textContent = fmtTime(item.time) + (item.elapsed !== undefined && item.elapsed !== null ? (' · 耗时 ' + item.elapsed + 's') : '');
      card.appendChild(q);
      card.appendChild(a);
      card.appendChild(t);
      container.appendChild(card);
    });
  }

  function renderSession() {
    var session = state.session || { recent: [], history: [] };
    var recent = (session.recent || []).slice().reverse();
    renderQaInto($('recent-list'), recent, '暂无问答记录');

    var historyBox = $('history-list');
    historyBox.innerHTML = '';
    var history = session.history || [];
    if (!history.length) {
      var empty = document.createElement('div');
      empty.className = 'qa-empty muted';
      empty.textContent = '暂无上下文';
      historyBox.appendChild(empty);
    } else {
      history.forEach(function (msg) {
        var row = document.createElement('div');
        row.className = 'history-msg ' + (msg.role === 'user' ? 'user' : 'assistant');
        var tag = document.createElement('span');
        tag.className = 'role-tag';
        tag.textContent = msg.role || 'unknown';
        var text = document.createElement('span');
        text.textContent = msg.content || '';
        row.appendChild(tag);
        row.appendChild(text);
        historyBox.appendChild(row);
      });
    }
  }

  function isEditing(container) {
    var active = document.activeElement;
    if (!active || !container) return false;
    return container.contains(active) && ['INPUT', 'TEXTAREA', 'SELECT'].indexOf(active.tagName) !== -1;
  }

  function fillConfigForms(force) {
    var cfg = state.config;
    var s = state.status;
    if (!cfg) return;

    
    if (force || !isEditing($('wake-form'))) {
      $('wk-keyword').value = (cfg.keyword || []).join('\n');
      $('wk-change').value = (cfg.change_prompt_keyword || []).join('\n');
      $('wk-start').value = cfg.start_conversation || '';
      $('wk-end').value = cfg.end_conversation || '';
      $('wk-prompt').value = cfg.prompt || '';
      $('wk-mute').checked = !!cfg.mute_xiaoai;
      $('wk-stream').checked = !!cfg.stream;
      $('wk-verbose').value = String(cfg.verbose || 0);
    }

    if (force || (!isEditing($('tts-custom-box')) && !isEditing($('tts-mode-row')))) {
      renderTtsForm(cfg, s);
    }

    if (force || !isEditing($('device-form'))) {
      var hwSelect = $('sys-hardware');
      var hwList = (s && s.hardware_options) || [];
      var currentHw = cfg.hardware || '';
      hwSelect.innerHTML = '';
      var hwValues = hwList.slice();
      if (currentHw && hwValues.indexOf(currentHw) === -1) hwValues.push(currentHw);
      hwValues.forEach(function (name) {
        var opt = document.createElement('option');
        opt.value = name;
        opt.textContent = name;
        hwSelect.appendChild(opt);
      });
      hwSelect.value = currentHw;
      $('sys-did').value = cfg.mi_did || '';
      $('sys-account').value = cfg.account || '';
      $('sys-password').value = '';
      $('sys-password').placeholder = cfg.password ? ('已保存：' + cfg.password + '，留空保持不变') : '未配置密码';
      $('sys-cookie').value = '';
      $('sys-cookie').placeholder = cfg.cookie ? ('已保存：' + cfg.cookie + '，留空保持不变') : '可选';
    }

    if (force || !isEditing($('web-form'))) {
      var web = cfg.web || {};
      $('web-enabled').checked = web.enabled !== false;
      $('web-host').value = web.host || '127.0.0.1';
      $('web-port').value = web.port || 9528;
    }
  }

  /* ------------------------------------------------------- model presets */

  function vendorKeys() {
    return Object.keys(VENDORS);
  }

  function fillVendorOptions(select) {
    select.innerHTML = '';
    vendorKeys().forEach(function (key) {
      var opt = document.createElement('option');
      opt.value = key;
      opt.textContent = VENDORS[key].label;
      select.appendChild(opt);
    });
  }

  function detectVendor(fullModel, apiBase) {
    var model = (fullModel || '').trim();
    var lower = model.toLowerCase();
    var provider = model.indexOf(':') >= 0 ? model.split(':')[0].toLowerCase() : '';
    var base = (apiBase || '').toLowerCase();
    if (base.indexOf('dashscope') >= 0) return 'qwen';
    if (base.indexOf('volces.com') >= 0) return 'doubao';
    if (base.indexOf('deepseek.com') >= 0) return 'deepseek';
    if (base.indexOf('moonshot') >= 0) return 'moonshot';
    if (base.indexOf('bigmodel.cn') >= 0) return 'zai';
    if (provider === 'doubao') return 'doubao';
    if (provider === 'deepseek') return 'deepseek';
    if (provider === 'moonshot') return 'moonshot';
    if (provider === 'zai') return 'zai';
    if (provider === 'openai') return 'openai';
    if (!provider) {
      if (lower.indexOf('doubao') === 0 || lower.indexOf('seed-') === 0) return 'doubao';
      if (lower.indexOf('deepseek') === 0) return 'deepseek';
      if (lower.indexOf('qwen') === 0) return 'qwen';
      if (lower.indexOf('glm') === 0) return 'zai';
      if (lower.indexOf('moonshot') === 0 || lower.indexOf('kimi') === 0) return 'moonshot';
      if (lower.indexOf('gpt-') === 0 || lower.indexOf('o1') === 0 || lower.indexOf('o3') === 0 || lower.indexOf('o4') === 0) return 'openai';
    }
    return 'custom';
  }

  function applyVendorPreset(prefix, vendorKey, keepModel) {
    var vendor = VENDORS[vendorKey] || VENDORS.custom;
    var list = $(prefix + '-model-list');
    list.innerHTML = '';
    (vendor.models || []).forEach(function (name) {
      var opt = document.createElement('option');
      opt.value = name;
      list.appendChild(opt);
    });
    var modelInput = $(prefix + '-model');
    modelInput.placeholder = vendor.models.length ? vendor.models[0] : 'provider:model';
    if (!keepModel) {
      modelInput.value = '';
      $(prefix + '-api-base').value = vendor.apiBase;
      $(prefix + '-api-format').value = vendor.apiFormat;
      if (prefix === 'pf') {
        $('pf-token-limit').value = vendor.tokenLimit || 0;
        $('pf-quota-hint').textContent = vendor.quotaHint || '';
      }
    }
    $(prefix + '-vendor-hint').textContent = vendor.hint || '';
    if (!keepModel) $(prefix + '-advanced').open = vendorKey === 'custom';
  }

  function fillModelFields(prefix, fullModel, apiBase, apiFormat, proxy, gptOptions) {
    var vendorKey = detectVendor(fullModel, apiBase);
    var vendor = VENDORS[vendorKey];
    $(prefix + '-vendor').value = vendorKey;
    applyVendorPreset(prefix, vendorKey, true);
    var shown = fullModel || '';
    if (vendorKey !== 'custom' && vendor.provider && shown.toLowerCase().indexOf(vendor.provider + ':') === 0) {
      shown = shown.slice(vendor.provider.length + 1);
    }
    $(prefix + '-model').value = shown;
    $(prefix + '-api-base').value = apiBase || '';
    $(prefix + '-api-format').value = apiFormat || '';
    $(prefix + '-proxy').value = proxy || '';
    var opts = gptOptions && typeof gptOptions === 'object' ? gptOptions : {};
    $(prefix + '-gpt-options').value = Object.keys(opts).length ? JSON.stringify(opts, null, 2) : '';
  }

  function onVendorChange(prefix) {
    var vendorKey = $(prefix + '-vendor').value;
    applyVendorPreset(prefix, vendorKey, false);
  }

  function parseJsonObject(text, label) {
    var raw = (text || '').trim();
    if (!raw) return {};
    var parsed;
    try { parsed = JSON.parse(raw); } catch (err) { throw new Error(label + ' 不是合法的 JSON'); }
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      throw new Error(label + ' 必须是 JSON 对象');
    }
    return parsed;
  }

  function collectModelPayload(prefix) {
    var vendorKey = $(prefix + '-vendor').value;
    var vendor = VENDORS[vendorKey] || VENDORS.custom;
    var rawModel = $(prefix + '-model').value.trim();
    if (!rawModel) throw new Error('请填写模型');
    var fullModel;
    if (vendorKey === 'custom') {
      if (rawModel.indexOf(':') === -1) throw new Error('自定义服务商时，模型要写成 provider:model');
      fullModel = rawModel;
    } else {
      var name = rawModel;
      if (rawModel.indexOf(':') !== -1) name = rawModel.split(':').slice(1).join(':') || rawModel;
      fullModel = vendor.provider + ':' + name;
    }
    return {
      model: fullModel,
      api_base: $(prefix + '-api-base').value.trim() || null,
      api_format: $(prefix + '-api-format').value.trim() || null,
      proxy: $(prefix + '-proxy').value.trim() || null,
      gpt_options: parseJsonObject($(prefix + '-gpt-options').value, 'gpt_options'),
      thinking: $(prefix + '-thinking').value || ''
    };
  }

  /* ---------------------------------------------------------- TTS presets */

  function ttsProviderKeys() {
    return Object.keys(TTS_PROVIDERS);
  }

  function setTtsMode(mode) {
    var radios = document.querySelectorAll('input[name="tts-mode"]');
    for (var i = 0; i < radios.length; i++) {
      radios[i].checked = radios[i].value === mode;
      var card = radios[i].closest('.choice-card');
      if (card) card.classList.toggle('selected', radios[i].checked);
    }
    $('tts-custom-box').classList.toggle('hidden', mode !== 'custom');
  }

  function renderTtsSimpleFields(providerKey, values) {
    var box = $('tts-simple-fields');
    box.innerHTML = '';
    var def = TTS_PROVIDERS[providerKey] || TTS_PROVIDERS.custom;
    (def.fields || []).forEach(function (field) {
      var label = document.createElement('label');
      label.className = 'field';
      var span = document.createElement('span');
      span.textContent = field.label;
      label.appendChild(span);
      var input = document.createElement('input');
      input.type = field.secret ? 'password' : 'text';
      input.setAttribute('data-tts-key', field.key);
      input.autocomplete = 'new-password';
      var current = values && values[field.key] !== undefined && values[field.key] !== null ? String(values[field.key]) : '';
      if (field.secret) {
        input.value = '';
        input.placeholder = current ? ('已保存：' + current + '，留空保持不变') : (field.placeholder || '');
      } else {
        input.placeholder = field.placeholder || '';
        input.value = current;
      }
      label.appendChild(input);
      box.appendChild(label);
    });
  }

  function renderTtsForm(cfg, status) {
    var engine = cfg.tts || 'mi';
    var engines = (status && status.supported_tts) || [];
    var engineSelect = $('tts-engine');
    engineSelect.innerHTML = '';
    engines.forEach(function (name) {
      if (name === 'mi') return;
      var opt = document.createElement('option');
      opt.value = name;
      opt.textContent = name;
      engineSelect.appendChild(opt);
    });
    if (engine !== 'mi' && engines.indexOf(engine) === -1) {
      var extra = document.createElement('option');
      extra.value = engine;
      extra.textContent = engine;
      engineSelect.appendChild(extra);
    }
    if (engine !== 'mi') engineSelect.value = engine;

    var providerSelect = $('tts-provider');
    providerSelect.innerHTML = '';
    ttsProviderKeys().forEach(function (key) {
      var opt = document.createElement('option');
      opt.value = key;
      opt.textContent = TTS_PROVIDERS[key].label;
      providerSelect.appendChild(opt);
    });
    var providerKey = 'edge';
    if (engine !== 'mi') providerKey = TTS_PROVIDERS[engine] && engine !== 'custom' ? engine : 'custom';
    providerSelect.value = providerKey;
    var options = cfg.tts_options && typeof cfg.tts_options === 'object' ? cfg.tts_options : {};
    renderTtsSimpleFields(providerKey, options);
    $('tts-options').value = JSON.stringify(options, null, 2) === '{}' ? '' : JSON.stringify(options, null, 2);
    $('tts-provider-hint').textContent = TTS_PROVIDERS[providerKey].hint || '';
    setTtsMode(engine === 'mi' ? 'mi' : 'custom');
    $('tts-advanced').open = providerKey === 'custom';
  }

  function onTtsModeChange() {
    var checked = document.querySelector('input[name="tts-mode"]:checked');
    setTtsMode(checked ? checked.value : 'mi');
  }

  function onTtsProviderChange() {
    var providerKey = $('tts-provider').value;
    var def = TTS_PROVIDERS[providerKey] || TTS_PROVIDERS.custom;
    // Switching provider: drop the previous provider's options so stale
    // keys (voice/api_key/model/style) are not sent to the new backend.
    $('tts-options').value = '';
    renderTtsSimpleFields(providerKey, {});
    $('tts-provider-hint').textContent = def.hint || '';
    if (def.engine) {
      var engineSelect = $('tts-engine');
      var exists = false;
      for (var i = 0; i < engineSelect.options.length; i++) {
        if (engineSelect.options[i].value === def.engine) { exists = true; break; }
      }
      if (!exists) {
        var opt = document.createElement('option');
        opt.value = def.engine;
        opt.textContent = def.engine;
        engineSelect.appendChild(opt);
      }
      engineSelect.value = def.engine;
    }
    $('tts-advanced').open = providerKey === 'custom';
  }

  function onTtsEngineChange() {
    var engine = $('tts-engine').value;
    var providerKey = TTS_PROVIDERS[engine] && engine !== 'custom' ? engine : 'custom';
    $('tts-provider').value = providerKey;
    // Changing engine invalidates options belonging to the old engine.
    if (providerKey !== 'custom') $('tts-options').value = '';
    var current = {};
    if (providerKey === 'custom') {
      try { current = parseJsonObject($('tts-options').value, 'tts_options'); } catch (err) { current = {}; }
    }
    renderTtsSimpleFields(providerKey, current);
    $('tts-provider-hint').textContent = TTS_PROVIDERS[providerKey].hint || '';
  }

  /* ------------------------------------------------------------- providers */

  function renderCurrentModel() {
    var box = $('current-model-summary');
    if (!box) return;
    var data = state.providers || { active_provider: '', providers: [] };
    var list = data.providers || [];
    var active = list.filter(function (p) { return p.id === data.active_provider; })[0] || null;
    var cfg = state.config || {};
    if (!active && !cfg.model) {
      box.innerHTML = '<div class="muted">还没有配置模型，点下面「新建配置」添加一个即可。</div>';
      return;
    }
    var name = active ? active.name : '当前配置（未保存为档案）';
    var model = active ? (active.model || '') : (cfg.model || '');
    var apiBase = active ? (active.api_base || '') : (cfg.api_base || '');
    var vendorKey = detectVendor(model, apiBase);
    var thinking = active ? (active.thinking || '') : (cfg.thinking || '');
    var apiKey = active ? (active.api_key || '') : (cfg.api_key || '');
    var usage = active ? (active.usage_total || 0) : 0;
    var limit = active ? (active.token_limit || 0) : 0;
    var thinkingLabel = THINKING_LABELS[thinking] || THINKING_LABELS[''];
    box.innerHTML =
      '<div><strong>配置名称：</strong>' + esc(name) + ' <span class="badge active-badge">正在使用</span></div>' +
      '<div><strong>服务商：</strong>' + esc((VENDORS[vendorKey] || VENDORS.custom).label) + '</div>' +
      '<div><strong>模型：</strong>' + esc(model || '未设置') + '</div>' +
      '<div><strong>思考模式：</strong>' + esc(thinkingLabel) + '</div>' +
      '<div><strong>API Key：</strong>' + esc(apiKey || '未设置') + '</div>' +
      (active ? '<div><strong>Token 用量：</strong>' + fmtTokens(usage) + (limit > 0 ? (' / ' + fmtTokens(limit) + '（用完自动切下一个）') : ' / 不限') + '</div>' : '');
  }

  function renderProviders() {
    var box = $('providers-list');
    var data = state.providers || { active_provider: '', providers: [] };
    var list = data.providers || [];
    renderCurrentModel();
    box.innerHTML = '';
    if (!list.length) {
      var empty = document.createElement('div');
      empty.className = 'qa-empty muted';
      empty.textContent = '还没有模型配置档案，点击「新建配置」添加一个。';
      box.appendChild(empty);
      return;
    }
    list.forEach(function (p, index) {
      var active = data.active_provider === p.id;
      var item = document.createElement('div');
      item.className = 'provider-item' + (active ? ' active' : '');
      var gptOptions = {};
      try { gptOptions = p.gpt_options || {}; } catch (err) { gptOptions = {}; }
      var vendorKey = detectVendor(p.model, p.api_base);
      var thinkingLabel = THINKING_LABELS[p.thinking || ''] || THINKING_LABELS[''];
      item.innerHTML =
        '<div class="provider-head">' +
          '<span class="provider-name">' + (index === 0 ? '📌 ' : '') + esc(p.name) + '</span>' +
          (active ? '<span class="badge active-badge">当前使用</span>' : '') +
          (p.exhausted ? '<span class="badge paused">额度已用完</span>' : '') +
          '<span class="muted small">' + esc(VENDORS[vendorKey].label) + ' · ' + esc(p.model) + '</span>' +
        '</div>' +
        '<div class="provider-meta">' +
          '<div><strong>思考模式：</strong>' + esc(thinkingLabel) + '</div>' +
          '<div><strong>Token 用量：</strong>' + fmtTokens(p.usage_total || 0) + ((p.token_limit || 0) > 0 ? (' / ' + fmtTokens(p.token_limit) + '（用完自动切下一个）') : ' / 不限') + '</div>' +
          '<div><strong>API Key：</strong>' + esc(p.api_key || '未设置') + '</div>' +
          '<details class="advanced-box"><summary>高级信息</summary>' +
            '<div><strong>API Base：</strong>' + esc(p.api_base || '默认') + '</div>' +
            '<div><strong>API Format：</strong>' + esc(p.api_format || '默认') + '</div>' +
            '<div><strong>代理：</strong>' + esc(p.proxy || '无') + '</div>' +
            '<div><strong>扩展参数：</strong>' + esc(JSON.stringify(gptOptions)) + '</div>' +
          '</details>' +
        '</div>' +
        '<div class="btn-row tight">' +
          ((!active) ? '<button class="btn primary small-btn" data-action="pin" data-id="' + esc(p.id) + '" type="button">置顶并切换</button>' : '') +
          '<button class="btn small-btn" data-action="test" data-id="' + esc(p.id) + '" type="button">测试连接</button>' +
          '<button class="btn small-btn" data-action="edit" data-id="' + esc(p.id) + '" type="button">编辑</button>' +
          '<button class="btn danger-ghost small-btn" data-action="delete" data-id="' + esc(p.id) + '" type="button">删除</button>' +
        '</div>';
      box.appendChild(item);
    });
  }

  function findProfile(id) {
    var list = (state.providers && state.providers.providers) || [];
    return list.filter(function (p) { return p.id === id; })[0] || null;
  }

  function findSharedKeyProfile(provider, apiBase) {
    var list = (state.providers && state.providers.providers) || [];
    var prefix = (provider || '').trim().toLowerCase();
    var base = (apiBase || '').trim().replace(/\/+$/, '').toLowerCase();
    var matches = list.filter(function (p) {
      if (!p.api_key || p.api_key === '未设置') return false;
      if (p.id === state.editingProfileId) return false;
      var pPrefix = (p.model || '').split(':')[0].trim().toLowerCase();
      if (!prefix || pPrefix !== prefix) return false;
      var pBase = (p.api_base || '').trim().replace(/\/+$/, '').toLowerCase();
      return pBase === base;
    });
    if (!matches.length) return null;
    var activeId = (state.providers && state.providers.active_provider) || '';
    for (var i = 0; i < matches.length; i++) {
      if (matches[i].id === activeId) return matches[i];
    }
    return matches[0];
}

function updateProfileKeyPlaceholder() {
    var input = $('pf-api-key');
    if (!input) return;
    if (state.editingProfileId) {
      var own = findProfile(state.editingProfileId);
      if (own && own.api_key && own.api_key !== '未设置') {
        input.placeholder = '已保存：' + own.api_key + '，留空保持原密钥';
        return;
      }
    }
    var vendorKey = $('pf-vendor').value;
    var vendor = VENDORS[vendorKey] || VENDORS.custom;
    var prefix = vendor.provider || '';
    var raw = ($('pf-model').value || '').trim();
    if (!prefix && raw.indexOf(':') >= 0) prefix = raw.split(':')[0];
    var shared = findSharedKeyProfile(prefix, $('pf-api-base').value);
    if (shared) {
      input.placeholder = '留空自动复用「' + shared.name + '」的 API Key（' + shared.api_key + '）';
    } else {
      input.placeholder = '请输入 API Key（留空自动复用同平台已有密钥）';
    }
}

function resetProfileForm() {
    state.editingProfileId = null;
    $('pf-name').value = '';
    $('pf-api-key').value = '';
    $('pf-api-key').placeholder = '请输入 API Key';
    $('pf-thinking').value = '';
    $('pf-token-limit').value = 0;
    fillModelFields('pf', '', '', '', '', {});
    $('pf-quota-hint').textContent = VENDORS.custom.quotaHint || '';
    $('pf-advanced').open = false;
    $('btn-save-profile').textContent = '保存配置';
    $('profile-test-result').classList.add('hidden');
    $('profile-form').classList.add('hidden');
  }

  function openProfileForm(profile) {
    $('profile-test-result').classList.add('hidden');
    $('profile-form').classList.remove('hidden');
    if (profile) {
      state.editingProfileId = profile.id;
      $('pf-name').value = profile.name || '';
      $('pf-api-key').value = '';
      $('pf-api-key').placeholder = profile.api_key ? ('已保存：' + profile.api_key + '，留空保持原密钥') : '未设置 API Key，可留空';
      fillModelFields('pf', profile.model || '', profile.api_base || '', profile.api_format || '', profile.proxy || '', profile.gpt_options || {});
      $('pf-thinking').value = THINKING_LABELS[profile.thinking || ''] !== undefined ? (profile.thinking || '') : '';
      $('pf-token-limit').value = profile.token_limit || 0;
      var pv = VENDORS[detectVendor(profile.model, profile.api_base)] || VENDORS.custom;
      $('pf-quota-hint').textContent = pv.quotaHint || '';
      if (detectVendor(profile.model, profile.api_base) === 'custom') $('pf-advanced').open = true;
      $('btn-save-profile').textContent = '保存修改';
    } else {
      resetProfileForm();
      $('profile-form').classList.remove('hidden');
    }
    updateProfileKeyPlaceholder();
    $('profile-form').scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    var nameInput = $('pf-name');
    if (nameInput) { try { nameInput.focus({ preventScroll: true }); } catch (err) { nameInput.focus(); } }
  }

  function buildProfilePayload(forTest) {
    var name = $('pf-name').value.trim();
    var model = $('pf-model').value.trim();
    if (!forTest) {
      if (!name) throw new Error('请填写配置名称');
    }
    if (!forTest || model) {
      if (!model) throw new Error('请填写模型');
    }
    var payload = collectModelPayload('pf');
    payload.name = name || '未命名配置';
    if (!forTest) {
      var limitText = ($('pf-token-limit').value || '').trim();
      var limit = limitText === '' ? 0 : parseInt(limitText, 10);
      if (isNaN(limit) || limit < 0) throw new Error('Token 总量限额必须是非负整数');
      payload.token_limit = limit;
    }
    var apiKey = $('pf-api-key').value.trim();
    if (apiKey) {
      payload.api_key = apiKey;
    } else if (!state.editingProfileId && !forTest) {
      payload.api_key = '';
    }
    if (state.editingProfileId && !forTest) payload.id = state.editingProfileId;
    return payload;
  }

  async function onSaveProfile(event) {
    event.preventDefault();
    var button = $('btn-save-profile');
    setBusy(button, true);
    try {
      var payload = buildProfilePayload(false);
      if (!payload.name || payload.name === '未命名配置') throw new Error('请填写配置名称');
      if (state.editingProfileId) {
        await api('/api/providers/' + encodeURIComponent(state.editingProfileId), { method: 'PUT', body: payload });
        toast('模型配置已更新');
      } else {
        await api('/api/providers', { method: 'POST', body: payload });
        toast('模型配置已创建');
      }
      resetProfileForm();
      await refreshConfigAndStatus();
    } catch (err) {
      if (!err.handled) toast(err.message, 'err');
    } finally {
      setBusy(button, false);
    }
  }

  async function onTestProfile() {
    var button = $('btn-test-profile');
    var resultEl = $('profile-test-result');
    resultEl.classList.add('hidden');
    setBusy(button, true);
    try {
      var payload = buildProfilePayload(true);
      if (!payload.model) throw new Error('请填写模型（provider:model）');
      var result = await api('/api/providers/test', { method: 'POST', body: payload });
      resultEl.className = 'answer-box ok';
      resultEl.textContent = '连接成功，耗时 ' + result.latency_ms + ' ms，回复：' + (result.reply || '(空)');
    } catch (err) {
      if (!err.handled) {
        resultEl.className = 'answer-box err';
        resultEl.textContent = '测试失败：' + err.message;
      }
    } finally {
      setBusy(button, false);
    }
  }

  async function onProviderAction(event) {
    var button = event.target.closest('button[data-action]');
    if (!button) return;
    var action = button.getAttribute('data-action');
    var id = button.getAttribute('data-id');
    var profile = findProfile(id);
    if (!profile) return;

    if (action === 'edit') {
      openProfileForm(profile);
      return;
    }
    if (action === 'pin' || action === 'activate') {
      setBusy(button, true);
      try {
        var url = action === 'pin'
          ? '/api/providers/' + encodeURIComponent(id) + '/pin'
          : '/api/providers/' + encodeURIComponent(id) + '/activate';
        await api(url, { method: 'POST', body: {} });
        toast(action === 'pin' ? ('已置顶并切换到「' + profile.name + '」') : ('已切换到「' + profile.name + '」'));
        await refreshConfigAndStatus();
      } catch (err) {
        if (!err.handled) toast(err.message, 'err');
      } finally {
        setBusy(button, false);
      }
      return;
    }
    if (action === 'delete') {
      if (!window.confirm('确定删除模型配置「' + profile.name + '」吗？')) return;
      setBusy(button, true);
      try {
        await api('/api/providers/' + encodeURIComponent(id), { method: 'DELETE' });
        toast('已删除');
        if (state.editingProfileId === id) resetProfileForm();
        await refreshConfigAndStatus();
      } catch (err) {
        if (!err.handled) toast(err.message, 'err');
      } finally {
        setBusy(button, false);
      }
      return;
    }
    if (action === 'test') {
      var original = button.textContent;
      button.textContent = '测试中…';
      setBusy(button, true);
      try {
        var result = await api('/api/providers/test', { method: 'POST', body: { id: id } });
        toast('连接成功，耗时 ' + result.latency_ms + ' ms', 'ok');
      } catch (err) {
        if (!err.handled) toast('测试失败：' + err.message, 'err');
      } finally {
        button.textContent = original;
        setBusy(button, false);
      }
    }
  }

  /* ---------------------------------------------------------- form handlers */

  
  function parseLines(text) {
    return text.split(/\r?\n/).map(function (s) { return s.trim(); }).filter(function (s) { return s.length > 0; });
  }

  async function onSaveWake(event) {
    event.preventDefault();
    var button = $('btn-save-wake');
    var keyword = parseLines($('wk-keyword').value);
    if (!keyword.length) { toast('至少需要配置一个唤醒词', 'err'); return; }
    var payload = {
      keyword: keyword,
      change_prompt_keyword: parseLines($('wk-change').value),
      start_conversation: $('wk-start').value.trim(),
      end_conversation: $('wk-end').value.trim(),
      prompt: $('wk-prompt').value,
      mute_xiaoai: $('wk-mute').checked,
      stream: $('wk-stream').checked,
      verbose: parseInt($('wk-verbose').value, 10) || 0
    };
    if (!payload.change_prompt_keyword.length) payload.change_prompt_keyword = [];
    if (!payload.start_conversation || !payload.end_conversation) {
      toast('开始/结束对话口令不能为空', 'err');
      return;
    }
    setBusy(button, true);
    try {
      await api('/api/config', { method: 'PATCH', body: payload });
      toast('唤醒配置已保存并热生效');
      await refreshConfigAndStatus();
    } catch (err) {
      if (!err.handled) toast(err.message, 'err');
    } finally {
      setBusy(button, false);
    }
  }

  async function onSaveTts() {
    var button = $('btn-save-tts');
    var checked = document.querySelector('input[name="tts-mode"]:checked');
    if (!checked) { toast('请选择语音播报方式', 'err'); return; }
    var payload;
    if (checked.value === 'mi') {
      payload = { tts: 'mi' };
    } else {
      var providerKey = $('tts-provider').value;
      var def = TTS_PROVIDERS[providerKey] || TTS_PROVIDERS.custom;
      var engine = providerKey === 'custom' ? $('tts-engine').value : def.engine;
      if (!engine) { toast('请选择 TTS 服务商', 'err'); return; }
      if (engine === 'mi') {
        payload = { tts: 'mi' };
      } else {
        var options;
        try {
          options = parseJsonObject($('tts-options').value, 'tts_options');
        } catch (err) {
          toast(err.message, 'err');
          return;
        }
        options = Object.assign({}, options);
        if (providerKey !== 'custom' && def.fields && def.fields.length) {
          // Remove fields that belong only to other providers (e.g. a stale
          // MiMo voice/api_key left over after switching to Edge/OpenAI).
          var own = {};
          def.fields.forEach(function (f) { own[f.key] = true; });
          Object.keys(TTS_PROVIDERS).forEach(function (k) {
            if (k === providerKey) return;
            ((TTS_PROVIDERS[k].fields) || []).forEach(function (f) {
              if (!own[f.key]) delete options[f.key];
            });
          });
        }
        var inputs = $('tts-simple-fields').querySelectorAll('input[data-tts-key]');
        for (var i = 0; i < inputs.length; i++) {
          var key = inputs[i].getAttribute('data-tts-key');
          var value = inputs[i].value.trim();
          if (value) options[key] = value;
        }
        payload = { tts: engine, tts_options: options };
      }
    }
    setBusy(button, true);
    try {
      var result = await api('/api/config', { method: 'PATCH', body: payload });
      toast('TTS 设置已保存并立即生效');
      if (result && result.warnings && result.warnings.length) {
        toast(result.warnings.join('；'), 'err');
      }
      await refreshConfigAndStatus();
    } catch (err) {
      if (!err.handled) toast(err.message, 'err');
    } finally {
      setBusy(button, false);
    }
  }

  async function onSay() {
    var button = $('btn-say');
    var text = $('say-text').value.trim();
    if (!text) { toast('请输入要播报的文本', 'err'); return; }
    setBusy(button, true);
    try {
      await api('/api/tts/say', { method: 'POST', body: { text: text } });
      toast('已发送到小爱播报');
    } catch (err) {
      if (!err.handled) toast(err.message, 'err');
    } finally {
      setBusy(button, false);
    }
  }

  async function onSaveDevice(event) {
    event.preventDefault();
    var button = $('btn-save-device');
    if (!window.confirm('保存后会使用新配置重新连接小米账号，确定继续吗？')) return;
    var payload = {
      hardware: $('sys-hardware').value,
      mi_did: $('sys-did').value.trim(),
      account: $('sys-account').value.trim()
    };
    var password = $('sys-password').value;
    var cookie = $('sys-cookie').value.trim();
    if (password) payload.password = password;
    if (cookie) payload.cookie = cookie;
    if (!payload.hardware) { toast('请选择设备型号', 'err'); return; }
    setBusy(button, true);
    try {
      await api('/api/config', { method: 'PATCH', body: payload });
      $('sys-password').value = '';
      $('sys-cookie').value = '';
      toast('设备配置已保存并重连');
      await refreshAll();
    } catch (err) {
      if (!err.handled) toast(err.message, 'err');
    } finally {
      setBusy(button, false);
    }
  }

  async function onSaveWeb(event) {
    event.preventDefault();
    var button = $('btn-save-web');
    var port = parseInt($('web-port').value, 10);
    if (!port || port < 1 || port > 65535) { toast('端口必须在 1-65535 之间', 'err'); return; }
    var payload = {
      web: {
        enabled: $('web-enabled').checked,
        host: $('web-host').value.trim(),
        port: port
      }
    };
    setBusy(button, true);
    try {
      var result = await api('/api/config', { method: 'PATCH', body: payload });
      if (result.restart_required && result.restart_required.length) {
        toast('已保存，Web 监听设置需重启进程后生效');
      } else {
        toast('Web 设置已保存');
      }
      await refreshConfigAndStatus();
    } catch (err) {
      if (!err.handled) toast(err.message, 'err');
    } finally {
      setBusy(button, false);
    }
  }

  async function onChangePassword(event) {
    event.preventDefault();
    var button = $('btn-change-pw');
    var oldPassword = $('pw-old').value;
    var newPassword = $('pw-new').value;
    var confirm = $('pw-confirm').value;
    if (newPassword.length < 8) { toast('新密码至少需要 8 位', 'err'); return; }
    if (newPassword !== confirm) { toast('两次输入的新密码不一致', 'err'); return; }
    setBusy(button, true);
    try {
      await api('/api/auth/password', {
        method: 'POST',
        body: { old_password: oldPassword, new_password: newPassword }
      });
      $('pw-old').value = '';
      $('pw-new').value = '';
      $('pw-confirm').value = '';
      toast('密码已修改，其他会话已失效');
      await refreshStatus();
    } catch (err) {
      if (!err.handled) toast(err.message, 'err');
    } finally {
      setBusy(button, false);
    }
  }

  /* -------------------------------------------------------------- actions */

  async function onTogglePause() {
    var button = $('btn-toggle-pause');
    var paused = state.status && state.status.paused;
    var path = paused ? '/api/runtime/resume' : '/api/runtime/pause';
    setBusy(button, true);
    try {
      var status = await api(path, { method: 'POST', body: {} });
      state.status = status;
      renderStatus();
      toast(paused ? '已恢复接管' : '已暂停接管');
    } catch (err) {
      if (!err.handled) toast(err.message, 'err');
    } finally {
      setBusy(button, false);
    }
  }

  async function pauseAction(resume) {
    try {
      var status = await api(resume ? '/api/runtime/resume' : '/api/runtime/pause', { method: 'POST', body: {} });
      state.status = status;
      renderStatus();
      toast(resume ? '已恢复接管' : '已暂停接管');
    } catch (err) {
      if (!err.handled) toast(err.message, 'err');
    }
  }

  async function onReload() {
    var button = $('btn-reload');
    setBusy(button, true);
    try {
      var result = await api('/api/runtime/reload', { method: 'POST', body: {} });
      toast('已从配置文件重载' + (result.applied && result.applied.length ? ('：' + result.applied.join('、')) : ''));
      await refreshAll();
    } catch (err) {
      if (!err.handled) toast(err.message, 'err');
    } finally {
      setBusy(button, false);
    }
  }

  async function onAsk() {
    var button = $('btn-ask');
    var box = $('ask-result');
    var query = $('ask-text').value.trim();
    if (!query) { toast('请输入要试问的内容', 'err'); return; }
    setBusy(button, true);
    box.classList.remove('hidden');
    box.className = 'answer-box';
    box.textContent = '请求中，请稍候…';
    try {
      var result = await api('/api/ask', {
        method: 'POST',
        body: { query: query, speak: $('ask-speak').checked }
      });
      box.className = 'answer-box ok';
      box.textContent = (result.answer || '(空回复)') + '\n\n耗时 ' + result.elapsed + 's' + (result.spoke ? ' · 已尝试播报' : '');
      await refreshSession();
      await refreshStatus();
    } catch (err) {
      if (!err.handled) {
        box.className = 'answer-box err';
        box.textContent = err.message;
      }
    } finally {
      setBusy(button, false);
    }
  }

  function applyDevice(device) {
    var hwSelect = $('sys-hardware');
    if (device.hardware) {
      var exists = Array.prototype.some.call(hwSelect.options, function (opt) {
        return opt.value === device.hardware;
      });
      if (!exists) {
        var opt = document.createElement('option');
        opt.value = device.hardware;
        opt.textContent = device.hardware;
        hwSelect.appendChild(opt);
      }
      hwSelect.value = device.hardware;
    }
    if (device.mi_did) $('sys-did').value = device.mi_did;
    showTab('system');
    toast('已填入 ' + (device.name || '设备') + '，确认后点“保存并重连”', 'ok');
  }

  async function onDevices() {
    var button = $('btn-devices');
    var box = $('devices-list');
    setBusy(button, true);
    box.textContent = '正在获取设备列表…';
    try {
      var devices = await api('/api/devices');
      box.innerHTML = '';
      if (!devices.length) {
        box.textContent = '没有获取到设备';
      } else {
        devices.forEach(function (d) {
          var row = document.createElement('div');
          row.className = 'qa-item clickable';
          row.setAttribute('title', '点击把型号和 DID 填入“系统与安全”');
          row.innerHTML =
            '<div class="qa-q">' + esc(d.name || '(未命名设备)') +
            ' <span class="muted small">点击填入</span></div>' +
            '<div class="muted small">型号 ' + esc(d.model || '-') + ' · hardware ' + esc(d.hardware || '-') +
            ' · DID ' + esc(d.mi_did || '-') + ' · deviceID ' + esc(d.device_id || '-') + '</div>';
          row.addEventListener('click', function () {
            applyDevice(d);
          });
          box.appendChild(row);
        });
      }
    } catch (err) {
      if (!err.handled) {
        box.textContent = '获取失败：' + err.message;
      }
    } finally {
      setBusy(button, false);
    }
  }

  async function onClearSession() {
    if (!window.confirm('确定清空当前模型对话上下文与最近问答显示吗？')) return;
    var button = $('btn-clear-session');
    setBusy(button, true);
    try {
      await api('/api/session', { method: 'DELETE' });
      state.session = { recent: [], history: [] };
      renderSession();
      toast('会话上下文已清空');
    } catch (err) {
      if (!err.handled) toast(err.message, 'err');
    } finally {
      setBusy(button, false);
    }
  }

  async function onExport() {
    var button = $('btn-export');
    setBusy(button, true);
    try {
      var data = await api('/api/backup/export');
      var text = JSON.stringify(data, null, 2);
      $('import-json').value = text;
      try {
        var blob = new Blob([text], { type: 'application/json' });
        var url = URL.createObjectURL(blob);
        var a = document.createElement('a');
        a.href = url;
        a.download = 'xiaogpt-config-sanitized.json';
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
        setTimeout(function () { URL.revokeObjectURL(url); }, 2000);
      } catch (err) { /* download may be blocked; text is still in the box */ }
      toast('已导出脱敏配置（不含密钥），并填入下方文本框');
    } catch (err) {
      if (!err.handled) toast(err.message, 'err');
    } finally {
      setBusy(button, false);
    }
  }

  async function onImport() {
    var button = $('btn-import');
    var raw = $('import-json').value.trim();
    if (!raw) { toast('请先粘贴配置 JSON', 'err'); return; }
    var payload;
    try {
      payload = JSON.parse(raw);
    } catch (err) {
      toast('导入内容不是合法的 JSON', 'err');
      return;
    }
    if (!payload || typeof payload !== 'object' || Array.isArray(payload)) {
      toast('导入内容必须是 JSON 对象', 'err');
      return;
    }
    setBusy(button, true);
    try {
      await api('/api/backup/import', { method: 'POST', body: payload });
      toast('配置已导入并应用');
      await refreshAll();
    } catch (err) {
      if (!err.handled) toast(err.message, 'err');
    } finally {
      setBusy(button, false);
    }
  }

  async function onRestore() {
    if (!window.confirm('确定恢复上次保存前的配置备份吗？恢复后会尝试重建模型与 TTS。')) return;
    var button = $('btn-restore');
    setBusy(button, true);
    try {
      await api('/api/backup/restore', { method: 'POST', body: {} });
      toast('已恢复备份并重新加载配置');
      await refreshAll();
    } catch (err) {
      if (!err.handled) toast(err.message, 'err');
    } finally {
      setBusy(button, false);
    }
  }

  /* ---------------------------------------------------------- 小米扫码登录 */

  function stopQrPolling() {
    if (state.qrTimer) {
      clearInterval(state.qrTimer);
      state.qrTimer = null;
    }
  }

  function startQrPolling() {
    stopQrPolling();
    state.qrTimer = setInterval(refreshQrState, 1500);
  }

  async function refreshQrState() {
    try {
      var qr = await api('/api/account/qr');
      handleQrState(qr);
    } catch (err) { /* transient polling errors are ignored */ }
  }

  function handleQrState(qr) {
    var prev = state.qr || {};
    state.qr = qr || { status: 'idle' };
    var active = ['starting', 'pending', 'confirming'].indexOf(state.qr.status) !== -1;
    if (active) {
      if (!state.qrTimer) startQrPolling();
    } else {
      stopQrPolling();
    }
    if (prev.status !== state.qr.status) {
      if (state.qr.status === 'success') {
        toast(state.qr.message || '扫码登录成功', 'ok');
        refreshAll(true);
      } else if (state.qr.status === 'failed' || state.qr.status === 'expired') {
        toast(state.qr.message || '扫码登录失败', 'err');
      }
    }
    renderMiLogin();
  }

  function renderMiLogin() {
    var s = state.status;
    if (!s) return;
    var auth = s.auth || {};
    var token = s.token || {};
    var loggedIn = !!s.logged_in;
    var configured = !!token.configured;
    var qr = state.qr || { status: 'idle' };
    var qrActive = ['starting', 'pending', 'confirming'].indexOf(qr.status) !== -1;

    var badge = $('mi-login-badge');
    if (loggedIn) {
      badge.textContent = '已登录';
      badge.className = 'badge';
    } else if (auth.reauth_required || token.reauth_required) {
      badge.textContent = '登录已失效';
      badge.className = 'badge paused';
    } else {
      badge.textContent = '未登录';
      badge.className = 'badge muted-badge';
    }

    if (loggedIn) {
      $('mi-login-state').textContent = '已登录' + (auth.can_auto_renew ? ' · 可自动续期' : '') + (token.encrypted ? ' · 凭证已加密' : '');
    } else if (configured) {
      $('mi-login-state').textContent = '有旧凭证但当前未登录，请重新扫码';
    } else {
      $('mi-login-state').textContent = '未登录，请点击“扫码登录”';
    }

    $('device-summary').classList.toggle('hidden', !loggedIn);
    $('device-form-wrap').classList.toggle('hidden', loggedIn);
    if (loggedIn) {
      $('dev-sum-model').textContent = s.hardware || '未识别（可等待几秒后刷新）';
      $('dev-sum-did').textContent = s.mi_did || '-';
      $('dev-sum-account').textContent = auth.account || '-';
    }

    var info = '每 ' + (auth.refresh_interval_hours || 6) + ' 小时自动续期';
    if (qrActive) info = '扫码流程进行中…';
    if (auth.last_refresh_error) info = '上次续期失败：' + auth.last_refresh_error;
    $('mi-refresh-info').textContent = info;
    $('mi-refresh-at').textContent = auth.last_refresh_at
      ? fmtTime(auth.last_refresh_at)
      : (token.updated_at ? fmtTime(token.updated_at) : '-');

    $('btn-mi-qr').textContent = loggedIn || configured ? '重新扫码' : '扫码登录';
    $('btn-mi-refresh').classList.toggle('hidden', !configured || qrActive);
    $('btn-mi-logout').classList.toggle('hidden', !(loggedIn || configured));
    $('btn-mi-cancel').classList.toggle('hidden', !qrActive);

    var box = $('mi-qr-box');
    if (qrActive || qr.status === 'failed' || qr.status === 'expired') {
      box.classList.remove('hidden');
      var img = $('mi-qr-img');
      if (qr.qr) {
        img.src = qr.qr;
        img.classList.remove('hidden');
      } else {
        img.removeAttribute('src');
        img.classList.add('hidden');
      }
      var statusText = qr.message || '';
      if (qr.status === 'pending' && qr.expires_in) statusText += '（剩余 ' + qr.expires_in + ' 秒）';
      $('mi-qr-status').textContent = statusText;
      $('mi-qr-status').className = 'small' + ((qr.status === 'failed' || qr.status === 'expired') ? ' text-danger' : '');
      $('mi-qr-tips').textContent = qr.tips || '';
    } else {
      box.classList.add('hidden');
    }
  }

  async function onMiQrClick() {
    var button = $('btn-mi-qr');
    setBusy(button, true);
    try {
      var qr = await api('/api/account/qr', { method: 'POST', body: {} });
      handleQrState(qr);
      if (qr && ['pending', 'starting', 'confirming'].indexOf(qr.status) !== -1) startQrPolling();
    } catch (err) {
      if (!err.handled) toast(err.message, 'err');
    } finally {
      setBusy(button, false);
    }
  }

  async function onMiQrCancel() {
    var button = $('btn-mi-cancel');
    setBusy(button, true);
    try {
      var qr = await api('/api/account/qr', { method: 'DELETE' });
      handleQrState(qr);
      toast('已取消扫码');
    } catch (err) {
      if (!err.handled) toast(err.message, 'err');
    } finally {
      setBusy(button, false);
    }
  }

  async function onMiRefresh() {
    var button = $('btn-mi-refresh');
    setBusy(button, true);
    try {
      await api('/api/account/refresh', { method: 'POST', body: {} });
      toast('小米登录已续期', 'ok');
      await refreshStatus();
    } catch (err) {
      if (!err.handled) toast(err.message, 'err');
      await refreshStatus();
    } finally {
      setBusy(button, false);
    }
  }

  async function onMiLogout() {
    if (!window.confirm('确定退出小米账号登录吗？本地保存的 token 和账号密码都会被清除。')) return;
    var button = $('btn-mi-logout');
    setBusy(button, true);
    try {
      var result = await api('/api/account/logout', { method: 'POST', body: {} });
      if (result && result.status) state.status = result.status;
      if (result && result.config) state.config = result.config;
      state.qr = null;
      stopQrPolling();
      renderStatus();
      fillConfigForms(true);
      toast('已退出小米账号登录');
    } catch (err) {
      if (!err.handled) toast(err.message, 'err');
    } finally {
      setBusy(button, false);
    }
  }

  /* ----------------------------------------------------------- SSE & logs */

  function appendLog(entry) {
    var box = $('log-box');
    var line = document.createElement('div');
    var level = String(entry.level || 'INFO').toUpperCase();
    line.className = 'log-line' + (level === 'ERROR' || level === 'CRITICAL' ? ' error' : (level === 'WARNING' ? ' warn' : ''));
    var lvl = document.createElement('span');
    lvl.className = 'log-lvl';
    lvl.textContent = level.padEnd(5, ' ');
    var text = document.createElement('span');
    text.textContent = fmtTime(entry.time) + ' ' + (entry.logger || '') + ': ' + (entry.message || '');
    line.appendChild(lvl);
    line.appendChild(text);
    box.appendChild(line);
    while (box.childNodes.length > 500) {
      box.removeChild(box.firstChild);
    }
    box.scrollTop = box.scrollHeight;
  }

  function setSseBadge(connected) {
    var el = $('sse-state');
    if (connected) {
      el.textContent = '实时连接中';
      el.className = 'badge';
    } else {
      el.textContent = '重新连接中…';
      el.className = 'badge muted-badge';
    }
  }

  function connectEvents() {
    if (state.eventSource) {
      state.eventSource.close();
      state.eventSource = null;
    }
    if (typeof EventSource === 'undefined') {
      setSseBadge(false);
      return;
    }
    var es = new EventSource('/api/events');
    state.eventSource = es;
    es.onopen = function () { setSseBadge(true); };
    es.onerror = function () { setSseBadge(false); };
    es.onmessage = function (event) {
      var payload;
      try { payload = JSON.parse(event.data); } catch (err) { return; }
      handleEvent(payload);
    };
  }

  function handleEvent(payload) {
    if (!payload || !payload.type) return;
    var type = payload.type;
    var data = payload.data || {};
    if (type === 'logs') {
      $('log-box').innerHTML = '';
      (data.logs || []).forEach(appendLog);
      return;
    }
    if (type === 'log') {
      appendLog(data);
      return;
    }
    if (type === 'qa') {
      if (state.status) state.status.last_qa = data;
      renderQaInto($('ov-lastqa'), [data], '暂无问答记录');
      if (state.session && state.session.recent) {
        var exists = state.session.recent.some(function (item) {
          return item && item.time === data.time && item.query === data.query;
        });
        if (!exists) state.session.recent.push(data);
        renderSession();
      }
      return;
    }
    if (type === 'pause' || type === 'resume' || type === 'in_conversation' || type === 'error' || type === 'reconnected') {
      refreshStatus();
      return;
    }
    if (type === 'qr_login') {
      handleQrState(data);
      return;
    }
    if (type === 'token_refreshed' || type === 'token_refresh' || type === 'usage' || type === 'quota') {
      refreshStatus();
      return;
    }
    if (type === 'account_logout') {
      refreshAll(true);
      return;
    }
    if (type === 'config' || type === 'providers' || type === 'reload' || type === 'session_cleared' || type === 'password_changed') {
      refreshAll(true);
    }
  }

  function startPolling() {
    if (state.pollTimer) clearInterval(state.pollTimer);
    state.pollTimer = setInterval(function () {
      if (document.hidden) return;
      if ($('app-view').classList.contains('hidden')) return;
      refreshStatus();
      if (state.activeTab === 'chat') refreshSession();
    }, 8000);
  }

  /* ------------------------------------------------------------------ tabs */

  function showTab(name) {
    if (!TAB_TITLES[name]) return;
    state.activeTab = name;
    $('page-title').textContent = TAB_TITLES[name];
    var navItems = document.querySelectorAll('.nav-item');
    for (var i = 0; i < navItems.length; i++) {
      navItems[i].classList.toggle('active', navItems[i].getAttribute('data-tab') === name);
    }
    var panels = document.querySelectorAll('.tab-panel');
    for (var j = 0; j < panels.length; j++) {
      panels[j].classList.toggle('active', panels[j].id === 'tab-' + name);
    }
    if (name === 'chat') refreshSession();
    if (name === 'models') { renderProviders(); }
    if (name === 'system') { refreshQrState(); refreshStatus(); }
    if (name === 'tts' && state.config) { renderTtsForm(state.config, state.status); }
  }

  /* ------------------------------------------------------------------ init */

  function bindEvents() {
    $('login-form').addEventListener('submit', onLoginSubmit);
    $('btn-logout').addEventListener('click', onLogout);

    var navItems = document.querySelectorAll('.nav-item');
    for (var i = 0; i < navItems.length; i++) {
      navItems[i].addEventListener('click', function () {
        showTab(this.getAttribute('data-tab'));
      });
    }

    $('btn-toggle-pause').addEventListener('click', onTogglePause);
    $('btn-pause-2').addEventListener('click', function () { pauseAction(false); });
    $('btn-resume-2').addEventListener('click', function () { pauseAction(true); });
    $('btn-refresh').addEventListener('click', function () { refreshAll(); });
    $('btn-refresh-session').addEventListener('click', async function () {
      setBusy(this, true);
      await refreshSession();
      setBusy(this, false);
    });
    $('btn-reload').addEventListener('click', onReload);
    $('btn-devices').addEventListener('click', onDevices);
    $('btn-ask').addEventListener('click', onAsk);

    $('btn-new-profile').addEventListener('click', function () { openProfileForm(null); });
    $('profile-form').addEventListener('submit', onSaveProfile);
    $('btn-test-profile').addEventListener('click', onTestProfile);
    $('btn-cancel-profile').addEventListener('click', resetProfileForm);
    $('providers-list').addEventListener('click', onProviderAction);

    $('pf-vendor').addEventListener('change', function () { onVendorChange('pf'); updateProfileKeyPlaceholder(); });
    $('pf-model').addEventListener('input', updateProfileKeyPlaceholder);
    $('pf-api-base').addEventListener('input', updateProfileKeyPlaceholder);
    $('pf-api-key').addEventListener('input', function () {
      if (!$('pf-api-key').value.trim()) updateProfileKeyPlaceholder();
    });

    $('wake-form').addEventListener('submit', onSaveWake);
    $('btn-save-tts').addEventListener('click', onSaveTts);
    var ttsRadios = document.querySelectorAll('input[name="tts-mode"]');
    for (var r = 0; r < ttsRadios.length; r++) {
      ttsRadios[r].addEventListener('change', onTtsModeChange);
    }
    $('tts-provider').addEventListener('change', onTtsProviderChange);
    $('tts-engine').addEventListener('change', onTtsEngineChange);
    $('btn-say').addEventListener('click', onSay);

    $('btn-mi-qr').addEventListener('click', onMiQrClick);
    $('btn-mi-cancel').addEventListener('click', onMiQrCancel);
    $('btn-mi-refresh').addEventListener('click', onMiRefresh);
    $('btn-mi-logout').addEventListener('click', onMiLogout);
    $('usage-form').addEventListener('submit', onSaveUsageLimits);
    $('btn-usage-resume').addEventListener('click', onUsageResume);
    $('btn-clear-session').addEventListener('click', onClearSession);

    $('device-form').addEventListener('submit', onSaveDevice);
    $('web-form').addEventListener('submit', onSaveWeb);
    $('password-form').addEventListener('submit', onChangePassword);

    $('btn-export').addEventListener('click', onExport);
    $('btn-import').addEventListener('click', onImport);
    $('btn-restore').addEventListener('click', onRestore);
    $('btn-clear-logs').addEventListener('click', function () {
      $('log-box').innerHTML = '';
    });

    window.addEventListener('beforeunload', function () {
      if (state.eventSource) state.eventSource.close();
    });
  }

  async function boot() {
    fillVendorOptions($('pf-vendor'));
    bindEvents();
    try {
      var info = await api('/api/auth/status');
      var hint = '';
      if (info.password_is_temporary) {
        hint = '当前使用临时密码登录（仅本次运行有效），登录后请到「系统与安全」修改为固定密码。';
      } else if (!info.can_login) {
        hint = '尚未配置管理员密码，无法登录。';
      }
      if (info.authenticated) {
        showApp();
        await loadAll();
      } else {
        showLogin(hint);
      }
    } catch (err) {
      showLogin('无法连接 xiaogpt 管理服务：' + err.message);
    }
  }

  document.addEventListener('DOMContentLoaded', boot);
})();