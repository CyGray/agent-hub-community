// shell-ui.js — desktop-client conveniences layered over app.js without touching it.
// Everything here forwards to the existing controls (tab buttons, [data-new],
// #open-switcher, #inbox-entry), so app.js stays the single source of behaviour.
(() => {
  'use strict';
  const $ = (s, r = document) => r.querySelector(s);
  const $$ = (s, r = document) => [...r.querySelectorAll(s)];
  const store = {
    get(k) { try { return localStorage.getItem(k); } catch { return null; } },
    set(k, v) { try { localStorage.setItem(k, v); } catch { /* private mode */ } }
  };
  const svg = (paths, size = 16) => `<svg viewBox="0 0 24 24" width="${size}" height="${size}" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${paths}</svg>`;
  const ICONS = {
    conversation: svg('<path d="M21 12a8 8 0 0 1-11.6 7.1L4 20l1-4.6A8 8 0 1 1 21 12z"/>'),
    terminal: svg('<path d="m5 8 4 4-4 4"/><path d="M12 17h7"/>'),
    preview: svg('<rect x="3" y="4" width="18" height="14" rx="2"/><path d="M3 9h18"/>'),
    git: svg('<circle cx="6" cy="6" r="2.2"/><circle cx="6" cy="18" r="2.2"/><circle cx="18" cy="8" r="2.2"/><path d="M6 8.2v7.6"/><path d="M18 10.2c0 4-6 3-11 6.3"/>'),
    sidebar: svg('<rect x="3" y="4" width="18" height="16" rx="3"/><path d="M9.5 4v16"/>', 18),
    plus: svg('<path d="M12 5v14M5 12h14"/>', 18),
    search: svg('<circle cx="10.8" cy="10.8" r="6.8"/><path d="m16 16 5 5"/>', 18),
    inbox: svg('<path d="M5.5 5.5h13L21 13v5a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-5l2.5-7.5z"/><path d="M3 13h5l1.5 2h5L16 13h5"/>', 18),
    grid: svg('<rect x="4" y="4" width="7" height="7" rx="1.5"/><rect x="13" y="4" width="7" height="7" rx="1.5"/><rect x="4" y="13" width="7" height="7" rx="1.5"/><rect x="13" y="13" width="7" height="7" rx="1.5"/>', 18),
    keyboard: svg('<rect x="2.5" y="6" width="19" height="12" rx="2.5"/><path d="M6.5 10h.01M10 10h.01M13.5 10h.01M17 10h.01M7.5 14h9"/>', 18),
    theme: svg('<circle cx="12" cy="12" r="8.5"/><path d="M12 3.5a8.5 8.5 0 0 1 0 17z" fill="currentColor"/>', 18),
    pin: svg('<path d="M9 4h6l-1 5 3 3v2H7v-2l3-3z"/><path d="M12 14v6"/>', 14),
    chev: svg('<path d="m6 9 6 6 6-6"/>', 14),
    spark: '<svg viewBox="0 0 24 24" width="40" height="40" fill="currentColor" aria-hidden="true"><path d="M12 1.8l1.6 6.1 5.6-3-3 5.6 6.1 1.5-6.1 1.6 3 5.6-5.6-3L12 22.2l-1.6-6.1-5.6 3 3-5.6L1.7 12l6.1-1.5-3-5.6 5.6 3z"/></svg>'
  };
  const isMac = /Mac|iPhone|iPad/.test(navigator.platform || '');
  const mod = isMac ? '⌘' : 'Ctrl';
  const inTerminal = el => !!el?.closest?.('#terminal-screen, .xterm');

  // ── View switcher: a visible segmented control mirroring the menu's tab buttons ──
  function buildViewSwitch() {
    const topbar = $('.topbar'), anchor = $('#install-app');
    const tabs = $$('#thread-actions .thread-tab[data-tab]');
    if (!topbar || !tabs.length || $('#view-switch')) return;
    const bar = document.createElement('div');
    bar.id = 'view-switch'; bar.className = 'view-switch'; bar.hidden = true;
    bar.setAttribute('role', 'group'); bar.setAttribute('aria-label', 'Conversation views');
    bar.innerHTML = '<span class="vs-thumb" aria-hidden="true"></span>' + tabs.map((t, i) => {
      const view = t.dataset.tab, label = t.textContent.trim();
      return `<button type="button" data-hub-view="${view}" aria-selected="false" title="${label} · Alt+${i + 1}">${ICONS[view] || ''}<span class="vs-label">${label}</span></button>`;
    }).join('');
    topbar.insertBefore(bar, anchor || null);
    bar.addEventListener('click', e => {
      const b = e.target.closest('[data-hub-view]'); if (!b) return;
      $(`#thread-actions .thread-tab[data-tab="${b.dataset.hubView}"]`)?.click();
      $('#thread-actions')?.removeAttribute('open');
    });
    const sync = () => {
      const actions = $('#thread-actions'), chat = $('#chat'), draft = $('#draft-settings');
      bar.hidden = !actions || actions.hidden || !chat || chat.hidden || (draft && !draft.hidden);
      for (const b of $$('[data-hub-view]', bar)) {
        const real = $(`#thread-actions .thread-tab[data-tab="${b.dataset.hubView}"]`);
        b.hidden = !real || real.hidden;
        b.setAttribute('aria-selected', String(real?.getAttribute('aria-selected') === 'true'));
      }
      placeThumb();
    };
    const placeThumb = () => {
      const thumb = $('.vs-thumb', bar), on = $('[data-hub-view][aria-selected=true]', bar);
      if (!thumb) return;
      if (!on || bar.hidden) { thumb.style.width = '0px'; return; }
      thumb.style.width = on.offsetWidth + 'px';
      thumb.style.transform = `translateX(${on.offsetLeft}px)`;
    };
    const mo = new MutationObserver(sync);
    for (const el of [...tabs, $('#thread-actions'), $('#chat'), $('#draft-settings')].filter(Boolean))
      mo.observe(el, { attributes: true, attributeFilter: ['hidden', 'aria-selected', 'class'] });
    window.addEventListener('resize', placeThumb);
    sync();
  }

  // ── Collapsible sidebar (desktop) with an icon rail left behind ──
  function buildSidebarToggle() {
    const shell = $('.shell'), head = $('.sidebar-head');
    if (!shell || !head || $('.hub-collapse')) return;
    const collapse = document.createElement('button');
    collapse.type = 'button'; collapse.className = 'hub-collapse';
    collapse.setAttribute('aria-label', 'Hide sidebar'); collapse.title = `Hide sidebar · ${mod}B`;
    collapse.innerHTML = ICONS.sidebar;
    head.insertBefore(collapse, $('#close-drawer'));

    const rail = document.createElement('nav');
    rail.className = 'hub-rail'; rail.setAttribute('aria-label', 'Quick navigation');
    const r = (attrs, label, body) => `<button type="button" ${attrs} aria-label="${label}" title="${label}">${body}</button>`;
    rail.innerHTML = [
      r('data-rail="expand"', `Show sidebar · ${mod}B`, ICONS.sidebar),
      r('data-new', `New chat · ${mod}⇧O`, ICONS.plus),
      r('data-rail="search"', `Search · ${mod}K`, ICONS.search),
      r('data-rail="inbox"', 'Needs you', ICONS.inbox + '<span class="hub-rail-badge" hidden></span>'),
      r('data-home', 'Projects', ICONS.grid),
      '<span class="hub-rail-spacer"></span>',
      r('data-rail="shortcuts"', 'Keyboard shortcuts · ?', ICONS.keyboard),
      r('data-rail="theme"', 'Change color theme', ICONS.theme)
    ].join('');
    shell.insertBefore(rail, shell.firstChild);
    rail.addEventListener('click', e => {
      const b = e.target.closest('[data-rail]'); if (!b) return;
      ({ expand: () => apply(false), search: () => $('#open-switcher')?.click(), inbox: () => $('#inbox-entry')?.click(),
         shortcuts: openShortcuts, theme: () => $('#theme')?.click() })[b.dataset.rail]?.();
    });
    mirrorCount($('.hub-rail-badge', rail));

    const apply = on => {
      shell.classList.toggle('hub-collapsed', on); store.set('hub.sidebar.collapsed', on ? '1' : '0');
      setTimeout(() => window.dispatchEvent(new Event('resize')), 300);
    };
    collapse.onclick = () => apply(true);
    apply(store.get('hub.sidebar.collapsed') === '1');
    window.__hubToggleSidebar = () => apply(!shell.classList.contains('hub-collapsed'));
    window.__hubExpandSidebar = () => apply(false);
  }

  // Copies the Needs-you count into another badge and keeps it current.
  function mirrorCount(out) {
    const count = $('#inbox-count'); if (!count || !out) return;
    const sync = () => { const v = count.hidden ? '' : count.textContent.trim(); out.textContent = v; out.hidden = !v; };
    new MutationObserver(sync).observe(count, { attributes: true, childList: true, characterData: true, subtree: true });
    sync();
  }

  // ── Drag the sidebar edge to resize it (desktop); double-click resets ──
  function buildResizer() {
    const slot = $('#sidebar-slot'); if (!slot || $('.hub-resizer')) return;
    const MIN = 220, MAX = 440, DEF = 272, root = document.documentElement;
    const set = w => { w = Math.round(Math.min(MAX, Math.max(MIN, w))); root.style.setProperty('--side-w', w + 'px'); return w; };
    const saved = Number(store.get('hub.sidebar.width')); if (saved) set(saved);
    const grip = document.createElement('div');
    grip.className = 'hub-resizer'; grip.tabIndex = 0;
    grip.setAttribute('role', 'separator'); grip.setAttribute('aria-orientation', 'vertical');
    grip.setAttribute('aria-label', 'Resize sidebar'); grip.title = 'Drag to resize · double-click to reset';
    slot.appendChild(grip);
    let startX = 0, startW = 0;
    const move = e => set(startW + e.clientX - startX);
    const up = e => {
      document.removeEventListener('pointermove', move); document.removeEventListener('pointerup', up);
      document.body.classList.remove('hub-resizing');
      store.set('hub.sidebar.width', String(set(startW + e.clientX - startX)));
      window.dispatchEvent(new Event('resize'));
    };
    grip.addEventListener('pointerdown', e => {
      if (e.button !== 0) return; e.preventDefault();
      startX = e.clientX; startW = slot.getBoundingClientRect().width;
      document.body.classList.add('hub-resizing');
      document.addEventListener('pointermove', move); document.addEventListener('pointerup', up);
    });
    grip.addEventListener('dblclick', () => { store.set('hub.sidebar.width', String(set(DEF))); });
    grip.addEventListener('keydown', e => {
      if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return; e.preventDefault();
      const w = set(slot.getBoundingClientRect().width + (e.key === 'ArrowRight' ? 16 : -16));
      store.set('hub.sidebar.width', String(w));
    });
  }

  // ── Recents: the latest conversations across every project ──
  const RECENT_LIMIT = 6;
  const html = v => (typeof esc === 'function' ? esc(v) : String(v ?? '').replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`));
  function ago(value) {
    const then = Date.parse(value || ''); if (!then) return '';
    const m = Math.floor((Date.now() - then) / 60000);
    if (m < 1) return 'now'; if (m < 60) return m + 'm'; const h = Math.floor(m / 60);
    if (h < 24) return h + 'h'; const d = Math.floor(h / 24); if (d < 7) return d + 'd';
    return new Date(then).toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
  }
  function buildRecents() {
    const sidebar = $('#sidebar'), label = $('#sidebar .nav-label');
    if (!sidebar || !label || $('.hub-recents') || typeof state === 'undefined') return;
    const box = document.createElement('section');
    box.className = 'hub-recents'; box.setAttribute('aria-label', 'Recent conversations');
    box.innerHTML = `<button type="button" class="hub-section-toggle" aria-expanded="true"><span>Recents</span>${ICONS.chev}</button><div class="hub-recent-list"></div>`;
    sidebar.insertBefore(box, label);
    const list = $('.hub-recent-list', box), toggle = $('.hub-section-toggle', box);
    const setOpen = open => { toggle.setAttribute('aria-expanded', String(open)); box.classList.toggle('is-closed', !open); store.set('hub.recents.closed', open ? '0' : '1'); };
    setOpen(store.get('hub.recents.closed') !== '1');
    toggle.onclick = () => setOpen(toggle.getAttribute('aria-expanded') !== 'true');
    let sig = '';
    const render = () => {
      const archived = t => Boolean(t.archived_at || t.status === 'archived');
      const rows = state.archived || state.query ? [] : state.threads
        .filter(t => !archived(t) && t.spawn_role !== 'subagent' && t.title)
        .sort((a, b) => (Date.parse(b.updated_at || '') || 0) - (Date.parse(a.updated_at || '') || 0))
        .slice(0, RECENT_LIMIT);
      box.hidden = !rows.length;
      const markup = rows.map(t => {
        const status = typeof indicator === 'function' ? indicator(t) : 'idle';
        const dotHtml = status !== 'idle' && typeof dot === 'function' ? dot(status) : '';
        const src = typeof icon === 'function' ? icon(t.agent) : '/icons/codex.svg';
        const on = state.selected === t.id;
        return `<button type="button" class="hub-recent${on ? ' active' : ''}" data-hub-thread="${html(t.id)}" title="${html(t.title)}"${on ? ' aria-current="page"' : ''}>`
          + `<img class="hub-recent-icon" src="${html(src)}" alt="">`
          + `<span class="hub-recent-text"><span class="hub-recent-title">${html(t.title)}</span><span class="hub-recent-meta">${html(t.project_name || '')}</span></span>`
          + `${dotHtml}<span class="hub-recent-time">${html(ago(t.updated_at))}</span></button>`;
      }).join('');
      if (markup !== sig) { sig = markup; list.innerHTML = markup; }
    };
    list.addEventListener('click', e => {
      const b = e.target.closest('[data-hub-thread]'); if (!b) return;
      const id = b.dataset.hubThread;
      if (typeof openThread === 'function') void openThread(id); else location.hash = '#task=' + encodeURIComponent(id);
    });
    const nav = $('#nav-projects');
    if (nav) new MutationObserver(render).observe(nav, { childList: true });
    window.addEventListener('hashchange', () => setTimeout(render, 50));
    setInterval(render, 30000);
    render();
  }

  // ── Pinned projects float to the top of the sidebar and the home grid ──
  function buildPins() {
    const nav = $('#nav-projects'), dash = $('#dashboard-projects'); if (!nav) return;
    let pins = [];
    try { pins = JSON.parse(store.get('hub.pins') || '[]').filter(x => typeof x === 'string'); } catch { pins = []; }
    const save = () => store.set('hub.pins', JSON.stringify(pins));
    let busy = false;
    const order = (container, selector) => {
      if (!container) return;
      const items = $$(selector, container); if (!items.length) return;
      const parent = items[0].parentElement;
      for (const el of items) el.classList.toggle('is-pinned', pins.includes(el.dataset.project));
      const pinned = pins.map(id => items.find(el => el.dataset.project === id)).filter(Boolean);
      const rest = items.filter(el => !pins.includes(el.dataset.project));
      const desired = [...pinned, ...rest];
      // Only move nodes when the order is actually wrong, so the observer settles.
      if (desired.every((el, i) => el === items[i])) return;
      const anchor = rest[0] || null;
      for (const el of pinned) parent.insertBefore(el, anchor);
    };
    const decorate = () => {
      if (busy) return; busy = true;
      for (const sum of $$('details.project-group > summary', nav)) {
        const id = sum.parentElement.dataset.project;
        let pin = $('.hub-pin', sum);
        if (!pin) {
          pin = document.createElement('button');
          pin.type = 'button'; pin.className = 'hub-pin'; pin.dataset.hubPin = id; pin.innerHTML = ICONS.pin;
          sum.insertBefore(pin, $('.project-new', sum));
        }
        const on = pins.includes(id), name = $('.project-name', sum)?.textContent.trim() || 'project';
        pin.setAttribute('aria-pressed', String(on));
        pin.setAttribute('aria-label', `${on ? 'Unpin' : 'Pin'} ${name}`); pin.title = on ? 'Unpin' : 'Pin to top';
      }
      order(nav, 'details.project-group');
      order(dash, '.project-card');
      busy = false;
    };
    nav.addEventListener('click', e => {
      const b = e.target.closest('.hub-pin'); if (!b) return;
      e.preventDefault(); e.stopPropagation();
      const id = b.dataset.hubPin;
      pins = pins.includes(id) ? pins.filter(x => x !== id) : [...pins, id];
      save(); decorate();
      toast(pins.includes(id) ? 'Pinned to top' : 'Unpinned');
    }, true);
    const mo = new MutationObserver(() => { if (!busy) queueMicrotask(decorate); });
    mo.observe(nav, { childList: true });
    if (dash) mo.observe(dash, { childList: true });
    decorate();
  }

  // ── Footer: a live "N working" pill beside the connection state ──
  function buildActivityPill() {
    const conn = $('.sidebar-footer .connection'); if (!conn || $('.hub-working') || typeof state === 'undefined') return;
    const pill = document.createElement('span');
    pill.className = 'hub-working'; pill.hidden = true; pill.setAttribute('role', 'status');
    conn.after(pill);
    const sync = () => {
      const n = state.threads.filter(t => !(t.archived_at || t.status === 'archived') && (t.activity_status === 'working' || t.status === 'running')).length;
      const text = n ? `${n} working` : '';
      if (pill.textContent !== text) pill.textContent = text;
      pill.hidden = !n; pill.title = n ? `${n} agent${n === 1 ? '' : 's'} working right now` : '';
      // A healthy connection shrinks to its dot when the pill needs the room; problems stay spelled out.
      const label = $('#connection'), healthy = label?.textContent.trim() === 'Connected';
      conn.classList.toggle('hub-dot-only', Boolean(n && healthy));
      conn.title = label?.textContent.trim() || '';
    };
    const nav = $('#nav-projects'); if (nav) new MutationObserver(sync).observe(nav, { childList: true });
    const label = $('#connection'); if (label) new MutationObserver(sync).observe(label, { childList: true, characterData: true, subtree: true });
    setInterval(sync, 5000); sync();
  }

  // ── Keyboard shortcut sheet ──
  function openShortcuts() {
    let dlg = $('#hub-shortcuts');
    if (!dlg) {
      const rows = [
        [`${mod} K`, 'Search and switch'], [`${mod} ⇧ O`, 'New chat'], [`${mod} B`, 'Show or hide the sidebar'],
        ['/', 'Filter conversations in the sidebar'], ['Alt 1 – 4', 'Conversation · Terminal · Preview · Git'],
        ['Enter', 'Send message'], ['Esc', 'Close menus, clear the filter'], ['?', 'This sheet']
      ];
      dlg = document.createElement('dialog');
      dlg.id = 'hub-shortcuts'; dlg.className = 'modal hub-shortcuts'; dlg.setAttribute('aria-labelledby', 'hub-shortcuts-title');
      dlg.innerHTML = `<div class="hub-shortcuts-head"><h2 id="hub-shortcuts-title">Keyboard shortcuts</h2><button type="button" class="icon-button" data-close aria-label="Close">×</button></div>
        <dl>${rows.map(([k, v]) => `<div><dt>${k.split(' ').map(x => x === '–' ? '–' : `<kbd>${x}</kbd>`).join(' ')}</dt><dd>${v}</dd></div>`).join('')}</dl>`;
      dlg.addEventListener('click', e => { if (e.target === dlg) dlg.close(); });
      document.body.appendChild(dlg);
    }
    if (!dlg.open) dlg.showModal();
  }

  // ── A small confirmation bubble for local actions ──
  let toastTimer = 0;
  function toast(text) {
    let el = $('.hub-toast');
    if (!el) { el = document.createElement('div'); el.className = 'hub-toast'; el.setAttribute('role', 'status'); document.body.appendChild(el); }
    el.textContent = text; el.hidden = false; el.style.animation = 'none'; void el.offsetWidth; el.style.animation = '';
    clearTimeout(toastTimer); toastTimer = setTimeout(() => { el.hidden = true; }, 1600);
  }

  // ── Search box: show the shortcut, Esc clears ──
  function enhanceSearch() {
    const input = $('#search'), label = input?.closest('.search'); if (!input || !label || $('.hub-search-kbd')) return;
    const k = document.createElement('kbd'); k.className = 'hub-search-kbd'; k.textContent = '/'; k.setAttribute('aria-hidden', 'true');
    label.appendChild(k);
    input.addEventListener('keydown', e => {
      if (e.key !== 'Escape' || !input.value) return;
      e.preventDefault(); e.stopPropagation(); input.value = ''; input.dispatchEvent(new Event('input', { bubbles: true }));
    });
  }

  // ── Home greeting with a big start target and quick chips ──
  function buildHero() {
    const dash = $('#dashboard'), list = $('#dashboard-projects');
    if (!dash || !list || $('.hub-hero')) return;
    const h = new Date().getHours();
    const greet = h < 5 ? 'Burning the midnight oil' : h < 12 ? 'Good morning' : h < 18 ? 'Good afternoon' : 'Good evening';
    const hero = document.createElement('div');
    hero.className = 'hub-hero';
    hero.innerHTML = `<div class="hub-hero-mark">${ICONS.spark}</div>
      <h2>${greet}</h2>
      <p>Pick up a session or hand an agent something new.</p>
      <button type="button" class="hub-hero-start" data-new aria-label="New chat"><span>What should we work on?</span><span class="hub-hero-go" aria-hidden="true">↑</span></button>
      <div class="hub-hero-chips">
        <button type="button" class="hub-chip" data-hub-chip="inbox">Needs you <b class="hub-chip-count"></b></button>
        <button type="button" class="hub-chip" data-hub-chip="search">Search <kbd>${mod}K</kbd></button>
        <button type="button" class="hub-chip" data-hub-chip="manage">Management Hub</button>
      </div>`;
    const label = document.createElement('div');
    label.className = 'hub-section-label'; label.textContent = 'Projects';
    dash.insertBefore(hero, list); dash.insertBefore(label, list);
    hero.addEventListener('click', e => {
      const chip = e.target.closest('[data-hub-chip]'); if (!chip) return;
      const target = { inbox: '#inbox-entry', search: '#open-switcher', manage: '#open-management' }[chip.dataset.hubChip];
      $(target)?.click();
    });
    const count = $('#inbox-count'), out = $('.hub-chip-count', hero);
    const syncCount = () => { out.textContent = count && !count.hidden ? count.textContent.trim() : ''; };
    if (count) new MutationObserver(syncCount).observe(count, { attributes: true, childList: true, characterData: true, subtree: true });
    syncCount();
  }

  // ── Header gains a hairline once the content under it scrolls ──
  function trackScroll() {
    const main = $('#main'); if (!main) return;
    main.addEventListener('scroll', e => {
      const t = e.target; if (!(t instanceof Element) || t.closest('.topbar')) return;
      main.classList.toggle('hub-scrolled', t.scrollTop > 4);
    }, true);
  }

  // ── Keyboard: Ctrl/⌘B sidebar, Ctrl/⌘⇧O new chat, Alt+1–4 views, / filter, ? help ──
  const typing = el => !!el && (el.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(el.tagName));
  function bindKeys() {
    window.addEventListener('keydown', e => {
      if (e.isComposing || inTerminal(document.activeElement)) return;
      const k = e.key.toLowerCase(), cmd = e.ctrlKey || e.metaKey;
      if (cmd && !e.shiftKey && !e.altKey && k === 'b' && window.innerWidth >= 768) { e.preventDefault(); window.__hubToggleSidebar?.(); return; }
      if (cmd && e.shiftKey && !e.altKey && k === 'o') { e.preventDefault(); $('.new-chat[data-new]')?.click(); return; }
      if (e.altKey && !cmd && /^Digit[1-4]$/.test(e.code)) {
        const sw = $('#view-switch'); if (!sw || sw.hidden) return;
        const btn = $$('[data-hub-view]', sw).filter(b => !b.hidden)[Number(e.code.slice(5)) - 1];
        if (btn) { e.preventDefault(); btn.click(); }
        return;
      }
      if (cmd || e.altKey || typing(document.activeElement) || $('dialog[open]')) return;
      if (e.key === '/' && window.innerWidth >= 768) { e.preventDefault(); window.__hubExpandSidebar?.(); $('#search')?.focus(); return; }
      if (e.key === '?') { e.preventDefault(); openShortcuts(); }
    });
  }

  function init() {
    for (const step of [buildViewSwitch, buildSidebarToggle, buildResizer, buildRecents, buildPins, buildActivityPill, enhanceSearch, buildHero, trackScroll, bindKeys]) {
      try { step(); } catch (err) { console.error('shell-ui', step.name, err); }
    }
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init); else init();
})();
