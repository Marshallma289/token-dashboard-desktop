(() => {
  'use strict';

  const API_URL = '/api/dashboard';
  const EVENTS_URL = '/api/events';
  const HEALTH_URL = '/api/health';
  const HEALTH_REFRESH_MS = 15000;
  const DASHBOARD_REFRESH_MS = 30000;
  const DASHBOARD_TIMEOUT_MS = 20000;
  const $ = (selector, root = document) => root.querySelector(selector);
  const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));
  const cacheMetrics = window.CodexCacheMetrics;
  const pricingStatus = window.CodexPricingStatus;
  const nf = new Intl.NumberFormat('zh-CN');
  const compactNf = new Intl.NumberFormat('zh-CN', { notation: 'compact', maximumFractionDigits: 1 });
  const svgEscape = value => String(value == null ? '' : value).replace(/[&<>"']/g, ch => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch]));
  const htmlEscape = svgEscape;
  const palette = ['#6f9fe7', '#91b6f2', '#83c4b1', '#efb286', '#d98fa3', '#aa9ad9', '#71b8ca', '#dfc477', '#7e94b8', '#df9789', '#98c39f', '#c095b7'];
  document.body.classList.toggle('is-desktop', new URLSearchParams(window.location.search).get('desktop') === '1');

  const state = {
    range: '30',
    provider: 'all',
    sourceKind: 'all',
    workspace: 'all',
    model: 'all',
    data: null,
    loading: false,
    eventSource: null,
    requestId: 0,
    dashboardController: null,
    dashboardPromise: null,
    dashboardUrl: '',
    dashboardEventVersion: null,
    appliedEventVersion: null,
    dashboardFailed: false,
    renderedDashboardUrl: '',
    latestEventVersion: null,
    manualRefreshPromise: null,
    healthController: null,
    pollTimer: null,
    refreshListenersBound: false,
    refreshTimer: null,
    healthTimer: null,
    tablePage: 1,
    tablePageSize: 50,
    preferencesPromise: null,
    preferencesLoaded: false,
    costModeEdited: false,
    costModeSave: Promise.resolve(),
    theme: readTheme(),
    costMode: readCostMode(),
    customStartDate: '',
    customEndDate: ''
  };

  function readTheme() {
    try {
      const saved = localStorage.getItem('codex-token-theme');
      if (saved === 'light' || saved === 'dark') return saved;
    } catch (_) { /* localStorage may be unavailable in a locked-down browser */ }
    return window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
  }

  function readCostMode() {
    try { return localStorage.getItem('codex-token-cost-mode') === 'before' ? 'before' : 'after'; }
    catch (_) { return 'after'; }
  }

  function desktopBridge() {
    return window.pywebview && window.pywebview.api ? window.pywebview.api : null;
  }

  const updater = { initialized: false, pending: false, timer: null, status: { state: 'idle' } };
  const updateBusyStates = new Set(['checking', 'downloading', 'ready', 'installing']);

  function updateBridge() {
    const bridge = desktopBridge();
    return bridge && ['get_update_status', 'check_for_update', 'start_update'].every(name => typeof bridge[name] === 'function') ? bridge : null;
  }

  function renderUpdateStatus(status) {
    updater.status = status && typeof status === 'object' ? status : { state: 'error', message: '更新服务未返回有效状态，请重试。' };
    const current = updater.status;
    const busy = updateBusyStates.has(current.state) || updater.pending;
    const messages = {
      idle: '等待检查更新', checking: '正在检查更新…', available: '发现新版本，可以立即更新。',
      current: '当前已是最新版本。', downloading: '正在下载…', ready: '下载完成，正在准备安装…',
      installing: '正在安装，应用即将自动重启…', error: '更新失败，请检查网络后重试。',
      unsupported: '仅打包后的桌面程序支持自动安装更新。'
    };
    $('#updateCurrentVersion').textContent = text(current.current_version, '—');
    $('#updateLatestVersion').textContent = text(current.latest_version, '—');
    const detail = text(current.error || current.last_error);
    const message = text(current.message, messages[current.state] || messages.idle);
    $('#updateStatus').textContent = detail && detail !== message ? `${message} ${detail}` : message;
    $('#updateStatus').classList.toggle('is-error', current.state === 'error');
    const showProgress = ['downloading', 'ready', 'installing'].includes(current.state);
    $('#updateProgressWrap').hidden = !showProgress;
    const progress = Math.min(100, Math.max(0, toNumber(current.progress)));
    $('#updateProgress').value = progress;
    $('#updateProgressText').textContent = `${Math.round(progress)}%`;
    const action = $('#updateActionButton');
    action.disabled = busy || current.state === 'unsupported';
    action.textContent = current.state === 'available' ? '立即更新' : current.state === 'error' ? '重试检查' : busy ? (current.state === 'checking' ? '检查中…' : '更新中…') : '检查更新';
    $('#updateButton').textContent = current.state === 'available' ? '有更新' : current.state === 'error' ? '更新失败' : showProgress ? '更新中…' : '检查更新';
    $('#updateButton').title = current.state === 'error' ? $('#updateStatus').textContent : '检查应用更新';
    $('#updateButton').dataset.state = current.state || 'idle';
  }

  function scheduleUpdatePoll() {
    window.clearTimeout(updater.timer);
    updater.timer = null;
    if (!updateBusyStates.has(updater.status.state)) return;
    updater.timer = window.setTimeout(async () => {
      const bridge = updateBridge();
      if (!bridge) return;
      try {
        renderUpdateStatus(await bridge.get_update_status());
      } catch (error) {
        renderUpdateStatus({ ...updater.status, state: 'error', message: '无法读取更新状态，请重试。', error: text(error && error.message) });
      }
      scheduleUpdatePoll();
    }, 750);
  }

  async function requestUpdate(method) {
    const bridge = updateBridge();
    if (!bridge || updater.pending || updateBusyStates.has(updater.status.state)) return;
    window.clearTimeout(updater.timer);
    updater.pending = true;
    renderUpdateStatus({ ...updater.status, state: method === 'start_update' ? 'downloading' : 'checking', message: '', error: '', last_error: '', progress: 0 });
    try {
      renderUpdateStatus(await bridge[method]());
    } catch (error) {
      renderUpdateStatus({ ...updater.status, state: 'error', message: '更新操作失败，请检查网络后重试。', error: text(error && error.message) });
    } finally {
      updater.pending = false;
      renderUpdateStatus(updater.status);
      scheduleUpdatePoll();
    }
  }

  async function initializeUpdater() {
    const bridge = updateBridge();
    if (!bridge || updater.initialized) return;
    updater.initialized = true;
    updater.pending = true;
    $('#updateButton').hidden = false;
    renderUpdateStatus(updater.status);
    try {
      renderUpdateStatus(await bridge.get_update_status());
    } catch (error) {
      renderUpdateStatus({ state: 'error', message: '无法连接更新服务，请重试。', error: text(error && error.message) });
      return;
    } finally {
      updater.pending = false;
      renderUpdateStatus(updater.status);
    }
    if (updater.status.state === 'unsupported' || (updater.status.state === 'error' && updater.status.last_error)) return;
    if (updateBusyStates.has(updater.status.state)) scheduleUpdatePoll();
    else await requestUpdate('check_for_update');
  }

  function setTheme(theme, { persist = false } = {}) {
    state.theme = theme === 'dark' ? 'dark' : 'light';
    document.body.dataset.theme = state.theme;
    if (!persist) return;
    try { localStorage.setItem('codex-token-theme', state.theme); } catch (_) { /* no-op */ }
    const bridge = desktopBridge();
    if (bridge && typeof bridge.save_preferences === 'function') {
      Promise.resolve(bridge.save_preferences({ theme: state.theme })).catch(() => {});
    }
  }

  function loadDesktopPreferences() {
    const bridge = desktopBridge();
    if (!bridge || typeof bridge.load_preferences !== 'function' || state.preferencesLoaded) return;
    if (state.preferencesPromise) return state.preferencesPromise;
    state.preferencesPromise = Promise.resolve().then(() => bridge.load_preferences()).then(preferences => {
      const restoredTheme = preferences && (preferences.theme === 'light' || preferences.theme === 'dark');
      const restoredCostMode = preferences && (preferences.cost_mode === 'before' || preferences.cost_mode === 'after');
      if (restoredTheme) setTheme(preferences.theme);
      if (state.costModeEdited) {
        // A click while the bridge was loading takes precedence over the stored preference.
        saveDesktopCostMode();
      } else if (restoredCostMode) {
        setCostMode(preferences.cost_mode, { persist: false });
      }
      if (state.data && restoredTheme && (!restoredCostMode || state.costModeEdited)) renderAll(state.data);
      state.preferencesLoaded = true;
    }).catch(() => {
      // Browser storage remains the fallback when the desktop bridge is unavailable.
    }).finally(() => { state.preferencesPromise = null; });
    return state.preferencesPromise;
  }

  function saveDesktopCostMode() {
    const bridge = desktopBridge();
    if (!bridge || typeof bridge.save_preferences !== 'function') return;
    const mode = state.costMode;
    // Bridge calls are asynchronous and can otherwise finish out of order.
    state.costModeSave = state.costModeSave.then(() => bridge.save_preferences({ cost_mode: mode })).catch(() => {});
  }

  function toNumber(value) {
    if (typeof value === 'number') return Number.isFinite(value) ? value : 0;
    if (typeof value === 'string') {
      const cleaned = value.replace(/[,\s]/g, '').replace(/万$/i, '0000');
      const parsed = Number(cleaned);
      return Number.isFinite(parsed) ? parsed : 0;
    }
    return value == null ? 0 : Number(value) || 0;
  }

  function pick(object, ...keys) {
    if (!object || typeof object !== 'object') return undefined;
    for (const key of keys) {
      if (object[key] !== undefined && object[key] !== null && object[key] !== '') return object[key];
    }
    return undefined;
  }

  function text(value, fallback = '') {
    const result = value == null ? '' : String(value).trim();
    return result || fallback;
  }

  function list(value) {
    if (Array.isArray(value)) return value;
    if (!value || typeof value !== 'object') return [];
    return Object.entries(value).map(([key, item]) => {
      if (item && typeof item === 'object' && !Array.isArray(item)) return { ...item, __key: key };
      return { __key: key, value: item };
    });
  }

  function unique(values) {
    const seen = new Set();
    return values.map(value => text(value)).filter(value => value && !seen.has(value) && seen.add(value));
  }

  function filterName(item) {
    if (typeof item === 'string' || typeof item === 'number') return String(item);
    return text(pick(item, 'value', 'name', 'label', 'id', 'provider', 'workspace', '__key'));
  }

  function dateKey(value) {
    if (value == null || value === '') return '';
    const raw = String(value);
    const match = raw.match(/(\d{4})[-\/.](\d{1,2})[-\/.](\d{1,2})/);
    if (match) return `${match[1]}-${String(match[2]).padStart(2, '0')}-${String(match[3]).padStart(2, '0')}`;
    const numeric = Number(value);
    const date = Number.isFinite(numeric) ? new Date(numeric < 1e12 ? numeric * 1000 : numeric) : new Date(value);
    if (Number.isNaN(date.getTime())) return '';
    return `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, '0')}-${String(date.getDate()).padStart(2, '0')}`;
  }

  function dateLabel(key, withYear = false) {
    if (!key) return '—';
    const parts = key.split('-');
    if (parts.length < 3) return key;
    return withYear ? `${parts[0]}/${parts[1]}/${parts[2]}` : `${parts[1]}/${parts[2]}`;
  }

  function formatNumber(value) {
    const number = Math.max(0, toNumber(value));
    return nf.format(Math.round(number));
  }

  function formatCompact(value) {
    const number = Math.max(0, toNumber(value));
    if (number < 10000) return formatNumber(number);
    return compactNf.format(number);
  }

  function formatPercent(value) {
    if (!Number.isFinite(toNumber(value))) return '—';
    return `${(toNumber(value) * 100).toFixed(toNumber(value) < .1 ? 1 : 0)}%`;
  }

  function formatCachePercent(value, available) {
    return cacheMetrics.formatPercent(value, available);
  }

  const currencyFormatters = {
    2: new Intl.NumberFormat('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 }),
    3: new Intl.NumberFormat('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 3 }),
    6: new Intl.NumberFormat('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 6 }),
  };

  function formatCurrency(value) {
    const number = Math.max(0, toNumber(value));
    const decimals = number >= 1 ? 2 : number >= .01 ? 3 : 6;
    const rounded = Number(number.toFixed(decimals));
    return rounded === 0 ? '$0' : `$${currencyFormatters[decimals].format(rounded)}`;
  }

  function formatCurrencyDetailed(value) {
    const number = Math.max(0, toNumber(value));
    return `$${number.toFixed(6)}`;
  }

  function readableTimestamp(value) {
    if (!value) return '—';
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return text(value, '—');
    return `${date.getFullYear()}/${String(date.getMonth() + 1).padStart(2, '0')}/${String(date.getDate()).padStart(2, '0')} ${String(date.getHours()).padStart(2, '0')}:${String(date.getMinutes()).padStart(2, '0')}`;
  }

  function metricFrom(row, names) {
    return toNumber(pick(row, ...names));
  }

  function normalizeWorkspaceRows(raw) {
    return list(raw).map((item, index) => {
      const name = text(pick(item, 'workspace', 'workspace_name', 'workspaceId', 'name', 'label', '__key'), `工作空间 ${index + 1}`);
      const requests = metricFrom(item, ['requests', 'request_count', 'requestCount', 'calls', 'count']);
      const active = metricFrom(item, ['active', 'active_count', 'active_workspaces', 'active_sessions', 'active_requests', 'sessions', 'active_days']);
      const tokens = metricFrom(item, ['total', 'total_tokens', 'totalTokens', 'tokens', 'token_count']);
      const providerId = text(pick(item, 'provider_id', 'providerId', 'provider', 'vendor_id'));
      const providerLabel = text(pick(item, 'provider_label', 'providerLabel', 'provider_name', 'providerName', 'vendor'), providerId || '');
      return {
        name,
        provider: providerLabel,
        providerId,
        requests,
        active: active || requests,
        tokens,
        sessions: metricFrom(item, ['sessions', 'session_count', 'sessionCount']),
        activeDays: metricFrom(item, ['active_days', 'activeDays', 'days'])
      };
    }).filter(row => row.name);
  }

  function normalizeDailyActivity(raw) {
    const grouped = new Map();
    list(raw).forEach((item, index) => {
      const date = dateKey(pick(item, 'date', 'day', 'date_key', 'timestamp', '__key')) || `day-${index + 1}`;
      if (!grouped.has(date)) grouped.set(date, { date, active: 0, requests: 0, tokens: 0, sessions: 0 });
      const target = grouped.get(date);
      target.active += metricFrom(item, ['active', 'active_workspaces', 'activeWorkspaces', 'active_users', 'activeUsers', 'active_sessions', 'activeSessions']);
      target.requests += metricFrom(item, ['requests', 'request_count', 'requestCount', 'calls', 'count']);
      target.tokens += metricFrom(item, ['tokens', 'total_tokens', 'totalTokens', 'total']);
      target.sessions += metricFrom(item, ['sessions', 'session_count', 'sessionCount']);
    });
    return Array.from(grouped.values()).filter(row => row.date).sort((a, b) => a.date.localeCompare(b.date));
  }

  function normalizeHourly(raw) {
    return list(raw).map((item, index) => {
      const hourRaw = pick(item, 'hour', 'hour_of_day', 'hourOfDay', 'h', '__key');
      const parsedHour = Number(String(hourRaw).replace(/时$/, ''));
      return {
        date: dateKey(pick(item, 'date', 'day', 'date_key')),
        hour: Number.isFinite(parsedHour) ? Math.max(0, Math.min(23, parsedHour)) : index % 24,
        requests: metricFrom(item, ['requests', 'request_count', 'requestCount', 'calls', 'count']),
        tokens: metricFrom(item, ['tokens', 'total_tokens', 'totalTokens', 'total']),
        active: metricFrom(item, ['active', 'active_workspaces', 'activeWorkspaces', 'active_users', 'activeUsers'])
      };
    });
  }

  function normalizeRequestDistribution(raw) {
    const source = raw && typeof raw === 'object' ? raw : {};
    let rawBins = pick(source, 'bins', 'buckets', 'histogram', 'distribution');
    if (!rawBins && Array.isArray(raw)) rawBins = raw;
    if (!rawBins && Object.keys(source).some(key => /^\d/.test(key))) rawBins = Object.entries(source).filter(([key]) => /^\d/.test(key)).map(([key, value]) => ({ label: key, count: value }));
    const bins = list(rawBins).map((item, index) => {
      const min = metricFrom(item, ['min', 'min_tokens', 'from', 'start', 'lower', 'lo']);
      const max = metricFrom(item, ['max', 'max_tokens', 'to', 'end', 'upper', 'hi']);
      const count = metricFrom(item, ['count', 'requests', 'request_count', 'frequency', 'value', 'n']);
      const label = text(pick(item, 'label', 'name', 'bucket', '__key'), max ? `${formatCompact(min)}–${formatCompact(max)}` : `${formatCompact(min)}`);
      return { label, min, max: max || min, count };
    }).filter(bin => bin.count > 0 || bin.min > 0);
    return {
      bins,
      p50: metricFrom(source, ['p50', 'median', 'percentile50', 'percentile_50']),
      p90: metricFrom(source, ['p90', 'percentile90', 'percentile_90']),
      p99: metricFrom(source, ['p99', 'percentile99', 'percentile_99'])
    };
  }

  function detailRow(item, fallbackDate = '') {
    const input = metricFrom(item, ['input', 'input_tokens', 'inputTokens', 'prompt_tokens', 'promptTokens']);
    const output = metricFrom(item, ['output', 'output_tokens', 'outputTokens', 'completion_tokens', 'completionTokens']);
    const cache = metricFrom(item, ['cache', 'cache_read_tokens', 'cached', 'cache_tokens', 'cached_input_tokens', 'cacheTokens', 'cached_tokens', 'cachedTokens', 'prompt_cache_hit_tokens']);
    const cacheWrite = metricFrom(item, ['cache_write', 'cache_write_tokens', 'cache_write_input_tokens', 'cacheWriteInputTokens', 'cache_creation_input_tokens']);
    const reasoning = metricFrom(item, ['reasoning', 'reasoning_tokens', 'reasoningTokens']);
    const totalValue = metricFrom(item, ['total', 'total_tokens', 'totalTokens', 'tokens']);
    const outputTokensPerSecond = pick(item, 'output_tokens_per_second');
    const costBeforeRaw = pick(item, 'cost_before_discount_usd', 'costBeforeDiscountUsd');
    const costAfterRaw = pick(item, 'cost_after_discount_usd', 'costAfterDiscountUsd');
    const oldCost = metricFrom(item, ['estimated_cost_usd', 'estimated_cost', 'cost_usd']);
    const cacheReadAvailability = pick(item, 'cache_read_available', 'cacheReadAvailable');
    const cacheWriteAvailability = pick(item, 'cache_write_available', 'cacheWriteAvailable');
    const providerId = text(pick(item, 'provider_id', 'providerId', 'provider', 'vendor_id'));
    const providerLabel = text(pick(item, 'provider_label', 'providerLabel', 'provider_name', 'providerName', 'vendor'), providerId || '未知供应商');
    return {
      sourceKind: text(item.source_kind),
      dateAttribution: text(item.date_attribution),
      date: dateKey(pick(item, 'date', 'day', 'date_key', 'timestamp')) || fallbackDate,
      model: text(pick(item, 'model', 'model_name', 'modelName', 'model_id', 'modelId', 'name'), '未知模型'),
      provider: providerLabel,
      providerId,
      workspace: text(pick(item, 'workspace', 'workspace_id', 'workspaceId')),
      input,
      output,
      cache,
      cacheWrite,
      freshInput: metricFrom(item, ['fresh_input_tokens', 'freshInputTokens']),
      cacheReadAvailable: cacheReadAvailability == null
        ? (pick(item, 'cache_read_available_count', 'cacheReadAvailableCount') !== undefined
          ? toNumber(pick(item, 'cache_read_available_count', 'cacheReadAvailableCount')) > 0
          : ['cache', 'cache_read_tokens', 'cached_input_tokens', 'cached_tokens', 'prompt_cache_hit_tokens'].some(key => item[key] != null && Number.isFinite(Number(item[key]))))
        : Boolean(cacheReadAvailability),
      cacheWriteAvailable: cacheWriteAvailability == null ? ['cache_write', 'cache_write_tokens', 'cache_write_input_tokens', 'cache_creation_input_tokens'].some(key => item[key] != null && Number.isFinite(Number(item[key]))) : Boolean(cacheWriteAvailability),
      cacheReadAvailableCount: pick(item, 'cache_read_available_count', 'cacheReadAvailableCount'),
      cacheWriteAvailableCount: pick(item, 'cache_write_available_count', 'cacheWriteAvailableCount'),
      cacheReadInputProvided: Object.prototype.hasOwnProperty.call(item, 'cache_read_input_tokens') || Object.prototype.hasOwnProperty.call(item, 'cacheReadInputTokens'),
      cacheReadInput: Object.prototype.hasOwnProperty.call(item, 'cache_read_input_tokens') ? item.cache_read_input_tokens : pick(item, 'cacheReadInputTokens'),
      cacheHitRate: Object.prototype.hasOwnProperty.call(item, 'cache_hit_rate') ? item.cache_hit_rate : pick(item, 'cacheHitRate'),
      cacheSavingsBefore: pick(item, 'cache_savings_before_discount_usd', 'cacheSavingsBeforeDiscountUsd'),
      cacheSavingsAfter: pick(item, 'cache_savings_after_discount_usd', 'cacheSavingsAfterDiscountUsd'),
      ttftMedianMs: pick(item, 'ttft_median_ms', 'ttftMedianMs'),
      ttftP90Ms: pick(item, 'ttft_p90_ms', 'ttftP90Ms'),
      ttftSampleCount: pick(item, 'ttft_sample_count', 'ttftSampleCount'),
      ttftCoverage: pick(item, 'ttft_coverage', 'ttftCoverage'),
      reasoning,
      total: pick(item, 'total', 'total_tokens', 'totalTokens', 'tokens') == null ? input + output : totalValue,
      requests: metricFrom(item, ['requests', 'request_count', 'requestCount', 'calls', 'count']),
      speedOutputTokens: metricFrom(item, ['speed_output_tokens']),
      speedDurationMs: metricFrom(item, ['speed_duration_ms']),
      speedSampleCount: metricFrom(item, ['speed_sample_count']),
      outputTokensPerSecond: outputTokensPerSecond == null ? null : toNumber(outputTokensPerSecond),
      costBefore: costBeforeRaw == null ? oldCost : toNumber(costBeforeRaw),
      costAfter: costAfterRaw == null ? (costBeforeRaw == null ? oldCost : toNumber(costBeforeRaw)) : toNumber(costAfterRaw),
      cost: costAfterRaw == null ? oldCost : toNumber(costAfterRaw),
      pricingStatus: pricingStatus.status(item),
      pricingModel: text(pick(item, 'pricing_model', 'pricingModel')),
      pricingRateBand: text(pick(item, 'pricing_rate_band', 'pricingRateBand')),
      pricingNote: text(pick(item, 'pricing_note', 'pricingNote'))
    };
  }

  function flattenDailyUsage(raw) {
    const rows = [];
    if (Array.isArray(raw)) return raw.map(item => detailRow(item)).filter(row => row.date || row.total || row.requests);
    if (!raw || typeof raw !== 'object') return rows;
    Object.entries(raw).forEach(([day, value]) => {
      const normalizedDay = dateKey(day);
      if (Array.isArray(value)) {
        value.forEach(item => rows.push(detailRow(item, normalizedDay)));
        return;
      }
      if (value && typeof value === 'object') {
        const looksLikeMetric = ['input', 'output', 'total', 'tokens', 'requests', 'input_tokens', 'total_tokens', 'speed_output_tokens', 'speed_duration_ms', 'speed_sample_count', 'output_tokens_per_second', 'cost_before_discount_usd', 'cost_after_discount_usd', 'fresh_input_tokens', 'cache_read_available_count'].some(key => value[key] !== undefined);
        if (looksLikeMetric) {
          rows.push(detailRow(value, normalizedDay));
          return;
        }
        Object.entries(value).forEach(([modelKey, modelValue]) => {
          if (modelValue && typeof modelValue === 'object') rows.push(detailRow({ ...modelValue, model: modelValue.model || modelKey }, normalizedDay));
          else rows.push(detailRow({ model: modelKey, total: modelValue }, normalizedDay));
        });
      }
    });
    return rows.filter(row => row.date || row.total || row.requests);
  }

  function summarizeRows(rows) {
    const grouped = new Map();
    rows.forEach(row => {
      const key = `${row.sourceKind || "codex"}|||${row.model}|||${row.provider}`;
      if (!grouped.has(key)) grouped.set(key, { sourceKind: row.sourceKind, model: row.model, provider: row.provider, providerId: row.providerId || row.provider, input: 0, output: 0, cache: 0, cacheWrite: 0, freshInput: 0, reasoning: 0, total: 0, requests: 0, cost: 0, costBefore: 0, costAfter: 0, speedOutputTokens: 0, speedDurationMs: 0, speedSampleCount: 0, pricingStatuses: new Set() });
      const result = grouped.get(key);
      ['input', 'output', 'cache', 'cacheWrite', 'freshInput', 'reasoning', 'total', 'requests', 'costBefore', 'costAfter', 'speedOutputTokens', 'speedDurationMs', 'speedSampleCount'].forEach(metric => { result[metric] += toNumber(row[metric]); });
      result.cost = state.costMode === 'before' ? result.costBefore : result.costAfter;
      if (row.pricingStatus) result.pricingStatuses.add(row.pricingStatus);
    });
    return Array.from(grouped.values()).map(row => ({
      ...row,
      pricingStatus: pricingStatus.combine(row.pricingStatuses)
    })).sort((a, b) => b.total - a.total);
  }

  function speedTotals(rows) {
    const totals = rows.reduce((result, row) => {
      result.speedOutputTokens += toNumber(row.speedOutputTokens);
      result.speedDurationMs += toNumber(row.speedDurationMs);
      result.speedSampleCount += toNumber(row.speedSampleCount);
      return result;
    }, { speedOutputTokens: 0, speedDurationMs: 0, speedSampleCount: 0 });
    totals.outputTokensPerSecond = totals.speedSampleCount > 0 && totals.speedDurationMs > 0
      ? totals.speedOutputTokens * 1000 / totals.speedDurationMs
      : null;
    return totals;
  }

  function speedRate(row) {
    if (!row || row.speedSampleCount <= 0 || row.speedDurationMs <= 0) return null;
    const rate = row.outputTokensPerSecond == null
      ? row.speedOutputTokens * 1000 / row.speedDurationMs
      : toNumber(row.outputTokensPerSecond);
    return Number.isFinite(rate) ? rate : null;
  }

  function formatSpeed(row) {
    const rate = speedRate(row);
    return rate == null || !Number.isFinite(rate) ? '—' : `${rate.toFixed(1)} token/s`;
  }

  function normalizeFilters(rawFilters, source) {
    const filters = rawFilters && typeof rawFilters === 'object' ? rawFilters : {};
    const rawProviders = list(pick(filters, 'providers', 'provider', 'vendors'));
    const providerOptions = [];
    const addProvider = (id, label) => {
      const providerId = text(id || label);
      const providerLabel = text(label || id, providerId);
      if (!providerId || providerOptions.some(option => option.id === providerId)) return;
      providerOptions.push({ id: providerId, label: providerLabel });
    };
    rawProviders.forEach(item => {
      if (typeof item === 'string' || typeof item === 'number') addProvider(item, item);
      else addProvider(pick(item, 'id', 'value', 'provider_id', 'providerId', 'provider', '__key'), pick(item, 'label', 'name', 'provider_label', 'providerLabel', 'provider_name'));
    });
    source.dailyModelUsage.forEach(row => addProvider(row.providerId || row.provider, row.provider));
    source.workspaceRows.forEach(row => { if (row.providerId || row.provider) addProvider(row.providerId || row.provider, row.provider); });
    const providers = providerOptions;
    const workspaces = unique([
      ...list(pick(filters, 'workspaces', 'workspace')).map(filterName),
      ...source.workspaceRows.map(row => row.name)
    ]);
    return { providers, workspaces, models: unique(list(filters.models).map(filterName)) };
  }

  function normalize(payload) {
    const body = payload && typeof payload === 'object' ? payload : {};
    const summary = body.summary && typeof body.summary === 'object' ? body.summary : {};
    const workspaceRows = normalizeWorkspaceRows(pick(body, 'workspace_distribution', 'workspaceDistribution', 'workspace_active_distribution') || []);
    const dailyActive = pick(body, 'daily_activity', 'dailyActivity', 'daily_active', 'daily_active_distribution') || [];
    const hourlyActive = pick(body, 'hourly_activity', 'hourlyActivity') || dailyActive;
    const dailyUsageRaw = pick(body, 'daily_usage', 'dailyUsage', 'daily_model_usage', 'dailyModelUsage', 'daily_model_distribution', 'model_daily_distribution') || pick(summary, 'daily_usage', 'daily_model_usage', 'dailyModelUsage');
    const dailyModelUsage = flattenDailyUsage(dailyUsageRaw);
    const dailyActivity = normalizeDailyActivity(dailyActive);
    const hourlyActivity = normalizeHourly(hourlyActive);
    const requestDistribution = normalizeRequestDistribution(pick(body, 'request_distribution', 'requestDistribution', 'request_token_distribution', 'request_token_histogram') || {});
    const dailyModelSummaryRaw = pick(body, 'daily_model_summary', 'dailyModelSummary', 'daily_model_distribution', 'model_daily_distribution') || [];
    const normalizedSummary = flattenDailyUsage(dailyModelSummaryRaw);
    const dailyModelSummary = normalizedSummary.length ? normalizedSummary : summarizeRows(dailyModelUsage);
    const source = { workspaceRows, dailyModelUsage, dailyModelSummary };
    const filterPayload = { ...(pick(body, 'filters') || {}) };
    if (body.providers !== undefined) filterPayload.providers = body.providers;
    if (body.workspaces !== undefined) filterPayload.workspaces = body.workspaces;
    return {
      summary,
      timeAttribution: body.time_attribution || {},
      requestMetrics: body.request_metrics || {},
      filters: normalizeFilters(filterPayload, source),
      pricing: body.pricing && typeof body.pricing === 'object' ? body.pricing : {},
      comparison: body.comparison && typeof body.comparison === 'object' ? body.comparison : {},
      speed_exclusions: body.speed_exclusions && typeof body.speed_exclusions === 'object' ? body.speed_exclusions : {},
      dataVersion: pick(body, 'data_version', 'dataVersion'),
      workspaceRows,
      dailyActivity,
      hourlyActivity,
      requestDistribution,
      dailyModelUsage,
      dailyModelSummary,
      localDate: dateKey(pick(body, 'local_date', 'localDate')),
      generatedAt: pick(body, 'generated_at', 'generatedAt', 'updated_at', 'updatedAt') || pick(summary, 'generated_at', 'generatedAt') || new Date().toISOString()
    };
  }

  function rowsForView(rows) {
    return rows.filter(row => {
      const providerOkay = state.provider === 'all' || (!row.providerId && !row.provider) || row.providerId === state.provider || row.provider === state.provider;
      return providerOkay;
    });
  }

  function summaryMetric(summary, names, fallback = 0) {
    const raw = pick(summary, ...names);
    return raw === undefined ? fallback : toNumber(raw);
  }

  function viewMetrics(data) {
    const modelRows = rowsForView(data.dailyModelUsage);
    const workspaceRows = rowsForView(data.workspaceRows);
    const dailySpeed = speedTotals(modelRows);
    const speed = speedTotals([{
      speedOutputTokens: pick(data.summary, 'speed_output_tokens') === undefined ? dailySpeed.speedOutputTokens : metricFrom(data.summary, ['speed_output_tokens']),
      speedDurationMs: pick(data.summary, 'speed_duration_ms') === undefined ? dailySpeed.speedDurationMs : metricFrom(data.summary, ['speed_duration_ms']),
      speedSampleCount: pick(data.summary, 'speed_sample_count') === undefined ? dailySpeed.speedSampleCount : metricFrom(data.summary, ['speed_sample_count'])
    }]);
    const total = summaryMetric(data.summary, ['total', 'total_tokens', 'totalTokens', 'tokens'], modelRows.reduce((sum, row) => sum + row.total, 0));
    const input = summaryMetric(data.summary, ['input', 'input_tokens', 'inputTokens'], modelRows.reduce((sum, row) => sum + row.input, 0));
    const output = summaryMetric(data.summary, ['output', 'output_tokens', 'outputTokens'], modelRows.reduce((sum, row) => sum + row.output, 0));
    const requests = summaryMetric(data.summary, ['requests', 'request_count', 'requestCount', 'calls'], modelRows.reduce((sum, row) => sum + row.requests, 0));
    const active = summaryMetric(data.summary, ['active_workspaces', 'activeWorkspaces', 'workspaces'], workspaceRows.filter(row => row.active > 0).length);
    const models = summaryMetric(data.summary, ['models', 'model_count', 'modelCount'], new Set(modelRows.map(row => `${row.model}|||${row.provider}`)).size);
    const cache = summaryMetric(data.summary, ['cache', 'cache_read_tokens', 'cached', 'cache_tokens', 'cached_input_tokens', 'cacheTokens', 'cached_tokens'], modelRows.reduce((sum, row) => sum + row.cache, 0));
    const costBefore = summaryMetric(data.summary, ['cost_before_discount_usd', 'costBeforeDiscountUsd'], modelRows.reduce((sum, row) => sum + row.costBefore, 0));
    const costAfter = summaryMetric(data.summary, ['cost_after_discount_usd', 'costAfterDiscountUsd'], modelRows.reduce((sum, row) => sum + row.costAfter, 0));
    const cost = state.costMode === 'before' ? costBefore : costAfter;
    const freshInput = summaryMetric(data.summary, ['fresh_input_tokens', 'freshInputTokens'], modelRows.reduce((sum, row) => sum + row.freshInput, 0));
    const cacheReadAvailableCount = summaryMetric(data.summary, ['cache_read_available_count', 'cacheReadAvailableCount'], modelRows.filter(row => row.cacheReadAvailable).length);
    const cacheWriteAvailableCount = summaryMetric(data.summary, ['cache_write_available_count', 'cacheWriteAvailableCount'], modelRows.filter(row => row.cacheWriteAvailable).length);
    const pricedTokens = summaryMetric(data.summary, ['priced_tokens', 'pricedTokens'], modelRows.reduce((sum, row) => sum + (row.pricingStatus === 'unpriced' ? 0 : row.total), 0));
    const unpricedTokens = summaryMetric(data.summary, ['unpriced_tokens', 'unpricedTokens'], modelRows.reduce((sum, row) => sum + (row.pricingStatus === 'unpriced' ? row.total : 0), 0));
    const coverageTokens = pricedTokens + unpricedTokens;
    const coverage = summaryMetric(data.summary, ['pricing_coverage', 'pricingCoverage'], coverageTokens ? pricedTokens / coverageTokens : 0);
    const summary = data.summary || {};
    const availability = pick(summary, 'priced_tokens', 'pricedTokens', 'unpriced_tokens', 'unpricedTokens',
      'priced_request_count', 'unpriced_request_count', 'pricing_coverage', 'pricingCoverage') === undefined
      ? pricingStatus.combine(modelRows.map(row => row.pricingStatus))
      : pricingStatus.status(summary);
    const summaryCacheInput = Object.prototype.hasOwnProperty.call(summary, 'cache_read_input_tokens')
      ? summary.cache_read_input_tokens
      : pick(summary, 'cacheReadInputTokens');
    const summaryCacheRateProvided = Object.prototype.hasOwnProperty.call(summary, 'cache_hit_rate') || Object.prototype.hasOwnProperty.call(summary, 'cacheHitRate');
    const summaryCacheRate = Object.prototype.hasOwnProperty.call(summary, 'cache_hit_rate') ? summary.cache_hit_rate : summary.cacheHitRate;
    const cacheInput = summaryCacheInput !== undefined
      ? toNumber(summaryCacheInput)
      : modelRows.reduce((sum, row) => sum + (row.cacheReadInput == null ? 0 : toNumber(row.cacheReadInput)), 0);
    const hasCacheInput = summaryCacheInput !== undefined || modelRows.some(row => row.cacheReadInputProvided);
    const cacheCoverageKnown = pick(summary, 'cache_read_available_count', 'cacheReadAvailableCount') !== undefined;
    const cacheRate = cacheMetrics.calculateRate({
      cachedTokens: cache,
      inputTokens: input,
      cacheReadInputTokens: cacheInput,
      denominatorProvided: hasCacheInput,
      hitRate: summaryCacheRate,
      hitRateProvided: summaryCacheRateProvided,
      availableCount: cacheReadAvailableCount,
      requestCount: requests,
      availabilityKnown: cacheCoverageKnown,
      available: cacheReadAvailableCount > 0
    });
    const cacheAvailable = cacheRate !== null && cacheRate !== undefined && cacheReadAvailableCount > 0;
    const cacheCoverageText = requests > 0
      ? `缓存字段 ${formatNumber(cacheReadAvailableCount)} / ${formatNumber(requests)} 次`
      : cacheReadAvailableCount > 0 ? `${formatNumber(cacheReadAvailableCount)} 条提供缓存字段` : '暂无可用缓存记录';
    return { total, input, output, requests, active, models, cache, cacheInput, cacheRate, cacheRateText: formatCachePercent(cacheRate || 0, cacheAvailable), cacheAvailable, cacheCoverageText, cacheReadAvailableCount, cacheWriteAvailableCount, freshInput, cost, costBefore, costAfter, pricedTokens, unpricedTokens, coverage, pricingStatus: availability, ...speed };
  }

  function setConnection(status, message) {
    const badge = $('#connectionBadge');
    const label = $('#connectionText');
    if (!badge || !label) return;
    badge.classList.remove('is-connecting', 'is-offline', 'is-error', 'is-scanning');
    if (status === 'connecting' || status === 'reconnecting') badge.classList.add('is-connecting');
    if (status === 'offline') badge.classList.add('is-offline');
    label.textContent = message || ({ online: '实时连接', connecting: '连接中', reconnecting: '正在重连', offline: '连接不可用' }[status] || '连接中');
    badge.title = `实时数据更新状态：${label.textContent}`;
  }

  function setScanStatus(status, message, title) {
    const badge = $('#scanBadge');
    const label = $('#scanText');
    if (!badge || !label) return;
    badge.classList.remove('is-connecting', 'is-offline', 'is-error', 'is-scanning');
    if (status === 'starting') badge.classList.add('is-scanning');
    if (status === 'error' || status === 'offline') badge.classList.add(status === 'error' ? 'is-error' : 'is-offline');
    label.textContent = message || ({ ok: '数据已更新', starting: '扫描中', error: '扫描异常', offline: '状态不可用' }[status] || '扫描检查中');
    badge.title = title || `数据扫描状态：${label.textContent}`;
  }

  function healthStatus(payload) {
    const body = payload && typeof payload === 'object' ? payload : {};
    const scan = body.scan && typeof body.scan === 'object' ? body.scan : {};
    if (body.app_version) $('#appVersion').textContent = `v${body.app_version}`;
    const scanState = text(pick(scan, 'state'), text(pick(body, 'status'))).toLowerCase();
    const lastSuccess = pick(scan, 'last_success_at', 'lastSuccessAt');
    const lastError = scan.last_error && typeof scan.last_error === 'object' ? scan.last_error : null;
    const failureCount = toNumber(pick(scan, 'consecutive_failures', 'consecutiveFailures'));
    const timestamp = lastSuccess ? `最近成功扫描：${readableTimestamp(lastSuccess)}` : '';
    if (scanState === 'partial') return { status: 'starting', message: '部分数据未更新', title: '部分目录不可用或记录读取异常，已保留本地历史用量；后台会自动重试。' };
    if (scanState === 'error' || scanState === 'degraded' || text(pick(body, 'status')).toLowerCase() === 'degraded') {
      const errorAt = lastError && lastError.at ? ` · 最近异常：${readableTimestamp(lastError.at)}` : '';
      const failures = failureCount ? ` · 连续失败 ${formatNumber(failureCount)} 次` : '';
      return { status: 'error', message: '扫描异常', title: `数据扫描状态异常${timestamp ? ` · ${timestamp}` : ''}${failures}${errorAt}` };
    }
    if (scanState === 'starting' || scanState === 'scanning' || scanState === 'running') {
      return { status: 'starting', message: '扫描中', title: timestamp ? `数据扫描进行中 · ${timestamp}` : '数据扫描进行中' };
    }
    if (body.usage_records === 0) {
      return { status: 'ok', message: '暂无用量', title: '尚未读到用量。选择「查看数据源」检查路径，或先在 Codex / Hermes / Antigravity 发起一次请求。' };
    }
    return { status: 'ok', message: '数据已更新', title: timestamp || '数据扫描状态正常' };
  }

  async function fetchHealth() {
    if (state.healthController) state.healthController.abort();
    const controller = typeof AbortController === 'function' ? new AbortController() : null;
    state.healthController = controller;
    try {
      const response = await fetch(HEALTH_URL, {
        headers: { Accept: 'application/json' },
        cache: 'no-store',
        signal: controller ? controller.signal : undefined
      });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const payload = await response.json();
      if (state.healthController !== controller) return;
      const history = document.getElementById('historyStatus');
      if (history && payload.history && payload.history.mode === 'durable') {
        const size = (Number(payload.history.database_bytes || 0) / 1048576).toFixed(1);
        history.textContent = `历史已保存 · ${size} MB`;
        history.title = `保存位置：${payload.history.database_path}。已采集的用量在删除 Codex 日志后仍保留；软件运行时自动采集。`;
      }
      const health = healthStatus(payload);
      setScanStatus(health.status, health.message, health.title);
    } catch (error) {
      if (error && error.name === 'AbortError') return;
      if (state.healthController !== controller) return;
      setScanStatus('offline', '状态不可用', '暂时无法读取数据扫描状态');
    } finally {
      if (state.healthController === controller) state.healthController = null;
    }
  }

  function startHealthPolling() {
    if (state.healthTimer) window.clearInterval(state.healthTimer);
    fetchHealth();
    state.healthTimer = window.setInterval(() => {
      if (document.visibilityState === 'hidden') return;
      fetchHealth();
    }, HEALTH_REFRESH_MS);
  }

  function showError(message) {
    const banner = $('#errorBanner');
    if (!banner) return;
    banner.hidden = !message;
    if (message) $('#errorText').textContent = message;
  }

  function updateUpdated(value) {
    $('#lastUpdated').textContent = value ? `更新于 ${readableTimestamp(value)}` : '等待数据';
  }

  function updateRangeDescription(data) {
    const node = $('#rangeDescription');
    if (!node) return;
    const end = (data && data.localDate) || dateKey(new Date());
    if (state.range === 'custom' && state.customStartDate && state.customEndDate) {
      node.textContent = `${dateLabel(state.customStartDate, true)} — ${dateLabel(state.customEndDate, true)}（含首尾）`;
      return;
    }
    if (state.range === 'all') {
      node.textContent = `全部历史 · 截至 ${dateLabel(end, true)}`;
      return;
    }
    const days = Math.max(1, toNumber(state.range));
    const startDate = new Date(`${end}T12:00:00`);
    startDate.setDate(startDate.getDate() - days + 1);
    const start = dateKey(startDate);
    node.textContent = `${dateLabel(start, true)} — ${dateLabel(end, true)}`;
  }

  function emptyChart(host, title = '暂无数据', description = '试试其他日期或筛选条件。') {
    if (!host) return;
    host.innerHTML = `<div class="chart-empty"><div><strong>${htmlEscape(title)}</strong><p>${htmlEscape(description)}</p></div></div>`;
  }

  function renderFilterOptions(data) {
    const provider = $('#providerFilter');
    const workspace = $('#workspaceFilter');
    const options = (select, values, allLabel, selected) => {
      const current = selected;
      const entries = values.map(value => typeof value === 'object' ? { value: text(value.id), label: text(value.label, value.id) } : { value: String(value), label: String(value) });
      if (current !== 'all' && current && !entries.some(entry => entry.value === current)) entries.unshift({ value: current, label: current });
      select.innerHTML = `<option value="all">${allLabel}</option>` + entries.map(entry => `<option value="${htmlEscape(entry.value)}">${htmlEscape(entry.label)}</option>`).join('');
      select.value = entries.some(entry => entry.value === current) ? current : 'all';
    };
    options(provider, data.filters.providers, '全部供应商', state.provider);
    options(workspace, data.filters.workspaces, '全部工作空间', state.workspace);
    options($('#modelFilter'), data.filters.models || [], '全部模型', state.model);
    state.provider = provider.value;
    state.workspace = workspace.value;
    state.model = $('#modelFilter').value;
    updateAdvancedFiltersCount();
  }

  function updateAdvancedFiltersCount() {
    const count = $('#activeFiltersCount');
    if (!count) return;
    const selected = [state.provider, state.workspace, state.model].filter(value => value !== 'all').length;
    count.hidden = selected === 0;
    count.textContent = selected ? String(selected) : '';
    renderActiveFilterChips();
  }

  const filterChipFields = [
    { key: 'provider', select: '#providerFilter', label: '供应商' },
    { key: 'workspace', select: '#workspaceFilter', label: '工作空间' },
    { key: 'model', select: '#modelFilter', label: '模型' }
  ];

  function renderActiveFilterChips() {
    const host = $('#activeFilterChips');
    if (!host) return;
    const chips = filterChipFields.filter(field => state[field.key] && state[field.key] !== 'all').map(field => {
      const select = $(field.select);
      const option = select && Array.from(select.options).find(item => item.value === state[field.key]);
      const value = option ? option.textContent : state[field.key];
      return `<span class="filter-chip"><span class="filter-chip-label">${htmlEscape(field.label)}</span><span class="filter-chip-value" title="${htmlEscape(value)}">${htmlEscape(value)}</span><button type="button" data-clear-filter="${field.key}" aria-label="清除${htmlEscape(field.label)}筛选：${htmlEscape(value)}"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6 6l12 12M18 6 6 18"/></svg></button></span>`;
    });
    host.hidden = chips.length === 0;
    host.innerHTML = chips.length ? chips.join('') + (chips.length > 1 ? '<button type="button" class="filter-chip-clear" data-clear-filter="all">全部清除</button>' : '') : '';
  }

  function clearFilterChip(key) {
    const keys = key === 'all' ? filterChipFields.map(field => field.key) : [key];
    keys.forEach(item => { state[item] = 'all'; });
    filterChipFields.forEach(field => { const select = $(field.select); if (select && keys.includes(field.key)) select.value = 'all'; });
    state.tablePage = 1;
    updateAdvancedFiltersCount();
    fetchDashboard();
    const button = $('#advancedFiltersButton');
    if (button && document.activeElement === document.body) button.focus();
  }

  function bindStickyTop() {
    const top = $('#workspaceTop');
    if (!top || !('IntersectionObserver' in window)) return;
    const sentinel = document.createElement('div');
    sentinel.className = 'workspace-top-sentinel';
    sentinel.setAttribute('aria-hidden', 'true');
    top.before(sentinel);
    new IntersectionObserver(([entry]) => top.classList.toggle('is-stuck', !entry.isIntersecting)).observe(sentinel);
  }

  function renderKpis(data) {
    const timeAttribution = data.timeAttribution || {};
    const m = viewMetrics(data);
    const todayKey = data.localDate || dateKey(new Date());
    const todayRows = rowsForView(data.dailyModelUsage).filter(row => row.date === todayKey);
    const today = todayRows.reduce((sum, row) => sum + row.total, 0);
    const unpriced = (data.pricing && Array.isArray(data.pricing.unpriced_model_usage) ? data.pricing.unpriced_model_usage : [])
      .map(item => text(pick(item, 'model')))
      .filter(Boolean)
      .filter((model, index, models) => models.indexOf(model) === index);
    const costDetails = m.unpricedTokens
      ? `${formatCompact(m.unpricedTokens)} token 未计价${unpriced.length ? ` · ${unpriced.slice(0, 2).join('、')}${unpriced.length > 2 ? '等' : ''}` : ''}`
      : '全部 Token 已按配置的计价规则计算';
    const coverage = `计价覆盖 ${formatPercent(m.coverage)}`;
    const costSub = m.total <= 0 ? '暂无用量'
      : m.unpricedTokens ? `${coverage} · ${formatCompact(m.unpricedTokens)} Token 未计价`
      : m.pricingStatus !== 'priced' ? `${coverage} · 含未计价请求` : coverage;
    const activeCost = state.costMode === 'before' ? m.costBefore : m.costAfter;
    const hasHermes = data.dailyModelUsage.some(row => row.sourceKind === 'hermes');
    const scope = data.requestMetrics?.scope;
    const speedNote = scope === 'not_applicable' ? 'Hermes 不提供轮次计时'
      : scope === 'antigravity' ? 'Antigravity 不提供轮次计时'
      : (scope === 'request_sources' || scope === 'codex_only' ? '仅 Codex · ' : '')
        + (m.speedSampleCount > 0 ? `${formatNumber(m.speedSampleCount)} 个完整轮次` : '暂无完整轮次');
    const cards = [
      [`预估费用 USD · ${state.costMode === 'before' ? '折扣前' : '折扣后'}${m.pricingStatus === 'partial' ? ' · 部分计价' : ''}`, m.pricingStatus === 'partial' ? formatCurrency(activeCost) : pricingStatus.label(m.pricingStatus, formatCurrency(activeCost)), costSub, activeCost, costDetails],
      [timeAttribution.summary_incomplete ? '总 Token（已确认）' : '总 Token', formatCompact(m.total), timeAttribution.summary_incomplete ? '跨日累计未能完整归入当前范围' : hasHermes ? '含 Hermes 独立缓存，推理计入输出' : '推理已计入输出', m.total],
      ['今日 Token', timeAttribution.today_incomplete ? '未完整' : formatCompact(today), timeAttribution.today_incomplete ? `已确认 ${formatNumber(today)} Token · 跨日累计未分日` : todayRows.length ? `${todayRows.length} 条模型记录` : '今日暂无记录', timeAttribution.today_incomplete ? '未完整' : today],
      ['请求数', formatCompact(m.requests), hasHermes ? 'Hermes 按 API 调用计数' : '', m.requests],
      ['活跃工作空间', formatNumber(m.active), '', m.active],
      ['模型与供应商组合', formatNumber(m.models), '', m.models],
      ['缓存占比', m.cacheRateText, m.cacheAvailable ? `${formatCompact(m.cache)} Token · ${m.cacheCoverageText}` : m.cacheCoverageText, m.cacheRate],
      ['轮次平均输出速度', data.requestMetrics && data.requestMetrics.scope === 'not_applicable' ? '不适用' : formatSpeed(m), speedNote, formatSpeed(m), '完整轮次输出 Token ÷ 总耗时，含等待、推理和工具执行，非解码速度。']
    ];
    const iconPaths = [
      'M12 3v18M16 7H10a3 3 0 0 0 0 6h4a3 3 0 0 1 0 6H7',
      'M12 3 3 8l9 5 9-5-9-5ZM3 12l9 5 9-5M3 16l9 5 9-5',
      'M4 6h16v15H4zM8 3v6M16 3v6M4 11h16',
      'M4 16V8m0 8h8M4 16 20 4M14 4h6v6',
      'M3 7h7l2 3h9v11H3zM3 7V4h7l2 3',
      'M4 4h6v6H4zM14 4h6v6h-6zM4 14h6v6H4zM14 14h6v6h-6z',
      'M20 7H7a4 4 0 0 0 0 8h13M16 3l4 4-4 4M8 11l-4 4 4 4',
      'M5 18a9 9 0 1 1 14 0M12 13l5-5M8 20h8'
    ];
    const tiles = cards.map((card, index) => {
      const title = card[1] === '未计价' ? '当前范围暂无可计价的 Token' : card[0].startsWith('预估费用') ? formatCurrencyDetailed(card[3]) : card[0].includes('率') || card[0].includes('占比') ? card[1] : typeof card[3] === 'number' ? formatNumber(card[3]) : card[1];
      return `<article class="kpi-card" data-metric="${index}"><div class="kpi-label"><span>${htmlEscape(card[0])}</span><span class="kpi-icon" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="${iconPaths[index]}"/></svg></span></div><div class="kpi-value" title="${htmlEscape(title)}">${htmlEscape(card[1])}</div>${card[2] ? `<div class="kpi-sub" title="${htmlEscape(card[4] || card[2])}">${htmlEscape(card[2])}</div>` : ''}</article>`;
    });
    $('#kpiGrid').innerHTML = `<div class="kpi-primary">${tiles.slice(0, 4).join('')}</div><div class="kpi-secondary">${tiles.slice(4).join('')}</div>`;
  }

  function renderWorkspace(data) {
    const host = $('#workspaceChart');
    const rows = rowsForView(data.workspaceRows).filter(row => state.workspace === 'all' || row.name === state.workspace).sort((a, b) => (b.active || b.requests || b.tokens) - (a.active || a.requests || a.tokens)).slice(0, 12);
    $('#workspaceMeta').textContent = rows.length ? `${rows.length} 个工作空间` : '无数据';
    if (!rows.length) { emptyChart(host); return; }
    const metric = rows.some(row => row.active > 0) ? 'active' : rows.some(row => row.requests > 0) ? 'requests' : 'tokens';
    const max = Math.max(...rows.map(row => row[metric]), 1);
    const width = Math.max(host.clientWidth || 620, 360);
    const rowHeight = 30;
    const height = rows.length * rowHeight + 26;
    const labelWidth = Math.min(145, Math.max(82, width * .24));
    const barWidth = width - labelWidth - 74;
    let markup = `<svg viewBox="0 0 ${width} ${height}" width="100%" height="${height}" role="img" aria-label="工作空间活跃分布，按${metric === 'active' ? '活跃次数' : metric === 'requests' ? '请求数' : 'Token'}排序"><title>工作空间活跃分布</title>`;
    [0, .5, 1].forEach(ratio => {
      const x = labelWidth + 2 + barWidth * ratio;
      markup += `<line class="chart-grid-line" x1="${x}" y1="8" x2="${x}" y2="${height - 15}"/><text class="chart-axis-label" x="${x}" y="${height - 2}" text-anchor="middle">${formatCompact(max * ratio)}</text>`;
    });
    rows.forEach((row, index) => {
      const y = 11 + index * rowHeight;
      const value = row[metric] || 0;
      const fillWidth = Math.max(value ? 2 : 0, barWidth * value / max);
      const label = row.name.length > 19 ? `${row.name.slice(0, 18)}…` : row.name;
      markup += `<text class="workspace-row-label" x="0" y="${y + 12}" title="${htmlEscape(row.name)}">${htmlEscape(label)}</text><rect class="workspace-track" x="${labelWidth}" y="${y + 2}" width="${barWidth}" height="13" rx="6.5"/><rect class="workspace-fill bar-hover" x="${labelWidth}" y="${y + 2}" width="${fillWidth}" height="13" rx="6.5"><title>${htmlEscape(row.name)}：${formatNumber(value)}</title></rect><text class="workspace-value-label" x="${width - 1}" y="${y + 13}" text-anchor="end">${formatCompact(value)}</text>`;
    });
    host.innerHTML = `${markup}</svg>`;
  }

  function dateTickIndexes(length, plotWidth, limit) {
    const count = Math.min(length, limit, Math.max(2, 1 + Math.floor(plotWidth / 68)));
    const last = length - 1;
    return new Set(Array.from({ length: count }, (_, index) =>
      Math.round(index * last / Math.max(1, count - 1))));
  }

  function renderDailyTrend(data) {
    const host = $('#dailyTrendChart');
    const rows = data.dailyActivity.filter(row => state.workspace === 'all' || !row.workspace || row.workspace === state.workspace).slice(-120);
    if (!rows.length) { emptyChart(host); return; }
    const useActive = rows.some(row => row.active > 0);
    const metricKey = useActive ? 'active' : rows.some(row => row.requests > 0) ? 'requests' : 'tokens';
    const metricName = metricKey === 'active' ? '活跃数' : metricKey === 'requests' ? '请求数' : 'Token';
    const values = rows.map(row => Math.max(0, row[metricKey] || 0));
    const max = Math.max(...values, 1);
    const width = Math.max(host.clientWidth || 620, 360);
    const height = 165;
    const left = 39, right = 22, top = 10, bottom = 27;
    const plotWidth = width - left - right;
    const plotHeight = height - top - bottom;
    const x = index => rows.length === 1 ? left + plotWidth / 2 : left + index * plotWidth / (rows.length - 1);
    const y = value => top + plotHeight - value / max * plotHeight;
    let markup = `<svg viewBox="0 0 ${width} ${height}" width="100%" height="${height}" role="img" aria-label="每日${metricName}趋势"><title>每日${metricName}趋势</title>`;
    [0, .5, 1].forEach(ratio => {
      const yy = y(max * ratio);
      markup += `<line class="chart-grid-line" x1="${left}" y1="${yy}" x2="${width - right}" y2="${yy}"/><text class="chart-axis-label" x="${left - 6}" y="${yy + 3}" text-anchor="end">${formatCompact(max * ratio)}</text>`;
    });
    const points = rows.map((row, index) => `${x(index).toFixed(1)},${y(row[metricKey] || 0).toFixed(1)}`).join(' ');
    const area = `${left},${top + plotHeight} ${points} ${x(rows.length - 1)},${top + plotHeight}`;
    markup += `<polygon points="${area}" fill="var(--accent-soft)" opacity=".8"/><polyline points="${points}" fill="none" stroke="var(--accent)" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>`;
    rows.forEach((row, index) => {
      const xx = x(index), yy = y(row[metricKey] || 0);
      markup += `<circle cx="${xx}" cy="${yy}" r="4" fill="var(--surface)" stroke="var(--accent)" stroke-width="2"/><rect x="${xx - Math.max(8, plotWidth / rows.length / 2)}" y="${top}" width="${Math.max(16, plotWidth / rows.length)}" height="${plotHeight}" fill="transparent"><title>${row.dateAttribution === 'undated_interval' ? '未分日' : dateLabel(row.date, true)}\n请求数：${formatNumber(row.requests)}\nToken：${formatNumber(row.tokens)}</title></rect>`;
    });
    const dateTicks = dateTickIndexes(rows.length, plotWidth, 7);
    rows.forEach((row, index) => { if (dateTicks.has(index)) markup += `<text class="chart-axis-label" x="${x(index)}" y="${height - 7}" text-anchor="middle">${htmlEscape(dateLabel(row.date))}</text>`; });
    markup += `<text class="chart-axis-label" x="${width - right}" y="${top + 1}" text-anchor="end">${htmlEscape(metricName)}</text></svg>`;
    host.innerHTML = markup;
    $('#activityMeta').textContent = `${rows.length} 天 · ${metricName}`;
  }

  function renderHeatmap(data) {
    const host = $('#hourlyHeatmap');
    if (!data.hourlyActivity.length) { host.innerHTML = '<div class="empty-state">暂无小时分布数据。</div>'; return; }
    const hasDate = data.hourlyActivity.some(row => row.date);
    const matrix = new Map();
    data.hourlyActivity.forEach(row => {
      const key = hasDate ? row.date || '未知日期' : '全部日期';
      if (!matrix.has(key)) matrix.set(key, Array.from({ length: 24 }, () => ({ requests: 0, tokens: 0 })));
      matrix.get(key)[row.hour].requests += row.requests;
      matrix.get(key)[row.hour].tokens += row.tokens;
    });
    // Newest date first: the most recent days sit at the top of the panel,
    // still limited to the 45 most recent days.
    const isDated = key => /^\d{4}-\d{2}-\d{2}$/.test(key);
    const entries = Array.from(matrix.entries())
      .sort((a, b) => {
        if (isDated(a[0]) && isDated(b[0])) return b[0].localeCompare(a[0]);
        return (isDated(b[0]) ? 1 : 0) - (isDated(a[0]) ? 1 : 0);
      })
      .slice(0, 45);
    const max = Math.max(...entries.flatMap(([, values]) => values.map(value => value.requests)), 1);
    let html = '<div class="heat-hour"></div>' + Array.from({ length: 24 }, (_, hour) => `<div class="heat-hour">${hour % 3 === 0 ? `${hour}时` : ''}</div>`).join('');
    entries.forEach(([day, values]) => {
      html += `<div class="heat-label" title="${htmlEscape(day)}">${htmlEscape(day === '全部日期' ? day : dateLabel(day))}</div>`;
      values.forEach((value, hour) => {
        const ratio = value.requests / max;
        const level = value.requests <= 0 ? 0 : Math.min(5, Math.max(1, Math.ceil(Math.sqrt(ratio) * 5)));
        html += `<div class="heat-cell" data-level="${level}" title="${htmlEscape(day)} ${hour}:00–${hour + 1}:00\n请求数：${formatNumber(value.requests)}\nToken：${formatNumber(value.tokens)}"></div>`;
      });
    });
    host.innerHTML = html;
  }

  function renderActivity(data) {
    renderDailyTrend(data);
    renderHeatmap(data);
  }

  function renderRequestDistribution(data) {
    const scope = data.requestMetrics || {};
    if (scope.scope === 'not_applicable' || (scope.scope === 'codex_only' && !scope.sample_request_count)) {
      $('#requestMeta').textContent = scope.scope === 'not_applicable' ? '不适用' : '暂无 Codex 请求样本';
      $('#requestStats').innerHTML = `<p class="panel-description">${scope.scope === 'not_applicable' ? 'Hermes 不提供单次请求数据。' : ''}</p>`;
      $('#requestChart').innerHTML = '';
      return;
    }
    const distribution = data.requestDistribution;
    const rows = distribution.bins;
    const allValues = rows.flatMap(row => [row.min, row.max]).filter(value => value > 0);
    const inferred = allValues.length ? allValues : [distribution.p50, distribution.p90, distribution.p99].filter(value => value > 0);
    const fallbackPercentile = inferred.length ? inferred[Math.floor(inferred.length / 2)] : 0;
    const percentiles = { p50: distribution.p50 || fallbackPercentile, p90: distribution.p90 || fallbackPercentile, p99: distribution.p99 || fallbackPercentile };
    $('#requestStats').innerHTML = [['p50', percentiles.p50, '中位数'], ['p90', percentiles.p90, '90% 请求不超过'], ['p99', percentiles.p99, '99% 请求不超过']].map(item => `<div class="percentile-card ${item[0]}"><span>${item[0].toUpperCase()} · ${item[2]}</span><strong title="${htmlEscape(formatNumber(item[1]))}">${htmlEscape(formatCompact(item[1]))}</strong></div>`).join('');
    $('#requestMeta').textContent = (rows.length ? `${formatNumber(rows.reduce((sum, row) => sum + row.count, 0))} 次请求` : '暂无分布') + (scope.scope === 'request_sources' ? ' · Codex 和 Antigravity' : scope.scope === 'codex_only' ? ' · 仅 Codex' : '');
    const host = $('#requestChart');
    if (!rows.length) { emptyChart(host, '暂无直方图', percentiles.p50 ? '接口返回了分位数，但还没有直方图分桶。' : '当前筛选范围内没有请求数据。'); return; }
    const width = Math.max(host.clientWidth || 620, 360), height = 246, left = 41, right = 12, top = 44, bottom = 34;
    const plotWidth = width - left - right, plotHeight = height - top - bottom;
    const maxCount = Math.max(...rows.map(row => row.count), 1);
    const maxValue = Math.max(...rows.map(row => row.max || row.min), percentiles.p99, 1);
    const barWidth = plotWidth / rows.length;
    const minAxisLabelSpacing = 84;
    const minAxisIndexSpacing = Math.max(1, Math.ceil(minAxisLabelSpacing / Math.max(barWidth, 1)));
    const maxAxisLabels = Math.max(2, Math.floor((rows.length - 1) / minAxisIndexSpacing) + 1);
    const axisLabelCount = Math.min(rows.length, maxAxisLabels);
    const axisLabelIndexes = new Set(Array.from({ length: axisLabelCount }, (_, index) => axisLabelCount === 1
      ? 0
      : Math.round(index * (rows.length - 1) / (axisLabelCount - 1))));
    const xFor = value => {
      const index = rows.findIndex((row, i) => value < row.max || i === rows.length - 1);
      const row = rows[Math.max(0, index)];
      const upper = row.max > row.min ? row.max : maxValue;
      return left + (Math.max(0, index) + Math.max(0, Math.min(1, (value - row.min) / Math.max(1, upper - row.min)))) * barWidth;
    };
    const yFor = value => top + plotHeight - value / maxCount * plotHeight;
    let markup = `<svg viewBox="0 0 ${width} ${height}" width="100%" height="${height}" role="img" aria-label="单次请求 Token 大小直方图"><title>单次请求 Token 大小分布</title><desc>横轴为单次请求中的 Token 数量，纵轴为请求次数；彩色虚线分别表示 P50、P90 和 P99。</desc>`;
    [0, .5, 1].forEach(ratio => { const yy = yFor(maxCount * ratio); markup += `<line class="chart-grid-line" x1="${left}" y1="${yy}" x2="${width - right}" y2="${yy}"/><text class="chart-axis-label" x="${left - 6}" y="${yy + 3}" text-anchor="end">${formatCompact(maxCount * ratio)}</text>`; });
    rows.forEach((row, index) => {
      const x = left + index * barWidth + 1, barHeight = Math.max(row.count ? 1 : 0, row.count / maxCount * plotHeight);
      markup += `<rect class="bar-hover" x="${x}" y="${top + plotHeight - barHeight}" width="${Math.max(1, barWidth - 2)}" height="${barHeight}" rx="2" fill="var(--accent)"><title>${htmlEscape(row.label)}：${formatNumber(row.count)} 次</title></rect>`;
      if (axisLabelIndexes.has(index)) markup += `<text class="chart-axis-label" x="${x + barWidth / 2 - 1}" y="${height - 11}" text-anchor="middle">${htmlEscape(row.label)}</text>`;
    });
    const markerPoints = [['P50', percentiles.p50, 'var(--accent)'], ['P90', percentiles.p90, 'var(--green)'], ['P99', percentiles.p99, 'var(--amber)']]
      .filter(([, value]) => value > 0)
      .map(([label, value, color]) => ({ label, color, x: xFor(value) }))
      .sort((a, b) => a.x - b.x);
    const markerGroups = [];
    markerPoints.forEach(point => {
      const previousGroup = markerGroups[markerGroups.length - 1];
      if (previousGroup && point.x - previousGroup[previousGroup.length - 1].x < 44) previousGroup.push(point);
      else markerGroups.push([point]);
    });
    markerGroups.forEach((group, groupIndex) => {
      group.forEach((point, pointIndex) => {
        const overlapOffset = group.length > 1 ? (pointIndex - (group.length - 1) / 2) * 2 : 0;
        const x = Math.max(left + 1, Math.min(width - right - 1, point.x + overlapOffset));
        markup += `<line x1="${x}" y1="${top - 3}" x2="${x}" y2="${top + plotHeight}" stroke="${point.color}" stroke-width="1.5" stroke-dasharray="4 3"/>`;
      });
      const centerX = group.reduce((sum, point) => sum + point.x, 0) / group.length;
      const alignRight = centerX > width * .62;
      const labelX = alignRight ? width - right - 3 : Math.max(left + 3, centerX + 4);
      const labelY = top - 32 + groupIndex * 11;
      const label = group.map(point => point.label).join(' · ');
      const labelColor = group.length === 1 ? group[0].color : 'var(--text)';
      markup += `<text x="${labelX}" y="${labelY}" text-anchor="${alignRight ? 'end' : 'start'}" fill="${labelColor}" stroke="var(--surface)" stroke-width="3" paint-order="stroke" font-size="10">${label}</text>`;
    });
    markup += `<line class="chart-axis-line" x1="${left}" y1="${top + plotHeight}" x2="${width - right}" y2="${top + plotHeight}"/></svg>`;
    host.innerHTML = markup;
  }

  function modelKey(row) { return `${row.model}|||${row.provider}`; }
  function modelColor(key) {
    let hash = 0;
    for (const char of key) hash = (hash * 31 + char.charCodeAt(0)) >>> 0;
    return palette[hash % palette.length];
  }

  function modelLabel(key) { const [model, provider] = key.split('|||'); return provider && provider !== '未知供应商' ? `${model} · ${provider}` : model; }

  function renderModelUsage(data) {
    const host = $('#modelUsageChart');
    const rows = rowsForView(data.dailyModelUsage).filter(row => state.workspace === 'all' || !row.workspace || row.workspace === state.workspace);
    const dates = unique(rows.map(row => row.date)).sort();
    if (!rows.length || !dates.length) { $('#modelLegend').innerHTML = ''; $('#modelSummary').innerHTML = ''; emptyChart(host); $('#modelMeta').textContent = '无数据'; return; }
    const totalsByKey = new Map();
    rows.forEach(row => totalsByKey.set(modelKey(row), (totalsByKey.get(modelKey(row)) || 0) + row.total));
    const keys = Array.from(totalsByKey.keys()).sort((a, b) => totalsByKey.get(b) - totalsByKey.get(a));
    const displayKeys = keys.slice(0, 9);
    const hasOther = keys.length > displayKeys.length;
    if (hasOther) displayKeys.push('__other__');
    const seriesName = key => key === '__other__' ? '其他模型 / 供应商' : modelLabel(key);
    const color = key => key === '__other__' ? 'var(--chart-muted)' : modelColor(key);
    $('#modelLegend').innerHTML = displayKeys.map(key => `<span class="legend-item"><i class="legend-swatch" style="background:${color(key)}"></i><span>${htmlEscape(seriesName(key))}</span></span>`).join('');
    const grouped = new Map(dates.map(date => [date, new Map()]));
    rows.forEach(row => {
      const key = displayKeys.includes(modelKey(row)) ? modelKey(row) : '__other__';
      const day = grouped.get(row.date);
      if (day) day.set(key, (day.get(key) || 0) + row.total);
    });
    const dateTotals = dates.map(date => Array.from(grouped.get(date).values()).reduce((sum, value) => sum + value, 0));
    const maxTotal = Math.max(...dateTotals, 1);
    const width = Math.max(host.clientWidth || 620, 360), height = 285, left = 45, right = 10, top = 10, bottom = 37;
    const plotWidth = width - left - right, plotHeight = height - top - bottom, slot = plotWidth / dates.length, barWidth = Math.max(3, Math.min(34, slot * .64));
    const yFor = value => top + plotHeight - value / maxTotal * plotHeight;
    let markup = `<svg viewBox="0 0 ${width} ${height}" width="100%" height="${height}" role="img" aria-label="模型与供应商每日 Token 用量堆叠图"><title>模型与供应商每日 Token 用量</title>`;
    [0, .5, 1].forEach(ratio => { const yy = yFor(maxTotal * ratio); markup += `<line class="chart-grid-line" x1="${left}" y1="${yy}" x2="${width - right}" y2="${yy}"/><text class="chart-axis-label" x="${left - 6}" y="${yy + 3}" text-anchor="end">${formatCompact(maxTotal * ratio)}</text>`; });
    const dateTicks = dateTickIndexes(dates.length, plotWidth, 9);
    dates.forEach((date, index) => {
      const values = grouped.get(date), x = left + index * slot + (slot - barWidth) / 2;
      let cumulative = 0;
      displayKeys.forEach(key => {
        const value = values.get(key) || 0;
        if (!value) return;
        const yTop = yFor(cumulative + value), yBottom = yFor(cumulative);
        markup += `<rect class="bar-hover" x="${x}" y="${yTop}" width="${barWidth}" height="${Math.max(1, yBottom - yTop)}" rx="2" fill="${color(key)}"><title>${htmlEscape(dateLabel(date, true))} · ${htmlEscape(seriesName(key))}：${formatNumber(value)}</title></rect>`;
        cumulative += value;
      });
      if (dateTicks.has(index)) markup += `<text class="chart-axis-label" x="${x + barWidth / 2}" y="${height - 13}" text-anchor="middle">${htmlEscape(dateLabel(date))}</text>`;
    });
    markup += `<line class="chart-axis-line" x1="${left}" y1="${top + plotHeight}" x2="${width - right}" y2="${top + plotHeight}"/><text class="chart-axis-label" x="${width - right}" y="${height - 1}" text-anchor="end">日期</text></svg>`;
    host.innerHTML = markup;
    const summaryRows = data.dailyModelSummary.length ? rowsForView(data.dailyModelSummary) : summarizeRows(rows);
    const summary = new Map();
    summaryRows.forEach(row => { const key = modelKey(row); if (!summary.has(key)) summary.set(key, { total: 0, requests: 0 }); summary.get(key).total += row.total; summary.get(key).requests += row.requests; });
    $('#modelSummary').innerHTML = Array.from(summary.entries()).sort((a, b) => b[1].total - a[1].total).slice(0, 6).map(([key, value]) => `<div class="summary-row"><span class="summary-name" title="${htmlEscape(modelLabel(key))}"><i class="legend-swatch" style="display:inline-block;background:${color(key)};margin-right:5px"></i>${htmlEscape(modelLabel(key))}</span><strong title="${htmlEscape(formatNumber(value.total))}">${htmlEscape(formatCompact(value.total))}</strong></div>`).join('');
    $('#modelMeta').textContent = `${dates.length} 天 · ${displayKeys.length}${hasOther ? '+' : ''} 个组合`;
  }

  function renderDailyTable(data) {
    const tbody = $('#dailyUsageTable tbody');
    const rows = rowsForView(data.dailyModelUsage).filter(row => state.workspace === 'all' || !row.workspace || row.workspace === state.workspace).sort((a, b) => b.date.localeCompare(a.date) || b.total - a.total);
    const totalPages = Math.max(1, Math.ceil(rows.length / state.tablePageSize));
    state.tablePage = Math.min(Math.max(1, state.tablePage), totalPages);
    const pageStart = (state.tablePage - 1) * state.tablePageSize;
    const pageRows = rows.slice(pageStart, pageStart + state.tablePageSize);
    $('#detailMeta').textContent = rows.length ? `共 ${formatNumber(rows.length)} 条` : '无数据';
    $('#tableEmpty').hidden = rows.length > 0;
    tbody.innerHTML = pageRows.map(row => {
      const displayCost = state.costMode === 'before' ? row.costBefore : row.costAfter;
      const cost = row.pricingStatus === 'unpriced'
        ? '<span class="provider-pill" title="官方价格未公开或尚未配置">未计价</span>'
        : `<strong title="${htmlEscape(formatCurrencyDetailed(displayCost))}">${htmlEscape(pricingStatus.label(row.pricingStatus, formatCurrency(displayCost)))}</strong>`;
      const pricingTitle = row.pricingStatus === 'unpriced'
        ? (row.pricingNote || '未计价')
        : `${row.pricingModel || row.model}${row.pricingRateBand ? ` · ${row.pricingRateBand}` : ''}`;
      const noTurnSpeed = row.sourceKind === 'hermes' || row.sourceKind === 'antigravity';
      return `<tr class="usage-summary-row" tabindex="0" role="button" aria-label="查看 ${htmlEscape(row.date)} ${htmlEscape(row.model)} ${htmlEscape(row.provider)} 的请求明细" data-source-kind="${htmlEscape(row.sourceKind || '')}" data-date="${htmlEscape(row.date)}" data-model="${htmlEscape(row.model)}" data-provider="${htmlEscape(row.providerId || row.provider)}" data-workspace="${htmlEscape(row.workspace || '')}"><td>${htmlEscape(row.dateAttribution === 'undated_interval' ? '未分日' : dateLabel(row.date, true))}</td><td><strong title="${htmlEscape(row.model)}">${htmlEscape(row.model)}</strong></td><td><span class="provider-pill" title="${htmlEscape(row.provider)}">${htmlEscape(row.provider)}</span></td><td class="num">${htmlEscape(formatCompact(row.input))}</td><td class="num">${htmlEscape(formatCompact(row.output))}</td><td class="num">${htmlEscape(formatCompact(row.cache))}</td><td class="num">${htmlEscape(formatCompact(row.reasoning))}</td><td class="num"><strong title="${htmlEscape(formatNumber(row.total))}">${htmlEscape(formatCompact(row.total))}</strong></td><td class="num" title="${htmlEscape(pricingTitle)}">${cost}</td><td class="num">${htmlEscape(noTurnSpeed ? '不适用' : formatSpeed(row))}</td><td class="num">${htmlEscape(noTurnSpeed ? '不适用' : formatNumber(row.speedSampleCount))}</td><td class="num">${htmlEscape(formatCompact(row.requests))}</td></tr>`;
    }).join('');
    $('#tablePaginationSummary').textContent = rows.length
      ? `每页 ${state.tablePageSize} 条 · 第 ${state.tablePage} / ${totalPages} 页`
      : '当前筛选范围内没有记录';
    $('#prevTablePage').disabled = !rows.length || state.tablePage <= 1;
    $('#nextTablePage').disabled = !rows.length || state.tablePage >= totalPages;
  }

  function renderAll(data, options = {}) {
    const timeAttribution = data.timeAttribution || {};
    const timeNotice = $('#timeAttributionNotice');
    if (timeNotice) {
      timeNotice.textContent = timeAttribution.message || '';
      timeNotice.hidden = !timeAttribution.message;
    }
    const apiHint = $('#apiHint');
    if (apiHint) apiHint.textContent = data.dailyModelUsage.some(row => row.sourceKind === 'hermes' && /^(?:models\/)?(?:deepseek\/)?deepseek-/i.test(row.model))
      ? 'DeepSeek 默认按官方参考价估算，中转站折扣或倍率可在“价格规则”调整。'
      : '费用为估算值，不含未计价用量';
    document.body.classList.toggle('hermes-only', Boolean(data.requestMetrics && data.requestMetrics.scope === 'not_applicable'));
    renderFilterOptions(data);
    updateRangeDescription(data);
    renderKpis(data);
    const trendsView = $('#view-trends');
    if (trendsView && !trendsView.hidden) {
      renderWorkspace(data);
      renderActivity(data);
      renderRequestDistribution(data);
      renderModelUsage(data);
    }
    const usageView = $('#view-usage');
    if (usageView && !usageView.hidden) {
      renderDailyTable(data);
    }
    const models = summarizeRows(rowsForView(data.dailyModelUsage));
    const total = models.reduce((sum, row) => sum + row.total, 0);
    $('#modelTotals').innerHTML = models.length ? models.map(row => {
      const costLabel = pricingStatus.label(row.pricingStatus, formatCurrency(row.cost));
      const share = total ? row.total / total : 0;
      const noTurnSpeed = row.sourceKind === 'hermes' || row.sourceKind === 'antigravity';
      const speedReason = row.sourceKind === 'hermes' ? 'Hermes 未提供请求边界' : row.sourceKind === 'antigravity' ? 'Antigravity 未提供轮次边界' : `${formatNumber(row.speedSampleCount)} 个完整轮次`;
      const speed = noTurnSpeed ? '不适用' : formatSpeed(row);
      const speedSummary = noTurnSpeed ? speedReason : row.speedSampleCount ? `轮次均速 ${speed} · ${speedReason}` : '暂无完整轮次';
      return `<article class="model-stat">
        <div class="model-stat-heading">
          <strong>${htmlEscape(row.model)}</strong>
          <span class="provider-pill">${htmlEscape(row.provider)}</span>
        </div>
        <div class="model-stat-volume">
          <div class="model-stat-value" title="${formatNumber(row.total)} Token">
            <span>${formatCompact(row.total)} <small>Token</small></span>
            <small>${formatPercent(share)}</small>
          </div>
          <span class="model-stat-cost">${htmlEscape(costLabel)}</span>
        </div>
        <div class="model-stat-bar" aria-hidden="true"><i style="width:${share * 100}%;background:${modelColor(modelKey(row))}"></i></div>
        <div class="model-stat-meta">
          <span>输入 ${formatCompact(row.input)}</span><span>输出 ${formatCompact(row.output)}</span><span>请求 ${formatNumber(row.requests)}</span>
        </div>
        <div class="model-stat-speed" title="轮次平均输出速度 ${htmlEscape(speed)} · ${speedReason}">${htmlEscape(speedSummary)}</div>
      </article>`;
    }).join('') : '<div class="empty-state">暂无模型用量</div>';
    enhanceChartTooltips();
    window.dispatchEvent(new CustomEvent('codex-dashboard:render', { detail: { data, state: dashboardSnapshot(), refreshQueries: Boolean(options.refreshQueries) } }));
  }

  function setRange(value) {
    state.range = String(value);
    state.customStartDate = '';
    state.customEndDate = '';
    state.tablePage = 1;
    $$('#rangeControls button').forEach(button => button.classList.toggle('is-active', button.dataset.range === state.range));
    fetchDashboard();
  }

  function buildUrl() {
    const params = new URLSearchParams();
    if (state.range === 'custom' && state.customStartDate && state.customEndDate) {
      params.set('start_date', state.customStartDate);
      params.set('end_date', state.customEndDate);
    } else {
      params.set('days', state.range === 'all' ? '0' : state.range);
    }
    params.set('compare', '1');
    if (state.sourceKind !== 'all') params.set('source_kind', state.sourceKind);
    if (state.provider !== 'all') params.set('provider', state.provider);
    if (state.workspace !== 'all') params.set('workspace', state.workspace);
    if (state.model !== 'all') params.set('model', state.model);
    const query = params.toString();
    return query ? `${API_URL}?${query}` : API_URL;
  }

  function fetchDashboard(options = {}) {
    const url = buildUrl();
    const eventVersion = options.eventVersion ?? state.latestEventVersion;
    if (options.silent && !options.refreshQueries && state.dashboardPromise && state.dashboardUrl === url && state.dashboardEventVersion === eventVersion) {
      return state.dashboardPromise;
    }
    if (state.dashboardController) state.dashboardController.abort();
    const controller = typeof AbortController === 'function' ? new AbortController() : null;
    state.dashboardController = controller;
    state.dashboardUrl = url;
    state.dashboardEventVersion = eventVersion;
    const requestId = ++state.requestId;
    let timedOut = false;
    const deadline = controller ? setTimeout(() => {
      timedOut = true;
      controller.abort();
    }, DASHBOARD_TIMEOUT_MS) : null;
    state.loading = true;
    if (!options.silent) setConnection('connecting', '读取数据');
    window.dispatchEvent(new CustomEvent('codex-dashboard:loading', { detail: { state: dashboardSnapshot() } }));
    state.dashboardPromise = (async () => {
      try {
        const response = await fetch(url, {
          headers: { Accept: 'application/json' },
          cache: 'no-store',
          signal: controller ? controller.signal : undefined
        });
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        const payload = await response.json();
        if (requestId !== state.requestId || state.dashboardController !== controller) return;
        const next = normalize(payload);
        const unchanged = options.silent && !options.refreshQueries && !state.dashboardFailed
          && state.data && next.dataVersion != null && next.dataVersion === state.data.dataVersion
          && next.localDate === state.data.localDate && state.renderedDashboardUrl === url;
        state.data = next;
        state.appliedEventVersion = eventVersion;
        state.dashboardFailed = false;
        state.renderedDashboardUrl = url;
        if (!unchanged) renderAll(state.data, options);
        else window.dispatchEvent(new CustomEvent('codex-dashboard:revalidate'));
        updateUpdated(state.data.generatedAt);
        showError('');
        if (!state.eventSource || state.eventSource.readyState === EventSource.OPEN) setConnection('online', '实时连接');
        return state.data;
      } catch (error) {
        if (error && error.name === 'AbortError' && !timedOut) return;
        if (requestId !== state.requestId || state.dashboardController !== controller) return;
        state.dashboardFailed = true;
        const message = timedOut ? '读取超时，将自动重试' : error && error.message ? error.message : '网络请求失败';
        showError(`无法读取看板数据（${message}）。请确认服务已启动后重试。`);
        if (!state.data) renderEmptyDashboard();
        setConnection('offline', '暂时离线');
      } finally {
        if (deadline) clearTimeout(deadline);
        if (requestId === state.requestId && state.dashboardController === controller) {
          state.loading = false;
          state.dashboardController = null;
          state.dashboardPromise = null;
          if (!state.manualRefreshPromise && state.latestEventVersion !== eventVersion) scheduleRefresh();
        }
      }
    })();
    return state.dashboardPromise;
  }

  function refreshNow() {
    if (state.manualRefreshPromise) return state.manualRefreshPromise;
    clearTimeout(state.refreshTimer);
    state.refreshTimer = null;
    const button = $('#refreshButton');
    button.disabled = true;
    button.setAttribute('aria-busy', 'true');
    button.setAttribute('aria-label', '正在同步请求日志');
    button.title = '正在同步请求日志…';
    setConnection('connecting', '同步日志');
    state.manualRefreshPromise = (async () => {
      try {
        const response = await fetch('/api/scan/now', {
          method: 'POST',
          headers: { Accept: 'application/json', 'Content-Type': 'application/json', 'X-Dashboard-Request': '1' },
          body: '{}'
        });
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        return await fetchDashboard({ refreshQueries: true });
      } catch (error) {
        const message = error && error.message ? error.message : '网络请求失败';
        showError(`同步请求日志失败（${message}）。请重试。`);
        setConnection('offline', '同步失败');
      } finally {
        button.disabled = false;
        button.setAttribute('aria-busy', 'false');
        button.setAttribute('aria-label', '立即刷新数据');
        button.title = '立即刷新';
        state.manualRefreshPromise = null;
        // Events received after the dashboard GET began may describe data
        // newer than that response. Replay that version with a GET only.
        if (state.latestEventVersion !== state.appliedEventVersion) scheduleRefresh();
      }
    })();
    return state.manualRefreshPromise;
  }

  function renderEmptyDashboard() {
    const empty = { summary: {}, filters: { providers: [], workspaces: [] }, workspaceRows: [], dailyActivity: [], hourlyActivity: [], requestDistribution: { bins: [], p50: 0, p90: 0, p99: 0 }, dailyModelUsage: [], dailyModelSummary: [], generatedAt: '' };
    renderAll(empty);
    updateUpdated('');
  }

  function scheduleRefresh(event) {
    let version = null;
    if (event && event.data) {
      try {
        const message = JSON.parse(event.data);
        if (message.type === 'ping' || message.event === 'ping') return;
        if (message.version !== undefined && message.version !== null) version = String(message.version);
      } catch (_) { /* Other event payloads are still refresh signals. */ }
    }
    if (version !== null) {
      // Receiving a notification is not proof that its GET succeeded.
      if (version === state.latestEventVersion
          && ((!state.dashboardFailed && version === state.appliedEventVersion)
              || (state.dashboardPromise && state.dashboardEventVersion === version)
              || state.refreshTimer)) return;
      state.latestEventVersion = version;
    }
    if (document.visibilityState === 'hidden') {
      state.pendingHiddenRefresh = true;
      return;
    }
    // A manual scan fetches once after it finishes. Its own SSE notification
    // does not need to start a second scan or race that fetch.
    if (state.manualRefreshPromise) return;
    if (state.dashboardPromise && state.dashboardUrl === buildUrl()) return;
    clearTimeout(state.refreshTimer);
    state.refreshTimer = setTimeout(() => {
      state.refreshTimer = null;
      if (document.visibilityState === 'hidden') {
        state.pendingHiddenRefresh = true;
        return;
      }
      fetchDashboard({ silent: true, eventVersion: state.latestEventVersion });
    }, 150);
  }

  function pollDashboard() {
    if (document.visibilityState === 'hidden' || state.manualRefreshPromise || state.dashboardPromise || state.refreshTimer) return;
    const wasHidden = state.pendingHiddenRefresh;
    state.pendingHiddenRefresh = false;
    if (wasHidden) fetchHealth();
    return fetchDashboard({ silent: true });
  }

  function connectEvents() {
    // Keep an independent watchdog even when EventSource reports OPEN: a lost
    // notification must not leave the page stale until a manual scan.
    if (!state.pollTimer) state.pollTimer = window.setInterval(pollDashboard, DASHBOARD_REFRESH_MS);
    if (!state.refreshListenersBound) {
      window.addEventListener('focus', pollDashboard);
      document.addEventListener('visibilitychange', pollDashboard);
      state.refreshListenersBound = true;
    }
    if (state.eventSource) return;
    if (!window.EventSource) {
      setConnection('reconnecting', '轮询更新');
      return;
    }
    try {
      const source = new EventSource(EVENTS_URL);
      state.eventSource = source;
      source.onopen = () => { setConnection('online', '实时连接'); pollDashboard(); };
      source.onmessage = event => {
        if (!event.data) return;
        scheduleRefresh(event);
      };
      source.addEventListener('dashboard', scheduleRefresh);
      source.onerror = () => {
        setConnection('reconnecting', '重连中');
      };
    } catch (_) {
      setConnection('offline', '事件流不可用');
    }
  }

  function bindEvents() {
    const advancedButton = $('#advancedFiltersButton');
    if (advancedButton) {
      advancedButton.addEventListener('click', () => {
        const filters = $('#advancedFilters');
        filters.hidden = !filters.hidden;
        advancedButton.setAttribute('aria-expanded', String(!filters.hidden));
      });
      document.addEventListener('keydown', event => {
        const filters = $('#advancedFilters');
        if (event.key !== 'Escape' || filters.hidden || document.querySelector('dialog[open]')) return;
        if (document.activeElement && document.activeElement.closest('.chart-host')) return;
        filters.hidden = true;
        advancedButton.setAttribute('aria-expanded', 'false');
        if (!document.activeElement || document.activeElement === document.body || filters.contains(document.activeElement)) advancedButton.focus();
      });
    }
    const chipHost = $('#activeFilterChips');
    if (chipHost) chipHost.addEventListener('click', event => {
      const button = event.target.closest('[data-clear-filter]');
      if (button) clearFilterChip(button.dataset.clearFilter);
    });
    bindStickyTop();
    $('#updateButton').addEventListener('click', () => {
      const dialog = $('#updateDialog');
      if (!dialog.open) dialog.showModal();
      if (!['available', 'unsupported'].includes(updater.status.state)) requestUpdate('check_for_update');
    });
    $('#updateActionButton').addEventListener('click', () => requestUpdate(updater.status.state === 'available' ? 'start_update' : 'check_for_update'));
    $('#updateCloseIcon').addEventListener('click', () => $('#updateDialog').close());
    $('#updateCloseButton').addEventListener('click', () => $('#updateDialog').close());
    const syncSourceKindUI = kind => {
      const value = String(kind || 'all');
      const select = $('#sourceKindFilter');
      if (select) select.value = value;
      $$('#sourceKindSwitcher button').forEach(button => {
        const active = button.dataset.sourceKind === value;
        button.classList.toggle('is-active', active);
        button.setAttribute('aria-pressed', active ? 'true' : 'false');
      });
    };
    const setSourceKind = kind => {
      const value = String(kind || 'all');
      state.sourceKind = value;
      syncSourceKindUI(value);
      state.provider = state.workspace = state.model = 'all';
      state.tablePage = 1;
      fetchDashboard();
    };
    $$('#rangeControls button').forEach(button => button.addEventListener('click', () => setRange(button.dataset.range)));
    $$('#sourceKindSwitcher button').forEach(button => button.addEventListener('click', () => setSourceKind(button.dataset.sourceKind)));
    $('#sourceKindFilter').addEventListener('change', event => setSourceKind(event.target.value));
    $('#providerFilter').addEventListener('change', event => { state.provider = event.target.value; state.tablePage = 1; fetchDashboard(); });
    $('#workspaceFilter').addEventListener('change', event => { state.workspace = event.target.value; state.tablePage = 1; fetchDashboard(); });
    $('#modelFilter').addEventListener('change', event => { state.model = event.target.value; state.tablePage = 1; fetchDashboard(); });
    $('#resetFilters').addEventListener('click', () => { state.sourceKind = state.provider = state.workspace = state.model = 'all'; syncSourceKindUI('all'); setRange('30'); });
    $('#refreshButton').addEventListener('click', refreshNow);
    $('#exportButton').addEventListener('click', exportCsv);
    $('#retryButton').addEventListener('click', () => fetchDashboard({ refreshQueries: true }));
    $('#themeButton').addEventListener('click', () => { setTheme(state.theme === 'dark' ? 'light' : 'dark', { persist: true }); if (state.data) renderAll(state.data); });
    $('#prevTablePage').addEventListener('click', () => {
      if (!state.data || state.tablePage <= 1) return;
      state.tablePage -= 1;
      renderDailyTable(state.data);
      $('.table-wrap').scrollTop = 0;
    });
    $('#nextTablePage').addEventListener('click', () => {
      if (!state.data) return;
      state.tablePage += 1;
      renderDailyTable(state.data);
      $('.table-wrap').scrollTop = 0;
    });
    window.addEventListener('resize', () => {
      if (!state.data) return;
      clearTimeout(window.__codexResize);
      window.__codexResize = setTimeout(() => {
        if (!$('#view-trends').hidden) {
          renderWorkspace(state.data);
          renderActivity(state.data);
          renderRequestDistribution(state.data);
          renderModelUsage(state.data);
          enhanceChartTooltips();
        }
        window.dispatchEvent(new CustomEvent('codex-dashboard:resize-charts'));
      }, 130);
    });
    window.addEventListener('codex-dashboard:view-change', event => {
      const detail = event.detail || {};
      if (detail.previousView === 'trends' && detail.view !== 'trends') {
        ['#workspaceChart', '#dailyTrendChart', '#hourlyHeatmap', '#requestChart', '#modelUsageChart'].forEach(sel => {
          const el = $(sel);
          if (el) el.innerHTML = '';
        });
      }
      if (detail.view === 'trends' && state.data) {
        renderWorkspace(state.data);
        renderActivity(state.data);
        renderRequestDistribution(state.data);
        renderModelUsage(state.data);
        enhanceChartTooltips();
      } else if (detail.view === 'usage' && state.data) {
        renderDailyTable(state.data);
      }
    });
    window.addEventListener('codex-dashboard:set-cost-mode', event => setCostMode(event.detail && event.detail.mode));
    window.addEventListener('codex-dashboard:set-date-range', event => {
      const detail = event.detail || {};
      if (/^\d{4}-\d{2}-\d{2}$/.test(detail.startDate || '') && /^\d{4}-\d{2}-\d{2}$/.test(detail.endDate || '') && detail.startDate <= detail.endDate) {
        state.range = 'custom'; state.customStartDate = detail.startDate; state.customEndDate = detail.endDate; state.tablePage = 1;
        $$('#rangeControls button').forEach(button => button.classList.remove('is-active'));
        fetchDashboard();
      }
    });
    window.addEventListener('codex-dashboard:set-filters', event => {
      const detail = event.detail || {};
      if (detail.sourceKind !== undefined) { state.sourceKind = String(detail.sourceKind || 'all'); syncSourceKindUI(state.sourceKind); }
      if (detail.provider !== undefined) state.provider = String(detail.provider || 'all');
      if (detail.workspace !== undefined) state.workspace = String(detail.workspace || 'all');
      if (detail.model !== undefined) state.model = String(detail.model || 'all');
      if (/^\d{4}-\d{2}-\d{2}$/.test(detail.startDate || '') && /^\d{4}-\d{2}-\d{2}$/.test(detail.endDate || '') && detail.startDate <= detail.endDate) {
        state.range = 'custom'; state.customStartDate = detail.startDate; state.customEndDate = detail.endDate;
        $$('#rangeControls button').forEach(button => button.classList.remove('is-active'));
      }
      state.tablePage = 1; fetchDashboard();
    });
  }

  function csvCell(value) {
    const text = String(value == null ? '' : value);
    const raw = typeof value === 'string' && /^[\s]*[=+@-]/.test(text) ? "'" + text : text;
    return /[",\r\n]/.test(raw) ? `"${raw.replace(/"/g, '""')}"` : raw;
  }

  async function exportCsv() {
    if (!state.data) return;
    if (state.preferencesPromise) await state.preferencesPromise;
    const fields = ['source_kind', 'date', 'model', 'provider', 'provider_label', 'input_tokens', 'fresh_input_tokens', 'output_tokens', 'cached_input_tokens', 'cache_read_input_tokens', 'cache_hit_rate', 'cache_read_available_count', 'cache_write_input_tokens', 'cache_write_available_count', 'reasoning_output_tokens', 'total_tokens', 'cost_display_mode', 'displayed_cost_usd', 'estimated_cost_usd', 'cost_before_discount_usd', 'cost_after_discount_usd', 'cache_savings_before_discount_usd', 'cache_savings_after_discount_usd', 'ttft_median_ms', 'ttft_p90_ms', 'ttft_sample_count', 'ttft_coverage', 'pricing_status', 'pricing_model', 'pricing_rate_band', 'request_count', 'speed_output_tokens', 'speed_duration_ms', 'speed_sample_count', 'output_tokens_per_second'];
    const rows = rowsForView(state.data.dailyModelUsage)
      .filter(row => state.workspace === 'all' || !row.workspace || row.workspace === state.workspace)
      .sort((a, b) => b.date.localeCompare(a.date) || b.total - a.total)
      .map(row => ({
        source_kind: row.sourceKind,
        date: row.dateAttribution === 'undated_interval' ? '未分日' : row.date,
        model: row.model,
        provider: row.providerId,
        provider_label: row.provider,
        input_tokens: row.input,
        fresh_input_tokens: row.freshInput,
        output_tokens: row.output,
        cached_input_tokens: row.cache,
        cache_read_input_tokens: row.cacheReadInput == null ? '' : row.cacheReadInput,
        cache_hit_rate: row.cacheHitRate == null ? (row.cacheReadInput > 0 ? (row.cache / row.cacheReadInput).toFixed(6) : '') : row.cacheHitRate,
        cache_read_available_count: row.cacheReadAvailableCount == null ? '' : row.cacheReadAvailableCount,
        cache_write_input_tokens: row.cacheWrite,
        cache_write_available_count: row.cacheWriteAvailableCount == null ? '' : row.cacheWriteAvailableCount,
        reasoning_output_tokens: row.reasoning,
        total_tokens: row.total,
        cost_display_mode: state.costMode,
        displayed_cost_usd: row.pricingStatus === 'unpriced' ? '' : (state.costMode === 'before' ? row.costBefore : row.costAfter).toFixed(8),
        estimated_cost_usd: row.pricingStatus === 'unpriced' ? '' : (state.costMode === 'before' ? row.costBefore : row.costAfter).toFixed(8),
        cost_before_discount_usd: row.pricingStatus === 'unpriced' ? '' : row.costBefore.toFixed(8),
        cost_after_discount_usd: row.pricingStatus === 'unpriced' ? '' : row.costAfter.toFixed(8),
        cache_savings_before_discount_usd: row.pricingStatus === 'unpriced' || row.cacheSavingsBefore == null ? '' : toNumber(row.cacheSavingsBefore).toFixed(8),
        cache_savings_after_discount_usd: row.pricingStatus === 'unpriced' || row.cacheSavingsAfter == null ? '' : toNumber(row.cacheSavingsAfter).toFixed(8),
        ttft_median_ms: row.ttftMedianMs == null ? '' : row.ttftMedianMs,
        ttft_p90_ms: row.ttftP90Ms == null ? '' : row.ttftP90Ms,
        ttft_sample_count: row.ttftSampleCount == null ? '' : row.ttftSampleCount,
        ttft_coverage: row.ttftCoverage == null ? '' : row.ttftCoverage,
        pricing_status: row.pricingStatus,
        pricing_model: row.pricingModel || row.model,
        pricing_rate_band: row.pricingRateBand,
        request_count: row.requests,
        speed_output_tokens: row.speedOutputTokens,
        speed_duration_ms: row.speedDurationMs,
        speed_sample_count: row.speedSampleCount,
        output_tokens_per_second: speedRate(row) == null ? '' : speedRate(row)
      }));
    const csv = '\ufeff' + [fields.join(','), ...rows.map(row => fields.map(field => csvCell(row[field])).join(','))].join('\r\n');
    const filename = `codex-token-${dateKey(new Date())}.csv`;
    const button = $('#exportButton');
    const original = button.querySelector('span').textContent;
    try {
      if (window.pywebview && window.pywebview.api && window.pywebview.api.save_csv) {
        const result = await window.pywebview.api.save_csv(filename, csv);
        if (result && result.ok) {
          button.querySelector('span').textContent = '已导出';
          window.setTimeout(() => { button.querySelector('span').textContent = original; }, 1800);
        } else if (result && result.error) {
          showError(`导出失败：${result.error}`);
        }
        return;
      }
      const blob = new Blob([csv], { type: 'text/csv;charset=utf-8' });
      const link = document.createElement('a');
      link.href = URL.createObjectURL(blob);
      link.download = filename;
      document.body.appendChild(link);
      link.click();
      link.remove();
      URL.revokeObjectURL(link.href);
    } catch (error) {
      showError(`导出失败：${error && error.message ? error.message : '未知错误'}`);
    }
  }

  const tooltipBound = new WeakSet();
  const chartNavigationBound = new WeakSet();
  function enhanceChartTooltips() {
    const tooltip = $('#chartTooltip');
    tooltip.hidden = true;
    $$('.chart-host svg title').forEach(title => {
      const target = title.parentElement;
      if (target.tagName.toLowerCase() === 'svg') return;
      target.dataset.tooltip = title.textContent;
      target.setAttribute('tabindex', '0');
      target.setAttribute('aria-label', title.textContent);
      title.remove();
    });
    $$('.heat-cell').forEach(cell => {
      if (cell.title) cell.dataset.tooltip = cell.title;
      cell.removeAttribute('title');
      cell.setAttribute('tabindex', '0');
      cell.setAttribute('aria-label', cell.dataset.tooltip);
    });
    $$('[data-tooltip]').forEach(target => {
      if (tooltipBound.has(target)) return;
      tooltipBound.add(target);
      const show = event => {
        const bounds = target.getBoundingClientRect();
        tooltip.textContent = target.dataset.tooltip;
        tooltip.hidden = false;
        const x = event.clientX ?? bounds.left;
        const y = event.clientY ?? bounds.top;
        tooltip.style.left = `${Math.max(8, Math.min(x + 14, window.innerWidth - tooltip.offsetWidth - 8))}px`;
        tooltip.style.top = `${Math.max(8, Math.min(y + 16, window.innerHeight - tooltip.offsetHeight - 8))}px`;
      };
      target.addEventListener('pointermove', show);
      target.addEventListener('focus', show);
      target.addEventListener('pointerleave', () => { tooltip.hidden = true; });
      target.addEventListener('blur', () => { tooltip.hidden = true; });
      target.addEventListener('keydown', event => { if (event.key === 'Escape') tooltip.hidden = true; });
    });
    $$('.chart-host, .hourly-heatmap').forEach(host => {
      const points = $$('[data-tooltip]', host);
      if (!points.length) return;
      host.setAttribute('role', 'group');
      points.forEach((point, index) => point.setAttribute('tabindex', index === 0 ? '0' : '-1'));
      $$('svg', host).forEach(svg => svg.setAttribute('role', 'group'));
      if (chartNavigationBound.has(host)) return;
      chartNavigationBound.add(host);
      host.addEventListener('keydown', event => {
        if (!['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown', 'Home', 'End'].includes(event.key)) return;
        const items = $$('[data-tooltip]', host);
        const index = items.indexOf(event.target);
        if (index < 0) return;
        event.preventDefault();
        const next = event.key === 'Home' ? 0 : event.key === 'End' ? items.length - 1 : (index + (['ArrowLeft', 'ArrowUp'].includes(event.key) ? -1 : 1) + items.length) % items.length;
        items.forEach((point, i) => point.setAttribute('tabindex', i === next ? '0' : '-1'));
        items[next].focus();
      });
    });
  }

  function dashboardSnapshot() {
    const endDate = state.range === 'custom' ? state.customEndDate : (state.data && state.data.localDate) || dateKey(new Date());
    let startDate = state.range === 'custom' ? state.customStartDate : '';
    if (!startDate && state.range !== 'all') {
      const days = Math.max(1, toNumber(state.range));
      const date = new Date(`${endDate}T12:00:00`);
      date.setDate(date.getDate() - days + 1);
      startDate = dateKey(date);
    }
    return { range: state.range, startDate, endDate, sourceKind: state.sourceKind, provider: state.provider, workspace: state.workspace, model: state.model, costMode: state.costMode };
  }

  function setCostMode(mode, { persist = true } = {}) {
    state.costMode = mode === 'before' ? 'before' : 'after';
    if (persist) {
      state.costModeEdited = true;
      try { localStorage.setItem('codex-token-cost-mode', state.costMode); } catch (_) { /* browser storage is optional */ }
      if (state.preferencesLoaded || !state.preferencesPromise) saveDesktopCostMode();
    }
    if (state.data) renderAll(state.data);
    window.dispatchEvent(new CustomEvent('codex-dashboard:cost-mode', { detail: { mode: state.costMode } }));
  }

  window.CodexDashboard = {
    getState: dashboardSnapshot,
    getData: () => state.data,
    getCostMode: () => state.costMode,
    setCostMode,
    setRange: value => setRange(value),
    setDateRange: (startDate, endDate) => window.dispatchEvent(new CustomEvent('codex-dashboard:set-date-range', { detail: { startDate, endDate } })),
    setFilters: filters => window.dispatchEvent(new CustomEvent('codex-dashboard:set-filters', { detail: filters || {} })),
    refresh: () => fetchDashboard({ refreshQueries: true }),
    exportCsv: () => exportCsv(),
    enhanceChartTooltips,
    dateTickIndexes,
    formatCurrency,
    formatCurrencyDetailed,
    formatNumber,
    formatCompact,
    formatCachePercent: (value, available) => cacheMetrics.formatPercent(value, available)
  };

  window.addEventListener('pywebviewready', loadDesktopPreferences);
  window.addEventListener('pywebviewready', initializeUpdater);
  document.addEventListener('DOMContentLoaded', initializeUpdater, { once: true });
  document.addEventListener('data-settings:refresh', () => { fetchDashboard({ refreshQueries: true }); fetchHealth(); });
  loadDesktopPreferences();
  startHealthPolling();
  setTheme(state.theme);
  bindEvents();
  initializeUpdater();
  renderEmptyDashboard();
  fetchDashboard();
  connectEvents();
})();
