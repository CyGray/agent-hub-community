// Image attachment regressions: a picked photo is uploaded into the project, previewed above the
// composer, described by the vision sub-agent, and the description plus the stored path is what
// the agent receives ahead of the user's own words.
// Requires a running hub, like test_browser.cjs: HUB_TEST_URL (default 127.0.0.1:8787).
const assert = require('node:assert/strict');
const {chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const base = process.env.HUB_TEST_URL || 'http://127.0.0.1:8787';
// A real 1x1 PNG, so the preview <img> has actual bytes to load.
const PNG = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==';
const STORED = {
  name: '20260101-000000-abc123-shot.png',
  path: 'assets/upload/20260101-000000-abc123-shot.png',
  url: '/api/uploads/p1/20260101-000000-abc123-shot.png',
  mime: 'image/png',
  bytes: 68,
};

(async () => {
  const browser = await chromium.launch({headless:true});
  try {
    const context = await browser.newContext();
    const uploads = [], visions = [];
    await context.route('**/api/uploads', route => {
      uploads.push(route.request().postDataJSON());
      return route.fulfill({status:201, contentType:'application/json', body:JSON.stringify(STORED)});
    });
    await context.route('**/api/uploads/**', route => route.fulfill({
      status:200, contentType:'image/png', body:Buffer.from(PNG, 'base64'),
    }));
    await context.route('**/api/vision', route => {
      visions.push(route.request().postDataJSON());
      return route.fulfill({status:200, contentType:'application/json', body:JSON.stringify({
        text:'A red square on a white background.', model:'deepseek/deepseek-v4.1-flash', described:true, error:'',
      })});
    });

    const page = await context.newPage();
    await page.goto(base + '/', {waitUntil:'domcontentloaded'});
    await page.waitForSelector('#attach', {state:'attached', timeout:15000});

    // A new draft is the composer's cleanest owner: it needs no live conversation to send into.
    await page.waitForFunction(() => (state.projects || []).some(project => !project.external), null, {timeout:20000});
    await page.locator('#topbar-new').click();
    await page.waitForFunction(() => Boolean(state.draft?.project_id), null, {timeout:15000});
    const draftId = await page.evaluate(() => state.draft.id);
    const attachments = () => page.evaluate(id => (state.attachments.get(id) || []).map(a => ({...a})), draftId);

    await page.setInputFiles('#image-input', {name:'shot.png', mimeType:'image/png', buffer:Buffer.from(PNG, 'base64')});
    await page.waitForFunction(id => (state.attachments.get(id) || []).some(a => a.status === 'ready'), draftId, {timeout:20000});

    assert.equal(uploads.length, 1, 'the picked file is uploaded exactly once');
    assert.match(uploads[0].data, /^data:image\/png;base64,/, 'the file travels as a data URL');
    assert.equal(uploads[0].projectId, await page.evaluate(() => state.draft.project_id), 'the upload is scoped to the draft project');
    assert.equal(visions.length, 1, 'the stored image is described exactly once');
    assert.equal(visions[0].path, STORED.path, 'the vision sub-agent is handed the stored path');

    const [attachment] = await attachments();
    assert.equal(attachment.status, 'ready');
    assert.equal(attachment.description, 'A red square on a white background.');

    // The chip previews the stored image through the Hub, not a copy held in the page.
    assert.equal(await page.locator('.attachment').count(), 1);
    assert.equal(await page.locator('.attachment img').getAttribute('src'), STORED.url);
    assert.equal(await page.locator('.attachment small').textContent(), 'Described');

    // An image-only message is composable, and the send button offers it with an empty box.
    const imageOnly = await page.evaluate(id => composeWithAttachments('', attachmentsFor(id)), draftId);
    assert.match(imageOnly, new RegExp(`\\[Image attached: ${STORED.path.replace(/[.]/g, '\\.')}\\]`));
    assert.match(imageOnly, /A red square on a white background\./);
    assert.equal(await page.evaluate(() => $('#send').disabled), false, 'an image-only message is sendable');

    // The description sits ahead of the user's own words, which stay last.
    const withText = await page.evaluate(id => composeWithAttachments('what is wrong here?', attachmentsFor(id)), draftId);
    assert.match(withText, /A red square on a white background\.\n\nwhat is wrong here\?$/);

    // Removing the chip empties the composer again.
    await page.locator('.attachment-remove').click();
    await page.waitForFunction(() => $('#attachments').hidden === true, null, {timeout:5000});
    assert.equal(await page.evaluate(() => $('#send').disabled), true, 'with no image and no text there is nothing to send');
    console.log('Image attachment regressions passed: upload, preview, vision description, composed prompt, removal');
  } finally {
    await browser.close();
  }
})().catch(error => {console.error(error); process.exitCode = 1;});
