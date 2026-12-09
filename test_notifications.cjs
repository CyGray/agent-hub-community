const assert = require('node:assert/strict');
const {chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const base = process.env.HUB_TEST_URL || 'http://127.0.0.1:8787';

(async () => {
  const browser = await chromium.launch({headless: true});
  try {
    const context = await browser.newContext({
      viewport: {width: 1280, height: 800},
      permissions: ['notifications'],
    });

    const threads = [
      {
        id: 'thread-working-1',
        title: 'Background task',
        project_id: 'proj-1',
        project_name: 'Core Project',
        agent: 'agy',
        status: 'running',
        activity_status: 'working',
        updated_at: new Date().toISOString(),
        archived_at: null,
        can_send: true,
        summary: '',
        attention_reason: null,
      },
      {
        id: 'thread-idle-1',
        title: 'Completed task',
        project_id: 'proj-1',
        project_name: 'Core Project',
        agent: 'codex',
        status: 'finished',
        activity_status: 'idle',
        updated_at: new Date().toISOString(),
        archived_at: null,
        can_send: true,
        summary: 'Finished updating database schema and ran migrations successfully.',
        attention_reason: null,
      },
    ];

    const projects = [{id: 'proj-1', name: 'Core Project', path: '/workspace'}];
    let pushApiMode = 'available';
    const pushApiCalls = [];

    await context.route('**/api/**', async route => {
      const request = route.request(), url = new URL(request.url());
      if (url.pathname === '/api/push/vapid-public-key') {
        pushApiCalls.push({method: request.method(), path: url.pathname});
        if (pushApiMode === 'unavailable') return route.fulfill({status: 503, contentType: 'application/json', body: JSON.stringify({error: 'Background push is unavailable in this fixture.'})});
        return route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify({publicKey: 'B'.repeat(87)})});
      }
      if (url.pathname === '/api/push/subscriptions') {
        const body = request.postDataJSON();
        pushApiCalls.push({method: request.method(), path: url.pathname, body});
        if (request.method() === 'DELETE') return route.fulfill({status: 204, body: ''});
        return route.fulfill({status: 201, contentType: 'application/json', body: JSON.stringify({ok: true})});
      }
      if (url.pathname === '/api/conversations') {
        return route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({conversations: threads, projects}),
        });
      }
      if (url.pathname === '/api/models') {
        return route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify({codex: [], agy: [], cmd: []})});
      }
      const parts = url.pathname.split('/').filter(Boolean);
      const t = threads.find(item => item.id === parts[2]);
      if (t) {
        if (parts[3] === 'messages') {
          return route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify({messages: [], cursor: 0, has_more: false})});
        }
        return route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify(t)});
      }
      return route.fulfill({status: 404, body: '{}'});
    });

    const page = await context.newPage();

    // Mock Notification API in browser
    await page.addInitScript(() => {
      window.__notifications = [];
      let currentPerm = 'default';
      window.__pushMode = 'success';
      window.__mockSubscription = null;
      const never = () => new Promise(() => {});
      const makeSubscription = () => {
        const subscription = {
          endpoint: 'https://push.example.test/subscriptions/mock',
          toJSON: () => ({endpoint: subscription.endpoint, expirationTime: null, keys: {p256dh: 'fixture-key', auth: 'fixture-auth'}}),
          unsubscribe: async () => {if (window.__mockSubscription === subscription) window.__mockSubscription = null; return true;},
        };
        return subscription;
      };
      const mockRegistration = {
        pushManager: {
          getSubscription: async () => window.__pushMode === 'hang-get' ? never() : window.__mockSubscription,
          subscribe: async options => {
            window.__subscribeOptions = {userVisibleOnly: options.userVisibleOnly, keyLength: options.applicationServerKey.length};
            if (window.__pushMode === 'hang-subscribe') return never();
            window.__mockSubscription = makeSubscription();
            return window.__mockSubscription;
          },
        },
        showNotification: async (title, options = {}) => {window.__notifications.push({title, options, isServiceWorker: true});},
      };
      if (!('PushManager' in window)) window.PushManager = class {};
      if (navigator.serviceWorker) {
        Object.defineProperty(navigator.serviceWorker, 'ready', {configurable: true, get: () => window.__pushMode === 'hang-ready' ? never() : Promise.resolve(mockRegistration)});
        Object.defineProperty(navigator.serviceWorker, 'register', {configurable: true, value: async () => mockRegistration});
      }

      class MockNotification {
        static get permission() {
          return currentPerm;
        }
        static async requestPermission() {
          currentPerm = 'granted';
          return 'granted';
        }
        constructor(title, options = {}) {
          this.title = title;
          this.options = options;
          window.__notifications.push({title, options, instance: this});
        }
        close() {
          this.closed = true;
        }
      }

      window.Notification = MockNotification;
      if ('ServiceWorkerRegistration' in window) {
        ServiceWorkerRegistration.prototype.showNotification = async function(title, options = {}) {
          window.__notifications.push({title, options, isServiceWorker: true});
        };
      }
    });

    await page.goto(base);
    await page.locator('#dashboard-projects .project-card').first().waitFor();

    // 1. Verify notification banner is visible when permission is 'default'
    assert.equal(await page.locator('#notification-banner').isVisible(), true, 'Notification banner should be visible on default permission');

    // 2. Click "Enable" on banner
    await page.locator('#notification-banner-allow').click();
    await page.waitForFunction(() => document.querySelector('#notification-banner').hidden === true);
    assert.equal(await page.locator('#notification-banner').isVisible(), false, 'Banner should hide after granting permission');

    // Verify localStorage persistence
    const persisted = await page.evaluate(() => localStorage.getItem('hub:notifications_enabled'));
    assert.equal(persisted, 'true', 'Notification preference should be persisted as true');

    // Verify test notification was fired
    await page.waitForFunction(() => window.__notifications.some(n => n.options?.tag === 'hub-welcome'));
    const welcome = await page.evaluate(() => window.__notifications.find(n => n.options.tag === 'hub-welcome'));
    assert.ok(welcome, 'Welcome/test notification should be triggered');
    assert.equal(welcome.title, 'Agent Hub');
    assert.match(welcome.options.body, /questions?, approvals?, and errors?/i, 'welcome copy describes question, approval, and error alerts');
    assert.match(welcome.options.body, /Completed results appear in Needs you/i, 'welcome copy explains where completed results can be found');
    assert.doesNotMatch(welcome.options.body, /alerts?\s+(?:for|when|on)\s+(?:completed|finished|done)/i, 'welcome copy does not promise completion alerts');
    await page.waitForFunction(() => document.querySelector('#notification-toggle .notification-text').textContent === 'Alerts: Push enabled');
    assert(pushApiCalls.some(call => call.path === '/api/push/vapid-public-key'), 'the VAPID key is fetched from the fixture');
    assert(pushApiCalls.some(call => call.method === 'POST' && call.path === '/api/push/subscriptions' && call.body.endpoint === 'https://push.example.test/subscriptions/mock'), 'the browser subscription is sent to the fixture server');
    assert.equal(await page.evaluate(() => window.__subscribeOptions.userVisibleOnly), true);

    // 3. Test toggle button functionality (muting and unmuting)
    if (await page.locator('#dashboard-projects [data-load-more][aria-expanded="false"]').count()) await page.locator('#dashboard-projects [data-load-more][aria-expanded="false"]').first().click();
    await page.locator('#dashboard-projects [data-thread="thread-idle-1"]').click();
    await page.locator('#thread-actions > summary').click();
    await page.locator('#notification-toggle').waitFor({state: 'visible'});
    await page.locator('#notification-toggle').click();
    const muted = await page.evaluate(() => localStorage.getItem('hub:notifications_enabled'));
    assert.equal(muted, 'false', 'Toggle button should mute notifications');
    await page.waitForFunction(() => document.querySelector('#notification-toggle .notification-text').textContent === 'Alerts: Muted');
    assert(pushApiCalls.some(call => call.method === 'DELETE' && call.body.endpoint === 'https://push.example.test/subscriptions/mock'), 'muting removes the server-side subscription');

    await page.locator('#notification-toggle').click();
    const unmuted = await page.evaluate(() => localStorage.getItem('hub:notifications_enabled'));
    assert.equal(unmuted, 'true', 'Toggle button should unmute notifications');
    await page.waitForFunction(() => document.querySelector('#notification-toggle .notification-text').textContent === 'Alerts: Push enabled');

    // A configured browser with an unavailable push server keeps foreground alerts honest.
    await page.locator('#notification-toggle').click();
    await page.waitForFunction(() => localStorage.getItem('hub:notifications_enabled') === 'false');
    pushApiMode = 'unavailable';
    await page.locator('#notification-toggle').click();
    await page.waitForFunction(() => document.querySelector('#toast').textContent.includes('Background push is unavailable in this fixture.'));
    assert.equal(await page.evaluate(() => localStorage.getItem('hub:notifications_enabled')), 'true');
    assert.equal(await page.locator('#notification-toggle .notification-text').textContent(), 'Alerts: Tab only');

    // Browser APIs that never settle must also fall back to tab-only alerts after a short bound.
    await page.locator('#notification-toggle').click();
    await page.waitForFunction(() => localStorage.getItem('hub:notifications_enabled') === 'false');
    pushApiMode = 'available';
    await page.evaluate(() => {window.__pushMode = 'hang-ready';});
    await page.locator('#notification-toggle').click();
    await page.waitForFunction(() => document.querySelector('#toast').textContent.includes('Service worker setup timed out'));
    assert.equal(await page.locator('#notification-toggle .notification-text').textContent(), 'Alerts: Tab only');
    await page.evaluate(() => {window.__pushMode = 'success';});
    await page.locator('#notification-toggle').click();
    await page.waitForFunction(() => localStorage.getItem('hub:notifications_enabled') === 'false');
    await page.evaluate(() => {window.__pushMode = 'hang-subscribe';});
    await page.locator('#notification-toggle').click();
    await page.waitForFunction(() => document.querySelector('#toast').textContent.includes('Push subscription setup timed out'));
    assert.equal(await page.locator('#notification-toggle .notification-text').textContent(), 'Alerts: Tab only');

    // 4. Test Question / Needs Attention notification
    // Transition thread-working-1 to pending with a question
    threads[0].activity_status = 'pending';
    threads[0].attention_reason = {
      type: 'question',
      text: 'Should we run the migration in production?',
      options: ['Yes, proceed', 'No, cancel'],
    };
    threads[0].updated_at = new Date().toISOString();

    // Trigger update via loadList
    await page.evaluate(async () => {
      await window.loadList?.();
    });

    // Verify question notification was pushed
    await page.waitForFunction(() => window.__notifications.some(n => n.options?.tag === 'hub-attention-thread-working-1'));
    const questionNotif = await page.evaluate(() => {
      return window.__notifications.find(n => n.options.tag === 'hub-attention-thread-working-1');
    });
    assert.ok(questionNotif, 'Question notification should be triggered');
    assert.equal(questionNotif.title, 'Question: Background task');
    assert(questionNotif.options.body.includes('Should we run the migration in production?'));
    assert(questionNotif.options.body.includes('Yes, proceed'));
    assert.equal(questionNotif.options.requireInteraction, true, 'Question notification must require interaction');
    assert.equal(questionNotif.options.data.taskId, 'thread-working-1');

    // 5. Completion declarations update task state without sending a push notification.
    threads[0].status = 'finished';
    threads[0].activity_status = 'idle';
    threads[0].attention_reason = null;
    threads[0].summary = 'Migration ran successfully. 12 tables updated.';
    threads[0].agent_done_at = new Date().toISOString();
    threads[0].updated_at = new Date().toISOString();

    await page.evaluate(async () => {
      await window.loadList?.();
    });
    assert.equal(
      await page.evaluate(() => window.__notifications.some(n => n.options?.tag === 'hub-done-thread-working-1')),
      false,
      'hub_mark_done must not send a push notification',
    );

    console.log('All notification tests passed successfully!');
  } finally {
    await browser.close();
  }
})().catch(err => {
  console.error('Notification test failed:', err);
  process.exit(1);
});
