/* The cross-project "needs you" inbox: every conversation waiting on a person, in one list.

   app.js owns the conversation list and the routing; this module only classifies, renders and
   links. Rows carry `data-thread`, so opening one reuses the app's existing delegated click
   handling rather than duplicating navigation here.

   Three groups, in precedence order:
     answer  a prompt is open (a hosted question, an approval, or a pane chooser)
     blocked an error or failed state needs a decision
     done    the turn finished and its result has not been looked at yet

   Answering is deliberately not offered here. The answer path is bound to the selected
   conversation and writes keys into a live pane, so choosing a prompt from a flat list would
   risk answering the wrong terminal. The row shows what is being asked and taps through. */
(() => {
  const escape = value => String(value ?? '').replace(/[&<>"']/g, char => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[char]));
  const AGENTS = {codex:'Codex', agy:'Antigravity', cmd:'Command Code', cmdc:'Command Code', claude:'Claude'};
  const agentIcon = agent => `/icons/${agent === 'cmdc' ? 'cmd' : Object.hasOwn(AGENTS, agent) ? agent : 'codex'}.svg`;
  const agentLabel = agent => AGENTS[agent] || agent || 'Agent';

  const activityOf = t => t.activity_status || (t.status === 'running' ? 'working' : ['queued','waiting'].includes(t.status) ? 'pending' : ['failed','blocked'].includes(t.status) ? 'blocked' : 'idle');
  const archivedOf = t => Boolean(t.archived_at || t.status === 'archived');
  const stamp = t => Date.parse(t.updated_at || t.finished_at || t.created_at || '') || 0;

  let isSeen = () => true;
  let refresh = () => {};
  let review = async () => {};
  let resolve = async () => {};
  let dismiss = async () => {};
  let answer = async () => {};
  let markSeen = () => {};
  let threads = [];
  const open = {value: false};
  let bodySignature = null;

  /* The one classification this whole view rests on. Precedence matters: a thread can be both
     finished and holding a prompt, and the prompt is the thing that needs a person. */
  function classify(t) {
    if (!t || !t.id || archivedOf(t)) return '';
    // A spawned subagent reports to the agent that started it, not to the person; it
    // lives in the right-hand Subagents panel and never enters this triage list.
    if (t.spawn_role === 'subagent') return '';
    const prompt = t.pending_prompt;
    const type = t.attention_reason?.type;
    if (prompt || type === 'question' || type === 'approval') return 'answer';
    if (activityOf(t) === 'blocked') return 'blocked';
    if (t.review_required) return 'review';
    if (activityOf(t) === 'idle' && t.agent_done_at && !isSeen(t)) return 'done';
    return '';
  }

  /* What is actually being asked. A pane-read prompt carries the real question; the native
     attention text is generic ("Agent is waiting for input."), so prefer the prompt. */
  function questionOf(t) {
    const prompt = t.pending_prompt;
    return String(prompt?.questions?.[0]?.question || prompt?.summary || prompt?.question || t.attention_reason?.text || '').trim();
  }
  function optionsOf(t) {
    const promptOptions = t.pending_prompt?.questions?.[0]?.options;
    const source = Array.isArray(promptOptions) && promptOptions.length ? promptOptions : t.attention_reason?.options;
    if (!Array.isArray(source)) return [];
    return source.map(option => typeof option === 'string' ? option : option?.label || option?.text || '').filter(Boolean);
  }

  function flagFor(t, group) {
    if (group === 'answer') return t.pending_prompt?.hosted ? {text:'Answer here', tone:'answer'} : {text:'In terminal', tone:'terminal'};
    if (group === 'blocked') return {text:'Blocked', tone:'blocked'};
    if (group === 'review') return {text:'Ready for review', tone:'review'};
    return {text:'Finished', tone:'done'};
  }

  function relativeTime(t) {
    const then = stamp(t);
    if (!then) return '';
    const seconds = Math.round((Date.now() - then) / 1000);
    if (seconds < 60) return 'just now';
    if (seconds < 3600) return `${Math.round(seconds / 60)}m ago`;
    if (seconds < 86400) return `${Math.round(seconds / 3600)}h ago`;
    return `${Math.round(seconds / 86400)}d ago`;
  }

  function rowMarkup(t, group) {
    const flag = flagFor(t, group);
    const question = ['done','review'].includes(group) ? String(t.summary || t.attention_reason?.text || '').trim() : questionOf(t);
    const options = group === 'answer' ? optionsOf(t) : [];
    const hosted = Boolean(t.pending_prompt?.hosted);
    const hasTerminal = Boolean(t.pending_prompt?.terminal || t.source === 'terminal' || t.tmux_session);
    const optionsMarkup = options.length
      ? `<ol class="inbox-options">${options.slice(0, 4).map(option => `<li>${escape(option)}</li>`).join('')}${options.length > 4 ? `<li class="inbox-options-more">+${options.length - 4} more</li>` : ''}</ol>`
      : '';
    let handoff = '';
    if (['done','review'].includes(group)) {
      const actionBtn = group === 'review'
        ? `<button type="button" class="inbox-mark-reviewed" data-review-thread="${escape(t.id)}">Mark reviewed</button>`
        : `<button type="button" class="inbox-mark-reviewed" data-seen-thread="${escape(t.id)}">Dismiss</button>`;
      handoff = `<div class="inbox-handoff" aria-label="Review handoff"><button type="button" data-handoff="checkpoint" data-thread-id="${escape(t.id)}">Checkpoint</button><button type="button" data-handoff="git" data-thread-id="${escape(t.id)}">Git</button><button type="button" data-handoff="preview" data-thread-id="${escape(t.id)}">Preview</button>${actionBtn}</div>`;
    } else if (group === 'answer') {
      const quickAnswers = hosted && options.length
        ? options.slice(0, 4).map((option, index) => `<button type="button" class="inbox-quick-answer" data-answer-thread="${escape(t.id)}" data-answer-choice="${index}" title="Send answer: ${escape(option)}"><span class="inbox-quick-key" aria-hidden="true">${index + 1}</span><span class="inbox-quick-label">${escape(option)}</span></button>`).join('')
        : (!hosted && hasTerminal ? `<button type="button" data-handoff="terminal" data-thread-id="${escape(t.id)}">Terminal</button>` : '');
      handoff = `<div class="inbox-handoff" aria-label="Prompt actions">${quickAnswers}<button type="button" class="inbox-mark-reviewed" data-dismiss-thread="${escape(t.id)}">Dismiss</button></div>`;
    } else if (group === 'blocked' && (t.error_signature || hasTerminal)) {
      const termBtn = hasTerminal ? `<button type="button" data-handoff="terminal" data-thread-id="${escape(t.id)}">Terminal</button>` : '';
      const resolveBtn = t.error_signature ? `<button type="button" class="inbox-mark-reviewed" data-resolve-thread="${escape(t.id)}">Mark resolved</button>` : '';
      handoff = `<div class="inbox-handoff" aria-label="Error actions">${termBtn}${resolveBtn}</div>`;
    }
    return `<li class="inbox-item inbox-item-${escape(group)}"><button type="button" class="inbox-row inbox-row-${escape(group)}" data-thread="${escape(t.id)}" aria-label="${escape(t.title)} · ${escape(agentLabel(t.agent))} · ${escape(flag.text)}">`
      + `<img class="inbox-row-icon" src="${escape(agentIcon(t.agent))}" alt="" aria-hidden="true">`
      + '<span class="inbox-row-main">'
      + `<span class="inbox-row-top"><span class="inbox-row-title">${escape(t.title || 'Untitled')}</span><span class="inbox-flag inbox-flag-${escape(flag.tone)}">${escape(flag.text)}</span></span>`
      + `<span class="inbox-row-meta">${escape(t.project_name || 'Project')} · ${escape(agentLabel(t.agent))}${relativeTime(t) ? ' · ' + escape(relativeTime(t)) : ''}</span>`
      + (question ? `<span class="inbox-row-detail">${escape(question)}</span>` : '')
      + optionsMarkup
      + '</span></button>' + handoff + '</li>';
  }

  const GROUPS = [
    {key:'answer', label:'Waiting on you', hint:'Answer these and the agents continue.'},
    {key:'blocked', label:'Blocked', hint:'Failed or errored turns that need a decision.'},
    {key:'review', label:'Ready for review', hint:'Mark a result reviewed when you are done with it.'},
    {key:'done', label:'Finished since you last looked', hint:'Results you have not opened yet.'},
  ];

  function render() {
    const body = document.getElementById('inbox-body');
    if (!body) return;
    const buckets = {answer:[], blocked:[], review:[], done:[]};
    for (const t of threads) {
      const group = classify(t);
      if (group) buckets[group].push(t);
    }
    for (const key of Object.keys(buckets)) buckets[key].sort((a, b) => stamp(b) - stamp(a));

    const actionable = buckets.answer.length + buckets.blocked.length + buckets.review.length;
    paintCounts(actionable);

    let html = '';
    for (const group of GROUPS) {
      const items = buckets[group.key];
      if (!items.length) continue;
      const bulkAction = group.key === 'review' && items.length > 1
        ? '<button type="button" class="inbox-group-action" data-review-all="1">Mark all reviewed</button>'
        : group.key === 'blocked' && items.filter(t => t.error_signature).length > 1
          ? '<button type="button" class="inbox-group-action" data-resolve-all="1">Resolve all</button>'
          : group.key === 'done' && items.length > 1
            ? '<button type="button" class="inbox-group-action" data-seen-all="1">Dismiss all</button>'
            : '';
      html += `<section class="inbox-group" aria-label="${escape(group.label)}"><div class="inbox-group-head"><h3 class="inbox-group-label">${escape(group.label)}<span class="inbox-group-count">${items.length}</span></h3>${bulkAction}</div><p class="inbox-group-hint">${escape(group.hint)}</p><ul class="inbox-list">${items.map(t => rowMarkup(t, group.key)).join('')}</ul></section>`;
    }
    if (!html) html = '<p class="empty inbox-clear">Nothing needs you right now.</p>';
    if (html === bodySignature) return;
    bodySignature = html;
    body.innerHTML = html;
    const status = document.getElementById('inbox-status');
    if (status) {
      const watching = threads.filter(t => !archivedOf(t) && t.spawn_role !== 'subagent' && activityOf(t) === 'working').length;
      status.textContent = actionable
        ? `${actionable} waiting on you${watching ? ` · ${watching} still working` : ''}`
        : watching ? `Nothing waiting on you · ${watching} still working` : 'Nothing waiting on you.';
    }
  }

  /* The count lives in three places so it is visible without opening the view: the sidebar row,
     the mobile drawer button (the sidebar is behind it on a phone), and the view heading. */
  function paintCounts(actionable) {
    const badge = document.getElementById('inbox-count');
    if (badge) {badge.textContent = String(actionable); badge.hidden = actionable === 0;}
    const entry = document.getElementById('inbox-entry');
    if (entry) {entry.classList.toggle('has-items', actionable > 0); entry.setAttribute('aria-label', actionable ? `Needs you: ${actionable} waiting` : 'Needs you: nothing waiting');}
    const drawer = document.getElementById('open-drawer');
    if (drawer) {
      drawer.classList.toggle('has-inbox', actionable > 0);
      drawer.setAttribute('aria-label', actionable ? `Open projects: ${actionable} waiting` : 'Open projects');
      const count = document.getElementById('mobile-inbox-count');
      if (count) {count.textContent = String(actionable); count.hidden = actionable === 0;}
    }
    const mobileInbox = document.getElementById('topbar-inbox');
    if (mobileInbox) {
      mobileInbox.setAttribute('aria-label', actionable ? `Needs you: ${actionable} waiting` : 'Needs you');
      const count = document.getElementById('topbar-inbox-count');
      if (count) {count.textContent = String(actionable); count.hidden = actionable === 0;}
    }
  }

  function syncEntryState(isActive) {
    const entry = document.getElementById('inbox-entry');
    if (!entry) return;
    entry.classList.toggle('active', Boolean(isActive));
    if (isActive) entry.setAttribute('aria-current', 'page');
    else entry.removeAttribute('aria-current');
  }

  function show() {
    open.value = true;
    const inbox = document.getElementById('inbox');
    if (!inbox) return;
    const drawer = document.getElementById('drawer');
    if (drawer?.open) drawer.close();
    document.getElementById('dashboard').hidden = true;
    document.getElementById('chat').hidden = true;
    const subagents = document.getElementById('subagent-panel');
    if (subagents) subagents.hidden = true;
    inbox.hidden = false;
    syncEntryState(true);
    // renderControls() owns the heading and runs on every poll, so it agrees with this while
    // #inbox is the route; set it here too so the first paint is not the previous view's title.
    const heading = document.getElementById('thread-title');
    if (heading) {heading.textContent = 'Needs you'; heading.title = '';}
    render();
    inbox.scrollTop = 0;
    const main = document.getElementById('main');
    if (main) main.scrollTop = 0;
    inbox.focus();
  }

  function hide() {
    open.value = false;
    syncEntryState(false);
    const inbox = document.getElementById('inbox');
    if (inbox) inbox.hidden = true;
  }

  function update(nextThreads) {
    if (Array.isArray(nextThreads)) threads = nextThreads;
    render();
  }

  async function runBusy(button, task) {
    const item = button.closest('.inbox-item');
    button.disabled = true;
    if (item) item.classList.add('is-busy');
    try {
      await task();
    } finally {
      if (button.isConnected) button.disabled = false;
      if (item?.isConnected) item.classList.remove('is-busy');
    }
  }

  function init(options = {}) {
    if (typeof options.isSeen === 'function') isSeen = options.isSeen;
    if (typeof options.refresh === 'function') refresh = options.refresh;
    if (typeof options.review === 'function') review = options.review;
    if (typeof options.resolve === 'function') resolve = options.resolve;
    if (typeof options.dismiss === 'function') dismiss = options.dismiss;
    if (typeof options.answer === 'function') answer = options.answer;
    if (typeof options.markSeen === 'function') markSeen = options.markSeen;
    const entry = document.getElementById('inbox-entry');
    if (entry) entry.addEventListener('click', () => { if (location.hash === '#inbox') show(); else location.hash = '#inbox'; });
    const refreshButton = document.getElementById('inbox-refresh');
    if (refreshButton) refreshButton.addEventListener('click', async () => {
      refreshButton.disabled = true;
      try { await refresh(true); render(); }
      finally { refreshButton.disabled = false; }
    });
    const body = document.getElementById('inbox-body');
    if (body) body.addEventListener('click', event => {
      const reviewButton = event.target.closest('button[data-review-thread]');
      if (reviewButton) {event.preventDefault(); event.stopPropagation(); void runBusy(reviewButton, () => review(reviewButton.dataset.reviewThread)); return;}
      const resolveButton = event.target.closest('button[data-resolve-thread]');
      if (resolveButton) {event.preventDefault(); event.stopPropagation(); void runBusy(resolveButton, () => resolve(resolveButton.dataset.resolveThread)); return;}
      const dismissButton = event.target.closest('button[data-dismiss-thread]');
      if (dismissButton) {event.preventDefault(); event.stopPropagation(); void runBusy(dismissButton, () => dismiss(dismissButton.dataset.dismissThread)); return;}
      const answerButton = event.target.closest('button[data-answer-thread]');
      if (answerButton) {event.preventDefault(); event.stopPropagation(); void runBusy(answerButton, () => answer(Number(answerButton.dataset.answerChoice), answerButton.dataset.answerThread)); return;}
      const seenButton = event.target.closest('button[data-seen-thread]');
      if (seenButton) {event.preventDefault(); event.stopPropagation(); markSeen(seenButton.dataset.seenThread); render(); return;}
      const reviewAllButton = event.target.closest('button[data-review-all]');
      if (reviewAllButton) {
        event.preventDefault(); event.stopPropagation();
        const ids = threads.filter(t => classify(t) === 'review').map(t => t.id);
        void runBusy(reviewAllButton, async () => { for (const id of ids) await review(id); });
        return;
      }
      const resolveAllButton = event.target.closest('button[data-resolve-all]');
      if (resolveAllButton) {
        event.preventDefault(); event.stopPropagation();
        const ids = threads.filter(t => classify(t) === 'blocked' && t.error_signature).map(t => t.id);
        void runBusy(resolveAllButton, async () => { for (const id of ids) await resolve(id); });
        return;
      }
      const seenAllButton = event.target.closest('button[data-seen-all]');
      if (seenAllButton) {
        event.preventDefault(); event.stopPropagation();
        for (const t of threads) if (classify(t) === 'done') markSeen(t.id);
        render();
      }
    });
    // Leaving by any other route (back button, a row tap, a notification) must not leave this
    // view behind, since app.js only toggles the dashboard and chat sections it owns.
    window.addEventListener('hashchange', () => { if (location.hash !== '#inbox') hide(); });
    render();
  }

  const api = {init, update, open:show, close:hide, render, classify};
  if (typeof module !== 'undefined') module.exports = api;
  if (typeof window !== 'undefined') window.HubInbox = api;
})();
