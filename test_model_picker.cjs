// Mocked APIs only. Settings are staged locally and committed once.
const assert = require('node:assert/strict');
const {mkdirSync} = require('node:fs');
const {chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const {fixture} = require('./test_browser.cjs');
const base = process.env.HUB_TEST_URL || 'http://127.0.0.1:8788';
const artifacts = process.env.HUB_TEST_ARTIFACT_DIR || '/tmp/agent-hub-settings-drawer';
mkdirSync(artifacts,{recursive:true});
const models = {
 codex:[{id:'gpt-6.1-sol',label:'GPT-6.1 Sol',reasoning_efforts:['low','medium','high','xhigh','max','ultra']},{id:'gpt-6-luna',label:'GPT-6 Luna',reasoning_efforts:['low','medium','high','max']}],
 claude:[{id:'opus',label:'Opus',reasoning_efforts:['low','medium','high','xhigh','max']}],
 cmd:[{id:'deepseek/reasoner',label:'DeepSeek Reasoner',reasoning_efforts:['off','high','max']}],
 agy:['high','medium','low'].map(level=>({id:'gemini-flash-'+level,label:'Gemini Flash ('+level+')',family:'gemini-flash',reasoning_efforts:['low','medium','high'],effort_models:{low:'gemini-flash-low',medium:'gemini-flash-medium',high:'gemini-flash-high'}})),
};
(async()=>{
 const browser=await chromium.launch({headless:true});
 try {
  for(const width of [390,1280]) {
   const context=await browser.newContext({viewport:{width,height:844},hasTouch:width<768,serviceWorkers:'block',colorScheme:'dark',reducedMotion:'reduce'});
   const data=await fixture(context),task=data.threads[0];Object.assign(task,{source:'hub',model:'gpt-6.1-sol',reasoning_effort:'high',service_tier:'default'});
   let failSave=false,restarts=0;
   await context.route('**/api/models',r=>r.fulfill({json:models}));
   await context.route('**/api/conversations/*/settings',async r=>{
    const body=r.request().postDataJSON();data.calls.push({path:new URL(r.request().url()).pathname,body});
    if(failSave){failSave=false;return r.fulfill({status:400,json:{error:'Settings not saved. Try again.'}});}
    if(task.terminal_live&&task.activity_status==='working')task.pending_settings={model:body.model,reasoning_effort:body.reasoningEffort,service_tier:body.serviceTier,restart:true};
    else {if(task.terminal_live)restarts++;Object.assign(task,{model:body.model,reasoning_effort:body.reasoningEffort,service_tier:body.serviceTier,pending_settings:null});}
    await r.fulfill({json:task});
   });
   const page=await context.newPage(),errors=[];page.on('pageerror',e=>errors.push(e.message));
   await page.goto(base+'/#task=thread-0');await page.locator('#messages [data-message="120"]').waitFor();
   assert(!(await page.locator('#composer-agent').textContent()).includes('Last reported'));
   const prompt='Keep my message while I change settings';await page.locator('#message-input').fill(prompt);
   await page.locator('#composer-agent').click();await page.locator('#model-picker[open]').waitFor();
   assert.equal(await page.locator('#model-picker-fields').evaluate(e=>e.disabled),false);
   assert((await page.locator('#model-picker-levels').textContent()).includes('LowMediumHighExtra highMaxUltra'));
   const before=data.calls.length;
   await page.locator('[data-picker-model="gpt-6-luna"]').click();
   const slider=page.locator('#model-picker-effort'),box=await slider.boundingBox();
   await page.mouse.move(box.x+box.width*.75,box.y+box.height/2);await page.mouse.down();await page.mouse.move(box.x+box.width*.25,box.y+box.height/2,{steps:8});await page.mouse.up();
   assert.equal(await page.locator('#model-picker-effort-value').textContent(),'Low');
   await page.locator('[data-picker-effort="high"]').click();await page.getByLabel('Fast',{exact:true}).check();
   assert.equal(data.calls.length,before);assert.equal(await page.locator('#message-input').inputValue(),prompt);
   await page.locator('#model-picker-cancel').click();assert.equal(task.model,'gpt-6.1-sol');assert.equal(data.calls.length,before);
   await page.locator('#composer-agent').click();await page.locator('[data-picker-model="gpt-6-luna"]').click();
   await slider.focus();await slider.press('End');await page.getByLabel('Standard',{exact:true}).check();
   await page.locator('#model-picker-confirm').click();await page.locator('#model-picker').waitFor({state:'hidden'});
   const committed=data.calls.filter(c=>c.path.endsWith('/settings'));assert.equal(committed.length,1);assert.equal(committed[0].body.model,'gpt-6-luna');assert.equal(committed[0].body.reasoningEffort,'max');
   assert.equal(await page.locator('#message-input').inputValue(),prompt);
   Object.assign(task,{terminal_live:true,source:'terminal',activity_status:'working'});await page.reload();await page.locator('#messages [data-message="120"]').waitFor();
   await page.locator('#composer-agent').click();assert.equal(await slider.isDisabled(),false);assert((await page.locator('#model-picker-status').textContent()).includes('Current turn continues'));
   await page.locator('[data-picker-model="gpt-6.1-sol"]').click();await page.locator('[data-picker-effort="ultra"]').click();await page.getByLabel('Fast',{exact:true}).check();
   await page.locator('#model-picker-confirm').click();await page.locator('#model-picker').waitFor({state:'hidden'});
   assert.equal(restarts,0);assert.equal(task.model,'gpt-6-luna');assert.equal(task.pending_settings.model,'gpt-6.1-sol');assert.equal(task.pending_settings.reasoning_effort,'ultra');
   assert((await page.locator('#composer-agent').textContent()).includes('Next turn'));assert(!data.calls.some(c=>c.path.endsWith('/pause')));
   task.activity_status='idle';await page.reload();await page.locator('#messages [data-message="120"]').waitFor();await page.locator('#composer-agent').click();
   await page.locator('[data-picker-effort="high"]').click();await page.locator('#model-picker-confirm').click();await page.locator('#model-picker').waitFor({state:'hidden'});assert.equal(restarts,1);
   await page.locator('#composer-agent').click();const sheet=await page.locator('#model-picker').boundingBox();assert(sheet.height<530&&sheet.y+sheet.height<=844&&sheet.width<=width);
   await page.screenshot({path:`${artifacts}/drawer-${width}-dark.png`});await page.emulateMedia({colorScheme:'light'});await page.screenshot({path:`${artifacts}/drawer-${width}-light.png`});await page.emulateMedia({colorScheme:'dark'});
   if(width<768){
    await page.evaluate(()=>{document.documentElement.style.setProperty('--app-height','420px');document.documentElement.style.setProperty('--app-top','0px');});
    const visible=await page.locator('#model-picker').boundingBox();assert(visible.y>=0&&visible.y+visible.height<=421);
    await page.evaluate(()=>document.documentElement.style.setProperty('--app-height',innerHeight+'px'));
   }
   await page.setViewportSize({width,height:500});const short=await page.locator('#model-picker').boundingBox();assert(short.y>=0&&short.y+short.height<=500);await page.setViewportSize({width,height:844});
   await page.locator('[data-picker-effort="medium"]').click();failSave=true;await page.locator('#model-picker-confirm').click();await page.locator('#model-picker-error').waitFor({state:'visible'});assert.equal(task.reasoning_effort,'high');assert.equal(await page.locator('#model-picker-effort-value').textContent(),'Medium');
   await page.keyboard.press('Escape');assert.equal(await page.locator('#model-picker[open]').count(),0);
   for(const agent of ['claude','cmd','agy']) {
    Object.assign(task,{agent,terminal_live:false,source:'hub',model:models[agent][0].id,reasoning_effort:null,service_tier:null,pending_settings:null});
    await page.reload();await page.locator('#messages [data-message="120"]').waitFor();await page.locator('#composer-agent').click();await page.locator('#model-picker-levels button').first().waitFor();
    const names=await page.locator('#model-picker-levels').textContent();
    if(agent==='claude'){assert(names.includes('Extra high'));await page.locator('[data-picker-effort="xhigh"]').click();}
    if(agent==='cmd'){assert(names.includes('OffHighMax'));assert(!names.includes('Low'));await page.locator('[data-picker-effort="off"]').click();}
    if(agent==='agy'){assert.equal(names,'LowMediumHigh');assert.equal(await page.locator('#model-picker-models button').count(),1);await page.locator('[data-picker-effort="low"]').click();}
    await page.locator('#model-picker-confirm').click();await page.locator('#model-picker').waitFor({state:'hidden'});
    const saved=data.calls.filter(c=>c.path.endsWith('/settings')).at(-1).body;
    assert.equal(agent==='agy'?saved.model:saved.reasoningEffort,agent==='agy'?'gemini-flash-low':agent==='cmd'?'off':'xhigh');
   }
   assert.deepEqual(errors,[]);await context.close();console.log(`${width}px: compact drawer, physical slider drag, named agent levels, Confirm/Cancel, draft preservation, busy next-turn save, idle restart and failure recovery passed`);
  }
 } finally {await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1});
