// Right-hand File Viewer & Editor Sidebar for referenced files in Agent Hub.
(() => {
  'use strict';

  const $ = (sel, root = document) => root.querySelector(sel);
  const store = {
    get(k) { try { return localStorage.getItem(k); } catch { return null; } },
    set(k, v) { try { if (v === null) localStorage.removeItem(k); else localStorage.setItem(k, v); } catch {} },
  };

  const ICONS = {
    collapse: '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="4" width="18" height="16" rx="2"/><line x1="15" y1="4" x2="15" y2="20"/><polyline points="10 9 13 12 10 15"/></svg>',
    expandSidebar: '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="4" width="18" height="16" rx="2"/><line x1="15" y1="4" x2="15" y2="20"/><polyline points="11 9 8 12 11 15"/></svg>',
    wide: '<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="15 3 21 3 21 9"/><polyline points="9 21 3 21 3 15"/><line x1="21" y1="3" x2="14" y2="10"/><line x1="3" y1="21" x2="10" y2="14"/></svg>',
    copy: '<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>',
    refresh: '<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 12a9 9 0 1 1-2.64-6.36"/><polyline points="21 3 21 9 15 9"/></svg>',
  };

  const EXTRA_SYNTAX = {
    go: [
      { type: 'comment', regex: /\/\/[^\n]*|\/\*[\s\S]*?\*\// },
      { type: 'str', regex: /`[^`]*`|"(?:\\.|[^"\n])*"|'(?:\\.|[^'\n])*'/ },
      { type: 'kw', regex: /\b(?:break|case|chan|const|continue|default|defer|else|fallthrough|for|func|go|goto|if|import|interface|map|package|range|return|select|struct|switch|type|var)\b/ },
      { type: 'num', regex: /\b(?:true|false|nil|iota|\d+(?:\.\d+)?|0x[0-9a-fA-F]+)\b/ },
      { type: 'fn', regex: /\b[a-zA-Z_]\w*(?=\s*\()/ },
    ],
    rs: [
      { type: 'comment', regex: /\/\/[^\n]*|\/\*[\s\S]*?\*\// },
      { type: 'str', regex: /"(?:\\.|[^"\n])*"/ },
      { type: 'kw', regex: /\b(?:as|async|await|break|const|continue|crate|dyn|else|enum|extern|fn|for|if|impl|in|let|loop|match|mod|move|mut|pub|ref|return|self|Self|static|struct|super|trait|type|unsafe|use|where|while)\b/ },
      { type: 'num', regex: /\b(?:true|false|Some|None|Ok|Err|\d+(?:\.\d+)?|0x[0-9a-fA-F]+)\b/ },
      { type: 'fn', regex: /\b[a-zA-Z_]\w*(?=\s*[!(])/ },
    ],
    css: [
      { type: 'comment', regex: /\/\*[\s\S]*?\*\// },
      { type: 'str', regex: /"(?:\\.|[^"\n])*"|'(?:\\.|[^'\n])*'/ },
      { type: 'kw', regex: /@[a-zA-Z-]+/ },
      { type: 'fn', regex: /\b[a-z-]+(?=\s*:)/ },
      { type: 'num', regex: /#[0-9a-fA-F]{3,8}\b|-?\d+(?:\.\d+)?(?:px|rem|em|vh|vw|dvh|%|s|ms)?\b/ },
    ],
    html: [
      { type: 'comment', regex: /<!--[\s\S]*?-->/ },
      { type: 'str', regex: /"(?:\\.|[^"\n])*"|'(?:\\.|[^'\n])*'/ },
      { type: 'kw', regex: /<\/?[a-zA-Z][a-zA-Z0-9:-]*/ },
      { type: 'fn', regex: /\b[a-zA-Z_:][a-zA-Z0-9_.:-]*(?==)/ },
    ],
    yaml: [
      { type: 'comment', regex: /#[^\n]*/ },
      { type: 'str', regex: /"(?:\\.|[^"\n])*"|'(?:\\.|[^'\n])*'/ },
      { type: 'fn', regex: /^[ \t-]*[A-Za-z0-9_.-]+(?=\s*:|\s*=)/m },
      { type: 'num', regex: /\b(?:true|false|null|yes|no|-?\d+(?:\.\d+)?)\b/i },
    ],
  };

  const EXTRA_COMPILED = Object.fromEntries(
    Object.entries(EXTRA_SYNTAX).map(([key, rules]) => [
      key,
      { rules, regex: new RegExp(rules.map(r => `(${r.regex.source})`).join('|'), 'gm') },
    ])
  );

  const fv = {
    open: false,
    collapsed: false,
    wide: false,
    wrap: store.get('hub:file_sidebar.wrap') === '1',
    jumpToLineOnEdit: false,
    width: Math.min(960, Math.max(320, Number(store.get('hub:file_sidebar.width')) || 500)),
    taskId: null,
    projectId: null,
    requestedPath: '',
    lineStart: null,
    lineEnd: null,
    file: null,
    mode: 'view',
    draft: '',
    loading: false,
    saving: false,
    error: '',
    conflict: null,
    savedFlash: false,
    savedTimer: null,
    requestSeq: 0,
    viewScrollTop: 0,
    editScrollTop: 0,
    initialized: false,
    els: {},
  };

  const escapeHtml = value => (typeof window.esc === 'function'
    ? window.esc(value)
    : String(value ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c])));

  function isDirty() {
    if (!fv.file || !fv.file.editable) return false;
    const normalizedOriginal = String(fv.file.content || '').replace(/\r\n/g, '\n');
    const normalizedDraft = String(fv.draft || '').replace(/\r\n/g, '\n');
    return normalizedDraft !== normalizedOriginal;
  }

  function formatBytes(bytes) {
    const n = Number(bytes);
    if (!Number.isFinite(n)) return '';
    if (n < 1024) return `${n} B`;
    if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
    return `${(n / (1024 * 1024)).toFixed(2)} MB`;
  }

  function highlightWithExtra(code, lang) {
    const mapped = { xml: 'html', svg: 'html', c: 'go', cpp: 'go', java: 'go', kt: 'go', swift: 'go', cs: 'go' }[lang] || lang;
    const entry = EXTRA_COMPILED[mapped];
    if (!entry) {
      if (typeof window.highlightCode === 'function') return window.highlightCode(code, lang);
      return escapeHtml(code);
    }
    const { rules, regex } = entry;
    try {
      regex.lastIndex = 0;
      let out = '', last = 0;
      for (const m of code.matchAll(regex)) {
        if (m.index > last) out += escapeHtml(code.slice(last, m.index));
        let rule = null;
        for (let i = 0; i < rules.length; i++) {
          if (m[i + 1] !== undefined) { rule = rules[i]; break; }
        }
        out += rule?.type ? `<span class="tok-${rule.type}">${escapeHtml(m[0])}</span>` : escapeHtml(m[0]);
        last = m.index + m[0].length;
      }
      if (last < code.length) out += escapeHtml(code.slice(last));
      return out;
    } catch {
      return escapeHtml(code);
    }
  }

  function highlightChunked(text, lang) {
    if (!text) return '';
    // Keep chunks under highlightCode's 50k limit while honoring line boundaries.
    const lines = text.split('\n');
    const chunks = [];
    let current = [];
    let currentLen = 0;
    for (const line of lines) {
      if (current.length && currentLen + line.length + 1 > 32000) {
        chunks.push(current.join('\n'));
        current = [];
        currentLen = 0;
      }
      current.push(line);
      currentLen += line.length + 1;
    }
    if (current.length) chunks.push(current.join('\n'));

    if (chunks.length > 25) {
      // Very large files (>800 KB): render cleanly without expensive regex tokenization.
      return escapeHtml(text);
    }

    const coreLangs = new Set(['js', 'jsx', 'ts', 'tsx', 'py', 'sh', 'json', 'sql', 'diff', 'patch']);
    const mapped = { ts: 'ts', tsx: 'tsx', jsx: 'jsx' }[lang] || lang;
    return chunks.map(chunk => {
      if (coreLangs.has(mapped) && typeof window.highlightCode === 'function') {
        return window.highlightCode(chunk, mapped);
      }
      return highlightWithExtra(chunk, mapped);
    }).join('\n');
  }

  function splitHighlightedLines(highlightedHtml) {
    const rawLines = highlightedHtml.split('\n');
    const balanced = [];
    const openTags = [];
    for (const raw of rawLines) {
      const prefix = openTags.join('');
      const tagRe = /<\/?span\b[^>]*>/g;
      let match;
      while ((match = tagRe.exec(raw)) !== null) {
        if (match[0].startsWith('</')) {
          if (openTags.length) openTags.pop();
        } else {
          openTags.push(match[0]);
        }
      }
      const suffix = '</span>'.repeat(openTags.length);
      balanced.push(`${prefix}${raw}${suffix}`);
    }
    return balanced;
  }

  function buildDom() {
    if (fv.initialized) return;
    const panel = $('#file-sidebar');
    const rail = $('#file-sidebar-rail');
    if (!panel || !rail) return;

    panel.innerHTML = `
      <div class="fv-resizer" tabindex="0" role="separator" aria-orientation="vertical" aria-label="Resize file sidebar" title="Drag to resize · double-click to reset"></div>
      <header class="fv-head">
        <div class="fv-head-top">
          <div class="fv-title-wrap">
            <div class="fv-eyebrow-row">
              <span class="fv-eyebrow">FILE</span>
              <span id="fv-line-badge" class="fv-badge is-line" hidden></span>
              <span id="fv-status-pill" class="fv-badge" hidden></span>
            </div>
            <h2 id="fv-title" class="fv-title">No file selected</h2>
            <p id="fv-path" class="fv-path"></p>
          </div>
          <div class="fv-win-actions">
            <button id="fv-copy" class="icon-button" type="button" aria-label="Copy file path" title="Copy file path">${ICONS.copy}</button>
            <button id="fv-reload" class="icon-button" type="button" aria-label="Reload file from disk" title="Reload from disk">${ICONS.refresh}</button>
            <button id="fv-expand" class="icon-button" type="button" aria-label="Expand file sidebar width" aria-pressed="false" title="Expand width">${ICONS.wide}</button>
            <button id="fv-collapse" class="icon-button" type="button" aria-label="Collapse file sidebar" title="Collapse sidebar">${ICONS.collapse}</button>
            <button id="fv-close" class="icon-button" type="button" aria-label="Close file sidebar" title="Close">×</button>
          </div>
        </div>
        <div class="fv-controls">
          <div class="fv-mode-switch" role="tablist" aria-label="File mode">
            <button id="fv-mode-view" class="fv-mode-btn" type="button" role="tab" data-fv-mode="view" aria-selected="true">View</button>
            <button id="fv-mode-edit" class="fv-mode-btn" type="button" role="tab" data-fv-mode="edit" aria-selected="false">Edit</button>
            <button id="fv-mode-preview" class="fv-mode-btn" type="button" role="tab" data-fv-mode="preview" aria-selected="false" hidden>Preview</button>
          </div>
          <div class="fv-edit-actions">
            <button id="fv-wrap" class="fv-btn" type="button" aria-pressed="false" title="Toggle line wrapping">Wrap</button>
            <button id="fv-revert" class="fv-btn" type="button" hidden>Revert</button>
            <button id="fv-save" class="fv-btn fv-btn-primary" type="button" hidden>Save</button>
          </div>
        </div>
      </header>
      <div id="fv-matches-bar" class="fv-matches-bar" hidden>
        <span>Multiple matches:</span>
        <select id="fv-match-select" aria-label="Choose matching file"></select>
      </div>
      <div id="fv-banner" class="fv-banner" role="status" hidden></div>
      <div class="fv-body">
        <div id="fv-state" class="fv-state-empty" hidden></div>
        <div id="fv-view" class="fv-view" tabindex="0" aria-label="File contents"></div>
        <div id="fv-preview" class="fv-preview message-body" hidden></div>
        <div id="fv-edit-wrap" class="fv-edit-wrap" hidden>
          <textarea id="fv-editor" class="fv-editor" spellcheck="false" autocomplete="off" autocorrect="off" autocapitalize="off" aria-label="File editor"></textarea>
        </div>
      </div>
      <footer class="fv-foot">
        <div class="fv-foot-meta">
          <span id="fv-cursor-info"></span>
          <span id="fv-lang"></span>
          <span id="fv-size"></span>
        </div>
        <span id="fv-hint" class="fv-foot-hint"></span>
      </footer>
    `;

    rail.innerHTML = `
      <button id="fv-rail-expand" class="fv-rail-btn" type="button" aria-label="Expand file sidebar" title="Expand file sidebar">
        ${ICONS.expandSidebar}
        <span id="fv-rail-dirty" class="fv-rail-dirty" hidden></span>
      </button>
      <button id="fv-rail-label" class="fv-rail-label" type="button" title="Expand file sidebar"></button>
      <button id="fv-rail-close" class="fv-rail-btn" type="button" aria-label="Close file sidebar" title="Close">×</button>
    `;

    fv.els = {
      panel,
      rail,
      resizer: $('.fv-resizer', panel),
      title: $('#fv-title', panel),
      path: $('#fv-path', panel),
      lineBadge: $('#fv-line-badge', panel),
      statusPill: $('#fv-status-pill', panel),
      copy: $('#fv-copy', panel),
      reload: $('#fv-reload', panel),
      expand: $('#fv-expand', panel),
      collapse: $('#fv-collapse', panel),
      close: $('#fv-close', panel),
      modeView: $('#fv-mode-view', panel),
      modeEdit: $('#fv-mode-edit', panel),
      modePreview: $('#fv-mode-preview', panel),
      wrap: $('#fv-wrap', panel),
      revert: $('#fv-revert', panel),
      save: $('#fv-save', panel),
      matchesBar: $('#fv-matches-bar', panel),
      matchSelect: $('#fv-match-select', panel),
      banner: $('#fv-banner', panel),
      state: $('#fv-state', panel),
      view: $('#fv-view', panel),
      preview: $('#fv-preview', panel),
      editWrap: $('#fv-edit-wrap', panel),
      editor: $('#fv-editor', panel),
      cursorInfo: $('#fv-cursor-info', panel),
      lang: $('#fv-lang', panel),
      size: $('#fv-size', panel),
      hint: $('#fv-hint', panel),
      railExpand: $('#fv-rail-expand', rail),
      railDirty: $('#fv-rail-dirty', rail),
      railLabel: $('#fv-rail-label', rail),
      railClose: $('#fv-rail-close', rail),
      toggleBtn: $('#toggle-file-sidebar'),
      topbarDirty: $('#topbar-file-dirty'),
    };

    bindEvents();
    applyWidth(fv.width);
    fv.initialized = true;
  }

  function applyWidth(w) {
    const clamped = Math.round(Math.min(960, Math.max(320, w)));
    fv.width = clamped;
    document.documentElement.style.setProperty('--fv-w', `${clamped}px`);
    return clamped;
  }

  function bindEvents() {
    const e = fv.els;

    e.collapse.onclick = () => collapse();
    e.close.onclick = () => close();
    e.expand.onclick = () => toggleWide();
    e.copy.onclick = () => void copyCurrentPath();
    e.reload.onclick = () => {
      if (isDirty() && !window.confirm(`Discard unsaved changes to ${fv.file?.name || 'this file'} and reload from disk?`)) return;
      void fetchFile({ keepScroll: true });
    };
    e.save.onclick = () => void saveFile();
    e.revert.onclick = () => revertEdits();
    e.wrap.onclick = () => {
      fv.wrap = !fv.wrap;
      store.set('hub:file_sidebar.wrap', fv.wrap ? '1' : '0');
      renderVisibility();
    };

    e.railExpand.onclick = () => expand();
    e.railLabel.onclick = () => expand();
    e.railClose.onclick = () => close();
    if (e.toggleBtn) {
      e.toggleBtn.onclick = () => toggleCollapsed();
    }

    for (const btn of [e.modeView, e.modeEdit, e.modePreview]) {
      btn.onclick = () => setMode(btn.dataset.fvMode);
    }

    e.matchSelect.onchange = () => {
      const nextPath = e.matchSelect.value;
      if (!nextPath || nextPath === fv.file?.path) return;
      if (isDirty() && !window.confirm(`Discard unsaved changes to ${fv.file?.name || 'this file'}?`)) {
        e.matchSelect.value = fv.file?.path || '';
        return;
      }
      fv.requestedPath = nextPath;
      void fetchFile();
    };

    e.view.addEventListener('click', ev => {
      const ln = ev.target.closest('.fv-ln');
      if (!ln) return;
      const lineNo = Number(ln.dataset.line);
      if (!Number.isFinite(lineNo) || lineNo < 1) return;
      fv.lineStart = lineNo;
      fv.lineEnd = lineNo;
      fv.jumpToLineOnEdit = true;
      updateTargetLineHighlight();
      renderHeaderStatus();
    });

    e.view.addEventListener('dblclick', ev => {
      if (!fv.file?.editable) return;
      const lineEl = ev.target.closest('.fv-line');
      const lineNo = lineEl ? Number(lineEl.dataset.line) : null;
      if (lineNo) {
        fv.lineStart = lineNo;
        fv.lineEnd = lineNo;
        fv.jumpToLineOnEdit = true;
      }
      setMode('edit');
    });

    e.view.addEventListener('scroll', () => { fv.viewScrollTop = e.view.scrollTop; });
    e.editor.addEventListener('scroll', () => { fv.editScrollTop = e.editor.scrollTop; });

    e.editor.addEventListener('input', () => {
      fv.draft = e.editor.value;
      fv.savedFlash = false;
      renderHeaderStatus();
      updateCursorStatus();
    });
    e.editor.addEventListener('click', updateCursorStatus);
    e.editor.addEventListener('keyup', updateCursorStatus);

    e.editor.addEventListener('keydown', ev => {
      if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === 's') {
        ev.preventDefault();
        void saveFile();
        return;
      }
      if (ev.key === 'Escape') {
        e.editor.blur();
        return;
      }
      if (ev.key === 'Tab') {
        ev.preventDefault();
        const ta = e.editor;
        const start = ta.selectionStart;
        const end = ta.selectionEnd;
        const val = ta.value;
        const indent = fv.file?.language === 'go' || /\t/.test(val.slice(0, 2000)) ? '\t' : '  ';
        if (start === end && !ev.shiftKey) {
          ta.setRangeText(indent, start, end, 'end');
        } else {
          const lineStartIdx = val.lastIndexOf('\n', start - 1) + 1;
          const lineEndRaw = val.indexOf('\n', end);
          const lineEndIdx = lineEndRaw === -1 ? val.length : lineEndRaw;
          const block = val.slice(lineStartIdx, lineEndIdx);
          const lines = block.split('\n');
          let nextLines;
          if (ev.shiftKey) {
            nextLines = lines.map(l => l.startsWith('\t') ? l.slice(1) : l.startsWith('  ') ? l.slice(2) : l.replace(/^ /, ''));
          } else {
            nextLines = lines.map(l => indent + l);
          }
          const replaced = nextLines.join('\n');
          ta.setRangeText(replaced, lineStartIdx, lineEndIdx, 'select');
        }
        fv.draft = ta.value;
        renderHeaderStatus();
        updateCursorStatus();
      }
    });

    e.banner.addEventListener('click', ev => {
      const btn = ev.target.closest('[data-fv-action]');
      if (!btn) return;
      const act = btn.dataset.fvAction;
      if (act === 'reload') {
        fv.conflict = null;
        void fetchFile({ keepScroll: true });
      } else if (act === 'overwrite') {
        void saveFile({ force: true });
      } else if (act === 'retry') {
        void fetchFile();
      }
    });

    // Drag-to-resize left edge on desktop
    let startX = 0, startW = 0;
    const onMove = ev => applyWidth(startW + (startX - ev.clientX));
    const onUp = ev => {
      document.removeEventListener('pointermove', onMove);
      document.removeEventListener('pointerup', onUp);
      document.body.classList.remove('fv-resizing');
      store.set('hub:file_sidebar.width', String(applyWidth(startW + (startX - ev.clientX))));
      window.dispatchEvent(new Event('resize'));
    };
    e.resizer.addEventListener('pointerdown', ev => {
      if (ev.button !== 0 || fv.wide) return;
      ev.preventDefault();
      startX = ev.clientX;
      startW = e.panel.getBoundingClientRect().width;
      document.body.classList.add('fv-resizing');
      document.addEventListener('pointermove', onMove);
      document.addEventListener('pointerup', onUp);
    });
    e.resizer.addEventListener('dblclick', () => {
      store.set('hub:file_sidebar.width', String(applyWidth(500)));
    });
    e.resizer.addEventListener('keydown', ev => {
      if (ev.key !== 'ArrowLeft' && ev.key !== 'ArrowRight') return;
      ev.preventDefault();
      const delta = ev.key === 'ArrowLeft' ? 20 : -20;
      store.set('hub:file_sidebar.width', String(applyWidth(fv.width + delta)));
    });

    window.addEventListener('keydown', ev => {
      if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === 's' && fv.open && !fv.collapsed && fv.mode === 'edit') {
        if (e.panel.contains(document.activeElement)) {
          ev.preventDefault();
          void saveFile();
        }
      }
    });

    window.addEventListener('beforeunload', ev => {
      if (fv.open && isDirty()) {
        ev.preventDefault();
        ev.returnValue = '';
      }
    });

    const chatEl = $('#chat');
    if (chatEl && typeof MutationObserver !== 'undefined') {
      new MutationObserver(() => renderVisibility()).observe(chatEl, {
        attributes: true,
        attributeFilter: ['hidden'],
      });
    }
  }

  function effectiveContextVisible() {
    const chat = $('#chat');
    return Boolean(chat && !chat.hidden);
  }

  function renderVisibility() {
    if (!fv.initialized) buildDom();
    const e = fv.els;
    const shell = $('.shell');
    const active = fv.open && effectiveContextVisible();

    if (!active) {
      const hadSidebar = shell?.classList.contains('has-file-sidebar');
      e.panel.hidden = true;
      e.rail.hidden = true;
      e.panel.classList.remove('is-wide');
      shell?.classList.remove('file-sidebar-wide', 'has-file-sidebar');
      if (hadSidebar) window.dispatchEvent(new Event('resize'));
      if (e.toggleBtn) {
        e.toggleBtn.hidden = true;
        e.toggleBtn.setAttribute('aria-expanded', 'false');
      }
      return;
    }

    const showPanel = !fv.collapsed;
    const hadSidebar = shell?.classList.contains('has-file-sidebar');
    e.panel.hidden = !showPanel;
    e.rail.hidden = showPanel;
    e.panel.classList.toggle('is-wide', showPanel && fv.wide);
    e.panel.classList.toggle('is-wrapped', Boolean(fv.wrap));
    if (e.wrap) e.wrap.setAttribute('aria-pressed', String(Boolean(fv.wrap)));
    shell?.classList.toggle('has-file-sidebar', showPanel);
    shell?.classList.toggle('file-sidebar-wide', showPanel && fv.wide);
    if (Boolean(hadSidebar) !== showPanel) window.dispatchEvent(new Event('resize'));
    e.expand.setAttribute('aria-pressed', String(Boolean(fv.wide)));

    if (e.toggleBtn) {
      e.toggleBtn.hidden = false;
      e.toggleBtn.setAttribute('aria-expanded', String(showPanel));
      const labelName = fv.file?.name || fv.requestedPath.split('/').pop() || 'file';
      e.toggleBtn.title = `${showPanel ? 'Collapse' : 'Expand'} file sidebar · ${labelName}`;
    }

    const dirty = isDirty();
    if (e.topbarDirty) e.topbarDirty.hidden = !dirty;
    if (e.railDirty) e.railDirty.hidden = !dirty;
    if (e.railLabel) {
      const name = fv.file?.name || fv.requestedPath.split('/').pop() || 'File';
      e.railLabel.textContent = dirty ? `● ${name}` : name;
      e.railLabel.title = `Expand ${fv.file?.display_path || name}`;
    }

    // Highlight matching active link chips inside chat messages.
    const activePath = fv.file?.path || '';
    document.querySelectorAll('a.file-ref-link.is-active-file, a.file-link.is-active-file').forEach(el => {
      el.classList.remove('is-active-file');
    });
    if (activePath) {
      document.querySelectorAll('a.file-ref-link, a.file-link').forEach(el => {
        const p = el.dataset.filePath || '';
        if (p && (p === activePath || activePath.endsWith('/' + p))) {
          el.classList.add('is-active-file');
        }
      });
    }
  }

  function renderHeaderStatus() {
    const e = fv.els;
    const dirty = isDirty();

    if (fv.lineStart) {
      e.lineBadge.textContent = fv.lineEnd && fv.lineEnd !== fv.lineStart ? `L${fv.lineStart}–${fv.lineEnd}` : `L${fv.lineStart}`;
      e.lineBadge.hidden = false;
    } else {
      e.lineBadge.hidden = true;
    }

    if (fv.saving) {
      e.statusPill.textContent = 'Saving…';
      e.statusPill.className = 'fv-badge';
      e.statusPill.hidden = false;
    } else if (fv.conflict) {
      e.statusPill.textContent = 'Conflict';
      e.statusPill.className = 'fv-badge is-dirty';
      e.statusPill.hidden = false;
    } else if (dirty) {
      e.statusPill.textContent = 'Unsaved';
      e.statusPill.className = 'fv-badge is-dirty';
      e.statusPill.hidden = false;
    } else if (fv.savedFlash) {
      e.statusPill.textContent = 'Saved';
      e.statusPill.className = 'fv-badge is-saved';
      e.statusPill.hidden = false;
    } else if (fv.file && !fv.file.editable) {
      e.statusPill.textContent = 'Read-only';
      e.statusPill.className = 'fv-badge is-ro';
      e.statusPill.hidden = false;
    } else {
      e.statusPill.hidden = true;
    }

    e.save.hidden = !(fv.mode === 'edit' || dirty);
    e.save.disabled = fv.saving || !dirty || !fv.file?.editable;
    e.save.textContent = fv.saving ? 'Saving…' : 'Save';
    e.revert.hidden = !dirty || fv.saving;

    if (e.topbarDirty) e.topbarDirty.hidden = !dirty;
    if (e.railDirty) e.railDirty.hidden = !dirty;
    if (e.railLabel && fv.file) {
      e.railLabel.textContent = dirty ? `● ${fv.file.name}` : fv.file.name;
    }
  }

  function updateTargetLineHighlight() {
    const e = fv.els;
    if (!e.view) return;
    e.view.querySelectorAll('.fv-line.is-target').forEach(row => row.classList.remove('is-target'));
    if (!fv.lineStart) return;
    const end = fv.lineEnd || fv.lineStart;
    for (let n = fv.lineStart; n <= end; n++) {
      const row = e.view.querySelector(`.fv-line[data-line="${n}"]`);
      if (row) row.classList.add('is-target');
    }
  }

  function scrollToTargetLine() {
    const e = fv.els;
    if (!fv.lineStart || !e.view) return;
    const row = e.view.querySelector(`.fv-line[data-line="${fv.lineStart}"]`);
    if (row) {
      requestAnimationFrame(() => row.scrollIntoView({ block: 'center' }));
    }
  }

  function updateCursorStatus() {
    const e = fv.els;
    if (!fv.file) {
      e.cursorInfo.textContent = '';
      return;
    }
    if (fv.mode === 'edit') {
      const ta = e.editor;
      const pos = ta.selectionStart || 0;
      const before = ta.value.slice(0, pos);
      const line = before.split('\n').length;
      const lastNl = before.lastIndexOf('\n');
      const col = pos - lastNl;
      e.cursorInfo.textContent = `Ln ${line}, Col ${col}`;
    } else {
      const count = fv.file.line_count || 1;
      e.cursorInfo.textContent = `${count} line${count === 1 ? '' : 's'}`;
    }
  }

  function renderCodeView() {
    const e = fv.els;
    const content = isDirty() ? fv.draft : (fv.file?.content ?? '');
    const highlighted = highlightChunked(content, fv.file?.language || 'text');
    const lines = splitHighlightedLines(highlighted);
    const start = fv.lineStart || 0;
    const end = fv.lineEnd || start;
    const markup = lines.map((lineHtml, idx) => {
      const ln = idx + 1;
      const target = start > 0 && ln >= start && ln <= end;
      return `<div class="fv-line${target ? ' is-target' : ''}" data-line="${ln}"><span class="fv-ln" data-line="${ln}">${ln}</span><span class="fv-code">${lineHtml || ' '}</span></div>`;
    }).join('');
    e.view.innerHTML = `<div class="fv-lines">${markup}</div>`;
  }

  function renderMarkdownPreview() {
    const e = fv.els;
    const content = isDirty() ? fv.draft : (fv.file?.content ?? '');
    if (typeof window.markdown === 'function') {
      e.preview.innerHTML = window.markdown(content);
    } else {
      e.preview.textContent = content;
    }
  }

  function renderBody() {
    const e = fv.els;
    if (fv.loading && !fv.file) {
      e.state.textContent = 'Loading file…';
      e.state.hidden = false;
      e.view.hidden = true;
      e.preview.hidden = true;
      e.editWrap.hidden = true;
      return;
    }
    if (fv.error && !fv.file) {
      e.state.innerHTML = `<p>${escapeHtml(fv.error)}</p><p style="margin-top:10px"><button type="button" class="fv-btn" id="fv-retry-btn">Retry</button></p>`;
      e.state.hidden = false;
      e.view.hidden = true;
      e.preview.hidden = true;
      e.editWrap.hidden = true;
      const retryBtn = $('#fv-retry-btn', e.state);
      if (retryBtn) retryBtn.onclick = () => void fetchFile();
      return;
    }
    if (!fv.file) {
      e.state.textContent = 'Click any file referenced by an agent to inspect or edit it.';
      e.state.hidden = false;
      e.view.hidden = true;
      e.preview.hidden = true;
      e.editWrap.hidden = true;
      return;
    }

    e.state.hidden = true;
    const isMd = ['md', 'mdx'].includes(fv.file.language);
    e.modePreview.hidden = !isMd;
    e.modeEdit.disabled = !fv.file.editable;
    e.modeEdit.title = fv.file.editable ? 'Edit file' : (fv.file.read_only_reason || 'Read-only');

    if (fv.mode === 'preview' && !isMd) fv.mode = 'view';
    if (fv.mode === 'edit' && !fv.file.editable) fv.mode = 'view';

    e.modeView.setAttribute('aria-selected', String(fv.mode === 'view'));
    e.modeEdit.setAttribute('aria-selected', String(fv.mode === 'edit'));
    e.modePreview.setAttribute('aria-selected', String(fv.mode === 'preview'));

    e.view.hidden = fv.mode !== 'view';
    e.preview.hidden = fv.mode !== 'preview';
    e.editWrap.hidden = fv.mode !== 'edit';

    if (fv.mode === 'view') {
      renderCodeView();
      if (fv.lineStart) scrollToTargetLine();
      else e.view.scrollTop = fv.viewScrollTop;
    } else if (fv.mode === 'preview') {
      renderMarkdownPreview();
    } else if (fv.mode === 'edit') {
      if (e.editor.value !== fv.draft) {
        e.editor.value = fv.draft;
      }
      if (fv.jumpToLineOnEdit && fv.lineStart) {
        fv.jumpToLineOnEdit = false;
        const lines = fv.draft.split('\n');
        const targetIdx = Math.min(Math.max(0, fv.lineStart - 1), lines.length - 1);
        let offset = 0;
        for (let i = 0; i < targetIdx; i++) offset += lines[i].length + 1;
        requestAnimationFrame(() => {
          e.editor.focus();
          e.editor.setSelectionRange(offset, offset);
          const lineHeight = parseFloat(getComputedStyle(e.editor).lineHeight) || 21;
          e.editor.scrollTop = Math.max(0, targetIdx * lineHeight - e.editor.clientHeight / 3);
          updateCursorStatus();
        });
      } else if (document.activeElement !== e.editor) {
        requestAnimationFrame(() => {
          e.editor.focus();
          e.editor.scrollTop = fv.editScrollTop;
          updateCursorStatus();
        });
      }
    }
    updateCursorStatus();
  }

  function renderAll() {
    if (!fv.initialized) buildDom();
    renderVisibility();
    const e = fv.els;

    if (fv.file) {
      e.title.textContent = fv.file.name || 'File';
      e.title.title = fv.file.path || '';
      e.path.textContent = fv.file.display_path || fv.file.path || '';
      e.path.title = fv.file.path || '';
      e.lang.textContent = (fv.file.language || 'text').toUpperCase();
      e.size.textContent = formatBytes(fv.file.size);
    } else {
      const fallbackName = fv.requestedPath.split('/').pop() || 'Loading…';
      e.title.textContent = fv.loading ? fallbackName : 'File unavailable';
      e.path.textContent = fv.requestedPath || '';
      e.lang.textContent = '';
      e.size.textContent = '';
    }

    // Multiple matches selector
    const matches = Array.isArray(fv.file?.matches) ? fv.file.matches : [];
    if (matches.length > 1) {
      e.matchSelect.innerHTML = matches.map(m => `<option value="${escapeHtml(m.path)}">${escapeHtml(m.display_path || m.path)}</option>`).join('');
      e.matchSelect.value = fv.file.path;
      e.matchesBar.hidden = false;
    } else {
      e.matchesBar.hidden = true;
    }

    // Banner (conflict, error while file loaded, or read-only note)
    if (fv.conflict) {
      e.banner.className = 'fv-banner is-error';
      e.banner.innerHTML = `<span>${escapeHtml(fv.conflict.message)}</span><div class="fv-banner-actions"><button type="button" class="fv-btn" data-fv-action="reload">Reload disk</button><button type="button" class="fv-btn fv-btn-primary" data-fv-action="overwrite">Overwrite</button></div>`;
      e.banner.hidden = false;
    } else if (fv.error && fv.file) {
      e.banner.className = 'fv-banner is-error';
      e.banner.innerHTML = `<span>${escapeHtml(fv.error)}</span>`;
      e.banner.hidden = false;
    } else if (fv.file?.read_only_reason) {
      e.banner.className = 'fv-banner';
      e.banner.innerHTML = `<span>${escapeHtml(fv.file.read_only_reason)}</span>`;
      e.banner.hidden = false;
    } else {
      e.banner.hidden = true;
    }

    e.hint.textContent = fv.mode === 'edit'
      ? (/Mac|iPhone|iPad/.test(navigator.platform || '') ? '⌘S to save · Esc blur' : 'Ctrl+S to save · Esc blur')
      : fv.file?.editable ? 'Click Edit or double-click a line' : 'Read-only view';

    renderHeaderStatus();
    renderBody();
  }

  function setMode(nextMode) {
    if (!['view', 'edit', 'preview'].includes(nextMode)) return;
    if (nextMode === 'edit' && !fv.file?.editable) return;
    if (fv.mode === 'edit' && fv.els.editor) {
      fv.draft = fv.els.editor.value;
      fv.editScrollTop = fv.els.editor.scrollTop;
    }
    fv.mode = nextMode;
    renderHeaderStatus();
    renderBody();
    fv.els.hint.textContent = fv.mode === 'edit'
      ? (/Mac|iPhone|iPad/.test(navigator.platform || '') ? '⌘S to save · Esc blur' : 'Ctrl+S to save · Esc blur')
      : fv.file?.editable ? 'Click Edit or double-click a line' : 'Read-only view';
  }

  function revertEdits() {
    if (!fv.file) return;
    fv.draft = fv.file.content || '';
    fv.conflict = null;
    fv.error = '';
    if (fv.els.editor) fv.els.editor.value = fv.draft;
    renderAll();
    window.notify?.('Reverted unsaved changes');
  }

  async function fetchFile(options = {}) {
    const seq = ++fv.requestSeq;
    fv.loading = true;
    fv.error = '';
    fv.conflict = null;
    if (!options.keepScroll) {
      fv.viewScrollTop = 0;
      fv.editScrollTop = 0;
    }
    renderAll();

    const params = new URLSearchParams({ path: fv.requestedPath });
    if (fv.projectId) params.set('projectId', fv.projectId);
    const endpoint = fv.taskId
      ? `/api/conversations/${encodeURIComponent(fv.taskId)}/file?${params}`
      : `/api/files?${params}`;

    try {
      const data = await window.api(endpoint);
      if (seq !== fv.requestSeq) return;
      fv.file = data;
      fv.draft = data.content || '';
      if (data.line_start && !fv.lineStart) fv.lineStart = data.line_start;
      if (data.line_end && !fv.lineEnd) fv.lineEnd = data.line_end;
      if (fv.lineStart) fv.jumpToLineOnEdit = true;
      if (fv.mode === 'edit' && !data.editable) fv.mode = 'view';
      fv.error = '';
    } catch (err) {
      if (seq !== fv.requestSeq) return;
      fv.error = err?.message || 'Failed to load file.';
      if (!options.keepExistingOnError) fv.file = null;
    } finally {
      if (seq === fv.requestSeq) {
        fv.loading = false;
        renderAll();
      }
    }
  }

  async function saveFile(options = {}) {
    if (!fv.file || !fv.file.editable || fv.saving) return;
    if (fv.mode === 'edit' && fv.els.editor) {
      fv.draft = fv.els.editor.value;
    }
    fv.saving = true;
    fv.error = '';
    fv.conflict = null;
    renderHeaderStatus();

    const body = {
      path: fv.file.path,
      content: fv.draft,
      expectedSha256: fv.file.sha256 || null,
      force: Boolean(options.force),
    };
    if (fv.taskId) body.taskId = fv.taskId;
    if (fv.projectId) body.projectId = fv.projectId;

    const endpoint = fv.taskId
      ? `/api/conversations/${encodeURIComponent(fv.taskId)}/file`
      : '/api/files';

    try {
      const selStart = fv.els.editor?.selectionStart;
      const selEnd = fv.els.editor?.selectionEnd;
      const edScroll = fv.els.editor?.scrollTop;
      const updated = await window.api(endpoint, body, 'POST');
      fv.file = { ...fv.file, ...updated };
      fv.draft = updated.content ?? fv.draft;
      fv.conflict = null;
      fv.error = '';
      fv.savedFlash = true;
      clearTimeout(fv.savedTimer);
      fv.savedTimer = setTimeout(() => {
        fv.savedFlash = false;
        renderHeaderStatus();
      }, 2200);
      renderAll();
      if (fv.mode === 'edit' && fv.els.editor && typeof selStart === 'number') {
        fv.els.editor.setSelectionRange(selStart, selEnd ?? selStart);
        if (typeof edScroll === 'number') fv.els.editor.scrollTop = edScroll;
      }
      window.notify?.(`Saved ${fv.file.name}`);
    } catch (err) {
      if (err?.status === 409) {
        fv.conflict = { message: err.message || 'File changed on disk since you opened it.' };
      } else {
        fv.error = err?.message || 'Failed to save file.';
      }
      renderAll();
    } finally {
      fv.saving = false;
      renderHeaderStatus();
    }
  }

  async function copyCurrentPath() {
    const target = fv.file?.path || fv.requestedPath;
    if (!target) return;
    const suffix = fv.lineStart
      ? (fv.lineEnd && fv.lineEnd !== fv.lineStart ? `#L${fv.lineStart}-L${fv.lineEnd}` : `#L${fv.lineStart}`)
      : '';
    const full = `${target}${suffix}`;
    if (typeof window.copyToClipboard === 'function') {
      const ok = await window.copyToClipboard(full);
      if (ok) window.notify?.(`Path copied: ${full}`);
      else window.notify?.('Copy unavailable.');
    }
  }

  function handleSubagentLayoutOnOpen() {
    if (window.state?.subagentViewer?.expanded) {
      window.state.subagentViewer.expanded = false;
      window.renderSubagentViewer?.();
    }
    if (window.innerWidth < 1420 && window.state?.subagentViewer && !window.state.subagentViewer.panelCollapsed) {
      // Keep conversation readable by collapsing the subagent list panel on narrower desktops.
      const subPanel = $('#subagent-panel');
      if (subPanel && !subPanel.hidden) {
        window.state.subagentViewer.panelCollapsed = true;
        window.renderSubagents?.();
      }
    }
  }

  async function open(opts = {}) {
    if (!fv.initialized) buildDom();
    const rawPath = String(opts.path || opts.rawUrl || '').trim();
    if (!rawPath) return;

    const taskId = opts.taskId ?? (window.state?.selected && !window.state?.draft ? window.state.selected : null);
    const projectId = opts.projectId ?? (window.state?.draft?.project_id || window.state?.threads?.find(t => t.id === taskId)?.project_id || null);

    const sameTarget = fv.open && fv.file && (
      fv.requestedPath === rawPath ||
      fv.file.path === rawPath ||
      fv.file.display_path === rawPath
    );

    if (sameTarget) {
      fv.collapsed = false;
      if (opts.lineStart) {
        fv.lineStart = opts.lineStart;
        fv.lineEnd = opts.lineEnd || opts.lineStart;
        fv.jumpToLineOnEdit = true;
      }
      handleSubagentLayoutOnOpen();
      renderAll();
      if (fv.mode === 'view' && fv.lineStart) scrollToTargetLine();
      return;
    }

    if (fv.open && isDirty()) {
      const nextName = rawPath.split('/').pop() || rawPath;
      if (!window.confirm(`Discard unsaved changes to ${fv.file?.name || 'current file'} and open ${nextName}?`)) {
        return;
      }
    }

    fv.open = true;
    fv.collapsed = false;
    fv.taskId = taskId;
    fv.projectId = projectId;
    fv.requestedPath = rawPath;
    fv.lineStart = opts.lineStart || null;
    fv.lineEnd = opts.lineEnd || opts.lineStart || null;
    fv.file = null;
    fv.draft = '';
    fv.mode = 'view';
    fv.savedFlash = false;
    handleSubagentLayoutOnOpen();
    await fetchFile();
  }

  function collapse() {
    if (!fv.open) return;
    if (fv.mode === 'edit' && fv.els.editor) {
      fv.draft = fv.els.editor.value;
      fv.editScrollTop = fv.els.editor.scrollTop;
    } else if (fv.els.view) {
      fv.viewScrollTop = fv.els.view.scrollTop;
    }
    fv.collapsed = true;
    renderVisibility();
  }

  function expand() {
    if (!fv.open) return;
    fv.collapsed = false;
    handleSubagentLayoutOnOpen();
    renderAll();
  }

  function toggleCollapsed() {
    if (!fv.open) return;
    if (fv.collapsed) expand();
    else collapse();
  }

  function toggleWide() {
    if (!fv.open) return;
    fv.wide = !fv.wide;
    renderVisibility();
  }

  function close(force = false) {
    if (!fv.open) return;
    if (!force && isDirty()) {
      if (!window.confirm(`You have unsaved edits to ${fv.file?.name || 'this file'}. Discard changes and close?`)) {
        return;
      }
    }
    fv.requestSeq++;
    fv.open = false;
    fv.collapsed = false;
    fv.wide = false;
    fv.file = null;
    fv.draft = '';
    fv.error = '';
    fv.conflict = null;
    fv.loading = false;
    fv.saving = false;
    fv.requestedPath = '';
    fv.lineStart = null;
    fv.lineEnd = null;
    renderVisibility();
  }

  function syncContext() {
    if (!fv.initialized) buildDom();
    renderVisibility();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', buildDom);
  } else {
    buildDom();
  }

  window.HubFileViewer = {
    open,
    close,
    collapse,
    expand,
    toggleCollapsed,
    toggleWide,
    setMode,
    save: saveFile,
    revert: revertEdits,
    syncContext,
    isDirty,
    getState: () => ({ ...fv, els: undefined }),
  };
})();
