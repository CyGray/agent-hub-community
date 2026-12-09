/* Usage pane: remaining 5-hour and weekly windows per agent, in one place. */
(() => {
  const escape = value => String(value ?? '').replace(/[&<>"']/g, char => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[char]));
  const AUTO_MS = 60000;
  const CACHE_KEY = 'usage_cache';
  const state = {data:null, error:'', loading:false, open:false, auto:false, timer:null, token:0};
  let deps = {request:null, stored:() => '', save:() => {}};

  function relative(iso, now = Date.now()) {
    const time = Date.parse(iso || '');
    if (!Number.isFinite(time)) return '';
    const seconds = Math.max(0, Math.round((now - time) / 1000));
    if (seconds < 45) return 'just now';
    const minutes = Math.round(seconds / 60);
    if (minutes < 60) return `${minutes}m ago`;
    const hours = Math.round(minutes / 60);
    return hours < 24 ? `${hours}h ago` : `${Math.round(hours / 24)}d ago`;
  }

  function countdown(iso, now = Date.now()) {
    const time = Date.parse(iso || '');
    if (!Number.isFinite(time)) return '';
    const minutes = Math.ceil((time - now) / 60000);
    if (minutes <= 0) return 'reset now';
    const days = Math.floor(minutes / 1440), hours = Math.floor((minutes % 1440) / 60), rest = minutes % 60;
    if (days) return hours ? `${days}d ${hours}h` : `${days}d`;
    if (hours) return rest ? `${hours}h ${rest}m` : `${hours}h`;
    return `${rest}m`;
  }

  const round = value => Number.isInteger(value) ? String(value) : String(Math.round(value * 100) / 100);

  const listeners = new Set();
  function notify() {for (const fn of listeners) {try {fn(state.data);} catch {}}}
  function onUpdate(fn) {listeners.add(fn); return () => listeners.delete(fn);}
  function getData() {return state.data;}

  // The last good payload is kept so a refresh can show the previous numbers
  // immediately instead of blanking the pane while the request is in flight.
  function loadCache() {
    try {
      const parsed = JSON.parse(deps.stored(CACHE_KEY, '') || 'null');
      return parsed && Array.isArray(parsed.agents) ? parsed : null;
    } catch {return null;}
  }

  function saveCache(data) {
    try {deps.save(CACHE_KEY, JSON.stringify(data));} catch {}
  }

  // Uses the 5h window or smallest possible limit as basis for an agent's indicator.
  function getAgentWindowBasis(agentEntry, model) {
    if (!agentEntry || !Array.isArray(agentEntry.groups)) return null;
    const windows = [];
    for (const group of agentEntry.groups) {
      for (const win of (group.windows || [])) {
        if (Number.isFinite(win.remainingPercent)) {
          windows.push({
            groupName: group.name || '',
            key: win.key || '',
            label: win.label || '',
            remainingPercent: Math.max(0, Math.min(100, win.remainingPercent)),
            windowMinutes: Number.isFinite(win.windowMinutes) ? win.windowMinutes : null,
            resetsAt: win.resetsAt || null,
            exceeded: Boolean(win.exceeded),
          });
        }
      }
    }
    if (!windows.length) return null;

    let pool = windows;
    // If a model is specified, filter pool to matching group if applicable
    if (model) {
      const m = String(model).toLowerCase();
      const matched = windows.filter(w => {
        const g = w.groupName.toLowerCase();
        if (m.includes('claude') || m.includes('gpt')) return g.includes('claude') || g.includes('gpt');
        if (m.includes('gemini')) return g.includes('gemini');
        return false;
      });
      if (matched.length > 0) pool = matched;
    }

    // Prefer 5-hour rolling limit (key '5h', label containing '5-hour', or duration <= 300 minutes)
    const fiveHour = pool.filter(w =>
      w.key === '5h' ||
      /5\s*-?\s*h(?:our)?/i.test(w.label) ||
      (w.windowMinutes !== null && w.windowMinutes <= 300)
    );
    const candidates = fiveHour.length > 0 ? fiveHour : pool;

    // Sort by smallest window duration first, then smallest remaining limit percentage
    candidates.sort((a, b) => {
      const durA = a.windowMinutes ?? 999999, durB = b.windowMinutes ?? 999999;
      if (durA !== durB) return durA - durB;
      return a.remainingPercent - b.remainingPercent;
    });

    const chosen = candidates[0];
    return {
      agent: agentEntry.agent,
      agentLabel: agentEntry.label || agentEntry.agent,
      remainingPercent: chosen.remainingPercent,
      label: chosen.label,
      groupName: chosen.groupName,
      windowMinutes: chosen.windowMinutes,
      resetsAt: chosen.resetsAt,
      exceeded: chosen.exceeded,
    };
  }

  function getIndicator(agent, model, overrideData) {
    const data = overrideData || state.data;
    if (!data || !Array.isArray(data.agents)) return null;
    const normalized = agent === 'cmdc' ? 'cmd' : agent;
    const entry = data.agents.find(a => a.agent === normalized);
    if (!entry) return null;
    if (!entry.ok) {
      return {
        agent: normalized,
        agentLabel: entry.label || normalized,
        error: entry.error || 'Usage is unavailable.',
        remainingPercent: null,
      };
    }
    return getAgentWindowBasis(entry, model);
  }

  function skeletonMarkup() {
    const card = '<section class="usage-agent usage-skeleton" aria-hidden="true">'
      + '<div class="usage-skeleton-line usage-skeleton-title"></div>'
      + '<div class="usage-skeleton-line"></div>'
      + '<div class="usage-skeleton-bar"></div>'
      + '<div class="usage-skeleton-line usage-skeleton-short"></div></section>';
    return `<div class="usage-skeleton-wrap" role="status" aria-label="Reading usage limits">${card.repeat(2)}</div>`;
  }

  function windowMarkup(item, now) {
    const remaining = Number.isFinite(item.remainingPercent) ? Math.max(0, Math.min(100, item.remainingPercent)) : null;
    const level = remaining === null ? 'unknown' : remaining <= 10 ? 'low' : remaining <= 30 ? 'warn' : 'ok';
    const amount = item.cap ? ` · ${round(item.used ?? 0)} of ${round(item.cap)} used` : '';
    const reset = item.resetsAt ? `Resets in ${countdown(item.resetsAt, now)}` : 'No reset time reported';
    return `<div class="usage-window usage-${level}" data-window="${escape(item.key)}">`
      + `<div class="usage-window-head"><span class="usage-window-label">${escape(item.label)}</span>`
      + `<span class="usage-window-value">${remaining === null ? 'Unavailable' : `${remaining}% left`}</span></div>`
      + `<div class="usage-bar" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${remaining ?? 0}" aria-label="${escape(item.label)} remaining">`
      + `<span style="width:${remaining ?? 0}%"></span></div>`
      + `<p class="usage-window-meta">${escape(reset + amount)}</p></div>`;
  }

  function agentMarkup(agent, now) {
    const plan = agent.plan ? `${escape(agent.plan)} · ` : '';
    const head = `<header class="usage-agent-head"><span class="usage-agent-name">${escape(agent.label || agent.agent)}</span>`
      + `<span class="usage-agent-meta">${plan}${escape(agent.fetchedAt ? `updated ${relative(agent.fetchedAt, now)}` : '')}</span></header>`;
    if (!agent.ok) {
      return `<section class="usage-agent usage-agent-error" data-agent="${escape(agent.agent)}">${head}`
        + `<p class="usage-error" role="alert">${escape(agent.error || 'Usage is unavailable.')}</p></section>`;
    }
    const groups = (agent.groups || []).map(group => '<div class="usage-group">'
      + (group.name ? `<p class="usage-group-name">${escape(group.name)}</p>` : '')
      + (group.windows || []).map(item => windowMarkup(item, now)).join('') + '</div>').join('');
    return `<section class="usage-agent" data-agent="${escape(agent.agent)}">${head}${groups}`
      + (agent.note ? `<p class="usage-note">${escape(agent.note)}</p>` : '') + '</section>';
  }

  function markup(data, now = Date.now()) {
    const agents = Array.isArray(data?.agents) ? data.agents : [];
    if (!agents.length) return '<p class="empty">No agent usage was returned.</p>';
    return agents.map(agent => agentMarkup(agent, now)).join('');
  }

  function setStatus(text, kind) {
    const element = document.getElementById('usage-status');
    if (!element) return;
    element.textContent = text;
    element.dataset.state = kind || '';
  }

  function render() {
    const body = document.getElementById('usage-body');
    if (!body) return;
    const dialog = document.getElementById('usage-dialog');
    if (dialog) dialog.dataset.loading = state.loading ? 'true' : 'false';
    const button = document.getElementById('usage-refresh');
    if (button) button.disabled = state.loading;
    if (state.data) body.innerHTML = markup(state.data, Date.now());
    else if (state.loading) body.innerHTML = skeletonMarkup();
    else body.innerHTML = `<p class="empty">${escape(state.error || 'Usage is unavailable.')}</p>`;
  }

  async function refresh(force = false) {
    if (state.loading || !deps.request) return;
    state.loading = true; state.error = ''; render();
    const token = ++state.token;
    try {
      const data = await deps.request(`/api/usage${force ? '?refresh=1' : ''}`);
      if (token !== state.token) return;
      state.data = data;
      saveCache(data);
      notify();
      setStatus(`Updated ${relative(data.fetchedAt, Date.now())}`, 'ok');
    } catch (error) {
      if (token !== state.token) return;
      state.error = error.message || 'Usage is unavailable.';
      setStatus(state.error, 'error');
    } finally {state.loading = false; render();}
  }

  let bgTimer = null;
  const BG_INTERVAL = 300000;

  async function backgroundRefresh(force = false) {
    if (state.loading || state.open || !deps.request) return;
    if (typeof document !== 'undefined' && document.hidden && !force) return;
    if (!force && state.data?.fetchedAt) {
      const age = Date.now() - Date.parse(state.data.fetchedAt);
      if (age < 45000) return;
    }
    const token = ++state.token;
    try {
      const data = await deps.request(`/api/usage${force ? '?refresh=1' : ''}`);
      if (token !== state.token) return;
      state.data = data;
      saveCache(data);
      notify();
    } catch {}
  }

  function startBackgroundPolling() {
    if (bgTimer || typeof setInterval === 'undefined') return;
    bgTimer = setInterval(() => {
      if (typeof document !== 'undefined' && !document.hidden && !state.open) {
        void backgroundRefresh(false);
      }
    }, deps.bgMs || BG_INTERVAL);
  }

  function autoEnabled() {return deps.stored('usage_auto', 'false') === 'true';}

  function schedule() {
    clearTimeout(state.timer); state.timer = null;
    if (!state.auto || !state.open || document.hidden) return;
    state.timer = setTimeout(() => {state.timer = null; void refresh(true).then(schedule);}, deps.autoMs || AUTO_MS);
  }

  function setAuto(on) {
    state.auto = Boolean(on);
    deps.save('usage_auto', state.auto ? 'true' : 'false');
    const input = document.getElementById('usage-auto');
    if (input) input.checked = state.auto;
    schedule();
  }

  function open() {
    state.open = true;
    const input = document.getElementById('usage-auto');
    if (input) input.checked = state.auto;
    setStatus(state.data ? 'Refreshing…' : state.auto ? 'Auto-refresh is on while this pane is open.' : 'Remaining 5-hour and weekly limits for every agent.', '');
    render();
    void refresh(false).then(schedule);
  }

  function close() {
    state.open = false;
    clearTimeout(state.timer); state.timer = null;
  }

  function bind() {
    const dialog = document.getElementById('usage-dialog');
    if (dialog) dialog.addEventListener('close', close);
    const trigger = document.getElementById('usage');
    if (trigger) trigger.onclick = () => {if (dialog && !dialog.open) dialog.showModal(); open();};
    const button = document.getElementById('usage-refresh');
    if (button) button.onclick = () => void refresh(true);
    const input = document.getElementById('usage-auto');
    if (input) {input.checked = state.auto; input.onchange = () => setAuto(input.checked);}
    if (typeof document !== 'undefined') {
      document.addEventListener('visibilitychange', () => {
        schedule();
        if (!document.hidden && !state.open && state.data?.fetchedAt) {
          const age = Date.now() - Date.parse(state.data.fetchedAt);
          if (age >= 300000) void backgroundRefresh(false);
        }
      });
    }
  }

  function init(options = {}) {
    deps = {...deps, ...options};
    state.auto = autoEnabled();
    state.data = loadCache();
    notify();
    bind();
    startBackgroundPolling();
  }

  const api = {init, open, close, refresh, backgroundRefresh, setAuto, schedule, markup, relative, countdown, getAgentWindowBasis, getIndicator, onUpdate, getData, AUTO_MS};
  if (typeof module !== 'undefined') module.exports = api;
  if (typeof window !== 'undefined') window.HubUsage = api;
})();
