const assert = require('node:assert/strict');
const fs = require('node:fs');
const {chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright');

const NOW = Date.parse('2026-10-13T01:00:00Z');
const mockUsage = {
  fetchedAt: '2026-10-13T00:59:00Z',
  agents: [
    {
      agent: 'cmd', label: 'Command Code', ok: true,
      groups: [{name: 'Plan limits', windows: [
        {key: '5h', label: '5-hour', remainingPercent: 88.5, windowMinutes: 300, resetsAt: '2026-10-13T04:00:00Z'},
        {key: 'weekly', label: 'Weekly', remainingPercent: 40, windowMinutes: 10080},
      ]}],
    },
    {
      agent: 'codex', label: 'Codex', ok: true,
      groups: [{name: 'Plus', windows: [
        {key: '5h', label: '5-hour', remainingPercent: 8.0, windowMinutes: 300, resetsAt: '2026-10-13T03:30:00Z'},
      ]}],
    },
    {
      agent: 'agy', label: 'Antigravity', ok: true,
      groups: [
        {name: 'Gemini Models', windows: [
          {key: '5h', label: '5-hour', remainingPercent: 25.0, windowMinutes: 300, resetsAt: '2026-10-13T05:00:00Z'},
          {key: 'weekly', label: 'Weekly', remainingPercent: 80.0, windowMinutes: 10080},
        ]},
        {name: 'Claude and GPT models', windows: [
          {key: '5h', label: '5-hour', remainingPercent: 95.0, windowMinutes: 300, resetsAt: '2026-10-13T05:30:00Z'},
          {key: 'weekly', label: 'Weekly', remainingPercent: 70.0, windowMinutes: 10080},
        ]},
      ],
    },
    {
      agent: 'claude', label: 'Claude', ok: false,
      error: 'Claude CLI not logged in',
      groups: [],
    },
  ],
};

(async () => {
  const browser = await chromium.launch({headless: true});
  try {
    for (const width of [390, 1280]) {
      const page = await browser.newPage({viewport: {width, height: 844}});

      // Load app html shell
      const html = fs.readFileSync('index.html', 'utf8');
      await page.setContent(html);
      await page.addStyleTag({content: fs.readFileSync('app.css', 'utf8')});
      await page.addStyleTag({content: fs.readFileSync('usage-ui.css', 'utf8')});
      await page.addScriptTag({content: fs.readFileSync('usage-ui.js', 'utf8')});
      await page.addScriptTag({content: fs.readFileSync('app.js', 'utf8')});

      // Initialize HubUsage with mock data
      await page.evaluate(mock => {
        window.HubUsage.init({
          request: () => Promise.resolve(mock),
          stored: (key, fallback) => key === 'usage_cache' ? JSON.stringify(mock) : fallback,
          save: () => {},
        });
      }, mockUsage);

      // Verify composer-usage button exists
      const usageBtn = page.locator('#composer-usage');
      assert.equal(await usageBtn.count(), 1, '#composer-usage element exists');

      // Unhide chat view for composer testing
      await page.evaluate(() => {
        document.getElementById('chat').hidden = false;
        window.renderUsageDonut('cmd', 'command-model');
      });
      assert.equal(await usageBtn.isVisible(), true, 'usage button visible');
      assert.equal(await usageBtn.getAttribute('class'), 'composer-usage usage-ok');
      const cmdTitle = await usageBtn.getAttribute('title');
      assert(cmdTitle.includes('88.5% left (5-hour) · Command Code'), `Command Code title matches: ${cmdTitle}`);
      assert(cmdTitle.includes('Click to view usage limits'));

      // Check SVG dashoffset for 88.5%
      const cmdOffset = await page.locator('#composer-usage .usage-donut-ring').evaluate(el => el.style.strokeDashoffset);
      const expectedOffset = (47.12 * (1 - 0.885)).toFixed(2) + 'px';
      assert.equal(cmdOffset, expectedOffset, 'strokeDashoffset matches percentage');

      // 2. Test Codex (8.0% -> usage-low)
      await page.evaluate(() => {
        window.renderUsageDonut('codex', 'gpt-5');
      });
      assert.equal(await usageBtn.getAttribute('class'), 'composer-usage usage-low');
      const codexTitle = await usageBtn.getAttribute('title');
      assert(codexTitle.includes('8% left (5-hour) · Codex'), `Codex title matches: ${codexTitle}`);

      // 3. Test Antigravity model matching:
      // Gemini model -> 25% (usage-warn)
      await page.evaluate(() => {
        window.renderUsageDonut('agy', 'gemini-2.0-flash');
      });
      assert.equal(await usageBtn.getAttribute('class'), 'composer-usage usage-warn');
      const agyGeminiTitle = await usageBtn.getAttribute('title');
      assert(agyGeminiTitle.includes('25% left (5-hour) · Antigravity'), `Agy gemini title matches: ${agyGeminiTitle}`);

      // Claude model in Antigravity -> 95% (usage-ok)
      await page.evaluate(() => {
        window.renderUsageDonut('agy', 'claude-3-7-sonnet');
      });
      assert.equal(await usageBtn.getAttribute('class'), 'composer-usage usage-ok');
      const agyClaudeTitle = await usageBtn.getAttribute('title');
      assert(agyClaudeTitle.includes('95% left (5-hour) · Antigravity'), `Agy claude title matches: ${agyClaudeTitle}`);

      // 4. Test error agent (Claude -> usage-unknown)
      await page.evaluate(() => {
        window.renderUsageDonut('claude', null);
      });
      assert.equal(await usageBtn.getAttribute('class'), 'composer-usage usage-unknown');
      const claudeTitle = await usageBtn.getAttribute('title');
      assert(claudeTitle.includes('Claude: Claude CLI not logged in'), `Claude error title matches: ${claudeTitle}`);

      // 5. Test clicking #composer-usage opens the usage popover.
      assert.equal(await page.locator('#usage-popover').isHidden(), true);
      await usageBtn.click();
      assert.equal(await page.locator('#usage-popover').isVisible(), true);
      assert.equal(await usageBtn.getAttribute('aria-expanded'), 'true');
      await page.locator('#usage-popover-close').click();
      assert.equal(await page.locator('#usage-popover').isHidden(), true);
      assert.equal(await usageBtn.getAttribute('aria-expanded'), 'false');

      // 6. Test hiding when agent is null
      await page.evaluate(() => {
        window.renderUsageDonut(null);
      });
      assert.equal(await usageBtn.isHidden(), true, 'hidden when agent is null');

      // Re-render Command Code with label to capture screenshot with active donut
      await page.evaluate(() => {
        document.getElementById('composer-agent').textContent = 'Command Code · default';
        window.renderUsageDonut('cmd', 'command-model');
      });

      await page.screenshot({path: `/tmp/agent-hub-donut-${width}.png`});
      await page.close();
    }
    console.log('Composer usage donut tests passed at 390px and 1280px!');
  } finally {
    await browser.close();
  }
})().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
