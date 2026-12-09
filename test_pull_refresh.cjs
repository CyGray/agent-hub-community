const assert = require('node:assert/strict');
const {chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const base = process.env.HUB_TEST_URL || 'http://127.0.0.1:8787';

(async () => {
  const browser = await chromium.launch({headless: true});
  try {
    const context = await browser.newContext({
      viewport: {width: 390, height: 844},
      isMobile: true,
      hasTouch: true,
      serviceWorkers: 'block',
      colorScheme: 'dark',
    });

    const threads = [
      {
        id: 'thread-0',
        title: 'Alpha conversation',
        project_id: 'p0',
        project_name: 'Website',
        agent: 'codex',
        status: 'finished',
        activity_status: 'idle',
        updated_at: new Date().toISOString(),
        archived_at: null,
        can_send: true,
        summary: 'All done.',
      },
      {
        id: 'thread-1',
        title: 'Beta conversation',
        project_id: 'p0',
        project_name: 'Website',
        agent: 'agy',
        status: 'running',
        activity_status: 'working',
        updated_at: new Date().toISOString(),
        archived_at: null,
        can_send: false,
        summary: 'Working on feature.',
      },
    ];
    const projects = [{id: 'p0', name: 'Website', path: '/workspace'}];
    const history = Array.from({length: 60}, (_, i) => ({
      id: i + 1,
      role: i % 2 ? 'assistant' : 'user',
      text: `Message ${i + 1} with details for testing scroll behavior and ensuring message container is tall enough to scroll`,
      created_at: new Date().toISOString(),
    }));

    let conversationsCalls = 0;
    let threadCalls = 0;
    let messagesCalls = 0;
    let gitCalls = 0;

    await context.route('**/api/**', async route => {
      const url = new URL(route.request().url());
      const parts = url.pathname.split('/').filter(Boolean);
      const json = value => route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify(value)});

      if (url.pathname === '/api/conversations') {
        conversationsCalls++;
        return json({projects, conversations: threads});
      }
      if (url.pathname === '/api/models') {
        return json({codex: [], agy: [], cmd: []});
      }
      if (parts[1] === 'conversations' && parts[2] === 'thread-0') {
        if (parts[3] === 'git') {
          gitCalls++;
          return json({branch: 'main', head: '123456', files: [], commits: []});
        }
        if (parts[3] === 'messages') {
          messagesCalls++;
          return json({messages: history.slice(-50), has_more: false, before: null, cursor: history.at(-1)?.id || 0});
        }
        if (parts[3] === 'events') {
          return route.fulfill({status: 200, contentType: 'text/event-stream', body: `id: 1\nevent: update\ndata: ${JSON.stringify({conversation: threads[0], messages: [], cursor: 40})}\n\n`});
        }
        if (!parts[3]) {
          threadCalls++;
          return json(threads[0]);
        }
      }
      return route.fulfill({status: 404, body: '{}'});
    });

    const page = await context.newPage();
    await page.goto(base);
    await page.locator('#dashboard-projects .project-card').first().waitFor();

    console.log('Test 1: Pull indicator exists with proper accessibility roles and hidden by default');
    const ptr = page.locator('#ptr');
    assert.equal(await ptr.count(), 1);
    assert.equal(await ptr.getAttribute('role'), 'status');
    assert.equal(await ptr.getAttribute('aria-live'), 'polite');
    assert.equal(await page.locator('#ptr .ptr-label').textContent(), 'Pull down to refresh');

    // Check that ptr is initially translated out of view (opacity 0)
    const initialOpacity = await ptr.evaluate(el => getComputedStyle(el).opacity);
    assert.equal(initialOpacity, '0');

    console.log('Test 2: Sub-threshold pull on Dashboard cancels cleanly without refreshing');
    const initialConvCalls = conversationsCalls;

    // Simulate drag from y=100 to y=130 (diff=30, pull ~13.5px < threshold 65px)
    await page.evaluate(() => {
      const target = document.querySelector('#dashboard');
      const touchStart = new Touch({identifier: 0, target, clientX: 180, clientY: 100});
      const touchMove = new Touch({identifier: 0, target, clientX: 180, clientY: 130});
      target.dispatchEvent(new TouchEvent('touchstart', {touches: [touchStart], changedTouches: [touchStart], bubbles: true, cancelable: true}));
      target.dispatchEvent(new TouchEvent('touchmove', {touches: [touchMove], changedTouches: [touchMove], bubbles: true, cancelable: true}));
    });

    // Check pulling state
    assert.equal(await ptr.evaluate(el => el.classList.contains('ptr-pulling')), true);
    assert.equal(await ptr.evaluate(el => el.classList.contains('ptr-ready')), false);
    assert.equal(await page.locator('#ptr .ptr-label').textContent(), 'Pull down to refresh');

    // End touch without reaching threshold
    await page.evaluate(() => {
      const target = document.querySelector('#dashboard');
      const touchEnd = new Touch({identifier: 0, target, clientX: 180, clientY: 130});
      target.dispatchEvent(new TouchEvent('touchend', {touches: [], changedTouches: [touchEnd], bubbles: true, cancelable: true}));
    });

    await page.waitForFunction(() => !document.querySelector('#ptr').classList.contains('ptr-pulling'));
    assert.equal(conversationsCalls, initialConvCalls, 'Should not trigger refresh on cancel');

    console.log('Test 3: Full pull past threshold triggers pull-to-refresh on Dashboard');
    // Simulate drag from y=100 to y=280 (diff=180, pull = min(110, 180*0.45) = 81px >= 65px)
    await page.evaluate(() => {
      const target = document.querySelector('#dashboard');
      const touchStart = new Touch({identifier: 0, target, clientX: 180, clientY: 100});
      const touchMove = new Touch({identifier: 0, target, clientX: 180, clientY: 280});
      target.dispatchEvent(new TouchEvent('touchstart', {touches: [touchStart], changedTouches: [touchStart], bubbles: true, cancelable: true}));
      target.dispatchEvent(new TouchEvent('touchmove', {touches: [touchMove], changedTouches: [touchMove], bubbles: true, cancelable: true}));
    });

    // Check ready state
    assert.equal(await ptr.evaluate(el => el.classList.contains('ptr-ready')), true);
    assert.equal(await page.locator('#ptr .ptr-label').textContent(), 'Release to refresh');

    // Release to trigger refresh
    await page.evaluate(() => {
      const target = document.querySelector('#dashboard');
      const touchEnd = new Touch({identifier: 0, target, clientX: 180, clientY: 280});
      target.dispatchEvent(new TouchEvent('touchend', {touches: [], changedTouches: [touchEnd], bubbles: true, cancelable: true}));
    });

    // Should enter refreshing state
    await page.waitForFunction(() => document.querySelector('#ptr').classList.contains('ptr-refreshing') || document.querySelector('#ptr').classList.contains('ptr-success'));
    assert.ok(conversationsCalls > initialConvCalls, 'API /api/conversations should have been called');

    // Wait for success and reset
    await page.waitForFunction(() => document.querySelector('#ptr').classList.contains('ptr-success'));
    assert.equal(await page.locator('#ptr .ptr-label').textContent(), 'Up to date');

    // Wait for smooth disappearance
    await page.waitForFunction(() => !document.querySelector('#ptr').classList.contains('ptr-success'), null, {timeout: 3000});

    console.log('Test 4: Pull to refresh inside an active Conversation at top');
    await page.locator('#dashboard-projects [data-thread="thread-0"]').click();
    await page.locator('#chat:not([hidden])').waitFor();
    await page.locator('#tab-conversation:not([hidden])').waitFor();
    await page.waitForFunction(() => document.querySelectorAll('#messages .message').length > 0);

    const prevThreadCalls = threadCalls;
    const prevMessagesCalls = messagesCalls;

    // Inside messages-scroll at scrollTop = 0
    await page.evaluate(() => {
      const target = document.querySelector('#messages-scroll');
      target.scrollTop = 0;
      const touchStart = new Touch({identifier: 0, target, clientX: 180, clientY: 100});
      const touchMove = new Touch({identifier: 0, target, clientX: 180, clientY: 280});
      target.dispatchEvent(new TouchEvent('touchstart', {touches: [touchStart], changedTouches: [touchStart], bubbles: true, cancelable: true}));
      target.dispatchEvent(new TouchEvent('touchmove', {touches: [touchMove], changedTouches: [touchMove], bubbles: true, cancelable: true}));
      target.dispatchEvent(new TouchEvent('touchend', {touches: [], changedTouches: [touchMove], bubbles: true, cancelable: true}));
    });

    await page.waitForFunction(() => document.querySelector('#ptr').classList.contains('ptr-success'));
    assert.ok(threadCalls > prevThreadCalls, 'Thread should be refreshed');
    assert.ok(messagesCalls > prevMessagesCalls, 'Messages should be refreshed');

    await page.waitForFunction(() => !document.querySelector('#ptr').classList.contains('ptr-success'), null, {timeout: 3000});

    console.log('Test 5: Pull down does NOT activate when scrolled down in messages');
    await page.evaluate(() => {
      const s = document.querySelector('#messages-scroll');
      s.scrollTop = 120;
    });
    assert.ok(await page.evaluate(() => document.querySelector('#messages-scroll').scrollTop > 50));

    await page.evaluate(() => {
      const target = document.querySelector('#messages-scroll');
      const touchStart = new Touch({identifier: 0, target, clientX: 180, clientY: 100});
      const touchMove = new Touch({identifier: 0, target, clientX: 180, clientY: 280});
      target.dispatchEvent(new TouchEvent('touchstart', {touches: [touchStart], changedTouches: [touchStart], bubbles: true, cancelable: true}));
      target.dispatchEvent(new TouchEvent('touchmove', {touches: [touchMove], changedTouches: [touchMove], bubbles: true, cancelable: true}));
    });

    // Should NOT be pulling
    assert.equal(await ptr.evaluate(el => el.classList.contains('ptr-pulling')), false);
    assert.equal(await ptr.evaluate(el => el.classList.contains('ptr-ready')), false);

    await page.evaluate(() => {
      const target = document.querySelector('#messages-scroll');
      const touchEnd = new Touch({identifier: 0, target, clientX: 180, clientY: 280});
      target.dispatchEvent(new TouchEvent('touchend', {touches: [], changedTouches: [touchEnd], bubbles: true, cancelable: true}));
    });

    console.log('Test 6: Composer input drag does not trigger pull refresh');
    await page.evaluate(() => {
      const target = document.querySelector('#message-input');
      const touchStart = new Touch({identifier: 0, target, clientX: 180, clientY: 500});
      const touchMove = new Touch({identifier: 0, target, clientX: 180, clientY: 650});
      target.dispatchEvent(new TouchEvent('touchstart', {touches: [touchStart], changedTouches: [touchStart], bubbles: true, cancelable: true}));
      target.dispatchEvent(new TouchEvent('touchmove', {touches: [touchMove], changedTouches: [touchMove], bubbles: true, cancelable: true}));
    });
    assert.equal(await ptr.evaluate(el => el.classList.contains('ptr-pulling')), false);

    console.log('Test 7: Git tab pull to refresh reloads git status');
    await page.locator('#thread-actions > summary').click();
    await page.locator('#tab-button-git').click();
    await page.locator('#tab-git:not([hidden])').waitFor();
    const prevGitCalls = gitCalls;
    await page.evaluate(() => {
      const target = document.querySelector('#tab-git');
      target.scrollTop = 0;
      const touchStart = new Touch({identifier: 0, target, clientX: 180, clientY: 100});
      const touchMove = new Touch({identifier: 0, target, clientX: 180, clientY: 280});
      target.dispatchEvent(new TouchEvent('touchstart', {touches: [touchStart], changedTouches: [touchStart], bubbles: true, cancelable: true}));
      target.dispatchEvent(new TouchEvent('touchmove', {touches: [touchMove], changedTouches: [touchMove], bubbles: true, cancelable: true}));
      target.dispatchEvent(new TouchEvent('touchend', {touches: [], changedTouches: [touchMove], bubbles: true, cancelable: true}));
    });
    await page.waitForFunction(() => document.querySelector('#ptr').classList.contains('ptr-success'));
    assert.ok(gitCalls > prevGitCalls, 'Git status should be refreshed');
    await page.waitForFunction(() => !document.querySelector('#ptr').classList.contains('ptr-success'), null, {timeout: 3000});

    console.log('Test 8: Programmatic trigger and offline error handling');
    await page.evaluate(() => {
      Object.defineProperty(navigator, 'onLine', {value: false, configurable: true});
      return window.__triggerPullToRefresh();
    });
    await page.waitForFunction(() => document.querySelector('#ptr').classList.contains('ptr-error') && document.querySelector('#ptr .ptr-label').textContent === 'Offline');
    await page.waitForFunction(() => !document.querySelector('#ptr').classList.contains('ptr-error'), null, {timeout: 3000});
    await page.evaluate(() => {
      Object.defineProperty(navigator, 'onLine', {value: true, configurable: true});
    });

    console.log('All pull down to refresh tests passed successfully!');
  } finally {
    await browser.close();
  }
})().catch(err => {
  console.error(err);
  process.exitCode = 1;
});
