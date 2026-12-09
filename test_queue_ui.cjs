/* Queue control: reorder a waiting turn, retry a dead letter, withdraw one. Mocked APIs only -
   no real agents, conversations, or terminals are touched. */
const assert = require('node:assert/strict');
const {chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const base = process.env.HUB_TEST_URL || 'http://127.0.0.1:8787';

const iso = ms => new Date(ms).toISOString();
const now = Date.now();

/* The failed row is numbered first so a retry visibly moves it to the back of the queue. */
function seedThread() {
  return {
    id: 't-queue', title: 'Queue demo', project_id: 'p1', project_name: 'Core', agent: 'codex',
    status: 'running', activity_status: 'working', updated_at: iso(now), archived_at: null,
    can_send: true, summary: '', attention_reason: null, pending_prompt: null,
    queued_count: 4, queue_error: 'boom',
    queued_messages: [
      {id: 'queue-31', queue_id: 31, order: 1, request_id: 'r-31', role: 'user', text: 'failed one', kind: 'message', queue_status: 'failed', created_at: iso(now - 3000), error: 'boom', queued: true},
      {id: 'queue-32', queue_id: 32, order: 2, request_id: 'r-32', role: 'user', text: 'first queued', kind: 'message', queue_status: 'queued', created_at: iso(now - 2000), error: null, queued: true},
      {id: 'queue-33', queue_id: 33, order: 3, request_id: 'r-33', role: 'user', text: 'second queued', kind: 'message', queue_status: 'queued', created_at: iso(now - 1000), error: null, queued: true},
      {id: 'queue-34', queue_id: 34, order: 4, request_id: 'r-34', role: 'user', text: 'may have reached the agent', kind: 'message', queue_status: 'uncertain', created_at: iso(now - 500), error: 'process restarted during dispatch', queued: true},
    ],
  };
}

const thread = seedThread();
const projects = [{id: 'p1', name: 'Core', path: '/workspace/core'}];
const calls = [];

/* Mirrors what the server does, so the client sees a real re-render rather than a canned reply. */
function applyQueueAction(queueId, action, confirmUncertain = false) {
  const rows = thread.queued_messages;
  const index = rows.findIndex(row => row.queue_id === queueId);
  if (index < 0) return;
  if (action === 'cancel') { rows.splice(index, 1); thread.queued_count = rows.length; return; }
  if (action === 'retry') {
    if (rows[index].queue_status === 'uncertain' && !confirmUncertain) return;
    const highest = Math.max(...rows.map(row => row.order));
    rows[index].queue_status = 'queued';
    rows[index].error = null;
    rows[index].order = highest + 1;
    rows.sort((a, b) => a.order - b.order);
    return;
  }
  const target = action === 'up' ? index - 1 : index + 1;
  if (target < 0 || target >= rows.length) return;
  const swap = rows[index].order;
  rows[index].order = rows[target].order;
  rows[target].order = swap;
  rows.sort((a, b) => a.order - b.order);
}

(async () => {
  const browser = await chromium.launch({headless: true});
  try {
    const context = await browser.newContext({viewport: {width: 1280, height: 900}});

    await context.route('**/api/**', async route => {
      const request = route.request();
      const url = new URL(request.url());
      if (url.pathname === '/api/conversations') {
        return route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify({conversations: [thread], projects})});
      }
      if (url.pathname === '/api/models') {
        return route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify({codex: [], agy: [], cmd: []})});
      }
      const parts = url.pathname.split('/').filter(Boolean);
      if (parts[2] === 't-queue' && parts[3] === 'queue' && request.method() === 'POST') {
        const body = request.postDataJSON();
        calls.push(body);
        applyQueueAction(body.queueId, body.action, body.confirmUncertain);
        return route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify(thread)});
      }
      if (parts[2] === 't-queue') {
        if (parts[3] === 'messages') {
          // A queueable thread always has history in production; an empty page makes the client
          // replace #messages with its "no messages" notice, which also holds the queue bubbles.
          return route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify({messages: [{id: 1, role: 'assistant', text: 'Working on it.', created_at: iso(now - 5000)}], cursor: 1, has_more: false})});
        }
        return route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify(thread)});
      }
      return route.fulfill({status: 404, body: '{}'});
    });

    const page = await context.newPage();
    await page.goto(base);
    await page.locator('#dashboard-projects .project-card').first().waitFor();

    await page.evaluate(() => { location.hash = '#task=t-queue'; });
    await page.locator('#chat:not([hidden])').waitFor();
    await page.locator('#messages .queued-message').first().waitFor();

    const texts = () => page.locator('#messages .queued-message .queued-text').allTextContents();
    const actionsFor = async text => page.locator('#messages .queued-message', {hasText: text}).locator('[data-queue-action]').evaluateAll(nodes => nodes.map(node => node.dataset.queueAction));

    // 1. The queue renders in the order the server numbered it.
    assert.deepEqual(await texts(), ['failed one', 'first queued', 'second queued', 'may have reached the agent'], 'the queue should render in queue_order');

    // 2. Only a row that can still be acted on gets controls, and the set depends on its state.
    assert.deepEqual(await actionsFor('failed one'), ['retry', 'cancel'], 'a failed turn is retried or withdrawn, never reordered');
    assert.deepEqual(await actionsFor('first queued'), ['up', 'down', 'cancel'], 'a waiting turn can be moved either way or withdrawn');
    assert.deepEqual(await actionsFor('may have reached the agent'), ['retry'], 'an uncertain dispatch can only be retried after explicit confirmation');
    assert.equal(await page.locator('#messages .queued-message', {hasText: 'failed one'}).locator('.queued-state').textContent(), 'Not sent', 'the dead letter should still read as not sent');
    const uncertain = page.locator('#messages .queued-message', {hasText: 'may have reached the agent'});
    assert.equal(await uncertain.locator('.queued-state').textContent(), 'Not confirmed', 'an interrupted dispatch must not be described as unsent');
    assert.ok((await uncertain.locator('.queue-warning').textContent()).includes('may already have received this'), 'the row should state the duplicate-send risk');

    // 3. Retry sends a failed turn again, at the back so it cannot overtake the work ahead of it.
    await page.locator('#messages .queued-message', {hasText: 'failed one'}).locator('[data-queue-action="retry"]').click();
    await page.waitForFunction(() => document.querySelectorAll('#messages .queued-message').length === 4 && document.querySelector('#messages .queued-message .queued-text').textContent !== 'failed one');
    assert.deepEqual(calls.at(-1), {queueId: 31, action: 'retry'});
    assert.deepEqual(await texts(), ['first queued', 'second queued', 'may have reached the agent', 'failed one'], 'a retried turn moves to the back of the queue');
    assert.deepEqual(await actionsFor('failed one'), ['up', 'down', 'cancel'], 'a requeued turn becomes movable again');

    // 4. Moving a waiting turn up changes the order the dispatcher will follow.
    await page.locator('#messages .queued-message', {hasText: 'second queued'}).locator('[data-queue-action="up"]').click();
    await page.waitForFunction(() => document.querySelector('#messages .queued-message .queued-text').textContent === 'second queued');
    assert.deepEqual(calls.at(-1), {queueId: 33, action: 'up'});
    assert.deepEqual(await texts(), ['second queued', 'first queued', 'may have reached the agent', 'failed one'], 'moving a turn up swaps it with the one before it');

    // 5. Cancel withdraws the turn. It must disappear: reading a vanished queued row as "sent"
    //    is how the outgoing-message reconciliation treats a dispatched turn.
    await page.locator('#messages .queued-message', {hasText: 'first queued'}).locator('[data-queue-action="cancel"]').click();
    await page.waitForFunction(() => document.querySelectorAll('#messages .queued-message').length === 3);
    assert.deepEqual(calls.at(-1), {queueId: 32, action: 'cancel'});
    assert.deepEqual(await texts(), ['second queued', 'may have reached the agent', 'failed one'], 'a withdrawn turn leaves the queue');
    const state = await page.locator('#messages').textContent();
    assert.ok(!state.includes('Sent'), 'a cancelled message must not come back labelled Sent');
    assert.ok(!state.includes('first queued'), 'a cancelled message must not linger in the thread');

    // 6. An uncertain dispatch asks before retry and carries the confirmation to the server.
    let confirmation = '';
    page.once('dialog', async dialog => {confirmation = dialog.message(); await dialog.accept();});
    await uncertain.locator('[data-queue-action="retry"]').click();
    await page.waitForFunction(() => [...document.querySelectorAll('.queued-message[data-queue-status="queued"] .queued-text')].some(node => node.textContent === 'may have reached the agent'));
    assert.ok(confirmation.includes('Retrying could send it twice'), 'the confirmation should explain why retry is risky');
    assert.deepEqual(calls.at(-1), {queueId: 34, action: 'retry', confirmUncertain: true});
    assert.deepEqual(await texts(), ['second queued', 'failed one', 'may have reached the agent']);

    // 7. The order survives a poll: the server is the authority, not a local shuffle.
    await page.evaluate(() => window.__triggerPullToRefresh());
    assert.deepEqual(await texts(), ['second queued', 'failed one', 'may have reached the agent'], 'the queue keeps the server order across a refresh');

    console.log('All queue control tests passed successfully!');
  } finally {
    await browser.close();
  }
})().catch(err => {
  console.error('Queue control test failed:', err);
  process.exit(1);
});
