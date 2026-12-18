(function () {
  'use strict';

  var $ = function (id) { return document.getElementById(id); };

  var state = {
    status: null,
    config: null,
    providers: null,
    session: { recent: [], history: [] },
    editingProfileId: null,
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
    $('ov-provider-sub').textContent = providerName ? ('档案：' + providerName) : ('档案数：' + (s.providers_count || 0));
    $('ov-tts').textContent = s.tts || '-';
    $('ov-keyword').textContent = (s.keyword || []).join(' / ') || '-';
    $('ov-login').textContent = s.logged_in ? '已登录' : (s.token && s.token.configured ? '已保存凭据' : '未登录');
    $('ov-token-sub').textContent = s.token && s.token.configured
      ? ('token ' + (s.token.encrypted ? '已加密' : '未加密') + ' · ' + fmtTime(s.token.updated_at))
      : '登录后自动生成加密 token';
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

    if (force || !isEditing($('current-model-form'))) {
      $('cur-model').value = cfg.model || '';
      $('cur-api-base').value = cfg.api_base || '';
      $('cur-api-format').value = cfg.api_format || '';
      $('cur-proxy').value = cfg.proxy || '';
      $('cur-api-key').value = '';
      $('cur-api-key').placeholder = cfg.api_key ? ('已保存：' + cfg.api_key + '，留空保持不变') : '未设置 API Key';
    }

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

    if (force || !isEditing($('tts-form'))) {
      var engine = $('tts-engine');
      var engines = (s && s.supported_tts) || [];
      var currentTts = cfg.tts || 'mi';
      engine.innerHTML = '';
      engines.forEach(function (name) {
        var opt = document.createElement('option');
        opt.value = name;
        opt.textContent = name;
        engine.appendChild(opt);
      });
      if (engines.indexOf(currentTts) === -1) {
        var extra = document.createElement('option');
        extra.value = currentTts;
        extra.textContent = currentTts;
        engine.appendChild(extra);
      }
      engine.value = currentTts;
      $('tts-options').value = JSON.stringify(cfg.tts_options || {}, null, 2);
      $('tts-volc-ak').value = '';
      $('tts-volc-sk').value = '';
      $('tts-volc-ak').placeholder = cfg.volc_access_key ? ('已保存：' + cfg.volc_access_key + '，留空保持不变') : '未配置';
      $('tts-volc-sk').placeholder = cfg.volc_secret_key ? ('已保存：' + cfg.volc_secret_key + '，留空保持不变') : '未配置';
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

  /* ------------------------------------------------------------- providers */

  function renderProviders() {
    var box = $('providers-list');
    var data = state.providers || { active_provider: '', providers: [] };
    var list = data.providers || [];
    box.innerHTML = '';
    if (!list.length) {
      var empty = document.createElement('div');
      empty.className = 'qa-empty muted';
      empty.textContent = '还没有模型配置档案，点击「新建配置」添加一个。';
      box.appendChild(empty);
      return;
    }
    list.forEach(function (p) {
      var active = data.active_provider === p.id;
      var item = document.createElement('div');
      item.className = 'provider-item' + (active ? ' active' : '');
      var gptOptions = {};
      try { gptOptions = p.gpt_options || {}; } catch (err) { gptOptions = {}; }
      item.innerHTML =
        '<div class="provider-head">' +
          '<span class="provider-name">' + esc(p.name) + '</span>' +
          (active ? '<span class="badge active-badge">当前使用</span>' : '') +
          '<span class="muted small">' + esc(p.model) + '</span>' +
        '</div>' +
        '<div class="provider-meta">' +
          '<div><strong>API Key：</strong>' + esc(p.api_key || '未设置') + '</div>' +
          '<div><strong>API Base：</strong>' + esc(p.api_base || '默认') + '</div>' +
          '<div><strong>API Format：</strong>' + esc(p.api_format || '默认') + '</div>' +
          '<div><strong>代理：</strong>' + esc(p.proxy || '无') + '</div>' +
          '<div><strong>扩展参数：</strong>' + esc(JSON.stringify(gptOptions)) + '</div>' +
        '</div>' +
        '<div class="btn-row tight">' +
          (active ? '' : '<button class="btn primary small-btn" data-action="activate" data-id="' + esc(p.id) + '" type="button">启用</button>') +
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

  function resetProfileForm() {
    state.editingProfileId = null;
    $('pf-name').value = '';
    $('pf-model').value = '';
    $('pf-api-key').value = '';
    $('pf-api-key').placeholder = '请输入 API Key';
    $('pf-api-base').value = '';
    $('pf-api-format').value = '';
    $('pf-proxy').value = '';
    $('pf-gpt-options').value = '';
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
      $('pf-model').value = profile.model || '';
      $('pf-api-key').value = '';
      $('pf-api-key').placeholder = profile.api_key ? ('已保存：' + profile.api_key + '，留空保持原密钥') : '未设置 API Key，可留空';
      $('pf-api-base').value = profile.api_base || '';
      $('pf-api-format').value = profile.api_format || '';
      $('pf-proxy').value = profile.proxy || '';
      $('pf-gpt-options').value = JSON.stringify(profile.gpt_options || {}, null, 2);
      $('btn-save-profile').textContent = '保存修改';
    } else {
      resetProfileForm();
      $('profile-form').classList.remove('hidden');
    }
    $('profile-form').scrollIntoView({ behavior: 'smooth', block: 'nearest' });
  }

  function parseGptOptions() {
    var raw = $('pf-gpt-options').value.trim();
    if (!raw) return {};
    var parsed;
    try {
      parsed = JSON.parse(raw);
    } catch (err) {
      throw new Error('gpt_options 不是合法的 JSON');
    }
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      throw new Error('gpt_options 必须是 JSON 对象');
    }
    return parsed;
  }

  function buildProfilePayload(forTest) {
    var model = $('pf-model').value.trim();
    if (!forTest || model) {
      if (!model) throw new Error('请填写模型（provider:model）');
    }
    var apiKey = $('pf-api-key').value.trim();
    var payload = {
      name: $('pf-name').value.trim() || '未命名配置',
      model: model,
      api_base: $('pf-api-base').value.trim() || null,
      api_format: $('pf-api-format').value.trim() || null,
      proxy: $('pf-proxy').value.trim() || null,
      gpt_options: parseGptOptions()
    };
    if (model) payload.model = model;
    if (apiKey) {
      payload.api_key = apiKey;
    } else if (!state.editingProfileId) {
      payload.api_key = '';
    }
    if (state.editingProfileId) payload.id = state.editingProfileId;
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
    if (action === 'activate') {
      setBusy(button, true);
      try {
        await api('/api/providers/' + encodeURIComponent(id) + '/activate', { method: 'POST', body: {} });
        toast('已切换到「' + profile.name + '」');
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

  async function onSaveCurrentModel(event) {
    event.preventDefault();
    var button = $('btn-save-current');
    var payload = {
      model: $('cur-model').value.trim(),
      api_base: $('cur-api-base').value.trim() || null,
      api_format: $('cur-api-format').value.trim() || null,
      proxy: $('cur-proxy').value.trim() || null
    };
    var key = $('cur-api-key').value.trim();
    if (key) payload.api_key = key;
    if (!payload.model) { toast('请填写模型', 'err'); return; }
    setBusy(button, true);
    try {
      await api('/api/config', { method: 'PATCH', body: payload });
      $('cur-api-key').value = '';
      toast('模型已切换并保存');
      await refreshConfigAndStatus();
      await refreshSession();
    } catch (err) {
      if (!err.handled) toast(err.message, 'err');
    } finally {
      setBusy(button, false);
    }
  }

  async function onClearCurrentKey() {
    if (!window.confirm('确定清除当前模型配置中的 API Key 吗？')) return;
    var button = $('btn-clear-cur-key');
    setBusy(button, true);
    try {
      await api('/api/config', { method: 'PATCH', body: { api_key: '' } });
      toast('API Key 已清除');
      await refreshConfigAndStatus();
    } catch (err) {
      if (!err.handled) toast(err.message, 'err');
    } finally {
      setBusy(button, false);
    }
  }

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

  async function onSaveTts(event) {
    event.preventDefault();
    var button = $('btn-save-tts');
    var options;
    try {
      options = JSON.parse($('tts-options').value.trim() || '{}');
    } catch (err) {
      toast('tts_options 不是合法的 JSON', 'err');
      return;
    }
    if (!options || typeof options !== 'object' || Array.isArray(options)) {
      toast('tts_options 必须是 JSON 对象', 'err');
      return;
    }
    var payload = { tts: $('tts-engine').value, tts_options: options };
    var ak = $('tts-volc-ak').value.trim();
    var sk = $('tts-volc-sk').value.trim();
    if (ak) payload.volc_access_key = ak;
    if (sk) payload.volc_secret_key = sk;
    setBusy(button, true);
    try {
      var result = await api('/api/config', { method: 'PATCH', body: payload });
      $('tts-volc-ak').value = '';
      $('tts-volc-sk').value = '';
      toast('TTS 配置已保存并切换');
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
    $('btn-reload').addEventListener('click', onReload);
    $('btn-devices').addEventListener('click', onDevices);
    $('btn-ask').addEventListener('click', onAsk);

    $('btn-new-profile').addEventListener('click', function () { openProfileForm(null); });
    $('profile-form').addEventListener('submit', onSaveProfile);
    $('btn-test-profile').addEventListener('click', onTestProfile);
    $('btn-cancel-profile').addEventListener('click', resetProfileForm);
    $('providers-list').addEventListener('click', onProviderAction);

    $('current-model-form').addEventListener('submit', onSaveCurrentModel);
    $('btn-clear-cur-key').addEventListener('click', onClearCurrentKey);

    $('wake-form').addEventListener('submit', onSaveWake);
    $('tts-form').addEventListener('submit', onSaveTts);
    $('btn-say').addEventListener('click', onSay);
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