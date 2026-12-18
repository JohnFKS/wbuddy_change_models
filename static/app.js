(() => {
  'use strict';

  const $ = (id) => document.getElementById(id);
  const EFFORTS = ['minimal', 'low', 'medium', 'high', 'xhigh', 'max'];
  const EFFORT_LABELS = {
    minimal: '极低', low: '低', medium: '中', high: '高', xhigh: '极高', max: '最大',
  };

  const state = {
    data: null,
    editingId: null,
    fetched: [],
    fetchedSelected: '',
    fetchedSearch: '',
    cardTests: {},
    restarting: false,
    restartStage: 0,
    restartTimers: [],
    restartInfo: null,
    logs: [],
    logTimer: null,
    confirmCallback: null,
    search: '',
    wb: null,
    wbLoading: false,
    wbBusy: null,
    wbConvSearch: '',
    wbSpaceSearch: '',
  };

  // ------------------------------------------------------------------ //
  // 基础工具
  // ------------------------------------------------------------------ //

  function esc(value) {
    return String(value == null ? '' : value)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function icon(name, cls) {
    return `<svg class="icon${cls ? ' ' + cls : ''}"><use href="#i-${name}"></use></svg>`;
  }

  function shortHomePath(path) {
    return String(path || '').replace(/^\/home\/[^/]+/, '~');
  }

  function shortLogMessage(message) {
    return String(message || '').replace(/\/home\/[^/\s]+\//g, '~/');
  }

  async function request(path, options = {}) {
    const method = options.method || 'GET';
    const opts = { method, headers: {} };
    if (options.body !== undefined && options.body !== null) {
      opts.headers['Content-Type'] = 'application/json';
      opts.body = JSON.stringify(options.body);
    }
    let res;
    try {
      res = await fetch(path, opts);
    } catch (err) {
      throw new Error('无法连接本地服务，请确认 workbuddy-model-manager 服务正在运行');
    }
    let data = null;
    try {
      data = await res.json();
    } catch (err) {
      throw new Error(`本地服务返回了无法解析的响应（HTTP ${res.status}）`);
    }
    if (!res.ok) {
      const e = new Error((data && data.error) || `请求失败（HTTP ${res.status}）`);
      e.payload = data;
      e.status = res.status;
      throw e;
    }
    return data;
  }

  function toast(message, type = 'success') {
    const container = $('toast-container');
    const el = document.createElement('div');
    el.className = `toast ${type}`;
    const iconName = type === 'error' ? 'alert' : type === 'info' ? 'info' : 'check';
    el.innerHTML = `${icon(iconName)}<span>${esc(message)}</span>`;
    container.appendChild(el);
    setTimeout(() => {
      el.classList.add('out');
      setTimeout(() => el.remove(), 260);
    }, type === 'error' ? 5200 : 3600);
  }

  function formatTokens(n) {
    const num = Number(n);
    if (!Number.isFinite(num) || num <= 0) return '';
    if (num >= 1024 && num % 1024 === 0) return `${num / 1024}K`;
    return num.toLocaleString('en-US');
  }

  function formatUptime(seconds) {
    const s = Math.max(0, Math.floor(seconds));
    if (s < 60) return `${s} 秒`;
    const d = Math.floor(s / 86400);
    const h = Math.floor((s % 86400) / 3600);
    const m = Math.floor((s % 3600) / 60);
    if (d > 0) return `${d} 天 ${h} 小时`;
    if (h > 0) return `${h} 小时 ${m} 分`;
    return `${m} 分 ${s % 60} 秒`;
  }

  function formatLogTime(ts) {
    if (!ts) return '--:--:--';
    const date = new Date(ts);
    if (Number.isNaN(date.getTime())) {
      return String(ts).replace('T', ' ').slice(11, 19) || String(ts).slice(0, 19);
    }
    const now = new Date();
    const sameDay = date.getFullYear() === now.getFullYear()
      && date.getMonth() === now.getMonth()
      && date.getDate() === now.getDate();
    const pad = (n) => String(n).padStart(2, '0');
    const time = `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
    return sameDay ? time : `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${time}`;
  }

  function maskKey(key) {
    if (!key) return '无需 API Key（未设置）';
    const k = String(key);
    if (k.length <= 8) return '••••••••';
    return `${k.slice(0, 3)}••••••${k.slice(-4)}`;
  }

  function initialOf(model) {
    const text = String(model.name || model.id || '?').trim();
    return text ? Array.from(text)[0].toUpperCase() : '?';
  }

  function filterModels(models, query) {
    const terms = String(query || '').trim().toLowerCase().split(/\s+/).filter(Boolean);
    if (!terms.length) return models;
    return models.filter((m) => {
      const haystack = [m.id, m.name, m.url, m.vendor]
        .filter((v) => v != null && v !== '')
        .join(' ')
        .toLowerCase();
      return terms.every((term) => haystack.includes(term));
    });
  }

  function setSearch(value) {
    state.search = String(value || '');
    const input = $('model-search');
    if (input && input.value !== state.search) input.value = state.search;
    renderModels();
  }

  function filterFetchedModels(models, query) {
    const terms = String(query || '').trim().toLowerCase().split(/\s+/).filter(Boolean);
    if (!terms.length) return models;
    return models.filter((id) => {
      const haystack = String(id || '').toLowerCase();
      return terms.every((term) => haystack.includes(term));
    });
  }

  function setFetchedSearch(value) {
    state.fetchedSearch = String(value || '');
    const input = $('fetched-search');
    if (input && input.value !== state.fetchedSearch) input.value = state.fetchedSearch;
    renderFetchedModels();
  }

  function makeUniqueModelId(baseId, models) {
    const ids = new Set(models.map((m) => String(m.id || '')));
    if (!ids.has(baseId)) return { id: baseId, renamed: false };
    let n = 1;
    let candidate = `${baseId}-copy`;
    while (ids.has(candidate)) {
      n += 1;
      candidate = `${baseId}-copy-${n}`;
    }
    return { id: candidate, renamed: true };
  }

  function modelExportObject(model) {
    const out = {
      id: model.id || '',
      name: model.name || model.id || '',
      vendor: model.vendor || 'Custom',
      url: model.url || '',
    };
    if (model.apiKey) out.apiKey = model.apiKey;
    out.supportsToolCall = !!model.supportsToolCall;
    out.supportsImages = !!model.supportsImages;
    out.supportsReasoning = !!model.supportsReasoning;
    out.useCustomProtocol = !!model.useCustomProtocol;
    if (model.supportsReasoning) {
      out.onlyReasoning = !!model.onlyReasoning;
      const r = (model.reasoning && typeof model.reasoning === 'object') ? model.reasoning : {};
      const ro = {};
      const effort = r.defaultEffort || r.effort;
      if (EFFORTS.includes(effort)) ro.defaultEffort = effort;
      if (Array.isArray(r.supportedEfforts)) {
        const supported = r.supportedEfforts.filter((e) => EFFORTS.includes(e));
        if (supported.length) ro.supportedEfforts = supported;
      }
      if (r.canDisableThinking !== undefined) ro.canDisableThinking = r.canDisableThinking !== false;
      if (Object.keys(ro).length) out.reasoning = ro;
    }
    if (model.maxInputTokens) out.maxInputTokens = Number(model.maxInputTokens);
    if (model.maxOutputTokens) out.maxOutputTokens = Number(model.maxOutputTokens);
    if (model.isDefault) out.isDefault = true;
    return out;
  }

  function legacyCopyText(text) {
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.setAttribute('readonly', '');
    ta.style.position = 'fixed';
    ta.style.top = '0';
    ta.style.left = '0';
    ta.style.width = '1px';
    ta.style.height = '1px';
    ta.style.opacity = '0';
    document.body.appendChild(ta);
    let ok = false;
    try {
      ta.select();
      ta.setSelectionRange(0, text.length);
      ok = document.execCommand('copy');
    } catch (err) {
      ok = false;
    }
    ta.remove();
    return ok;
  }

  function openCopyDialog(text) {
    const dialog = $('copy-dialog');
    $('copy-text').value = text;
    if (dialog.open) dialog.close();
    dialog.showModal();
    setTimeout(() => {
      const ta = $('copy-text');
      ta.focus();
      ta.select();
    }, 30);
  }

  async function copyModel(model) {
    const text = JSON.stringify(modelExportObject(model), null, 2);
    let copied = false;
    try {
      if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function' && window.isSecureContext) {
        await navigator.clipboard.writeText(text);
        copied = true;
      }
    } catch (err) {
      copied = false;
    }
    if (!copied) {
      try {
        copied = legacyCopyText(text);
      } catch (err) {
        copied = false;
      }
    }
    if (copied) {
      toast(`已复制「${model.name || model.id}」的完整配置（含 API Key）`, 'success');
    } else {
      openCopyDialog(text);
      toast('浏览器未允许自动复制，已打开手动复制窗口', 'info');
    }
  }

  function parsePastedModel(text) {
    let data;
    try {
      data = JSON.parse(text);
    } catch (err) {
      throw new Error('不是合法的 JSON，请检查是否粘贴完整');
    }
    if (data && typeof data === 'object' && !Array.isArray(data) && data.model && typeof data.model === 'object') {
      data = data.model;
    }
    if (Array.isArray(data)) {
      if (data.length === 0) throw new Error('粘贴内容中没有模型');
      if (data.length > 1) throw new Error(`一次只能粘贴一个模型（检测到 ${data.length} 个）`);
      data = data[0];
    } else if (data && typeof data === 'object' && Array.isArray(data.models)) {
      if (data.models.length === 0) throw new Error('粘贴内容中没有模型');
      if (data.models.length > 1) throw new Error(`一次只能粘贴一个模型（检测到 ${data.models.length} 个）`);
      data = data.models[0];
    }
    if (!data || typeof data !== 'object' || Array.isArray(data)) {
      throw new Error('粘贴内容应为模型 JSON 对象');
    }
    if (typeof data.id !== 'string' || !data.id.trim()) {
      throw new Error('粘贴的模型缺少 id 字段');
    }
    if (typeof data.url !== 'string' || !data.url.trim()) {
      throw new Error('粘贴的模型缺少 url 字段');
    }
    return data;
  }

  function showPasteError(message) {
    const box = $('paste-error');
    box.textContent = message;
    box.classList.remove('hidden');
  }

  function hidePasteError() {
    const box = $('paste-error');
    box.classList.add('hidden');
    box.textContent = '';
  }

  function openPasteDialog() {
    const dialog = $('paste-dialog');
    const ta = $('paste-text');
    hidePasteError();
    ta.value = '';
    if (dialog.open) dialog.close();
    dialog.showModal();
    setTimeout(() => ta.focus(), 30);
    try {
      const reader = navigator.clipboard && navigator.clipboard.readText;
      if (reader) {
        reader.call(navigator.clipboard).then((text) => {
          if (dialog.open && !ta.value.trim() && text && text.trim()) {
            ta.value = text.trim();
            ta.focus();
          }
        }).catch(() => {});
      }
    } catch (err) {
      // 局域网 HTTP 或浏览器权限受限时，用户可以直接在文本框中手动粘贴
    }
  }

  function applyPasteDialog() {
    const text = $('paste-text').value.trim();
    if (!text) {
      showPasteError('请先粘贴模型 JSON 内容');
      return;
    }
    let data;
    try {
      data = parsePastedModel(text);
    } catch (err) {
      showPasteError(err.message);
      return;
    }
    const models = (state.data && state.data.models) || [];
    const baseId = data.id.trim();
    const { id: newId, renamed } = makeUniqueModelId(baseId, models);
    let name = typeof data.name === 'string' ? data.name.trim() : '';
    if (renamed) name = name ? `${name} 副本` : `${baseId} 副本`;
    const pasted = { ...data, id: newId, name };
    $('paste-dialog').close();
    fillFormFromPaste(pasted);
    toast(renamed
      ? `已粘贴模型，ID 已自动改为「${newId}」以避免重复，请确认后保存`
      : `已粘贴模型「${name || newId}」，请确认后保存`, 'success');
    setTimeout(() => {
      const idInput = $('f-model-id');
      idInput.focus({ preventScroll: true });
      if (renamed) idInput.select();
    }, 80);
  }

  // ------------------------------------------------------------------ //
  // 渲染：默认模型 / 服务状态 / 重启面板
  // ------------------------------------------------------------------ //

  function applyState(data) {
    state.data = data;
    $('version-chip').textContent = data.workbuddyVersion ? `WorkBuddy v${data.workbuddyVersion}` : 'WorkBuddy';
    const configPath = $('config-path');
    configPath.textContent = shortHomePath(data.configPath);
    configPath.title = data.configPath || '';
    const logPath = $('log-path');
    logPath.textContent = shortHomePath(data.logPath);
    logPath.title = data.logPath || '';
    $('backup-note').textContent = data.backupPath ? '已开启自动备份（models.json.bak）' : '保存时自动备份为 models.json.bak';
    renderHeroDefault();
    renderService();
    renderModels();
  }

  function renderHeroDefault() {
    const models = (state.data && state.data.models) || [];
    const def = models.find((m) => m && m.isDefault);
    const banner = $('default-banner');
    const nameEl = $('default-banner-name');
    const idEl = $('default-banner-id');
    if (def) {
      banner.classList.remove('is-empty');
      nameEl.textContent = def.name || def.id;
      idEl.textContent = def.id;
      idEl.classList.remove('hidden');
    } else {
      banner.classList.add('is-empty');
      nameEl.textContent = models.length ? '尚未设置默认模型' : '还没有自定义模型';
      idEl.textContent = '';
      idEl.classList.add('hidden');
    }
  }

  function renderService() {
    const s = state.data ? state.data.service : null;
    const pill = $('service-pill');
    const pillText = $('service-pill-text');
    pill.classList.remove('is-down', 'is-busy');
    if (state.restarting) {
      pill.classList.add('is-busy');
      pillText.textContent = '重启中…';
    } else if (!s || !s.ok) {
      pill.classList.add('is-down');
      pillText.textContent = s && s.loadState === 'missing' ? '未安装服务' : '状态未知';
    } else if (s.active) {
      pillText.textContent = '运行中';
    } else if (s.activeState === 'activating' || s.activeState === 'deactivating') {
      pill.classList.add('is-busy');
      pillText.textContent = s.activeState === 'activating' ? '启动中…' : '停止中…';
    } else {
      pill.classList.add('is-down');
      pillText.textContent = s.activeState === 'failed' ? '服务异常' : '未运行';
    }
    pill.title = (s && s.error) ? s.error : '';

    $('service-pid').textContent = s && s.mainPid ? String(s.mainPid) : '—';
    $('service-state').textContent = s && s.ok ? (s.active ? 'active' : (s.activeState || 'unknown')) : '未知';
    $('service-state').title = (s && s.error) || '';
    updateUptime();
    updateRestartControls();
    renderRestartBox();
  }

  function updateUptime() {
    const s = state.data ? state.data.service : null;
    if (s && s.active && s.activeSinceEpoch) {
      $('service-uptime').textContent = formatUptime(Date.now() / 1000 - s.activeSinceEpoch);
    } else {
      $('service-uptime').textContent = '—';
    }
  }

  function updateRestartControls() {
    const btn = $('restart-btn');
    const spinner = $('restart-spinner');
    const svg = btn.querySelector('svg');
    const text = $('restart-btn-text');
    btn.disabled = state.restarting;
    if (state.restarting) {
      spinner.classList.remove('hidden');
      svg.classList.add('hidden');
      text.textContent = '正在重启…';
    } else {
      spinner.classList.add('hidden');
      svg.classList.remove('hidden');
      text.textContent = '重启 WorkBuddy';
    }
  }

  const RESTART_STAGE_TEXTS = ['正在停止旧进程…', '正在启动 WorkBuddy 新进程…', '等待加载模型配置…'];

  function renderRestartBox() {
    const box = $('restart-progress');
    if (state.restarting) {
      box.classList.remove('hidden', 'success', 'error');
      const stages = ['停止旧进程', '启动新进程', '加载模型配置'];
      const stepHtml = stages.map((label, i) => {
        const cls = i < state.restartStage ? 'done' : i === state.restartStage ? 'active' : '';
        return `<span class="rp-step ${cls}">${label}</span>`;
      }).join('');
      box.innerHTML = `
        <div class="rp-head"><span class="spinner"></span>${esc(RESTART_STAGE_TEXTS[state.restartStage] || RESTART_STAGE_TEXTS[0])}</div>
        <div class="rp-sub">正在执行 systemctl --user restart workbuddy.service，请稍候…</div>
        <div class="rp-steps">${stepHtml}</div>`;
      return;
    }
    const info = state.restartInfo;
    if (!info) {
      box.classList.add('hidden');
      box.innerHTML = '';
      return;
    }
    box.classList.remove('hidden');
    if (info.ok) {
      box.classList.add('success');
      box.classList.remove('error');
      const pid = info.after && info.after.mainPid ? `PID ${info.after.mainPid}` : '新进程';
      const secs = info.durationMs != null ? `${(info.durationMs / 1000).toFixed(1)} 秒` : '';
      let detail = '';
      if (info.log && info.log.message) {
        detail = `<div class="rp-log">${esc(shortLogMessage(info.log.message))}</div>`;
      } else if (info.warning) {
        detail = `<div class="rp-sub">${esc(info.warning)}</div>`;
      }
      box.innerHTML = `
        <div class="rp-head">${icon('check')}重启成功 · ${esc(pid)}</div>
        <div class="rp-sub">${esc(info.message || 'WorkBuddy 已重启')}${secs ? ` · 耗时 ${esc(secs)}` : ''}</div>
        ${detail}`;
    } else {
      box.classList.add('error');
      box.classList.remove('success');
      const extra = info.logError
        ? `<div class="rp-log">${esc(shortLogMessage(info.logError))}</div>`
        : (info.after && info.after.activeState
          ? `<div class="rp-sub">当前服务状态：${esc(info.after.activeState)} / ${esc(info.after.subState || '')}</div>`
          : '');
      box.innerHTML = `
        <div class="rp-head">${icon('alert')}重启未完成</div>
        <div class="rp-sub">${esc(info.error || '未知错误')}</div>
        ${extra}`;
    }
  }

  // ------------------------------------------------------------------ //
  // 渲染：模型列表
  // ------------------------------------------------------------------ //

  function capabilityTagsHtml(m) {
    const tags = [];
    if (m.supportsToolCall) tags.push(`<span class="cap-tag on">${icon('tool')}工具调用</span>`);
    else tags.push(`<span class="cap-tag off">${icon('tool')}工具调用 关</span>`);
    if (m.supportsImages) tags.push(`<span class="cap-tag on">${icon('image')}图片输入</span>`);
    else tags.push(`<span class="cap-tag off">${icon('image')}图片输入 关</span>`);

    if (m.supportsReasoning) {
      const r = m.reasoning || {};
      let suffix = '';
      const effort = r.defaultEffort || r.effort;
      if (effort) suffix = ` · ${EFFORT_LABELS[effort] || effort}`;
      const title = Array.isArray(r.supportedEfforts) && r.supportedEfforts.length
        ? `支持强度：${r.supportedEfforts.join(', ')}`
        : '';
      tags.push(`<span class="cap-tag on" title="${esc(title)}">${icon('brain')}推理${esc(suffix)}</span>`);
      if (m.onlyReasoning) tags.push('<span class="cap-tag on">仅推理模式</span>');
    } else {
      tags.push(`<span class="cap-tag off">${icon('brain')}推理 关</span>`);
    }
    if (m.useCustomProtocol) tags.push(`<span class="cap-tag on">${icon('plug')}自定义协议</span>`);
    if (m.maxInputTokens) {
      tags.push(`<span class="cap-tag" title="${esc(String(m.maxInputTokens) + ' tokens')}">输入 ${esc(formatTokens(m.maxInputTokens))}</span>`);
    }
    if (m.maxOutputTokens) {
      tags.push(`<span class="cap-tag" title="${esc(String(m.maxOutputTokens) + ' tokens')}">输出 ${esc(formatTokens(m.maxOutputTokens))}</span>`);
    }
    return tags.join('');
  }

  function cardTestHtml(id) {
    const t = state.cardTests[id];
    if (!t) return '';
    if (t.status === 'loading') {
      return `<div class="card-test-result loading"><span class="spinner" style="width:13px;height:13px;margin-top:1px"></span><span>正在测试连通性…</span></div>`;
    }
    if (t.status === 'ok') {
      const extra = [];
      if (t.latencyMs != null) extra.push(`${t.latencyMs} ms`);
      if (t.preview) extra.push(`响应：${t.preview}`);
      return `<div class="card-test-result ok">${icon('check')}<span>连接成功${extra.length ? ' · ' + esc(extra.join(' · ')) : ''}</span></div>`;
    }
    return `<div class="card-test-result fail">${icon('alert')}<span>${esc(t.message || '连接失败')}</span></div>`;
  }

  function cardHtml(m) {
    const id = String(m.id || '');
    const name = m.name || id;
    const isDefault = !!m.isDefault;
    const disabled = !!m.disabled;
    const editing = state.editingId === id;
    const testing = state.cardTests[id] && state.cardTests[id].status === 'loading';
    const classes = ['model-card'];
    if (isDefault) classes.push('is-default');
    if (disabled) classes.push('is-disabled');
    if (editing) classes.push('is-editing');

    const defaultBadge = isDefault
      ? `<span class="badge badge-default">${icon('star')}默认模型</span>` : '';
    const disabledBadge = disabled
      ? '<span class="badge badge-warn">已停用</span>' : '';

    const defaultAction = isDefault
      ? `<span class="default-mark">${icon('star')}默认模型</span>`
      : `<button type="button" class="btn btn-xs btn-primary-soft" data-action="default">${icon('star')}设为默认</button>`;

    const testBtn = testing
      ? `<button type="button" class="btn btn-xs btn-outline" data-action="test" disabled><span class="spinner" style="width:12px;height:12px"></span>测试中</button>`
      : `<button type="button" class="btn btn-xs btn-outline" data-action="test">${icon('test')}测试</button>`;

    return `
      <article class="${classes.join(' ')}" data-id="${esc(id)}">
        <div class="model-card-top">
          <div class="model-title-wrap">
            <div class="model-avatar" aria-hidden="true">${esc(initialOf(m))}</div>
            <div class="model-name-block">
              <div class="model-name-row">
                <h3>${esc(name)}</h3>
                ${defaultBadge}${disabledBadge}
              </div>
              <code class="model-id">${esc(id)}</code>
            </div>
          </div>
        </div>
        <div class="model-meta">
          <div class="meta-row">${icon('link')}<span class="meta-value" title="${esc(m.url || '')}">${esc(m.url || '未填写地址')}</span></div>
          <div class="meta-row">${icon('key')}<span class="meta-value">${esc(maskKey(m.apiKey))}</span></div>
        </div>
        <div class="cap-tags">${capabilityTagsHtml(m)}</div>
        ${cardTestHtml(id)}
        <div class="model-card-actions">
          ${defaultAction}
          <span class="spacer"></span>
          ${testBtn}
          <button type="button" class="btn btn-xs btn-outline" data-action="copy">${icon('copy')}复制</button>
          <button type="button" class="btn btn-xs btn-outline" data-action="edit">${icon('edit')}编辑</button>
          <button type="button" class="btn btn-xs btn-danger-ghost" data-action="delete">${icon('trash')}删除</button>
        </div>
      </article>`;
  }

  function renderModels() {
    const data = state.data;
    const errEl = $('models-load-error');
    const listEl = $('models-list');
    if (data && data.loadError) {
      errEl.classList.remove('hidden');
      errEl.innerHTML = `${icon('alert')}<div><strong>models.json 解析失败</strong><small>${esc(data.loadError)}</small></div>`;
    } else {
      errEl.classList.add('hidden');
      errEl.innerHTML = '';
    }
    const models = (data && data.models) || [];
    const query = state.search.trim();
    const visible = filterModels(models, query);
    const def = models.find((m) => m && m.isDefault);
    const clearBtn = $('clear-model-search');
    if (clearBtn) clearBtn.classList.toggle('hidden', !query);

    if (!models.length) {
      $('models-count').textContent = '还没有配置自定义模型';
    } else if (query) {
      $('models-count').textContent = `找到 ${visible.length} / ${models.length} 个模型`
        + (def ? ` · 当前默认：${def.name || def.id}` : ' · 未设置默认模型');
    } else {
      $('models-count').textContent = `共 ${models.length} 个模型`
        + (def ? ` · 当前默认：${def.name || def.id}` : ' · 未设置默认模型');
    }

    if (!models.length) {
      listEl.innerHTML = `
        <div class="empty-state">
          <div class="empty-illustration">${icon('spark')}</div>
          <strong>还没有自定义模型</strong>
          <p>在右侧填写接口地址、API Key 并获取模型列表，保存后重启 WorkBuddy 即可使用。</p>
          <div class="empty-actions">
            <button type="button" class="btn btn-primary-soft" data-action="new">${icon('plus')}添加第一个模型</button>
            <button type="button" class="btn btn-outline" data-action="paste">${icon('paste')}粘贴模型</button>
          </div>
        </div>`;
      return;
    }

    if (!visible.length) {
      listEl.innerHTML = `
        <div class="empty-state">
          <div class="empty-illustration">${icon('search')}</div>
          <strong>没有找到匹配的模型</strong>
          <p>没有名称、ID 或地址包含「${esc(query)}」的模型，换个关键词试试。</p>
          <button type="button" class="btn btn-outline" data-action="clear-search">${icon('x')}清空搜索</button>
        </div>`;
      return;
    }

    listEl.innerHTML = visible.map(cardHtml).join('');
  }

  // ------------------------------------------------------------------ //
  // 模型操作
  // ------------------------------------------------------------------ //

  function scheduleLogRefresh() {
    if (state.logTimer) clearTimeout(state.logTimer);
    state.logTimer = setTimeout(() => {
      state.logTimer = null;
      loadLogs(true);
    }, 1800);
  }

  function nudgeRestart() {
    const btn = $('restart-btn');
    btn.classList.remove('attention');
    void btn.offsetWidth;
    btn.classList.add('attention');
    setTimeout(() => btn.classList.remove('attention'), 2200);
  }

  async function setDefault(id) {
    try {
      const data = await request('/api/models/default', { method: 'POST', body: { id } });
      applyState(data);
      const m = (data.models || []).find((x) => x.id === id);
      toast(`已将「${m ? (m.name || m.id) : id}」设为默认模型，重启 WorkBuddy 后生效`, 'success');
      if (state.editingId) {
        $('f-default').checked = state.editingId === id;
      }
      nudgeRestart();
      scheduleLogRefresh();
    } catch (err) {
      toast(err.message, 'error');
    }
  }

  function payloadFromSavedModel(model) {
    const r = (model.reasoning && typeof model.reasoning === 'object') ? model.reasoning : {};
    return {
      id: model.id,
      name: model.name || model.id,
      vendor: model.vendor || 'Custom',
      url: model.url,
      apiKey: model.apiKey || '',
      authMode: model.apiKey ? 'apiKey' : 'none',
      supportsToolCall: !!model.supportsToolCall,
      supportsImages: !!model.supportsImages,
      supportsReasoning: !!model.supportsReasoning,
      onlyReasoning: !!model.onlyReasoning,
      reasoning: r,
      useCustomProtocol: !!model.useCustomProtocol,
      maxInputTokens: model.maxInputTokens,
      maxOutputTokens: model.maxOutputTokens,
      isDefault: !!model.isDefault,
    };
  }

  async function testCard(model) {
    const id = model.id;
    if (state.cardTests[id] && state.cardTests[id].status === 'loading') return;
    state.cardTests[id] = { status: 'loading' };
    renderModels();
    try {
      const res = await request('/api/test-model', { method: 'POST', body: { model: payloadFromSavedModel(model) } });
      const label = model.name || model.id;
      if (res.ok) {
        state.cardTests[id] = { status: 'ok', latencyMs: res.latencyMs, preview: res.preview || '' };
        toast(`「${label}」连接成功${res.latencyMs != null ? ` · ${res.latencyMs} ms` : ''}`, 'success');
      } else {
        state.cardTests[id] = { status: 'fail', message: res.error || '连接失败' };
        toast(`「${label}」连接失败：${res.error || '未知错误'}`, 'error');
      }
    } catch (err) {
      state.cardTests[id] = { status: 'fail', message: err.message };
      toast(err.message, 'error');
    }
    renderModels();
  }

  function openDeleteConfirm(model) {
    const id = model.id;
    const name = model.name || id;
    openConfirm({
      title: '删除这个模型？',
      tone: 'danger',
      danger: true,
      iconName: 'trash',
      confirmLabel: '删除模型',
      body: `<p>将从 <code>models.json</code> 中移除模型 <strong>「${esc(name)}」</strong>（<code>${esc(id)}</code>）。</p>
        <p style="margin-top:8px">删除前会自动保留一份 <code>models.json.bak</code> 备份；删除后需重启 WorkBuddy 才会从模型列表中消失。</p>`,
      onConfirm: async () => {
        try {
          const data = await request('/api/models/delete', { method: 'POST', body: { id } });
          delete state.cardTests[id];
          applyState(data);
          if (state.editingId === id) resetForm();
          toast(`已删除模型「${name}」，重启 WorkBuddy 后生效`, 'success');
          nudgeRestart();
          scheduleLogRefresh();
        } catch (err) {
          toast(err.message, 'error');
        }
      },
    });
  }

  // ------------------------------------------------------------------ //
  // 表单
  // ------------------------------------------------------------------ //

  function val(id) {
    const el = $(id);
    return el ? String(el.value || '') : '';
  }

  function checked(id) {
    const el = $(id);
    return !!(el && el.checked);
  }

  function setFieldInvalid(id, invalid) {
    const el = $(id);
    if (el) el.classList.toggle('invalid', !!invalid);
  }

  function clearInvalidFields() {
    ['f-model-id', 'f-url', 'f-api-key', 'f-max-input', 'f-max-output'].forEach((id) => setFieldInvalid(id, false));
  }

  function hideFormMessages() {
    $('form-error').classList.add('hidden');
    $('form-error').innerHTML = '';
    $('test-result').classList.add('hidden');
    $('test-result').className = 'result-box hidden';
    $('test-result').innerHTML = '';
    clearInvalidFields();
  }

  function showFormError(message, focusId) {
    const box = $('form-error');
    box.classList.remove('hidden');
    box.innerHTML = `${icon('alert')} <span>${esc(message)}</span>`;
    box.style.display = 'flex';
    box.style.gap = '7px';
    box.style.alignItems = 'flex-start';
    if (focusId) {
      const el = $(focusId);
      if (el) {
        el.classList.add('invalid');
        el.focus({ preventScroll: true });
        const rect = el.getBoundingClientRect();
        if (rect.top < 8 || rect.bottom > window.innerHeight - 8) {
          el.scrollIntoView({ behavior: 'smooth', block: 'center' });
        }
      }
    }
  }

  function showTestResult(kind, title, detail) {
    const box = $('test-result');
    box.className = `result-box ${kind}`;
    const iconName = kind === 'ok' ? 'check' : kind === 'error' ? 'alert' : null;
    const iconHtml = iconName ? icon(iconName) : '<span class="spinner" style="width:16px;height:16px;margin-top:1px"></span>';
    box.innerHTML = `${iconHtml}<div><strong>${esc(title)}</strong>${detail ? `<small>${esc(detail)}</small>` : ''}</div>`;
  }

  function updateReasoningPanel() {
    $('reasoning-panel').classList.toggle('hidden', !checked('f-reasoning'));
  }

  function updateNoAuthState() {
    const noAuth = checked('f-no-auth');
    const keyInput = $('f-api-key');
    keyInput.disabled = noAuth;
    keyInput.placeholder = noAuth ? '此接口无需鉴权' : 'sk-...';
    $('api-key-req').classList.toggle('hidden', noAuth);
  }

  function updateTokenPresetActive(inputId) {
    const input = $(inputId);
    if (!input) return;
    const current = input.value.trim();
    document.querySelectorAll(`.preset-chips[data-target="${inputId}"] .preset-chip`).forEach((btn) => {
      btn.classList.toggle('active', btn.dataset.value === current);
    });
  }

  function updateKeyVisibility(visible) {
    const input = $('f-api-key');
    input.type = visible ? 'text' : 'password';
    const btn = $('toggle-key-btn');
    btn.innerHTML = icon(visible ? 'eye-off' : 'eye');
    btn.title = visible ? '隐藏 API Key' : '显示 API Key';
    btn.setAttribute('aria-label', visible ? '隐藏 API Key' : '显示 API Key');
  }

  function syncFormStates() {
    updateReasoningPanel();
    updateNoAuthState();
    updateTokenPresetActive('f-max-input');
    updateTokenPresetActive('f-max-output');
  }

  function clearFetched() {
    state.fetched = [];
    state.fetchedSelected = '';
    state.fetchedSearch = '';
    const search = $('fetched-search');
    if (search) search.value = '';
    renderFetchedModels();
    const status = $('fetch-status');
    status.textContent = '';
    status.className = 'fetch-status';
    status.title = '';
    setFetchLoading(false);
  }

  function setFetchLoading(loading) {
    const btn = $('fetch-models-btn');
    btn.disabled = loading;
    $('fetch-btn-text').textContent = loading ? '获取中…' : '获取模型列表';
    const svg = btn.querySelector('svg');
    if (svg) svg.classList.toggle('spin', loading);
  }

  function resetForm() {
    const form = $('model-form');
    state.editingId = null;
    form.reset();
    $('f-model-id').value = '';
    $('f-name').value = '';
    $('f-url').value = '';
    $('f-api-key').value = '';
    $('f-no-auth').checked = false;
    $('f-tool-call').checked = true;
    $('f-images').checked = false;
    $('f-reasoning').checked = false;
    $('f-custom-protocol').checked = false;
    $('f-only-reasoning').checked = false;
    $('f-can-disable').checked = true;
    $('f-default-effort').value = '';
    $('f-max-input').value = '';
    $('f-max-output').value = '';
    $('f-default').checked = false;
    document.querySelectorAll('#effort-chips .chip-toggle').forEach((b) => b.classList.remove('active'));
    $('editor-title').textContent = '添加自定义模型';
    $('editor-subtitle').textContent = '填写接口信息，保存后重启 WorkBuddy 生效';
    $('cancel-edit-btn').classList.add('hidden');
    $('save-btn-text').textContent = '保存模型';
    updateKeyVisibility(false);
    clearFetched();
    hideFormMessages();
    syncFormStates();
    renderModels();
  }

  function setFormValues(model) {
    const apiKey = typeof model.apiKey === 'string' ? model.apiKey : '';
    const reasoningEnabled = model.supportsReasoning === true
      || (model.supportsReasoning === undefined && !!model.reasoning && typeof model.reasoning === 'object');
    const r = (model.reasoning && typeof model.reasoning === 'object') ? model.reasoning : {};
    $('f-model-id').value = model.id || '';
    $('f-name').value = model.name || '';
    $('f-url').value = model.url || '';
    $('f-api-key').value = apiKey;
    $('f-no-auth').checked = !apiKey;
    $('f-tool-call').checked = !!model.supportsToolCall;
    $('f-images').checked = !!model.supportsImages;
    $('f-reasoning').checked = reasoningEnabled;
    $('f-custom-protocol').checked = !!model.useCustomProtocol;
    $('f-only-reasoning').checked = reasoningEnabled && !!model.onlyReasoning;
    $('f-can-disable').checked = r.canDisableThinking !== false;
    const effort = r.defaultEffort || r.effort || '';
    $('f-default-effort').value = EFFORTS.includes(effort) ? effort : '';
    const supported = Array.isArray(r.supportedEfforts) ? r.supportedEfforts : [];
    document.querySelectorAll('#effort-chips .chip-toggle').forEach((b) => {
      b.classList.toggle('active', supported.includes(b.dataset.effort));
    });
    $('f-max-input').value = model.maxInputTokens ? String(model.maxInputTokens) : '';
    $('f-max-output').value = model.maxOutputTokens ? String(model.maxOutputTokens) : '';
    $('f-default').checked = !!model.isDefault;
    updateKeyVisibility(false);
    clearFetched();
    hideFormMessages();
    syncFormStates();
  }

  function fillForm(model) {
    state.editingId = model.id;
    $('editor-title').textContent = '编辑模型';
    $('editor-subtitle').textContent = `正在编辑「${model.name || model.id}」· 保存后更新 models.json`;
    $('cancel-edit-btn').classList.remove('hidden');
    $('save-btn-text').textContent = '保存修改';
    setFormValues(model);
    renderModels();
  }

  function fillFormFromPaste(model) {
    resetForm();
    state.editingId = null;
    setFormValues(model);
    $('f-default').checked = false;
    $('editor-title').textContent = '添加自定义模型';
    $('editor-subtitle').textContent = '来自粘贴 · 请确认模型 ID 与配置后保存';
    $('cancel-edit-btn').classList.add('hidden');
    $('save-btn-text').textContent = '保存模型';
    renderModels();
    scrollEditorIntoView();
  }

  function scrollEditorIntoView() {
    const panel = $('editor-panel');
    const rect = panel.getBoundingClientRect();
    if (rect.top < 0 || rect.top > window.innerHeight * 0.55 || window.innerWidth <= 1040) {
      panel.scrollIntoView({ behavior: 'smooth', block: 'start' });
    }
  }

  function collectForm() {
    const noAuth = checked('f-no-auth');
    const supportsReasoning = checked('f-reasoning');
    const reasoning = {};
    if (supportsReasoning) {
      const defEffort = val('f-default-effort');
      if (defEffort) reasoning.defaultEffort = defEffort;
      const supported = Array.from(document.querySelectorAll('#effort-chips .chip-toggle.active'))
        .map((b) => b.dataset.effort)
        .filter((e) => EFFORTS.includes(e));
      if (supported.length) reasoning.supportedEfforts = supported;
      reasoning.canDisableThinking = checked('f-can-disable');
    }
    const payload = {
      id: val('f-model-id').trim(),
      name: val('f-name').trim(),
      url: val('f-url').trim(),
      apiKey: noAuth ? '' : val('f-api-key'),
      authMode: noAuth ? 'none' : 'apiKey',
      supportsToolCall: checked('f-tool-call'),
      supportsImages: checked('f-images'),
      supportsReasoning,
      onlyReasoning: supportsReasoning && checked('f-only-reasoning'),
      useCustomProtocol: checked('f-custom-protocol'),
      isDefault: checked('f-default'),
    };
    if (supportsReasoning) payload.reasoning = reasoning;
    const maxIn = val('f-max-input').trim();
    const maxOut = val('f-max-output').trim();
    if (maxIn) payload.maxInputTokens = maxIn;
    if (maxOut) payload.maxOutputTokens = maxOut;
    return payload;
  }

  function validateForm() {
    clearInvalidFields();
    const payload = collectForm();
    const invalid = [];
    if (!payload.id) {
      invalid.push(['f-model-id', '请填写模型 ID']);
    }
    if (!payload.url) {
      invalid.push(['f-url', '请填写接口地址（Endpoint）']);
    } else {
      try {
        const u = new URL(payload.url);
        if (u.protocol !== 'http:' && u.protocol !== 'https:') {
          invalid.push(['f-url', '接口地址仅支持 http:// 或 https://']);
        }
      } catch (err) {
        invalid.push(['f-url', '接口地址格式不合法，请填写完整 URL']);
      }
    }
    if (!checked('f-no-auth')) {
      if (!payload.apiKey.trim()) {
        invalid.push(['f-api-key', '请填写 API Key（如接口无需鉴权，请勾选“该接口无需 API Key”）']);
      }
    }
    [['f-max-input', '最大输入 Tokens'], ['f-max-output', '最大输出 Tokens']].forEach(([id, label]) => {
      const raw = val(id).trim();
      if (!raw) return;
      if (!/^\d+$/.test(raw) || Number(raw) <= 0) {
        invalid.push([id, `${label} 必须是正整数`]);
      }
    });
    for (const [id] of invalid) setFieldInvalid(id, true);
    if (invalid.length) {
      return { ok: false, error: invalid[0][1], focusId: invalid[0][0] };
    }
    return { ok: true, payload };
  }

  async function saveModel() {
    const v = validateForm();
    if (!v.ok) {
      showFormError(v.error, v.focusId);
      return;
    }
    const box = $('form-error');
    box.classList.add('hidden');
    box.innerHTML = '';
    const btn = $('save-btn');
    btn.disabled = true;
    $('save-btn-text').textContent = '保存中…';
    try {
      const data = await request('/api/models', {
        method: 'POST',
        body: { model: v.payload, previousId: state.editingId || null },
      });
      const saved = data.saved || {};
      applyState(data);
      toast(saved.isDefault
        ? `模型「${saved.name || saved.id}」已保存并设为默认，重启 WorkBuddy 后生效`
        : `模型「${saved.name || saved.id}」已保存到 models.json`, 'success');
      resetForm();
      if (saved.isDefault) nudgeRestart();
      scheduleLogRefresh();
    } catch (err) {
      showFormError(err.message);
      toast(err.message, 'error');
    } finally {
      btn.disabled = false;
      $('save-btn-text').textContent = state.editingId ? '保存修改' : '保存模型';
    }
  }

  async function testCurrentForm() {
    const v = validateForm();
    if (!v.ok) {
      showFormError(v.error, v.focusId);
      return;
    }
    $('form-error').classList.add('hidden');
    const btn = $('test-btn');
    btn.disabled = true;
    $('test-btn-text').textContent = '测试中…';
    showTestResult('loading', '正在连接模型服务…', '向接口发送一条极短测试消息，最长等待 30 秒');
    try {
      const res = await request('/api/test-model', { method: 'POST', body: { model: v.payload } });
      if (res.ok) {
        const parts = [];
        if (res.latencyMs != null) parts.push(`${res.latencyMs} ms`);
        if (res.httpStatus) parts.push(`HTTP ${res.httpStatus}`);
        if (res.preview) parts.push(`模型响应：${res.preview}`);
        showTestResult('ok', '连接成功', parts.join(' · ') || '模型服务已正常响应');
        toast('连接测试成功', 'success');
      } else {
        showTestResult('error', '连接失败', res.error || '未知错误');
        toast(`连接失败：${res.error || '未知错误'}`, 'error');
      }
    } catch (err) {
      showTestResult('error', '测试请求失败', err.message);
      toast(err.message, 'error');
    } finally {
      btn.disabled = false;
      $('test-btn-text').textContent = '测试当前配置';
    }
  }

  function renderFetchedModels() {
    const models = state.fetched;
    const select = $('fetched-models');
    const searchWrap = $('fetched-search-wrap');
    const searchInput = $('fetched-search');
    const clearBtn = $('clear-fetched-search');
    const selectWrap = $('fetched-select-wrap');
    const info = $('fetched-search-info');
    const query = state.fetchedSearch.trim();
    const visible = filterFetchedModels(models, state.fetchedSearch);

    if (searchInput.value !== state.fetchedSearch) searchInput.value = state.fetchedSearch;
    searchWrap.classList.toggle('hidden', models.length <= 1);
    clearBtn.classList.toggle('hidden', state.fetchedSearch.length === 0);
    selectWrap.classList.toggle('hidden', models.length === 0);

    if (!models.length) {
      select.innerHTML = '';
      select.disabled = false;
      info.textContent = '';
      info.classList.remove('empty');
      return;
    }

    const placeholder = query
      ? (visible.length ? `请选择模型（找到 ${visible.length} / ${models.length} 个）` : '没有找到匹配的模型')
      : `请选择模型（共 ${models.length} 个）`;
    select.innerHTML = `<option value="">${esc(placeholder)}</option>`
      + visible.map((id) => `<option value="${esc(id)}">${esc(id)}</option>`).join('');
    select.disabled = !!query && !visible.length;
    select.value = state.fetchedSelected && visible.includes(state.fetchedSelected) ? state.fetchedSelected : '';

    if (query) {
      info.textContent = visible.length
        ? `找到 ${visible.length} / ${models.length} 个模型`
        : `没有模型 ID 匹配「${query}」，换个关键词试试`;
      info.classList.toggle('empty', !visible.length);
    } else {
      info.textContent = '';
      info.classList.remove('empty');
    }
  }

  function applyFetchedSelection() {
    const select = $('fetched-models');
    const v = select.value;
    state.fetchedSelected = v;
    if (!v) return;
    $('f-model-id').value = v;
    setFieldInvalid('f-model-id', false);
    if (!$('f-name').value.trim()) $('f-name').value = v;
    const status = $('fetch-status');
    status.textContent = `已选择模型：${v}`;
    status.className = 'fetch-status ok';
  }

  async function fetchModels() {
    const url = val('f-url').trim();
    const noAuth = checked('f-no-auth');
    const apiKey = noAuth ? '' : val('f-api-key');
    if (!url) {
      showFormError('请先填写接口地址（Endpoint），再获取模型列表', 'f-url');
      return;
    }
    try {
      const u = new URL(url);
      if (u.protocol !== 'http:' && u.protocol !== 'https:') throw new Error('bad protocol');
    } catch (err) {
      setFieldInvalid('f-url', true);
      showFormError('接口地址格式不合法，请填写完整 URL', 'f-url');
      return;
    }
    if (!noAuth && !apiKey.trim()) {
      setFieldInvalid('f-api-key', true);
      showFormError('请先填写 API Key，或勾选“该接口无需 API Key”', 'f-api-key');
      return;
    }
    $('form-error').classList.add('hidden');
    clearInvalidFields();
    const btn = $('fetch-models-btn');
    btn.disabled = true;
    $('fetch-btn-text').textContent = '获取中…';
    const svg = btn.querySelector('svg');
    if (svg) svg.classList.add('spin');
    const status = $('fetch-status');
    status.textContent = '正在请求模型列表…';
    status.className = 'fetch-status';
    status.title = '';
    try {
      const res = await request('/api/fetch-models', {
        method: 'POST',
        body: { url, apiKey: noAuth ? '' : apiKey.trim() },
      });
      const models = Array.isArray(res.models) ? res.models : [];
      state.fetched = models;
      state.fetchedSelected = '';
      state.fetchedSearch = '';
      $('fetched-search').value = '';
      renderFetchedModels();
      status.textContent = `已获取 ${models.length} 个模型`;
      status.className = 'fetch-status ok';
      status.title = `来源：${res.source || ''}`;
      if (models.length === 1) {
        state.fetchedSelected = models[0];
        renderFetchedModels();
        applyFetchedSelection();
      } else if (!$('f-model-id').value.trim()) {
        $('f-model-id').focus();
      }
      toast(`成功获取 ${models.length} 个模型`, 'success');
    } catch (err) {
      state.fetched = [];
      state.fetchedSelected = '';
      state.fetchedSearch = '';
      $('fetched-search').value = '';
      renderFetchedModels();
      status.textContent = err.message;
      status.className = 'fetch-status error';
      toast(err.message, 'error');
    } finally {
      btn.disabled = false;
      $('fetch-btn-text').textContent = '获取模型列表';
      const svg2 = btn.querySelector('svg');
      if (svg2) svg2.classList.remove('spin');
    }
  }

  // ------------------------------------------------------------------ //
  // 重启流程
  // ------------------------------------------------------------------ //

  async function doRestart() {
    state.restarting = true;
    state.restartStage = 0;
    state.restartInfo = null;
    renderService();

    const timers = [
      setTimeout(() => {
        if (!state.restarting) return;
        state.restartStage = 1;
        renderRestartBox();
      }, 2200),
      setTimeout(() => {
        if (!state.restarting) return;
        state.restartStage = 2;
        renderRestartBox();
      }, 5500),
    ];
    state.restartTimers = timers;

    try {
      const res = await request('/api/service/restart', { method: 'POST', body: {} });
      state.restartInfo = res;
      if (res.ok) {
        toast(res.logFound ? 'WorkBuddy 已重启，模型配置加载成功' : 'WorkBuddy 已重启，请在日志中确认模型加载', res.logFound ? 'success' : 'info');
      } else {
        toast(`重启未完成：${res.error || '请查看状态与日志'}`, 'error');
      }
    } catch (err) {
      state.restartInfo = { ok: false, error: err.message };
      toast(`重启请求失败：${err.message}`, 'error');
    } finally {
      timers.forEach(clearTimeout);
      state.restartTimers = [];
      state.restarting = false;
      try {
        const data = await request('/api/state');
        applyState(data);
      } catch (err) {
        renderService();
      }
      await loadLogs(true);
      renderRestartBox();
    }
  }

  // ------------------------------------------------------------------ //
  // 日志
  // ------------------------------------------------------------------ //

  function renderLogs() {
    const el = $('log-list');
    if (!state.logs.length) {
      el.innerHTML = '<div class="log-empty">暂无相关的模型加载日志，重启 WorkBuddy 后会在这里显示加载结果。</div>';
      return;
    }
    el.innerHTML = state.logs.map((entry) => {
      const level = ['warn', 'error'].includes(entry.level) ? entry.level : 'info';
      return `<div class="log-line level-${level}">
        <span class="log-time" title="${esc(entry.timestamp || '')}">${esc(formatLogTime(entry.timestamp))}</span>
        <span class="log-dot"></span>
        <span class="log-msg">${esc(shortLogMessage(entry.message || ''))}</span>
      </div>`;
    }).join('');
    el.scrollTop = el.scrollHeight;
  }

  async function loadLogs(silent) {
    const btn = $('refresh-logs-btn');
    if (!silent) {
      btn.disabled = true;
      const svg = btn.querySelector('svg');
      if (svg) svg.classList.add('spin');
    }
    try {
      const res = await request('/api/logs?limit=40');
      state.logs = Array.isArray(res.logs) ? res.logs : [];
      renderLogs();
      if (res.logPath) {
        $('log-path').textContent = shortHomePath(res.logPath);
        $('log-path').title = res.logPath;
      }
    } catch (err) {
      if (!silent) toast(`加载日志失败：${err.message}`, 'error');
    } finally {
      if (!silent) {
        btn.disabled = false;
        const svg = btn.querySelector('svg');
        if (svg) svg.classList.remove('spin');
      }
    }
  }

  // ------------------------------------------------------------------ //
  // WorkBuddy 对话与项目
  // ------------------------------------------------------------------ //

  const WB_STATUS_LABELS = {
    active: '活跃',
    completed: '已完成',
    error: '出错',
    failed: '失败',
    terminated: '已终止',
    pending: '等待中',
    paused: '已暂停',
    working: '运行中',
    streaming: '运行中',
    planning: '规划中',
  };

  function formatWbTime(ms) {
    const num = Number(ms);
    if (!Number.isFinite(num) || num <= 0) return '';
    const date = new Date(num);
    if (Number.isNaN(date.getTime())) return '';
    const pad = (n) => String(n).padStart(2, '0');
    const now = new Date();
    const year = date.getFullYear() === now.getFullYear() ? '' : `${date.getFullYear()}-`;
    return `${year}${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
  }

  function filterWbItems(items, query, getFields) {
    const terms = String(query || '').trim().toLowerCase().split(/\s+/).filter(Boolean);
    if (!terms.length) return items;
    return items.filter((item) => {
      const haystack = getFields(item)
        .filter((v) => v != null && v !== '')
        .join(' ')
        .toLowerCase();
      return terms.every((term) => haystack.includes(term));
    });
  }

  function setWbNotice(kind, message) {
    const el = $('wb-notice');
    if (!el) return;
    if (!message) {
      el.className = 'wb-notice hidden';
      el.innerHTML = '';
      return;
    }
    el.className = `wb-notice${kind === 'error' ? ' error' : kind === 'warn' ? ' warn' : ''}`;
    el.innerHTML = `${icon(kind === 'info' ? 'info' : 'alert')}<div>${esc(message)}</div>`;
  }

  function applyWbState(data) {
    state.wb = data || null;
    const dbPath = (data && data.dbPath) || '';
    const dbEl = $('wb-db-path');
    if (dbEl) {
      dbEl.textContent = dbPath ? shortHomePath(dbPath) : '—';
      dbEl.title = dbPath;
    }
    const backupNote = $('wb-backup-note');
    if (backupNote) {
      const max = (data && data.maxBackups) || 10;
      if (data && data.latestBackup) {
        backupNote.textContent = `最近备份 ${data.latestBackup.name} · 保留 ${data.backupCount || 0}/${max} 份`;
      } else {
        backupNote.textContent = `删除前自动备份 · 保留最近 ${max} 份`;
      }
      backupNote.title = (data && data.backupDir) || '';
    }
    if (data && data.available === false) {
      setWbNotice('error', data.error || '未找到 WorkBuddy 数据库');
    } else if (data && data.error) {
      setWbNotice('warn', data.error);
    } else {
      setWbNotice('', '');
    }
    renderWb();
  }

  function renderWb() {
    renderWbConversations();
    renderWbSpaces();
  }

  function renderWbConversations() {
    const countEl = $('wb-conv-count');
    const listEl = $('wb-conv-list');
    const clearBtn = $('clear-wb-conv-search');
    if (!countEl || !listEl) return;
    const data = state.wb;
    const query = state.wbConvSearch.trim();
    if (clearBtn) clearBtn.classList.toggle('hidden', !query);
    if (!data || !data.available) {
      const msg = (data && data.error) || '未找到 WorkBuddy 数据库';
      countEl.textContent = '—';
      listEl.innerHTML = `<div class="wb-empty">${icon('alert')}<strong>无法读取对话</strong><p>${esc(msg)}</p>
        <button type="button" class="btn btn-outline btn-sm" data-wb-action="refresh">${icon('refresh')}重试</button></div>`;
      return;
    }

    const conversations = Array.isArray(data.conversations) ? data.conversations : [];
    const visible = filterWbItems(conversations, query, (c) => [
      c.title, c.id, c.spaceName, c.cwd, c.status, c.origin, c.transport, WB_STATUS_LABELS[c.status] || '',
    ]);
    const counts = data.counts || {};
    const localCount = counts.localConversations != null
      ? counts.localConversations
      : conversations.filter((c) => c.transport === 'local').length;
    const cloudCount = counts.cloudConversations != null
      ? counts.cloudConversations
      : conversations.length - localCount;
    countEl.textContent = query
      ? `显示 ${visible.length} / ${conversations.length} 条`
      : `共 ${conversations.length} 条 · 本地 ${localCount} / 云端 ${cloudCount}`;

    if (!conversations.length) {
      listEl.innerHTML = `<div class="wb-empty">${icon('chat')}<strong>还没有对话</strong><p>WorkBuddy 中新建的本地对话会显示在这里。</p></div>`;
      return;
    }
    if (!visible.length) {
      listEl.innerHTML = `<div class="wb-empty">${icon('search')}<strong>没有找到匹配的对话</strong><p>没有标题、ID、项目或目录包含「${esc(query)}」的对话。</p>
        <button type="button" class="btn btn-outline btn-sm" data-wb-action="clear-conv-search">${icon('x')}清空搜索</button></div>`;
      return;
    }

    listEl.innerHTML = visible.map((c) => {
      const isLocal = c.transport === 'local';
      const title = c.title || '未命名对话';
      const statusLabel = WB_STATUS_LABELS[c.status] || c.status || '';
      const time = formatWbTime(c.lastActivityAt || c.updatedAt || c.createdAt);
      const isBusy = !!(state.wbBusy && state.wbBusy.kind === 'conv' && state.wbBusy.id === c.id);
      const disabled = state.wbBusy ? ' disabled' : '';
      let actionHtml;
      if (c.deletable) {
        actionHtml = `<button type="button" class="btn btn-xs btn-danger-ghost wb-del-btn" data-wb-action="delete-conv" data-id="${esc(c.id)}"${disabled}>${icon('trash')}${isBusy ? '删除中…' : '删除'}</button>`;
      } else {
        const reason = c.readOnlyReason === 'running'
          ? '运行中，请先停止'
          : c.readOnlyReason === 'cloud'
            ? '云端对话由云端保存，仅展示'
            : '只读';
        const label = c.readOnlyReason === 'running' ? '运行中只读' : c.readOnlyReason === 'cloud' ? '云端只读' : '只读';
        actionHtml = `<span class="wb-readonly" title="${esc(reason)}">${icon('shield')}${label}</span>`;
      }
      const tags = [
        c.running ? '<span class="wb-tag running">运行中</span>' : '',
        !isLocal ? '<span class="wb-tag cloud">云端</span>' : '',
        c.unread ? '<span class="wb-tag unread">未读</span>' : '',
      ].join('');
      const metaParts = [];
      if (statusLabel) metaParts.push(`<span>${esc(statusLabel)}</span>`);
      if (c.spaceName) metaParts.push(`<span title="所属项目：${esc(c.spaceName)}">${icon('folder')}<span class="wb-meta-text">${esc(c.spaceName)}</span></span>`);
      if (c.cwd) metaParts.push(`<span title="${esc(c.cwd)}">${icon('folder')}<span class="wb-path">${esc(shortHomePath(c.cwd))}</span></span>`);
      const outputCount = Number(c.outputFileCount) || 0;
      if (outputCount > 0) metaParts.push(`<span title="可随本对话删除的独占产出文件（位于允许工作区内，勾选后删除）">${icon('folder')}<span class="wb-meta-text">独占产出 ${outputCount}</span></span>`);
      if (time) metaParts.push(`<span>${icon('clock')}<span>${esc(time)}</span></span>`);
      return `<article class="wb-item${c.deletable ? '' : ' is-readonly'}" data-conv-id="${esc(c.id)}">
        <div class="wb-item-icon${isLocal ? '' : ' cloud'}">${icon(isLocal ? 'chat' : 'cloud')}</div>
        <div class="wb-item-main">
          <div class="wb-item-title-row">
            <span class="wb-item-title" title="${esc(title)}">${esc(title)}</span>
            ${tags}
          </div>
          <div class="wb-item-meta">${metaParts.join('')}</div>
          <code class="wb-item-id" title="${esc(c.id)}">${esc(c.id)}</code>
        </div>
        <div class="wb-item-actions">${actionHtml}</div>
      </article>`;
    }).join('');
  }

  function renderWbSpaces() {
    const countEl = $('wb-space-count');
    const listEl = $('wb-space-list');
    const clearBtn = $('clear-wb-space-search');
    if (!countEl || !listEl) return;
    const data = state.wb;
    const query = state.wbSpaceSearch.trim();
    if (clearBtn) clearBtn.classList.toggle('hidden', !query);
    if (!data || !data.available) {
      const msg = (data && data.error) || '未找到 WorkBuddy 数据库';
      countEl.textContent = '—';
      listEl.innerHTML = `<div class="wb-empty">${icon('alert')}<strong>无法读取项目</strong><p>${esc(msg)}</p>
        <button type="button" class="btn btn-outline btn-sm" data-wb-action="refresh">${icon('refresh')}重试</button></div>`;
      return;
    }

    const spaces = Array.isArray(data.spaces) ? data.spaces : [];
    const visible = filterWbItems(spaces, query, (s) => [
      s.name, s.id, s.folderPath, s.createFolderPath, s.primaryFolderPath,
    ]);
    countEl.textContent = query
      ? `显示 ${visible.length} / ${spaces.length} 个`
      : `共 ${spaces.length} 个`;

    if (!spaces.length) {
      listEl.innerHTML = `<div class="wb-empty">${icon('folder')}<strong>还没有项目</strong><p>WorkBuddy 中创建的项目 / 分组会显示在这里。</p></div>`;
      return;
    }
    if (!visible.length) {
      listEl.innerHTML = `<div class="wb-empty">${icon('search')}<strong>没有找到匹配的项目</strong><p>没有名称、ID 或目录包含「${esc(query)}」的项目。</p>
        <button type="button" class="btn btn-outline btn-sm" data-wb-action="clear-space-search">${icon('x')}清空搜索</button></div>`;
      return;
    }

    listEl.innerHTML = visible.map((s) => {
      const name = s.name || '未命名项目';
      const folder = s.folderPath || s.createFolderPath || s.primaryFolderPath || '';
      const count = Number(s.conversationCount) || 0;
      const isBusy = !!(state.wbBusy && state.wbBusy.kind === 'space' && state.wbBusy.id === s.id);
      const disabled = state.wbBusy ? ' disabled' : '';
      return `<article class="wb-item" data-space-id="${esc(s.id)}">
        <div class="wb-item-icon folder">${icon('folder')}</div>
        <div class="wb-item-main">
          <div class="wb-item-title-row">
            <span class="wb-item-title" title="${esc(name)}">${esc(name)}</span>
            <span class="wb-tag count">${count} 条对话</span>
            ${(Number(s.outputFileCount) || 0) > 0 ? `<span class="wb-tag count" title="组内可见对话的独占产出文件预览">产出 ${Number(s.outputFileCount)}</span>` : ''}
            ${s.pinned ? '<span class="wb-tag pin">置顶</span>' : ''}
          </div>
          <div class="wb-item-meta">
            ${folder
              ? `<span title="${esc(folder)}">${icon('folder')}<span class="wb-path">${esc(shortHomePath(folder))}</span></span>`
              : '<span>未设置目录</span>'}
          </div>
          <code class="wb-item-id" title="${esc(s.id)}">${esc(s.id)}</code>
        </div>
        <div class="wb-item-actions">
          <button type="button" class="btn btn-xs btn-danger-ghost wb-del-btn" data-wb-action="delete-space" data-id="${esc(s.id)}"${disabled}>${icon('trash')}${isBusy ? '处理中…' : '删除'}</button>
        </div>
      </article>`;
    }).join('');
  }

  async function loadWorkbuddy(silent) {
    if (state.wbLoading) return;
    state.wbLoading = true;
    const btn = $('wb-refresh-btn');
    if (btn) {
      btn.disabled = true;
      const svg = btn.querySelector('svg');
      if (svg) svg.classList.add('spin');
    }
    try {
      const data = await request('/api/workbuddy');
      applyWbState(data);
      if (!silent) {
        if (data && data.available === false) {
          toast(data.error || '未找到 WorkBuddy 数据库', 'error');
        } else {
          toast('已刷新 WorkBuddy 对话与项目', 'success');
        }
      }
    } catch (err) {
      if (!state.wb) {
        $('wb-conv-count').textContent = '读取失败';
        $('wb-space-count').textContent = '读取失败';
        const fail = `<div class="wb-empty">${icon('alert')}<strong>无法读取 WorkBuddy 数据</strong><p>${esc(err.message)}</p>
          <button type="button" class="btn btn-outline btn-sm" data-wb-action="refresh">${icon('refresh')}重试</button></div>`;
        $('wb-conv-list').innerHTML = fail;
        $('wb-space-list').innerHTML = fail;
      }
      setWbNotice('error', err.message);
      if (!silent) toast(err.message, 'error');
    } finally {
      state.wbLoading = false;
      if (btn) {
        btn.disabled = false;
        const svg = btn.querySelector('svg');
        if (svg) svg.classList.remove('spin');
      }
    }
  }

  function setWbConvSearch(value) {
    state.wbConvSearch = String(value || '');
    const input = $('wb-conv-search');
    if (input && input.value !== state.wbConvSearch) input.value = state.wbConvSearch;
    renderWbConversations();
  }

  function setWbSpaceSearch(value) {
    state.wbSpaceSearch = String(value || '');
    const input = $('wb-space-search');
    if (input && input.value !== state.wbSpaceSearch) input.value = state.wbSpaceSearch;
    renderWbSpaces();
  }

  function refreshWbAfterError(err) {
    if (err && (err.status === 404 || err.status === 409)) loadWorkbuddy(true);
  }

  function wbOutputFilesDetails(files, truncated) {
    const list = Array.isArray(files) ? files : [];
    if (!list.length) return '';
    const items = list.map((p) => `<li><code title="${esc(p)}">${esc(shortHomePath(p))}</code></li>`).join('');
    return `<details class="wb-confirm-files">
      <summary>查看将删除的产出文件（${list.length}${truncated ? '+' : ''} 个）</summary>
      <ul>${items}</ul>
      ${truncated ? '<small>仅预览前 30 个文件，实际按服务端计算的可安全删除清单执行。</small>' : ''}
    </details>`;
  }

  function wbCleanupToastDetail(deleted) {
    const c = (deleted && deleted.cleanup) || {};
    const parts = [];
    if (c.filesRemoved) parts.push(`清理本地文件/目录 ${c.filesRemoved} 项`);
    if (c.outputFilesRemoved) parts.push(`其中产出文件 ${c.outputFilesRemoved} 个`);
    if (c.prunedProjectDirs) parts.push(`清理空记录目录 ${c.prunedProjectDirs} 个`);
    const errCount = Array.isArray(c.errors) ? c.errors.length : 0;
    if (errCount) parts.push(`${errCount} 项清理失败`);
    return parts.join('，');
  }

  function reportWbCleanupErrors(deleted, prefix) {
    const errors = (deleted && deleted.cleanup && deleted.cleanup.errors) || [];
    if (!Array.isArray(errors) || !errors.length) return;
    const first = errors[0];
    const msg = first && first.error ? `${first.path || ''}：${first.error}` : '请检查服务日志与目录权限';
    setWbNotice('warn', `${prefix}，但有 ${errors.length} 项磁盘清理未完成：${msg}`);
  }

  function openWbDeleteConvConfirm(conv) {
    const title = conv.title || '未命名对话';
    const outputCount = Number(conv.outputFileCount) || 0;
    const outputCheck = outputCount > 0 ? `
      <label class="wb-confirm-check" for="wb-delete-outputs">
        <input type="checkbox" id="wb-delete-outputs">
        <span>
          <strong>同时删除该对话的产出文件（${outputCount} 个）</strong>
          <small>默认不勾选，仅清理本对话专属记录。勾选后还会删除 artifact-index 中<strong>仅被本对话引用</strong>、位于允许工作区内且不在隐藏目录中的普通文件；共享文件、隐藏目录/文件（如 <code>.workbuddy</code>）、符号链接及工作区外文件始终保留。产出文件删除后不可恢复。</small>
        </span>
      </label>
      ${wbOutputFilesDetails(conv.outputFiles, conv.outputFilesTruncated)}` : `
      <p class="wb-confirm-note">未在 artifact-index 找到仅属于本对话、位于允许工作区内且可安全删除的独占产出文件；本次只清理对话专属记录。</p>`;
    openConfirm({
      title: '删除这个对话？',
      tone: 'danger',
      danger: true,
      iconName: 'trash',
      confirmLabel: '删除对话并清理文件',
      wide: true,
      body: `<p>将从 WorkBuddy 的本地对话列表中删除 <strong>「${esc(title)}」</strong>（<code>${esc(conv.id)}</code>）。</p>
        <ul>
          <li>对本地数据库中的对话做<strong>软删除</strong>（标记为已删除并从列表隐藏），同时<strong>同步清理磁盘上的对应文件</strong>：聊天记录 <code>projects/&lt;slug&gt;/&lt;id&gt;.jsonl</code>、会话目录、artifact-index / changes-index / changes-detail / plans、任务与文件历史、会话工作区状态及空间对话历史，并清理变空的记录目录。</li>
          <li>删除前会自动备份数据库；任一磁盘清理或数据库写入失败都会取消本次删除并尽量恢复文件。</li>
          <li>若 WorkBuddy 界面没有立即更新，请重启 WorkBuddy 或刷新界面。</li>
        </ul>
        ${outputCheck}`,
      onConfirm: async () => {
        const outChk = $('wb-delete-outputs');
        const deleteOutputFiles = !!(outChk && outChk.checked);
        state.wbBusy = { kind: 'conv', id: conv.id };
        renderWb();
        try {
          const data = await request('/api/workbuddy/conversations/delete', {
            method: 'POST',
            body: { id: conv.id, deleteOutputFiles },
          });
          state.wbBusy = null;
          applyWbState(data);
          const d = data.deleted || {};
          const parts = [];
          const cleanupDetail = wbCleanupToastDetail(d);
          if (cleanupDetail) parts.push(cleanupDetail);
          const backupName = data.backup && data.backup.name;
          if (backupName) parts.push(`数据库已备份为 ${backupName}`);
          const hasErrors = !!(d.cleanup && Array.isArray(d.cleanup.errors) && d.cleanup.errors.length);
          toast(`已删除对话「${title}」${parts.length ? '，' + parts.join('，') : ''}`, hasErrors ? 'info' : 'success');
          reportWbCleanupErrors(d, `对话「${title}」已从数据库删除`);
        } catch (err) {
          state.wbBusy = null;
          renderWb();
          setWbNotice('error', err.message);
          toast(err.message, 'error');
          refreshWbAfterError(err);
        }
      },
    });
  }

  function openWbDeleteSpaceConfirm(space) {
    const name = space.name || '未命名项目';
    const count = Number(space.conversationCount) || 0;
    const folder = space.folderPath || '';
    const folderCanDelete = !!space.folderDeletable;
    const folderReason = space.folderDeleteReason || '项目文件夹不可安全删除';
    const outputCount = Number(space.outputFileCount) || 0;
    const convCheckHtml = count > 0 ? `
      <label class="wb-confirm-check" for="wb-delete-convs">
        <input type="checkbox" id="wb-delete-convs">
        <span>
          <strong>同时删除该分组下的所有对话（${count} 条）</strong>
          <small>默认不勾选：只移除分组，这 ${count} 条对话会保留在“全部任务”中并解除绑定。勾选后将对这 ${count} 条本地对话做软删除，并同步清理它们各自的聊天记录、计划、任务、文件历史等磁盘文件；如其中有对话正在运行，会中止本次删除并提示先停止。</small>
        </span>
      </label>` : '';
    const outputCheckHtml = count > 0 ? (outputCount > 0 ? `
      <label class="wb-confirm-check is-disabled" for="wb-delete-space-outputs">
        <input type="checkbox" id="wb-delete-space-outputs" disabled>
        <span>
          <strong>同时删除这些对话的产出文件（${outputCount} 个）</strong>
          <small>需先勾选“同时删除该分组下的所有对话”。只删除组内对话独占、位于允许工作区内且不在隐藏目录中的普通文件；共享文件、隐藏目录/文件（如 <code>.workbuddy</code>）、符号链接及工作区外文件始终保留。若同时删除项目文件夹，文件夹内的产出会随文件夹一并删除。</small>
        </span>
      </label>
      ${wbOutputFilesDetails(space.outputFiles, space.outputFilesTruncated)}` : `
      <p class="wb-confirm-note">未在该分组对话的 artifact-index 找到可安全删除的独占产出文件。</p>`) : '';
    const folderCheckHtml = folder ? `
      <label class="wb-confirm-check${folderCanDelete ? '' : ' is-disabled'}" for="wb-delete-folder">
        <input type="checkbox" id="wb-delete-folder"${folderCanDelete ? ' checked' : ' disabled'}>
        <span>
          <strong>同时删除磁盘上的项目文件夹</strong>
          <small>${folderCanDelete
            ? `将永久删除 <code>${esc(shortHomePath(folder))}</code> 及其中全部文件（包括源码、数据、配置与产出）。若项目下有对话正在运行，会保留文件夹。`
            : `已跳过：${esc(folderReason)}`}</small>
        </span>
      </label>` : '';
    openConfirm({
      title: '移除这个项目（分组）？',
      tone: 'danger',
      danger: true,
      iconName: 'trash',
      confirmLabel: '移除项目并清理文件',
      wide: true,
      body: `<p>将从 WorkBuddy 中移除项目 / 分组 <strong>「${esc(name)}」</strong>（<code>${esc(space.id)}</code>）。</p>
        ${folder ? `<p style="margin-top:6px">项目目录：<code>${esc(shortHomePath(folder))}</code></p>` : ''}
        <ul>
          <li>对项目/分组记录做<strong>软删除</strong>，并清理 <code>space-history/spaces/&lt;id&gt;.json</code>。</li>
          <li>磁盘上的项目文件夹仅在勾选下方选项且通过安全校验时删除；涉及运行中对话、符号链接、工作区外或其他活跃项目目录重叠时会保留。</li>
          <li>删除前会自动备份数据库；任一磁盘清理或数据库写入失败都会取消本次删除并尽量恢复文件。</li>
          <li>若 WorkBuddy 界面没有立即更新，请重启 WorkBuddy 或刷新界面。</li>
        </ul>
        ${convCheckHtml}${outputCheckHtml}${folderCheckHtml}`,
      onConfirm: async () => {
        const chk = $('wb-delete-convs');
        const deleteConversations = !!(chk && chk.checked);
        const outChk = $('wb-delete-space-outputs');
        const deleteOutputFiles = deleteConversations && !!(outChk && outChk.checked);
        const folderChk = $('wb-delete-folder');
        const deleteProjectFolder = !!(folderChk && folderChk.checked);
        state.wbBusy = { kind: 'space', id: space.id };
        renderWb();
        try {
          const data = await request('/api/workbuddy/spaces/delete', {
            method: 'POST',
            body: { id: space.id, deleteConversations, deleteOutputFiles, deleteProjectFolder },
          });
          state.wbBusy = null;
          applyWbState(data);
          const d = data.deleted || {};
          const parts = [];
          if (d.deleteConversations) {
            parts.push(`同时删除 ${d.deletedConversationCount || 0} 条对话`);
          } else if (d.unboundConversationCount) {
            parts.push(`保留并解绑 ${d.unboundConversationCount} 条对话`);
          }
          if (d.folderDeleted) {
            parts.push(`已删除项目文件夹 ${shortHomePath(d.folderPath || '')}`);
          } else if (d.folderPath) {
            const reason = d.folderDeleteReason && d.folderDeleteReason !== '未勾选删除项目文件夹'
              ? `（${d.folderDeleteReason}）` : '';
            parts.push(`保留项目文件夹${reason}`);
          }
          const cleanupDetail = wbCleanupToastDetail(d);
          if (cleanupDetail) parts.push(cleanupDetail);
          const backupName = data.backup && data.backup.name;
          if (backupName) parts.push(`数据库已备份为 ${backupName}`);
          const cleanupErrors = (d.cleanup && Array.isArray(d.cleanup.errors) && d.cleanup.errors.length) || 0;
          const folderFailed = !!d.folderPath && !d.folderDeleted && !folderCanDelete && deleteProjectFolder;
          toast(`已移除项目「${name}」${parts.length ? '，' + parts.join('，') : ''}`, cleanupErrors || folderFailed ? 'info' : 'success');
          reportWbCleanupErrors(d, `项目「${name}」已从数据库移除`);
        } catch (err) {
          state.wbBusy = null;
          renderWb();
          setWbNotice('error', err.message);
          toast(err.message, 'error');
          refreshWbAfterError(err);
        }
      },
    });
    const convChk = $('wb-delete-convs');
    const outChk = $('wb-delete-space-outputs');
    if (convChk && outChk) {
      const syncOutputs = () => {
        const enabled = convChk.checked;
        outChk.disabled = !enabled;
        if (!enabled) outChk.checked = false;
        const label = outChk.closest('.wb-confirm-check');
        if (label) label.classList.toggle('is-disabled', !enabled);
      };
      convChk.addEventListener('change', syncOutputs);
      syncOutputs();
    }
  }

  // ------------------------------------------------------------------ //
  // 确认弹窗
  // ------------------------------------------------------------------ //

  function openConfirm(opts) {
    const dialog = $('confirm-dialog');
    dialog.classList.toggle('modal-wide', !!opts.wide);
    $('confirm-title').textContent = opts.title || '确认操作';
    $('confirm-body').innerHTML = opts.body || '';
    $('confirm-ok').textContent = opts.confirmLabel || '确认';
    $('confirm-cancel').textContent = opts.cancelLabel || '取消';
    $('confirm-ok').className = `btn ${opts.danger ? 'btn-danger' : 'btn-primary'}`;
    const iconWrap = $('confirm-icon');
    iconWrap.className = `modal-icon ${opts.tone === 'info' ? 'info' : ''}${opts.danger ? ' danger' : ''}`;
    const iconName = opts.iconName || (opts.danger ? 'alert' : 'power');
    iconWrap.innerHTML = icon(iconName);
    state.confirmCallback = opts.onConfirm || null;
    if (dialog.open) dialog.close();
    dialog.showModal();
  }

  function closeConfirm() {
    const dialog = $('confirm-dialog');
    if (dialog.open) dialog.close();
  }

  // ------------------------------------------------------------------ //
  // 事件绑定
  // ------------------------------------------------------------------ //

  function bindEvents() {
    // 重启按钮
    $('restart-btn').addEventListener('click', () => {
      if (state.restarting) return;
      openConfirm({
        title: '重启 WorkBuddy？',
        tone: 'info',
        iconName: 'power',
        confirmLabel: '立即重启',
        body: `<p>将执行 <code>systemctl --user restart workbuddy.service</code>，WorkBuddy 会短暂中断并重新加载 <code>models.json</code>。</p>
          <ul>
            <li>正在运行的任务可能会中断，请先保存重要内容。</li>
            <li>重启通常需要几秒钟，完成后会自动校验模型配置的加载日志。</li>
          </ul>`,
        onConfirm: doRestart,
      });
    });

    // 模型列表事件委托
    $('models-list').addEventListener('click', async (e) => {
      const btn = e.target.closest('[data-action]');
      if (!btn) return;
      const action = btn.dataset.action;
      if (action === 'new') {
        resetForm();
        $('f-model-id').focus();
        return;
      }
      if (action === 'clear-search') {
        setSearch('');
        $('model-search').focus();
        return;
      }
      if (action === 'paste') {
        openPasteDialog();
        return;
      }
      const card = btn.closest('.model-card');
      const id = card ? card.dataset.id : '';
      const models = (state.data && state.data.models) || [];
      const model = models.find((m) => m.id === id);
      if (!model) return;
      if (action === 'edit') {
        fillForm(model);
        scrollEditorIntoView();
      } else if (action === 'default') {
        await setDefault(id);
      } else if (action === 'test') {
        await testCard(model);
      } else if (action === 'copy') {
        await copyModel(model);
      } else if (action === 'delete') {
        openDeleteConfirm(model);
      }
    });

    // 搜索 / 粘贴
    const onSearchChange = (e) => {
      state.search = e.target.value || '';
      renderModels();
    };
    $('model-search').addEventListener('input', onSearchChange);
    $('model-search').addEventListener('search', onSearchChange);
    $('clear-model-search').addEventListener('click', () => {
      setSearch('');
      $('model-search').focus();
    });
    $('paste-model-btn').addEventListener('click', openPasteDialog);

    // 新建 / 取消 / 清空
    $('new-model-btn').addEventListener('click', () => {
      resetForm();
      scrollEditorIntoView();
      $('f-model-id').focus({ preventScroll: true });
    });
    $('cancel-edit-btn').addEventListener('click', () => {
      resetForm();
      toast('已取消编辑', 'info');
    });
    $('reset-form-btn').addEventListener('click', () => {
      resetForm();
      $('f-model-id').focus({ preventScroll: true });
    });

    // 提交表单
    $('model-form').addEventListener('submit', (e) => {
      e.preventDefault();
      if (!$('save-btn').disabled) saveModel();
    });
    $('test-btn').addEventListener('click', () => {
      if (!$('test-btn').disabled) testCurrentForm();
    });

    // 表单联动
    $('f-reasoning').addEventListener('change', updateReasoningPanel);
    $('f-no-auth').addEventListener('change', updateNoAuthState);
    $('f-max-input').addEventListener('input', () => {
      updateTokenPresetActive('f-max-input');
      setFieldInvalid('f-max-input', false);
    });
    $('f-max-output').addEventListener('input', () => {
      updateTokenPresetActive('f-max-output');
      setFieldInvalid('f-max-output', false);
    });
    ['f-model-id', 'f-url', 'f-api-key'].forEach((id) => {
      $(id).addEventListener('input', () => setFieldInvalid(id, false));
    });
    $('toggle-key-btn').addEventListener('click', () => {
      updateKeyVisibility($('f-api-key').type === 'password');
    });

    // 推理强度 chips
    $('effort-chips').addEventListener('click', (e) => {
      const btn = e.target.closest('.chip-toggle');
      if (!btn) return;
      btn.classList.toggle('active');
    });

    // token 预设
    document.querySelectorAll('.preset-chips').forEach((group) => {
      group.addEventListener('click', (e) => {
        const btn = e.target.closest('.preset-chip');
        if (!btn) return;
        const target = $(group.dataset.target);
        if (!target) return;
        const value = btn.dataset.value;
        if (target.value.trim() === value) {
          target.value = '';
        } else {
          target.value = value;
        }
        updateTokenPresetActive(group.dataset.target);
        setFieldInvalid(group.dataset.target, false);
      });
    });

    // 获取模型列表
    $('fetch-models-btn').addEventListener('click', fetchModels);
    $('fetched-models').addEventListener('change', applyFetchedSelection);
    const onFetchedSearch = (e) => setFetchedSearch(e.target.value || '');
    $('fetched-search').addEventListener('input', onFetchedSearch);
    $('fetched-search').addEventListener('search', onFetchedSearch);
    $('clear-fetched-search').addEventListener('click', () => {
      setFetchedSearch('');
      $('fetched-search').focus();
    });

    // 日志刷新
    $('refresh-logs-btn').addEventListener('click', () => loadLogs(false));

    // WorkBuddy 对话与项目
    $('wb-refresh-btn').addEventListener('click', () => loadWorkbuddy(false));
    $('wb-conv-search').addEventListener('input', (e) => {
      state.wbConvSearch = e.target.value || '';
      renderWbConversations();
    });
    $('wb-conv-search').addEventListener('search', (e) => {
      state.wbConvSearch = e.target.value || '';
      renderWbConversations();
    });
    $('clear-wb-conv-search').addEventListener('click', () => {
      setWbConvSearch('');
      $('wb-conv-search').focus();
    });
    $('wb-space-search').addEventListener('input', (e) => {
      state.wbSpaceSearch = e.target.value || '';
      renderWbSpaces();
    });
    $('wb-space-search').addEventListener('search', (e) => {
      state.wbSpaceSearch = e.target.value || '';
      renderWbSpaces();
    });
    $('clear-wb-space-search').addEventListener('click', () => {
      setWbSpaceSearch('');
      $('wb-space-search').focus();
    });
    $('wb-panel').addEventListener('click', (e) => {
      const btn = e.target.closest('[data-wb-action]');
      if (!btn || btn.disabled) return;
      const action = btn.dataset.wbAction;
      if (action === 'refresh') {
        loadWorkbuddy(false);
        return;
      }
      if (action === 'clear-conv-search') {
        setWbConvSearch('');
        $('wb-conv-search').focus();
        return;
      }
      if (action === 'clear-space-search') {
        setWbSpaceSearch('');
        $('wb-space-search').focus();
        return;
      }
      if (state.wbBusy || !state.wb) return;
      const id = btn.dataset.id || '';
      if (action === 'delete-conv') {
        const conv = (state.wb.conversations || []).find((c) => c.id === id);
        if (!conv) return;
        if (!conv.deletable) {
          toast('该对话为只读状态，无法删除', 'info');
          return;
        }
        openWbDeleteConvConfirm(conv);
      } else if (action === 'delete-space') {
        const space = (state.wb.spaces || []).find((s) => s.id === id);
        if (space) openWbDeleteSpaceConfirm(space);
      }
    });

    // 粘贴 / 复制 JSON 弹窗
    $('paste-cancel').addEventListener('click', () => $('paste-dialog').close());
    $('paste-apply').addEventListener('click', applyPasteDialog);
    $('paste-text').addEventListener('input', hidePasteError);
    $('paste-text').addEventListener('keydown', (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') {
        e.preventDefault();
        applyPasteDialog();
      }
    });
    $('copy-dialog-close').addEventListener('click', () => $('copy-dialog').close());
    $('copy-select-btn').addEventListener('click', () => {
      const ta = $('copy-text');
      ta.focus();
      ta.select();
      let ok = false;
      try { ok = legacyCopyText(ta.value); } catch (err) { ok = false; }
      if (ok) {
        toast('已复制模型配置到剪贴板', 'success');
      } else {
        ta.focus();
        ta.select();
        toast('已全选文本，请按 Ctrl+C 复制', 'info');
      }
    });
    ['paste-dialog', 'copy-dialog'].forEach((id) => {
      const d = $(id);
      d.addEventListener('click', (e) => { if (e.target === d) d.close(); });
    });

    // 弹窗
    $('confirm-cancel').addEventListener('click', () => {
      state.confirmCallback = null;
      closeConfirm();
    });
    $('confirm-ok').addEventListener('click', () => {
      const cb = state.confirmCallback;
      state.confirmCallback = null;
      closeConfirm();
      if (cb) cb();
    });
    const dialog = $('confirm-dialog');
    dialog.addEventListener('cancel', () => {
      state.confirmCallback = null;
    });
    dialog.addEventListener('click', (e) => {
      if (e.target === dialog) {
        state.confirmCallback = null;
        closeConfirm();
      }
    });
  }

  // ------------------------------------------------------------------ //
  // 初始化
  // ------------------------------------------------------------------ //

  async function init() {
    // 在重启按钮中插入 spinner
    const restartBtn = $('restart-btn');
    restartBtn.insertAdjacentHTML('afterbegin', '<span id="restart-spinner" class="spinner hidden"></span>');

    bindEvents();
    resetForm();

    try {
      const data = await request('/api/state');
      applyState(data);
    } catch (err) {
      $('models-count').textContent = '无法连接本地服务';
      $('default-banner-name').textContent = '加载失败';
      $('models-list').innerHTML = `<div class="empty-state"><div class="empty-illustration">${icon('alert')}</div><strong>无法连接本地服务</strong><p>${esc(err.message)}</p></div>`;
      toast(err.message, 'error');
    }

    loadLogs(true);
    loadWorkbuddy(true);
    renderRestartBox();

    // 每秒刷新运行时长
    setInterval(updateUptime, 1000);

    // 定期同步服务状态
    setInterval(async () => {
      if (state.restarting || document.hidden) return;
      try {
        const res = await request('/api/service/status');
        if (state.data && res.service) {
          state.data.service = res.service;
          renderService();
        }
      } catch (err) {
        // 静默忽略轮询错误
      }
    }, 8000);
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
