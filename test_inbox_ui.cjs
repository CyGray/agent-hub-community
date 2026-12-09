/* The cross-project "needs you" inbox: classification, counts, live update, and navigation.
   Uses mocked APIs only - no real agents, conversations, or terminals are touched. */
const assert = require('node:assert/strict');
const {chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const base = process.env.HUB_TEST_URL || 'http://127.0.0.1:8787';

const iso = ms => new Date(ms).toISOString();
const now = Date.now();
/* completionStamp() in app.js is `agent_done_at || updated_at || finished_at || status`, so a
   done row carries the agent's completion stamp and the seen key must match it exactly. */
const SEEN_STAMP = '2026-01-02T03:04:05.000Z';

const threads = [
  {
    id: 't-ask-cmd', title: 'Deploy check', project_id: 'p1', project_name: 'Core', agent: 'cmd',
    status: 'running', activity_status: 'pending', updated_at: iso(now - 60000), archived_at: null,
    can_send: true, summary: '',
    attention_reason: {type: 'pending', text: 'Agent is waiting for input.'},
    pending_prompt: {
      id: 'pr1', kind: 'question', hosted: true, terminal: true, reason: '',
      questions: [{question: 'Ship the migration to production?', header: 'Release', multiSelect: false, options: [{label: 'Yes, proceed'}, {label: 'No, wait for review'}]}],
    },
  },
  {
    id: 't-ask-codex', title: 'Risky refactor', project_id: 'p1', project_name: 'Core', agent: 'codex',
    status: 'running', activity_status: 'pending', updated_at: iso(now - 120000), archived_at: null,
    can_send: false, summary: '',
    attention_reason: {type: 'approval', text: 'Codex is holding a confirmation prompt in the terminal.'},
    pending_prompt: {id: 'pr2', kind: 'permission', hosted: false, terminal: true, reason: 'This prompt is waiting in the agent session, not in a Hub terminal.', summary: 'Waiting for your approval', detail: 'Codex is holding a confirmation prompt.', questions: []},
  },
  {
    id: 't-blocked', title: 'Broken build', project_id: 'p2', project_name: 'Portal', agent: 'agy',
    status: 'failed', activity_status: 'blocked', updated_at: iso(now - 200000), archived_at: null,
    can_send: false, summary: '', error: 'agent exited 1',
    error_signature: '["agent exited 1","agent exited 1",null]', error_resolved: false,
    attention_reason: {type: 'error', text: 'agent exited 1'}, pending_prompt: null,
  },
  {
    id: 't-done', title: 'Add index', project_id: 'p2', project_name: 'Portal', agent: 'codex',
    status: 'finished', activity_status: 'idle', agent_done_at: iso(now - 300000), updated_at: iso(now - 300000), archived_at: null,
    can_send: true, summary: 'Added the events index and ran the suite.', attention_reason: null, pending_prompt: null,
  },
  {
    id: 't-review', title: 'Review cache change', project_id: 'p2', project_name: 'Portal', agent: 'codex',
    status: 'finished', activity_status: 'idle', agent_done_at: 'completion-v1', completion_stamp: 'completion-v1',
    reviewed_completion_stamp: null, review_required: true, updated_at: iso(now - 350000), archived_at: null,
    can_send: true, summary: 'Updated the cache invalidation path.', attention_reason: null, pending_prompt: null,
  },
  {
    id: 't-seen', title: 'Already reviewed', project_id: 'p1', project_name: 'Core', agent: 'codex',
    status: 'finished', activity_status: 'idle', agent_done_at: SEEN_STAMP, updated_at: SEEN_STAMP, archived_at: null,
    can_send: true, summary: 'Same as before.', attention_reason: null, pending_prompt: null,
  },
  {
    id: 't-working', title: 'Busy elsewhere', project_id: 'p1', project_name: 'Core', agent: 'codex',
    status: 'running', activity_status: 'working', updated_at: iso(now - 30000), archived_at: null,
    can_send: true, summary: '', attention_reason: null, pending_prompt: null,
  },
  {
    id: 't-archived', title: 'Archived question', project_id: 'p1', project_name: 'Core', agent: 'cmd',
    status: 'archived', activity_status: 'pending', updated_at: iso(now - 400000), archived_at: iso(now - 400000),
    can_send: false, summary: '',
    attention_reason: {type: 'pending', text: 'Agent is waiting for input.'},
    pending_prompt: {id: 'pr3', kind: 'question', hosted: true, terminal: true, questions: [{question: 'Old?', options: [{label: 'A'}, {label: 'B'}]}]},
  },
  {
    id: 't-notify', title: 'Index rebuild', project_id: 'p1', project_name: 'Core', agent: 'codex',
    status: 'running', activity_status: 'working', updated_at: iso(now - 10000), archived_at: null,
    can_send: true, summary: '', attention_reason: null, pending_prompt: null,
  },
  {
    /* A spawned subagent wearing every attention state at once. Its parent owns it, so it
       must never raise the person's count or appear in any group. */
    id: 't-child', title: 'Child investigation', project_id: 'p1', project_name: 'Core', agent: 'codex',
    status: 'failed', activity_status: 'blocked', updated_at: iso(now - 5000), archived_at: null,
    can_send: false, summary: '', spawn_role: 'subagent', parent_task_id: 't-working', spawn_kind: 'task',
    review_required: true, attention_reason: {type: 'error', text: 'child failed on purpose'},
    pending_prompt: {id: 'prc', kind: 'question', hosted: true, questions: [{question: 'Child asks?', options: [{label: 'A'}, {label: 'B'}]}]},
  },
];

const projects = [{id: 'p1', name: 'Core', path: '/workspace/core'}, {id: 'p2', name: 'Portal', path: '/workspace/portal'}];

(async () => {
  const browser = await chromium.launch({headless: true});
  try {
    const context = await browser.newContext({viewport: {width: 1280, height: 900}, permissions: ['notifications']});
    const reviewCalls = [];
    const resolveCalls = [];
    const dismissCalls = [];
    const answerCalls = [];

    await context.route('**/api/**', async route => {
      const request = route.request();
      const url = new URL(request.url());
      if (url.pathname === '/api/conversations') {
        return route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify({conversations: threads, projects})});
      }
      if (url.pathname === '/api/models') {
        return route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify({codex: [], agy: [], cmd: []})});
      }
      const parts = url.pathname.split('/').filter(Boolean);
      const t = threads.find(item => item.id === parts[2]);
      if (request.method() === 'POST' && t && parts[3] === 'review') {
        const body = request.postDataJSON();
        reviewCalls.push({id:t.id,body});
        t.review_required = body.reviewed === false;
        t.reviewed_completion_stamp = body.reviewed ? body.completionStamp : null;
        return route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify(t)});
      }
      if (request.method() === 'POST' && t && parts[3] === 'resolve-error') {
        const body = request.postDataJSON();
        resolveCalls.push({id:t.id,body});
        Object.assign(t, {activity_status: 'idle', error: null, attention_reason: null, error_signature: null, error_resolved: true});
        return route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify(t)});
      }
      if (request.method() === 'POST' && t && parts[3] === 'dismiss-prompt') {
        const body = request.postDataJSON();
        dismissCalls.push({id:t.id,body});
        Object.assign(t, {activity_status: 'idle', pending_prompt: null, attention_reason: null});
        return route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify(t)});
      }
      if (request.method() === 'POST' && t && parts[3] === 'answer') {
        const body = request.postDataJSON();
        answerCalls.push({id:t.id,body});
        Object.assign(t, {activity_status: 'working', pending_prompt: null, attention_reason: null});
        return route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify(t)});
      }
      if (t) {
        if (parts[3] === 'messages') {
          return route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify({messages: [], cursor: 0, has_more: false})});
        }
        return route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify(t)});
      }
      return route.fulfill({status: 404, body: '{}'});
    });

    await context.addInitScript(stamp => {
      try { localStorage.setItem('hub:seen:t-seen', stamp); } catch {}
      window.__notifications = [];
      let currentPerm = 'default';
      class MockNotification {
        static get permission() { return currentPerm; }
        static async requestPermission() { currentPerm = 'granted'; return 'granted'; }
        constructor(title, options = {}) { this.title = title; this.options = options; window.__notifications.push({title, options, instance: this}); }
        close() { this.closed = true; }
      }
      window.Notification = MockNotification;
      if ('ServiceWorkerRegistration' in window) {
        ServiceWorkerRegistration.prototype.showNotification = async function (title, options = {}) {
          window.__notifications.push({title, options, isServiceWorker: true});
        };
      }
    }, SEEN_STAMP);

    const page = await context.newPage();
    await page.goto(base);
    await page.locator('#dashboard-projects .project-card').first().waitFor();

    const bannerCopy = await page.locator('#notification-banner').textContent();
    assert.ok(bannerCopy.includes('Push alerts cover questions, approvals, and errors.'), 'the opt-in copy should state what background push covers');
    assert.ok(bannerCopy.includes('Completed results appear in Needs you when you open Hub.'), 'the opt-in copy should not promise completion pushes');

    // 1. The count is visible before the view is opened: sidebar badge and mobile drawer dot.
    const badge = page.locator('#inbox-count');
    assert.equal(await badge.textContent(), '4', 'two waiting threads, one blocked thread, and one review are actionable');
    assert.equal(await badge.isVisible(), true, 'the sidebar badge should be visible when something needs you');
    assert.equal(await page.evaluate(() => document.getElementById('inbox-entry').classList.contains('has-items')), true, 'the sidebar row should be flagged');
    assert.equal(await page.evaluate(() => document.getElementById('open-drawer').classList.contains('has-inbox')), true, 'the mobile drawer button should carry the same signal');

    // 2. Grant notifications (a user gesture), then confirm the banner reports the new capability.
    await page.locator('#notification-banner-allow').click();
    await page.waitForFunction(() => document.querySelector('#notification-banner').hidden === true);
    assert.equal(await page.locator('#notification-toggle .notification-text').textContent(), 'Alerts: Tab only', 'when background push setup fails the menu should describe foreground-only alerts');

    // 3. Open the inbox from the sidebar row.
    await page.locator('#inbox-entry').click();
    await page.waitForFunction(() => location.hash === '#inbox');
    assert.equal(await page.locator('#inbox').isVisible(), true, 'the inbox view should be shown');
    assert.equal(await page.locator('#dashboard').isVisible(), false, 'the dashboard should be hidden while the inbox is open');
    assert.equal(await page.locator('#chat').isVisible(), false, 'the conversation should be hidden while the inbox is open');
    assert.equal(await page.locator('#thread-title').textContent(), 'Needs you', 'the heading should name the view, not carry over the dashboard title');

    const body = page.locator('#inbox-body');
    const text = await body.textContent();
    assert.ok(text.includes('Waiting on you'), 'the answer group should render');
    assert.ok(text.includes('Blocked'), 'the blocked group should render');
    assert.ok(text.includes('Ready for review'), 'an explicit agent completion awaiting acknowledgement should be separated for review');
    assert.ok(text.includes('Finished since you last looked'), 'the unseen-completion group should render');
    assert.equal(await body.locator('.inbox-row-answer').count(), 2, 'two threads are waiting on an answer');
    assert.equal(await body.locator('.inbox-row-blocked').count(), 1, 'one thread is blocked');
    assert.equal(await body.locator('.inbox-row-review').count(), 1, 'one completion explicitly requires review');
    assert.equal(await body.locator('.inbox-row-done').count(), 1, 'one finished result has not been looked at');

    // 4. A waiting row shows what is actually being asked, and whether the Hub can answer it.
    assert.ok(text.includes('Ship the migration to production?'), 'the real question should be shown, not the generic attention text');
    assert.ok(text.includes('Yes, proceed') && text.includes('No, wait for review'), 'the options should be listed read-only');
    assert.ok(text.includes('Answer here') && text.includes('In terminal'), 'each waiting row should say whether it is answerable from the Hub');
    assert.ok(text.includes('Added the events index'), 'the finished group should preview the result');
    assert.ok(text.includes('Updated the cache invalidation path.'), 'the review row should preview the result');
    assert.deepEqual(await body.locator('[data-thread-id="t-review"][data-handoff]').evaluateAll(nodes => nodes.map(node => node.dataset.handoff)), ['checkpoint','git','preview'], 'a review row should expose its checkpoint, Git, and preview context');

    // 5. Threads that do not need a person are absent: working, already seen, and archived.
    assert.ok(!text.includes('Busy elsewhere'), 'a working thread should not be in the inbox');
    assert.ok(!text.includes('Already reviewed'), 'a result that was already seen should not be in the inbox');
    assert.ok(!text.includes('Archived question'), 'an archived thread should not be in the inbox');
    assert.ok((await page.locator('#inbox-status').textContent()).includes('4 waiting on you'), 'the status line should summarise the actionable count');

    await body.locator('[data-thread-id="t-review"][data-handoff="git"]').click();
    await page.waitForFunction(() => location.hash.includes('task=t-review') && location.hash.includes('view=git'));
    await page.waitForFunction(() => document.querySelector('[data-tab="git"]').getAttribute('aria-selected') === 'true');
    assert.equal(await page.locator('[data-tab="git"]').getAttribute('aria-selected'),'true','the Git handoff opens the selected conversation in its existing Git view');
    await page.evaluate(() => {location.hash = '#inbox';});
    await page.waitForFunction(() => document.querySelector('#inbox').hidden === false);

    await body.locator('[data-review-thread="t-review"]').click();
    await page.waitForFunction(() => !document.querySelector('[data-review-thread="t-review"]'));
    assert.deepEqual(reviewCalls, [{id:'t-review',body:{reviewed:true,completionStamp:'completion-v1'}}], 'review acknowledgement must submit the exact completion stamp');
    assert.equal(await body.locator('.inbox-row-done').count(), 1, 'marking a result reviewed must not drop it into Finished since you last looked');
    assert.equal(await badge.textContent(), '3', 'marking a result reviewed removes only its review action');

    // 5a. A finished result can be dismissed directly from Needs you without opening the thread.
    await body.locator('[data-seen-thread="t-done"]').click();
    await page.waitForFunction(() => document.querySelectorAll('#inbox-body .inbox-row-done').length === 0);
    assert.equal(await body.locator('.inbox-row-done').count(), 0, 'dismissing a finished row removes it from Finished since you last looked');

    // 5b. A blocked thread can be acknowledged without opening it; the exact failure signature is sent.
    await body.locator('[data-resolve-thread="t-blocked"]').click();
    await page.waitForFunction(() => !document.querySelector('[data-resolve-thread="t-blocked"]'));
    assert.deepEqual(resolveCalls, [{id:'t-blocked',body:{errorSignature:'["agent exited 1","agent exited 1",null]'}}], 'resolving must submit the exact error signature');
    assert.equal(await body.locator('.inbox-row-blocked').count(), 0, 'a resolved error leaves the Blocked group');
    assert.equal(await badge.textContent(), '2', 'resolving the error removes only its own actionable item');
    // Re-add the failure so the conversation-view check below still has a blocked thread to open.
    Object.assign(threads.find(t => t.id === 't-blocked'), {activity_status: 'blocked', error: 'agent exited 1', attention_reason: {type: 'error', text: 'agent exited 1'}, error_signature: '["agent exited 1","agent exited 1",null]', error_resolved: false});

    // 6. A thread that starts waiting while the inbox is open appears, and its notification carries
    //    the real question rather than the generic native text.
    const notify = threads.find(t => t.id === 't-notify');
    notify.status = 'running';
    notify.activity_status = 'pending';
    notify.attention_reason = {type: 'pending', text: 'Agent is waiting for input.'};
    notify.pending_prompt = {id: 'pr9', kind: 'question', hosted: true, terminal: true, questions: [{question: 'Rebuild the index now?', options: [{label: 'Now'}, {label: 'Later'}]}]};
    notify.updated_at = iso(Date.now());

    await page.evaluate(() => window.__triggerPullToRefresh());
    await page.waitForFunction(() => window.__notifications.some(n => n.options?.tag === 'hub-attention-t-notify'));
    const notif = await page.evaluate(() => window.__notifications.find(n => n.options.tag === 'hub-attention-t-notify'));
    assert.equal(notif.title, 'Question: Index rebuild', 'a prompt makes it a question, not a generic alert');
    assert.ok(notif.options.body.includes('Rebuild the index now?'), 'the notification should carry the real question');
    assert.ok(notif.options.body.includes('Now'), 'the notification should carry the options');
    assert.equal(notif.options.requireInteraction, true, 'a question notification must require interaction');

    await page.waitForFunction(() => document.querySelectorAll('#inbox-body .inbox-row-answer').length === 3);
    assert.equal(await badge.textContent(), '4', 'the badge should follow the new waiting thread after the review is acknowledged');
    assert.equal(await page.locator('#inbox-entry').isVisible(), true, 'the sidebar row stays usable after an update');

    // 6b. A waiting prompt whose terminal died (or is no longer needed) can be dismissed directly from Needs you,
    //     and a hosted question can also be answered directly from Needs you.
    await body.locator('[data-dismiss-thread="t-notify"]').click();
    await page.waitForFunction(() => document.querySelectorAll('#inbox-body .inbox-row-answer').length === 2);
    assert.deepEqual(dismissCalls, [{id:'t-notify',body:{promptId:'pr9'}}], 'dismissing a waiting question posts its promptId to dismiss-prompt');
    assert.equal(await badge.textContent(), '3', 'dismissing a waiting question decrements the actionable count');

    // 7. Tapping a row opens that conversation and leaves the inbox behind.
    await page.locator('#inbox-body .inbox-row-blocked').click();
    await page.waitForFunction(() => location.hash.includes('task=t-blocked'));
    assert.equal(await page.locator('#inbox').isVisible(), false, 'the inbox should hide once a conversation is opened');
    assert.equal(await page.locator('#chat').isVisible(), true, 'the conversation view should be shown');

    // 8. Returning to the inbox reopens it rather than falling through to the dashboard.
    await page.evaluate(() => { location.hash = '#inbox'; });
    await page.waitForFunction(() => document.querySelector('#inbox').hidden === false);
    assert.equal(await page.locator('#dashboard').isVisible(), false, 'the inbox must not expose the dashboard underneath');

    // 9. Going back must not strand the inbox over whatever view it lands on, and the back
    //    control from there still returns to the dashboard.
    await page.goBack();
    await page.waitForFunction(() => document.querySelector('#inbox').hidden === true);
    const shown = await page.evaluate(() => ({dashboard: !document.querySelector('#dashboard').hidden, chat: !document.querySelector('#chat').hidden}));
    assert.equal(shown.dashboard && shown.chat, false, 'the dashboard and the conversation must never both be visible');
    assert.ok(shown.dashboard || shown.chat, 'going back should reveal one of the other views, not an empty screen');

    await page.locator('#back').click();
    await page.waitForFunction(() => document.querySelector('#dashboard').hidden === false);
    assert.equal(await page.locator('#inbox').isVisible(), false, 'returning home must not leave the inbox visible');
    assert.equal(await page.locator('#chat').isVisible(), false, 'returning home must hide the conversation');

    console.log('All inbox tests passed successfully!');
  } finally {
    await browser.close();
  }
})().catch(err => {
  console.error('Inbox test failed:', err);
  process.exit(1);
});
