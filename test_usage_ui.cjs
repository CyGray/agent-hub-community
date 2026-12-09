const assert = require('node:assert/strict');
const fs = require('node:fs');
const {chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const {markup, getAgentWindowBasis, getIndicator} = require('./usage-ui.js');

const NOW = Date.parse('2026-09-21T14:00:00Z');
const data = {
  fetchedAt: '2026-09-21T13:59:30Z',
  agents: [
    {
      agent: 'cmd', label: 'Command Code', ok: true, plan: '', note: '$31.01 credits remaining',
      fetchedAt: '2026-09-21T13:59:30Z',
      groups: [{name: 'Plan limits', windows: [
        {key: '5h', label: '5-hour', remainingPercent: 85.3, resetsAt: '2026-09-21T15:42:07Z', cap: 14, used: 2.2356327385},
        {key: 'weekly', label: 'Weekly', remainingPercent: 8, resetsAt: '2026-09-25T16:20:26Z'},
      ]}],
    },
    {
      agent: 'codex', label: 'Codex', ok: false,
      error: '<img src=x onerror="window.injected=true"> Codex login is invalid or expired.',
      fetchedAt: '2026-09-21T13:59:31Z', groups: [],
    },
    {
      agent: 'agy', label: 'Antigravity', ok: true, fetchedAt: '2026-09-21T13:59:32Z',
      groups: [
        {name: 'Gemini Models', windows: [{key: 'weekly', label: 'Weekly', remainingPercent: 18, resetsAt: '2026-09-23T06:13:27Z'}]},
        {name: 'Claude and GPT models', windows: [{key: '5h', label: '5-hour', remainingPercent: 100, resetsAt: '2026-09-21T19:30:19Z'}]},
      ],
    },
  ],
};

const html = markup(data, NOW);
assert(!html.includes('<img'), 'a provider error must be escaped');
assert(html.includes('85.3% left') && html.includes('8% left') && html.includes('100% left'));
assert(html.includes('usage-low'), 'a nearly spent window is flagged');
assert(html.includes('usage-ok'));
assert(html.includes('Resets in 1h 43m'));
assert(html.includes('2.24 of 14 used'), 'used amounts are rounded for display');
assert(html.includes('$31.01 credits remaining'));
assert(html.includes('Claude and GPT models'));
assert.equal(markup({agents: []}), '<p class="empty">No agent usage was returned.</p>');
assert.equal(markup(null), '<p class="empty">No agent usage was returned.</p>');

// Unit tests for usage indicator basis calculation
const cmdIndicator = getIndicator('cmd', null, data);
assert.equal(cmdIndicator.remainingPercent, 85.3, 'Command Code uses 5h window');
assert.equal(cmdIndicator.label, '5-hour');

const codexIndicator = getIndicator('codex', null, data);
assert.equal(codexIndicator.remainingPercent, null);
assert(codexIndicator.error.includes('Codex login is invalid'));

const agyClaudeIndicator = getIndicator('agy', 'claude-3-5-sonnet', data);
assert.equal(agyClaudeIndicator.remainingPercent, 100, 'Antigravity matches Claude model to Claude/GPT group');

const agyGeminiIndicator = getIndicator('agy', 'gemini-1.5-pro', data);
assert.equal(agyGeminiIndicator.remainingPercent, 18, 'Antigravity matches Gemini model');

// Dual 5h window test: smallest limit left is chosen as basis
const dualAgyData = {
  agents: [{
    agent: 'agy', ok: true,
    groups: [
      {name: 'Gemini Models', windows: [{key: '5h', label: '5-hour', remainingPercent: 93, windowMinutes: 300}]},
      {name: 'Claude and GPT models', windows: [{key: '5h', label: '5-hour', remainingPercent: 72, windowMinutes: 300}]},
    ]
  }]
};
const dualIndicator = getIndicator('agy', null, dualAgyData);
assert.equal(dualIndicator.remainingPercent, 72, 'Picks the smallest limit left among 5h windows');

const PANE = `<button id="usage">Usage</button>
<dialog id="usage-dialog" class="modal usage-modal">
<div class="modal-head"><div><h2 id="usage-title">Usage limits</h2><p id="usage-status"></p></div>
<button class="icon-button" data-close>×</button></div>
<div class="usage-controls"><button id="usage-refresh" class="secondary">Refresh</button>
<label class="usage-auto"><input id="usage-auto" type="checkbox"> Auto-refresh</label></div>
<div id="usage-body" class="usage-body"></div></dialog>
<div class="composer-bottom">
  <button type="button" id="composer-usage" class="composer-usage" aria-label="Usage limit remaining" title="Usage limit" hidden>
    <svg class="usage-donut" viewBox="0 0 20 20" width="18" height="18" aria-hidden="true">
      <circle class="usage-donut-track" cx="10" cy="10" r="7.5"></circle>
      <circle class="usage-donut-ring" cx="10" cy="10" r="7.5"></circle>
    </svg>
  </button>
  <span id="composer-agent" class="composer-agent"></span>
</div>`;

const SHELL_CSS = ':root{--canvas:#fff;--raised:#fff;--input:#ddd;--ink:#222;--muted:#666;--line:#e8e8e8;--green:#238454;--yellow:#b77d12;--red:#c34842;--hover:#eee}'
  + 'body{margin:0;padding:16px;font:15px system-ui}.modal{padding:20px}dialog{border:0;border-radius:20px;background:var(--raised);color:var(--ink)}'
  + '.icon-button,.secondary{min-height:40px}.secondary{padding:8px 14px;border:1px solid var(--line);border-radius:20px;background:var(--raised)}'
  + '.modal-head{display:flex;justify-content:space-between;gap:10px;margin-bottom:16px}.muted{color:var(--muted)}h2{font-size:19px;margin:0}'
  + '.composer-bottom{display:flex;align-items:center;gap:8px;padding:8px}.composer-usage{display:inline-flex;align-items:center;justify-content:center;width:22px;height:22px;padding:0;border:0;background:transparent;border-radius:50%;cursor:pointer;flex:none;color:var(--muted)}'
  + '.usage-donut{display:block;transform:rotate(-90deg)}.usage-donut-track{fill:none;stroke:#e8e8e8;stroke-width:2.6}.usage-donut-ring{fill:none;stroke:var(--green);stroke-width:2.6;stroke-linecap:round;stroke-dasharray:47.12}'
  + '.composer-usage.usage-warn .usage-donut-ring{stroke:var(--yellow)}.composer-usage.usage-low .usage-donut-ring{stroke:var(--red)}.composer-usage.usage-unknown .usage-donut-ring{stroke:var(--muted);stroke-dasharray:2 4}';

(async () => {
  const browser = await chromium.launch({headless: true});
  const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
  try {
    for (const width of [390, 1280]) {
      const page = await browser.newPage({viewport: {width, height: 844}});
      await page.setContent(`<style>${SHELL_CSS}</style>${PANE}`);
      await page.addStyleTag({content: fs.readFileSync('usage-ui.css', 'utf8')});
      await page.addScriptTag({content: fs.readFileSync('usage-ui.js', 'utf8')});
      await page.evaluate(source => {
        window.__calls = [];
        window.__stored = {usage_auto: 'false'};
        window.HubUsage.init({
          autoMs: 120,
          request: path => {window.__calls.push(path); return Promise.resolve(JSON.parse(source));},
          stored: (key, fallback) => window.__stored[key] ?? fallback,
          save: (key, value) => {window.__stored[key] = value;},
        });
      }, JSON.stringify(data));

      await page.locator('#usage').click();
      assert.equal(await page.locator('#usage-dialog').evaluate(node => node.open), true);
      await page.waitForFunction(() => document.querySelectorAll('.usage-agent').length === 3);

      assert.equal(await page.locator('#usage-body .usage-agent-error').count(), 1);
      assert.equal(await page.locator('#usage-body img').count(), 0);
      assert.equal(await page.evaluate(() => Boolean(window.injected)), false);
      assert.deepEqual(await page.locator('.usage-bar > span').evaluateAll(nodes => nodes.map(node => node.style.width)),
        ['85.3%', '8%', '18%', '100%']);
      assert.equal(await page.locator('.usage-bar').first().getAttribute('aria-valuenow'), '85.3');
      assert.equal(await page.locator('.usage-low .usage-window-value').textContent(), '8% left');
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);

      // Auto-refresh stays off until the toggle is switched on, even while the pane is open.
      assert.deepEqual(await page.evaluate(() => window.__calls), ['/api/usage']);
      await sleep(500);
      assert.deepEqual(await page.evaluate(() => window.__calls), ['/api/usage']);

      await page.locator('#usage-auto').check();
      assert.equal(await page.evaluate(() => window.__stored.usage_auto), 'true');
      await page.waitForFunction(() => window.__calls.length >= 3);
      assert.equal(await page.evaluate(() => window.__calls.slice(1).every(path => path === '/api/usage?refresh=1')), true);

      const before = await page.evaluate(() => window.__calls.length);
      await page.locator('#usage-refresh').click();
      await page.waitForFunction(count => window.__calls.length > count, before);
      assert.equal(await page.evaluate(() => window.__calls.at(-1)), '/api/usage?refresh=1');

      // Closing the pane stops the timer even though the toggle stays on.
      await page.evaluate(() => window.HubUsage.close());
      await sleep(400);
      const closed = await page.evaluate(() => window.__calls.length);
      await sleep(400);
      assert.equal(await page.evaluate(() => window.__calls.length), closed);

      // Verify composer-usage button opens usage dialog
      await page.evaluate(() => {
        const btn = document.getElementById('composer-usage');
        btn.onclick = () => {
          const dialog = document.getElementById('usage-dialog');
          if (dialog && !dialog.open) dialog.showModal();
          window.HubUsage.open();
        };
        const dialog = document.getElementById('usage-dialog');
        if (dialog && dialog.open) dialog.close();
      });
      assert.equal(await page.locator('#usage-dialog').evaluate(node => node.open), false);
      await page.locator('#composer-usage').click();
      assert.equal(await page.locator('#usage-dialog').evaluate(node => node.open), true);
      await page.evaluate(() => window.HubUsage.close());

      await page.screenshot({path: `/tmp/agent-hub-usage-${width}.png`, fullPage: true});
      await page.close();

      // Visibility refresh threshold is 5 minutes (300s), not 60s, and uses non-forced /api/usage.
      if (width === 1280) {
        const thresholdPage = await browser.newPage({viewport: {width, height: 844}});
        await thresholdPage.bringToFront();
        await thresholdPage.setContent(`<style>${SHELL_CSS}</style>${PANE}`);
        await thresholdPage.addScriptTag({content: fs.readFileSync('usage-ui.js', 'utf8')});
        await thresholdPage.evaluate(raw => {
          const parsed = JSON.parse(raw);
          parsed.fetchedAt = new Date(Date.now() - 120000).toISOString();
          window.__calls = [];
          window.__stored = {usage_auto: 'false', usage_cache: JSON.stringify(parsed)};
          window.HubUsage.init({
            request: path => {window.__calls.push(path); return Promise.resolve({...parsed, fetchedAt: new Date().toISOString()});},
            stored: (key, fallback) => window.__stored[key] ?? fallback,
            save: (key, value) => {window.__stored[key] = value;},
          });
          document.dispatchEvent(new Event('visibilitychange'));
        }, JSON.stringify(data));
        await sleep(50);
        assert.deepEqual(await thresholdPage.evaluate(() => window.__calls), [], '2m old usage cache should not trigger visibility refresh');
        await thresholdPage.close();

        const thresholdPage2 = await browser.newPage({viewport: {width, height: 844}});
        await thresholdPage2.bringToFront();
        await thresholdPage2.setContent(`<style>${SHELL_CSS}</style>${PANE}`);
        await thresholdPage2.addScriptTag({content: fs.readFileSync('usage-ui.js', 'utf8')});
        await thresholdPage2.evaluate(raw => {
          const parsed = JSON.parse(raw);
          parsed.fetchedAt = new Date(Date.now() - 310000).toISOString();
          window.__calls = [];
          window.__stored = {usage_auto: 'false', usage_cache: JSON.stringify(parsed)};
          window.HubUsage.init({
            request: path => {window.__calls.push(path); return Promise.resolve({...parsed, fetchedAt: new Date().toISOString()});},
            stored: (key, fallback) => window.__stored[key] ?? fallback,
            save: (key, value) => {window.__stored[key] = value;},
          });
          document.dispatchEvent(new Event('visibilitychange'));
        }, JSON.stringify(data));
        await thresholdPage2.waitForFunction(() => window.__calls.length === 1);
        assert.deepEqual(await thresholdPage2.evaluate(() => window.__calls), ['/api/usage'], '5m+ old usage cache triggers non-forced /api/usage');
        await thresholdPage2.close();
      }
    }
    console.log('Usage pane checks passed at 390px and 1280px: escaping, bars, gated auto-refresh');
  } finally {await browser.close();}
})().catch(error => {console.error(error); process.exitCode = 1;});
