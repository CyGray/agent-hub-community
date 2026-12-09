// Voice input regressions: long recordings are split into small requests, the server owns the
// only retry loop (one attempt per segment from the browser), and the recorded audio survives a
// failed transcription.
// Requires a running hub, like test_browser.cjs: HUB_TEST_URL (default 127.0.0.1:8787).
const assert = require('node:assert/strict');
const {chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const base = process.env.HUB_TEST_URL || 'http://127.0.0.1:8787';

(async () => {
  const browser = await chromium.launch({headless:true});
  try {
    const context = await browser.newContext();
    const requests = [];
    let failNext = 0;
    await context.route('**/api/transcribe/config', route => route.fulfill({
      status:200, contentType:'application/json',
      body:JSON.stringify({ok:true, configured:true, model:'whisper-large-v3-turbo'}),
    }));
    await context.route('**/api/transcribe', route => {
      const body = route.request().postDataJSON();
      requests.push(body);
      if (failNext > 0) {
        failNext--;
        return route.fulfill({status:503, contentType:'application/json',
          body:JSON.stringify({error:'Groq is temporarily unavailable (HTTP 500) after 6 attempts', transient:true})});
      }
      return route.fulfill({status:200, contentType:'application/json', body:JSON.stringify({text:`segment-${requests.length}`})});
    });
    // A real MediaRecorder is replaced by one that finalizes a complete blob per segment.
    await context.addInitScript(() => {
      class FakeRecorder {
        static isTypeSupported() {return true;}
        constructor(stream, options = {}) {this.stream = stream; this.mimeType = options.mimeType || 'audio/webm'; this.state = 'inactive';}
        start() {this.state = 'recording';}
        stop() {
          if (this.state === 'inactive') throw new Error('InvalidStateError');
          this.state = 'inactive';
          this.ondataavailable?.({data:new Blob([new Uint8Array(2048)], {type:this.mimeType})});
          setTimeout(() => this.onstop?.(), 0);
        }
      }
      window.MediaRecorder = FakeRecorder;
      Object.defineProperty(navigator, 'mediaDevices', {
        value:{getUserMedia:async () => ({getTracks:() => [{stop(){}}]})}, configurable:true,
      });
    });

    const page = await context.newPage();
    await page.goto(base + '/', {waitUntil:'domcontentloaded'});
    await page.waitForSelector('#mic', {state:'attached', timeout:15000});
    const transcript = () => page.inputValue('#message-input');

    // Long recording: each rotated segment is transcribed on its own, in order.
    await page.evaluate(() => startVoiceRecording());
    await page.waitForFunction(() => voiceState.recording === true, null, {timeout:5000});
    await page.evaluate(() => rotateVoiceSegment());
    await page.waitForFunction(() => voiceState.segments.length === 1, null, {timeout:5000});
    await page.evaluate(() => rotateVoiceSegment());
    await page.waitForFunction(() => voiceState.segments.length === 2, null, {timeout:5000});
    await page.evaluate(() => stopVoiceRecording());
    await page.waitForFunction(() => voiceState.transcribing === false && $('#message-input').value.length > 0, null, {timeout:10000});

    assert.equal(requests.length, 3, 'each segment is a separate request');
    assert.equal(await transcript(), 'segment-1 segment-2 segment-3');
    for (const body of requests) {
      assert.equal(body.model, 'whisper-large-v3-turbo');
      assert.match(body.audio, /^data:audio\/webm/);
      assert.ok(body.audio.length < 40000, 'each request stays small');
    }

    // A failed segment is sent once: the server retries upstream, and a second loop here used to
    // turn one failure into 16 requests and exhaust Groq's per-minute budget.
    await page.evaluate(() => {$('#message-input').value = '';});
    requests.length = 0;
    failNext = 1;
    await page.evaluate(() => startVoiceRecording());
    await page.waitForFunction(() => voiceState.recording === true, null, {timeout:5000});
    await page.evaluate(() => stopVoiceRecording());
    await page.waitForFunction(() => voiceState.transcribing === false && $('#retry-banner').hidden === false, null, {timeout:15000});

    assert.equal(requests.length, 1, 'a failing segment is sent exactly once');
    const retryText = await page.textContent('#retry-text');
    assert.match(retryText, /Groq was temporarily unavailable/);
    assert.match(retryText, /kept — retry or download/);
    assert.equal(await page.evaluate(() => state.retry.download.segments.length), 1, 'failed audio is preserved');
    assert.equal(await page.evaluate(() => $('#retry-download').hidden), false);
    assert.equal(await page.evaluate(() => $('#retry-action').hidden), false);

    // The preserved audio can still be saved.
    const download = page.waitForEvent('download', {timeout:5000});
    await page.evaluate(() => $('#retry-download').click());
    assert.match((await download).suggestedFilename(), /^agent-hub-voice-.*\.webm$/);

    // Retrying the preserved audio from the banner completes the transcription.
    failNext = 0;
    requests.length = 0;
    await page.evaluate(() => $('#retry-action').click());
    await page.waitForFunction(() => voiceState.transcribing === false && voiceState.recover === null
      && $('#retry-banner').hidden === true && $('#message-input').value.length > 0, null, {timeout:10000});

    assert.equal(requests.length, 1, 'retry only re-sends the preserved segment');
    assert.equal(await transcript(), 'segment-1');
    console.log('Voice input regressions passed: segmentation, one attempt per segment, preserved audio, download, banner retry');
  } finally {
    await browser.close();
  }
})().catch(error => {console.error(error); process.exitCode = 1;});
