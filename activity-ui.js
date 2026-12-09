/* Activity details are native controls; tool calls mapped to common classifications. */
(() => {
  const escape = value => String(value ?? '').replace(/[&<>"']/g, char => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[char]));

  const ICONS = {
    'Git': `<svg class="activity-icon" viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="4" cy="4" r="2"/><circle cx="12" cy="6" r="2"/><circle cx="4" cy="12" r="2"/><path d="M4 6v4M4 8c2 0 4-1 6-2"/></svg>`,
    'Search': `<svg class="activity-icon" viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="6.5" cy="6.5" r="4"/><path d="M9.5 9.5l4 4"/></svg>`,
    'Read': `<svg class="activity-icon" viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2.5 3.5A1.5 1.5 0 0 1 4 2h8a1.5 1.5 0 0 1 1.5 1.5v10.5l-3-1.5-2.5 1.5-4-2.5H4a1.5 1.5 0 0 1-1.5-1.5V3.5z"/><path d="M5 5.5h6M5 8h4"/></svg>`,
    'Edit': `<svg class="activity-icon" viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M11 2l3 3L5 14H2v-3L11 2z"/></svg>`,
    'Command': `<svg class="activity-icon" viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="2" y="3" width="12" height="10" rx="2"/><path d="M5 6.5l2 1.5-2 1.5M8.5 9.5h2.5"/></svg>`,
    'Test': `<svg class="activity-icon" viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 2h4M7 2v4L4 12a1.5 1.5 0 0 0 1.5 2h5a1.5 1.5 0 0 0 1.5-2L9 6V2"/></svg>`,
    'Build': `<svg class="activity-icon" viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M13.5 2.5a2.12 2.12 0 0 0-3 0L3 10l-1 4 4-1 7.5-7.5a2.12 2.12 0 0 0 0-3zM9.5 4.5l2 2"/></svg>`,
    'Agent': `<svg class="activity-icon" viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="5" width="10" height="8" rx="2"/><circle cx="6" cy="9" r="1" fill="currentColor"/><circle cx="10" cy="9" r="1" fill="currentColor"/><path d="M8 2v3M5 2h6"/></svg>`,
    'Question': `<svg class="activity-icon" viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="8" cy="8" r="6"/><path d="M6.5 6.5a1.5 1.5 0 0 1 2.8.6c0 .9-.8 1.4-1.3 1.9"/><circle cx="8" cy="11.5" r=".75" fill="currentColor"/></svg>`,
    'Browser': `<svg class="activity-icon" viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="8" cy="8" r="6"/><path d="M2 8h12M8 2a9 9 0 0 1 3 6 9 9 0 0 1-3-6 9 9 0 0 1 3-6z"/></svg>`,
    'Schedule': `<svg class="activity-icon" viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="8" cy="8" r="6"/><path d="M8 4.5V8l2.5 1.5"/></svg>`,
    'Image': `<svg class="activity-icon" viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="2.5" y="2.5" width="11" height="11" rx="2"/><circle cx="6" cy="6" r="1.25"/><path d="M13.5 10.5l-3-3-5 5"/></svg>`,
    'MCP': `<svg class="activity-icon" viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 2v3M10 2v3M4 5h8v4a4 4 0 0 1-8 0V5zM8 13v2"/></svg>`,
    'Tool': `<svg class="activity-icon" viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="8" cy="8" r="3"/><path d="M8 2v1.5M8 12.5V14M2 8h1.5M12.5 8H14M3.8 3.8l1 1M11.2 11.2l1 1M3.8 12.2l1-1M11.2 4.8l1-1"/></svg>`,
  };

  function iconFor(classification) {
    return ICONS[classification] || ICONS['Tool'];
  }

  function extractInput(raw, activityItem) {
    if (activityItem && activityItem.input !== undefined) {
      return activityItem.input;
    }
    if (!raw) return {};
    if (typeof raw === 'string') {
      try {
        raw = JSON.parse(raw);
      } catch {
        return raw;
      }
    }
    if (raw && typeof raw === 'object') {
      const call = raw.call || raw;
      const payload = call.payload || call.item || call;
      if (payload && typeof payload === 'object') {
        if (payload.arguments !== undefined) return payload.arguments;
        if (payload.input !== undefined) return payload.input;
        if (payload.command !== undefined) return {command: payload.command};
        if (payload.CommandLine !== undefined) return {CommandLine: payload.CommandLine};
      }
      if (raw.step_update?.tool_info?.parameters !== undefined) {
        return raw.step_update.tool_info.parameters;
      }
      if (raw.event?.input !== undefined) {
        return raw.event.input;
      }
      const copy = {...raw};
      delete copy.output;
      delete copy.aggregated_output;
      delete copy.result;
      delete copy.raw_output;
      return copy;
    }
    return raw;
  }

  function formatToolAndInput(fullTool, input) {
    const header = `Tool: ${fullTool || 'tool'}\nInput:`;
    let body = '{}';
    if (input !== undefined && input !== null && input !== '') {
      if (typeof input === 'string') {
        try {
          const parsed = JSON.parse(input);
          body = JSON.stringify(parsed, null, 2);
        } catch {
          body = input;
        }
      } else {
        body = JSON.stringify(input, null, 2);
      }
    }
    return `${header}\n${body}`;
  }

  function markup(message) {
    const item = message.activity || {};
    const classification = item.classification || item.category || 'Tool';
    const toolName = item.tool || item.summary || 'tool';
    const fullTool = item.full_tool || item.tool || toolName;
    const input = extractInput(message.raw, item);
    const icon = iconFor(classification);
    const title = `${classification} · ${toolName}${item.outcome ? ' · ' + item.outcome : ''}`;
    const formatted = formatToolAndInput(fullTool, input);
    return `<details class="activity activity-row${item.failed ? ' activity-failed' : ''}" data-message="${escape(message.id)}" data-call="${escape(item.call_id || '')}" data-phase="${escape(item.phase || '')}" data-classification="${escape(classification)}" data-tool="${escape(toolName)}"><summary title="${escape(title)}">${icon}<span class="activity-classification">${escape(classification)}</span><span class="activity-tool">${escape(toolName)}</span>${item.failed ? '<span class="activity-failed-badge">failed</span>' : ''}</summary><pre class="activity-input">${escape(formatted)}</pre></details>`;
  }

  function promptMarkup(message) {
    const item = message.prompt || {};
    const live = Boolean(message.live);
    const heading = item.kind === 'permission' ? 'Confirmation' : 'Question';
    const answers = Array.isArray(item.answers) ? item.answers : [];
    const questions = Array.isArray(item.questions) ? item.questions : [];
    const blocks = questions.map((question, index) => {
      const answer = answers[index]?.answer || (questions.length === 1 ? item.answer || '' : '');
      const choices = (Array.isArray(question.options) ? question.options : []).map((option, position) => {
        const label = String(option.label || '');
        const description = String(option.description || '');
        const picked = Boolean(answer) && answer === label;
        const body = `<span class="prompt-key" aria-hidden="true">${position + 1}</span><span class="prompt-choice-body"><span class="prompt-choice-label">${escape(label)}</span>${description ? `<span class="prompt-choice-description">${escape(description)}</span>` : ''}</span>`;
        if (!live) return `<li class="prompt-choice${picked ? ' prompt-picked' : ''}">${body}</li>`;
        return `<li><button type="button" class="prompt-choice" data-prompt="${escape(item.id || '')}" data-prompt-choice="${position}">${body}</button></li>`;
      }).join('');
      const question_ = question.question || item.question || '';
      return `<li class="prompt-block">${question.header ? `<p class="prompt-header">${escape(question.header)}</p>` : ''}${question_ ? `<p class="prompt-question">${escape(question_)}</p>` : ''}${choices ? `<ol class="prompt-choices">${choices}</ol>` : ''}</li>`;
    }).join('');
    const notice = blocks ? '' : `<li class="prompt-block"><p class="prompt-question">${escape(item.summary || item.question || message.text || '')}</p>${item.detail ? `<p class="prompt-detail">${escape(item.detail)}</p>` : ''}</li>`;
    const answered = answers.map(entry => entry.answer).filter(Boolean).join(' · ') || (live ? '' : item.answer || '');
    const note = live
      ? (item.hosted
          ? (item.transport === 'hub'
              ? 'Choose an option to answer and continue.'
              : 'Choosing an answer types its number into the live terminal. Answer with custom text in the terminal instead.')
          : escape(item.reason || 'Answer this prompt in the terminal.'))
      : (answered ? `<span class="prompt-answer">${item.assumed ? 'Answered automatically' : 'Answered'} · ${escape(answered)}</span>` : 'No answer was recorded.');
    const link = live && !item.hosted && item.terminal ? ' <button type="button" class="prompt-link" data-prompt-terminal="1">Open terminal</button>' : '';
    const dismiss = live ? ` <button type="button" class="prompt-link prompt-dismiss" data-prompt-dismiss="${escape(item.id || '')}">Dismiss</button>` : '';
    return `<article class="prompt${live ? ' prompt-live' : ''}${item.kind === 'permission' ? ' prompt-permission' : ''}" data-message="${escape(message.id)}" data-prompt-id="${escape(item.id || '')}" aria-label="${escape(heading)}">`
      + `<p class="prompt-head">${escape(heading)}${live ? '<span class="prompt-badge">Waiting</span>' : ''}</p>`
      + `<ol class="prompt-blocks">${blocks || notice}</ol>`
      + `<p class="prompt-note">${note}${link}${dismiss}</p>`
      + '</article>';
  }

  function processSegment(container, segment) {
    let existingGroup = null;
    const items = [];

    for (const el of segment) {
      if (el.classList.contains('activity-group')) {
        if (!existingGroup) existingGroup = el;
        const history = el.querySelector('.activity-history');
        if (history) {
          items.push(...[...history.children].filter(c => c.matches('details.activity-row')));
        }
      } else if (el.matches('details.activity-row')) {
        items.push(el);
      }
    }

    // Pair adjacent call and result items that share call_id
    for (let i = 0; i < items.length - 1; i++) {
      const prev = items[i];
      const curr = items[i + 1];
      if (prev.dataset.call && prev.dataset.call === curr.dataset.call && prev.dataset.phase === 'call' && curr.dataset.phase === 'result') {
        const failed = prev.classList.contains('activity-failed') || curr.classList.contains('activity-failed');
        prev.classList.toggle('activity-failed', failed);
        prev.dataset.phase = 'result';
        if (failed && !prev.querySelector('.activity-failed-badge')) {
          const badge = document.createElement('span');
          badge.className = 'activity-failed-badge';
          badge.textContent = 'failed';
          prev.querySelector('summary')?.append(badge);
        }
        const currSummary = curr.querySelector('summary');
        if (currSummary && currSummary.title) {
          const prevSummary = prev.querySelector('summary');
          if (prevSummary) prevSummary.title = currSummary.title;
        }
        curr.remove();
        items.splice(i + 1, 1);
        i--;
      }
    }

    if (items.length === 0) {
      if (existingGroup) existingGroup.remove();
      for (const el of segment) {
        if (el.parentElement === container) el.remove();
      }
      return;
    }

    if (items.length === 1) {
      const single = items[0];
      if (existingGroup) {
        existingGroup.replaceWith(single);
      }
      for (const el of segment) {
        if (el !== single && el.parentElement === container) {
          el.remove();
        }
      }
      return;
    }

    // items.length >= 2: group them
    let group = existingGroup;
    if (!group) {
      group = document.createElement('details');
      group.className = 'activity activity-row activity-group';
      group.open = false;
      segment[0].before(group);
    } else if (segment[0] !== group && segment[0].parentElement === container) {
      segment[0].before(group);
    }

    let summary = group.querySelector(':scope > summary');
    if (!summary) {
      summary = document.createElement('summary');
      summary.className = 'activity-group-summary';
      group.prepend(summary);
    }

    let history = group.querySelector(':scope > .activity-history');
    if (!history) {
      history = document.createElement('div');
      history.className = 'activity-history';
      group.append(history);
    }

    for (const item of items) {
      if (item.parentElement !== history) {
        history.append(item);
      }
    }

    for (const el of segment) {
      if (el !== group && el.parentElement === container) {
        el.remove();
      }
    }

    const latest = items[items.length - 1];
    const latestIcon = latest.querySelector('.activity-icon')?.outerHTML || iconFor(latest.dataset.classification || 'Tool');
    const latestClassification = latest.querySelector('.activity-classification')?.textContent || latest.dataset.classification || 'Tool';
    const latestTool = latest.querySelector('.activity-tool')?.textContent || latest.dataset.tool || 'tool';
    const anyFailed = items.some(item => item.classList.contains('activity-failed'));
    const count = items.length;
    const title = `${count} tool calls · Latest: ${latestClassification} · ${latestTool}${anyFailed ? ' · failed' : ''}`;

    group.classList.toggle('activity-failed', anyFailed);
    group.dataset.message = latest.dataset.message || '';
    group.dataset.call = latest.dataset.call || '';
    group.dataset.phase = latest.dataset.phase || '';

    summary.title = title;
    summary.innerHTML = `<span class="activity-group-collapsed">${latestIcon}<span class="activity-classification">${escape(latestClassification)}</span><span class="activity-tool">${escape(latestTool)}</span></span>`
      + `<span class="activity-group-expanded">${iconFor('Tool')}<span class="activity-classification">Tool calls</span></span>`
      + (anyFailed ? '<span class="activity-failed-badge">failed</span>' : '')
      + `<span class="activity-count" title="${count} tool calls">${count}</span>`;
  }

  function groupAdjacent(container) {
    if (!container) return;
    const children = [...container.children];
    const segments = [];
    let currentSegment = [];

    for (const child of children) {
      if (child.matches && (child.matches('details.activity') || child.classList?.contains('activity'))) {
        currentSegment.push(child);
      } else {
        if (currentSegment.length > 0) {
          segments.push(currentSegment);
          currentSegment = [];
        }
      }
    }
    if (currentSegment.length > 0) {
      segments.push(currentSegment);
    }

    for (const segment of segments) {
      processSegment(container, segment);
    }
  }

  const api = {markup,promptMarkup,groupAdjacent};
  if (typeof module !== 'undefined') module.exports = api;
  if (typeof window !== 'undefined') window.HubActivity = api;
})();
