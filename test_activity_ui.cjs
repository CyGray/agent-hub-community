const assert = require('node:assert/strict');
const fs = require('node:fs');
const {chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const {markup,promptMarkup} = require('./activity-ui.js');

const pendingQuestion = {
  id:'prompt-live',live:true,
  prompt:{id:'call-live',kind:'question',hosted:true,reason:'',questions:[{
    question:'Which store should the worker use? <img src=x onerror="window.injected=true">',
    header:'Which store?',multiSelect:false,
    options:[{label:'Postgres (Recommended)',description:'Existing managed database.'},{label:'SQLite'}],
  }]},
};
const answeredQuestion = {
  id:9,role:'prompt',text:'Question · Which store? · SQLite',
  prompt:{id:'call-answered',kind:'question',phase:'result',header:'Which store?',multiSelect:false,
    questions:[{question:'Which store should the worker use?',header:'Which store?',multiSelect:false,
      options:[{label:'Postgres (Recommended)'},{label:'SQLite'}]}],
    answers:[{question:'Which store should the worker use?',answer:'SQLite'}],answer:'SQLite'},
};

const read = (id,path) => ({id,role:'activity',text:'ignored',activity:{classification:'Read',tool:'view_file',full_tool:'view_file',input:{path}},raw:{path}});
assert(!markup({...read(1,'<img src=x onerror=alert(1)>'),id:'" onclick="alert(1)'}).includes('<img'));
assert(markup({id:2,role:'activity',activity:{classification:'Tool',tool:'custom_tool',full_tool:'custom_tool',input:{foo:'bar'}}}).includes('custom_tool'));

(async () => {
  const browser = await chromium.launch({headless:true});
  try {
    for (const width of [390,1280]) {
      const page = await browser.newPage({viewport:{width,height:844}});
      await page.setContent('<style>:root{--muted:#666;--ink:#222;--red:#b11;--hover:#eee;--input:#ddd}summary{display:flex;align-items:center}summary::before{content:"›"}.sr-only{position:absolute;clip:rect(0,0,0,0)}</style><main id="messages"></main>');
      await page.addStyleTag({content:fs.readFileSync('activity-ui.css','utf8')});
      await page.addScriptTag({content:fs.readFileSync('activity-ui.js','utf8')});
      const add = async messages => page.evaluate(messages => {
        const root = document.querySelector('#messages');
        root.insertAdjacentHTML('beforeend',messages.map(HubActivity.markup).join(''));
        HubActivity.groupAdjacent(root);
      },messages);

      // Tool calls between messages collapse by default to one line showing the latest tool call
      await add([read(1,'a.py'),read(2,'b.py')]);
      assert.equal(await page.locator('#messages > details').count(),1);
      assert.equal(await page.locator('#messages > details').first().getAttribute('open'),null);
      const groupSummary = page.locator('#messages > details > summary').first();
      assert.equal(await groupSummary.locator('.activity-icon').count(),2); // 1 in collapsed view, 1 in expanded view
      assert.equal(await groupSummary.locator('.activity-group-collapsed .activity-classification').innerText(),'Read');
      assert.equal(await groupSummary.locator('.activity-group-collapsed .activity-tool').innerText(),'view_file');
      assert.equal(await groupSummary.locator('.activity-count').innerText(),'2');

      // Clicking it expands showing all the history of the tool calls
      await groupSummary.click();
      assert.equal(await page.locator('#messages > details').first().getAttribute('open'),'');
      assert.equal(await groupSummary.locator('.activity-group-expanded .activity-classification').innerText(),'Tool calls');
      assert.equal(await page.locator('#messages .activity-history > details').count(),2);
      if (width === 390) await page.screenshot({path:'/tmp/agent-hub-activity-expanded-390.png',fullPage:true});

      // Clicking an individual tool call in history shows full tool and input
      const firstHistorySummary = page.locator('#messages .activity-history > details > summary').first();
      await firstHistorySummary.click();
      assert.equal(await page.locator('#messages .activity-history > details').first().getAttribute('open'),'');
      if (width === 390) await page.screenshot({path:'/tmp/agent-hub-activity-item-open-390.png',fullPage:true});
      const preText = await page.locator('#messages .activity-history > details pre').first().innerText();
      assert(preText.includes('Tool: view_file'));
      assert(preText.includes('Input:'));
      assert(preText.includes('a.py'));
      assert(!preText.includes('output:'));

      // Clicking group summary re-collapses it back to one line
      await groupSummary.click();
      assert.equal(await page.locator('#messages > details').first().getAttribute('open'),null);

      // Adding another call keeps it to one line and updates latest tool call
      await add([read(3,'c.py')]);
      assert.equal(await page.locator('#messages > details').count(),1);
      assert.equal(await groupSummary.locator('.activity-count').innerText(),'3');

      // Calls separated by a message create separate groups / rows
      await page.evaluate(() => document.querySelector('#messages').insertAdjacentHTML('beforeend','<article>Assistant response</article>'));
      await add([read(4,'d.py')]);
      assert.equal(await page.locator('#messages > details').count(),2);

      // Call and matching result pairing updates status without creating nested groups
      const command = {id:5,role:'activity',activity:{classification:'Command',tool:'npm',full_tool:'shell_command',input:{command:'npm run typecheck'},phase:'call',call_id:'private-uuid'},raw:'command'};
      const result = {id:6,role:'activity',activity:{...command.activity,phase:'result',failed:true,outcome:'exit 1'},raw:'<img src=x onerror="window.injected=true">'};
      await add([command]);
      await add([result]);
      assert.equal(await page.locator('#messages > .activity-failed').count(),1);
      assert((await page.locator('#messages > .activity-failed > summary').innerText()).includes('failed'));
      assert(!(await page.locator('#messages').innerText()).includes('private-uuid'));
      assert.equal(await page.locator('#messages img').count(),0);
      assert.equal(await page.evaluate(() => Boolean(window.injected)),false);
      assert(await page.locator('#messages > details > summary').first().evaluate(el => el.getBoundingClientRect().height >= 44));
      assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));

      // Test prompts
      const live = promptMarkup(pendingQuestion);
      assert(!live.includes('<img'));
      assert(live.includes('data-prompt-choice="1"'));
      const card = promptMarkup(answeredQuestion);
      assert(card.includes('prompt-picked'));
      assert(!card.includes('data-prompt-choice'));
      assert(card.includes('Answered · SQLite'));
      const assumedCard = promptMarkup({...answeredQuestion,prompt:{...answeredQuestion.prompt,assumed:true}});
      assert(assumedCard.includes('Answered automatically · SQLite'));
      await page.evaluate(messages => {
        document.querySelector('#messages').insertAdjacentHTML('beforeend',messages.map(HubActivity.promptMarkup).join(''));
      },[pendingQuestion,answeredQuestion]);
      assert.equal(await page.locator('#messages .prompt').count(),2);
      assert.equal(await page.locator('.prompt-live button.prompt-choice').count(),2);
      assert.equal(await page.locator('.prompt-live .prompt-question').textContent(),
        'Which store should the worker use? <img src=x onerror="window.injected=true">');
      assert.equal(await page.locator('.prompt-picked .prompt-choice-label').textContent(),'SQLite');
      assert.equal(await page.locator('#messages img').count(),0);
      assert.equal(await page.evaluate(() => Boolean(window.injected)),false);
      assert(await page.locator('.prompt-live button.prompt-choice').first().evaluate(el => el.getBoundingClientRect().height >= 44));
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth),true);
      await page.screenshot({path:`/tmp/agent-hub-activity-${width}.png`,fullPage:true});
      await page.close();
    }
    console.log('Activity browser checks passed at 390px and 1280px');
  } finally {await browser.close();}
})().catch(error => {console.error(error);process.exitCode=1;});
