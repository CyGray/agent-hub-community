'use strict';
const $ = selector => document.querySelector(selector);
const $$ = selector => [...document.querySelectorAll(selector)];
const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const agents = {codex:'Codex', agy:'Antigravity', cmd:'Command Code', cmdc:'Command Code', claude:'Claude'};
const archiveIcon = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 7.5h16M5 7.5l1 12h12l1-12M8 4h8l1 3.5H7L8 4zM9 12h6"/></svg>';
const restoreIcon = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 8h16v11H4zM4 8l2-3h12l2 3M12 16v-5m0 0-2 2m2-2 2 2"/></svg>';
const copyIcon = '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="9" y="9" width="13" height="13" rx="2" ry="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>';
const checkIcon = '<svg viewBox="0 0 24 24" aria-hidden="true"><polyline points="20 6 9 17 4 12"/></svg>';
const icon = agent => `/icons/${agent === 'cmdc' ? 'cmd' : Object.hasOwn(agents, agent) ? agent : 'codex'}.svg`;
const codexCommands = [
  ['/resume','Resume selected saved session','Hub'],
  ['/status','Show model, access, directory, and tmux state','Hub'],
  ['/model','Set model for the next Hub turn','Hub'],
  ['/reasoning','Set reasoning effort for the next Hub turn','Hub'],
  ['/compact','Compact conversation context','Terminal'],
  ['/usage','Show usage limits','Terminal'],
  ['/fast','Toggle fast mode for the next Hub turn','Hub'],
  ['/ide','Include current IDE context','Terminal'],
  ['/permissions','Change Codex permissions','Terminal'],
  ['/keymap','Change TUI shortcuts','Terminal'],
  ['/vim','Toggle Vim mode','Terminal'],
  ['/experimental','Toggle experimental features','Terminal'],
  ['/approve','Approve one recent auto-review retry','Terminal'],
  ['/review','Review the current worktree','Terminal'],
  ['/fork','Fork this Codex thread','Terminal'],
  ['/new','Start a new Codex thread','Terminal'],
  ['/rename','Rename this conversation','Hub'],
  ['/archive','Archive this conversation','Hub'],
  ['/stop','Stop the current Hub turn','Hub'],
  ['/help','Show Codex commands','Hub'],
];
let deferredInstallPrompt = null;
const standalone = () => matchMedia('(display-mode: standalone)').matches || navigator.standalone === true;
function renderInstallAction() {const button = $('#install-app'); if (button) button.hidden = standalone() || !deferredInstallPrompt;}
window.addEventListener('beforeinstallprompt', event => {event.preventDefault(); deferredInstallPrompt = event; renderInstallAction();});
window.addEventListener('appinstalled', () => {deferredInstallPrompt = null; renderInstallAction();});
const state = {threads:[], projects:[], projectBranches:new Map(), branchPickerOpen:false, branchPickerQuery:'', selected:null, draft:null, messages:new Map(), queuedMessages:new Map(), promptSignature:null, cursor:0, before:null, source:null, streamTimer:null, token:0, loading:false, sending:false, models:{codex:null,agy:null,cmd:null,claude:null}, modelsLoading:false, archived:false, sort:'tasks', query:'', expanded:new Set(), loadedMore:new Set(), listSignature:'', loaded:false,devSending:false,devLogs:[],devCursor:0,tab:'conversation',retry:null,attachments:new Map(),terminal:{id:null,term:null,fit:null,ws:null,resizeObserver:null,ctrl:false,status:'idle',error:'',reconnectTimer:null,reconnectAttempts:0,stableTimer:null,resizeTimer:null,lastResize:null,decoder:null,hadError:false},terminalResuming:false,git:{id:null,loading:false,error:'',data:null,path:null,staged:false,diff:null,diffLoading:false},subagentViewer:{parentId:null,subagentId:null,loading:false,error:'',subagent:null,messages:[],expanded:false,filter:'all',panelCollapsed:false,mobileOpen:false,requestSeq:0,liveSignature:''}};
const defaultModels = {
  codex: [
    {id:'gpt-6.1-sol',label:'GPT-6.1 Sol (Recommended)'},
    {id:'gpt-6-astra',label:'GPT-6 Astra'},
    {id:'gpt-6-sol',label:'GPT-6 Sol'},
    {id:'gpt-6-luna',label:'GPT-6 Luna'},
    {id:'gpt-5.6-sol',label:'GPT-5.6 Sol'},
    {id:'gpt-5.6-terra',label:'GPT-5.6 Terra'},
    {id:'gpt-5.6-luna',label:'GPT-5.6 Luna'},
  ],
  agy: [
    {id:'gemini-3.8-flash-high',label:'Gemini 3.8 Flash (High)'},
    {id:'gemini-3.7-flash-high',label:'Gemini 3.7 Flash (High)'},
    {id:'claude-sonnet-4-6',label:'Claude Sonnet 4.6 (Thinking)'},
    {id:'claude-opus-4-6-thinking',label:'Claude Opus 4.6 (Thinking)'},
    {id:'gpt-oss-120b-medium',label:'GPT-OSS 120B (Medium)'},
  ],
  cmd: [
    {id:'claude-sonnet-5-5',label:'Claude Sonnet 5.5 (Recommended)'},
    {id:'claude-sonnet-5',label:'Claude Sonnet 5'},
    {id:'claude-sonnet-4-6',label:'Claude Sonnet 4.6'},
    {id:'claude-opus-5-5',label:'Claude Opus 5.5'},
    {id:'claude-haiku-4-5',label:'Claude Haiku 4.5'},
    {id:'gpt-6-astra',label:'GPT-6 Astra'},
    {id:'gpt-6.1-sol',label:'GPT-6.1 Sol'},
    {id:'gpt-6-sol',label:'GPT-6 Sol'},
    {id:'gpt-5.6-sol',label:'GPT-5.6 Sol'},
    {id:'gpt-5.5',label:'GPT-5.5'},
  ],
  claude: [
    {id:'opus',label:'Opus (Latest)'},
    {id:'sonnet',label:'Sonnet (Latest)'},
    {id:'haiku',label:'Haiku (Latest)'},
    {id:'fable',label:'Fable (Latest)'},
  ],
};
const reasoningOptions = ['default','none','minimal','low','medium','high','xhigh','max','ultra'];
const NEW_DRAFT_KEY = 'new_draft';
const stored = (key, fallback = '') => {try {return localStorage.getItem(`hub:${key}`) ?? fallback;} catch {return fallback;}};
const save = (key, value) => {try {if (value === null) localStorage.removeItem(`hub:${key}`); else localStorage.setItem(`hub:${key}`, value);} catch {}};
const selected = () => state.draft?.id === state.selected ? state.draft : state.threads.find(t => t.id === state.selected);
const busy = t => t && ['running','queued','waiting'].includes(t.status);
function persistNewDraft(t = selected(), prompt = $('#message-input')?.value || '') {
  if (!t?.draft) return;
  t.prompt = prompt;
  save(NEW_DRAFT_KEY, JSON.stringify({id:t.id,title:t.title,project_id:t.project_id,project_name:t.project_name,agent:t.agent,model:t.model,reasoning_effort:t.reasoning_effort,service_tier:t.service_tier,read_only:t.read_only,permission_mode:t.permission_mode,branch_mode:t.branch_mode || 'worktree',branch:t.branch || null,branch_user_set:Boolean(t._branchUserSet),prompt,createRequestId:t.createRequestId || null,createRequest:t.createRequest || null}));
}
function validPendingCreateRequest(t) {
  const request = t?.createRequest;
  return Boolean(t?.createRequestId && request && typeof request === 'object' && !Array.isArray(request)
    && request.requestId === t.createRequestId && typeof request.projectId === 'string' && request.projectId
    && typeof request.agent === 'string' && typeof request.prompt === 'string'
    && Object.hasOwn(request, 'readOnly') && typeof request.permissionMode === 'string'
    && Object.hasOwn(request, 'model') && Object.hasOwn(request, 'reasoningEffort') && Object.hasOwn(request, 'serviceTier'));
}
function notify(text) {$('#toast').textContent = text; $('#toast').classList.add('show'); clearTimeout(notify.timer); notify.timer = setTimeout(() => $('#toast').classList.remove('show'), 5000);}
function renderRetry() {
  const banner = $('#retry-banner'); if (!banner) return;
  banner.hidden = !state.retry; if (!state.retry) return;
  $('#retry-text').textContent = state.retry.message;
  const action = $('#retry-action'); if (action) action.hidden = !state.retry.retry;
  const download = $('#retry-download');
  if (download) {download.hidden = !state.retry.download; if (state.retry.download) download.textContent = state.retry.download.label || 'Download audio';}
}
function showRetry(message, retry, download = null) {state.retry = {message,retry,download}; renderRetry();}
function clearRetry() {state.retry = null; renderRetry();}
function connection(live) {$('#connection').textContent = live ? 'Connected' : 'Reconnecting…'; $('#connection-dot').className = `dot ${live ? 'connected' : 'pending'}`;}
async function api(path, body, method = body === undefined ? 'GET' : 'POST', options = {}) {
  const defaultTimeout = path.startsWith('/api/transcribe') || path.startsWith('/api/uploads') ? 120000 : method === 'GET' ? 15000 : 90000;
  const timeoutMs = options?.timeoutMs ?? defaultTimeout;
  const controller = typeof AbortController === 'function' ? new AbortController() : null;
  let timedOut = false, timer = null, abortCleanup = null;
  if (controller && options?.signal) {
    if (options.signal.aborted) controller.abort(options.signal.reason);
    else {
      const onAbort = () => controller.abort(options.signal.reason);
      options.signal.addEventListener('abort', onAbort, {once: true});
      abortCleanup = () => options.signal.removeEventListener('abort', onAbort);
    }
  }
  if (controller && timeoutMs > 0) {
    timer = setTimeout(() => {timedOut = true; controller.abort();}, timeoutMs);
  }
  const headers = {...(options?.headers || {})};
  if (options?.ifNoneMatch) headers['If-None-Match'] = options.ifNoneMatch;
  const fetchOptions = method === 'GET'
    ? {signal: controller?.signal, ...(Object.keys(headers).length ? {headers} : {})}
    : {method, headers: {'Content-Type': 'application/json', ...headers}, body: body === undefined ? undefined : JSON.stringify(body), signal: controller?.signal};
  try {
    let response;
    try {response = await fetch(path, fetchOptions);}
    catch (err) {
      if (timedOut) {const e = new Error('Request timed out. Your draft is saved; retry to check the same request.'); e.name = 'TimeoutError'; throw e;}
      if (err?.name === 'AbortError' || options?.signal?.aborted) throw err;
      throw new Error('Connection interrupted. Your draft is saved. Retry to check the same request.');
    }
    const etag = response.headers?.get?.('ETag');
    if (etag && options?.onEtag) options.onEtag(etag);
    if (options?.ifNoneMatch && response.status === 304) return {notModified: true};
    if (response.status === 204) return null;
    let data;
    try {data = await response.json();}
    catch (err) {
      if (timedOut) {const e = new Error('Request timed out. Your draft is saved; retry to check the same request.'); e.name = 'TimeoutError'; throw e;}
      if (err?.name === 'AbortError' || options?.signal?.aborted) throw err;
      throw new Error('Response not confirmed. Your draft is saved; retry to check the same request.');
    }
    if (!response.ok) {const error = new Error(data.error || 'Request failed'); error.status = response.status; throw error;}
    return data;
  } finally {
    clearTimeout(timer);
    abortCleanup?.();
  }
}
function requestBody(key, body) {
  const signature = JSON.stringify(body);
  try {const previous = JSON.parse(stored(`request:${key}`, '{}')); if (previous.signature === signature) return {...body, requestId:previous.id};} catch {}
  const id = crypto.randomUUID?.() || `${Date.now()}-${Math.random().toString(36).slice(2)}`; save(`request:${key}`, JSON.stringify({signature,id}));
  return {...body, requestId:id};
}
function dot(status, label = status) {return `<span class="dot status-dot ${esc(status)}" role="img" aria-label="${esc(label)}" title="${esc(label)}"></span>`;}
function activity(t) {return t.activity_status || (t.status === 'running' ? 'working' : ['queued','waiting'].includes(t.status) ? 'pending' : ['failed','blocked'].includes(t.status) ? 'blocked' : 'idle');}
// A spawned subagent reports to its parent, not to the person. It stays visible in
// the tree and the right-hand panel, but never drives project dots, notifications,
// review, or "Needs you" counts.
function isSubagent(t) {return Boolean(t && t.spawn_role === 'subagent');}
// A finished subagent has no further business in navigation: it is hidden from the
// tree, its parent's children list, and the Subagents panel. The conversation still
// opens from a direct #task link or search, and the parent can read it through the
// Hub tools. A new turn makes it visible again.
function isSubagentDone(t) {
  return isSubagent(t) && (Boolean(t.agent_done_at) || ['finished','failed','stopped'].includes(t.status));
}
function hiddenSubagent(t, byId) {
  let current = t, guard = 0;
  while (current && guard++ < 20) {
    if (isSubagentDone(current)) return true;
    current = current.parent_task_id ? byId.get(current.parent_task_id) : null;
  }
  return false;
}
function completed(t) {return ['completed','finished'].includes(t.status);}
// A thread is done when the agent said so through the hub_mark_done tool, not merely
// because a turn ended. An idle turn the agent never declared stays idle.
function agentDeclaredDone(t) {return Boolean(t.agent_done_at);}
function completionStamp(t) {return t.agent_done_at || t.updated_at || t.finished_at || t.status || '';}
function doneSeen(t) {
  if (t?.completion_stamp && t?.reviewed_completion_stamp === t.completion_stamp) return true;
  const stamp = completionStamp(t);
  return !stamp || stored(`seen:${t.id}`) === stamp;
}
function markSeen(t) {if (agentDeclaredDone(t)) {const stamp = completionStamp(t); if (stamp) save(`seen:${t.id}`, stamp);}}
function indicator(t) {const status = activity(t); return status === 'idle' && agentDeclaredDone(t) && (!doneSeen(t) || t.review_required) ? 'done' : status;}
function isFinishedTask(t) {return completed(t) || indicator(t) === 'done';}
function isPendingTask(t) {return !isFinishedTask(t) && (activity(t) === 'pending' || activity(t) === 'working' || ['queued','waiting','pending','running'].includes(t.status) || ['pending','working'].includes(t.activity_status));}
function threadRank(t) {return {pending:0, blocked:1, working:2, done:3}[indicator(t)] ?? 4;}
const threadNotificationTracker = new Map();
let notificationTrackerInitialized = false;
let pushDelivery = 'unknown';
const PUSH_SETUP_TIMEOUT_MS = 2500;

function notificationsSupported() {return typeof window !== 'undefined' && 'Notification' in window;}
function notificationsAllowed() {return notificationsSupported() && Notification.permission === 'granted';}
function notificationsEnabled() {if (!notificationsAllowed()) return false; return stored('notifications_enabled', 'true') === 'true';}
function supportsWebPush() {return Boolean('serviceWorker' in navigator && 'PushManager' in window && (isSecureContext || location.hostname === 'localhost' || location.hostname === '127.0.0.1'));}
function applicationServerKey(value) {const base64 = String(value).replace(/-/g,'+').replace(/_/g,'/').padEnd(Math.ceil(value.length / 4) * 4,'='); return Uint8Array.from(atob(base64),char => char.charCodeAt(0));}
function pushSetupWait(promise, step) {
  let timer;
  return Promise.race([
    Promise.resolve(promise),
    new Promise((_, reject) => {timer = setTimeout(() => reject(new Error(`${step} timed out after ${PUSH_SETUP_TIMEOUT_MS / 1000} seconds.`)), PUSH_SETUP_TIMEOUT_MS);}),
  ]).finally(() => clearTimeout(timer));
}
async function syncPushSubscription(enabled) {
  pushDelivery = enabled ? 'foreground' : 'off'; updateNotificationUI();
  if (!supportsWebPush()) {pushDelivery = enabled ? 'foreground' : 'off'; updateNotificationUI(); if (enabled) throw new Error('Browser alerts are on for this tab, but background push is unavailable in this browser.'); return;}
  const registration = await pushSetupWait(navigator.serviceWorker.ready, 'Service worker setup');
  let subscription = await pushSetupWait(registration.pushManager.getSubscription(), 'Push subscription lookup');
  if (!enabled) {
    if (subscription) {
      const endpoint = subscription.endpoint;
      let deleteError = null;
      try {await api('/api/push/subscriptions', {endpoint}, 'DELETE');} catch (error) {deleteError = error;}
      await subscription.unsubscribe();
      pushDelivery = 'off'; updateNotificationUI();
      if (deleteError) throw deleteError;
    }
    pushDelivery = 'off'; updateNotificationUI(); return;
  }
  if (!subscription) {
    const {publicKey} = await api('/api/push/vapid-public-key');
    if (!publicKey) throw new Error('The server has not configured background push.');
    subscription = await pushSetupWait(registration.pushManager.subscribe({userVisibleOnly:true, applicationServerKey:applicationServerKey(publicKey)}), 'Push subscription setup');
  }
  try {await api('/api/push/subscriptions', subscription.toJSON());}
  catch (error) {if (subscription) await subscription.unsubscribe().catch(() => {}); throw error;}
  pushDelivery = 'enabled'; updateNotificationUI();
}
async function restorePushSubscription() {
  if (!notificationsEnabled() || !supportsWebPush()) return;
  try {
    const registration = await pushSetupWait(navigator.serviceWorker.ready, 'Service worker setup');
    const subscription = await pushSetupWait(registration.pushManager.getSubscription(), 'Push subscription lookup');
    if (subscription) {await api('/api/push/subscriptions', subscription.toJSON()); pushDelivery = 'enabled';}
    else pushDelivery = 'foreground';
  } catch {pushDelivery = 'foreground';}
  updateNotificationUI();
}
const BELL_ICON = '<svg class="bell-icon" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 8a6 6 0 0 1 12 0c0 7 3 9 3 9H3s3-2 3-9"/><path d="M10.3 21a1.94 1.94 0 0 0 3.4 0"/></svg>';
const BELL_OFF_ICON = '<svg class="bell-icon bell-off" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M8.7 3A6 6 0 0 1 18 8a21.3 21.3 0 0 0 .6 5"/><path d="M17 17H3s3-2 3-9a4.67 4.67 0 0 1 .3-1.7"/><path d="M10.3 21a1.94 1.94 0 0 0 3.4 0"/><line x1="2" y1="2" x2="22" y2="22"/></svg>';

let sharedAudioCtx = null;
function playNotificationChime(isAttention = false) {
  try {
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (!AudioCtx) return;
    if (!sharedAudioCtx || sharedAudioCtx.state === 'closed') sharedAudioCtx = new AudioCtx();
    const ctx = sharedAudioCtx;
    if (ctx.state === 'suspended' && typeof ctx.resume === 'function') Promise.resolve(ctx.resume()).catch(() => {});
    const now = ctx.currentTime;
    const osc = ctx.createOscillator();
    const gain = ctx.createGain();
    osc.connect(gain);
    gain.connect(ctx.destination);
    if (isAttention) {
      osc.frequency.setValueAtTime(659.25, now);
      osc.frequency.setValueAtTime(880, now + 0.12);
      gain.gain.setValueAtTime(0.12, now);
      gain.gain.exponentialRampToValueAtTime(0.001, now + 0.35);
      osc.start(now);
      osc.stop(now + 0.35);
    } else {
      osc.frequency.setValueAtTime(523.25, now);
      osc.frequency.setValueAtTime(659.25, now + 0.1);
      osc.frequency.setValueAtTime(783.99, now + 0.2);
      gain.gain.setValueAtTime(0.1, now);
      gain.gain.exponentialRampToValueAtTime(0.001, now + 0.45);
      osc.start(now);
      osc.stop(now + 0.45);
    }
  } catch {}
}

async function pushNotification(title, options = {}) {
  if (!notificationsEnabled()) return;
  const isAttention = options.requireInteraction || options.tag?.includes('attention');
  playNotificationChime(isAttention);

  const payload = {
    icon: '/icon-192.png',
    badge: '/badge-96.png',
    ...options,
  };

  try {
    if ('serviceWorker' in navigator) {
      const reg = await Promise.race([
        navigator.serviceWorker.ready,
        new Promise(resolve => setTimeout(() => resolve(null), 300)),
      ]);
      if (reg && reg.showNotification) {
        await reg.showNotification(title, payload);
        return;
      }
    }
  } catch {}

  try {
    const n = new Notification(title, payload);
    if (options.data?.url) {
      n.onclick = () => {
        window.focus();
        const url = options.data.url;
        if (url.startsWith('#')) location.hash = url;
        else location.href = url;
        n.close();
      };
    }
  } catch (err) {
    console.warn('Notification error:', err);
  }
}

function updateNotificationUI() {
  const toggle = $('#notification-toggle');
  const banner = $('#notification-banner');
  if (!notificationsSupported()) {
    if (toggle) toggle.hidden = true;
    if (banner) banner.hidden = true;
    return;
  }

  if (toggle) {
    toggle.hidden = false;
    const perm = Notification.permission;
    let icon = BELL_ICON;
    let label = 'Enable alerts';
    let title = 'Enable browser alerts for questions and errors';
    let cls = 'menu-action notification-toggle';
    if (perm === 'granted') {
      const enabled = notificationsEnabled();
      cls = `menu-action notification-toggle ${enabled ? 'active' : 'muted'}`;
      icon = enabled ? BELL_ICON : BELL_OFF_ICON;
      label = enabled ? pushDelivery === 'enabled' ? 'Alerts: Push enabled' : 'Alerts: Tab only' : 'Alerts: Muted';
      title = enabled
        ? pushDelivery === 'enabled' ? 'Question, approval, and error push alerts are on (click to mute)' : 'Question, approval, and error alerts work while this tab is running; background push is unavailable (click to mute)'
        : 'Alerts are muted (click to enable)';
    } else if (perm === 'denied') {
      cls = 'menu-action notification-toggle muted';
      icon = BELL_OFF_ICON;
      label = 'Notifications: Blocked';
      title = 'Notifications blocked in browser settings';
    }
    toggle.className = cls;
    const slot = toggle.querySelector('.notification-icon-slot');
    const textEl = toggle.querySelector('.notification-text');
    if (slot && textEl) {
      slot.innerHTML = icon;
      textEl.textContent = label;
    } else {
      toggle.innerHTML = `<span class="menu-action-icon notification-icon-slot" aria-hidden="true">${icon}</span><span class="menu-action-label notification-text">${label}</span>`;
    }
    toggle.title = title;
    toggle.setAttribute('aria-label', title);
  }

  if (banner) {
    const perm = Notification.permission;
    const dismissed = stored('notifications_banner_dismissed') === 'true';
    banner.hidden = perm !== 'default' || dismissed;
  }
}

async function requestNotificationPermission() {
  if (!notificationsSupported()) {
    notify('Notifications are not supported by your browser.');
    return;
  }
  try {
    const result = await Notification.requestPermission();
    if (result === 'granted') {
      save('notifications_enabled', 'true');
      save('notifications_banner_dismissed', 'true');
      updateNotificationUI();
      void pushNotification('Agent Hub', {
        body: 'Question, approval, and error alerts are enabled. Completed results appear in Needs you when Hub is open.',
        tag: 'hub-welcome',
      });
      try {await syncPushSubscription(true); notify('Question, approval, and error alerts enabled.');}
      catch (error) {notify(`Browser alerts are enabled for this tab; background push could not be set up. ${error.message}`);}
    } else if (result === 'denied') {
      save('notifications_banner_dismissed', 'true');
      updateNotificationUI();
      notify('Notifications were blocked in browser settings.');
    } else {
      updateNotificationUI();
    }
  } catch (err) {
    notify('Failed to request notification permission.');
  }
}

async function toggleNotificationMute() {
  if (!notificationsSupported()) return;
  if (Notification.permission === 'default') {
    void requestNotificationPermission();
    return;
  }
  if (Notification.permission === 'denied') {
    notify('Notifications blocked in browser settings. Please allow notifications in site permissions.');
    return;
  }
  const current = notificationsEnabled();
  save('notifications_enabled', current ? 'false' : 'true');
  updateNotificationUI();
  try {
    await syncPushSubscription(!current);
    notify(current ? 'Alerts muted.' : pushDelivery === 'enabled' ? 'Question, approval, and error push alerts enabled.' : 'Question, approval, and error alerts enabled while this tab is running.');
  } catch (error) {
    notify(current ? 'Alerts muted in this tab; background push cleanup failed.' : `Alerts work while this tab is running; background push could not be set up. ${error.message}`);
  }
}

function attentionNotifyStamp(t) {
  const reason = t.attention_reason;
  if (!reason) return '';
  return `${reason.type || ''}:${reason.text || ''}`;
}
function attentionAlreadyNotified(t) {
  const stamp = attentionNotifyStamp(t);
  if (!stamp) return true;
  return stored(`notified_attention:${t.id}`) === stamp;
}
function markAttentionNotified(t) {
  const stamp = attentionNotifyStamp(t);
  if (stamp) save(`notified_attention:${t.id}`, stamp);
}
function clearAttentionNotified(t) {
  save(`notified_attention:${t.id}`, null);
}

function checkThreadNotifications(threads) {
  if (!Array.isArray(threads) || !threads.length) return;

  if (!notificationTrackerInitialized) {
    for (const t of threads) {
      if (isSubagent(t)) continue;
      threadNotificationTracker.set(t.id, {
        status: t.status,
        activity_status: activity(t),
        attention_text: t.attention_reason?.text || '',
        updated_at: t.updated_at,
      });
      if (t.attention_reason?.text) {
        markAttentionNotified(t);
      }
    }
    notificationTrackerInitialized = true;
    return;
  }

  for (const t of threads) {
    if (isSubagent(t)) continue;
    const prev = threadNotificationTracker.get(t.id);
    const currAct = activity(t);
    const currStatus = t.status;
    const attention = t.attention_reason;

    if (prev) {
      const needsAttention = (currAct === 'pending' || currAct === 'blocked' || currStatus === 'waiting') && Boolean(attention);
      const prevNeedsAttention = (prev.activity_status === 'pending' || prev.activity_status === 'blocked' || prev.status === 'waiting') && Boolean(prev.attention_text);
      const newAttention = needsAttention && (!prevNeedsAttention || (attention?.text && attention.text !== prev.attention_text));

      if (newAttention && !attentionAlreadyNotified(t)) {
        markAttentionNotified(t);
        // A pane-read prompt carries the real question; the native attention text is generic
        // ("Agent is waiting for input."), so prefer what the agent is actually asking.
        const pendingPrompt = t.pending_prompt;
        const promptQuestion = String(pendingPrompt?.questions?.[0]?.question || pendingPrompt?.summary || '').trim();
        const promptOptions = pendingPrompt?.questions?.[0]?.options;
        const optionSource = Array.isArray(promptOptions) && promptOptions.length ? promptOptions : attention?.options;
        const opts = Array.isArray(optionSource) ? optionSource.map(o => typeof o === 'string' ? o : o.text || o.label || '').filter(Boolean) : [];
        const isQuestion = attention?.type === 'question' || Boolean(promptQuestion);
        const title = isQuestion ? `Question: ${t.title}` : `Needs Attention: ${t.title}`;
        let body = promptQuestion || attention?.text || 'Agent requires your response.';
        if (opts.length) body += '\n• ' + opts.slice(0, 3).join('\n• ');
        void pushNotification(title, {
          body,
          tag: `hub-attention-${t.id}`,
          requireInteraction: true,
          data: { url: `/#task=${encodeURIComponent(t.id)}`, taskId: t.id },
        });
      }

      if (!needsAttention) {
        clearAttentionNotified(t);
      }
    }

    threadNotificationTracker.set(t.id, {
      status: currStatus,
      activity_status: currAct,
      attention_text: attention?.text || '',
      updated_at: t.updated_at,
    });
  }
}

function projectEntries() {
  const byId = new Map(state.threads.map(t => [t.id, t]));
  const threads = state.threads.filter(t => Boolean(t.archived_at || t.status === 'archived') === state.archived && !hiddenSubagent(t, byId));
  const projects = new Map(state.projects.map(p => [p.id, {name:p.name, icon_url:p.icon_url, tasks:[]}]));
  for (const t of threads) {if (!projects.has(t.project_id)) projects.set(t.project_id, {name:t.project_name || t.project_id,icon_url:null,tasks:[]}); projects.get(t.project_id).tasks.push(t);}
  const entries = [];
  for (const [id, project] of projects) {
    const matchesProject = project.name.toLowerCase().includes(state.query);
    const matches = project.tasks.filter(t => matchesProject || t.title.toLowerCase().includes(state.query));
    if ((state.query && !matches.length && !matchesProject) || (state.archived && !matches.length)) continue;
    entries.push({id, project, matches});
  }
  if (state.sort === 'alpha') {
    entries.sort((a, b) => a.project.name.localeCompare(b.project.name, undefined, { sensitivity: 'base' }));
  } else {
    entries.sort((a, b) => {
      const rootsA = a.matches.filter(t => !isSubagent(t)), rootsB = b.matches.filter(t => !isSubagent(t));
      const rankA = rootsA.reduce((rank, task) => Math.min(rank, threadRank(task)), 4);
      const rankB = rootsB.reduce((rank, task) => Math.min(rank, threadRank(task)), 4);
      if (rankA !== rankB) return rankA - rankB;
      const timeA = rootsA.reduce((max, t) => Math.max(max, Date.parse(t.updated_at || t.finished_at || t.created_at || '') || 0), 0);
      const timeB = rootsB.reduce((max, t) => Math.max(max, Date.parse(t.updated_at || t.finished_at || t.created_at || '') || 0), 0);
      if (timeA !== timeB) return timeB - timeA;
      return a.project.name.localeCompare(b.project.name, undefined, { sensitivity: 'base' });
    });
  }
  return entries;
}
function projectSummary(project) {
  const counts = {working:0,blocked:0,pending:0,done:0,idle:0};
  project.tasks.filter(t => !isSubagent(t)).forEach(t => counts[indicator(t)]++);
  return {counts, status:['pending','blocked','working','done'].find(s => counts[s]) || 'idle'};
}
function projectDescription(counts) {return `${counts.working} working, ${counts.pending} pending, ${counts.done} done, ${counts.blocked} blocked or failed`;}
function projectIconMarkup(project) {
  const iconUrl = String(project.icon_url || '');
  const safeIconUrl = /^(?:\/(?!\/)|data:image\/(?:png|jpeg|gif|webp|svg\+xml);)/i.test(iconUrl) ? iconUrl : '';
  return safeIconUrl
    ? `<img class="project-icon" src="${esc(safeIconUrl)}" alt="">`
    : `<span class="project-fallback-icon" aria-hidden="true">${esc(String(project.name || '').trim().charAt(0).toUpperCase() || '?')}</span>`;
}
function sortedProjectMatches(matches) {
  return state.sort === 'alpha'
    ? [...matches].sort((a, b) => a.title.localeCompare(b.title, undefined, { sensitivity: 'base' }))
    : [...matches].sort((a, b) => {
        const rA = threadRank(a), rB = threadRank(b);
        if (rA !== rB) return rA - rB;
        return (Date.parse(b.updated_at || '') || 0) - (Date.parse(a.updated_at || '') || 0);
      });
}
// A spawned subagent is listed under the conversation that started it, so a
// parent reads as one unit. An orphan (parent archived, filtered, or gone)
// stays top-level with its badge rather than disappearing.
function orderedProjectMatches(matches) {
  const sorted = sortedProjectMatches(matches);
  const present = new Set(matches.map(t => t.id));
  const isChild = t => Boolean(t.parent_task_id && t.spawn_role === 'subagent' && present.has(t.parent_task_id));
  const byParent = new Map();
  for (const t of sorted) {if (!isChild(t)) continue; const list = byParent.get(t.parent_task_id) || []; list.push(t); byParent.set(t.parent_task_id, list);}
  const ordered = [], placed = new Set();
  const push = (t, depth) => {if (placed.has(t.id)) return; placed.add(t.id); ordered.push({t, depth}); for (const child of (byParent.get(t.id) || [])) push(child, depth + 1);};
  for (const t of sorted.filter(t => !isChild(t))) push(t, 0);
  for (const t of sorted) push(t, 0);
  return ordered;
}
function threadRowMarkup(t, extraClass = '', depth = 0) {
  // A child's own dot shows what it is doing; it never inherits the parent's
  // done/review signal, which would read as work sitting on the person.
  const status = isSubagent(t) ? activity(t) : indicator(t), archived = Boolean(t.archived_at || t.status === 'archived'), operation = archived ? 'restore' : 'archive', label = `${archived ? 'Restore' : 'Archive'} thread`;
  const nested = depth ? ' nested' : '', style = depth ? ` style="--thread-depth:${depth}"` : '', badge = t.spawn_role === 'subagent' ? '<span class="thread-badge">subagent</span>' : '';
  return `<div class="thread-row-wrap is-${esc(status)}${extraClass}"><button class="thread-row${state.selected === t.id ? ' active' : ''}${nested}"${style} data-thread="${esc(t.id)}" title="${esc(t.title)}" aria-label="${esc(t.title)} · ${esc(agents[t.agent] || t.agent)}${t.spawn_role === 'subagent' ? ' · subagent' : ''}"${state.selected === t.id ? ' aria-current="page"' : ''}><img class="thread-icon" src="${icon(t.agent)}" alt="${esc(agents[t.agent] || t.agent)}"><span class="row-title">${esc(t.title)}</span>${badge}${status !== 'idle' ? dot(status) : ''}</button><button type="button" class="thread-row-action" data-thread-${operation}="${esc(t.id)}" aria-label="${esc(label + ' ' + t.title)}" title="${esc(label)}">${archived ? restoreIcon : archiveIcon}</button></div>`;
}
function emptyProjectsMarkup() {return `<p class="empty">${state.query ? 'No matching conversations.' : state.archived ? 'No archived conversations.' : 'No projects yet.'}</p>`;}
function projectNavMarkup(entries) {
  let html = '';
  for (const {id, project, matches} of entries) {
    const {counts, status} = projectSummary(project);
    const ordered = orderedProjectMatches(matches);
    const hasMore = ordered.length > 5 && !state.loadedMore.has(id);
    const rows = (hasMore ? ordered.slice(0, 5) : ordered).map(({t, depth}) => threadRowMarkup(t, '', depth)).join('');
    const loadMoreBtn = hasMore ? `<button type="button" class="load-more text-button" data-load-more="${esc(id)}" aria-label="Show ${ordered.length - 5} more in ${esc(project.name)}">Show ${ordered.length - 5} more</button>` : '';
    html += `<details class="project-group${status === 'idle' ? ' is-idle' : ''}" data-project="${esc(id)}"${state.expanded.has(id) || state.query ? ' open' : ''}><summary><span class="project-icon-slot">${projectIconMarkup(project)}</span><span class="project-name">${esc(project.name)}</span>${status !== 'idle' ? dot(status, projectDescription(counts)) : ''}<span class="project-count" aria-label="${matches.length} ${matches.length === 1 ? 'conversation' : 'conversations'}">${matches.length}</span><button class="project-new" type="button" data-new-project="${esc(id)}" aria-label="New conversation in ${esc(project.name)}" title="New conversation in ${esc(project.name)}">+</button><span class="chevron" aria-hidden="true">›</span></summary><div class="thread-list">${rows || '<p class="empty">No conversations yet.</p>'}${loadMoreBtn}</div></details>`;
  }
  return html || emptyProjectsMarkup();
}
function timeAgo(value) {
  const then = Date.parse(value || '');
  if (!then) return '';
  const minutes = Math.floor((Date.now() - then) / 60000);
  if (minutes < 1) return 'just now';
  if (minutes < 60) return `${minutes}m ago`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours}h ago`;
  const days = Math.floor(hours / 24);
  if (days < 7) return `${days}d ago`;
  return new Date(then).toLocaleDateString(undefined, {month:'short', day:'numeric'});
}
function cardStatusMarkup(counts) {
  const items = [['pending','waiting on you'],['blocked','blocked'],['working','working'],['done','done']]
    .filter(([key]) => counts[key])
    .map(([key, label]) => `<span class="card-status-item ${key}"><span class="dot status-dot ${key}" aria-hidden="true"></span>${counts[key]} ${label}</span>`);
  return items.length ? `<p class="card-status">${items.join('')}</p>` : '';
}
// Resting cards show what needs attention first, padded with recent idle rows so a
// quiet project still offers a way back in.
const CARD_ROWS_MIN = 2, CARD_ROWS_MAX = 3;
function projectCardsMarkup(entries) {
  if (!entries.length) return emptyProjectsMarkup();
  let html = '<div class="project-grid">';
  entries.forEach(({id, project, matches}, index) => {
    const {counts, status} = projectSummary(project);
    const ordered = orderedProjectMatches(matches);
    const sortedMatches = ordered.map(({t}) => t);
    const depthById = new Map(ordered.map(({t, depth}) => [t.id, depth]));
    const active = sortedMatches.filter(t => indicator(t) !== 'idle');
    const limit = Math.min(CARD_ROWS_MAX, Math.max(CARD_ROWS_MIN, active.length));
    const expanded = state.loadedMore.has(id), hidden = sortedMatches.length - limit;
    const resting = [...active, ...sortedMatches.filter(t => indicator(t) === 'idle')].slice(0, limit);
    const reveal = state.revealProject === id ? new Set(sortedMatches.filter(t => !resting.includes(t)).map(t => t.id)) : null;
    const rows = (expanded ? sortedMatches : resting).map(t => threadRowMarkup(t, reveal?.has(t.id) ? ' reveal' : '', depthById.get(t.id) || 0)).join('');
    const latest = sortedMatches.reduce((max, t) => Math.max(max, Date.parse(t.updated_at || t.finished_at || t.created_at || '') || 0), 0);
    const count = matches.length ? `${matches.length} ${matches.length === 1 ? 'conversation' : 'conversations'}` : 'No conversations yet';
    const meta = `<span>${count}</span>${latest ? `<span>${esc(timeAgo(new Date(latest).toISOString()))}</span>` : ''}`;
    const tone = !matches.length ? 'is-empty' : ['pending','blocked'].includes(status) ? `is-attention is-${status}` : status === 'idle' ? 'is-idle' : 'is-active';
    const toggle = hidden > 0 ? `<button type="button" class="card-toggle" data-load-more="${esc(id)}" aria-expanded="${expanded}" aria-controls="card-threads-${index}" aria-label="${expanded ? 'Show fewer' : `Show ${hidden} more`} conversations in ${esc(project.name)}"><span>${expanded ? 'Show fewer' : `Show ${hidden} more`}</span><svg viewBox="0 0 16 16" aria-hidden="true"><path d="m4 6 4 4 4-4"/></svg></button>` : '';
    html += `<section class="project-card ${tone}" data-project="${esc(id)}" aria-labelledby="card-title-${index}"><header class="project-card-head"><span class="project-icon-slot project-card-icon">${projectIconMarkup(project)}</span><div class="project-card-title"><h2 class="project-name" id="card-title-${index}">${esc(project.name)}</h2><p class="project-card-meta">${meta}</p></div><button class="project-new" type="button" data-new-project="${esc(id)}" aria-label="New conversation in ${esc(project.name)}" title="New conversation in ${esc(project.name)}">+</button></header>${cardStatusMarkup(counts)}${rows ? `<div class="thread-list project-card-threads" id="card-threads-${index}">${rows}</div>` : ''}${toggle}</section>`;
  });
  return `${html}</div>`;
}
const PROJECT_FOCUS_KEYS = ['data-load-more', 'data-new-project', 'data-thread', 'data-thread-archive', 'data-thread-restore'];
// Live updates replace the whole list; put keyboard focus back on the equivalent control.
function swapProjectMarkup(container, html) {
  const active = container.contains(document.activeElement) ? document.activeElement : null;
  const key = active && PROJECT_FOCUS_KEYS.find(name => active.hasAttribute(name));
  const value = key ? active.getAttribute(key) : active?.matches('summary') ? active.closest('[data-project]')?.dataset.project : null;
  container.innerHTML = html;
  if (value == null) return;
  const target = key ? container.querySelector(`[${key}="${CSS.escape(value)}"]`) : container.querySelector(`[data-project="${CSS.escape(value)}"] > summary`);
  target?.focus({preventScroll:true});
}
function renderProjects() {
  const entries = projectEntries();
  const nav = projectNavMarkup(entries), cards = projectCardsMarkup(entries);
  if (nav !== state.navSignature) {state.navSignature = nav; swapProjectMarkup($('#nav-projects'), nav);}
  if (cards !== state.cardSignature) {state.cardSignature = cards; swapProjectMarkup($('#dashboard-projects'), cards);}
  for (const img of $$('.project-icon')) img.onerror = () => {const name = img.closest('[data-project]')?.querySelector('.project-name')?.textContent.trim().charAt(0).toUpperCase() || '?'; img.replaceWith(Object.assign(document.createElement('span'), {className:'project-fallback-icon', textContent:name}));};
  $('#archive-filter').setAttribute('aria-pressed', String(state.archived)); const sortBtn = $('#sort-filter'); if (sortBtn) {const isAlpha = state.sort === 'alpha'; sortBtn.setAttribute('aria-pressed', String(isAlpha)); sortBtn.textContent = isAlpha ? 'Sort: A-Z' : 'Sort: Tasks'; sortBtn.title = isAlpha ? 'Sort: Alphabetical (click for task status)' : 'Sort: Tasks (waiting on you, blocked, working, then done; click for A-Z)';}
}
let usageRefreshTimer = null;
function scheduleUsageRefresh(delay = 3500) {
  clearTimeout(usageRefreshTimer);
  usageRefreshTimer = setTimeout(() => {
    if (window.HubUsage?.backgroundRefresh) window.HubUsage.backgroundRefresh(false);
  }, delay);
}
function isActiveThreadState(t) {
  return Boolean(t && (['running','queued','waiting'].includes(t.status) || t.activity_status === 'working'));
}
function sidebarSignature(t) {
  if (!t) return '';
  return [
    t.id, t.title, t.status, t.activity_status, t.project_id, t.project_name,
    t.agent, t.archived_at, t.agent_done_at, t.review_required, t.spawn_role,
    t.parent_task_id, t.summary, t.error_signature, t.updated_at, t.finished_at,
    t.created_at, t.pending_prompt?.id, t.pending_prompt?.hosted,
    t.pending_prompt?.summary, t.attention_reason?.type, t.attention_reason?.text,
  ].join('\u0000');
}
function merge(thread) {
  if (state.selected === thread.id) markSeen(thread);
  const index = state.threads.findIndex(t => t.id === thread.id);
  const prev = index >= 0 ? state.threads[index] : null;
  const prevSig = sidebarSignature(prev);
  const wasActive = isActiveThreadState(prev);
  const next = prev ? {...prev, ...thread} : thread;
  if (index < 0) state.threads.push(next); else state.threads[index] = next;
  checkThreadNotifications([next]);
  if (prevSig !== sidebarSignature(next)) {
    window.HubInbox?.update(state.threads);
    renderProjects();
  }
  renderSubagents();
  if (state.selected === next.id) {
    syncQueuedMessages(next.queued_messages);
    renderControls();
    if (state.tab === 'terminal' && !prev?.terminal_live && next.terminal_live && !state.terminal.ws && !state.terminal.reconnectTimer && !document.hidden) {
      void connectTerminal(next.id);
    }
  }
  if (wasActive && (next.status === 'finished' || next.status === 'stopped')) scheduleUsageRefresh();
}
const DETAIL_CARRY_FIELDS = [
  'checkpoint_text', 'checkpoint_at', 'checkpoint_source', 'dev', 'file_claims',
  'claim_conflicts', 'prompt', 'subagents', 'swarm', 'queued_messages', 'queue_error',
  'worktree', 'branch', 'project_path', 'native_session_id', 'session_project_path',
  'scx_delete_after', 'last_turn_settings', 'pending_settings', 'settings_error',
  'terminal_runner', 'tmux_session', 'tmux_available', 'terminal_verified',
  'spawn_kind', 'spawn_depth', 'spawned_by', 'agent_done_summary',
];
let listController = null;
let listRequestSeq = 0;
let listEtag = '';
async function loadList(force = false) {
  if (state.loading) {
    if (!force) return;
    listController?.abort();
  }
  const controller = typeof AbortController === 'function' ? new AbortController() : null;
  listController = controller;
  const seq = ++listRequestSeq;
  state.loading = true;
  try {
    const result = await api('/api/conversations', undefined, 'GET', {
      signal: controller?.signal,
      ifNoneMatch: listEtag || undefined,
      onEtag: etag => {if (etag) listEtag = etag;},
    });
    if (seq !== listRequestSeq) return;
    if (result?.notModified) {
      $('#retry-list').hidden = true;
      connection(!state.selected || state.source?.readyState === EventSource.OPEN);
      return;
    }
    const data = result;
    const signature = JSON.stringify(data);
    // The listing omits per-conversation heavy/detail fields (checkpoint body, dev log,
    // raw prompt, worktree, queued messages) and falsy defaults. Carry forward only the
    // detail fields so state-clearing transitions (e.g. answered prompt) are never kept stale.
    const previous = new Map(state.threads.map(t => [t.id, t]));
    state.threads = data.conversations.map(t => {
      const prior = previous.get(t.id);
      if (!prior) return t;
      const merged = {...t};
      for (const key of DETAIL_CARRY_FIELDS) {
        if (merged[key] === undefined && prior[key] !== undefined) merged[key] = prior[key];
      }
      return merged;
    });
    state.projects = data.projects; state.loaded = true; const current = state.threads.find(t => t.id === state.selected); if (current) markSeen(current);
    if (state.draft && !state.draft.createRequestId && !state.draft._branchUserSet && state.draft.project_id) {
      applyProjectBranchPreference(state.draft, state.draft.project_id);
    }
    checkThreadNotifications(state.threads); updateNotificationUI(); window.HubInbox?.update(state.threads); renderSubagents();
    if (signature !== state.listSignature) {state.listSignature = signature; renderProjects(); renderControls();}
    $('#retry-list').hidden = true;
    // A successful list poll says nothing about the live message stream, so only claim
    // "Connected" when no thread is open or that thread's stream is actually open.
    connection(!state.selected || state.source?.readyState === EventSource.OPEN);
  } catch (error) {
    if (seq !== listRequestSeq || error?.name === 'AbortError' || controller?.signal?.aborted) return;
    connection(false); $('#retry-list').hidden = false;
    if (!state.loaded) {const html = `<p class="empty">Couldn’t load your projects. Retrying…</p>`; $('#nav-projects').innerHTML = html; $('#dashboard-projects').innerHTML = html;}
  } finally {
    if (seq === listRequestSeq) {
      state.loading = false;
      if (listController === controller) listController = null;
    }
  }
}
function closeDrawer() {if ($('#drawer').open) $('#drawer').close();}
$('#drawer').addEventListener('close', () => $('#sidebar-slot').append($('#sidebar')));
$('#open-drawer').onclick = () => {$('#drawer').append($('#sidebar')); $('#drawer').showModal();};
$('#close-drawer').onclick = closeDrawer;
$('#drawer').onclick = event => {if (event.target === $('#drawer')) {const r = event.target.getBoundingClientRect(); if (event.clientX > r.right) closeDrawer();}};
function disconnect() {clearTimeout(state.streamTimer); state.streamTimer = null; if (state.source) state.source.close(); state.source = null;}
function terminalRunner(t = selected()) {return t?.terminal_runner || ({codex:'scx',agy:'sag',cmd:'scc',claude:'sclaude'}[t?.agent] || 'scx');}
function terminalLabel(t = selected()) {return agents[t?.agent] || t?.agent || 'Terminal';}
function terminalCandidate(t = selected()) {return Boolean(t && (t.terminal_runner || t.source === 'terminal') && (t.tmux_session || t.source === 'terminal'));}
function terminalKeys(value) {return {escape:'\x1b',tab:'\t',up:'\x1b[A',down:'\x1b[B',left:'\x1b[D',right:'\x1b[C','ctrl-c':'\x03'}[value] ?? value;}
function renderTerminal() {
  const t = selected(), status = $('#terminal-status'), error = $('#terminal-error'), resume = $('#terminal-resume'), reconnect = $('#terminal-reconnect');
  if (!status || !resume || !reconnect) return;
  const archived = Boolean(t?.archived_at || t?.status === 'archived'), capable = terminalCandidate(t), live = Boolean(t?.terminal_live), running = busy(t);
  const headlessTurnMsg = 'Agent turn is running in background worker — live terminal opens when the turn finishes.';
  const headlessBusy = running && capable && !live && !archived;
  const labels = {
    idle: live ? 'Ready to connect to the live terminal.' : (running && capable) ? headlessTurnMsg : capable ? 'The saved terminal is offline.' : 'This conversation has no browser terminal.',
    connecting: 'Connecting to the verified live terminal…',
    connected: 'Connected to the live terminal.',
    reconnecting: 'Reconnecting to live terminal…',
    disconnected: headlessBusy ? headlessTurnMsg : 'Terminal disconnected. The session is still untouched.',
    resuming: 'Resuming the saved terminal…',
    unavailable: 'Terminal runtime unavailable.',
  };
  status.textContent = headlessBusy ? headlessTurnMsg : (state.terminal.error || labels[state.terminal.status] || labels.idle);
  error.textContent = headlessBusy ? '' : (state.terminal.error || '');
  error.hidden = headlessBusy || !state.terminal.error;
  resume.hidden = !capable || archived || live || headlessBusy;
  resume.disabled = state.terminalResuming;
  resume.textContent = state.terminalResuming ? 'Resuming…' : 'Resume terminal';
  reconnect.hidden = !capable || archived || headlessBusy || state.terminal.status === 'connected';
  reconnect.disabled = state.terminalResuming || state.terminal.status === 'connecting';
  reconnect.textContent = live ? 'Reconnect' : 'Resume & connect';
  $('#terminal-ctrl')?.setAttribute('aria-pressed', String(state.terminal.ctrl));
}
function terminalStatus(status, error = '') {state.terminal.status = status; state.terminal.error = error; renderTerminal();}
function resetTerminal() {
  clearTimeout(state.terminal.reconnectTimer);
  clearTimeout(state.terminal.stableTimer);
  clearTimeout(state.terminal.resizeTimer);
  state.terminal.resizeObserver?.disconnect();
  const ws = state.terminal.ws;
  state.terminal.resizeObserver = null; state.terminal.ws = null;
  if (ws) {ws.onclose = null; ws.onerror = null; ws.close();}
  state.terminal.term?.dispose();
  state.terminal = {id:null,term:null,fit:null,ws:null,resizeObserver:null,ctrl:false,status:'idle',error:'',reconnectTimer:null,reconnectAttempts:0,stableTimer:null,resizeTimer:null,lastResize:null,decoder:null,hadError:false};
  renderTerminal();
}
function resizeTerminal() {
  clearTimeout(state.terminal.resizeTimer);
  state.terminal.resizeTimer = setTimeout(() => {
    state.terminal.resizeTimer = null;
    requestAnimationFrame(() => {
      const {fit,term,ws} = state.terminal;
      const panel = $('#tab-terminal'), host = $('#terminal-screen');
      if (!fit || !term || !host || !panel || panel.hidden || host.clientWidth === 0) return;
      try {
        fit.fit();
        if (ws?.readyState === 1 && term.cols && term.rows) {
          const last = state.terminal.lastResize;
          if (!last || last.ws !== ws || last.cols !== term.cols || last.rows !== term.rows) {
            state.terminal.lastResize = {ws,cols:term.cols,rows:term.rows};
            ws.send(JSON.stringify({type:'resize',cols:term.cols,rows:term.rows}));
          }
        }
      } catch {}
    });
  }, 120);
}
function ensureTerminal(id) {
  const host = $('#terminal-screen');
  if (!host) return false;
  if (state.terminal.id === id && state.terminal.term) return true;
  resetTerminal();
  if (typeof window.Terminal !== 'function' || typeof window.FitAddon?.FitAddon !== 'function') {terminalStatus('unavailable','Terminal assets are unavailable. Load /vendor/xterm/xterm.js and /vendor/xterm/addon-fit.js.'); return false;}
  const term = new window.Terminal({cursorBlink:true,scrollback:5000,fontSize:13,convertEol:false,theme:{background:'#0b1020',foreground:'#e8edf5',cursor:'#8bb6ff',selectionBackground:'#284267'}});
  const fit = new window.FitAddon.FitAddon(); term.loadAddon(fit); term.open(host);
  state.terminal.id = id; state.terminal.term = term; state.terminal.fit = fit;
  state.terminal.decoder = typeof TextDecoder === 'function' ? new TextDecoder('utf-8') : null;
  term.onData(data => sendTerminalInput(data));
  if (typeof ResizeObserver === 'function') {state.terminal.resizeObserver = new ResizeObserver(() => resizeTerminal()); state.terminal.resizeObserver.observe(host);}
  resizeTerminal(); return true;
}
function sendTerminalInput(data) {
  let value = data;
  if (state.terminal.ctrl && value.length === 1 && value.charCodeAt(0) >= 32) value = String.fromCharCode(value.toUpperCase().charCodeAt(0) - 64);
  if (state.terminal.ctrl) {state.terminal.ctrl = false; renderTerminal();}
  if (state.terminal.ws?.readyState !== 1) {terminalStatus('disconnected','Terminal is not connected. Reconnect before sending input.'); return;}
  try {state.terminal.ws.send(JSON.stringify({type:'input',data:value}));} catch {terminalStatus('disconnected','Terminal input could not be sent. Reconnect and try again.');}
}
function writeTerminalOutput(data) {
  if (!state.terminal.term) return;
  if (typeof data === 'string') {state.terminal.term.write(data); return;}
  if (data instanceof Blob) {void data.arrayBuffer().then(writeTerminalOutput); return;}
  if (data instanceof ArrayBuffer || ArrayBuffer.isView(data)) {
    const decoder = state.terminal.decoder || (state.terminal.decoder = new TextDecoder('utf-8'));
    const bytes = data instanceof ArrayBuffer ? new Uint8Array(data) : data;
    const text = decoder.decode(bytes, {stream:true});
    if (text) state.terminal.term.write(text);
  }
}
let terminalAssetLoad = null;
function ensureTerminalAssets() {
  if (typeof window.Terminal === 'function' && typeof window.FitAddon?.FitAddon === 'function') return Promise.resolve(true);
  if (terminalAssetLoad) return terminalAssetLoad;
  const loadScript = src => new Promise(done => {
    const script = document.createElement('script');
    script.src = src;
    script.onload = () => done(true);
    script.onerror = () => {script.remove(); done(false);};
    document.head.append(script);
  });
  if (!document.querySelector('link[href="/vendor/xterm/xterm.css"]')) {
    const link = document.createElement('link'); link.rel = 'stylesheet'; link.href = '/vendor/xterm/xterm.css'; document.head.append(link);
  }
  // xterm.js is the single largest asset in the shell and the terminal is a secondary
  // tab, so it is fetched on first open instead of blocking first paint for every visit.
  terminalAssetLoad = (async () => {
    const ok1 = await loadScript('/vendor/xterm/xterm.js');
    const ok2 = ok1 ? await loadScript('/vendor/xterm/addon-fit.js') : false;
    const ready = ok1 && ok2 && typeof window.Terminal === 'function' && typeof window.FitAddon?.FitAddon === 'function';
    if (!ready) terminalAssetLoad = null;
    return ready;
  })().catch(() => {
    terminalAssetLoad = null;
    return false;
  });
  return terminalAssetLoad;
}
async function connectTerminal(id = state.selected) {
  const t = selected();
  if (!id || !t || t.id !== id || !t.terminal_live || Boolean(t.archived_at || t.status === 'archived')) {renderTerminal(); return;}
  if (typeof WebSocket !== 'function') {terminalStatus('unavailable','This browser cannot open a WebSocket terminal.'); return;}
  if (state.terminal.ws && [WebSocket.OPEN,WebSocket.CONNECTING].includes(state.terminal.ws.readyState)) return;
  clearTimeout(state.terminal.reconnectTimer); state.terminal.reconnectTimer = null;
  if (typeof window.Terminal !== 'function') {
    terminalStatus('connecting');
    if (!(await ensureTerminalAssets())) {terminalStatus('unavailable','Terminal assets could not be loaded.'); return;}
    if (state.selected !== id) return;
  }
  if (!ensureTerminal(id)) return;
  state.terminal.hadError = false;
  terminalStatus('connecting');
  const protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
  const ws = new WebSocket(`${protocol}//${location.host}/api/conversations/${encodeURIComponent(id)}/terminal/ws`); ws.binaryType = 'arraybuffer'; state.terminal.ws = ws;
  ws.onopen = () => {
    if (state.terminal.ws !== ws) return;
    state.terminal.hadError = false;
    state.terminal.lastResize = null;
    state.terminal.decoder = typeof TextDecoder === 'function' ? new TextDecoder('utf-8') : null;
    clearTimeout(state.terminal.stableTimer);
    state.terminal.stableTimer = setTimeout(() => {if (state.terminal.ws === ws) state.terminal.reconnectAttempts = 0;}, 3000);
    terminalStatus('connected'); resizeTerminal();
  };
  ws.onmessage = event => {
    if (state.terminal.ws !== ws) return;
    clearTimeout(state.terminal.stableTimer); state.terminal.stableTimer = null;
    state.terminal.reconnectAttempts = 0;
    writeTerminalOutput(event.data);
  };
  ws.onerror = () => {
    if (state.terminal.ws !== ws) return;
    state.terminal.hadError = true;
    terminalStatus('disconnected','Terminal connection failed. Reconnect or resume the saved session.');
  };
  ws.onclose = event => {
    if (state.terminal.ws !== ws) return;
    clearTimeout(state.terminal.stableTimer); state.terminal.stableTimer = null;
    state.terminal.ws = null; state.terminal.lastResize = null;
    const code = Number(event?.code || 0), reason = String(event?.reason || '').trim();
    const cur = selected(), archived = Boolean(cur?.archived_at || cur?.status === 'archived');
    const permanent = code === 1008 || code === 1000 || archived;
    if (!permanent && state.selected === id && state.tab === 'terminal' && !document.hidden && cur?.terminal_live) {
      const delay = Math.min(15000, 1000 * 2 ** Math.min(state.terminal.reconnectAttempts, 4));
      state.terminal.reconnectAttempts++;
      clearTimeout(state.terminal.reconnectTimer);
      state.terminal.reconnectTimer = setTimeout(() => {
        state.terminal.reconnectTimer = null;
        if (state.selected === id && state.tab === 'terminal' && !document.hidden) void connectTerminal(id);
      }, delay);
      const msg = reason ? `${reason} — reconnecting to live terminal…` : (state.terminal.hadError ? state.terminal.error : '');
      terminalStatus('reconnecting', msg);
      return;
    }
    const fallback = code === 1000 ? 'Terminal session closed in tmux' : code === 1008 ? 'Terminal is no longer available.' : archived ? 'Conversation is archived.' : (state.terminal.hadError ? state.terminal.error : '');
    terminalStatus('disconnected', reason || fallback);
  };
}
async function resumeTerminal() {
  const t = selected(); if (!t || !terminalCandidate(t) || t.archived_at || t.status === 'archived' || (busy(t) && !t.terminal_live) || state.terminalResuming) return;
  state.terminalResuming = true; terminalStatus('resuming'); renderControls();
  try {
    const response = await api(`/api/conversations/${encodeURIComponent(t.id)}/terminal/resume`, {}), updated = response.conversation || response;
    if (updated.id) merge(updated); clearRetry(); terminalStatus(updated.terminal_live ? 'idle' : 'disconnected', updated.terminal_live ? '' : 'Terminal resumed but is not live yet. Retry connection.'); setTab('terminal'); if (updated.terminal_live) connectTerminal(updated.id); notify(updated.terminal_live ? 'Terminal resumed and connected' : 'Terminal resume requested');
  } catch (error) {terminalStatus('disconnected', error.message); showRetry('Terminal resume was not confirmed. Retry safely.', () => resumeTerminal());}
  finally {state.terminalResuming = false; renderControls(); renderTerminal();}
}
function gitDiffButton(path, label, staged, index) {const selected = state.git.path === path && state.git.staged === staged; return `<button type="button" class="git-slice" data-git-index="${index}" data-git-staged="${staged ? '1' : '0'}" aria-expanded="${selected ? 'true' : 'false'}" aria-label="Open ${esc(label)} diff for ${esc(path)}">${label}</button>`;}
function renderGit() {
  const view = $('#git-status-view'), error = $('#git-error'), branch = $('#git-branch'), files = $('#git-files'), commits = $('#git-commits'), summary = $('#git-summary'), diff = $('#git-diff');
  if (!view || !error || !branch || !files || !commits || !summary || !diff) return;
  error.textContent = state.git.error || ''; error.hidden = !state.git.error;
  if (state.git.loading && !state.git.data) {summary.textContent = 'Loading Git status…'; branch.innerHTML = ''; files.innerHTML = '<p class="git-empty">Reading the worktree…</p>'; commits.innerHTML = ''; return;}
  const data = state.git.data;
  if (!data) {summary.textContent = state.git.error ? 'Git status unavailable.' : 'Open Git to inspect the current project state.'; branch.innerHTML = ''; files.innerHTML = ''; commits.innerHTML = ''; diff.hidden = true; return;}
  const changed = Array.isArray(data.files) ? data.files : [], history = Array.isArray(data.commits) ? data.commits : [];
  summary.textContent = data.truncated ? 'Git status is bounded; some output was omitted.' : `${changed.length} changed file${changed.length === 1 ? '' : 's'} · ${history.length} recent commit${history.length === 1 ? '' : 's'}`;
  branch.innerHTML = `<strong>${esc(data.branch || 'Detached HEAD')}</strong><code>${esc(data.head || 'No HEAD')}</code>`;
  files.innerHTML = '<p class="git-section-label">Changed files</p>' + (changed.length ? changed.map((file,index) => {
    const path = String(file.path || ''), staged = Boolean(file.staged), unstaged = Boolean(file.unstaged), status = file.status || '·', stateLabel = staged && unstaged ? `${status} · staged and worktree` : staged ? `${status} · staged` : `${status} · worktree`, slices = (unstaged ? gitDiffButton(path,'Worktree',false,index) : '') + (staged ? gitDiffButton(path,'Staged',true,index) : '') || gitDiffButton(path,'Diff',false,index);
    return `<div class="git-file"><span class="git-file-status" aria-label="${esc(stateLabel)}">${esc(status)}</span><span class="git-file-path">${esc(path || '(unnamed)')}${file.binary ? ' · binary' : ''}</span><span class="git-file-counts"><span class="additions">+${Number(file.additions || 0)}</span><span class="deletions">−${Number(file.deletions || 0)}</span></span><span class="git-file-actions">${slices}</span></div>`;
  }).join('') : '<p class="git-empty">Working tree clean.</p>');
  if (data.truncated) files.insertAdjacentHTML('beforeend','<p class="git-truncated">Some changed files were omitted from this response.</p>');
  commits.innerHTML = '<p class="git-section-label">Recent commits</p>' + (history.length ? history.map(commit => `<div class="git-commit"><code>${esc(commit.short_sha || commit.sha || '')}</code><span class="git-commit-subject">${esc(commit.subject || '(no subject)')}</span></div>`).join('') : '<p class="git-empty">No recent commits returned.</p>');
  if (state.git.diff) {diff.hidden = false; $('#git-diff-title').textContent = `${state.git.diff.path || state.git.path || 'Diff'} · ${state.git.diff.staged ? 'staged' : 'worktree'}`; $('#git-diff-output').textContent = state.git.diffLoading ? 'Loading diff…' : state.git.diff.diff || (state.git.diff.truncated ? 'Diff output was truncated.' : 'No diff for this file.');} else diff.hidden = true;
}
async function loadGit() {
  const id = state.selected; if (!id) return; state.git.id = id; state.git.statusRequest = (state.git.statusRequest || 0) + 1; const request = state.git.statusRequest; state.git.loading = true; state.git.error = ''; renderGit();
  try {const data = await api(`/api/conversations/${encodeURIComponent(id)}/git`); if (state.selected !== id || state.git.id !== id || state.git.statusRequest !== request) return; state.git.data = data; state.git.error = ''; renderGit();}
  catch (error) {if (state.selected === id && state.git.id === id && state.git.statusRequest === request) {state.git.data = null; state.git.error = error.message; renderGit();}}
  finally {if (state.git.id === id && state.git.statusRequest === request) {state.git.loading = false; renderGit();}}
}
function encodeGitPath(value) {
  const text = String(value); let result = '';
  for (let index = 0; index < text.length; index++) {
    const code = text.charCodeAt(index);
    if (code >= 0xdc00 && code <= 0xdfff) {result += `%${(code - 0xdc00).toString(16).padStart(2,'0')}`; continue;}
    if (code >= 0xd800 && code <= 0xdbff && index + 1 < text.length && text.charCodeAt(index + 1) >= 0xdc00 && text.charCodeAt(index + 1) <= 0xdfff) {result += encodeURIComponent(text.slice(index,index + 2)); index++; continue;}
    result += encodeURIComponent(text[index]);
  }
  return result;
}
async function loadGitDiff(path, staged = false) {
  const id = state.selected; if (!id || !path) return; state.git.path = path; state.git.staged = staged; state.git.diffRequest = (state.git.diffRequest || 0) + 1; const request = state.git.diffRequest; state.git.diffLoading = true; state.git.diff = {path,staged,diff:'',truncated:false}; renderGit();
  try {const data = await api(`/api/conversations/${encodeURIComponent(id)}/git/diff?path=${encodeGitPath(path)}&staged=${staged ? '1' : '0'}`); if (state.selected === id && state.git.path === path && state.git.staged === staged && state.git.diffRequest === request) state.git.diff = data;}
  catch (error) {if (state.selected === id && state.git.path === path && state.git.staged === staged && state.git.diffRequest === request) state.git.error = error.message;}
  finally {if (state.selected === id && state.git.path === path && state.git.staged === staged && state.git.diffRequest === request) {state.git.diffLoading = false; renderGit();}}
}
function scheduleGitRefresh() {clearTimeout(state.gitRefreshTimer); if (document.hidden || state.tab !== 'git' || !state.selected) return; state.gitRefreshTimer = setTimeout(() => {state.gitRefreshTimer = null; if (!document.hidden && state.tab === 'git') void loadGit();},700);}
function draftAccess(t) {return t.read_only ? 'read-only' : t.permission_mode === 'yolo' ? 'yolo' : 'writing';}
function setDraftAccess(t, access) {
  const safe = access === 'read-only', yolo = access === 'yolo' && ['codex','agy','cmd','cmdc','claude'].includes(t.agent);
  t.read_only = safe;
  t.permission_mode = safe ? 'read-only' : yolo ? 'yolo' : t.agent === 'codex' ? 'workspace-write' : t.agent === 'agy' ? 'accept-edits' : t.agent === 'claude' ? 'accept-edits' : 'auto-accept';
}
function projectBranchInfo(projectId) {
  return projectId ? state.projectBranches.get(projectId) || null : null;
}
function projectDefaultBranch(projectId) {
  const info = projectBranchInfo(projectId);
  const project = state.projects.find(item => item.id === projectId);
  return info?.default_branch || project?.repo_default_branch || project?.default_branch || 'main';
}
function projectBranchPref(projectId) {
  const info = projectBranchInfo(projectId);
  const project = state.projects.find(item => item.id === projectId);
  const raw = info?.preference || project?.branch_preference || {mode:'worktree', custom_branch:null};
  const custom = typeof raw.custom_branch === 'string' && raw.custom_branch.trim() ? raw.custom_branch.trim() : null;
  let mode = ['worktree', 'default', 'custom'].includes(raw.mode) ? raw.mode : 'worktree';
  if (mode === 'custom' && !custom) mode = 'worktree';
  return {mode, custom_branch:custom};
}
function applyProjectBranchPreference(draft, projectId) {
  if (!draft) return;
  const pref = projectBranchPref(projectId);
  draft.branch_mode = pref.mode;
  draft.branch = pref.mode === 'default' ? projectDefaultBranch(projectId) : pref.mode === 'custom' ? pref.custom_branch : null;
}
function updateCachedProjectBranchPref(projectId, pref) {
  if (!projectId) return;
  const normalized = {
    mode: ['worktree', 'default', 'custom'].includes(pref?.mode) ? pref.mode : 'worktree',
    custom_branch: typeof pref?.custom_branch === 'string' && pref.custom_branch.trim() ? pref.custom_branch.trim() : null,
  };
  if (normalized.mode === 'custom' && !normalized.custom_branch) normalized.mode = 'worktree';
  const project = state.projects.find(item => item.id === projectId);
  if (project) project.branch_preference = normalized;
  const cached = state.projectBranches.get(projectId);
  if (cached) state.projectBranches.set(projectId, {...cached, preference: normalized});
}
async function loadProjectBranches(projectId, force = false) {
  if (!projectId || projectId === 'external') return null;
  const existing = state.projectBranches.get(projectId);
  if (!force && existing && !existing.error && existing.fetchedAt && Date.now() - existing.fetchedAt < 15000) {
    return existing;
  }
  state.projectBranches.set(projectId, {
    ...(existing || {}),
    loading: true,
    error: '',
  });
  if (state.branchPickerOpen && state.draft?.project_id === projectId) renderBranchPicker();
  try {
    const data = await api(`/api/projects/${encodeURIComponent(projectId)}/branches`);
    const entry = {
      is_git: data?.is_git !== false,
      default_branch: data?.default_branch || null,
      current_branch: data?.current_branch || null,
      preference: data?.preference || projectBranchPref(projectId),
      branches: Array.isArray(data?.branches) ? data.branches : [],
      loading: false,
      error: '',
      fetchedAt: Date.now(),
    };
    state.projectBranches.set(projectId, entry);
    const project = state.projects.find(item => item.id === projectId);
    if (project) {
      project.repo_default_branch = entry.default_branch;
      project.branch_preference = entry.preference;
    }
    if (state.draft?.project_id === projectId && !state.draft.createRequestId) {
      if (!state.draft._branchUserSet) {
        applyProjectBranchPreference(state.draft, projectId);
      } else if (state.draft.branch_mode === 'default' && entry.default_branch) {
        state.draft.branch = entry.default_branch;
      }
      persistNewDraft(state.draft);
      renderDraftSettings();
    } else if (state.branchPickerOpen && state.draft?.project_id === projectId) {
      renderBranchPicker();
    }
    return entry;
  } catch (error) {
    state.projectBranches.set(projectId, {
      ...(state.projectBranches.get(projectId) || {}),
      loading: false,
      error: error?.status === 404 ? '' : (error?.message || 'Could not load branches'),
    });
    if (state.branchPickerOpen && state.draft?.project_id === projectId) renderBranchPicker();
    return null;
  }
}
async function saveProjectBranchPreference(projectId, payload) {
  if (!projectId || projectId === 'external') return;
  const current = projectBranchPref(projectId);
  const nextCustom = Object.hasOwn(payload, 'customBranch')
    ? (typeof payload.customBranch === 'string' && payload.customBranch.trim() ? payload.customBranch.trim() : null)
    : current.custom_branch;
  const nextMode = payload.mode || (nextCustom ? 'custom' : 'worktree');
  updateCachedProjectBranchPref(projectId, {mode: nextMode, custom_branch: nextCustom});
  renderDraftSettings();
  try {
    const saved = await api(`/api/projects/${encodeURIComponent(projectId)}/branch-preference`, payload, 'POST');
    if (saved) {
      updateCachedProjectBranchPref(projectId, {mode: saved.mode, custom_branch: saved.custom_branch});
      renderDraftSettings();
    }
  } catch (error) {
    if (error?.status && error.status !== 404) notify(error.message);
  }
}
function closeBranchPicker() {
  state.branchPickerOpen = false;
  state.branchPickerQuery = '';
  const picker = $('#draft-branch-picker');
  if (picker) {picker.hidden = true; picker.classList.remove('open-down');}
  const search = $('#draft-branch-search');
  if (search) search.value = '';
  const customPill = $('#draft-branch-toggle [data-branch-slot="custom"]');
  if (customPill) customPill.setAttribute('aria-expanded', 'false');
}
function openBranchPicker() {
  const t = selected();
  if (!t?.draft || !t.project_id || state.sending || t.createRequestId) return;
  state.branchPickerOpen = true;
  state.branchPickerQuery = '';
  const search = $('#draft-branch-search');
  if (search) search.value = '';
  renderBranchPicker();
  const info = projectBranchInfo(t.project_id);
  if (!info || info.error || !info.branches?.length) void loadProjectBranches(t.project_id, true);
  requestAnimationFrame(() => search?.focus());
}
function renderBranchPicker() {
  const picker = $('#draft-branch-picker'), list = $('#draft-branch-picker-list'), status = $('#draft-branch-picker-status'), foot = $('#draft-branch-picker-foot');
  const customPill = $('#draft-branch-toggle [data-branch-slot="custom"]');
  const t = selected();
  if (!picker || !list || !status || !foot) return;
  if (!state.branchPickerOpen || !t?.draft || !t.project_id) {
    picker.hidden = true;
    picker.classList.remove('open-down');
    customPill?.setAttribute('aria-expanded', 'false');
    return;
  }
  const toggleRect = $('#draft-branch-toggle')?.getBoundingClientRect();
  picker.classList.toggle('open-down', Boolean(toggleRect && toggleRect.top < 260));
  picker.hidden = false;
  customPill?.setAttribute('aria-expanded', 'true');

  const info = projectBranchInfo(t.project_id);
  const pref = projectBranchPref(t.project_id);
  const defBranch = projectDefaultBranch(t.project_id);
  const rawQuery = (state.branchPickerQuery || '').trim();
  const query = rawQuery.toLowerCase();
  const allBranches = Array.isArray(info?.branches) ? info.branches : [];
  const hasGenerated = allBranches.some(branch => branch.generated);

  let visible;
  if (!query) {
    const nonGen = allBranches.filter(branch => !branch.generated);
    const nonDefault = nonGen.filter(branch => branch.name !== defBranch || branch.name === pref.custom_branch);
    visible = (nonDefault.length ? nonDefault : nonGen).slice(0, 60);
  } else {
    visible = allBranches.filter(branch => branch.name.toLowerCase().includes(query)).slice(0, 60);
  }

  let html = '';
  for (const branch of visible) {
    const selectedOpt = branch.name === pref.custom_branch;
    const tags = [];
    if (selectedOpt) tags.push('saved');
    if (branch.is_current) tags.push('current');
    else if (branch.checked_out_at) tags.push('worktree');
    if (!branch.local && branch.remote) tags.push('remote');
    html += `<button type="button" class="draft-branch-option" role="option" aria-selected="${selectedOpt ? 'true' : 'false'}" data-branch-option="${esc(branch.name)}"><span class="draft-branch-option-name">${esc(branch.name)}</span>${tags.length ? `<span class="draft-branch-option-tags">${tags.map(tag => `<span class="draft-branch-tag">${esc(tag)}</span>`).join('')}</span>` : ''}</button>`;
  }
  const validTypedBranch = Boolean(rawQuery && rawQuery.length <= 200 && !/\s/.test(rawQuery) && !rawQuery.startsWith('-') && !rawQuery.startsWith('refs/'));
  if (validTypedBranch && !visible.some(branch => branch.name === rawQuery)) {
    html += `<button type="button" class="draft-branch-option" role="option" aria-selected="false" data-branch-option="${esc(rawQuery)}"><span class="draft-branch-option-name">Use &ldquo;${esc(rawQuery)}&rdquo;</span><span class="draft-branch-option-tags"><span class="draft-branch-tag">branch</span></span></button>`;
  }
  list.innerHTML = html;

  let statusText = '';
  if (info?.loading && !allBranches.length) statusText = 'Loading branches…';
  else if (info?.error) statusText = `${info.error} — type a branch name above.`;
  else if (!query && hasGenerated && visible.length) statusText = 'Showing project branches · type to search agent/* branches';
  else if (!visible.length && !validTypedBranch) statusText = 'No matching branches';
  status.textContent = statusText;
  status.hidden = !statusText;
  foot.hidden = !pref.custom_branch;
}
function selectCustomBranch(branchName) {
  const t = selected(), cleaned = String(branchName || '').trim();
  if (!t?.draft || !t.project_id || !cleaned) return;
  t.branch_mode = 'custom';
  t.branch = cleaned;
  t._branchUserSet = true;
  closeBranchPicker();
  persistNewDraft(t);
  renderControls();
  void saveProjectBranchPreference(t.project_id, {mode:'custom', customBranch:cleaned});
}
function setDraftBranchSlot(slot, {allowPicker = true} = {}) {
  const t = selected();
  if (!t?.draft || state.sending || t.createRequestId) return;
  const pref = projectBranchPref(t.project_id);
  if (slot === 'worktree') {
    closeBranchPicker();
    t.branch_mode = 'worktree';
    t.branch = null;
    t._branchUserSet = true;
    persistNewDraft(t);
    renderControls();
    void saveProjectBranchPreference(t.project_id, {mode:'worktree'});
    return;
  }
  if (slot === 'default') {
    closeBranchPicker();
    t.branch_mode = 'default';
    t.branch = projectDefaultBranch(t.project_id);
    t._branchUserSet = true;
    persistNewDraft(t);
    renderControls();
    void saveProjectBranchPreference(t.project_id, {mode:'default'});
    return;
  }
  if (slot === 'custom') {
    if (!pref.custom_branch) {
      if (allowPicker) openBranchPicker();
      return;
    }
    if (allowPicker && t.branch_mode === 'custom') {
      if (state.branchPickerOpen) closeBranchPicker(); else openBranchPicker();
      return;
    }
    closeBranchPicker();
    t.branch_mode = 'custom';
    t.branch = pref.custom_branch;
    t._branchUserSet = true;
    persistNewDraft(t);
    renderControls();
    void saveProjectBranchPreference(t.project_id, {mode:'custom'});
  }
}
function renderDraftSettings() {
  const panel = $('#draft-settings'), t = selected();
  if (!panel) return;
  panel.hidden = !t?.draft;
  $('#chat')?.classList.toggle('is-draft', Boolean(t?.draft));
  if (!t?.draft) {closeBranchPicker(); return;}
  if (!state.models[t.agent] && !state.modelsLoading) void loadModels();
  const projects = state.projects.filter(project => !project.external);
  $('#draft-project').innerHTML = projects.map(project => `<option value="${esc(project.id)}">${esc(project.name)}</option>`).join('');
  $('#draft-project').value = t.project_id;
  const agent = t.agent || 'codex';
  $('#draft-agent').value = agent;
  const pills = $$('#draft-agent-toggle .pill');
  pills.forEach(btn => {
    const active = btn.dataset.agent === agent;
    btn.classList.toggle('active', active);
    btn.setAttribute('aria-pressed', active ? 'true' : 'false');
    btn.setAttribute('aria-checked', active ? 'true' : 'false');
    btn.disabled = Boolean(state.sending || t.createRequestId);
  });
  // The selection is a single pill that slides, so the row never reflows or wraps.
  const toggler = $('#draft-agent-toggle');
  const pillIndex = pills.findIndex(btn => btn.dataset.agent === agent);
  toggler.style.setProperty('--pill-count', pills.length);
  toggler.style.setProperty('--pill-index', pillIndex < 0 ? 0 : pillIndex);
  const access = $('#draft-access');
  access.querySelector('[value="yolo"]').hidden = !['codex','agy','cmd','cmdc','claude'].includes(t.agent);
  access.querySelector('[value="writing"]').textContent = t.agent === 'codex' ? 'Sandbox · project writes' : t.agent === 'agy' || t.agent === 'claude' ? 'Sandbox · accept edits' : 'Sandbox · auto-accept';
  access.value = draftAccess(t);
  const modelSelect = $('#draft-model');
  const agentModels = state.models[t.agent] || defaultModels[t.agent] || [];
  let modelHtml = '<option value="">Agent default</option>';
  let modelFound = !t.model;
  for (const m of agentModels) {
    if (m.id === t.model) modelFound = true;
    modelHtml += `<option value="${esc(m.id)}">${esc(m.label || m.id)}</option>`;
  }
  if (t.model && !modelFound) {
    modelHtml += `<option value="${esc(t.model)}">${esc(t.model)}</option>`;
  }
  modelSelect.innerHTML = modelHtml;
  modelSelect.value = t.model || '';
  const branchField = $('#draft-branch-field');
  const branchInfo = projectBranchInfo(t.project_id);
  const isGit = branchInfo?.is_git !== false;
  if (branchField) {
    branchField.hidden = !t.project_id || !isGit;
    if (!branchField.hidden) {
      const pref = projectBranchPref(t.project_id);
      const defBranch = projectDefaultBranch(t.project_id);
      const savedCustom = pref.custom_branch;
      let activeSlot = ['worktree', 'default', 'custom'].includes(t.branch_mode) ? t.branch_mode : 'worktree';
      if (activeSlot === 'custom' && !(t.branch || savedCustom)) activeSlot = 'worktree';
      const activeBranch = activeSlot === 'default' ? (t.branch || defBranch) : activeSlot === 'custom' ? (t.branch || savedCustom) : '';
      const defLabel = $('#draft-branch-default-label'), customLabel = $('#draft-branch-custom-label');
      if (defLabel) {
        defLabel.textContent = defBranch;
        defLabel.closest('.pill')?.setAttribute('title', `Default branch: ${defBranch}`);
      }
      if (customLabel) {
        const displayCustom = activeSlot === 'custom' ? (t.branch || savedCustom) : savedCustom;
        customLabel.textContent = displayCustom || 'Pick branch';
        const customPill = customLabel.closest('.pill');
        customPill?.classList.toggle('is-unset', !displayCustom);
        customPill?.setAttribute('title', displayCustom ? `Saved branch: ${displayCustom} (click ▾ to change)` : 'Pick a persistent branch for this project');
      }
      const changeBtn = $('#draft-branch-change');
      const controlsDisabled = Boolean(state.sending || t.createRequestId);
      if (changeBtn) {
        changeBtn.hidden = !savedCustom || controlsDisabled;
        changeBtn.disabled = controlsDisabled;
      }
      const hint = $('#draft-branch-hint');
      if (hint) {
        hint.textContent = activeSlot === 'worktree'
          ? `Isolated worktree from ${defBranch}`
          : activeSlot === 'default'
            ? `Direct on ${defBranch}`
            : `Direct on ${activeBranch}`;
      }
      const branchPills = $$('#draft-branch-toggle .pill');
      branchPills.forEach(btn => {
        const active = btn.dataset.branchSlot === activeSlot;
        btn.classList.toggle('active', active);
        btn.setAttribute('aria-pressed', active ? 'true' : 'false');
        btn.setAttribute('aria-checked', active ? 'true' : 'false');
        btn.disabled = controlsDisabled;
      });
      const branchToggler = $('#draft-branch-toggle');
      const bIndex = branchPills.findIndex(btn => btn.dataset.branchSlot === activeSlot);
      branchToggler?.style.setProperty('--pill-count', branchPills.length);
      branchToggler?.style.setProperty('--pill-index', bIndex < 0 ? 0 : bIndex);
      if ($('#draft-branch-mode')) $('#draft-branch-mode').value = activeSlot;
      if ($('#draft-branch')) $('#draft-branch').value = activeBranch || '';
      if (state.branchPickerOpen) renderBranchPicker();
    } else {
      closeBranchPicker();
    }
  }
  panel.querySelectorAll('select,input:not(#draft-branch-search)').forEach(input => {input.disabled = state.sending || Boolean(t.createRequestId) || (input === $('#draft-project') && !projects.length);});
  if ($('#draft-branch-search')) $('#draft-branch-search').disabled = Boolean(state.sending || t.createRequestId);
  const discard = panel.querySelector('[data-draft-discard]');
  if (discard) discard.disabled = Boolean(state.sending);
}
function newDraft(projectId = null) {
  const projects = state.projects.filter(project => !project.external);
  let saved = null;
  try {saved = JSON.parse(stored(NEW_DRAFT_KEY, 'null'));} catch {}
  const draft = saved?.id ? {...saved} : {id:`draft-${Date.now()}-${Math.random().toString(36).slice(2,8)}`,title:'New conversation',agent:'codex',model:null,read_only:false,permission_mode:'yolo',prompt:''};
  // An explicit project (the per-project "+" button) must beat the persisted draft's project.
  const preferredProject = projectId || (saved?.id ? saved.project_id : selected()?.project_id);
  const project = projects.find(item => item.id === preferredProject) || projects[0];
  const resolvedProjectId = project?.id || '';
  const result = {...draft,draft:true,project_id:resolvedProjectId,project_name:project?.name || '',status:'draft',can_send:true};
  const sameSavedProject = Boolean(saved?.id && saved.project_id === resolvedProjectId && (!projectId || projectId === saved.project_id));
  if (sameSavedProject && saved.branch_mode && (saved.branch_user_set || saved.createRequestId)) {
    result.branch_mode = saved.branch_mode;
    result.branch = saved.branch || null;
    result._branchUserSet = true;
  } else {
    result._branchUserSet = false;
    applyProjectBranchPreference(result, resolvedProjectId);
  }
  return result;
}
function setTab(tab) {
  if (!selected() || !['conversation','terminal','preview','git'].includes(tab)) return;
  if (state.draft && tab !== 'conversation') tab = 'conversation';
  state.tab = tab;
  $$('.thread-tab').forEach(button => {const active = button.dataset.tab === tab; button.classList.toggle('active',active); button.setAttribute('aria-selected',String(active));});
  $$('.tab-panel').forEach(panel => {panel.hidden = panel.id !== `tab-${tab}`;});
  $('#thread-actions')?.removeAttribute('open');
  if (tab !== 'terminal') {
    clearTimeout(state.terminal.reconnectTimer); state.terminal.reconnectTimer = null;
    clearTimeout(state.terminal.resizeTimer); state.terminal.resizeTimer = null;
  }
  if (tab === 'terminal') {renderTerminal(); if (selected().terminal_live) connectTerminal(); else resizeTerminal();}
  if (tab === 'preview') {renderDevControls();}
  if (tab === 'git') {void loadGit(); scheduleGitRefresh();}
}
let lastRoutedHref = null;
function home(push = true) {
  closeModelPicker();
  closeMessagePopover();
  closeUsagePopover();
  closeSubagentViewer();
  state.subagentViewer.mobileOpen = false;
  state.token++; disconnect(); resetTerminal(); state.selected = null; state.draft = null; state.tab = 'conversation'; state.git = {id:null,loading:false,error:'',data:null,path:null,staged:false,diff:null,diffLoading:false}; clearRetry(); closeDrawer();
  if (push) {history.pushState({}, '', location.pathname); lastRoutedHref = location.href;}
  $('#chat').hidden = true; $('#inbox').hidden = true; $('#dashboard').hidden = false; renderControls(); renderProjects();
}
function resizeInput() {const input = $('#message-input'); input.style.height = 'auto'; input.style.height = `${Math.min(input.scrollHeight,180)}px`;}
function renderDevControls() {
  const controls = $('#dev-controls'), t = selected(), dev = t?.dev;
  if (!controls) return;
  $('#preview-empty').hidden = Boolean(dev?.supported);
  controls.hidden = !dev?.supported;
  if (!dev?.supported) return;
  const active = ['configuring','starting','launching','running'].includes(dev.status), running = dev.status === 'running' && Boolean(dev.preview_url);
  const button = action => controls.querySelector('[data-dev-action="' + action + '"]');
  button('start').hidden = active; button('start').disabled = state.devSending;
  button('open').hidden = !running; button('open').disabled = !running || state.devSending;
  button('logs').disabled = state.devSending;
  button('stop').hidden = !active; button('stop').disabled = state.devSending;
  const labels = {configuring:'Preparing…',starting:'Starting…',launching:'Starting…',running:'Running',stopped:'Stopped',failed:'Failed',finished:'Finished'};
  $('#dev-status').textContent = (labels[dev.status] || dev.status) + (dev.error ? ' · ' + dev.error : '');
}
function renderDevLogs() {
  const output = $('#dev-output'), t = selected(), dev = t?.dev;
  if (!output) return;
  output.textContent = state.devLogs.length ? state.devLogs.map(log => '[' + log.stream + '] ' + log.text).join('\n') : (dev?.error || 'No dev output yet.');
  output.scrollTop = output.scrollHeight;
  $('#dev-log-status').textContent = dev?.supported ? (dev.status + ' · ' + dev.cwd) : 'Dev preview unavailable';
}
function addDevLogs(logs) {
  const known = new Set(state.devLogs.map(log => log.id));
  const fresh = (logs || []).filter(log => !known.has(log.id));
  if (!fresh.length) return;
  state.devLogs = state.devLogs.concat(fresh).slice(-2000);
  renderDevLogs();
}
async function loadDevLogs(reset = false) {
  const id = state.selected;
  if (!id) return;
  const after = reset ? 0 : state.devCursor;
  const data = await api('/api/conversations/' + encodeURIComponent(id) + '/dev/logs?after=' + after);
  if (state.selected !== id) return;
  if (reset) {state.devLogs = []; state.devCursor = 0;}
  addDevLogs(data.logs || []);
  state.devCursor = Math.max(state.devCursor, Number(data.cursor || 0));
  const thread = selected();
  if (thread && data.dev) {thread.dev = data.dev; renderDevControls();}
  renderDevLogs();
}
async function devAction(operation) {
  const t = selected(), dev = t?.dev;
  if (!dev?.supported) return;
  if (operation === 'open') {
    if (dev.status === 'running' && dev.preview_url) window.open(dev.preview_url, '_blank', 'noopener,noreferrer');
    return;
  }
  if (operation === 'logs') {
    if (!$('#dev-dialog').open) $('#dev-dialog').showModal();
    renderDevLogs();
    try {await loadDevLogs(false);} catch (error) {notify(error.message);}
    return;
  }
  if (operation === 'refresh') {
    try {await loadDevLogs(false);} catch (error) {notify(error.message);}
    return;
  }
  if (!['start','stop','restart'].includes(operation) || state.devSending) return;
  state.devSending = true; renderControls();
  try {
    const updated = await api('/api/conversations/' + encodeURIComponent(t.id) + '/dev/' + operation, {});
    merge(updated); await loadDevLogs(false);
    notify(operation === 'start' ? 'Dev server starting' : operation === 'stop' ? 'Dev server stopped' : 'Dev server restarting');
  } catch (error) {notify(error.message);}
  finally {state.devSending = false; renderControls(); renderDevLogs();}
}
function scxWaiting(t) {return t?.agent === 'codex' && (t.scx_ready === false || t.first_prompt_ready === false || ['pending','waiting'].includes(t.scx_ready_status) || t.first_prompt_status === 'pending');}
function renderCheckpoint(t) {
  const panel = $('#checkpoint'), text = $('#checkpoint-text'), meta = $('#checkpoint-meta');
  if (!panel || !text || !meta) return;
  const body = t?.checkpoint_text || '';
  panel.hidden = !body;
  if (!body) {
    if (text.textContent) text.textContent = '';
    if (meta.textContent) meta.textContent = '';
    return;
  }
  const source = t.checkpoint_source === 'final_answer' ? 'final answer' : 'last assistant answer';
  const metaText = ` · ${source}${t.checkpoint_at ? ' · ' + new Date(t.checkpoint_at).toLocaleString() : ''}`;
  if (meta.textContent !== metaText) meta.textContent = metaText;
  if (text.textContent !== body) text.textContent = body;
}
function renderSpawnInfo(t) {
  const host = $('#thread-spawn');
  if (!host) return;
  const parts = [];
  if (t && !t.draft && t.parent_task_id) {
    const parent = state.threads.find(item => item.id === t.parent_task_id);
    const kind = t.spawn_kind === 'session' ? 'session' : 'task';
    parts.push(`<p class="spawn-chip">Spawned by <a href="#task=${encodeURIComponent(t.parent_task_id)}">${esc(parent?.title || t.parent_task_id)}</a> <span class="muted">· ${esc(kind)} · ${esc(t.spawn_role || 'subagent')}</span></p>`);
  }
  const children = t && !t.draft ? state.threads.filter(item => item.parent_task_id === t.id && !item.archived_at && !isSubagentDone(item)) : [];
  if (children.length) {
    const rows = children.map(child => {
      const detail = [agents[child.agent] || child.agent, child.model, child.reasoning_effort, child.service_tier, child.status].filter(Boolean).join(' · ');
      return `<li><a href="#task=${encodeURIComponent(child.id)}">${esc(child.title || child.id)}</a> <span class="muted">${esc(detail)}</span></li>`;
    }).join('');
    parts.push(`<details class="spawn-children"${children.length <= 3 ? ' open' : ''}><summary>Children · ${children.length}</summary><ul>${rows}</ul></details>`);
  }
  const html = parts.join('');
  if (host.dataset.signature !== html) {
    host.dataset.signature = html;
    host.innerHTML = html;
  }
  host.hidden = !parts.length;
}
function subagentRootOf(thread) {
  const byId = new Map(state.threads.map(item => [item.id, item]));
  let current = thread, guard = 0;
  while (current?.parent_task_id && byId.has(current.parent_task_id) && guard++ < 20) current = byId.get(current.parent_task_id);
  return current;
}
function subagentPanelData(t) {
  if (!t || t.draft) return {root: null, children: [], nativeChildren: [], hubChildren: [], swarm: null};
  const alive = item => item.parent_task_id && isSubagent(item) && !item.archived_at && !isSubagentDone(item);
  const ownHub = state.threads.filter(item => alive(item) && item.parent_task_id === t.id);
  const root = ownHub.length ? t : (subagentRootOf(t) || t);
  const hubChildren = ownHub.length ? ownHub : (root && root.id !== t.id ? state.threads.filter(item => alive(item) && item.parent_task_id === root.id) : []);
  const rawNative = Array.isArray(t.subagents) && t.subagents.length ? t.subagents : (Array.isArray(root?.subagents) ? root.subagents : []);
  const nativeChildren = rawNative.filter(item => item && typeof item === 'object' && item.id);
  const swarm = t.swarm || root?.swarm || null;
  return {root, children: [...nativeChildren, ...hubChildren], nativeChildren, hubChildren, swarm};
}
function subagentStatusValue(child) {
  if (child?.source === 'native') {
    const act = child.activity_status;
    if (['working', 'pending', 'blocked', 'done', 'idle'].includes(act)) return act;
    if (child.status === 'running') return 'working';
    if (child.status === 'waiting') return 'pending';
    if (child.status === 'failed') return 'blocked';
    return 'done';
  }
  return indicator(child);
}
function subagentStatusLabel(child) {
  const status = subagentStatusValue(child);
  return {working:'working', pending:'waiting', blocked:'blocked', done:'done', idle:'idle'}[status] || status;
}
function renderSubagents() {
  const panel = $('#subagent-panel'), toggleBtn = $('#toggle-subagents'), topCount = $('#topbar-subagent-count');
  if (!panel) return;
  const t = selected(), chat = $('#chat');
  const {root, children, nativeChildren, hubChildren, swarm} = subagentPanelData(t);
  const hasAny = Boolean(t && !t.draft && chat && !chat.hidden && root && (children.length || swarm?.board_count));
  if (!hasAny) {
    panel.hidden = true;
    panel.classList.remove('mobile-open', 'desktop-collapsed');
    if (toggleBtn) {toggleBtn.hidden = true; toggleBtn.setAttribute('aria-expanded', 'false');}
    if (state.subagentViewer.parentId && state.subagentViewer.parentId !== t?.id) closeSubagentViewer();
    return;
  }
  const totalCount = children.length;
  if (toggleBtn) {
    toggleBtn.hidden = false;
    const isExpanded = innerWidth < 1100 ? Boolean(state.subagentViewer.mobileOpen) : !state.subagentViewer.panelCollapsed;
    toggleBtn.setAttribute('aria-expanded', String(isExpanded));
    if (topCount) topCount.textContent = totalCount ? String(totalCount) : '';
  }
  panel.hidden = Boolean(state.subagentViewer.panelCollapsed && innerWidth >= 1100);
  panel.classList.toggle('desktop-collapsed', Boolean(state.subagentViewer.panelCollapsed));
  panel.classList.toggle('mobile-open', Boolean(state.subagentViewer.mobileOpen));

  const eyebrow = $('#subagent-eyebrow');
  const eyebrowText = swarm ? 'SWARM · SUBAGENTS' : 'SUBAGENTS';
  if (eyebrow && eyebrow.textContent !== eyebrowText) eyebrow.textContent = eyebrowText;
  const rootTitle = swarm?.title || root.title || root.id;
  if ($('#subagent-root').textContent !== rootTitle) $('#subagent-root').textContent = rootTitle;
  $('#subagent-root').title = rootTitle;

  const count = $('#subagent-count'), empty = $('#subagent-empty'), list = $('#subagent-list');
  const filtersEl = $('#subagent-filters'), swarmBar = $('#subagent-swarm-bar');
  const countStr = String(totalCount);
  if (count.textContent !== countStr) count.textContent = countStr;
  count.hidden = false;

  if (filtersEl) {
    if (nativeChildren.length > 1) {
      const activeCount = nativeChildren.filter(c => ['working', 'pending'].includes(subagentStatusValue(c))).length;
      const doneCount = nativeChildren.length - activeCount;
      const filter = state.subagentViewer.filter || 'all';
      const filterHtml = [
        ['all', `All · ${nativeChildren.length}`],
        ['active', `Active · ${activeCount}`],
        ['done', `Done · ${doneCount}`],
      ].map(([key, label]) => `<button type="button" role="tab" class="subagent-filter-btn${filter === key ? ' active' : ''}" aria-selected="${filter === key}" data-subagent-filter="${key}">${esc(label)}</button>`).join('');
      if (filtersEl.dataset.signature !== filterHtml) {
        filtersEl.dataset.signature = filterHtml;
        filtersEl.innerHTML = filterHtml;
      }
      filtersEl.hidden = false;
    } else {
      filtersEl.hidden = true;
    }
  }

  if (swarmBar) {
    if (swarm && swarm.board_count > 0) {
      const boardCurrent = state.subagentViewer.parentId === t.id && state.subagentViewer.subagentId === '__swarm_board__';
      const boardHtml = `<button type="button" class="subagent-board-btn${boardCurrent ? ' is-current' : ''}" data-subagent-board="__swarm_board__"><span class="subagent-board-main"><span class="subagent-board-title"><svg viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="2" y="2.5" width="12" height="11" rx="2"/><path d="M5 6h6M5 9.5h4"/></svg><span>Swarm Message Board</span></span><span class="subagent-board-meta">${esc(swarm.board_count)} shared board post${swarm.board_count === 1 ? '' : 's'}</span></span><span class="subagent-status-pill">Board</span></button>`;
      if (swarmBar.dataset.signature !== boardHtml) {
        swarmBar.dataset.signature = boardHtml;
        swarmBar.innerHTML = boardHtml;
      }
      swarmBar.hidden = false;
    } else {
      swarmBar.hidden = true;
    }
  }

  const activeFilter = nativeChildren.length > 1 ? (state.subagentViewer.filter || 'all') : 'all';
  const filteredNative = nativeChildren.filter(child => {
    const st = subagentStatusValue(child);
    if (activeFilter === 'active') return st === 'working' || st === 'pending';
    if (activeFilter === 'done') return st !== 'working' && st !== 'pending';
    return true;
  });
  const visibleChildren = [...filteredNative, ...hubChildren];
  empty.hidden = visibleChildren.length > 0;

  const html = visibleChildren.map(child => {
    const isNative = child.source === 'native';
    const status = subagentStatusValue(child), label = subagentStatusLabel(child);
    const current = isNative
      ? (state.subagentViewer.parentId === t.id && state.subagentViewer.subagentId === child.id)
      : (child.id === t.id || (state.subagentViewer.parentId === t.id && state.subagentViewer.subagentId === child.id));
    if (isNative) {
      const toolInfo = child.tool_count ? `${child.tool_count} tool${child.tool_count === 1 ? '' : 's'}` : '';
      const meta = [agents[child.agent] || child.agent, child.type_name, child.model, child.effort, toolInfo, label].filter(Boolean).join(' · ');
      const result = String(child.summary || '').trim();
      return `<a class="subagent-card subagent-card-native${current ? ' is-current' : ''}" data-subagent-card="${esc(child.id)}" data-subagent-native="${esc(child.id)}" href="#task=${encodeURIComponent(t.id)}&subagent=${encodeURIComponent(child.id)}"${current ? ' aria-current="true"' : ''}><img class="subagent-icon" src="${icon(child.agent)}" alt=""><span class="subagent-card-main"><span class="subagent-card-top"><span class="subagent-card-title">${esc(child.title || child.id)}</span><span class="subagent-status-pill status-${esc(status)}">${esc(label)}</span>${status !== 'idle' ? dot(status, label) : ''}</span><span class="subagent-card-meta">${esc(meta)}</span>${result ? `<span class="subagent-card-result">${esc(result)}</span>` : ''}</span></a>`;
    }
    const meta = [agents[child.agent] || child.agent, child.model, child.reasoning_effort, child.service_tier, label].filter(Boolean).join(' · ');
    const result = String(child.summary || '').trim();
    return `<a class="subagent-card${current ? ' is-current' : ''}" data-subagent-card="${esc(child.id)}" href="#task=${encodeURIComponent(child.id)}"${current ? ' aria-current="true"' : ''}><img class="subagent-icon" src="${icon(child.agent)}" alt=""><span class="subagent-card-main"><span class="subagent-card-top"><span class="subagent-card-title">${esc(child.title || child.id)}</span>${status !== 'idle' ? dot(status, label) : ''}</span><span class="subagent-card-meta">${esc(meta)}</span>${result ? `<span class="subagent-card-result">${esc(result)}</span>` : ''}</span></a>`;
  }).join('');
  if (list.dataset.signature !== html) {
    list.dataset.signature = html;
    list.innerHTML = html;
  }

  // If the subagent thread viewer is currently open for one of this conversation's subagents
  // and its live signature changed, refresh its messages automatically.
  if (state.subagentViewer.parentId === t.id && state.subagentViewer.subagentId && !state.subagentViewer.loading) {
    const activeSubId = state.subagentViewer.subagentId;
    const liveItem = activeSubId === '__swarm_board__'
      ? swarm
      : nativeChildren.find(c => c.id === activeSubId);
    if (liveItem) {
      const nextSig = JSON.stringify([liveItem.status, liveItem.activity_status, liveItem.message_count, liveItem.tool_count, liveItem.board_count, liveItem.updated_at, liveItem.summary]);
      if (state.subagentViewer.liveSignature && state.subagentViewer.liveSignature !== nextSig) {
        state.subagentViewer.liveSignature = nextSig;
        void loadSubagentThread(t.id, activeSubId, {silent: true});
      }
    }
  }
}

function renderSubagentViewer() {
  const viewer = $('#subagent-viewer'), shell = $('.shell');
  if (!viewer) return;
  const sv = state.subagentViewer;
  const t = selected();
  if (!sv.subagentId || !t || sv.parentId !== t.id || $('#chat')?.hidden) {
    viewer.hidden = true;
    viewer.classList.remove('is-expanded');
    shell?.classList.remove('subagent-expanded');
    return;
  }
  viewer.hidden = false;
  viewer.classList.toggle('is-expanded', Boolean(sv.expanded));
  shell?.classList.toggle('subagent-expanded', Boolean(sv.expanded));
  const expandBtn = $('#subagent-viewer-expand');
  if (expandBtn) expandBtn.setAttribute('aria-pressed', String(Boolean(sv.expanded)));

  const sub = sv.subagent || (Array.isArray(t.subagents) ? t.subagents.find(c => c.id === sv.subagentId) : null) || {id: sv.subagentId, agent: t.agent, title: sv.subagentId};
  const agentKey = sub.agent || t.agent || 'agy';
  const iconEl = $('#subagent-viewer-icon');
  if (iconEl) {
    iconEl.src = icon(agentKey);
    iconEl.alt = agents[agentKey] || agentKey;
  }
  const eyebrowEl = $('#subagent-viewer-eyebrow');
  if (eyebrowEl) {
    eyebrowEl.textContent = sub.kind === 'swarm-board' ? 'SWARM BOARD' : sub.kind === 'swarm' ? 'SWARM WORKER THREAD' : 'SUBAGENT THREAD';
  }
  const statusVal = subagentStatusValue({...sub, source: sub.source || 'native'});
  const statusLabel = subagentStatusLabel({...sub, source: sub.source || 'native'});
  const badgeEl = $('#subagent-viewer-badge');
  if (badgeEl) {
    badgeEl.textContent = statusLabel;
    badgeEl.className = `subagent-status-pill status-${statusVal}`;
  }
  const titleEl = $('#subagent-viewer-title');
  if (titleEl) {
    titleEl.textContent = sub.title || sub.role || sub.id;
    titleEl.title = sub.title || sub.role || sub.id;
  }
  const metaEl = $('#subagent-viewer-meta');
  if (metaEl) {
    const parts = [
      agents[agentKey] || agentKey,
      sub.type_name && sub.type_name !== sub.title ? sub.type_name : '',
      sub.roster_name ? `@${sub.roster_name}` : '',
      sub.model || '',
      sub.effort || '',
      sub.workspace_mode ? `workspace:${sub.workspace_mode}` : '',
      sub.tool_count ? `${sub.tool_count} tools` : '',
      sub.id && sub.id !== '__swarm_board__' ? sub.id.slice(0, 12) : '',
    ].filter(Boolean);
    metaEl.textContent = parts.join(' · ');
  }
  const openLink = $('#subagent-viewer-link');
  if (openLink) {
    if (sub.source === 'hub') {
      openLink.href = `#task=${encodeURIComponent(sub.id)}`;
      openLink.hidden = false;
    } else {
      openLink.hidden = true;
    }
  }

  const container = $('#subagent-viewer-messages');
  if (!container) return;
  if (sv.loading && !sv.messages.length) {
    container.innerHTML = '<p class="empty">Loading subagent conversation…</p>';
    return;
  }
  if (sv.error && !sv.messages.length) {
    container.innerHTML = `<p class="empty">${esc(sv.error)}</p>`;
    return;
  }
  if (!sv.messages.length) {
    container.innerHTML = '<p class="empty">No messages recorded for this subagent yet.</p>';
    return;
  }
  const msgSig = `${sv.subagentId}:${sv.messages.length}:${sv.messages.at(-1)?.id || 0}:${sv.messages.at(-1)?.text?.length || 0}`;
  if (container.dataset.signature !== msgSig) {
    const scrollEl = $('#subagent-viewer-scroll');
    const wasNearBottom = !scrollEl || (scrollEl.scrollHeight - scrollEl.scrollTop - scrollEl.clientHeight < 120);
    container.dataset.signature = msgSig;
    container.innerHTML = sv.messages.map(messageMarkup).join('');
    HubActivity.groupAdjacent(container);
    if (scrollEl && wasNearBottom) {
      scrollEl.scrollTop = scrollEl.scrollHeight;
    }
  }
}

async function loadSubagentThread(taskId, subagentId, options = {}) {
  if (!taskId || !subagentId) return;
  const sv = state.subagentViewer;
  const seq = ++sv.requestSeq;
  if (!options.silent) {
    sv.loading = true;
    sv.error = '';
    renderSubagentViewer();
  }
  try {
    const data = await api(`/api/conversations/${encodeURIComponent(taskId)}/subagents/${encodeURIComponent(subagentId)}`);
    if (seq !== sv.requestSeq || sv.parentId !== taskId || sv.subagentId !== subagentId) return;
    sv.subagent = data.subagent || sv.subagent;
    sv.messages = Array.isArray(data.messages) ? data.messages : [];
    sv.error = '';
    if (sv.subagent) {
      sv.liveSignature = JSON.stringify([sv.subagent.status, sv.subagent.activity_status, sv.subagent.message_count, sv.subagent.tool_count, sv.subagent.board_count, sv.subagent.updated_at, sv.subagent.summary]);
    }
  } catch (error) {
    if (seq !== sv.requestSeq || sv.parentId !== taskId || sv.subagentId !== subagentId) return;
    sv.error = error.message || 'Could not load subagent conversation.';
  } finally {
    if (seq === sv.requestSeq) {
      sv.loading = false;
      renderSubagentViewer();
      renderSubagents();
    }
  }
}

function openSubagentViewer(subagentId, parentId = state.selected) {
  if (!parentId || !subagentId) return;
  const sv = state.subagentViewer;
  const sameTarget = sv.parentId === parentId && sv.subagentId === subagentId;
  sv.parentId = parentId;
  sv.subagentId = subagentId;
  sv.mobileOpen = false;
  if (!sameTarget) {
    sv.messages = [];
    sv.error = '';
    const t = selected();
    sv.subagent = (Array.isArray(t?.subagents) ? t.subagents.find(c => c.id === subagentId) : null) || null;
    const container = $('#subagent-viewer-messages');
    if (container) delete container.dataset.signature;
  }
  renderSubagentViewer();
  renderSubagents();
  void loadSubagentThread(parentId, subagentId);
}

function closeSubagentViewer() {
  const sv = state.subagentViewer;
  sv.requestSeq++;
  sv.parentId = null;
  sv.subagentId = null;
  sv.loading = false;
  sv.error = '';
  sv.subagent = null;
  sv.messages = [];
  sv.expanded = false;
  sv.liveSignature = '';
  const container = $('#subagent-viewer-messages');
  if (container) {
    delete container.dataset.signature;
    container.innerHTML = '';
  }
  renderSubagentViewer();
  renderSubagents();
}

function toggleSubagentViewerExpand() {
  state.subagentViewer.expanded = !state.subagentViewer.expanded;
  renderSubagentViewer();
}

function toggleSubagentsPanel() {
  if (innerWidth < 1100) {
    state.subagentViewer.mobileOpen = !state.subagentViewer.mobileOpen;
  } else {
    state.subagentViewer.panelCollapsed = !state.subagentViewer.panelCollapsed;
  }
  renderSubagents();
}
let currentUsageAgent = null, currentUsageModel = null;
function renderUsageDonut(agent, model) {
  const button = $('#composer-usage');
  if (!button) return;
  if (!agent) {
    const t = selected();
    agent = t?.agent;
    model = t?.model;
  }
  currentUsageAgent = agent;
  currentUsageModel = model;
  if (!agent) {
    button.hidden = true;
    closeUsagePopover();
    return;
  }
  const hubUsage = window.HubUsage;
  const indicator = hubUsage?.getIndicator ? hubUsage.getIndicator(agent, model) : null;
  const ring = button.querySelector('.usage-donut-ring');
  const CIRC = 47.12;

  if (!indicator || indicator.remainingPercent === null) {
    button.className = 'composer-usage usage-unknown';
    if (ring) {
      ring.style.strokeDasharray = '2 4';
      ring.style.strokeDashoffset = '0px';
    }
    const label = indicator?.agentLabel || agents[agent] || agent;
    const title = indicator?.error ? `${label}: ${indicator.error} · Click to view usage limits` : `${label} usage unavailable · Click to view usage limits`;
    button.title = title;
    button.setAttribute('aria-label', title);
    button.hidden = false;
    if (!$('#usage-popover')?.hidden) renderUsagePopover(agent, model);
    return;
  }

  const pct = indicator.remainingPercent;
  const offset = Math.max(0, Math.min(CIRC, CIRC * (1 - pct / 100)));
  const level = pct <= 10 ? 'usage-low' : pct <= 30 ? 'usage-warn' : 'usage-ok';
  button.className = `composer-usage ${level}`;
  if (ring) {
    ring.style.strokeDasharray = '47.12';
    ring.style.strokeDashoffset = `${offset.toFixed(2)}px`;
  }
  const pctText = Number.isInteger(pct) ? `${pct}%` : `${Math.round(pct * 10) / 10}%`;
  let title = `${pctText} left`;
  if (indicator.label) title += ` (${indicator.label})`;
  if (indicator.agentLabel) title += ` · ${indicator.agentLabel}`;
  if (indicator.resetsAt && hubUsage.countdown) {
    const cd = hubUsage.countdown(indicator.resetsAt, Date.now());
    if (cd) title += ` · Resets in ${cd}`;
  }
  title += ' · Click to view usage limits';
  button.title = title;
  button.setAttribute('aria-label', title);
  button.hidden = false;
  if (!$('#usage-popover')?.hidden) renderUsagePopover(agent, model);
}
function renderUsagePopover(agent, model) {
  const popover = $('#usage-popover');
  if (!popover || popover.hidden) return;
  if (!agent) {
    const t = selected();
    agent = t?.agent || currentUsageAgent;
    model = t?.model || currentUsageModel;
  }
  if (!agent) {
    closeUsagePopover();
    return;
  }
  const hubUsage = window.HubUsage;
  const indicator = hubUsage?.getIndicator ? hubUsage.getIndicator(agent, model) : null;
  const agentLabel = indicator?.agentLabel || agents[agent] || agent;
  const modelLabel = model ? model : 'Default model';
  const iconSrc = icon(agent);

  if (!indicator) {
    popover.innerHTML = `<div class="usage-popover-head"><div class="usage-popover-agent"><img class="usage-popover-icon" src="${esc(iconSrc)}" alt="${esc(agentLabel)}"><div><strong class="usage-popover-name">${esc(agentLabel)}</strong><span class="usage-popover-model muted">${esc(modelLabel)}</span></div></div><div class="usage-popover-actions"><button type="button" class="icon-button usage-popover-close" id="usage-popover-close" aria-label="Close usage popover" title="Close">×</button></div></div><div class="usage-popover-empty">Reading usage limits…</div><div class="usage-popover-foot"><button type="button" class="text-button usage-popover-all" id="usage-popover-all">All agent limits & auto-refresh →</button></div>`;
    bindUsagePopoverEvents(popover);
    return;
  }

  if (indicator.error || indicator.remainingPercent === null) {
    popover.innerHTML = `<div class="usage-popover-head"><div class="usage-popover-agent"><img class="usage-popover-icon" src="${esc(iconSrc)}" alt="${esc(agentLabel)}"><div><strong class="usage-popover-name">${esc(agentLabel)}</strong><span class="usage-popover-model muted">${esc(modelLabel)}</span></div></div><div class="usage-popover-actions"><button type="button" class="icon-button usage-popover-refresh" id="usage-popover-refresh" aria-label="Refresh usage" title="Refresh usage"><svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 12a9 9 0 0 0-9-9 9.75 9.75 0 0 0-6.74 2.74L3 8"/><path d="M3 3v5h5"/><path d="M3 12a9 9 0 0 0 9 9 9.75 9.75 0 0 0 6.74-2.74L21 16"/><path d="M21 21v-5h-5"/></svg></button><button type="button" class="icon-button usage-popover-close" id="usage-popover-close" aria-label="Close usage popover" title="Close">×</button></div></div><div class="usage-popover-card usage-unknown"><div class="usage-popover-empty">${esc(indicator.error || 'Usage limits are unavailable.')}</div></div><div class="usage-popover-foot"><button type="button" class="text-button usage-popover-all" id="usage-popover-all">All agent limits & auto-refresh →</button></div>`;
    bindUsagePopoverEvents(popover);
    return;
  }

  const pct = indicator.remainingPercent;
  const pctText = Number.isInteger(pct) ? `${pct}%` : `${Math.round(pct * 10) / 10}%`;
  const level = pct <= 10 ? 'usage-low' : pct <= 30 ? 'usage-warn' : 'usage-ok';
  const tagClass = pct <= 10 ? 'tag-low' : pct <= 30 ? 'tag-warn' : 'tag-ok';
  const tagLabel = indicator.exceeded ? 'Exceeded' : pct <= 10 ? 'Low' : pct <= 30 ? 'Warn' : 'Healthy';
  const basisLabel = indicator.label ? (indicator.groupName ? `${indicator.label} · ${indicator.groupName}` : indicator.label) : '5-hour limit';

  let resetText = 'Reset time unknown';
  if (indicator.resetsAt && hubUsage?.countdown) {
    const cd = hubUsage.countdown(indicator.resetsAt, Date.now());
    if (cd) resetText = `Resets in ${cd}`;
  }

  let extraHtml = '';
  const fullData = hubUsage?.getData ? hubUsage.getData() : null;
  const normAgent = agent === 'cmdc' ? 'cmd' : agent;
  const agentEntry = fullData?.agents?.find?.(a => a.agent === normAgent);
  if (agentEntry && Array.isArray(agentEntry.groups)) {
    const extraRows = [];
    for (const group of agentEntry.groups) {
      for (const win of (group.windows || [])) {
        if (win.label === indicator.label && Number(win.remainingPercent) === pct) continue;
        if (!Number.isFinite(win.remainingPercent)) continue;
        const wPct = Math.max(0, Math.min(100, win.remainingPercent));
        const wPctText = Number.isInteger(wPct) ? `${wPct}%` : `${Math.round(wPct * 10) / 10}%`;
        let wReset = '';
        if (win.resetsAt && hubUsage?.countdown) {
          const wcd = hubUsage.countdown(win.resetsAt, Date.now());
          if (wcd) wReset = `resets in ${wcd}`;
        }
        extraRows.push(`<div class="usage-popover-extra-row"><span>${esc(win.label || group.name || 'Window')}</span><span><strong>${esc(wPctText)}</strong>${wReset ? ` <span class="muted">(${esc(wReset)})</span>` : ''}</span></div>`);
      }
    }
    if (extraRows.length > 0) {
      extraHtml = `<div class="usage-popover-extra">${extraRows.join('')}</div>`;
    }
  }

  popover.innerHTML = `<div class="usage-popover-head"><div class="usage-popover-agent"><img class="usage-popover-icon" src="${esc(iconSrc)}" alt="${esc(agentLabel)}"><div><strong class="usage-popover-name">${esc(agentLabel)}</strong><span class="usage-popover-model muted">${esc(modelLabel)}</span></div></div><div class="usage-popover-actions"><button type="button" class="icon-button usage-popover-refresh" id="usage-popover-refresh" aria-label="Refresh usage" title="Refresh usage"><svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 12a9 9 0 0 0-9-9 9.75 9.75 0 0 0-6.74 2.74L3 8"/><path d="M3 3v5h5"/><path d="M3 12a9 9 0 0 0 9 9 9.75 9.75 0 0 0 6.74-2.74L21 16"/><path d="M21 21v-5h-5"/></svg></button><button type="button" class="icon-button usage-popover-close" id="usage-popover-close" aria-label="Close usage popover" title="Close">×</button></div></div><div class="usage-popover-card ${level}"><div class="usage-popover-metric"><div class="usage-popover-val-wrap"><span class="usage-popover-val">${esc(pctText)}</span><span class="usage-popover-tag ${tagClass}">${esc(tagLabel)}</span></div><span class="usage-popover-basis-label muted">${esc(basisLabel)}</span></div><div class="usage-popover-bar-track"><div class="usage-popover-bar-fill" style="width:${Math.max(2, Math.min(100, pct))}%;"></div></div><div class="usage-popover-reset"><svg class="usage-popover-clock" viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="10"/><polyline points="12 6 12 12 16 14"/></svg><span class="usage-popover-reset-text muted">${esc(resetText)}</span></div></div>${extraHtml}<div class="usage-popover-foot"><button type="button" class="text-button usage-popover-all" id="usage-popover-all">All agent limits & auto-refresh →</button></div>`;
  bindUsagePopoverEvents(popover);
}
function bindUsagePopoverEvents(popover) {
  const closeBtn = popover.querySelector('#usage-popover-close');
  if (closeBtn) {
    closeBtn.onclick = event => {
      event.preventDefault();
      event.stopPropagation();
      closeUsagePopover();
    };
  }
  const refreshBtn = popover.querySelector('#usage-popover-refresh');
  if (refreshBtn) {
    refreshBtn.onclick = async event => {
      event.preventDefault();
      event.stopPropagation();
      refreshBtn.classList.add('spinning');
      try {
        if (window.HubUsage?.refresh) await window.HubUsage.refresh(true);
      } finally {
        setTimeout(() => refreshBtn.classList.remove('spinning'), 500);
      }
    };
  }
  const allBtn = popover.querySelector('#usage-popover-all');
  if (allBtn) {
    allBtn.onclick = event => {
      event.preventDefault();
      event.stopPropagation();
      closeUsagePopover();
      const dialog = $('#usage-dialog');
      if (dialog && !dialog.open) dialog.showModal();
      if (window.HubUsage?.open) window.HubUsage.open();
    };
  }
}
function openUsagePopover() {
  const popover = $('#usage-popover');
  if (!popover) return;
  popover.hidden = false;
  $('#composer-usage')?.setAttribute('aria-expanded', 'true');
  renderUsagePopover(currentUsageAgent, currentUsageModel);
  if (window.HubUsage?.getData && !window.HubUsage.getData()) {
    void window.HubUsage.backgroundRefresh(false);
  }
}
function closeUsagePopover() {
  const popover = $('#usage-popover');
  if (!popover || popover.hidden) return;
  popover.hidden = true;
  $('#composer-usage')?.setAttribute('aria-expanded', 'false');
}
function toggleUsagePopover(event) {
  if (event) {
    event.preventDefault();
    event.stopPropagation();
  }
  const popover = $('#usage-popover');
  if (popover && !popover.hidden) {
    closeUsagePopover();
  } else {
    openUsagePopover();
  }
}
function threadSendState(t) {
  if (!t) return {canSend:false, sendDisabled:true, micDisabled:true, attachDisabled:true};
  if (t.draft) {
    const pendingCreate = Boolean(t.createRequestId), canRetryCreate = validPendingCreateRequest(t);
    return {
      canSend: true,
      sendDisabled: state.sending || (pendingCreate ? !canRetryCreate : (!t.project_id || !canSubmit(t))),
      micDisabled: Boolean(state.sending || pendingCreate || !t.project_id),
      attachDisabled: Boolean(state.sending || pendingCreate || !t.project_id),
    };
  }
  const archived = Boolean(t.archived_at || t.status === 'archived'), running = busy(t), waiting = scxWaiting(t), queued = Number(t.queued_count || 0), canQueue = t.agent !== 'codex' && !t.terminal_live && (running || queued > 0), canSend = !waiting && !archived && (t.agent === 'codex' || t.terminal_live || t.can_send || canQueue);
  return {
    canSend, canQueue, archived, running, waiting, queued,
    sendDisabled: state.sending || !canSend || !canSubmit(t),
    micDisabled: Boolean(state.sending || !canSend),
    attachDisabled: Boolean(state.sending || !canSend),
  };
}
function updateComposerState() {
  const t = selected();
  resizeInput();
  renderCommandMenu();
  if (!t) return;
  const s = threadSendState(t);
  $('#send').disabled = s.sendDisabled;
  if ($('#mic')) $('#mic').disabled = s.micDisabled;
  if ($('#attach')) $('#attach').disabled = s.attachDisabled;
}
function renderControls() {
  renderModelPicker();
  const t = selected();
  const isDraft = Boolean(t?.draft);
  $('#back').hidden = !t; $('#open-drawer').hidden = Boolean(t); $('#topbar-inbox').hidden = !t;
  if ($('#topbar-new')) $('#topbar-new').hidden = Boolean(t);
  $('#thread-actions').hidden = !t;
  if (!t) $('#thread-actions').removeAttribute('open');
  $('#thread-title').textContent = t?.title || (state.archived ? 'Archived conversations' : location.hash === '#inbox' ? 'Needs you' : 'Projects');
  $('#thread-title').title = t?.title || '';
  let contextLabel = t ? `${t.project_name || 'Project'}${!isDraft && t.branch ? ` · ${t.branch}` : ''}${t.terminal_live ? ' · Live terminal' : ''}` : '';
  if (t?.claim_conflicts?.length) {
    contextLabel += ` · ⚠️ Conflict on ${t.claim_conflicts.map(c => c.file_path).slice(0, 2).join(', ')}`;
  } else if (t?.file_claims?.length) {
    contextLabel += ` · ${t.file_claims.length} file${t.file_claims.length === 1 ? '' : 's'} claimed`;
  }
  $('#thread-context').textContent = contextLabel;
  renderDraftSettings(); renderCheckpoint(t); renderSpawnInfo(t); renderSubagents(); window.HubFileViewer?.syncContext?.(); renderPendingPrompt(); renderAttachments();
  $$('.thread-tab').forEach(button => {button.hidden = isDraft && button.dataset.tab !== 'conversation';});
  if (!t) {$('#command-menu').hidden = true; renderDevControls(); renderTerminal(); renderGit(); renderUsageDonut(null); return;}
  const sendState = threadSendState(t);
  if (isDraft) {
    const pendingCreate = Boolean(t.createRequestId), canRetryCreate = validPendingCreateRequest(t);
    $('#message-input').disabled = state.sending || pendingCreate;
    $('#send').hidden = false;
    $('#send').disabled = sendState.sendDisabled;
    $('#send').title = pendingCreate ? (canRetryCreate ? 'Retry conversation creation' : 'Saved request details are incomplete') : 'Start conversation';
    $('#send').setAttribute('aria-label', pendingCreate ? (canRetryCreate ? 'Retry conversation creation' : 'Saved request details are incomplete') : 'Start conversation');
    $('#stop').hidden = true;
    if ($('#mic')) $('#mic').disabled = sendState.micDisabled;
    if ($('#attach')) $('#attach').disabled = sendState.attachDisabled;
    const modelLabel = state.models[t.agent]?.find(model => model.id === t.model)?.label || t.model || 'Choose model';
    const composerModel = modelLabel + (t.reasoning_effort ? ' · ' + (effortLabels[t.reasoning_effort] || t.reasoning_effort) : '');
    if ($('#composer-agent').dataset.signature !== composerModel) {
      $('#composer-agent').dataset.signature = composerModel;
      $('#composer-agent').textContent = composerModel;
    }
    $('#composer-agent').title = composerModel;
    $('#composer-agent').setAttribute('aria-label','Model settings: '+composerModel);
    $('#message-input').placeholder = 'Message your agent…';
    const notice = $('#conversation-notice');
    if (notice.dataset.signature !== '') {
      notice.dataset.signature = '';
      notice.textContent = '';
    }
    notice.hidden = true;
    $('[data-action="archive"]').hidden = true; $('[data-action="restore"]').hidden = true; $('[data-action="move"]').hidden = true;
    $('[data-action="rename"]').hidden = true; $('[data-action="details"]').hidden = true;
    $$('[data-scx-action]').forEach(button => {button.hidden = true;});
    $('#turn-status').textContent = state.sending ? 'Starting conversation…' : pendingCreate ? (canRetryCreate ? 'Creation not confirmed. Retry the same request or discard this draft.' : 'This older pending draft has no saved request body. Discard it and start again.') : '';
    renderDevControls(); renderTerminal(); renderGit(); renderUsageDonut(t.agent, t.model);
    return;
  }
  const {archived, running, waiting, queued, canQueue, canSend} = sendState;
  $('#message-input').disabled = archived || waiting;
  $('#send').hidden = !canSend;
  $('#stop').hidden = !running || t.terminal_live;
  $('#stop').disabled = state.sending;
  $('#send').disabled = sendState.sendDisabled;
  $('#send').title = canQueue ? 'Queue message for next turn' : 'Send message';
  if ($('#mic')) $('#mic').disabled = sendState.micDisabled;
  if ($('#attach')) $('#attach').disabled = sendState.attachDisabled;
  const modelId = t.model || t.last_turn_settings?.model;
  const modelLabel = state.models[t.agent]?.find(model => model.id === modelId)?.label || modelId || 'Choose model';
  const composerModel = modelLabel + (t.reasoning_effort ? ' · ' + (effortLabels[t.reasoning_effort] || t.reasoning_effort) : '');
  const agentHtml = `<span class="model-picker-current">${esc(composerModel)}</span>${t.pending_settings ? `<span class="model-picker-pending">${t.settings_error ? 'Retry' : 'Next turn'}</span>` : ''}`;
  if ($('#composer-agent').dataset.signature !== agentHtml) {
    $('#composer-agent').dataset.signature = agentHtml;
    $('#composer-agent').innerHTML = agentHtml;
  }
  $('#composer-agent').title = composerModel;
  $('#composer-agent').setAttribute('aria-label','Model settings: '+composerModel);
  $('[data-action="rename"]').hidden = false; $('[data-action="details"]').hidden = false;
  $('[data-action="archive"]').hidden = archived; $('[data-action="restore"]').hidden = !archived; $('[data-action="move"]').hidden = !(t.agent === 'codex' && t.source === 'terminal');
  if ($('[data-action="review"]')) $('[data-action="review"]').hidden = archived || !t.review_required;
  if ($('[data-action="dismiss-prompt"]')) $('[data-action="dismiss-prompt"]').hidden = archived || !effectivePendingPrompt(t);
  const terminal = t.source === 'terminal';
  $$('[data-scx-action]').forEach(button => {const operation = button.dataset.action, action = operation.replace('terminal-','').replace('scx-',''); button.hidden = !terminal || action === 'start' && (archived || t.terminal_live || running) || action === 'pause' && !t.terminal_live || action === 'restart' && (archived || running); button.disabled = state.sending; button.textContent = `${action[0].toUpperCase()}${action.slice(1)} ${terminalLabel(t)} session`;});
  const notice = $('#conversation-notice'), noticeParts = [];
  $('#message-input').placeholder = waiting ? 'Waiting for SCX_READY…' : canQueue ? 'Steer the next turn…' : 'Message your agent…';
  if (archived) noticeParts.push('Archived conversation.');
  if (archived && t.scx_delete_after) noticeParts.push(`${terminalLabel(t)} metadata is eligible for deletion after ${new Date(t.scx_delete_after).toLocaleDateString()}. Restore before then to keep it.`);
  else if (waiting) noticeParts.push('Waiting for the SCX session to report SCX_READY.');
  else if (t.error || t.attention_reason?.type === 'error') noticeParts.push(t.error || t.attention_reason.text);
  else if (t.queue_error) noticeParts.push(t.queue_error);
  else if (!t.native_session_id && !running && !t.terminal_live) noticeParts.push('No saved agent session is available to resume. Start a new conversation to continue.');
  if (!archived && !running && terminalCandidate(t) && !t.terminal_live) noticeParts.push('The saved terminal is offline.');
  const noticeHtml = noticeParts.map(esc).join(' ') + (t.error_signature && !archived ? ' <button type="button" data-resolve-error="' + esc(t.id) + '">Mark resolved</button>' : '') + (archived ? ' <button type="button" data-action="restore">Restore to reply</button>' : !archived && !running && terminalCandidate(t) && !t.terminal_live ? ' <button type="button" data-terminal-resume>Resume terminal</button>' : '');
  if (notice.dataset.signature !== noticeHtml) {
    notice.dataset.signature = noticeHtml;
    notice.innerHTML = noticeHtml;
  }
  notice.hidden = !noticeHtml;
  $('#turn-status').textContent = state.sending ? 'Sending…' : waiting ? 'Waiting for SCX_READY…' : ['queued','waiting'].includes(t.status) ? `Waiting for the agent…${queued ? ` · ${queued} queued for next turn` : ''}` : t.status === 'running' ? `${agents[t.agent] || 'Agent'} is working…${queued ? ` · ${queued} queued for next turn` : ''}` : queued ? `${queued} queued for next turn` : t.terminal_live && activity(t) === 'working' ? 'Working in the terminal…' : '';
  renderDevControls(); renderTerminal(); if (state.tab === 'git') renderGit(); renderUsageDonut(t.agent, t.model);
}

async function loadModels() {
  if (state.modelsLoading || (state.models.codex && state.models.agy && state.models.cmd && state.models.claude)) return;
  state.modelsLoading = true; state.modelsError = null; renderCommandMenu(); renderModelPicker();
  try {state.models = await api('/api/models');}
  catch (error) {state.modelsError = error.message; state.models = {codex:[],agy:[],cmd:[],claude:[]}; notify(error.message);}
  finally {state.modelsLoading = false; renderCommandMenu(); renderDraftSettings(); renderModelPicker();}
}
function modelMenu(agent, query) {
  const models = Array.isArray(state.models[agent]) ? state.models[agent] : null;
  if (!models) return '<p class="command-empty">Loading ' + esc(agents[agent] || agent) + ' models…</p>';
  const matches = models.filter(model => (model.id + ' ' + model.label).toLowerCase().includes(query));
  if (!matches.length) return '<p class="command-empty">No matching ' + esc(agents[agent] || agent) + ' models.</p>';
  return '<p class="command-heading">' + esc(agents[agent] || agent) + ' models</p>' + matches.map(model => '<button type="button" class="command-option model-option" data-model="' + esc(model.id) + '"><code>' + esc(model.id) + '</code><span>' + esc(model.label) + '</span><small>' + (model.id === selected()?.model ? 'Current' : 'Select') + '</small></button>').join('');
}
function reasoningMenu(query) {
  const matches = reasoningOptions.filter(effort => effort.includes(query));
  if (!matches.length) return '<p class="command-empty">No matching reasoning levels.</p>';
  const current = selected()?.reasoning_effort || 'default';
  return '<p class="command-heading">Reasoning effort</p>' + matches.map(effort => '<button type="button" class="command-option reasoning-option" data-reasoning="' + esc(effort) + '"><code>' + esc(effort) + '</code><span>' + (effort === 'default' ? 'Use Codex default' : 'Set next-turn effort') + '</span><small>' + (effort === current ? 'Current' : 'Select') + '</small></button>').join('');
}
function renderCommandMenu() {
  const input = $('#message-input'), value = input.value.trim(), agent = selected()?.agent;
  const open = ['codex','agy','claude'].includes(agent) && value.startsWith('/') && !value.includes('\n');
  if (!open) {$('#command-menu').hidden = true; return;}
  const query = value.split(/\s+/, 1)[0].toLowerCase();
  if (query === '/model') {
    if (!state.models[agent] && !state.modelsLoading) void loadModels();
    const modelQuery = value.split(/\s+/).slice(1).join(' ').toLowerCase();
    $('#command-menu').innerHTML = state.modelsLoading ? '<p class="command-empty">Loading ' + esc(agents[agent] || agent) + ' models…</p>' : modelMenu(agent, modelQuery);
    $('#command-menu').hidden = false;
    return;
  }
  if (query === '/reasoning') {
    const effortQuery = value.split(/\s+/).slice(1).join(' ').toLowerCase();
    $('#command-menu').innerHTML = reasoningMenu(effortQuery);
    $('#command-menu').hidden = false;
    return;
  }
  const commands = agent === 'codex' ? codexCommands : [['/model','Set model for the current agent','Hub']];
  const matches = commands.filter(([name]) => name.startsWith(query));
  $('#command-menu').innerHTML = matches.length ? matches.map(([name, description, target]) => '<button type="button" class="command-option" data-command="' + esc(name) + '"><code>' + esc(name) + '</code><span>' + esc(description) + '</span><small>' + esc(target) + '</small></button>').join('') : '<p class="command-empty">Unknown command. Live terminal accepts other Codex slash commands.</p>';
  $('#command-menu').hidden = false;
}

function clearMessage() {
  if (state.selected && !state.draft) save(`draft:${state.selected}`, null);
  $('#message-input').value = '';
  resizeInput(); renderCommandMenu(); renderControls();
}

async function sendTerminalCommand(command) {
  const t = selected(); if (!t || state.sending) return;
  if (!t.terminal_live && !busy(t) && !Number(t.queued_count || 0)) {notify('This command needs an active Hub turn, a pending next turn, or a live Codex terminal.'); return;}
  state.sending = true; renderControls();
  const key = `${t.id}:command`;
  try {
    merge(await api(`/api/conversations/${encodeURIComponent(t.id)}/command`, requestBody(key, {command})));
    save(`request:${key}`, null); clearRetry(); clearMessage(); notify(t.terminal_live ? 'Codex command sent to terminal' : 'Codex command queued for next turn');
  } catch (error) {notify(error.message); showRetry('Command not confirmed. Retry with the same request.', () => sendTerminalCommand(command)); void loadList();}
  finally {state.sending = false; renderControls();}
}

async function setModel(model, clearInput = true) {
  const t = selected(); if (!t || state.sending) return;
  if (t.draft) {t.model = model; if (clearInput) clearMessage(); renderControls(); notify(`Model set to ${model}`); return;}
  if (t.terminal_live) {notify('Pause the terminal before changing Hub settings, or change them directly in the terminal.'); return;}
  state.sending = true; renderControls();
  try {merge(await api(`/api/conversations/${encodeURIComponent(t.id)}/model`, {model})); if (clearInput) clearMessage(); notify(`Model saved for next turn: ${model}`);}
  catch (error) {notify(error.message);}
  finally {state.sending = false; renderControls();}
}
async function setReasoning(effort, clearInput = true) {
  const t = selected(); if (!t || state.sending) return;
  if (t.draft) {t.reasoning_effort = effort === 'default' ? null : effort; if (clearInput) clearMessage(); renderControls(); notify(`Reasoning set to ${effort}`); return;}
  if (t.terminal_live) {notify('Pause the terminal before changing Hub settings, or change them directly in the terminal.'); return;}
  state.sending = true; renderControls();
  try {merge(await api(`/api/conversations/${encodeURIComponent(t.id)}/reasoning`, {effort})); if (clearInput) clearMessage(); notify(`Reasoning saved for next turn: ${effort}`);}
  catch (error) {notify(error.message);}
  finally {state.sending = false; renderControls();}
}
async function setFast(mode = 'toggle', clearInput = true) {
  const t = selected(); if (!t || state.sending) return;
  if (t.draft) {
    const next = mode === 'toggle' ? (['fast','priority'].includes(t.service_tier) ? 'off' : 'on') : mode;
    t.service_tier = next === 'on' ? 'fast' : next === 'off' ? 'default' : null;
    if (clearInput) clearMessage(); renderControls(); notify(t.service_tier ? `Draft speed: ${['fast','priority'].includes(t.service_tier) ? 'Fast' : 'Standard'}` : 'Draft speed: agent default (not verified)'); return;
  }
  if (t.terminal_live) {notify('Pause the terminal before changing Hub settings, or change them directly in the terminal.'); return;}
  const next = mode === 'toggle' ? (['fast','priority'].includes(t.service_tier) ? 'off' : 'on') : mode;
  state.sending = true; renderControls();
  try {
    const updated = await api(`/api/conversations/${encodeURIComponent(t.id)}/fast`, {mode:next});
    merge(updated); if (clearInput) clearMessage(); notify(`Saved for next turn: ${['fast','priority'].includes(updated.service_tier) ? 'Fast' : updated.service_tier === 'default' ? 'Standard' : 'agent default speed (not verified)'}`);
  } catch (error) {notify(error.message);}
  finally {state.sending = false; renderControls();}
}

async function renameConversation(nextTitle) {
  const t = selected(); if (!t || state.sending) return;
  if (t.draft) {
    nextTitle = nextTitle.trim();
    if (!nextTitle || nextTitle.length > 120) {notify('Thread name must contain 1–120 characters'); return;}
    t.title = nextTitle; clearMessage(); persistNewDraft(t); renderControls(); notify('Conversation renamed'); return;
  }
  state.sending = true; renderControls();
  try {merge(await api('/api/conversations/' + encodeURIComponent(t.id) + '/rename', {title:nextTitle})); clearMessage(); notify('Conversation renamed');}
  catch (error) {notify(error.message);}
  finally {state.sending = false; renderControls();}
}

async function runCommand(raw) {
  const match = raw.trim().match(/^\/([A-Za-z][A-Za-z0-9_-]*)(?:\s+([\s\S]*))?$/);
  if (!match) {notify('Codex command must start with / and a command name'); return;}
  const name = `/${match[1].toLowerCase()}`, argument = match[2]?.trim() || '';
  const spec = codexCommands.find(([command]) => command === name);
  if (name === '/help') {$('#message-input').value = '/'; renderCommandMenu(); return;}
  if (name === '/status') {clearMessage(); void action('details'); return;}
  if (name === '/model') {
    if (!argument) {$('#message-input').value = '/model'; renderCommandMenu(); void loadModels(); return;}
    if (/\s/.test(argument)) {notify('Usage: /model MODEL'); return;}
    await setModel(argument); return;
  }
  if (name === '/reasoning') {
    if (!argument) {$('#message-input').value = '/reasoning'; renderCommandMenu(); return;}
    if (!reasoningOptions.includes(argument.toLowerCase())) {notify('Usage: /reasoning default|none|minimal|low|medium|high|xhigh|max'); return;}
    await setReasoning(argument.toLowerCase()); return;
  }
  if (name === '/fast') {
    const mode = argument.toLowerCase() || 'toggle';
    if (!['toggle','on','off','default','reset'].includes(mode)) {notify('Usage: /fast [on|off|default]'); return;}
    await setFast(mode); return;
  }
  if (name === '/resume') {
    const t = selected();
    if (!t) {notify('Select a conversation first.'); return;}
    if (t.terminal_live) {await sendTerminalCommand(raw.trim()); return;}
    await sendMessage(false, 'Resume this task from its saved session. Inspect current state and continue safely.', raw.trim());
    return;
  }
  if (name === '/rename') {
    if (argument) {await renameConversation(argument); return;}
    clearMessage(); await action('rename'); return;
  }
  if (name === '/archive' || name === '/stop') {clearMessage(); await action(name.slice(1)); return;}
  if (spec?.[2] === 'Hub') {notify(`${name} is available from this conversation view`); return;}
  await sendTerminalCommand(raw.trim());
}

// ANSI escape codes to styled HTML
function renderAnsi(text) {
  if (!text || (!text.includes('\u001b') && !text.includes('\x1b'))) return esc(text);
  const ansiRegex = /(?:\u001b|\x1b)\[([0-9;]*)m/g;
  let html = '', offset = 0;
  const activeClasses = new Set();
  const ansiMap = {
    '1': 'ansi-bold', '2': 'ansi-dim', '3': 'ansi-italic', '4': 'ansi-underline',
    '30': 'ansi-black', '31': 'ansi-red', '32': 'ansi-green', '33': 'ansi-yellow',
    '34': 'ansi-blue', '35': 'ansi-magenta', '36': 'ansi-cyan', '37': 'ansi-white',
    '90': 'ansi-bright-black', '91': 'ansi-bright-red', '92': 'ansi-bright-green',
    '93': 'ansi-bright-yellow', '94': 'ansi-bright-blue', '95': 'ansi-bright-magenta',
    '96': 'ansi-bright-cyan', '97': 'ansi-bright-white'
  };
  for (const match of text.matchAll(ansiRegex)) {
    const chunk = text.slice(offset, match.index);
    if (chunk) {
      html += activeClasses.size > 0 ? `<span class="${[...activeClasses].join(' ')}">${esc(chunk)}</span>` : esc(chunk);
    }
    const codes = match[1].split(';').filter(Boolean);
    if (!codes.length || codes.includes('0')) activeClasses.clear();
    else for (const c of codes) if (ansiMap[c]) activeClasses.add(ansiMap[c]);
    offset = match.index + match[0].length;
  }
  const tail = text.slice(offset);
  if (tail) {
    html += activeClasses.size > 0 ? `<span class="${[...activeClasses].join(' ')}">${esc(tail)}</span>` : esc(tail);
  }
  return html;
}

// Micro syntax highlighter: tokenize source code into styled spans safely
const SYNTAX_RULES = {
  js: [
    { type: 'comment', regex: /\/\/[^\n]*|\/\*[\s\S]*?\*\// },
    { type: 'str', regex: /`[^`]*`|"(?:\\.|[^"\n])*"|'(?:\\.|[^'\n])*'/ },
    { type: 'kw', regex: /\b(?:async|await|break|case|catch|class|const|continue|debugger|default|delete|do|else|export|extends|finally|for|function|if|import|in|instanceof|let|new|return|super|switch|this|throw|try|typeof|var|void|while|with|yield)\b/ },
    { type: 'num', regex: /\b(?:true|false|null|undefined|NaN|Infinity|\d+(?:\.\d+)?|0x[0-9a-fA-F]+)\b/ },
    { type: 'fn', regex: /\b[a-zA-Z_$][\w$]*(?=\s*\()/ },
  ],
  py: [
    { type: 'comment', regex: /#[^\n]*/ },
    { type: 'str', regex: /"""[\s\S]*?"""|'''[\s\S]*?'''|"(?:\\.|[^"\n])*"|'(?:\\.|[^'\n])*'/ },
    { type: 'kw', regex: /\b(?:and|as|assert|async|await|break|class|continue|def|del|elif|else|except|finally|for|from|global|if|import|in|is|lambda|nonlocal|not|or|pass|raise|return|try|while|with|yield)\b/ },
    { type: 'num', regex: /\b(?:True|False|None|self|cls|\d+(?:\.\d+)?|0x[0-9a-fA-F]+)\b/ },
    { type: 'fn', regex: /(?<=\bdef\s+)[a-zA-Z_]\w*|\b[a-zA-Z_]\w*(?=\s*\()/ },
    { type: 'op', regex: /@[a-zA-Z_]\w*/ },
  ],
  sh: [
    { type: 'comment', regex: /#[^\n]*/ },
    { type: 'str', regex: /"(?:\\.|[^"\n])*"|'(?:\\.|[^'\n])*'/ },
    { type: 'var', regex: /\$(?:[a-zA-Z_]\w*|\{[^}]+\})/ },
    { type: 'flag', regex: /(?<=^|\s)(?:--[a-zA-Z0-9_-]+|-[a-zA-Z0-9]+)/ },
    { type: 'prompt', regex: /(?<=^|\n)[#$]\s/ },
    { type: 'kw', regex: /\b(?:if|then|else|elif|fi|case|esac|for|while|until|do|done|in|function|select|time|sudo|export|source|alias)\b/ },
  ],
  json: [
    { type: 'fn', regex: /"(?:\\.|[^"\n])*"(?=\s*:)/ },
    { type: 'str', regex: /"(?:\\.|[^"\n])*"/ },
    { type: 'num', regex: /\b(?:true|false|null|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)\b/ },
  ],
  sql: [
    { type: 'comment', regex: /--[^\n]*|\/\*[\s\S]*?\*\// },
    { type: 'str', regex: /'(?:''|[^'\n])*'/ },
    { type: 'kw', regex: /\b(?:SELECT|FROM|WHERE|INSERT|INTO|UPDATE|DELETE|JOIN|LEFT|RIGHT|INNER|OUTER|FULL|CROSS|GROUP|BY|ORDER|HAVING|LIMIT|OFFSET|CREATE|TABLE|DROP|ALTER|ADD|INDEX|PRIMARY|KEY|NOT|NULL|AND|OR|AS|IN|ON|SET|VALUES|UNION|ALL|DISTINCT|CASE|WHEN|THEN|ELSE|END|EXISTS|BETWEEN|LIKE|IS)\b/i },
    { type: 'num', regex: /\b\d+(?:\.\d+)?\b/ },
  ],
  generic: [
    { type: 'comment', regex: /\/\/[^\n]*|#[^\n]*|\/\*[\s\S]*?\*\// },
    { type: 'str', regex: /"(?:\\.|[^"\n])*"|'(?:\\.|[^'\n])*'/ },
    { type: 'num', regex: /\b\d+(?:\.\d+)?\b/ },
  ]
};
const SYNTAX_COMPILED = Object.fromEntries(
  Object.entries(SYNTAX_RULES).map(([key, rules]) => [
    key,
    { rules, regex: new RegExp(rules.map(r => `(${r.regex.source})`).join('|'), 'g') },
  ])
);

function highlightCode(code, rawLang) {
  if (!code) return '';
  if (code.length > 50000) return renderAnsi(code);
  const lang = String(rawLang || '').toLowerCase().trim();
  if (['diff', 'patch'].includes(lang)) {
    return code.split('\n').map(line => {
      if (line.startsWith('+')) return `<span class="tok-diff-add">${esc(line)}</span>`;
      if (line.startsWith('-')) return `<span class="tok-diff-del">${esc(line)}</span>`;
      if (line.startsWith('@@')) return `<span class="tok-diff-hdr">${esc(line)}</span>`;
      return esc(line);
    }).join('\n');
  }
  let entry = SYNTAX_COMPILED.generic;
  if (['javascript', 'js', 'typescript', 'ts', 'jsx', 'tsx', 'mjs', 'cjs'].includes(lang)) entry = SYNTAX_COMPILED.js;
  else if (['python', 'py'].includes(lang)) entry = SYNTAX_COMPILED.py;
  else if (['bash', 'sh', 'shell', 'zsh', 'terminal', 'console'].includes(lang)) entry = SYNTAX_COMPILED.sh;
  else if (['json', 'jsonc'].includes(lang)) entry = SYNTAX_COMPILED.json;
  else if (['sql'].includes(lang)) entry = SYNTAX_COMPILED.sql;

  const { rules, regex } = entry;
  try {
    regex.lastIndex = 0;
    let result = '', lastIndex = 0;
    for (const match of code.matchAll(regex)) {
      const start = match.index;
      if (start > lastIndex) result += renderAnsi(code.slice(lastIndex, start));
      let matchedRule = null;
      for (let i = 0; i < rules.length; i++) {
        if (match[i + 1] !== undefined) { matchedRule = rules[i]; break; }
      }
      const tokenText = match[0];
      if (matchedRule?.type) result += `<span class="tok-${matchedRule.type}">${esc(tokenText)}</span>`;
      else result += renderAnsi(tokenText);
      lastIndex = start + tokenText.length;
    }
    if (lastIndex < code.length) result += renderAnsi(code.slice(lastIndex));
    return result;
  } catch {
    return renderAnsi(code);
  }
}

const FILE_REF_EXTENSIONS = new Set([
  'py', 'pyi', 'js', 'mjs', 'cjs', 'ts', 'mts', 'cts', 'jsx', 'tsx',
  'go', 'mod', 'sum', 'rs', 'toml', 'rb', 'php', 'java', 'kt', 'kts', 'swift',
  'c', 'cc', 'cpp', 'cxx', 'h', 'hpp', 'cs', 'css', 'scss', 'sass', 'less',
  'html', 'htm', 'vue', 'svelte', 'astro', 'json', 'jsonc', 'jsonl',
  'yaml', 'yml', 'ini', 'conf', 'cfg', 'env', 'xml', 'svg', 'md', 'mdx',
  'txt', 'log', 'sql', 'sh', 'bash', 'zsh', 'fish', 'ps1', 'bat', 'cmd',
  'graphql', 'gql', 'proto', 'prisma', 'tf', 'tfvars', 'csv', 'tsv',
  'output', 'lock', 'diff', 'patch', 'plist', 'desktop', 'service', 'timer',
  'socket', 'target', 'rules', 'mk', 'cmake', 'gradle', 'properties',
]);
const FILE_REF_FILENAMES = new Set([
  'Makefile', 'Dockerfile', 'Containerfile', 'Procfile', 'Jenkinsfile',
  'Vagrantfile', 'Gemfile', 'Rakefile', 'Brewfile', 'Justfile',
  'README', 'LICENSE', 'CHANGELOG', '.gitignore', '.gitattributes',
  '.gitmodules', '.dockerignore', '.eslintignore', '.prettierignore',
  '.env', '.env.local', '.env.example', '.env.production', '.env.development',
  '.editorconfig', '.nvmrc', '.python-version', '.node-version', '.tool-versions',
]);
const FILE_REF_DENYLIST = new Set([
  'console.log', 'console.error', 'console.warn', 'console.info', 'console.debug',
  'math.log', 'window.location', 'document.cookie', 'document.title',
  'process.env', 'module.exports', 'object.keys', 'array.from',
  'json.parse', 'json.stringify', 'node.js', 'next.js', 'vue.js', 'nuxt.js',
  'react.js', 'three.js', 'express.js', 'chart.js', 'd3.js', 'alpine.js',
  'solid.js', 'svelte.js', 'example.com', 'example.org',
]);

function splitFileLineSuffix(raw) {
  let path = String(raw || '').trim();
  let lineStart = null, lineEnd = null;
  const hashMatch = path.match(/^(.*?)#L(\d+)(?:C\d+)?(?:-L?(\d+)(?:C\d+)?)?$/i);
  if (hashMatch && hashMatch[1]) {
    path = hashMatch[1];
    lineStart = Number(hashMatch[2]);
    lineEnd = hashMatch[3] ? Number(hashMatch[3]) : lineStart;
  } else {
    const colonMatch = path.match(/^(.*?):(\d+)(?::\d+)?(?:-(\d+)(?::\d+)?)?$/);
    if (colonMatch && colonMatch[1]) {
      path = colonMatch[1];
      lineStart = Number(colonMatch[2]);
      lineEnd = colonMatch[3] ? Number(colonMatch[3]) : lineStart;
    }
  }
  if (lineStart && lineEnd && lineEnd < lineStart) {
    [lineStart, lineEnd] = [lineEnd, lineStart];
  }
  return { path, lineStart, lineEnd };
}

function parseFileRef(raw, options = {}) {
  if (typeof raw !== 'string') return null;
  const trimmed = raw.trim();
  if (!trimmed || trimmed.length < 2 || trimmed.length > 420) return null;
  if (/[\s<>"'`*?;,$&|!]/.test(trimmed)) return null;

  let working = trimmed;
  let explicitFileScheme = false;
  if (/^file:\/\//i.test(working)) {
    explicitFileScheme = true;
    try {
      const u = new URL(working);
      working = decodeURIComponent(u.pathname || '') + (u.hash || '');
    } catch {
      working = working.replace(/^file:\/\//i, '');
    }
  } else if (/^(?:https?|wss?|ftp|mailto|vscode|cursor|javascript|vbscript|data|blob|about|tel|sms):/i.test(working)) {
    return null;
  }

  const { path: basePath, lineStart, lineEnd } = splitFileLineSuffix(working);
  if (!basePath || basePath.startsWith('//') || basePath.includes('//')) return null;
  if (basePath.startsWith('/api/') || basePath === '/api') return null;
  if (FILE_REF_DENYLIST.has(basePath.toLowerCase())) return null;

  if (explicitFileScheme) {
    return { path: basePath, lineStart, lineEnd };
  }

  if (options.allowMarkdownPath) {
    if (basePath.startsWith('#')) return null;
    if (/^(?:\.\.?\/|\/|~\/)/.test(basePath)) return { path: basePath, lineStart, lineEnd };
  }

  const filename = basePath.split('/').pop() || '';
  if (!filename || filename === '.' || filename === '..') return null;
  if (FILE_REF_FILENAMES.has(filename)) {
    return { path: basePath, lineStart, lineEnd };
  }
  const dotIdx = filename.lastIndexOf('.');
  const ext = dotIdx > 0 ? filename.slice(dotIdx + 1).toLowerCase() : '';
  if (ext && FILE_REF_EXTENSIONS.has(ext)) {
    if (!basePath.includes('/') && filename.startsWith('.')) return null;
    // Avoid misreading domain/path like example.com/foo.js in bare prose.
    if (options.bare && /^[a-z0-9-]+\.(?:com|org|net|io|dev|ai|nl|de|uk|edu|gov)\//i.test(basePath)) return null;
    return { path: basePath, lineStart, lineEnd };
  }

  if (/^(?:~\/|\/(?:home|tmp|etc|var|opt|usr|srv|root)\/)/.test(basePath) && basePath.length > 6) {
    return { path: basePath, lineStart, lineEnd };
  }
  return null;
}

function renderFileRefCode(raw, displayLabel = raw) {
  const ref = parseFileRef(raw);
  if (!ref) return `<code>${esc(displayLabel)}</code>`;
  const lineAttrs = `${ref.lineStart ? ` data-line-start="${ref.lineStart}"` : ''}${ref.lineEnd ? ` data-line-end="${ref.lineEnd}"` : ''}`;
  return `<a href="#file=${encodeURIComponent(ref.path)}" class="file-ref-link" data-file-path="${esc(ref.path)}"${lineAttrs} title="Open ${esc(ref.path)} in file sidebar"><code>${esc(displayLabel)}</code></a>`;
}

// Escape all text first. Only these Markdown constructs can introduce markup.
function inline(text, depth = 0) {
  const pattern = /(`[^`\n]+`|!\[[^\]\n]*\]\([^\s)]+\)|\[[^\]\n]+\]\([^\s)]+\)|~~[^~\n]+~~|\*\*[^*\n]+\*\*|\*[^*\n]+\*|https?:\/\/[^\s<>[\]()]+[^\s<>[\]().,;:?!'"`]|(?:~|\/(?:home|tmp|etc|var|opt|usr|srv|root))\/[A-Za-z0-9_.\-@()+\/~]+(?:#L\d+(?:C\d+)?(?:-L?\d+(?:C\d+)?)?|:\d+(?::\d+)?(?:-\d+(?::\d+)?)?)?|(?:\.\.?\/)?[A-Za-z0-9_.\-()@]+\/[A-Za-z0-9_.\-\/()@]+\.[A-Za-z0-9]{1,10}(?:#L\d+(?:C\d+)?(?:-L?\d+(?:C\d+)?)?|:\d+(?::\d+)?(?:-\d+(?::\d+)?)?)?)/g;
  let html = '', offset = 0;
  for (const match of text.matchAll(pattern)) {
    html += esc(text.slice(offset, match.index));
    const value = match[0];
    if (value.startsWith('`')) {
      const codeText = value.slice(1, -1);
      html += renderFileRefCode(codeText, codeText);
    } else if (value.startsWith('![')) {
      const parts = value.match(/^!\[([^\]]*)\]\(([^)]+)\)$/);
      if (parts) {
        const src = parts[2].trim(), alt = parts[1] || 'Image';
        let safeUrl = null;
        if (src.startsWith('/api/uploads/')) safeUrl = src;
        else {
          try {
            const u = new URL(src);
            if (['http:', 'https:'].includes(u.protocol)) safeUrl = u.href;
          } catch {}
        }
        if (safeUrl) {
          html += `<a href="${esc(safeUrl)}" target="_blank" rel="noopener noreferrer" class="message-image-wrap"><img src="${esc(safeUrl)}" alt="${esc(alt)}" class="message-image" loading="lazy"></a>`;
        } else {
          html += esc(value);
        }
      } else {
        html += esc(value);
      }
    } else if (value.startsWith('~~')) {
      html += `<del>${depth < 2 ? inline(value.slice(2, -2), depth + 1) : esc(value.slice(2, -2))}</del>`;
    } else if (value.startsWith('**')) {
      html += `<strong>${depth < 2 ? inline(value.slice(2, -2), depth + 1) : esc(value.slice(2, -2))}</strong>`;
    } else if (value.startsWith('*')) {
      html += `<em>${depth < 2 ? inline(value.slice(1, -1), depth + 1) : esc(value.slice(1, -1))}</em>`;
    } else if (value.startsWith('[')) {
      const parts = value.match(/^\[([^\]]+)\]\(([^)]+)\)$/);
      if (parts) {
        const label = parts[1], rawUrl = parts[2].trim();
        const isKnownScheme = /^(?:https?|mailto|file|vscode|cursor|javascript|vbscript|data|blob|about|tel|sms|ftp|ws|wss):/i.test(rawUrl);
        if (isKnownScheme) {
          try {
            const url = new URL(rawUrl);
            if (['http:', 'https:', 'mailto:'].includes(url.protocol)) {
              html += `<a href="${esc(url.href)}" target="_blank" rel="noopener noreferrer">${esc(label)}</a>`;
            } else if (url.protocol === 'file:') {
              const parsedFile = parseFileRef(url.href);
              const filePath = parsedFile?.path || decodeURIComponent(url.pathname || '');
              const lineAttrs = `${parsedFile?.lineStart ? ` data-line-start="${parsedFile.lineStart}"` : ''}${parsedFile?.lineEnd ? ` data-line-end="${parsedFile.lineEnd}"` : ''}`;
              html += `<a href="${esc(url.href)}" class="deep-link file-link" data-file-url="${esc(url.href)}" data-file-path="${esc(filePath)}"${lineAttrs} title="Open in file sidebar: ${esc(filePath)}${esc(url.hash)}">${esc(label)}<span class="deep-link-tag">file</span></a>`;
            } else if (['vscode:', 'cursor:'].includes(url.protocol)) {
              html += `<a href="${esc(url.href)}" class="deep-link editor-link" title="Open in editor">${esc(label)}<span class="deep-link-tag">open</span></a>`;
            } else {
              html += esc(value);
            }
          } catch {
            html += esc(value);
          }
        } else if (rawUrl.startsWith('/api/uploads/')) {
          html += `<a href="${esc(rawUrl)}" target="_blank" rel="noopener noreferrer">${esc(label)}</a>`;
        } else if (rawUrl.startsWith('#')) {
          html += `<a href="${esc(rawUrl)}">${esc(label)}</a>`;
        } else {
          const parsedFile = parseFileRef(rawUrl, { allowMarkdownPath: true });
          if (parsedFile) {
            const lineAttrs = `${parsedFile.lineStart ? ` data-line-start="${parsedFile.lineStart}"` : ''}${parsedFile.lineEnd ? ` data-line-end="${parsedFile.lineEnd}"` : ''}`;
            html += `<a href="#file=${encodeURIComponent(parsedFile.path)}" class="deep-link file-link" data-file-path="${esc(parsedFile.path)}"${lineAttrs} title="Open in file sidebar: ${esc(parsedFile.path)}">${esc(label)}<span class="deep-link-tag">file</span></a>`;
          } else {
            html += esc(value);
          }
        }
      } else {
        html += esc(value);
      }
    } else if (value.startsWith('http://') || value.startsWith('https://')) {
      html += `<a href="${esc(value)}" target="_blank" rel="noopener noreferrer">${esc(value)}</a>`;
    } else {
      const prevChar = match.index > 0 ? text[match.index - 1] : '';
      const before = text.slice(Math.max(0, match.index - 3), match.index);
      const validBoundary = (match.index === 0 || /[\s(\["':,]/.test(prevChar)) && before !== '://';
      const parsedBare = validBoundary ? parseFileRef(value, { bare: true }) : null;
      if (parsedBare) {
        const lineAttrs = `${parsedBare.lineStart ? ` data-line-start="${parsedBare.lineStart}"` : ''}${parsedBare.lineEnd ? ` data-line-end="${parsedBare.lineEnd}"` : ''}`;
        html += `<a href="#file=${encodeURIComponent(parsedBare.path)}" class="file-ref-link" data-file-path="${esc(parsedBare.path)}"${lineAttrs} title="Open ${esc(parsedBare.path)} in file sidebar"><code>${esc(value)}</code></a>`;
      } else {
        html += esc(value);
      }
    }
    offset = match.index + value.length;
  }
  return html + esc(text.slice(offset));
}

const CALLOUT_ICONS = {
  NOTE: '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="8" cy="8" r="7"/><path d="M8 7.5v4.5M8 4.5v.5"/></svg>',
  TIP: '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 13.5h4M8 1.5v2M8 10a4 4 0 1 0-3-6.6A4 4 0 0 0 7 10v2h2v-2"/></svg>',
  IMPORTANT: '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="8" cy="8" r="7"/><path d="M8 4.5v4.5M8 11.5h.01"/></svg>',
  WARNING: '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M8 2l6.5 11.5H1.5L8 2zM8 6v4M8 12.5h.01"/></svg>',
  CAUTION: '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4.5 1.5h7l3 3v7l-3 3h-7l-3-3v-7l3-3zM8 5v4M8 11.5h.01"/></svg>',
};

function renderCallout(type, lines) {
  const icon = CALLOUT_ICONS[type] || CALLOUT_ICONS.NOTE;
  const title = type.charAt(0) + type.slice(1).toLowerCase();
  const body = lines.map(inline).join('<br>');
  return `<div class="callout callout-${type.toLowerCase()}" role="note"><div class="callout-head"><span class="callout-icon">${icon}</span><strong>${title}</strong></div>${body ? `<div class="callout-body">${body}</div>` : ''}</div>`;
}

function markdown(text) {
  const lines = String(text).replace(/\r\n/g, '\n').split('\n');
  let html = '', paragraph = [], list = null;
  const flush = () => {
    if (paragraph.length) {
      html += `<p>${inline(paragraph.join('\n'))}</p>`;
      paragraph = [];
    }
    if (list) {
      html += `</${list}>`;
      list = null;
    }
  };
  const cells = value => value.trim().replace(/^\|/, '').replace(/\|$/, '').split(/(?<!\\)\|/).map(c => c.trim());

  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];

    // 1. Table
    if (line.includes('|') && lines[i + 1]?.includes('|') && cells(lines[i + 1]).every(c => /^:?-{3,}:?$/.test(c))) {
      flush();
      const headers = cells(line);
      i++;
      html += `<div class="table-scroll"><table><thead><tr>${headers.map(c => `<th>${inline(c)}</th>`).join('')}</tr></thead><tbody>`;
      while (lines[i + 1]?.includes('|')) {
        const row = cells(lines[++i]);
        html += `<tr>${headers.map((_, n) => `<td>${inline(row[n] || '')}</td>`).join('')}</tr>`;
      }
      html += '</tbody></table></div>';
    }
    // 2. Code Block
    else if (line.startsWith('```')) {
      flush();
      const lang = line.slice(3).trim();
      const code = [];
      while (++i < lines.length && !lines[i].startsWith('```')) code.push(lines[i]);
      const displayLang = lang || 'code';
      const highlighted = highlightCode(code.join('\n'), lang);
      html += `<div class="code-block" data-lang="${esc(lang)}"><div class="code-head"><div class="code-head-meta"><span class="code-dot dot-red" aria-hidden="true"></span><span class="code-dot dot-yellow" aria-hidden="true"></span><span class="code-dot dot-green" aria-hidden="true"></span><span class="code-lang">${esc(displayLang)}</span></div><button class="copy-code" type="button" aria-label="Copy code">${copyIcon}<span class="copy-code-text">Copy code</span></button></div><pre><code class="${lang ? `language-${esc(lang)}` : ''}">${highlighted}</code></pre></div>`;
    }
    // 3. Horizontal Rule: ---, ***, ___, - - -, etc.
    else if (/^\s*(?:-{3,}|\*{3,}|_{3,}|(?:-\s*){3,}|(?:\*\s*){3,}|(?:_\s*){3,})\s*$/.test(line)) {
      flush();
      html += '<hr class="message-hr">';
    }
    // 4. Headings
    else if (/^#{1,6}\s+/.test(line)) {
      flush();
      const n = Math.min(line.match(/^#+/)[0].length + 1, 4);
      html += `<h${n}>${inline(line.replace(/^#+\s+/, ''))}</h${n}>`;
    }
    // 5. Task List: - [ ] or - [x]
    else if (/^\s*(?:[-*]|\d+\.)\s+\[([ xX])\]\s+(.*)$/.test(line)) {
      const match = line.match(/^\s*(?:[-*]|\d+\.)\s+\[([ xX])\]\s+(.*)$/);
      const checked = match[1].toLowerCase() === 'x';
      const content = match[2];
      if (paragraph.length || (list && list !== 'ul')) flush();
      if (!list) {
        list = 'ul';
        html += '<ul class="task-list">';
      }
      const checkIconSvg = '<svg class="task-check-icon" viewBox="0 0 16 16" aria-hidden="true"><path d="M3.5 8.5l3 3 6-6" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/></svg>';
      html += `<li class="task-list-item ${checked ? 'task-done' : ''}"><span class="task-checkbox ${checked ? 'checked' : ''}" role="checkbox" aria-checked="${checked ? 'true' : 'false'}">${checked ? checkIconSvg : ''}</span><span class="task-label">${inline(content)}</span></li>`;
    }
    // 6. Regular Lists
    else if (/^\s*(?:[-*]|\d+\.)\s+/.test(line)) {
      const type = /^\s*\d+\.\s+/.test(line) ? 'ol' : 'ul';
      if (paragraph.length || (list && list !== type)) flush();
      if (!list) {
        list = type;
        html += `<${type}>`;
      }
      html += `<li>${inline(line.replace(/^\s*(?:[-*]|\d+\.)\s+/, ''))}</li>`;
    }
    // 7. Blockquotes and Callouts
    else if (line.startsWith('> ') || line === '>') {
      flush();
      const quoteLines = [];
      while (i < lines.length && (lines[i].startsWith('> ') || lines[i] === '>')) {
        quoteLines.push(lines[i].startsWith('> ') ? lines[i].slice(2) : '');
        i++;
      }
      i--;
      const firstNonEmpty = quoteLines.find(l => l.trim().length > 0) || '';
      const alertMatch = firstNonEmpty.match(/^\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]\s*(.*)$/i);
      if (alertMatch) {
        const alertType = alertMatch[1].toUpperCase();
        const rem = [];
        let skipped = false;
        for (const l of quoteLines) {
          if (!skipped && l.trim().toLowerCase().startsWith('[!' + alertType.toLowerCase() + ']')) {
            const rest = l.replace(new RegExp('^\\s*\\[!' + alertType + '\\]\\s*', 'i'), '').trim();
            if (rest) rem.push(rest);
            skipped = true;
          } else {
            rem.push(l);
          }
        }
        html += renderCallout(alertType, rem);
      } else {
        html += `<blockquote>${quoteLines.map(inline).join('<br>')}</blockquote>`;
      }
    }
    // 8. Blank line
    else if (!line.trim()) {
      flush();
    }
    // 9. Paragraph
    else {
      if (list) flush();
      paragraph.push(line);
    }
  }
  flush();
  return html;
}

function renderProjectRadar(radarText) {
  const lines = radarText.trim().split('\n');
  let projectName = '', projectId = '';
  let currentSection = '';
  const siblings = [];
  const claims = [];
  const recent = [];
  const memories = [];
  let currentSibling = null;

  for (let i = 0; i < lines.length; i++) {
    const line = lines[i].trim();
    if (!line) continue;

    if (line.startsWith('Project:')) {
      const match = line.match(/^Project:\s*(.*?)(?:\s*\((.*?)\))?$/);
      if (match) {
        projectName = match[1] || '';
        projectId = match[2] || projectName;
      }
      continue;
    }

    if (line.startsWith('[') && line.endsWith(']')) {
      currentSection = line.slice(1, -1).toLowerCase();
      currentSibling = null;
      continue;
    }

    if (currentSection.includes('sibling')) {
      const taskMatch = line.match(/^-\s*Task:\s*(\S+)\s*\[([^\]]+)\]\s*(?:\(([^)]+)\))?(?:\s*at\s*(.*))?$/i);
      if (taskMatch) {
        currentSibling = {
          id: taskMatch[1],
          agent: taskMatch[2],
          status: taskMatch[3] || 'running',
          worktree: taskMatch[4] || '',
          goal: '',
          claims: []
        };
        siblings.push(currentSibling);
      } else if (currentSibling && line.startsWith('Goal:')) {
        const goalPart = line.slice(5).trim();
        const claimSplit = goalPart.split('· Claimed:');
        currentSibling.goal = claimSplit[0].trim();
        if (claimSplit[1]) {
          currentSibling.claims = claimSplit[1].split(',').map(s => s.trim()).filter(Boolean);
        }
      }
    } else if (currentSection.includes('claim')) {
      const claimMatch = line.match(/^-\s*(\S+)\s*(?:\(([^)]+)\))?\s*by\s*(\S+)/i);
      if (claimMatch) {
        claims.push({
          file: claimMatch[1],
          type: claimMatch[2] || 'claim',
          task: claimMatch[3]
        });
      }
    } else if (currentSection.includes('recent')) {
      const recentMatch = line.match(/^-\s*(\S+)\s*\[([^\]]+)\]:\s*(.*)$/);
      if (recentMatch) {
        recent.push({
          id: recentMatch[1],
          agent: recentMatch[2],
          goal: recentMatch[3]
        });
      }
    } else if (currentSection.includes('memor')) {
      const memMatch = line.match(/^-\s*\[([^\]]+)\](?:\s*\(([^)]+)\))?:\s*(.*)$/);
      if (memMatch) {
        memories.push({
          category: memMatch[1],
          key: memMatch[2] || '',
          content: memMatch[3]
        });
      }
    }
  }

  const iconSvg = '<svg class="radar-svg" viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="5"/><circle cx="12" cy="12" r="1"/><path d="M12 3v3M12 18v3M3 12h3M18 12h3"/></svg>';
  const chevronSvg = '<svg class="radar-chevron" viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 6l4 4 4-4"/></svg>';

  let html = '<details class="project-radar-card" role="region" aria-label="Project Radar & Memories">';
  html += '<summary class="radar-summary">';
  html += '<div class="radar-summary-left">';
  html += `<span class="radar-icon">${iconSvg}</span>`;
  html += '<span class="radar-title">Project Radar</span>';
  if (projectName) {
    html += `<span class="radar-project-chip">${esc(projectName)}</span>`;
  }
  html += '</div>';
  html += '<div class="radar-summary-meta">';
  if (memories.length) {
    html += `<span class="radar-badge memory-badge">${memories.length} memor${memories.length === 1 ? 'y' : 'ies'}</span>`;
  }
  if (recent.length) {
    html += `<span class="radar-badge recent-badge">${recent.length} recent</span>`;
  }
  if (siblings.length) {
    html += `<span class="radar-badge sibling-badge">${siblings.length} active</span>`;
  }
  if (claims.length && !siblings.length) {
    html += `<span class="radar-badge claim-badge">${claims.length} claim${claims.length === 1 ? '' : 's'}</span>`;
  }
  html += chevronSvg;
  html += '</div></summary>';

  html += '<div class="radar-content">';

  if (memories.length) {
    html += '<div class="radar-section">';
    html += '<div class="radar-section-head">Shared Project Memories & Gotchas</div>';
    html += '<ul class="radar-memories-list">';
    for (const m of memories) {
      const catClass = `cat-${esc(m.category.toLowerCase().replace(/[^a-z0-9]/g, ''))}`;
      html += '<li class="radar-memory-item">';
      html += '<div class="memory-tags">';
      html += `<span class="memory-cat-pill ${catClass}">${esc(m.category)}</span>`;
      if (m.key) {
        html += `<span class="memory-key-tag">${esc(m.key)}</span>`;
      }
      html += '</div>';
      html += `<span class="memory-text">${inline(m.content)}</span>`;
      html += '</li>';
    }
    html += '</ul></div>';
  }

  if (recent.length) {
    html += '<div class="radar-section">';
    html += '<div class="radar-section-head">Recent Completed Work (Last 24h)</div>';
    html += '<ul class="radar-recent-list">';
    for (const r of recent) {
      html += '<li class="radar-recent-item">';
      html += `<span class="radar-agent-badge agent-${esc(r.agent)}">${esc(r.agent)}</span>`;
      html += `<code class="radar-task-id">${esc(r.id)}</code>`;
      html += `<span class="radar-task-goal">${inline(r.goal)}</span>`;
      html += '</li>';
    }
    html += '</ul></div>';
  }

  if (siblings.length) {
    html += '<div class="radar-section">';
    html += '<div class="radar-section-head">Active Sibling Agents</div>';
    html += '<ul class="radar-siblings-list">';
    for (const s of siblings) {
      html += '<li class="radar-sibling-item">';
      html += `<span class="radar-agent-badge agent-${esc(s.agent)}">${esc(s.agent)}</span>`;
      html += `<span class="radar-status-badge status-${esc(s.status)}">${esc(s.status)}</span>`;
      html += `<code class="radar-task-id">${esc(s.id)}</code>`;
      if (s.worktree) {
        html += `<span class="radar-worktree">${esc(s.worktree)}</span>`;
      }
      if (s.goal) {
        html += `<div class="radar-sibling-goal">${inline(s.goal)}</div>`;
      }
      if (s.claims.length) {
        html += `<div class="radar-sibling-claims">Claims: ${s.claims.map(c => renderFileRefCode(c, c)).join(', ')}</div>`;
      }
      html += '</li>';
    }
    html += '</ul></div>';
  }

  if (claims.length && !siblings.length) {
    html += '<div class="radar-section">';
    html += '<div class="radar-section-head">Active File Claims</div>';
    html += '<ul class="radar-claims-list">';
    for (const c of claims) {
      html += '<li class="radar-claim-item">';
      html += renderFileRefCode(c.file, c.file);
      html += `<span class="claim-type">(${esc(c.type)})</span>`;
      html += `<span class="claim-by">by ${esc(c.task)}</span>`;
      html += '</li>';
    }
    html += '</ul></div>';
  }

  html += '</div></details>';
  return html;
}

function renderTaskNotification(xmlText) {
  const getTag = (tag) => {
    const m = xmlText.match(new RegExp(`<${tag}[^>]*>([\\s\\S]*?)<\\/${tag}>`, 'i'));
    return m ? m[1].trim() : '';
  };
  const taskId = getTag('task-id');
  const toolUseId = getTag('tool-use-id');
  const outputFile = getTag('output-file');
  const status = (getTag('status') || 'info').toLowerCase();
  const summary = getTag('summary');
  const note = getTag('note');
  const event = getTag('event');

  const statusIcons = {
    completed: '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3.5 8.5l3 3 6-6"/></svg>',
    killed: '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="8" cy="8" r="6"/><path d="M5.5 5.5l5 5M10.5 5.5l-5 5"/></svg>',
    stopped: '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="4" y="4" width="8" height="8" rx="1.5"/></svg>',
    failed: '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="8" cy="8" r="6"/><path d="M8 5v3.5M8 11.5h.01"/></svg>',
    running: '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="8" cy="8" r="6" stroke-dasharray="8 4"/></svg>'
  };

  const statusClass = ['completed', 'killed', 'stopped', 'failed', 'running'].includes(status) ? status : 'info';
  const icon = statusIcons[statusClass] || '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="8" cy="8" r="6"/><path d="M8 7v4M8 4.5h.01"/></svg>';

  let html = `<div class="task-notif-card status-${esc(statusClass)}">`;
  html += '<div class="task-notif-head">';
  html += `<span class="task-notif-icon">${icon}</span>`;
  html += '<strong class="task-notif-title">Task Notification</strong>';
  if (status) {
    html += `<span class="task-notif-status-badge status-${esc(statusClass)}">${esc(status)}</span>`;
  }
  if (taskId) {
    html += `<code class="task-notif-id">${esc(taskId)}</code>`;
    html += `<button type="button" class="task-notif-open" data-open-subagent="${esc(taskId)}" title="Open subagent conversation thread">View thread</button>`;
  }
  html += '</div>';

  if (summary) {
    html += `<div class="task-notif-summary">${inline(summary)}</div>`;
  }
  if (event) {
    html += `<div class="task-notif-event">${inline(event)}</div>`;
  }
  if (note) {
    html += `<details class="task-notif-note-details"><summary>System Note</summary><div class="task-notif-note">${inline(note)}</div></details>`;
  }
  if (outputFile) {
    const filename = outputFile.split('/').pop() || outputFile;
    html += `<div class="task-notif-footer"><button type="button" class="task-notif-file file-ref-link" data-file-path="${esc(outputFile)}" title="Open ${esc(outputFile)} in file sidebar">📄 <code>${esc(filename)}</code></button></div>`;
  }
  html += '</div>';
  return html;
}

function renderSubagentNotification(xmlText) {
  const inner = xmlText.replace(/^<subagent_notification[^>]*>\s*/i, '').replace(/\s*<\/subagent_notification[^>]*>$/i, '').trim();
  let agentPath = '', statusText = '', statusType = 'completed';
  try {
    const data = JSON.parse(inner);
    agentPath = data.agent_path || data.id || '';
    if (data.status) {
      if (typeof data.status === 'string') statusText = data.status;
      else if (typeof data.status === 'object') {
        const keys = Object.keys(data.status);
        if (keys.length) {
          statusType = keys[0];
          statusText = typeof data.status[statusType] === 'string' ? data.status[statusType] : JSON.stringify(data.status[statusType], null, 2);
        }
      }
    }
    if (!statusText && data.result) statusText = typeof data.result === 'string' ? data.result : JSON.stringify(data.result);
    if (!statusText && data.summary) statusText = data.summary;
  } catch {
    statusText = inner;
  }

  let html = `<div class="subagent-notif-card status-${esc(statusType)}">`;
  html += '<div class="subagent-notif-head">';
  html += '<span class="subagent-notif-icon"><svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="8" cy="8" r="6"/><path d="M8 5v3l2 2"/></svg></span>';
  html += '<strong class="subagent-notif-title">Sub-Agent Report</strong>';
  html += `<span class="subagent-notif-status-badge status-${esc(statusType)}">${esc(statusType)}</span>`;
  if (agentPath) {
    html += `<code class="subagent-notif-id">${esc(agentPath.slice(0, 12))}</code>`;
    html += `<button type="button" class="subagent-notif-open" data-open-subagent="${esc(agentPath)}" title="Open subagent conversation thread">View thread</button>`;
  }
  html += '</div>';
  if (statusText) {
    html += `<div class="subagent-notif-body">${markdown(statusText)}</div>`;
  }
  html += '</div>';
  return html;
}

function renderShellCommand(xmlText) {
  const getTag = (tag) => {
    const m = xmlText.match(new RegExp(`<${tag}[^>]*>([\\s\\S]*?)<\\/${tag}>`, 'i'));
    return m ? m[1].trim() : '';
  };
  const command = getTag('command');
  const result = getTag('result');

  let html = '<div class="shell-command-card">';
  html += `<div class="shell-command-head"><span class="shell-prompt">$</span> <code>${esc(command)}</code></div>`;
  if (result) {
    html += `<pre class="shell-command-output"><code>${esc(result)}</code></pre>`;
  }
  html += '</div>';
  return html;
}

function renderPastedContent(xmlText, id) {
  const inner = xmlText.replace(/^<pasted_content[^>]*>\s*/i, '').replace(/\s*<\/pasted_content[^>]*>$/i, '');
  let html = '<div class="pasted-content-card">';
  html += `<div class="pasted-content-head"><span class="pasted-icon">📋</span> Pasted Content ${id ? `<span class="pasted-id">#${esc(id)}</span>` : ''}</div>`;
  html += `<div class="pasted-content-body">${markdown(inner)}</div>`;
  html += '</div>';
  return html;
}

function renderEnvironmentContext(xmlText) {
  const inner = xmlText.replace(/^<environment_context[^>]*>\s*/i, '').replace(/\s*<\/environment_context[^>]*>$/i, '');
  return `<details class="env-context-card"><summary>Environment Context</summary><div class="env-context-body">${markdown(inner)}</div></details>`;
}

function renderRichContent(text) {
  if (!text) return '';
  const str = String(text);
  const envelopePattern = /(<PROJECT_RADAR>[\s\S]*?<\/PROJECT_RADAR>|<task-notification>[\s\S]*?<\/task-notification>|<subagent_notification>[\s\S]*?<\/subagent_notification>|<user_shell_command>[\s\S]*?<\/user_shell_command>|<pasted_content(?:\s+id="([^"]+)")?[^>]*>[\s\S]*?<\/pasted_content(?:\s+id="[^"]*")?>|<environment_context>[\s\S]*?<\/environment_context>)/i;

  if (!envelopePattern.test(str)) {
    return markdown(str);
  }

  let html = '';
  let remaining = str;

  while (remaining) {
    const match = remaining.match(envelopePattern);
    if (!match) {
      if (remaining.trim()) {
        html += markdown(remaining);
      }
      break;
    }

    const before = remaining.slice(0, match.index);
    if (before.trim()) {
      html += markdown(before);
    }

    const matchedEnvelope = match[0];
    if (matchedEnvelope.startsWith('<PROJECT_RADAR')) {
      const inner = matchedEnvelope.replace(/^<PROJECT_RADAR>/i, '').replace(/<\/PROJECT_RADAR>$/i, '');
      html += renderProjectRadar(inner);
    } else if (matchedEnvelope.startsWith('<task-notification')) {
      html += renderTaskNotification(matchedEnvelope);
    } else if (matchedEnvelope.startsWith('<subagent_notification')) {
      html += renderSubagentNotification(matchedEnvelope);
    } else if (matchedEnvelope.startsWith('<user_shell_command')) {
      html += renderShellCommand(matchedEnvelope);
    } else if (matchedEnvelope.startsWith('<pasted_content')) {
      const pastedId = match[2] || '';
      html += renderPastedContent(matchedEnvelope, pastedId);
    } else if (matchedEnvelope.startsWith('<environment_context')) {
      html += renderEnvironmentContext(matchedEnvelope);
    }

    remaining = remaining.slice(match.index + matchedEnvelope.length);
  }

  return html;
}

const outgoingLabels = {sending:'Sending…',queued:'Queued',dispatching:'Sending now…',sent:'Sent',unconfirmed:'Not confirmed',uncertain:'Not confirmed',failed:'Not sent'};
function outgoingLabel(message) {return outgoingLabels[message.queue_status || message.status] || 'Queued';}
function messageMarkup(message) {
  if (message.queued) {
    const status = message.queue_status || message.status || 'queued', label = outgoingLabel(message);
    const queueId = Number(message.queue_id);
    // Controls need a queue row the server owns: a turn still being typed into the browser has
    // no queue id yet, and a dispatching turn is already being written to the agent.
    const reversible = Number.isInteger(queueId) && ['queued', 'failed', 'uncertain'].includes(status);
    const actions = !reversible ? '' : `<span class="queued-actions">${status === 'failed' || status === 'uncertain'
      ? '<button type="button" class="text-button" data-queue-action="retry" data-queue-id="' + queueId + '">' + (status === 'uncertain' ? 'Retry anyway' : 'Retry') + '</button>'
      : '<button type="button" class="text-button" data-queue-action="up" data-queue-id="' + queueId + '" aria-label="Send this one earlier" title="Send earlier">↑</button><button type="button" class="text-button" data-queue-action="down" data-queue-id="' + queueId + '" aria-label="Send this one later" title="Send later">↓</button>'
    }${status === 'uncertain' ? '' : '<button type="button" class="text-button" data-queue-action="cancel" data-queue-id="' + queueId + '">Cancel</button>'}</span>`;
    const warning = status === 'uncertain' || status === 'unconfirmed'
      ? '<span class="queue-warning" role="note">The agent may already have received this. Retrying could send it twice.</span>'
      : '';
    return `<article class="message user queued-message" data-message="${esc(message.request_id || message.id)}" data-queue-status="${esc(status)}" aria-label="${esc(label)} message"><div class="message-body"><span class="queued-state" role="status">${esc(label)}</span><span class="queued-text">${renderRichContent(message.text)}</span>${warning}${actions}</div></article>`;
  }
  if (message.role === 'activity') return HubActivity.markup(message);
  if (message.role === 'prompt') return HubActivity.promptMarkup(message);
  const role = ['user','assistant','error'].includes(message.role) ? message.role : 'assistant';
  if (role === 'assistant') {
    return `<article class="message assistant" data-message="${message.id}" aria-label="Agent"><div class="message-body">${renderRichContent(message.text)}</div><footer class="message-footer"><button type="button" class="copy-response" aria-label="Copy response" title="Copy response">${copyIcon}<span>Copy response</span></button></footer></article>`;
  }
  if (role === 'user') {
    return `<article class="message user" data-message="${message.id}" aria-label="You"><div class="message-body">${renderRichContent(message.text)}</div></article>`;
  }
  return `<article class="message ${role}" data-message="${message.id}" aria-label="Error"><div class="message-body">${esc(message.text)}</div></article>`;
}
function getUserMessageText(article) {
  if (!article) return '';
  const id = article.dataset.message;
  let raw = '';
  if (article.classList.contains('queued-message')) {
    const queued = state.queuedMessages.get(id);
    if (queued && typeof queued.text === 'string') raw = queued.text;
    else {
      const queuedText = article.querySelector('.queued-text');
      if (queuedText) raw = queuedText.textContent || '';
    }
  } else {
    const numId = Number(id);
    if (article.closest('#subagent-viewer-messages')) {
      const subMsg = (state.subagentViewer.messages || []).find(m => m.id === numId);
      if (subMsg && typeof subMsg.text === 'string') raw = subMsg.text;
    } else if (Number.isFinite(numId) && state.messages.has(numId)) {
      const msg = state.messages.get(numId);
      if (msg && typeof msg.text === 'string') raw = msg.text;
    }
    if (!raw) {
      const body = article.querySelector('.message-body');
      raw = body ? (body.querySelector('.queued-text')?.textContent || body.textContent || '') : '';
    }
  }
  const radarMatch = raw.match(/<PROJECT_RADAR>[\s\S]*?<\/PROJECT_RADAR>\s*([\s\S]*)$/i);
  if (radarMatch && radarMatch[1].trim()) {
    return radarMatch[1].trim();
  }
  return raw;
}
async function copyToClipboard(text) {
  if (navigator.clipboard && window.isSecureContext) {
    try { await navigator.clipboard.writeText(text); return true; } catch {}
  }
  try {
    const input = document.createElement('textarea');
    input.value = text;
    input.setAttribute('readonly', '');
    input.style.position = 'fixed';
    input.style.left = '-9999px';
    input.style.top = '-9999px';
    input.style.opacity = '0';
    document.body.appendChild(input);
    input.select();
    input.setSelectionRange(0, text.length);
    const ok = document.execCommand('copy');
    input.remove();
    if (ok) return true;
  } catch {}
  return false;
}
let popoverArticle = null, popoverOpenTime = 0;
function closeMessagePopover() {
  popoverArticle = null;
  const popover = $('.message-popover');
  if (popover) popover.remove();
  $$('.message.user.has-popover').forEach(el => el.classList.remove('has-popover'));
}
function showMessagePopover(article) {
  if (!article || !article.isConnected) return;
  closeMessagePopover();
  popoverArticle = article;
  popoverOpenTime = Date.now();
  article.classList.add('has-popover');
  const popover = document.createElement('div');
  popover.className = 'message-popover';
  popover.setAttribute('role', 'dialog');
  popover.setAttribute('aria-label', 'Message options');
  const scroll = $('#messages-scroll');
  if (scroll) {
    const articleRect = article.getBoundingClientRect();
    const scrollRect = scroll.getBoundingClientRect();
    if (articleRect.top - scrollRect.top < 50) popover.classList.add('below');
  }
  const btn = document.createElement('button');
  btn.type = 'button';
  btn.className = 'message-popover-copy';
  btn.setAttribute('aria-label', 'Copy message');
  btn.innerHTML = `${copyIcon}<span>Copy</span>`;
  popover.appendChild(btn);
  article.appendChild(popover);
}
const OUTGOING_SETTLED = new Set(['sent','unconfirmed','uncertain','failed']);
const OUTGOING_MAX_AGE = 5 * 60 * 1000;
let queuedSignature = null;
function queuedKey(message) {return String(message.request_id || message.id || '');}
const normalizedText = value => String(value ?? '').replace(/\s+/g,' ').trim();
let queueSending = false;
async function queueAction(action, queueId) {
  const t = outgoingThread();
  if (!t || t.draft || !Number.isInteger(queueId) || queueSending) return;
  const row = (t.queued_messages || []).find(message => Number(message.queue_id) === queueId);
  const uncertainRetry = row?.queue_status === 'uncertain' && action === 'retry';
  if (uncertainRetry && !window.confirm('The agent may already have received this message. Retrying could send it twice. Retry anyway?')) return;
  queueSending = true; renderQueuedMessages();
  try {
    merge(await api(`/api/conversations/${encodeURIComponent(t.id)}/queue`, {queueId, action, ...(uncertainRetry ? {confirmUncertain:true} : {})}));
    if (action === 'cancel') {
      // The row is deleted server-side, and syncQueuedMessages reads "the server stopped
      // reporting a queued turn" as "it was sent". Without this, a withdrawn message would
      // come back labelled Sent.
      for (const [key, local] of state.queuedMessages) if (Number(local.queue_id) === queueId) state.queuedMessages.delete(key);
    }
  } catch (error) {notify(error.message);}
  finally {queueSending = false; renderQueuedMessages(); renderControls();}
}
function renderQueuedMessages() {
  const container = $('#messages'); if (!container) return;
  // The server's queue_order decides the order, so a reorder is visible immediately; created_at
  // only breaks ties for rows the server has not numbered.
  const queued = [...state.queuedMessages.values()].sort((a,b) => {
    const left = Number(a.order), right = Number(b.order);
    if (Number.isFinite(left) && Number.isFinite(right) && left !== right) return left - right;
    return Date.parse(a.created_at || '') - Date.parse(b.created_at || '');
  });
  const signature = queued.map(message => `${queuedKey(message)}\u0000${message.queue_status || message.status || ''}\u0000${message.order ?? ''}\u0000${message.text || ''}`).join('\u0001');
  if (signature === queuedSignature) return;
  queuedSignature = signature;
  container.querySelectorAll('.queued-message').forEach(node => node.remove());
  if (!queued.length) return;
  container.querySelector('.empty')?.remove();
  const html = queued.map(messageMarkup).join('');
  const prompt = container.querySelector('.prompt-live');
  if (prompt) prompt.insertAdjacentHTML('beforebegin', html); else container.insertAdjacentHTML('beforeend', html);
}
function effectivePendingPrompt(t) {
  if (!t || t.draft) return null;
  if (t.pending_prompt) return t.pending_prompt;
  const reason = t.attention_reason;
  if (!reason || !['question', 'approval'].includes(reason.type)) return null;
  const options = Array.isArray(reason.options)
    ? reason.options.map(o => typeof o === 'string' ? {label: o, description: ''} : {label: o?.label || o?.text || '', description: o?.description || ''}).filter(o => o.label)
    : [];
  return {
    id: `attention-${reason.type}`,
    kind: reason.type === 'approval' ? 'permission' : 'question',
    hosted: false,
    terminal: Boolean(t.source === 'terminal' || t.tmux_session || t.terminal_live),
    reason: t.terminal_live ? 'Answer this prompt in the terminal.' : 'The terminal is offline. Resume the terminal to answer, or dismiss this question.',
    summary: reason.text || '',
    question: reason.text || '',
    questions: options.length && reason.text ? [{question: reason.text, header: '', multiSelect: Boolean(reason.is_multi_select), options}] : [],
  };
}
function renderPendingPrompt() {
  const container = $('#messages'); if (!container) return;
  const t = selected(), item = effectivePendingPrompt(t);
  const signature = item ? `${item.id}:${item.hosted}:${item.reason || ''}` : '';
  const existing = container.querySelector('.prompt-live');
  if (signature === state.promptSignature && Boolean(existing) === Boolean(item) && (!item || existing === container.lastElementChild)) return;
  state.promptSignature = signature;
  existing?.remove();
  if (!item) return;
  container.querySelector('.empty')?.remove();
  container.insertAdjacentHTML('beforeend', HubActivity.promptMarkup({id:`prompt-${item.id}`,live:true,prompt:item}));
  if (nearBottom()) scrollBottom();
}
async function answerPrompt(choice, threadId = state.selected) {
  const t = threadId === state.selected ? selected() : state.threads.find(item => item.id === threadId);
  const item = t && !t.draft ? t.pending_prompt : null;
  if (!t || !item?.hosted || state.sending) return;
  const key = `${t.id}:answer:${item.id}:${choice}`;
  state.sending = true; renderControls();
  try {
    merge(await api(`/api/conversations/${encodeURIComponent(t.id)}/answer`, requestBody(key, {promptId:item.id,choice})));
    save(`request:${key}`, null); clearRetry();
    notify(`Answer sent: ${item.questions?.[0]?.options?.[choice]?.label || choice + 1}`);
  } catch (error) {
    notify(error.message);
    if (!/no longer waiting/i.test(String(error.message || ''))) {
      showRetry('Answer not confirmed. Check the terminal before answering again.', () => answerPrompt(choice, t.id));
    }
    void loadList(true);
  } finally {state.sending = false; renderControls();}
}
async function dismissThreadPrompt(id = state.selected, promptId = null) {
  const thread = id === state.selected ? selected() : state.threads.find(item => item.id === id);
  if (!thread || thread.draft) return;
  const prompt = effectivePendingPrompt(thread);
  const resolvedId = promptId || prompt?.id || null;
  try {
    merge(await api(`/api/conversations/${encodeURIComponent(thread.id)}/dismiss-prompt`, resolvedId ? {promptId: resolvedId} : {}));
    clearRetry();
    notify('Question dismissed.');
  } catch (error) {notify(error.message); void loadList(true);}
}
function markThreadSeen(id) {
  const thread = state.threads.find(item => item.id === id);
  if (!thread) return;
  markSeen(thread);
  window.HubInbox?.update(state.threads);
  renderProjects();
}
function outgoingMessage(message) {return {...message,queued:true,text:message.text ?? message.prompt ?? '',queue_status:message.queue_status || message.status || 'queued'};}
function outgoingThread() {return state.draft?.id === state.selected ? state.draft : state.threads.find(thread => thread.id === state.selected);}
function syncQueuedMessages(messages) {
  if (!Array.isArray(messages)) return;
  const previous = state.queuedMessages, next = new Map(), now = Date.now();
  messages.forEach(message => {const key = queuedKey(message); if (key) next.set(key, outgoingMessage(message));});
  const thread = outgoingThread(), queueFailed = Boolean(thread?.queue_error) && !Number(thread?.queued_count || 0);
  previous.forEach((local, key) => {
    if (next.has(key)) return;
    if (local.queue_status === 'queued' || local.queue_status === 'dispatching') {
      // The server stopped reporting this turn, so it left the queue: surface it as sent
      // (or failed) and keep it visible until the real message lands in the thread.
      next.set(key, {...local, queue_status: queueFailed ? 'unconfirmed' : 'sent'});
      return;
    }
    if (!OUTGOING_SETTLED.has(local.queue_status) && local.queue_status !== 'sending') return;
    if (local.queue_status === 'sent' && now - Date.parse(local.created_at || '') > OUTGOING_MAX_AGE) return;
    next.set(key, local);
  });
  state.queuedMessages = next;
  renderQueuedMessages();
}
function addQueuedMessage(message) {state.queuedMessages.set(queuedKey(message), outgoingMessage(message)); renderQueuedMessages(); if (nearBottom()) scrollBottom();}
function setQueuedStatus(requestId, status) {
  const current = state.queuedMessages.get(requestId); if (!current) return false;
  state.queuedMessages.set(requestId, {...current, queue_status:status}); renderQueuedMessages(); return true;
}
function reconcileQueuedMessages(messages) {
  for (const message of messages) {
    if (message.role !== 'user') continue;
    const target = normalizedText(message.text); if (!target) continue;
    const messageTime = Date.parse(message.created_at || '');
    for (const [key, queued] of state.queuedMessages) {
      if (normalizedText(queued.text) !== target) continue;
      const queuedTime = Date.parse(queued.created_at || '');
      if (!Number.isFinite(messageTime) || !Number.isFinite(queuedTime) || messageTime >= queuedTime - 1000) {state.queuedMessages.delete(key); break;}
    }
  }
}
const nearBottom = () => {const s = $('#messages-scroll'); return s.scrollHeight - s.scrollTop - s.clientHeight < 120;};
function scrollBottom() {const s = $('#messages-scroll'); s.scrollTop = s.scrollHeight; $('#latest').hidden = true;}
function addMessages(messages, prepend = false) {
  const s = $('#messages-scroll'), wasNear = nearBottom(), oldHeight = s.scrollHeight;
  reconcileQueuedMessages(messages);
  const fresh = messages.filter(m => !state.messages.has(m.id)).sort((a,b) => a.id - b.id);
  fresh.forEach(m => state.messages.set(m.id,m));
  if (!fresh.length) {renderQueuedMessages(); return;}
  $('#messages .empty')?.remove();
  $('#messages').insertAdjacentHTML(prepend ? 'afterbegin' : 'beforeend', fresh.map(messageMarkup).join('')); renderQueuedMessages(); renderPendingPrompt(); HubActivity.groupAdjacent($('#messages'));
  if (prepend) s.scrollTop += s.scrollHeight - oldHeight; else if (wasNear) scrollBottom(); else $('#latest').hidden = false;
}
function openDraft(projectId = null, push = true) {
  closeModelPicker();
  closeMessagePopover();
  closeBranchPicker();
  state.token++; disconnect(); resetTerminal(); closeDrawer(); state.draft = newDraft(projectId); state.selected = state.draft.id; state.tab = 'conversation'; state.git = {id:null,loading:false,error:'',data:null,path:null,staged:false,diff:null,diffLoading:false}; clearRetry();
  if (push) {history.pushState({}, '', '#draft'); lastRoutedHref = location.href;}
  $('#dashboard').hidden = true; $('#chat').hidden = false; $('#messages').innerHTML = '<p class="empty">Draft conversation. Send a message to create it.</p>';
  state.messages = new Map(); state.queuedMessages = new Map(); queuedSignature = null; state.cursor = 0; state.before = null; state.devLogs = []; state.devCursor = 0; $('#older').hidden = true; $('#message-input').value = state.draft.prompt || ''; persistNewDraft();
  void loadModels();
  if (state.draft.project_id) void loadProjectBranches(state.draft.project_id);
  renderDraftSettings(); resizeInput(); renderCommandMenu(); renderControls(); setTab('conversation'); $('#message-input').focus();
}
async function openThread(id, push = true, target = null) {
  closeModelPicker();
  closeMessagePopover();
  closeUsagePopover();
  closeBranchPicker();
  if (state.subagentViewer.parentId && state.subagentViewer.parentId !== id) closeSubagentViewer();
  const token = ++state.token; disconnect(); resetTerminal(); closeDrawer(); state.draft = null; state.selected = id; state.tab = 'conversation'; state.git = {id:null,loading:false,error:'',data:null,path:null,staged:false,diff:null,diffLoading:false}; clearRetry();
  const messageId = Number(target?.messageId);
  const anchor = Number.isSafeInteger(messageId) && messageId > 0 && messageId < Number.MAX_SAFE_INTEGER ? messageId : null;
  if (push) {const params = new URLSearchParams(); if (anchor) params.set('message', String(anchor)); if (target?.checkpoint) params.set('checkpoint','1'); if (['conversation','terminal','preview','git'].includes(target?.view)) params.set('view',target.view); if (target?.subagent) params.set('subagent', target.subagent); const query = params.toString(); history.pushState({}, '', `#task=${encodeURIComponent(id)}${query ? `&${query}` : ''}`); lastRoutedHref = location.href;}
  $('#dashboard').hidden = true; $('#inbox').hidden = true; $('#chat').hidden = false; $('#messages').innerHTML = '<p class="empty">Loading conversation…</p>';
  state.messages = new Map(); state.queuedMessages = new Map(); queuedSignature = null; state.cursor = 0; state.devLogs = []; state.devCursor = 0; state.before = null; $('#older').hidden = true;
  $('#message-input').value = stored(`draft:${id}`); resizeInput(); renderCommandMenu(); renderControls(); setTab('conversation');
  try {
    const pagePath = anchor ? `/api/conversations/${encodeURIComponent(id)}/messages?before=${anchor + 1}` : `/api/conversations/${encodeURIComponent(id)}/messages`;
    const [thread,page] = await Promise.all([api(`/api/conversations/${encodeURIComponent(id)}`),api(pagePath)]);
    if (token !== state.token) return;
    // This rebuilds #messages, discarding the queued rows merge() just drew. Clear the render
    // signature too, or renderQueuedMessages() reads the redraw as already done and the thread
    // reopens showing no queue at all - which also hides the queue controls.
    merge(thread); $('#messages').innerHTML = ''; queuedSignature = null; addMessages(page.messages); syncQueuedMessages(thread.queued_messages); state.cursor = page.cursor; state.before = page.before; $('#older').hidden = !page.has_more;
    try {await loadDevLogs(true);} catch {}
    if (!page.messages.length) $('#messages').innerHTML = '<p class="empty">No messages on this page yet.</p>';
    let focused = false;
    if (anchor) {
      const message = $('#messages').querySelector(`[data-message="${anchor}"]`);
      if (message) {message.tabIndex = -1; message.classList.add('search-hit'); requestAnimationFrame(() => {message.scrollIntoView({block:'center'}); message.focus({preventScroll:true});}); focused = true;}
    } else if (target?.checkpoint && !$('#checkpoint').hidden) {
      $('#checkpoint').open = true; requestAnimationFrame(() => {$('#checkpoint').scrollIntoView({block:'center'}); $('#checkpoint > summary').focus();}); focused = true;
    }
    if (target?.subagent) openSubagentViewer(target.subagent, id);
    connectEvents(id); renderControls();
    if (target?.view && ['conversation','terminal','preview','git'].includes(target.view)) {setTab(target.view); requestAnimationFrame(() => {const panel = $('#tab-' + target.view); if (panel) {panel.tabIndex = -1; panel.focus();}}); focused = true;}
    if (!focused) scrollBottom();
  } catch (error) {if (token !== state.token) return; $('#messages').innerHTML = `<p class="empty">${esc(error.message)}<br><button class="secondary" id="retry-thread">Retry loading</button></p>`; connection(false);}
}
function connectEvents(id) {
  disconnect(); if (state.selected !== id) return;
  const openedCursor = Number(state.cursor || 0), openedDevCursor = Number(state.devCursor || 0);
  const source = new EventSource(`/api/conversations/${encodeURIComponent(id)}/events?after=${openedCursor}&devAfter=${openedDevCursor}`);
  state.source = source;
  const live = () => {state.streamRetries = 0; connection(true);};
  const scheduleReconnect = () => {
    if (state.source === source) {source.close(); state.source = null;}
    connection(false);
    clearTimeout(state.streamTimer);
    state.streamRetries = (state.streamRetries || 0) + 1;
    const delay = Math.min(30000, 1000 * 2 ** Math.min(state.streamRetries - 1, 5));
    state.streamTimer = setTimeout(() => {
      state.streamTimer = null;
      if (state.selected === id && !state.source && !document.hidden) connectEvents(id);
    }, delay);
  };
  source.onopen = () => {if (state.source === source) live();};
  source.addEventListener('stream-error', () => {
    if (state.source !== source || state.selected !== id) return;
    scheduleReconnect();
  });
  // The browser retries a dropped connection by itself, but a failed handshake (404/400)
  // closes the stream permanently, and an auto-retry after cursor advancement would replay
  // stale events from the original URL. Re-open with current cursors and capped backoff.
  source.onerror = () => {
    if (state.source !== source) return;
    connection(false);
    if (source.readyState === EventSource.CLOSED) {scheduleReconnect(); return;}
    if (source.readyState === EventSource.CONNECTING && (Number(state.cursor || 0) > openedCursor || Number(state.devCursor || 0) > openedDevCursor)) {
      scheduleReconnect();
    }
  };
  source.addEventListener('update', event => {if (state.source !== source || state.selected !== id) return; try {const data = JSON.parse(event.data); addMessages(data.messages); addDevLogs(data.dev_logs || []); state.cursor = Math.max(state.cursor,data.cursor); state.devCursor = Math.max(state.devCursor,Number(data.dev_cursor || 0)); merge(data.conversation); live(); if (state.tab === 'terminal' && data.conversation?.terminal_live && !state.terminal.ws && !state.terminal.reconnectTimer && !document.hidden) connectTerminal(id); if (state.tab === 'git') scheduleGitRefresh();} catch (error) {console.error('Conversation update could not be rendered', error);}});
}
$('#older').onclick = async () => {
  const id = state.selected, before = state.before; if (!id || !before) return; $('#older').disabled = true;
  try {const page = await api(`/api/conversations/${encodeURIComponent(id)}/messages?before=${before}`); if (state.selected !== id) return; addMessages(page.messages,true); state.before = page.before; $('#older').hidden = !page.has_more;} catch (e) {notify(e.message);} finally {$('#older').disabled = false;}
};
async function createDraftConversation(draft, prompt, displayPrompt = prompt) {
  if (!draft.project_id || state.sending) return false;
  const key = `${draft.id}:create`;
  if (draft.createRequestId && !validPendingCreateRequest(draft)) {notify('This saved request is incomplete. Discard the draft and start again.'); return false;}
  if (!draft.createRequest) {
    const branchInfo = projectBranchInfo(draft.project_id);
    const includeBranch = branchInfo?.is_git !== false;
    const branchMode = includeBranch ? (draft.branch_mode || 'worktree') : null;
    const branchName = !includeBranch || branchMode === 'worktree' ? null : (draft.branch || (branchMode === 'default' ? projectDefaultBranch(draft.project_id) : null));
    const body = {projectId:draft.project_id,agent:draft.agent,name:null,mode:draft.agent === 'codex' ? 'direct' : null,readOnly:draft.read_only,permissionMode:draft.permission_mode,model:draft.model || null,reasoningEffort:draft.reasoning_effort || null,serviceTier:draft.service_tier || null,branchMode,branch:branchName,prompt};
    draft.createRequest = requestBody(key,body);
    draft.createRequestId = draft.createRequest.requestId;
  }
  const request = draft.createRequest;
  persistNewDraft(draft, displayPrompt);
  state.sending = true; renderControls();
  try {
    let thread = await api('/api/conversations', request);
    if (draft.title !== 'New conversation') thread = await api(`/api/conversations/${encodeURIComponent(thread.id)}/rename`, {title:draft.title});
    save(`request:${key}`, null); save(NEW_DRAFT_KEY, null); clearRetry(); state.draft = null; merge(thread); await openThread(thread.id);
    return true;
  } catch (error) {
    if (error?.status === 400 || error?.status === 409) {
      draft.createRequest = null;
      draft.createRequestId = null;
      save(`request:${key}`, null);
      clearRetry();
      persistNewDraft(draft, displayPrompt);
      notify(error.message);
      return false;
    }
    persistNewDraft(draft, displayPrompt);
    notify(error.message); showRetry('Conversation creation not confirmed. Retry safely.', () => createDraftConversation(draft, prompt, displayPrompt)); void loadList();
    return false;
  } finally {state.sending = false; renderControls();}
}
async function sendMessage(_legacyTransfer = false, forcedPrompt = null, commandText = null) {
  const t = selected(), visiblePrompt = $('#message-input').value.trim(); if (!t || state.sending) return;
  if (t.draft && t.createRequestId && !validPendingCreateRequest(t)) {notify('This saved request is incomplete. Discard the draft and start again.'); return;}
  if (attachmentsBusy(t.id)) {notify('Still describing the attached image…'); return;}
  // A retry reuses the prompt it already composed, so the attachment block is never doubled.
  const attached = (forcedPrompt || (t.draft && t.createRequest)) ? [] : attachmentsFor(t.id).filter(attachment => attachment.projectId === t.project_id);
  let prompt = (t.draft && t.createRequest ? t.createRequest.prompt : (forcedPrompt ?? visiblePrompt)).trim();
  if (!prompt && !attached.length) return;
  prompt = composeWithAttachments(prompt, attached);
  if (t.draft) {if (await createDraftConversation(t, prompt, visiblePrompt)) clearAttachments(t.id); return;}
  const id = t.id, key = `${id}:follow-up`, request = requestBody(key,{prompt}), requestId = request.requestId;
  const clearsInput = !forcedPrompt || $('#message-input').value.trim() === commandText || $('#message-input').value.trim() === prompt;
  addQueuedMessage({id:`queued-${requestId}`,request_id:requestId,role:'user',text:prompt,queue_status:'sending',created_at:new Date().toISOString()});
  if (state.selected === id && clearsInput) clearMessage();
  state.sending = true; renderControls();
  try {
    const result = await api(`/api/conversations/${encodeURIComponent(id)}/follow-up`, request);
    save(`request:${key}`,null); clearRetry();
    if (stored(`draft:${id}`).trim() === prompt) save(`draft:${id}`,null);
    if (state.selected === id && clearsInput) clearMessage();
    clearAttachments(id);
    merge(result);
    const queued = Array.isArray(result.queued_messages) && result.queued_messages.some(message => message.request_id === requestId);
    setQueuedStatus(requestId, queued ? 'queued' : 'sent');
  } catch (error) {
    if (!setQueuedStatus(requestId, 'unconfirmed')) addQueuedMessage({id:`queued-${requestId}`,request_id:requestId,role:'user',text:prompt,queue_status:'unconfirmed',created_at:new Date().toISOString()});
    save(`draft:${id}`, visiblePrompt || prompt);
    // The composer was cleared optimistically, so put the message back rather than only
    // promising it is saved: it must stay visible until the retry actually lands.
    if (state.selected === id && !$('#message-input').value.trim()) {$('#message-input').value = visiblePrompt || prompt; resizeInput();}
    notify(error.message); showRetry(error.message || 'Message not confirmed. Retry with the same request.', () => sendMessage(false,prompt,visiblePrompt)); void loadList();
  }
  finally {state.sending = false; renderControls();}
}
async function rowAction(id, operation) {
  const t = state.threads.find(thread => thread.id === id);
  if (!t) return;
  try {merge(await api(`/api/conversations/${encodeURIComponent(id)}/${operation}`,{})); notify(operation === 'archive' ? 'Conversation archived' : 'Conversation restored');}
  catch (error) {notify(error.message);}
}

async function resolveThreadError(id) {
  const thread = state.threads.find(item => item.id === id);
  if (!thread?.error_signature) return;
  try {
    merge(await api(`/api/conversations/${encodeURIComponent(id)}/resolve-error`, {errorSignature:thread.error_signature}));
    notify('Error marked resolved.');
  } catch (error) {notify(error.message); void loadList();}
}

async function reviewThread(id) {
  const thread = state.threads.find(item => item.id === id);
  if (!thread?.review_required) return;
  if (!thread.completion_stamp) {notify('The completion changed. Refreshing before marking it reviewed.'); void loadList(); return;}
  try {
    const updated = await api(`/api/conversations/${encodeURIComponent(id)}/review`, {reviewed:true,completionStamp:thread.completion_stamp});
    markSeen(updated);
    merge(updated);
    notify('Result marked reviewed.');
  } catch (error) {notify(error.message); void loadList();}
}

async function action(operation) {
  if (operation === 'voice-settings') {showGroqKeyModal(); return;}
  const t = selected(); if (!t || state.sending) return; $('#thread-actions').removeAttribute('open');
  if (operation === 'review') {await reviewThread(t.id); return;}
  if (operation === 'dismiss-prompt') {await dismissThreadPrompt(t.id); return;}
  if (operation === 'rename') {$('#rename-input').value = t.title; $('#rename-error').textContent = ''; $('#rename-dialog').dataset.thread = t.id; $('#rename-dialog').showModal(); return;}
  if (operation === 'move') {
    const projects = state.projects.filter(project => !project.external);
    $('#move-project').innerHTML = projects.map(project => `<option value="${esc(project.id)}">${esc(project.name)}</option>`).join('');
    if (projects.some(project => project.id === t.project_id)) $('#move-project').value = t.project_id;
    $('#move-error').textContent = ''; $('#move-dialog').dataset.thread = t.id; $('#move-dialog').showModal(); return;
  }
  if (operation === 'details') {
    const detailsData = {
      'Project': t.project_name,
      'Agent': agents[t.agent] || t.agent,
      'Model': t.model || t.last_turn_settings?.model || 'Agent default',
      'Thinking': t.reasoning_effort || 'Agent default',
      'Speed': ['fast','priority'].includes(t.service_tier) ? 'Fast' : t.service_tier === 'default' ? 'Standard' : 'Agent default',
      ...(t.pending_settings ? {'Next turn model': t.pending_settings.model, 'Next turn thinking': t.pending_settings.reasoning_effort || 'Agent default'} : {}),
      'Access': t.permission_mode === 'yolo' ? 'YOLO' : t.read_only ? 'Read-only' : 'Workspace write',
      'Branch': t.branch || 'Repository default',
      'Directory': t.worktree || t.project_path || 'Not selected',
      'Claimed files': (t.file_claims || []).map(c => c.file_path).join(', ') || 'None',
      'File conflicts': (t.claim_conflicts || []).map(c => `${c.file_path} (claimed by ${c.task_id})`).join(', ') || 'None',
      'Session': t.native_session_id || 'Not available',
      'tmux': t.tmux_session ? `${t.tmux_session}${t.tmux_available ? ' · live' : ' · stopped'}` : t.session_name ? `${t.session_name} · not started` : 'Not attached',
      'Status': t.terminal_live ? `Terminal · ${activity(t)}` : t.status,
    };
    $('#info').innerHTML = Object.entries(detailsData).map(([k,v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join('');
    $('#info-dialog').showModal();
    return;
  }
  if (operation === 'terminal') {setTab('terminal'); return;}
  if (t.draft) {home(); return;}
  const terminalOperation = operation.startsWith('terminal-') ? operation.slice(9) : operation.startsWith('scx-') ? operation.slice(4) : null;
  if (terminalOperation === 'delete' && !confirm(`Delete ${terminalLabel(t)} session "${t.title}"? Native history will be kept.`)) return;
  state.sending = true; renderControls();
  try {
    const path = terminalOperation ? (operation.startsWith('terminal-') ? terminalRunner(t) : 'scx') + '/' + terminalOperation : operation;
    const result = await api('/api/conversations/' + encodeURIComponent(t.id) + '/' + path,{});
    if (result.deleted) {state.threads = state.threads.filter(thread => thread.id !== t.id); home(); notify(`${terminalLabel(t)} session deleted; native history kept.`);}
    else {merge(result); notify(terminalOperation ? `${terminalLabel(t)} ${terminalOperation} complete` : operation === 'archive' ? 'Conversation archived' : operation === 'restore' ? 'Conversation restored' : 'Stop requested');}
  } catch (error) {notify(error.message);}
  finally {state.sending = false; renderControls();}
}
function newChat(projectId = null) {
  if (projectId === 'external') {notify('External contains discovered sessions; choose a named project to start new work.'); return;}
  if (!state.projects.some(project => !project.external)) {notify('Register a project before starting a conversation.'); return;}
  openDraft(projectId);
}
function setDraftAgent(newAgent) {
  const t = selected();
  if (!t?.draft) return;
  if (t.agent !== newAgent) {t.reasoning_effort=null;t.service_tier=null;}
  t.agent = newAgent;
  $('#draft-agent').value = newAgent;
  if (t.agent === 'cmd' || t.agent === 'cmdc') setDraftAccess(t, 'yolo');
  if (t.agent === 'claude' && t.permission_mode !== 'yolo') setDraftAccess(t, 'writing');
  const availableModels = state.models[t.agent] || defaultModels[t.agent] || [];
  if (t.model && !availableModels.some(m => m.id === t.model)) {
    t.model = null;
  }
  persistNewDraft(t);
  renderControls();
}
$('#draft-project').onchange = event => {const t = selected(); if (!t?.draft) return; const project = state.projects.find(item => item.id === event.target.value); t.project_id = project?.id || ''; t.project_name = project?.name || ''; t._branchUserSet = false; closeBranchPicker(); applyProjectBranchPreference(t, t.project_id); persistNewDraft(t); renderControls(); void loadProjectBranches(t.project_id);};
$$('#draft-branch-toggle .pill').forEach(btn => {
  btn.onclick = event => {
    if (state.sending) return;
    const slot = btn.dataset.branchSlot;
    if (slot === 'custom' && event.target.closest('[data-branch-picker-trigger]')) {
      if (state.branchPickerOpen) closeBranchPicker(); else openBranchPicker();
      return;
    }
    setDraftBranchSlot(slot, {allowPicker:true});
  };
});
$('#draft-branch-toggle').onkeydown = event => {
  if (!['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown'].includes(event.key)) return;
  event.preventDefault();
  const pills = Array.from($$('#draft-branch-toggle .pill'));
  const currentIdx = pills.findIndex(p => p.classList.contains('active'));
  const dir = (event.key === 'ArrowRight' || event.key === 'ArrowDown') ? 1 : -1;
  const nextIdx = (currentIdx + dir + pills.length) % pills.length;
  pills[nextIdx].focus();
  const slot = pills[nextIdx].dataset.branchSlot;
  if (slot === 'custom' && !projectBranchPref(selected()?.project_id).custom_branch) {
    openBranchPicker();
  } else {
    setDraftBranchSlot(slot, {allowPicker:false});
  }
};
$('#draft-branch-change').onclick = () => {if (state.branchPickerOpen) closeBranchPicker(); else openBranchPicker();};
$('#draft-branch-search').oninput = event => {state.branchPickerQuery = event.target.value; renderBranchPicker();};
$('#draft-branch-search').onkeydown = event => {
  if (event.key === 'Escape') {event.preventDefault(); closeBranchPicker(); return;}
  if (event.key === 'Enter') {
    event.preventDefault();
    const first = $('#draft-branch-picker-list .draft-branch-option');
    if (first) selectCustomBranch(first.dataset.branchOption);
  }
};
$('#draft-branch-picker-list').onclick = event => {
  const option = event.target.closest('[data-branch-option]');
  if (option) selectCustomBranch(option.dataset.branchOption);
};
$('#draft-branch-clear').onclick = () => {
  const t = selected();
  if (!t?.draft || !t.project_id || state.sending || t.createRequestId) return;
  closeBranchPicker();
  t.branch_mode = 'worktree';
  t.branch = null;
  t._branchUserSet = true;
  persistNewDraft(t);
  void saveProjectBranchPreference(t.project_id, {mode:'worktree', customBranch:null});
  renderControls();
};
$('#draft-agent').onchange = event => { setDraftAgent(event.target.value); };
$$('#draft-agent-toggle .pill').forEach(btn => {
  btn.onclick = () => { if (!state.sending) setDraftAgent(btn.dataset.agent); };
});
$('#draft-agent-toggle').onkeydown = event => {
  if (!['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown'].includes(event.key)) return;
  event.preventDefault();
  const pills = Array.from($$('#draft-agent-toggle .pill'));
  const currentIdx = pills.findIndex(p => p.classList.contains('active'));
  const dir = (event.key === 'ArrowRight' || event.key === 'ArrowDown') ? 1 : -1;
  const nextIdx = (currentIdx + dir + pills.length) % pills.length;
  pills[nextIdx].focus();
  setDraftAgent(pills[nextIdx].dataset.agent);
};
$('#draft-access').onchange = event => {const t = selected(); if (!t?.draft) return; setDraftAccess(t, event.target.value); persistNewDraft(t); renderControls();};
$('#draft-model').onchange = event => {const t = selected(); if (!t?.draft) return; t.model = event.target.value.trim() || null; persistNewDraft(t); renderControls();};
$('#draft-model').oninput = event => {const t = selected(); if (!t?.draft) return; t.model = event.target.value.trim() || null; persistNewDraft(t); renderControls();};
$('#rename-form').onsubmit = async event => {event.preventDefault(); const button = event.target.querySelector('[type=submit]'); button.disabled = true; try {const id = $('#rename-dialog').dataset.thread, value = $('#rename-input').value.trim(); if (state.draft?.id === id) {if (!value || value.length > 120) {$('#rename-error').textContent = 'Thread name must contain 1–120 characters'; return;} await renameConversation(value);} else merge(await api(`/api/conversations/${encodeURIComponent(id)}/rename`,{title:value})); $('#rename-dialog').close();} catch(e) {$('#rename-error').textContent = e.message;} finally {button.disabled = false;}};
$('#move-form').onsubmit = async event => {event.preventDefault(); const button = $('#move-submit'); button.disabled = true; try {const id = $('#move-dialog').dataset.thread; const result = await api(`/api/conversations/${encodeURIComponent(id)}/move`,{projectId:$('#move-project').value}); merge(result); $('#move-dialog').close(); notify(`Moved to ${result.project_name}`);} catch(e) {$('#move-error').textContent = e.message;} finally {button.disabled = false;}};
const voiceState = {recording:false,transcribing:false,finishing:false,mediaRecorder:null,stream:null,chunks:[],segments:[],options:{},timer:0,recover:null};
const VOICE_SEGMENT_MS = 20000;
const voiceAuthError = error => /api key|unauthorized|401/i.test(error?.message || '');
function renderVoiceControls() {
  const btn = $('#mic'); if (!btn) return;
  if (voiceState.recording) {
    btn.classList.add('recording'); btn.classList.remove('transcribing');
    btn.title = 'Stop recording (listening…)'; btn.setAttribute('aria-label', 'Stop recording');
  } else if (voiceState.transcribing) {
    btn.classList.remove('recording'); btn.classList.add('transcribing');
    btn.title = 'Transcribing voice with Groq…'; btn.setAttribute('aria-label', 'Transcribing speech');
  } else {
    btn.classList.remove('recording'); btn.classList.remove('transcribing');
    btn.title = 'Voice input (Groq Whisper Turbo)'; btn.setAttribute('aria-label', 'Voice input');
  }
}
function showGroqKeyModal(message = '') {
  const dialog = $('#groq-key-dialog'); if (!dialog) return;
  const input = $('#groq-key-input'), error = $('#groq-key-error'), clearBtn = $('#groq-key-clear');
  const existing = stored('groq_api_key');
  input.value = existing || ''; error.textContent = message || '';
  if (clearBtn) clearBtn.hidden = !existing;
  dialog.showModal();
}
function voiceRecorderOptions() {
  if (!window.MediaRecorder) return {};
  for (const type of ['audio/webm;codecs=opus','audio/webm','audio/mp4','audio/aac','audio/ogg']) {
    if (MediaRecorder.isTypeSupported(type)) return {mimeType:type};
  }
  return {};
}
// One long upload can exceed what Groq accepts for a single request and returns HTTP 500.
// Recording rotates the MediaRecorder so every segment is a complete, small audio file.
function beginVoiceSegment() {
  if (!voiceState.stream) return;
  voiceState.chunks = [];
  try {voiceState.mediaRecorder = new MediaRecorder(voiceState.stream, voiceState.options);}
  catch {voiceState.mediaRecorder = new MediaRecorder(voiceState.stream);}
  const recorder = voiceState.mediaRecorder;
  recorder.ondataavailable = event => {if (event.data && event.data.size > 0) voiceState.chunks.push(event.data);};
  recorder.onstop = () => collectVoiceSegment(recorder);
  recorder.start();
  if (voiceState.timer) clearTimeout(voiceState.timer);
  voiceState.timer = setTimeout(rotateVoiceSegment, VOICE_SEGMENT_MS);
}
function rotateVoiceSegment() {
  voiceState.timer = 0;
  const recorder = voiceState.mediaRecorder;
  if (!voiceState.recording || !recorder || recorder.state === 'inactive') return;
  try {recorder.stop();} catch {}
}
function collectVoiceSegment(recorder) {
  const mimeType = recorder.mimeType || voiceState.options.mimeType || 'audio/webm';
  const blob = new Blob(voiceState.chunks, {type:mimeType});
  voiceState.chunks = [];
  if (blob.size >= 500) voiceState.segments.push(blob);
  if (voiceState.recording) beginVoiceSegment();
  else void finishVoiceRecording();
}
async function startVoiceRecording() {
  const localKey = stored('groq_api_key');
  let serverConfig = null;
  try {serverConfig = await fetch('/api/transcribe/config').then(r => r.json());} catch {}
  if (!localKey && !serverConfig?.configured) {
    showGroqKeyModal('Enter your Groq API key to enable voice input:');
    return;
  }
  if (!navigator.mediaDevices?.getUserMedia) {notify('Voice recording is not supported in this browser.'); return;}
  try {voiceState.stream = await navigator.mediaDevices.getUserMedia({audio:true});}
  catch {notify('Microphone permission denied or unavailable.'); return;}
  voiceState.segments = [];
  voiceState.options = voiceRecorderOptions();
  try {beginVoiceSegment();}
  catch {
    voiceState.stream.getTracks().forEach(track => track.stop()); voiceState.stream = null;
    notify('Could not start recording in this browser.'); return;
  }
  voiceState.recording = true;
  renderVoiceControls();
}
function stopVoiceRecording() {
  if (!voiceState.recording) return;
  voiceState.recording = false;
  renderVoiceControls();
  if (voiceState.timer) {clearTimeout(voiceState.timer); voiceState.timer = 0;}
  const recorder = voiceState.mediaRecorder;
  if (recorder && recorder.state === 'recording') {try {recorder.stop();} catch {void finishVoiceRecording();}}
}
async function toggleVoiceRecording() {
  if (voiceState.transcribing) return;
  if (voiceState.recording) stopVoiceRecording();
  else await startVoiceRecording();
}
async function finishVoiceRecording() {
  if (voiceState.finishing) return;
  voiceState.finishing = true;
  try {
    const stream = voiceState.stream;
    if (stream) {stream.getTracks().forEach(track => track.stop()); voiceState.stream = null;}
    voiceState.mediaRecorder = null;
    if (voiceState.timer) {clearTimeout(voiceState.timer); voiceState.timer = 0;}
    const segments = voiceState.segments;
    voiceState.segments = [];
    voiceState.options = {};
    const total = segments.reduce((size, blob) => size + blob.size, 0);
    if (!segments.length || total < 500) {notify('Recording was too short. Speak and tap again to stop.'); return;}
    await transcribeVoiceSegments(segments);
  } finally {
    voiceState.finishing = false;
  }
}
async function transcribeVoiceSegment(blob) {
  const base64Data = await new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onloadend = () => resolve(reader.result);
    reader.onerror = () => reject(new Error('Could not read the recorded audio.'));
    reader.readAsDataURL(blob);
  });
  const localKey = stored('groq_api_key');
  const res = await api('/api/transcribe', {
    audio: base64Data,
    mime_type: blob.type || 'audio/webm',
    model: 'whisper-large-v3-turbo',
    groq_api_key: localKey || undefined,
  });
  return (res.text || '').trim();
}
function appendVoiceTranscript(text) {
  if (!text) return;
  const input = $('#message-input'), current = input.value;
  input.value = current ? (current.endsWith(' ') || current.endsWith('\n') ? current + text : current + ' ' + text) : text;
  if (state.selected && !state.draft) save(`draft:${state.selected}`, input.value);
  resizeInput(); renderCommandMenu(); renderControls(); input.focus();
}
function downloadBlob(blob, filename) {
  const url = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url; link.download = filename;
  document.body.appendChild(link); link.click(); link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 10000);
}
function downloadVoiceSegments(segments) {
  const stamp = new Date().toISOString().replace(/[:.]/g, '-');
  segments.forEach((blob, index) => {
    const ext = (blob.type.split('/')[1] || 'webm').split(';')[0];
    const suffix = segments.length > 1 ? `-${index + 1}` : '';
    downloadBlob(blob, `agent-hub-voice-${stamp}${suffix}.${ext}`);
  });
}
// Keep the recorded audio in memory so a failed transcription can be retried or saved,
// instead of the recording being lost with the error.
function preserveVoice(segments, pending, message) {
  voiceState.recover = {segments, pending};
  const noun = pending.length === 1 ? 'part' : 'parts';
  showRetry(
    `${message} ${pending.length} ${noun} kept — retry or download.`,
    () => void retryVoiceTranscription(),
    {label:'Download audio', segments},
  );
}
async function transcribeVoiceSegments(segments, pending) {
  voiceState.transcribing = true; renderVoiceControls();
  const statusEl = $('#turn-status'), prevStatus = statusEl.textContent;
  const indexes = pending || segments.map((_, index) => index);
  const failed = [];
  const parts = [];
  let transient = false;
  try {
    for (let step = 0; step < indexes.length; step++) {
      statusEl.textContent = indexes.length > 1
        ? `Transcribing voice with Groq Whisper… (part ${step + 1}/${indexes.length})`
        : 'Transcribing voice with Groq Whisper…';
      // The server owns the retry policy (it rides out Groq's transient 5xx windows and honors
      // Retry-After). Retrying here as well multiplied one failure into 16 requests, which by
      // itself exhausted Groq's 20 requests/minute budget and turned a blip into a hard failure.
      try {parts.push(await transcribeVoiceSegment(segments[indexes[step]]));}
      catch (error) {
        if (voiceAuthError(error)) {
          preserveVoice(segments, indexes.slice(step), 'Voice input needs a valid Groq API key.');
          showGroqKeyModal('Invalid or missing Groq API key. Please check and re-enter:');
          return;
        }
        if (error.status === 503) transient = true;
        failed.push(indexes[step]);
      }
    }
    if (parts.length) appendVoiceTranscript(parts.join(' '));
    if (failed.length) {
      const done = `Transcribed ${segments.length - failed.length} of ${segments.length} audio parts.`;
      preserveVoice(segments, failed, transient ? `Groq was temporarily unavailable. ${done}` : done);
    } else if (!parts.length) notify('No speech detected.');
  } finally {
    voiceState.transcribing = false; renderVoiceControls();
    if (statusEl.textContent.startsWith('Transcribing voice')) statusEl.textContent = prevStatus;
  }
}
async function retryVoiceTranscription() {
  const recover = voiceState.recover;
  if (!recover || voiceState.transcribing) return;
  voiceState.recover = null;
  clearRetry();
  await transcribeVoiceSegments(recover.segments, recover.pending);
}
if ($('#mic')) {
  $('#mic').onclick = () => void toggleVoiceRecording();
  $('#mic').oncontextmenu = e => {e.preventDefault(); showGroqKeyModal();};
}
if ($('#retry-download')) $('#retry-download').onclick = () => {const download = state.retry?.download; if (download) downloadVoiceSegments(download.segments);};

if ($('#groq-key-form')) {
  $('#groq-key-form').onsubmit = async event => {
    event.preventDefault();
    const key = $('#groq-key-input').value.trim();
    if (!key) return;
    save('groq_api_key', key);
    try {await api('/api/transcribe/config', {api_key:key});} catch {}
    $('#groq-key-dialog').close();
    notify('Groq API key saved!');
  };
}
if ($('#groq-key-clear')) {
  $('#groq-key-clear').onclick = async () => {
    save('groq_api_key', null);
    $('#groq-key-input').value = '';
    try {await api('/api/transcribe/config', {clear:true});} catch {}
    $('#groq-key-dialog').close();
    notify('Groq API key cleared');
  };
}
// --- Image attachments ---------------------------------------------------------------------
// A picked photo is stored in the project (assets/upload), previewed above the composer, and
// described by a vision sub-agent before it is sent. The description plus the stored path is
// what the agent receives: codex has a native image flag, cmd and agy do not, and a described
// path is the one form that reaches all three.
function attachmentsFor(id) {
  return (state.attachments.get(id) || []).filter(attachment => attachment.status !== 'error' && attachment.path);
}
function attachmentsBusy(id) {return (state.attachments.get(id) || []).some(attachment => attachment.status === 'analyzing');}
function attachmentsReady(id) {return attachmentsFor(id).length > 0;}
function canSubmit(t) {return Boolean($('#message-input').value.trim()) || attachmentsReady(t && t.id);}
function clearAttachments(id) {state.attachments.delete(id); renderAttachments();}
function composeWithAttachments(text, list) {
  if (!list.length) return text;
  const blocks = list.map(attachment => [
    `[Image attached: ${attachment.path}]`,
    attachment.description || '(no description was produced; read the file if you need to see it)',
  ].join('\n'));
  return `${blocks.join('\n\n')}\n\n${text}`.trim();
}
function renderAttachments() {
  const bar = $('#attachments'); if (!bar) return;
  const t = selected(), id = t && t.id;
  const list = (id && state.attachments.get(id)) || [];
  const html = list.map(attachment => {
    const label = attachment.status === 'uploading' ? 'Uploading…'
      : attachment.status === 'analyzing' ? 'Describing image…'
      : attachment.status === 'error' ? (attachment.error || 'Image unavailable')
      : attachment.description ? 'Described' : 'Attached';
    const thumb = attachment.url ? `<img src="${esc(attachment.url)}" alt="">` : '';
    return `<span class="attachment ${esc(attachment.status)}" data-attachment="${esc(attachment.id)}">`
      + thumb
      + `<span class="attachment-text"><strong>${esc(attachment.file)}</strong><small>${esc(label)}</small></span>`
      + `<button type="button" class="attachment-remove" data-remove="${esc(attachment.id)}" aria-label="Remove image" title="Remove image">×</button>`
      + '</span>';
  }).join('');
  bar.hidden = !list.length;
  if (bar.dataset.signature === html) return;
  bar.dataset.signature = html;
  bar.innerHTML = html;
  bar.querySelectorAll('[data-remove]').forEach(button => {
    button.onclick = () => {
      const current = state.attachments.get(id) || [];
      const index = current.findIndex(attachment => attachment.id === button.dataset.remove);
      if (index >= 0) current.splice(index, 1);
      renderAttachments(); renderControls();
    };
  });
}
const readFileAsDataURL = file => new Promise((resolve, reject) => {
  const reader = new FileReader();
  reader.onloadend = () => resolve(reader.result);
  reader.onerror = () => reject(new Error('Could not read the selected image.'));
  reader.readAsDataURL(file);
});
async function analyzeAttachment(attachment) {
  const t = selected(); if (!t || !attachment.path) return;
  try {
    const result = await api('/api/vision', {projectId:attachment.projectId, path:attachment.path});
    attachment.description = String(result.text || '').trim();
    attachment.model = result.model || null;
    attachment.status = 'ready';
  } catch (error) {
    // The file is already stored, so a failed description costs the agent the words, not the
    // attachment: the path still goes with the message.
    attachment.status = 'ready';
    attachment.description = '';
    notify(`${error.message || 'Image analysis failed'} — sending the path only.`);
  }
  renderAttachments(); renderControls();
}
async function addImageFiles(files) {
  const t = selected();
  if (!t) return;
  if (!t.project_id) {notify('Choose a project before attaching an image.'); return;}
  const list = state.attachments.get(t.id) || [];
  if (!state.attachments.has(t.id)) state.attachments.set(t.id, list);
  for (const file of files) {
    const attachment = {
      id:`img-${Date.now()}-${Math.random().toString(36).slice(2,8)}`,
      file:file.name || 'image', projectId:t.project_id,
      status:'uploading', url:'', path:'', description:'', error:'',
    };
    list.push(attachment); renderAttachments(); renderControls();
    try {
      const dataUrl = await readFileAsDataURL(file);
      const stored = await api('/api/uploads', {projectId:t.project_id, name:attachment.file, mime:file.type || '', data:dataUrl});
      attachment.url = stored.url; attachment.path = stored.path; attachment.status = 'analyzing';
      renderAttachments(); renderControls();
      await analyzeAttachment(attachment);
    } catch (error) {
      attachment.status = 'error'; attachment.error = error.message || 'The image could not be attached';
      renderAttachments(); renderControls();
      notify(attachment.error);
    }
  }
}
if ($('#attach') && $('#image-input')) {
  $('#attach').onclick = () => {$('#image-input').value = ''; $('#image-input').click();};
  $('#image-input').onchange = event => {
    const files = [...(event.target.files || [])];
    if (files.length) void addImageFiles(files);
    event.target.value = '';
  };
}

$('#composer').onsubmit = event => {event.preventDefault(); const prompt = $('#message-input').value.trim(); void (prompt.startsWith('/') ? runCommand(prompt) : sendMessage());};
$('#message-input').oninput = () => {if (state.draft) persistNewDraft(state.draft); else if (state.selected) save(`draft:${state.selected}`,$('#message-input').value); updateComposerState();};
$('#message-input').onkeydown = event => {
  if (event.key === 'Escape' && !$('#command-menu').hidden) {event.preventDefault(); $('#command-menu').hidden = true; return;}
  if (event.key === 'ArrowDown' && !$('#command-menu').hidden) {event.preventDefault(); $('#command-menu button')?.focus(); return;}
  if (event.key === 'Enter' && !event.shiftKey && !event.isComposing && matchMedia('(pointer:fine)').matches) {
    event.preventDefault(); const prompt = $('#message-input').value.trim();
    const commandName = prompt.split(/\s+/, 1)[0].toLowerCase();
    if (prompt === '/' || (prompt.startsWith('/') && !codexCommands.some(([name]) => name === commandName))) {$('#command-menu button')?.click(); return;}
    if (!$('#send').disabled && !$('#send').hidden) void (prompt.startsWith('/') ? runCommand(prompt) : sendMessage());
  }
};
$('#stop').onclick = () => void action('stop');
$('#install-app').onclick = async () => {
  if (!deferredInstallPrompt || standalone()) return;
  const event = deferredInstallPrompt; deferredInstallPrompt = null; renderInstallAction();
  try {await event.prompt(); await event.userChoice;} catch {}
};
async function openManagement() {
  const button = $('#open-management');
  if (!button || button.disabled) return;
  button.disabled = true;
  notify('Opening Management Hub…');
  try {
    const data = await api('/api/management/ensure', {});
    if (!data?.url) throw new Error('Management Hub did not report a URL');
    location.href = data.url;
  } catch (error) {
    button.disabled = false;
    notify(error.message);
  }
}
$('#open-management').onclick = () => void openManagement();
$('#search').oninput = event => {state.query = event.target.value.trim().toLowerCase(); renderProjects();};
$('#archive-filter').onclick = () => {state.archived = !state.archived; state.expanded.clear(); state.loadedMore.clear(); renderProjects(); renderControls();};
const sortFilter = $('#sort-filter'); if (sortFilter) sortFilter.onclick = () => {state.sort = state.sort === 'tasks' ? 'alpha' : 'tasks'; renderProjects();};
$('#retry-list').onclick = () => void loadList(true);
$('#latest').onclick = scrollBottom;

let switcherReturnFocus = null, switcherSearchTimer = null, switcherSearchToken = 0, switcherHistoryResults = [], switcherSearching = false, switcherSearchError = '';
const switcherViews = [['conversation','Conversation'],['terminal','Terminal'],['preview','Preview'],['git','Git']];
function switcherProjectOptions() {
  const select = $('#switcher-project'), current = select.value;
  select.innerHTML = '<option value="">All projects</option>' + state.projects.map(project => `<option value="${esc(project.id)}">${esc(project.name)}</option>`).join('');
  if (state.projects.some(project => project.id === current)) select.value = current;
}
function switcherLocalResults() {
  const query = $('#switcher-query').value.trim().toLowerCase(), scope = $('#switcher-project').value;
  const projects = state.projects.filter(project => (!scope || project.id === scope) && (!query || project.name.toLowerCase().includes(query))).slice(0,8).map(project => ({action:'project',id:project.id,label:project.name,meta:'Open project',type:'Project'}));
  const threads = [...state.threads].filter(thread => (!scope || thread.project_id === scope) && (!query || thread.title.toLowerCase().includes(query) || (thread.project_name || '').toLowerCase().includes(query))).sort((a,b) => (Date.parse(b.updated_at || '') || 0) - (Date.parse(a.updated_at || '') || 0)).slice(0,8).map(thread => ({action:'thread',id:thread.id,label:thread.title || 'Untitled conversation',meta:`${thread.project_name || 'Project'} · ${agents[thread.agent] || thread.agent}`,type:'Conversation'}));
  const views = [['inbox','Needs you']].map(([action,label]) => ({action,label,meta:'Cross-project attention',type:'View'}));
  if (selected() && !selected().draft) for (const [view,label] of switcherViews) views.push({action:'view',view,label,meta:`Current conversation · ${state.tab === view ? 'Open' : 'Switch view'}`,type:'View'});
  return {projects,threads,views:views.filter(item => !query || `${item.label} ${item.meta}`.toLowerCase().includes(query))};
}
function switcherItemMarkup(item) {
  const attrs = `data-switcher-action="${esc(item.action)}"${item.id ? ` data-switcher-id="${esc(item.id)}"` : ''}${item.view ? ` data-switcher-view="${esc(item.view)}"` : ''}${item.messageId ? ` data-message-id="${esc(item.messageId)}"` : ''}${item.checkpoint ? ' data-checkpoint="1"' : ''}`;
  return `<button type="button" class="switcher-result" ${attrs}><span class="switcher-result-main">${esc(item.label)}</span><span class="switcher-result-type">${esc(item.type || 'Conversation')}</span><span class="switcher-result-meta">${esc(item.meta || '')}</span>${item.snippet ? `<span class="switcher-result-snippet">${esc(item.snippet)}</span>` : ''}</button>`;
}
function switcherGroup(label, items) {return items.length ? `<div class="switcher-group">${esc(label)}</div>${items.map(switcherItemMarkup).join('')}` : '';}
function renderSwitcher() {
  const query = $('#switcher-query').value.trim(), local = switcherLocalResults();
  const result = switcherGroup('Projects', local.projects) + switcherGroup('Conversations', local.threads) + switcherGroup('Views', local.views) + switcherGroup('Message history', switcherHistoryResults);
  $('#switcher-results').innerHTML = result || '<p class="empty">No matching projects, conversations, or messages.</p>';
  $('#switcher-status').textContent = switcherSearching ? 'Searching conversation history…' : switcherSearchError ? `History search unavailable: ${switcherSearchError}` : query.length >= 2 ? 'Project and conversation names plus message history.' : 'Type to search names and message history, or choose a recent item.';
}
function searchSwitcherHistory() {
  clearTimeout(switcherSearchTimer);
  const token = ++switcherSearchToken, query = $('#switcher-query').value.trim(), projectId = $('#switcher-project').value;
  switcherHistoryResults = []; switcherSearchError = '';
  if (query.length < 2) {switcherSearching = false; renderSwitcher(); return;}
  switcherSearching = true; renderSwitcher();
  switcherSearchTimer = setTimeout(async () => {
    const params = new URLSearchParams({q:query,limit:'20'}); if (projectId) params.set('projectId',projectId);
    try {
      const data = await api(`/api/conversations/search?${params}`);
      if (token !== switcherSearchToken || !$('#switcher-dialog').open) return;
      switcherHistoryResults = (data.results || []).map(result => ({action:'thread',id:result.task_id,label:result.title || 'Untitled conversation',meta:`${result.project_name || 'Project'} · ${result.role || result.source || 'Message'}`,type:'History',snippet:result.snippet,messageId:result.message_id,checkpoint:result.source === 'checkpoint' && !result.message_id}));
    } catch (error) {if (token !== switcherSearchToken) return; switcherSearchError = error.message || 'Request failed';}
    switcherSearching = false; renderSwitcher();
  },160);
}
function openSwitcher() {
  const dialog = $('#switcher-dialog'); if (!dialog || dialog.open) return;
  switcherReturnFocus = document.activeElement; switcherProjectOptions(); switcherHistoryResults = []; switcherSearchError = ''; $('#switcher-query').value = '';
  dialog.showModal(); renderSwitcher(); $('#switcher-query').focus();
}
function closeSwitcher() {if ($('#switcher-dialog').open) $('#switcher-dialog').close();}
function focusThreadView(view) {
  const panel = $('#tab-' + view); if (!panel) return; panel.tabIndex = -1; panel.focus();
}
async function activateSwitcher(button) {
  const action = button.dataset.switcherAction, id = button.dataset.switcherId, view = button.dataset.switcherView;
  const target = {messageId:Number(button.dataset.messageId) || null,checkpoint:button.dataset.checkpoint === '1',view};
  closeSwitcher();
  if (action === 'project') {
    state.query = ''; state.archived = false; state.expanded = new Set([id]);
    home(); requestAnimationFrame(() => {const card = $(`#dashboard-projects [data-project="${CSS.escape(id)}"]`); card?.scrollIntoView({block:'nearest'}); card?.querySelector('.project-new')?.focus({preventScroll:true});});
  } else if (action === 'inbox') {location.hash = '#inbox';}
  else if (action === 'thread') {await openThread(id,true,target); if (!target.view && !target.messageId && !target.checkpoint) requestAnimationFrame(() => $('#message-input').focus());}
  else if (action === 'view') {setTab(view); requestAnimationFrame(() => focusThreadView(view));}
}
$('#open-switcher').onclick = openSwitcher;
$('#open-switcher').title = 'Search and switch · Ctrl/⌘K';
$('#switcher-query').oninput = searchSwitcherHistory;
$('#switcher-project').onchange = searchSwitcherHistory;
$('#switcher-dialog').addEventListener('close', () => {clearTimeout(switcherSearchTimer); switcherSearchToken++; if (switcherReturnFocus?.isConnected && !switcherReturnFocus.closest('[hidden]')) switcherReturnFocus.focus(); switcherReturnFocus = null;});
$('#switcher-results').addEventListener('click', event => {const button = event.target.closest('[data-switcher-action]'); if (button) void activateSwitcher(button);});
$('#switcher-query').onkeydown = event => {
  if (event.key === 'ArrowDown') {const first = $('#switcher-results .switcher-result'); if (first) {event.preventDefault(); first.focus();}}
  if (event.key === 'Enter') {const first = $('#switcher-results .switcher-result'); if (first) {event.preventDefault(); first.click();}}
};
$('#switcher-results').onkeydown = event => {
  if (!['ArrowDown','ArrowUp'].includes(event.key)) return;
  const buttons = [...$('#switcher-results').querySelectorAll('.switcher-result')], index = buttons.indexOf(document.activeElement);
  const next = buttons[index + (event.key === 'ArrowDown' ? 1 : -1)]; if (next) {event.preventDefault(); next.focus();}
};
$('#topbar-inbox').onclick = () => {location.hash = '#inbox';};
$('#messages-scroll').onscroll = () => {clearHoldTimer(); $('#latest').hidden = nearBottom();};
let holdTimer = null, holdStartX = 0, holdStartY = 0;
function clearHoldTimer() { if (holdTimer) { clearTimeout(holdTimer); holdTimer = null; } }
document.addEventListener('pointerdown', event => {
  if (event.target.closest('.message-popover')) return;
  const article = event.target.closest('.message.user');
  if (popoverArticle && (!article || article !== popoverArticle)) closeMessagePopover();
  if (!article) return;
  if (event.pointerType === 'mouse' && event.button !== 0) return;
  clearHoldTimer();
  holdStartX = event.clientX;
  holdStartY = event.clientY;
  holdTimer = setTimeout(() => {
    holdTimer = null;
    try { window.getSelection()?.removeAllRanges(); } catch {}
    try { navigator.vibrate?.(25); } catch {}
    showMessagePopover(article);
  }, 400);
});
document.addEventListener('pointermove', event => {
  if (!holdTimer) return;
  if (Math.hypot(event.clientX - holdStartX, event.clientY - holdStartY) > 8) clearHoldTimer();
});
document.addEventListener('pointerup', clearHoldTimer);
document.addEventListener('pointercancel', clearHoldTimer);
document.addEventListener('contextmenu', event => {
  const article = event.target.closest('.message.user');
  if (article) {
    event.preventDefault();
    clearHoldTimer();
    try { window.getSelection()?.removeAllRanges(); } catch {}
    showMessagePopover(article);
  }
});
window.addEventListener('keydown', event => {
  if ((event.ctrlKey || event.metaKey) && !event.altKey && !event.shiftKey && !event.isComposing && event.key.toLowerCase() === 'k') {
    if (!$('#switcher-dialog').open) {event.preventDefault(); openSwitcher();}
    return;
  }
  if (event.key === 'Escape') {
    if ($('.message-popover')) {
      event.preventDefault();
      closeMessagePopover();
    }
    const usagePop = $('#usage-popover');
    if (usagePop && !usagePop.hidden) {
      event.preventDefault();
      closeUsagePopover();
      return;
    }
    if (state.branchPickerOpen) {
      event.preventDefault();
      closeBranchPicker();
      return;
    }
    if (!document.querySelector('dialog[open]') && state.subagentViewer.subagentId) {
      event.preventDefault();
      closeSubagentViewer();
    }
  }
});
document.addEventListener('click', event => {
  const usagePop = $('#usage-popover');
  if (usagePop && !usagePop.hidden) {
    if (!event.target.closest('#usage-popover') && !event.target.closest('#composer-usage')) {
      closeUsagePopover();
    }
  }
  if (state.branchPickerOpen && !event.target.closest('#draft-branch-field')) {
    closeBranchPicker();
  }
  if (event.target.closest('.message-popover')) return;
  if (popoverArticle && event.target.closest('.message.user') === popoverArticle && Date.now() - popoverOpenTime < 350) return;
  closeMessagePopover();
});
document.addEventListener('toggle', event => {const el = event.target; if (!el.matches?.('.project-group') || !el.isConnected || state.query) return; const id = el.dataset.project; if (el.open) state.expanded.add(id); else state.expanded.delete(id); for (const peer of $$('.project-group')) if (peer !== el && peer.dataset.project === id && peer.open !== el.open) peer.open = el.open;},true);
document.addEventListener('click', async event => {
  const nativeCard = event.target.closest('[data-subagent-native]');
  if (nativeCard) {
    event.preventDefault();
    openSubagentViewer(nativeCard.dataset.subagentNative);
    return;
  }
  const boardBtn = event.target.closest('[data-subagent-board]');
  if (boardBtn) {
    event.preventDefault();
    openSubagentViewer(boardBtn.dataset.subagentBoard);
    return;
  }
  const filterBtn = event.target.closest('[data-subagent-filter]');
  if (filterBtn) {
    event.preventDefault();
    state.subagentViewer.filter = filterBtn.dataset.subagentFilter || 'all';
    renderSubagents();
    return;
  }
  const openSubBtn = event.target.closest('[data-open-subagent]');
  if (openSubBtn) {
    event.preventDefault();
    openSubagentViewer(openSubBtn.dataset.openSubagent);
    return;
  }
  const fileLink = event.target.closest('a.file-link, .file-ref-link');
  if (fileLink) {
    event.preventDefault();
    const filePath = fileLink.dataset.filePath || (fileLink.dataset.fileUrl || fileLink.getAttribute('href') || '').replace(/^file:\/\//, '');
    const lineStart = fileLink.dataset.lineStart ? Number(fileLink.dataset.lineStart) : null;
    const lineEnd = fileLink.dataset.lineEnd ? Number(fileLink.dataset.lineEnd) : null;
    if (window.HubFileViewer?.open) {
      void window.HubFileViewer.open({
        path: filePath,
        rawUrl: fileLink.dataset.fileUrl || '',
        lineStart,
        lineEnd,
        taskId: state.selected && !state.draft ? state.selected : null,
        projectId: selected()?.project_id || null,
      });
    } else {
      const ok = await copyToClipboard(filePath);
      if (ok) notify(`Path copied: ${filePath}`);
    }
    return;
  }
  const button = event.target.closest('button'); if (!button || button.disabled) return;
  if (button.classList.contains('copy-response') || button.closest('.copy-response')) {
    const btn = button.classList.contains('copy-response') ? button : button.closest('.copy-response');
    const article = btn.closest('.message.assistant');
    const text = getUserMessageText(article);
    if (!text) return;
    btn.disabled = true;
    const ok = await copyToClipboard(text);
    if (ok) {
      btn.classList.add('copied');
      btn.innerHTML = `${checkIcon}<span>Copied!</span>`;
      notify('Response copied');
      setTimeout(() => {
        btn.classList.remove('copied');
        btn.innerHTML = `${copyIcon}<span>Copy response</span>`;
        btn.disabled = false;
      }, 1500);
    } else {
      notify('Copy unavailable. Select text to copy.');
      btn.disabled = false;
    }
    return;
  }
  if (button.classList.contains('message-popover-copy')) {
    const article = button.closest('.message.user');
    const text = getUserMessageText(article);
    if (!text) { closeMessagePopover(); return; }
    button.disabled = true;
    const ok = await copyToClipboard(text);
    if (ok) {
      button.innerHTML = `${checkIcon}<span>Copied!</span>`;
      button.classList.add('copied');
      notify('Chat copied');
      setTimeout(closeMessagePopover, 450);
    } else {
      notify('Copy unavailable. Select text to copy.');
      closeMessagePopover();
    }
    return;
  }
  if (button.dataset.tab) {setTab(button.dataset.tab); return;}
  if (button.hasAttribute('data-retry') && state.retry) {const retry = state.retry.retry; clearRetry(); void retry(); return;}
  if (button.dataset.resolveError) {void resolveThreadError(button.dataset.resolveError); return;}
  if (button.dataset.terminalResume !== undefined) {void resumeTerminal(); return;}
  if (button.dataset.terminalReconnect !== undefined) {clearTimeout(state.terminal.reconnectTimer); state.terminal.reconnectTimer = null; state.terminal.reconnectAttempts = 0; if (selected()?.terminal_live) connectTerminal(); else void resumeTerminal(); return;}
  if (button.dataset.terminalInput) {sendTerminalInput(terminalKeys(button.dataset.terminalInput)); return;}
  if (button.dataset.promptChoice !== undefined) {void answerPrompt(Number(button.dataset.promptChoice)); return;}
  if (button.dataset.promptDismiss !== undefined) {void dismissThreadPrompt(state.selected, button.dataset.promptDismiss || null); return;}
  if (button.dataset.promptTerminal !== undefined) {setTab('terminal'); if (selected()?.terminal_live) connectTerminal(); return;}
  if (button.dataset.handoff) {void openThread(button.dataset.threadId,true,{checkpoint:button.dataset.handoff === 'checkpoint',view:button.dataset.handoff === 'checkpoint' ? undefined : button.dataset.handoff}); return;}
  if (button.dataset.queueAction) {void queueAction(button.dataset.queueAction, Number(button.dataset.queueId)); return;}
  if (button.dataset.terminalControl !== undefined) {state.terminal.ctrl = !state.terminal.ctrl; renderTerminal(); return;}
  if (button.dataset.gitAction === 'refresh') {void loadGit(); return;}
  if (button.dataset.gitAction === 'close-diff') {state.git.diff = null; state.git.path = null; renderGit(); return;}
  if (button.dataset.gitIndex !== undefined) {const file = state.git.data?.files?.[Number(button.dataset.gitIndex)]; if (file?.path) void loadGitDiff(file.path, button.dataset.gitStaged === '1'); return;}
  if (button.dataset.gitPath) {void loadGitDiff(button.dataset.gitPath, button.dataset.gitStaged === '1'); return;}
  if (button.dataset.draftDiscard !== undefined) {if (state.draft) {save(NEW_DRAFT_KEY, null); save(`request:${state.draft.id}:create`, null); clearAttachments(state.draft.id);} home(); return;}
  if (button.dataset.newProject) {event.preventDefault(); event.stopPropagation(); newChat(button.dataset.newProject); return;}
  if (button.dataset.loadMore !== undefined) {
    event.preventDefault();
    event.stopPropagation();
    const id = button.dataset.loadMore, scope = button.closest('#nav-projects, #dashboard-projects')?.id || 'dashboard-projects', collapsing = state.loadedMore.has(id);
    if (collapsing) state.loadedMore.delete(id);
    else {state.loadedMore.add(id); state.expanded.add(id); state.revealProject = id;}
    renderProjects();
    state.revealProject = null;
    if (collapsing) $(`#${scope} [data-project="${CSS.escape(id)}"]`)?.scrollIntoView({block:'nearest'});
    return;
  }
  if (button.dataset.model) {
    const model = button.dataset.model;
    $('#message-input').value = '/model ' + model;
    void setModel(model);
    return;
  }
  if (button.dataset.reasoning) {
    $('#message-input').value = '/reasoning ' + button.dataset.reasoning;
    void setReasoning(button.dataset.reasoning);
    return;
  }
  if (button.dataset.command) {
    const command = button.dataset.command;
    if (command === '/model') {
      $('#message-input').value = '/model'; $('#message-input').focus(); renderCommandMenu(); void loadModels(); return;
    }
    if (command === '/fast') {void setFast('toggle'); return;}
    $('#message-input').value = command; $('#message-input').focus(); renderCommandMenu(); return;
  }
  if (button.dataset.devAction) {event.preventDefault(); void devAction(button.dataset.devAction); return;}
  if (button.hasAttribute('data-home')) home();
  if (button.hasAttribute('data-new')) { $('#thread-actions')?.removeAttribute('open'); newChat(); }
  if (button.hasAttribute('data-close')) button.closest('dialog').close();
  if (button.dataset.threadArchive) {event.preventDefault(); event.stopPropagation(); void rowAction(button.dataset.threadArchive,'archive'); return;}
  if (button.dataset.threadRestore) {event.preventDefault(); event.stopPropagation(); void rowAction(button.dataset.threadRestore,'restore'); return;}
  if (button.dataset.thread) void openThread(button.dataset.thread);
  if (button.dataset.action) void action(button.dataset.action);
  if (button.id === 'toggle-subagents' || button.id === 'subagent-panel-close' || button.id === 'subagent-viewer-list') {toggleSubagentsPanel(); return;}
  if (button.id === 'subagent-viewer-close') {closeSubagentViewer(); return;}
  if (button.id === 'subagent-viewer-expand') {toggleSubagentViewerExpand(); return;}
  if (button.id === 'subagent-viewer-refresh') {if (state.subagentViewer.parentId && state.subagentViewer.subagentId) void loadSubagentThread(state.subagentViewer.parentId, state.subagentViewer.subagentId); return;}
  if (button.id === 'retry-thread') void openThread(state.selected,false);
  if (button.classList.contains('copy-code') || button.closest('.copy-code')) {
    const btn = button.classList.contains('copy-code') ? button : button.closest('.copy-code');
    const codeEl = btn.closest('.code-block')?.querySelector('code');
    const text = codeEl?.textContent || '';
    const ok = await copyToClipboard(text);
    if (ok) {
      btn.classList.add('copied');
      btn.innerHTML = `${checkIcon}<span class="copy-code-text">Copied!</span>`;
      notify('Code copied');
      setTimeout(() => {
        btn.classList.remove('copied');
        btn.innerHTML = `${copyIcon}<span class="copy-code-text">Copy code</span>`;
      }, 1500);
    } else {
      notify('Copy unavailable. Select code to copy.');
    }
    return;
  }
});
function route() {
  if (location.href === lastRoutedHref) return;
  lastRoutedHref = location.href;
  if (location.hash === '#inbox') {home(false); window.HubInbox?.open(false); return;}
  if (location.hash === '#draft') {openDraft(null,false); return;}
  const match = location.hash.match(/^#task=([^&]+)(?:&(.*))?$/);
  if (match) {
    try {
      const params = new URLSearchParams(match[2] || ''), message = Number(params.get('message'));
      void openThread(decodeURIComponent(match[1]),false,{messageId:Number.isSafeInteger(message) && message > 0 ? message : null,checkpoint:params.get('checkpoint') === '1',view:params.get('view'),subagent:params.get('subagent') || null});
    } catch {home(false);}
  } else home(false);
}
window.addEventListener('popstate',route);
window.addEventListener('hashchange',route);
window.addEventListener('online',() => {void loadList(true); if (state.selected && !state.draft) {connectEvents(state.selected); if (state.tab === 'terminal' && selected()?.terminal_live && !state.terminal.ws && !state.terminal.reconnectTimer) connectTerminal(state.selected);}});
let hiddenAt = 0;
document.addEventListener('visibilitychange',() => {
  // A backgrounded phone must not keep an event stream open: the server would hold a thread
  // and its read loop for a tab nobody is looking at. Cursors live in state, so returning
  // reconnects from exactly where the reader left off rather than replaying the thread.
  if (document.hidden) {
    hiddenAt = Date.now();
    disconnect();
    clearTimeout(state.terminal.reconnectTimer);
    state.terminal.reconnectTimer = null;
    return;
  }
  const hiddenMs = hiddenAt ? Date.now() - hiddenAt : 0;
  hiddenAt = 0;
  void loadList(true);
  if (state.selected && !state.draft) {
    connectEvents(state.selected);
    if (state.tab === 'terminal') {
      const ws = state.terminal.ws;
      const stale = hiddenMs > 15000 || !ws || ws.readyState !== WebSocket.OPEN;
      if (ws && stale) {
        ws.onclose = null; ws.onerror = null;
        try {ws.close();} catch {}
        state.terminal.ws = null;
        state.terminal.lastResize = null;
        clearTimeout(state.terminal.stableTimer);
        state.terminal.stableTimer = null;
      }
      if (stale && selected()?.terminal_live) {
        state.terminal.reconnectAttempts = 0;
        void connectTerminal(state.selected);
      }
    }
    if (state.tab === 'git') scheduleGitRefresh();
  }
});
function viewport() {const v = window.visualViewport; document.documentElement.style.setProperty('--app-height',`${v?.height || innerHeight}px`); document.documentElement.style.setProperty('--app-top',`${v?.offsetTop || 0}px`); if (innerWidth >= 768) closeDrawer();}
window.addEventListener('resize',viewport); window.visualViewport?.addEventListener('resize',viewport); window.visualViewport?.addEventListener('scroll',viewport); viewport();
function setTheme(value) {if (value === 'system') delete document.documentElement.dataset.theme; else document.documentElement.dataset.theme = value; $('#theme').title = `Theme: ${value}`; $('#theme').setAttribute('aria-label',`Color theme: ${value}. Change theme`); save('theme',value);}
setTheme(stored('theme','system')); $('#theme').onclick = () => {const modes = ['system','light','dark']; setTheme(modes[(modes.indexOf(stored('theme','system')) + 1) % modes.length]);};
$('#notification-toggle')?.addEventListener('click', toggleNotificationMute);
$('#notification-banner-allow')?.addEventListener('click', () => void requestNotificationPermission());
$('#notification-banner-dismiss')?.addEventListener('click', () => {save('notifications_banner_dismissed', 'true'); updateNotificationUI();});
function initPullToRefresh() {
  const ptr = $('#ptr');
  if (!ptr) return;
  const label = ptr.querySelector('.ptr-label');
  const arrow = ptr.querySelector('.ptr-arrow');

  const THRESHOLD = 65;
  const MAX_PULL = 110;

  let tracking = false;
  let isPulling = false;
  let isRefreshing = false;
  let startX = 0;
  let startY = 0;
  let currentY = 0;
  let hasTriggeredReadyHaptic = false;
  let activeScrollParent = null;
  let lastTouchTime = 0;

  function findScrollable(target) {
    let el = target;
    while (el && el !== document.body && el !== document.documentElement) {
      if (el.id === 'terminal-screen' || el.closest?.('#terminal-screen')) return null;
      if (el.tagName === 'DIALOG' || el.classList?.contains('modal')) return null;
      const style = window.getComputedStyle(el);
      const overflowY = style.overflowY;
      if ((overflowY === 'auto' || overflowY === 'scroll') && el.scrollHeight > el.clientHeight) {
        return el;
      }
      el = el.parentElement;
    }
    if ($('#dashboard') && !$('#dashboard').hidden) return $('#dashboard');
    if ($('#chat') && !$('#chat').hidden) {
      if (state.tab === 'conversation') return $('#messages-scroll');
      if (state.tab === 'git') return $('#tab-git');
      if (state.tab === 'preview') return $('#tab-preview');
    }
    return null;
  }

  function canStartPull(target) {
    if (isRefreshing) return false;
    if (document.querySelector('dialog[open]')) return false;
    if (!target) return false;
    if (target.closest?.('input, textarea, select, #terminal-screen, .composer-area')) return false;
    const main = $('#main');
    if (!main || !main.contains(target)) return false;
    const scrollParent = findScrollable(target);
    if (!scrollParent) return true;
    return scrollParent.scrollTop <= 1;
  }

  async function performRefresh() {
    if (isRefreshing) return;
    isRefreshing = true;
    ptr.className = 'ptr ptr-refreshing';
    ptr.style.transform = '';
    ptr.style.opacity = '';
    if (label) label.textContent = 'Refreshing…';

    const tasks = [loadList(true)];
    if (state.selected && !state.draft) {
      const id = state.selected;
      if (state.tab === 'git') {
        tasks.push(loadGit());
      } else if (state.tab === 'preview') {
        tasks.push(loadDevLogs(true));
      } else if (state.tab === 'terminal') {
        if (selected()?.terminal_live) connectTerminal(id);
      } else {
        tasks.push((async () => {
          try {
            const [thread, page] = await Promise.all([
              api(`/api/conversations/${encodeURIComponent(id)}`),
              api(`/api/conversations/${encodeURIComponent(id)}/messages`)
            ]);
            if (state.selected !== id) return;
            const wasAtTop = ($('#messages-scroll')?.scrollTop || 0) <= 10;
            merge(thread);
            state.messages = new Map();
            $('#messages').innerHTML = '';
            // Same reason as openThread: rebuilding the container drops the queued rows, so the
            // redraw has to be forced or the queue silently disappears on a refresh.
            queuedSignature = null;
            addMessages(page.messages);
            syncQueuedMessages(thread.queued_messages);
            state.cursor = page.cursor;
            state.before = page.before;
            $('#older').hidden = !page.has_more;
            if (!page.messages.length) $('#messages').innerHTML = '<p class="empty">No messages on this page yet.</p>';
            if (!wasAtTop) scrollBottom(); else if ($('#messages-scroll')) $('#messages-scroll').scrollTop = 0;
            connectEvents(id);
            renderControls();
          } catch (err) {
            notify('Could not refresh conversation: ' + err.message);
          }
        })());
      }
    }

    try {
      await Promise.allSettled(tasks);
      if (navigator.onLine === false) {
        ptr.className = 'ptr ptr-error';
        if (label) label.textContent = 'Offline';
      } else {
        ptr.className = 'ptr ptr-success';
        if (label) label.textContent = 'Up to date';
        try { navigator.vibrate?.(15); } catch {}
      }
    } catch {
      ptr.className = 'ptr ptr-error';
      if (label) label.textContent = 'Refresh failed';
    }

    setTimeout(() => {
      ptr.className = 'ptr';
      ptr.style.transform = '';
      ptr.style.opacity = '';
      if (arrow) arrow.style.transform = '';
      if (label) label.textContent = 'Pull down to refresh';
      isRefreshing = false;
    }, 500);
  }

  function onTouchStart(e) {
    if (e.touches.length !== 1) return;
    lastTouchTime = Date.now();
    const touch = e.touches[0];
    if (!canStartPull(e.target)) return;

    activeScrollParent = findScrollable(e.target);
    if (activeScrollParent && activeScrollParent.scrollTop > 1) return;

    startX = touch.clientX;
    startY = touch.clientY;
    currentY = startY;
    tracking = true;
    isPulling = false;
    hasTriggeredReadyHaptic = false;
  }

  function onTouchMove(e) {
    if (!tracking || isRefreshing) return;
    const touch = e.touches[0];
    currentY = touch.clientY;
    const diffY = currentY - startY;
    const diffX = touch.clientX - startX;

    if (!isPulling) {
      if (diffY <= 0 || Math.abs(diffX) > Math.abs(diffY)) {
        tracking = false;
        return;
      }
      if (activeScrollParent && activeScrollParent.scrollTop > 1) {
        tracking = false;
        return;
      }
      if (diffY > 8) {
        isPulling = true;
      }
    }

    if (isPulling) {
      if (e.cancelable) e.preventDefault();
      const rawDistance = Math.max(0, diffY);
      const pullDistance = Math.min(MAX_PULL, rawDistance * 0.45);

      ptr.classList.add('ptr-pulling');
      ptr.style.opacity = String(Math.min(1, Math.max(0.1, pullDistance / 25)));
      ptr.style.transform = `translate3d(0, ${pullDistance - 30}px, 0)`;

      if (pullDistance >= THRESHOLD) {
        ptr.classList.add('ptr-ready');
        if (label) label.textContent = 'Release to refresh';
        if (arrow) arrow.style.transform = 'rotate(180deg)';
        if (!hasTriggeredReadyHaptic) {
          hasTriggeredReadyHaptic = true;
          try { navigator.vibrate?.(10); } catch {}
        }
      } else {
        ptr.classList.remove('ptr-ready');
        if (label) label.textContent = 'Pull down to refresh';
        const deg = Math.min(180, (pullDistance / THRESHOLD) * 180);
        if (arrow) arrow.style.transform = `rotate(${deg}deg)`;
        hasTriggeredReadyHaptic = false;
      }
    }
  }

  function onTouchEnd() {
    if (!tracking) return;
    tracking = false;

    if (isPulling) {
      isPulling = false;
      ptr.classList.remove('ptr-pulling');
      const rawDistance = Math.max(0, currentY - startY);
      const pullDistance = Math.min(MAX_PULL, rawDistance * 0.45);

      if (pullDistance >= THRESHOLD) {
        void performRefresh();
      } else {
        ptr.classList.remove('ptr-ready');
        ptr.style.transform = '';
        ptr.style.opacity = '';
        if (arrow) arrow.style.transform = '';
      }
    }
  }

  function onPointerDown(e) {
    if (Date.now() - lastTouchTime < 1000) return;
    if (e.pointerType === 'touch') return;
    if (e.button !== 0) return;
    if (!canStartPull(e.target)) return;
    if (!e.target.closest?.('.topbar, .dashboard, .ptr, #main')) return;
    if (e.target.closest?.('input, textarea, select, button, a, #terminal-screen, .composer-area, pre, code')) return;

    activeScrollParent = findScrollable(e.target);
    if (activeScrollParent && activeScrollParent.scrollTop > 1) return;

    startX = e.clientX;
    startY = e.clientY;
    currentY = startY;
    tracking = true;
    isPulling = false;
    hasTriggeredReadyHaptic = false;
  }

  function onPointerMove(e) {
    if (e.pointerType === 'touch') return;
    if (!tracking || isRefreshing) return;
    currentY = e.clientY;
    const diffY = currentY - startY;
    const diffX = e.clientX - startX;

    if (!isPulling) {
      if (diffY <= 0 || Math.abs(diffX) > Math.abs(diffY)) {
        tracking = false;
        return;
      }
      if (activeScrollParent && activeScrollParent.scrollTop > 1) {
        tracking = false;
        return;
      }
      if (diffY > 8) {
        isPulling = true;
      }
    }

    if (isPulling) {
      if (e.cancelable) e.preventDefault();
      const rawDistance = Math.max(0, diffY);
      const pullDistance = Math.min(MAX_PULL, rawDistance * 0.45);

      ptr.classList.add('ptr-pulling');
      ptr.style.opacity = String(Math.min(1, Math.max(0.1, pullDistance / 25)));
      ptr.style.transform = `translate3d(0, ${pullDistance - 30}px, 0)`;

      if (pullDistance >= THRESHOLD) {
        ptr.classList.add('ptr-ready');
        if (label) label.textContent = 'Release to refresh';
        if (arrow) arrow.style.transform = 'rotate(180deg)';
      } else {
        ptr.classList.remove('ptr-ready');
        if (label) label.textContent = 'Pull down to refresh';
        const deg = Math.min(180, (pullDistance / THRESHOLD) * 180);
        if (arrow) arrow.style.transform = `rotate(${deg}deg)`;
      }
    }
  }

  function onPointerUp(e) {
    if (e.pointerType === 'touch') return;
    onTouchEnd();
  }

  window.addEventListener('touchstart', onTouchStart, { passive: true });
  window.addEventListener('touchmove', onTouchMove, { passive: false });
  window.addEventListener('touchend', onTouchEnd, { passive: true });
  window.addEventListener('touchcancel', onTouchEnd, { passive: true });

  window.addEventListener('pointerdown', onPointerDown);
  window.addEventListener('pointermove', onPointerMove, { passive: false });
  window.addEventListener('pointerup', onPointerUp);
  window.addEventListener('pointercancel', onPointerUp);

  window.__triggerPullToRefresh = performRefresh;
}

renderInstallAction();
updateNotificationUI();
initPullToRefresh();
if (window.HubUsage) {
  HubUsage.init({request:api, stored, save});
  if (HubUsage.onUpdate) HubUsage.onUpdate(() => renderUsageDonut());
}
const effortLabels = {default:'Default',off:'Off',none:'None',minimal:'Minimal',low:'Low',medium:'Medium',high:'High',xhigh:'Extra high',max:'Max',ultra:'Ultra'};
let modelPickerEdit = null, modelPickerError = '';
function pickerModel() {return state.models[selected()?.agent]?.find(model => model.id === modelPickerEdit?.model);}
function pickerEfforts() {const model=pickerModel();return model?.effort_models ? model.reasoning_efforts : ['default', ...(model?.reasoning_efforts || [])];}
function pickerEffort() {
  const model = pickerModel();
  return model?.effort_models ? Object.keys(model.effort_models).find(level => model.effort_models[level] === modelPickerEdit.model) || 'default' : modelPickerEdit.reasoning_effort || 'default';
}
function setPickerEffort(level) {
  const model = pickerModel();
  if (model?.effort_models) {
    if (level !== 'default') modelPickerEdit.model = model.effort_models[level];
    modelPickerEdit.reasoning_effort = null;
  } else modelPickerEdit.reasoning_effort = level === 'default' ? null : level;
  previewPickerEffort();
}
function previewPickerEffort() {
  const levels = pickerEfforts(), level = pickerEffort(), slider = $('#model-picker-effort');
  slider.max = String(Math.max(1, levels.length - 1)); slider.value = String(Math.max(0, levels.indexOf(level)));
  slider.style.setProperty('--effort-position', `${Number(slider.value) / Number(slider.max) * 100}%`);
  slider.setAttribute('aria-valuetext', effortLabels[level] || level);
  $('#model-picker-effort-value').textContent = effortLabels[level] || level;
  $$('#model-picker-levels button').forEach(button => button.setAttribute('aria-pressed',String(button.dataset.pickerEffort === level)));
}
function renderModelPicker() {
  const picker = $('#model-picker'), t = selected();
  if (!picker?.open || !modelPickerEdit) return;
  if (!t || modelPickerEdit.thread !== t.id) {closeModelPicker(); return;}
  const archived = Boolean(t.archived_at || t.status === 'archived');
  $('#model-picker-fields').disabled = state.sending || archived;
  $('#model-picker-context').textContent = agents[t.agent] || t.agent;
  const error = modelPickerError || t.settings_error || state.modelsError;
  $('#model-picker-error').hidden = !error; $('#model-picker-error').textContent = error || '';
  $('#model-picker-retry').hidden = !state.modelsError;
  $('#model-picker-status').textContent = archived ? 'Restore this conversation to change settings.' :
    state.sending ? 'Applying settings…' : busy(t) || ['working','pending'].includes(activity(t)) ?
      'Current turn continues. Changes apply next turn.' : t.terminal_live ? 'Keeps this conversation. Restarts the agent to apply.' : 'Applies to your next turn.';
  const confirm = $('#model-picker-confirm');
  confirm.disabled = state.sending || archived || state.modelsLoading || !modelPickerEdit.model;
  confirm.textContent = state.sending ? 'Applying…' : 'Confirm';
  $('#model-picker-cancel').disabled = state.sending;
  $('#model-picker-close').disabled = state.sending;
  const query = $('#model-picker-search').value.toLowerCase().trim(), options = [...(state.models[t.agent] || [])];
  if (modelPickerEdit.model && !options.some(model => model.id === modelPickerEdit.model)) options.unshift({id:modelPickerEdit.model,label:modelPickerEdit.model});
  const families = new Set();
  const models = options.filter(model => {
    if (!model.family) return true;
    if (families.has(model.family)) return false;
    families.add(model.family); return true;
  }).filter(model => `${model.id} ${model.label}`.toLowerCase().includes(query));
  const list = $('#model-picker-models'), signature = JSON.stringify([models,modelPickerEdit.model,state.modelsLoading]);
  if (list.dataset.signature !== signature) {
    list.dataset.signature = signature;
    list.innerHTML = models.map(model => {
      const selectedModel = model.id === modelPickerEdit.model || Object.values(model.effort_models || {}).includes(modelPickerEdit.model);
      const label = model.family ? model.label.replace(/\s*\((?:Low|Medium|High)\)$/i,'') : model.label || model.id;
      return `<button type="button" class="model-picker-option" data-picker-model="${esc(model.id)}" aria-pressed="${selectedModel}" title="${esc(model.id)}"><span>${esc(label)}</span><svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="m5 12 4 4L19 6"/></svg></button>`;
    }).join('') || `<p class="model-picker-empty">${state.modelsLoading ? 'Loading models…' : query ? 'No matching models.' : 'Models unavailable. Reload to retry.'}</p>`;
  }
  const levels = pickerEfforts();
  $('#model-picker-reasoning').hidden = levels.length < 2;
  $('#model-picker-speed').hidden = t.agent !== 'codex';
  const stops = $('#model-picker-levels');
  if (stops.dataset.levels !== levels.join(',')) {
    stops.dataset.levels = levels.join(','); stops.style.setProperty('--levels',levels.length);
    stops.innerHTML = levels.map(level => `<button type="button" data-picker-effort="${esc(level)}" aria-pressed="false">${esc(effortLabels[level] || level)}</button>`).join('');
  }
  previewPickerEffort();
  $$('input[name="model-picker-speed"]').forEach(input => {input.checked = input.value === (['fast','priority'].includes(modelPickerEdit.service_tier) ? 'on' : modelPickerEdit.service_tier === 'default' ? 'off' : 'default');});
}
function openModelPicker() {
  const t = selected(); if (!t) return;
  const values = t.pending_settings || t;
  modelPickerEdit = {thread:t.id,model:values.model || t.last_turn_settings?.model || null,reasoning_effort:values.reasoning_effort || null,service_tier:values.service_tier || null};
  modelPickerError = ''; $('#model-picker-search').value = '';
  $('#model-picker').showModal(); $('#composer-agent').setAttribute('aria-expanded','true');
  closeUsagePopover(); renderModelPicker();
  if (!state.models[t.agent]?.length) {delete state.models[t.agent]; void loadModels();}
}
function closeModelPicker() {$('#model-picker')?.close(); modelPickerEdit = null; $('#composer-agent')?.setAttribute('aria-expanded','false');}
$('#composer-agent').onclick = openModelPicker;
$('#model-picker-close').onclick = closeModelPicker;
$('#model-picker-cancel').onclick = closeModelPicker;
$('#model-picker').addEventListener('cancel',event=>{if(state.sending)event.preventDefault();});
$('#model-picker').addEventListener('close',()=>{modelPickerEdit=null;$('#composer-agent').setAttribute('aria-expanded','false');});
$('#model-picker').addEventListener('click',event=>{if(!state.sending && event.target === $('#model-picker')) {const rect=event.target.getBoundingClientRect();if(event.clientX<rect.left||event.clientX>rect.right||event.clientY<rect.top||event.clientY>rect.bottom) closeModelPicker();}});
$('#model-picker-search').addEventListener('input',renderModelPicker);
$('#model-picker').addEventListener('click',event=>{
  const model = event.target.closest('[data-picker-model]');
  if (model && !$('#model-picker-fields').disabled) {
    modelPickerEdit.model = model.dataset.pickerModel;
    if (!pickerEfforts().includes(modelPickerEdit.reasoning_effort)) modelPickerEdit.reasoning_effort=null;
    renderModelPicker();
    Array.from($$('[data-picker-model]')).find(button=>button.dataset.pickerModel===model.dataset.pickerModel)?.focus({preventScroll:true});
  }
  const effort = event.target.closest('[data-picker-effort]');
  if (effort && !$('#model-picker-fields').disabled) setPickerEffort(effort.dataset.pickerEffort);
});
$('#model-picker-effort').oninput = event=>setPickerEffort(pickerEfforts()[Number(event.target.value)]);
$$('input[name="model-picker-speed"]').forEach(input=>input.onchange=()=>{modelPickerEdit.service_tier=input.value==='on'?'fast':input.value==='off'?'default':null;});
$('#model-picker-retry').onclick=()=>{delete state.models[selected().agent];void loadModels();};
$('#model-picker-confirm').onclick=async()=>{
  const t=selected();if(!modelPickerEdit||state.sending||t.id!==modelPickerEdit.thread)return;
  const values={model:modelPickerEdit.model,reasoning_effort:modelPickerEdit.reasoning_effort,service_tier:modelPickerEdit.service_tier};
  if(t.draft){Object.assign(t,values);closeModelPicker();renderControls();notify('Draft settings updated');return;}
  state.sending=true;modelPickerError='';renderControls();
  try {
    const updated=await api(`/api/conversations/${encodeURIComponent(t.id)}/settings`,{model:values.model,reasoningEffort:values.reasoning_effort,serviceTier:values.service_tier});
    merge(updated);if(updated.settings_error)throw new Error(updated.settings_error);
    closeModelPicker();notify(updated.pending_settings?'Saved for next turn':'Model settings updated');
  } catch(error){modelPickerError=error.message;}
  finally{state.sending=false;renderControls();}
};

const composerUsageBtn = $('#composer-usage');
if (composerUsageBtn) {
  composerUsageBtn.onclick = toggleUsagePopover;
}
if (window.HubInbox) HubInbox.init({isSeen:doneSeen, refresh:loadList, review:reviewThread, resolve:resolveThreadError, dismiss:dismissThreadPrompt, answer:answerPrompt, markSeen:markThreadSeen});
$('#nav-projects').innerHTML = $('#dashboard-projects').innerHTML = '<p class="empty">Loading projects…</p>';
void loadList().then(route); setInterval(() => {if (!document.hidden) void loadList();}, 4000); setInterval(() => {if (!document.hidden && state.tab === 'git') void loadGit();},15000);
if ('serviceWorker' in navigator) navigator.serviceWorker.register('/sw.js').then(() => void restorePushSubscription()).catch(() => {});
window.state = state;
window.esc = esc;
window.api = api;
window.notify = notify;
window.copyToClipboard = copyToClipboard;
window.highlightCode = highlightCode;
window.renderAnsi = renderAnsi;
window.markdown = markdown;
window.renderRichContent = renderRichContent;
window.messageMarkup = messageMarkup;
window.getUserMessageText = getUserMessageText;
window.renderUsageDonut = renderUsageDonut;
window.renderUsagePopover = renderUsagePopover;
window.openUsagePopover = openUsagePopover;
window.closeUsagePopover = closeUsagePopover;
window.toggleUsagePopover = toggleUsagePopover;
window.openSubagentViewer = openSubagentViewer;
window.closeSubagentViewer = closeSubagentViewer;
window.renderSubagentViewer = renderSubagentViewer;
window.renderSubagents = renderSubagents;
