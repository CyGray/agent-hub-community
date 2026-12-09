const assert = require('node:assert/strict');
const {chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const base = process.env.HUB_TEST_URL || 'http://127.0.0.1:8788';

(async () => {
  const browser = await chromium.launch({headless: true});
  try {
    for (const width of [390, 1280]) {
      const context = await browser.newContext({
        viewport: {width, height: 844},
        permissions: ['clipboard-read', 'clipboard-write']
      });
      const filesDb = {
        '/home/operator/agent-hub/server.py': {
          path: '/home/operator/agent-hub/server.py',
          display_path: 'server.py',
          name: 'server.py',
          extension: 'py',
          language: 'py',
          content: Array.from({length: 60}, (_, idx) => `# line ${idx + 1}`).join('\n'),
          sha256: 'sha-v1',
          size: 600,
          line_count: 60,
          truncated: false,
          editable: true,
          eol: 'lf',
        },
        'server.py': null,
        'docs/mcp-connector.md': {
          path: '/home/operator/agent-hub/docs/mcp-connector.md',
          display_path: 'docs/mcp-connector.md',
          name: 'mcp-connector.md',
          extension: 'md',
          language: 'md',
          content: '# MCP Connector\n\nSee [server.py](file:///home/operator/agent-hub/server.py#L1) for routes.\n',
          sha256: 'md-sha-1',
          size: 74,
          line_count: 3,
          truncated: false,
          editable: true,
          eol: 'lf',
        },
      };
      filesDb['server.py'] = filesDb['/home/operator/agent-hub/server.py'];
      let simulateConflict = false;
      const savedCalls = [];
      await context.route('**/api/**', async route => {
        const req = route.request(), url = new URL(req.url());
        if (url.pathname === '/api/files' || /^\/api\/conversations\/[^/]+\/file$/.test(url.pathname)) {
          if (req.method() === 'GET') {
            const reqPath = url.searchParams.get('path') || '';
            const rec = filesDb[reqPath];
            if (!rec) return route.fulfill({status: 404, contentType: 'application/json', body: JSON.stringify({error: 'File not found'})});
            return route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify(rec)});
          }
          if (req.method() === 'POST') {
            const body = req.postDataJSON();
            if (simulateConflict && !body.force) {
              simulateConflict = false;
              return route.fulfill({status: 409, contentType: 'application/json', body: JSON.stringify({error: 'File changed on disk since you opened it.', conflict: true})});
            }
            savedCalls.push(body);
            const rec = filesDb[body.path] || filesDb['docs/mcp-connector.md'];
            if (!rec) return route.fulfill({status: 404, contentType: 'application/json', body: JSON.stringify({error: 'File not found'})});
            rec.content = body.content;
            rec.sha256 = `sha-v${savedCalls.length + 1}`;
            rec.size = Buffer.byteLength(body.content, 'utf8');
            rec.line_count = body.content.split('\n').length;
            return route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify({ok: true, ...rec})});
          }
        }
        return route.continue();
      });
      const page = await context.newPage();
      const errors = [];
      page.on('pageerror', e => errors.push(e.message));

      await page.goto(base);
      await page.locator('#dashboard-projects').waitFor();

      // Test markdown rendering with rich components:
      const testContent = [
        '# Header One',
        'Here is an introductory paragraph with **bold**, *italic*, and ~~strikethrough~~ text.',
        '---',
        '## Section Two',
        '- [ ] First checklist item',
        '- [x] Second completed item with checkmark',
        '* [ ] Third unchecked item',
        '***',
        '> [!NOTE]',
        '> This is a helpful note alert box.',
        '',
        '> [!TIP]',
        '> This is a pro-tip callout with great advice.',
        '',
        '> [!WARNING]',
        '> Be careful with this configuration setting.',
        '',
        '> A normal multi-line quote',
        '> that stays in one single blockquote element.',
        '',
        '```js',
        'const greeting = "Hello World";',
        'function greet(name) {',
        '  console.log(greeting, name);',
        '  return 42;',
        '}',
        '```',
        '',
        '```python',
        '# Python helper',
        'def process_data(items: list):',
        '    for item in items:',
        '        print(f"Item: {item}")',
        '    return True',
        '```',
        '',
        '```bash',
        '$ git status --short',
        '$ npm run build -v',
        '```',
        '',
        '```diff',
        '--- a/app.js',
        '+++ b/app.js',
        '@@ -1,3 +1,4 @@',
        '-const oldVal = 1;',
        '+const newVal = 2;',
        '```',
        '',
        'Check out [server.py](file:///home/operator/agent-hub/server.py#L42-L50) and [editor link](vscode://file/home/operator/code.js).',
        'Also visit https://example.org/docs for more info.',
      ].join('\n');

      await page.evaluate(content => {
        // Switch to conversation view and add test message
        document.querySelector('#dashboard').hidden = true;
        document.querySelector('#chat').hidden = false;
        const msg = {
          id: 42,
          role: 'assistant',
          text: content,
          created_at: new Date().toISOString()
        };
        window.state.messages = window.state.messages || new Map();
        window.state.messages.set(42, msg);
        const container = document.querySelector('#messages');
        container.innerHTML = window.messageMarkup(msg);
      }, testContent);

      // Verify horizontal rules
      const hrs = page.locator('#messages hr.message-hr');
      assert.equal(await hrs.count(), 2, 'Should render 2 horizontal rules');

      // Verify task checklist items and tick boxes
      const taskList = page.locator('#messages ul.task-list');
      assert.equal(await taskList.count(), 1, 'Should render a task-list ul');
      const taskItems = page.locator('#messages li.task-list-item');
      assert.equal(await taskItems.count(), 3, 'Should render 3 checklist items');

      const completedItem = page.locator('#messages li.task-list-item.task-done');
      assert.equal(await completedItem.count(), 1, 'Should mark 1 task as completed');
      assert.equal(await completedItem.locator('.task-checkbox.checked').count(), 1);
      assert.equal(await completedItem.locator('svg.task-check-icon').count(), 1);

      const uncheckedItems = page.locator('#messages li.task-list-item:not(.task-done)');
      assert.equal(await uncheckedItems.count(), 2, 'Should have 2 unchecked items');
      assert.equal(await uncheckedItems.first().locator('svg.task-check-icon').count(), 0);

      // Verify Callouts / Alerts
      const noteCallout = page.locator('#messages .callout.callout-note');
      assert.equal(await noteCallout.count(), 1, 'Should render Note callout');
      assert((await noteCallout.textContent()).includes('Note'));
      assert((await noteCallout.textContent()).includes('helpful note alert box'));

      const tipCallout = page.locator('#messages .callout.callout-tip');
      assert.equal(await tipCallout.count(), 1, 'Should render Tip callout');
      assert((await tipCallout.textContent()).includes('Tip'));
      assert((await tipCallout.textContent()).includes('pro-tip callout'));

      const warningCallout = page.locator('#messages .callout.callout-warning');
      assert.equal(await warningCallout.count(), 1, 'Should render Warning callout');
      assert((await warningCallout.textContent()).includes('Warning'));
      assert((await warningCallout.textContent()).includes('careful with this configuration'));

      // Verify standard blockquote grouping
      const blockquote = page.locator('#messages blockquote');
      assert.equal(await blockquote.count(), 1, 'Multi-line blockquote should be grouped into single blockquote');
      assert((await blockquote.textContent()).includes('normal multi-line quote'));
      assert((await blockquote.textContent()).includes('stays in one single blockquote element'));

      // Verify code blocks and terminal aesthetic
      const codeBlocks = page.locator('#messages .code-block');
      assert.equal(await codeBlocks.count(), 4, 'Should render 4 code blocks');

      const jsBlock = codeBlocks.nth(0);
      assert.equal(await jsBlock.locator('.code-dot').count(), 3, 'Code block should have 3 terminal dots');
      assert.equal((await jsBlock.locator('.code-lang').textContent()).toLowerCase(), 'js');
      assert.equal(await jsBlock.locator('button.copy-code').count(), 1);

      // Verify Syntax Highlighting tokens
      assert(await jsBlock.locator('.tok-kw').count() >= 2, 'JS should highlight keywords (const, function, return)');
      assert(await jsBlock.locator('.tok-str').count() >= 1, 'JS should highlight strings ("Hello World")');
      assert(await jsBlock.locator('.tok-fn').count() >= 1, 'JS should highlight functions (greet, log)');

      const pyBlock = codeBlocks.nth(1);
      assert.equal((await pyBlock.locator('.code-lang').textContent()).toLowerCase(), 'python');
      assert(await pyBlock.locator('.tok-kw').count() >= 3, 'Python should highlight keywords (def, for, in, return)');
      assert(await pyBlock.locator('.tok-comment').count() >= 1, 'Python should highlight comments');

      const shBlock = codeBlocks.nth(2);
      assert.equal((await shBlock.locator('.code-lang').textContent()).toLowerCase(), 'bash');
      assert(await shBlock.locator('.tok-prompt').count() >= 2, 'Bash should highlight $ prompts');
      assert(await shBlock.locator('.tok-flag').count() >= 2, 'Bash should highlight --short and -v flags');

      const diffBlock = codeBlocks.nth(3);
      assert.equal((await diffBlock.locator('.code-lang').textContent()).toLowerCase(), 'diff');
      assert(await diffBlock.locator('.tok-diff-add').count() >= 2, 'Diff should highlight additions (+)');
      assert(await diffBlock.locator('.tok-diff-del').count() >= 2, 'Diff should highlight deletions (-)');
      assert(await diffBlock.locator('.tok-diff-hdr').count() >= 1, 'Diff should highlight headers (@@)');

      // Verify Deep links
      const fileLink = page.locator('#messages a.deep-link.file-link');
      assert.equal(await fileLink.count(), 1, 'Should render file link with deep-link class');
      assert.equal((await fileLink.locator('.deep-link-tag').textContent()).toLowerCase(), 'file');
      assert.equal(await fileLink.getAttribute('data-file-url'), 'file:///home/operator/agent-hub/server.py#L42-L50');

      const editorLink = page.locator('#messages a.deep-link.editor-link');
      assert.equal(await editorLink.count(), 1, 'Should render vscode link');

      const bareUrl = page.locator('#messages a[href="https://example.org/docs"]');
      assert.equal(await bareUrl.count(), 1, 'Should autolink bare URLs');

      // Verify Copy response button on assistant message
      const copyResponseBtn = page.locator('#messages .copy-response');
      assert.equal(await copyResponseBtn.count(), 1, 'Assistant message should have Copy response button');
      assert((await copyResponseBtn.textContent()).includes('Copy response'));

      // Test clicking copy response button
      await copyResponseBtn.click();
      await copyResponseBtn.locator('span').filter({hasText: 'Copied'}).waitFor();
      assert((await copyResponseBtn.textContent()).includes('Copied'));
      assert.equal(await copyResponseBtn.evaluate(el => el.classList.contains('copied')), true);
      assert.equal(await page.locator('#toast').textContent(), 'Response copied');
      const copiedText = await page.evaluate(() => navigator.clipboard.readText());
      assert(copiedText.includes('# Header One'));
      assert(copiedText.includes('process_data'));

      // Test clicking copy code button
      const copyCodeBtn = jsBlock.locator('button.copy-code');
      await copyCodeBtn.click();
      await copyCodeBtn.locator('.copy-code-text').filter({hasText: 'Copied'}).waitFor();
      assert((await copyCodeBtn.textContent()).includes('Copied'));
      assert.equal(await page.locator('#toast').textContent(), 'Code copied');
      const copiedCode = await page.evaluate(() => navigator.clipboard.readText());
      assert(copiedCode.includes('console.log(greeting, name);'));
      assert(!copiedCode.includes('<span'), 'Copied code must not contain HTML tags');

      // Test clicking deep file link opens the right file sidebar at target line range
      await fileLink.click();
      await page.locator('#file-sidebar:not([hidden])').waitFor();
      assert.equal(await page.locator('#fv-title').textContent(), 'server.py');
      assert.equal(await page.locator('#fv-line-badge').textContent(), 'L42–50');
      assert.equal(await page.locator('#fv-view .fv-line.is-target').count(), 9, 'Lines 42-50 should be highlighted');

      // Copy path button inside sidebar header copies path with line range
      await page.locator('#fv-copy').click();
      await page.waitForFunction(() => document.querySelector('#toast').textContent.startsWith('Path copied:'));
      assert.equal(await page.locator('#toast').textContent(), 'Path copied: /home/operator/agent-hub/server.py#L42-L50');
      const copiedPath = await page.evaluate(() => navigator.clipboard.readText());
      assert.equal(copiedPath, '/home/operator/agent-hub/server.py#L42-L50');

      // Switch to Edit mode, edit content, collapse & re-expand while preserving edits, then save
      await page.locator('#fv-mode-edit').click();
      const editor = page.locator('#fv-editor');
      await editor.waitFor({state: 'visible'});
      const editedText = (await editor.inputValue()) + '\n# edited in sidebar';
      await editor.fill(editedText);
      assert.equal(await page.locator('#fv-status-pill').textContent(), 'Unsaved');

      // Collapse sidebar and verify edits survive re-expand
      await page.locator('#fv-collapse').click();
      assert.equal(await page.locator('#file-sidebar').isHidden(), true, 'Collapsing hides #file-sidebar');
      assert.equal(await page.locator('#toggle-file-sidebar').getAttribute('aria-expanded'), 'false');
      assert.equal(await page.locator('#topbar-file-dirty').isVisible(), true, 'Topbar dirty dot stays visible when collapsed');
      if (width >= 1100) {
        assert.equal(await page.locator('#file-sidebar-rail').isVisible(), true, 'Desktop collapsed rail appears');
        await page.locator('#fv-rail-expand').click();
      } else {
        await page.locator('#toggle-file-sidebar').click();
      }
      await page.locator('#file-sidebar:not([hidden])').waitFor();
      assert.equal(await editor.inputValue(), editedText, 'Unsaved edits must survive collapse/re-expand');

      // Toggle wide/split expand on desktop (hidden on full-width mobile drawer) and soft-wrap toggle
      if (width >= 1100) {
        await page.locator('#fv-expand').click();
        assert.equal(await page.locator('#file-sidebar.is-wide').count(), 1);
        await page.locator('#fv-expand').click();
        assert.equal(await page.locator('#file-sidebar.is-wide').count(), 0);
      } else {
        assert.equal(await page.locator('#fv-expand').isHidden(), true, 'Wide-expand icon is hidden on full-width mobile drawer');
      }
      const initialWrap = await page.locator('#fv-wrap').getAttribute('aria-pressed');
      await page.locator('#fv-wrap').click();
      assert.notEqual(await page.locator('#fv-wrap').getAttribute('aria-pressed'), initialWrap);
      await page.locator('#fv-wrap').click();
      assert.equal(await page.locator('#fv-wrap').getAttribute('aria-pressed'), initialWrap);

      // Save edits
      await page.locator('#fv-save').click();
      await page.waitForFunction(() => document.querySelector('#fv-status-pill')?.textContent === 'Saved');
      assert.equal(savedCalls.length, 1);
      assert.equal(savedCalls[0].content, editedText);

      // Close sidebar cleanly
      await page.locator('#fv-close').click();
      assert.equal(await page.locator('#file-sidebar').isHidden(), true);

      // Verify ANSI sequence rendering
      const ansiHtml = await page.evaluate(() => window.renderAnsi('\u001b[32mSuccess\u001b[0m and \u001b[1;31mError\u001b[0m'));
      assert(ansiHtml.includes('class="ansi-green"'), 'Should render ansi-green');
      assert(ansiHtml.includes('class="ansi-bold ansi-red"'), 'Should render ansi-bold ansi-red');

      // Verify Strikethrough
      const delEl = page.locator('#messages del');
      assert.equal(await delEl.count(), 1, 'Should render strikethrough <del>');
      assert.equal(await delEl.textContent(), 'strikethrough');

      // Test User Message with Markdown & Code Blocks
      const userMarkdownTest = [
        'Please review **important** changes in `server.py`:',
        '- [ ] First checklist item from user',
        '- [x] Completed item from user',
        '```js',
        'const userCode = 123;',
        '```',
      ].join('\n');

      await page.evaluate(content => {
        const userMsg = {
          id: 101,
          role: 'user',
          text: content,
          created_at: new Date().toISOString()
        };
        window.state.messages.set(101, userMsg);
        const container = document.querySelector('#messages');
        container.innerHTML = window.messageMarkup(userMsg);
      }, userMarkdownTest);

      const userBubble = page.locator('article.message.user[data-message="101"]');
      assert.equal(await userBubble.count(), 1, 'User message article should render');
      assert.equal(await userBubble.locator('strong').textContent(), 'important');
      assert.equal(await userBubble.locator('code').first().textContent(), 'server.py');
      assert.equal(await userBubble.locator('a.file-ref-link').count(), 1, 'Inline code file reference should be clickable');
      assert.equal(await userBubble.locator('.task-list-item').count(), 2);
      assert.equal(await userBubble.locator('.code-block').count(), 1);
      assert.equal((await userBubble.locator('.code-block code').textContent()).trim(), 'const userCode = 123;');

      // Clicking inline code `server.py` opens the right sidebar
      await userBubble.locator('a.file-ref-link').first().click();
      await page.locator('#file-sidebar:not([hidden])').waitFor();
      assert.equal(await page.locator('#fv-title').textContent(), 'server.py');

      // Test conflict banner (409) and force overwrite
      await page.locator('#fv-mode-edit').click();
      await page.locator('#fv-editor').fill('# trigger conflict');
      simulateConflict = true;
      await page.locator('#fv-save').click();
      await page.locator('#fv-banner [data-fv-action="overwrite"]').waitFor();
      assert.equal(await page.locator('#fv-status-pill').textContent(), 'Conflict');
      await page.locator('#fv-banner [data-fv-action="overwrite"]').click();
      await page.waitForFunction(() => document.querySelector('#fv-status-pill')?.textContent === 'Saved');
      await page.locator('#fv-close').click();

      // Test bare relative file reference, bold markdown link, and Markdown preview mode
      await page.evaluate(() => {
        const extraMsg = {
          id: 106,
          role: 'assistant',
          text: 'Updated docs/mcp-connector.md:2 and **[server.py](file:///home/operator/agent-hub/server.py#L5)**.',
          created_at: new Date().toISOString(),
        };
        window.state.messages.set(106, extraMsg);
        document.querySelector('#messages').innerHTML = window.messageMarkup(extraMsg);
      });
      assert.equal(await page.locator('article.message.assistant[data-message="106"] a.file-ref-link').count(), 1, 'Bare relative path should be clickable');
      assert.equal(await page.locator('article.message.assistant[data-message="106"] strong a.file-link').count(), 1, 'Bold-wrapped file link should remain clickable');
      await page.locator('article.message.assistant[data-message="106"] a.file-ref-link').click();
      await page.locator('#file-sidebar:not([hidden])').waitFor();
      assert.equal(await page.locator('#fv-title').textContent(), 'mcp-connector.md');
      assert.equal(await page.locator('#fv-mode-preview').isVisible(), true, 'Preview tab shows for markdown files');
      await page.locator('#fv-mode-preview').click();
      assert.equal(await page.locator('#fv-preview h2').textContent(), 'MCP Connector');
      await page.locator('#fv-close').click();

      // Test Project Radar & Memories rendering in User Message
      const radarPromptTest = [
        '<PROJECT_RADAR>',
        'Project: Agent Hub (agent-hub)',
        '',
        '[Recent Completed Work (Last 24h)]',
        '- task-20261021-033507-28ad9735 [agy]: Migration evaluation',
        '- task-20261020-152457-3a97ee2a [agy]: Add app logo in left side',
        '',
        '[Shared Project Memories & Gotchas]',
        '- [checkpoint] (import-github-project): sample-notes has been imported and registered on server.',
        '- [gotcha] (token-ttl): Token expires in 60s, renew before turn.',
        '</PROJECT_RADAR>',
        '',
        'Can you also fix the task modification and other messages and memories and things that we send to the agent on my side?',
      ].join('\n');

      await page.evaluate(content => {
        const radarMsg = {
          id: 102,
          role: 'user',
          text: content,
          created_at: new Date().toISOString()
        };
        window.state.messages.set(102, radarMsg);
        const container = document.querySelector('#messages');
        container.innerHTML = window.messageMarkup(radarMsg);
      }, radarPromptTest);

      const radarArticle = page.locator('article.message.user[data-message="102"]');
      assert.equal(await radarArticle.count(), 1);
      const radarCard = radarArticle.locator('details.project-radar-card');
      assert.equal(await radarCard.count(), 1, 'Project Radar card should render');
      assert((await radarCard.locator('.radar-project-chip').textContent()).includes('Agent Hub'));
      assert((await radarCard.locator('.radar-badge.memory-badge').textContent()).includes('2 memories'));
      assert((await radarCard.locator('.radar-badge.recent-badge').textContent()).includes('2 recent'));

      // Verify memories list
      const memoryItems = radarCard.locator('.radar-memory-item');
      assert.equal(await memoryItems.count(), 2);
      assert.equal(await memoryItems.nth(0).locator('.memory-cat-pill').textContent(), 'checkpoint');
      assert.equal(await memoryItems.nth(0).locator('.memory-key-tag').textContent(), 'import-github-project');
      assert.equal(await memoryItems.nth(0).locator('.memory-tags').count(), 1);
      assert.equal(await memoryItems.nth(0).locator('.memory-tags + .memory-text').count(), 1);
      assert.equal(await memoryItems.nth(1).locator('.memory-cat-pill').textContent(), 'gotcha');
      assert.equal(await memoryItems.nth(1).locator('.memory-key-tag').textContent(), 'token-ttl');

      // Verify user prompt text rendered below radar card in paragraph, no raw XML tags
      const articleText = await radarArticle.textContent();
      assert(!articleText.includes('<PROJECT_RADAR>'), 'Raw XML tag <PROJECT_RADAR> must not be displayed');
      assert(!articleText.includes('</PROJECT_RADAR>'), 'Raw XML tag </PROJECT_RADAR> must not be displayed');
      assert(articleText.includes('Can you also fix the task modification'), 'User prompt must be visible below radar card');

      // Test getUserMessageText copies actual prompt cleanly
      const copiedUserText = await page.evaluate(() => {
        const art = document.querySelector('article.message.user[data-message="102"]');
        return window.getUserMessageText ? window.getUserMessageText(art) : '';
      });
      assert.equal(copiedUserText, 'Can you also fix the task modification and other messages and memories and things that we send to the agent on my side?');

      // Test Task Notification rendering
      const notifXml = [
        '<task-notification>',
        '<task-id>bcql6e221</task-id>',
        '<tool-use-id>toolu_01XyzqqXoAyFoNshHpy7SkJW</tool-use-id>',
        '<output-file>/tmp/claude-1001/tasks/bcql6e221.output</output-file>',
        '<status>killed</status>',
        '<summary>Background command was stopped because the system is running low on memory</summary>',
        '<note>This is not a failure of the command. Claude Code stopped it because the system was critically low on memory.</note>',
        '</task-notification>',
      ].join('\n');

      await page.evaluate(content => {
        const notifMsg = {
          id: 103,
          role: 'user',
          text: content,
          created_at: new Date().toISOString()
        };
        window.state.messages.set(103, notifMsg);
        const container = document.querySelector('#messages');
        container.innerHTML = window.messageMarkup(notifMsg);
      }, notifXml);

      const notifCard = page.locator('article.message.user[data-message="103"] .task-notif-card.status-killed');
      assert.equal(await notifCard.count(), 1, 'Task notification card should render with status-killed');
      assert.equal(await notifCard.locator('.task-notif-status-badge').textContent(), 'killed');
      assert.equal(await notifCard.locator('.task-notif-id').textContent(), 'bcql6e221');
      assert((await notifCard.locator('.task-notif-summary').textContent()).includes('Background command was stopped'));
      assert((await notifCard.locator('.task-notif-note').textContent()).includes('critically low on memory'));
      assert((await notifCard.locator('.task-notif-file').textContent()).includes('bcql6e221.output'));

      // Test Sub-Agent Report rendering
      const subagentXml = [
        '<subagent_notification>',
        JSON.stringify({
          agent_path: "01a08c2a-890f-7403",
          status: {
            completed: "## Audit Report\n- Point 1: **Safe**\n- Point 2: Fixed"
          }
        }),
        '</subagent_notification>',
      ].join('\n');

      await page.evaluate(content => {
        const subMsg = {
          id: 104,
          role: 'user',
          text: content,
          created_at: new Date().toISOString()
        };
        window.state.messages.set(104, subMsg);
        const container = document.querySelector('#messages');
        container.innerHTML = window.messageMarkup(subMsg);
      }, subagentXml);

      const subagentCard = page.locator('article.message.user[data-message="104"] .subagent-notif-card');
      assert.equal(await subagentCard.count(), 1, 'Sub-agent card should render');
      assert.equal(await subagentCard.locator('.subagent-notif-id').textContent(), '01a08c2a-890');
      assert.equal(await subagentCard.locator('h3').textContent(), 'Audit Report');
      assert.equal(await subagentCard.locator('.subagent-notif-body strong').textContent(), 'Safe');

      // Test Shell Command rendering
      const shellXml = [
        '<user_shell_command>',
        '<command>tmux resize-window -A</command>',
        '<result>',
        'Exit code: 0',
        'Output: ok',
        '</result>',
        '</user_shell_command>',
      ].join('\n');

      await page.evaluate(content => {
        const shMsg = {
          id: 105,
          role: 'user',
          text: content,
          created_at: new Date().toISOString()
        };
        window.state.messages.set(105, shMsg);
        const container = document.querySelector('#messages');
        container.innerHTML = window.messageMarkup(shMsg);
      }, shellXml);

      const shellCard = page.locator('article.message.user[data-message="105"] .shell-command-card');
      assert.equal(await shellCard.count(), 1, 'Shell command card should render');
      assert((await shellCard.locator('.shell-command-head').textContent()).includes('tmux resize-window -A'));
      assert((await shellCard.locator('.shell-command-output').textContent()).includes('Exit code: 0'));

      assert.equal(errors.length, 0, `Errors during rendering: ${errors.join(', ')}`);
      console.log(`${width}px: Horizontal rules, tick boxes, callouts, syntax highlighting, copy-code, copy-response, deep-links, ANSI colors, user markdown, project radar & memories, task notifications, subagent reports all passed!`);
      await page.close();
    }
  } finally {
    await browser.close();
  }
})().catch(err => {
  console.error(err);
  process.exitCode = 1;
});
