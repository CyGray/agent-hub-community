// Browser checks use mocked APIs: no real conversations are changed or agents launched.
const assert = require('node:assert/strict');
const {chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const base = process.env.HUB_TEST_URL || 'http://127.0.0.1:8788';
const PNG = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==';

async function fixture(context) {
  const projects = ['Website','Research','Operations','Personal'].map((name,i) => ({
    id:`p${i}`,name,path:'/workspace',
    default_branch:i === 1 ? 'master' : 'main',
    branch_preference:{mode:'worktree',custom_branch:null},
  }));
  projects.push({id:'external',name:'External',path:null,external:true});
  const projectBranches = {
    p0:{project_id:'p0',is_git:true,default_branch:'main',current_branch:'main',branches:[
      {name:'dev',local:true,remote:true,is_default:false,is_current:false,checked_out_at:null,generated:false},
      {name:'feat/mobile',local:true,remote:false,is_default:false,is_current:false,checked_out_at:null,generated:false},
      {name:'main',local:true,remote:true,is_default:true,is_current:true,checked_out_at:'/workspace',generated:false},
      {name:'agent/codex/task-old',local:true,remote:false,is_default:false,is_current:false,checked_out_at:null,generated:true},
    ]},
    p1:{project_id:'p1',is_git:true,default_branch:'master',current_branch:'master',branches:[
      {name:'master',local:true,remote:true,is_default:true,is_current:true,checked_out_at:'/workspace',generated:false},
    ]},
    p2:{project_id:'p2',is_git:true,default_branch:'main',current_branch:'main',branches:[
      {name:'main',local:true,remote:true,is_default:true,is_current:true,checked_out_at:'/workspace',generated:false},
    ]},
    p3:{project_id:'p3',is_git:true,default_branch:'main',current_branch:'main',branches:[
      {name:'main',local:true,remote:true,is_default:true,is_current:true,checked_out_at:'/workspace',generated:false},
    ]},
  };
  const threads = Array.from({length:15},(_,i) => ({
    id:`thread-${i}`,title:`Native thread ${i}`,project_id:`p${i < 12 ? 0 : i-11}`,
    project_name:projects[i < 12 ? 0 : i-11].name,agent:['codex','agy','cmd','claude'][i%4],
    status:i === 1 ? 'running' : 'finished',activity_status:i === 1 ? 'working' : i === 12 ? 'pending' : i === 13 ? 'blocked' : 'idle',
    updated_at:new Date(Date.UTC(2026,8,8,12,0,60-i)).toISOString(),archived_at:null,can_send:i !== 1,
    read_only:true,model:'test-model',native_session_id:`native-${i}`,source:i === 0 ? 'terminal' : 'hub',tmux_session:i === 0 ? 'session-0' : null,terminal_live:false,queued_count:0,queued_messages:[],
  }));
  threads.push(
    {...threads[0],id:'thread-15',title:'Native thread 15',project_id:'p0',project_name:projects[0].name,status:'failed',activity_status:'blocked',updated_at:'2026-09-08T12:05:00Z',native_session_id:'native-15'},
    {...threads[0],id:'thread-16',title:'Native thread 16',project_id:'p0',project_name:projects[0].name,status:'stopped',activity_status:'idle',updated_at:'2026-09-08T12:04:00Z',native_session_id:'native-16'},
  );
  // An active spawned subagent: nested under its parent, visible in the tree and panel.
  Object.assign(threads[2],{parent_task_id:'thread-0',spawn_role:'subagent',spawn_kind:'task',spawn_depth:1,spawned_by:'thread-0',status:'running',activity_status:'working'});
  // A finished subagent wearing every attention state: hidden from the tree and panel,
  // and never counted by Needs you or the project dots.
  threads.push({...threads[4],id:'thread-17',title:'Finished subagent',project_id:'p0',project_name:projects[0].name,status:'finished',activity_status:'idle',updated_at:'2026-09-08T12:04:00Z',native_session_id:'native-17',parent_task_id:'thread-0',spawn_role:'subagent',spawn_kind:'task',spawn_depth:1,spawned_by:'thread-0',review_required:true,attention_reason:{type:'error',text:'child failed on purpose'}});
  // Native Antigravity & Claude subagents and swarm board on thread-5 (agy) and thread-7 (claude)
  threads[5].swarm = {title:'Antigravity Swarm Alpha',board_count:2,members_count:2,updated_at:'2026-09-08T12:03:00Z'};
  threads[5].subagents = [
    {id:'agy-sub-1',parent_task_id:'thread-5',source:'native',agent:'agy',kind:'swarm',type_name:'worker',role:'Swarm Worker (frontend)',roster_name:'frontend',title:'Swarm Worker (frontend)',model:'gemini-4-hydrogen-high',status:'running',activity_status:'working',tool_count:4,message_count:3,summary:'Updating right sidebar and thread viewer'},
    {id:'agy-sub-2',parent_task_id:'thread-5',source:'native',agent:'agy',kind:'subagent',type_name:'research',role:'Codebase Auditor',title:'Codebase Auditor',model:'gemini-3.8-flash-high',status:'finished',activity_status:'done',tool_count:2,message_count:2,summary:'Audit completed with 0 regressions'},
  ];
  threads[7].subagents = [
    {id:'claude-sub-1',parent_task_id:'thread-7',source:'native',agent:'claude',kind:'subagent',type_name:'Explore',role:'Explore',title:'Explore subagent transcripts',model:'claude-sonnet-5-5',effort:'xhigh',status:'finished',activity_status:'done',tool_count:3,message_count:2,summary:'Found 94 Claude subagent meta files'},
  ];
  const subagentThreads = {
    'thread-5:__swarm_board__': {
      task_id:'thread-5',
      subagent:{id:'__swarm_board__',parent_task_id:'thread-5',source:'native',agent:'agy',kind:'swarm-board',type_name:'board',title:'Antigravity Swarm Alpha',status:'finished',activity_status:'idle',message_count:2},
      messages:[
        {id:1,role:'user',text:'**@coordinator** · #1 · `brief`\n\n@frontend Build the subagent sidebar and thread viewer.',created_at:'2026-09-08T12:01:00Z'},
        {id:2,role:'assistant',text:'**@frontend** · #2 · `post`\n\n@coordinator [done] Subagent thread viewer is live.',created_at:'2026-09-08T12:02:00Z'},
      ],
    },
    'thread-5:agy-sub-1': {
      task_id:'thread-5',
      subagent:threads[5].subagents[0],
      messages:[
        {id:1,role:'user',text:'You own the frontend subagent viewer.',created_at:'2026-09-08T12:01:00Z'},
        {id:2,role:'activity',text:'Read · app.js',activity:{classification:'Read',tool:'app.js',full_tool:'read_file',call_id:'1-read',phase:'call',input:{Path:'/workspace/app.js'}},created_at:'2026-09-08T12:01:10Z'},
        {id:3,role:'assistant',text:'**Posted to swarm board**\n\nImplemented `#subagent-viewer` for Antigravity and Claude.',created_at:'2026-09-08T12:02:00Z'},
      ],
    },
    'thread-5:agy-sub-2': {
      task_id:'thread-5',
      subagent:threads[5].subagents[1],
      messages:[
        {id:1,role:'user',text:'Verify no regressions in existing tests.',created_at:'2026-09-08T12:01:00Z'},
        {id:2,role:'assistant',text:'All unit and browser suites pass.',created_at:'2026-09-08T12:01:40Z'},
      ],
    },
    'thread-7:claude-sub-1': {
      task_id:'thread-7',
      subagent:threads[7].subagents[0],
      messages:[
        {id:1,role:'user',text:'Inspect `.claude/projects` for subagent JSONL transcripts.',created_at:'2026-09-08T12:01:00Z'},
        {id:2,role:'assistant',text:'Claude stores each subagent in `subagents/agent-<id>.jsonl` and `.meta.json`.',created_at:'2026-09-08T12:01:30Z'},
      ],
    },
  };
  // A thread reads as done only when the agent declared it through hub_mark_done; a
  // finished task the agent never declared stays idle.
  for (const t of threads) if (t.status === 'finished' && t.activity_status === 'idle') t.agent_done_at = t.updated_at;
  threads[0].checkpoint_text = 'Project: Website\nStatus: finished\nCompleted: UI work\nNext: verify the release.';
  threads[0].checkpoint_at = '2026-09-08T12:00:00Z';
  threads[0].checkpoint_source = 'final_answer';
  threads[0].review_required = true;
  threads[0].completion_stamp = 'completion-thread-0';
  threads[0].reviewed_completion_stamp = null;
  const history = Array.from({length:120},(_,i) => ({id:i+1,role:i%2 ? 'assistant' : 'user',text:`Message ${i+1}`,created_at:'2026-09-08T12:00:00Z'}));
  history[119].text = '## A response\n\n**Strong** and `inline`.\n\n| Name | State |\n| --- | --- |\n| Chat | Ready |\n\n```js\nconsole.log("ready");\n```\n\n<img src=x onerror="window.injected=true">\n[jump](javascript:alert(1))';
  const question = {question:'Which store should the worker use?',header:'Which store?',multiSelect:false,options:[
    {label:'Postgres (Recommended)',description:'Existing managed database.'},{label:'SQLite',description:'No new service.'}]};
  threads[12].pending_prompt = {id:'call-live',kind:'question',hosted:true,terminal:true,reason:'',questions:[question]};
  threads[13].pending_prompt = {id:'approval-1',kind:'permission',hosted:false,terminal:true,reason:'Answer this confirmation in the terminal.',summary:'Waiting for your approval',detail:'Codex is holding a confirmation prompt in the terminal.',questions:[]};
  history[117] = {id:118,role:'prompt',text:'Question · Which store? · SQLite',created_at:'2026-09-08T12:00:00Z',prompt:{
    id:'call-answered',kind:'question',phase:'result',header:'Which store?',multiSelect:false,questions:[question],
    answers:[{question:question.question,answer:'SQLite'}],answer:'SQLite'}};
  const calls = [], gets = [], searches = [], uploads = [], visions = [], branchPrefCalls = [];
  let loseTakeover = false, liveQuestion = false, failNextCreate = false;
  await context.route('**/api/**',async route => {
    const request = route.request(), url = new URL(request.url()), parts = url.pathname.split('/').filter(Boolean);
    const json = value => route.fulfill({status:200,contentType:'application/json',body:JSON.stringify(value)});
    if (request.method() === 'POST') {
      if (url.pathname === '/api/uploads') {
        uploads.push(request.postDataJSON());
        return route.fulfill({status:201,contentType:'application/json',body:JSON.stringify({name:'fixture-shot.png',path:'assets/upload/fixture-shot.png',url:'/api/uploads/p0/fixture-shot.png',mime:'image/png',bytes:68})});
      }
      if (url.pathname === '/api/vision') {
        visions.push(request.postDataJSON());
        return json({text:'A red square on a white background.',model:'fixture-vision',described:true,error:''});
      }
      const body = request.postDataJSON(); calls.push({path:url.pathname,body});
      if (url.pathname === '/api/management/ensure') return json({running:true,started:true,url:'http://127.0.0.1:18420/'});
      if (parts[0] === 'api' && parts[1] === 'projects' && parts.length === 4 && parts[3] === 'branch-preference') {
        const project = projects.find(p => p.id === parts[2]);
        if (!project) return route.fulfill({status:404,body:'{}'});
        branchPrefCalls.push({projectId:project.id,body});
        const nextCustom = Object.prototype.hasOwnProperty.call(body, 'customBranch') ? (body.customBranch || null) : project.branch_preference.custom_branch;
        let nextMode = body.mode || (nextCustom ? 'custom' : 'worktree');
        if (nextMode === 'custom' && !nextCustom) nextMode = 'worktree';
        project.branch_preference = {mode:nextMode,custom_branch:nextCustom};
        return json({project_id:project.id,mode:nextMode,custom_branch:nextCustom,updated_at:'2026-09-08T12:00:00Z'});
      }
      if (parts.length === 2) {
        if (failNextCreate) {failNextCreate = false; return route.abort('failed');}
        const existing = threads.find(item => item.id === 'created-thread');
        const t = {...threads[0],id:'created-thread',title:body.prompt,project_id:body.projectId,agent:body.agent,model:body.model,reasoning_effort:body.reasoningEffort,service_tier:body.serviceTier,read_only:body.readOnly,permission_mode:body.permissionMode,branch:body.branch || (body.branchMode === 'worktree' ? 'agent/codex/task-created' : null),status:'running',can_send:false};
        if (existing) Object.assign(existing, t); else threads.push(t);
        return json(t);
      }
      const t = threads.find(t => t.id === parts[2]);
      if (parts[3] === 'review' && t) {t.review_required = false; t.reviewed_completion_stamp = body.completionStamp; return json(t);}
      if (parts[3] === 'terminal' && parts[4] === 'resume') {t.terminal_live = true; t.source = 'terminal'; t.can_send = true; return json(t);}
      if (parts[3] === 'rename') t.title = body.title;
      if (parts[3] === 'archive') t.archived_at = '2026-09-08T12:00:00Z';
      if (parts[3] === 'restore') t.archived_at = null;
      if (parts[3] === 'follow-up') {
        t.status = 'running'; t.can_send = false;
        if (t.id === 'thread-1') {t.queued_count = 1; t.queued_messages = [{id:'queue-1',request_id:body.requestId,role:'user',text:body.prompt,queue_status:'queued',created_at:'2026-09-08T12:01:00Z',queued:true}];}
      }
      if (parts[3] === 'move') {const project = projects.find(project => project.id === body.projectId); t.project_id = body.projectId; t.project_name = project?.name || body.projectId;}
      // Stopping a turn releases its queue: the queued row is dispatched, so it stops
      // being reported as queued before the real message appears in the thread.
      if (parts[3] === 'stop') {t.status = 'stopped'; t.can_send = true; t.queued_messages = []; t.queued_count = 0;}
      if (parts[3] === 'answer') t.pending_prompt = null;
      if (parts[3] === 'model') t.model = body.model;
      if (parts[3] === 'takeover') {t.terminal_live = false; t.status = 'finished'; t.can_send = true; if (loseTakeover) {loseTakeover = false; return route.abort('failed');}}
      return json(t);
    }
    if (url.pathname.startsWith('/api/uploads/')) return route.fulfill({status:200,contentType:'image/png',body:Buffer.from(PNG,'base64')});
    if (url.pathname === '/api/models') return json({
      codex:[{id:'gpt-5.6-luna',label:'GPT-5.6-Luna'}],
      agy:[{id:'gemini-3.8-flash-high',label:'Gemini 3.8 Flash (High)'}],
      cmd:[{id:'claude-sonnet-4-6',label:'Claude Sonnet 4.6'}],
    });
    if (url.pathname === '/api/conversations/search') {
      searches.push(url.searchParams.toString());
      return json({results:[{task_id:'thread-0',title:'Native thread 0',project_id:'p0',project_name:'Website',source:'message',message_id:119,created_at:'2026-09-08T12:00:00Z',role:'assistant',snippet:'Found this in message 119: cache invalidation.'}]});
    }
    if (parts[0] === 'api' && parts[1] === 'projects' && parts.length === 4 && parts[3] === 'branches') {
      const project = projects.find(p => p.id === parts[2]);
      const info = projectBranches[parts[2]];
      if (!project || !info) return route.fulfill({status:404,body:'{}'});
      return json({...info,preference:project.branch_preference});
    }
    if (parts.length === 2) return json({projects,conversations:threads});
    const t = threads.find(t => t.id === parts[2]);
    if (parts.length === 3) return json(t);
    if (parts[3] === 'subagents') {
      if (parts.length === 4) return json({task_id:t?.id,agent:t?.agent,swarm:t?.swarm || null,subagents:t?.subagents || []});
      const subKey = `${parts[2]}:${decodeURIComponent(parts[4])}`;
      if (subagentThreads[subKey]) return json(subagentThreads[subKey]);
      return route.fulfill({status:404,contentType:'application/json',body:JSON.stringify({error:'Unknown subagent'})});
    }
    if (parts[3] === 'git' && parts[4] === 'diff') {
      gets.push({path:url.pathname,query:url.search});
      const staged = url.searchParams.get('staged') === '1';
      if (!staged) await new Promise(resolve => setTimeout(resolve,40));
      return json({path:url.searchParams.get('path'),staged,diff:staged ? 'STAGED DIFF' : 'WORKTREE DIFF',truncated:false});
    }
    if (parts[3] === 'git') {
      gets.push({path:url.pathname,query:url.search});
      return json({branch:'feature/mobile',head:'abcdef1234567890',files:[
        {path:'src/app.js',status:'M',staged:true,unstaged:true,additions:2,deletions:1,binary:false},
        {path:'README.md',status:'M',staged:true,unstaged:false,additions:1,deletions:0,binary:false},
        {path:'legacy\udc80.txt',status:'??',staged:false,unstaged:true,additions:1,deletions:0,binary:false},
      ],commits:[{sha:'abcdef1234567890',short_sha:'abcdef1',subject:'Mobile workbench'}],truncated:false});
    }
    if (parts[3] === 'messages') {
      const before = Number(url.searchParams.get('before'));
      const messages = before ? history.filter(m => m.id < before) : history.slice(-100);
      return json({messages,has_more:!before,before:before ? null : 21,cursor:messages.at(-1)?.id || 0});
    }
    if (parts[3] === 'events') {
      if (liveQuestion) await new Promise(resolve => setTimeout(resolve, 250));
      const conversation = liveQuestion ? {...t,pending_prompt:{id:'call-sse',kind:'question',hosted:true,terminal:true,reason:'',questions:[question]}} : t;
      return route.fulfill({status:200,contentType:'text/event-stream',body:`id: 120\nevent: update\ndata: ${JSON.stringify({conversation,messages:[],cursor:120})}\n\n`});
    }
    return route.fulfill({status:404,body:'{}'});
  });
  // The Management Hub is a separate origin; stub it so the redirect lands somewhere safe.
  await context.route('http://127.0.0.1:18420/**',route => route.fulfill({status:200,contentType:'text/html',body:'<title>Management Hub</title>stub'}));
  return {threads,calls,gets,searches,uploads,visions,branchPrefCalls,loseTakeover:() => loseTakeover=true,liveQuestion:() => liveQuestion=true,failNextCreate:() => failNextCreate=true};
}

module.exports = {fixture};
if (require.main === module) (async () => {
  const browser = await chromium.launch({headless:true});
  try {
    for (const width of [390,1280]) {
      const context = await browser.newContext({viewport:{width,height:844},isMobile:width < 768,hasTouch:width < 768,serviceWorkers:'block',colorScheme:'dark',permissions:['clipboard-read','clipboard-write']});
      const data = await fixture(context), page = await context.newPage(), errors = [];
      await page.addInitScript(() => {
        window.__wsMessages = []; window.__sockets = [];
        class MockWebSocket {
          static CONNECTING = 0; static OPEN = 1; static CLOSED = 3;
          constructor(url) {this.url = url; this.readyState = MockWebSocket.CONNECTING; window.__sockets.push(this); setTimeout(() => {this.readyState = MockWebSocket.OPEN; this.onopen?.();}, 0);}
          send(value) {window.__wsMessages.push({url:this.url,value});}
          close() {this.readyState = MockWebSocket.CLOSED; this.onclose?.();}
          emit(data) {this.onmessage?.({data});}
        }
        window.WebSocket = MockWebSocket;
      });
      page.on('pageerror',e => errors.push(e.message));
      await page.goto(base); await page.locator('#dashboard-projects .project-card').first().waitFor();
      assert.equal(await page.locator('.dashboard-heading').count(),0);
      assert.equal(await page.locator('#dashboard-projects .project-card').count(),5);
      assert.equal(await page.locator('#dashboard-projects .project-card.is-empty[data-project="external"] .thread-row').count(),0);
      assert.equal(await page.locator('#nav-projects .project-group[open]').count(),0);
      assert.equal(await page.locator('#dashboard-projects [data-new-project]').count(),5);
      await page.locator('#dashboard-projects [data-project="p0"] [data-new-project]').click();
      await page.locator('#draft-settings').waitFor();
      assert.equal(await page.locator('#draft-project').inputValue(),'p0');
      assert.equal(await page.locator('#draft-project option[value="external"]').count(),0);
      assert.equal(await page.locator('#draft-access').inputValue(),'yolo');
      assert.equal(await page.locator('#draft-agent').inputValue(),'codex');
      assert.equal(await page.locator('#draft-agent-toggle .pill.active').textContent(),'Codex');
      assert.equal(await page.locator('#draft-model').inputValue(),'');
      // 3-slot per-project branch selector
      assert.equal(await page.locator('#draft-branch-toggle .pill.active').getAttribute('data-branch-slot'),'worktree');
      assert.equal((await page.locator('#draft-branch-default-label').textContent()).trim(),'main');
      assert.equal((await page.locator('#draft-branch-custom-label').textContent()).trim(),'Pick branch');
      await page.locator('#draft-branch-toggle [data-branch-slot="default"]').click();
      await page.waitForFunction(() => document.querySelector('#draft-branch-toggle .pill.active')?.dataset.branchSlot === 'default');
      assert.deepEqual(data.branchPrefCalls.at(-1),{projectId:'p0',body:{mode:'default'}});
      await page.locator('#draft-branch-toggle [data-branch-slot="custom"]').click();
      await page.locator('#draft-branch-picker:not([hidden])').waitFor();
      await page.locator('#draft-branch-picker-list [data-branch-option="dev"]').click();
      await page.waitForFunction(() => document.querySelector('#draft-branch-picker').hidden && document.querySelector('#draft-branch-toggle .pill.active')?.dataset.branchSlot === 'custom');
      assert.equal((await page.locator('#draft-branch-custom-label').textContent()).trim(),'dev');
      assert.deepEqual(data.branchPrefCalls.at(-1),{projectId:'p0',body:{mode:'custom',customBranch:'dev'}});
      await page.locator('#draft-project').selectOption('p1');
      await page.waitForFunction(() => document.querySelector('#draft-branch-default-label')?.textContent === 'master');
      assert.equal(await page.locator('#draft-branch-toggle .pill.active').getAttribute('data-branch-slot'),'worktree');
      assert.equal((await page.locator('#draft-branch-custom-label').textContent()).trim(),'Pick branch');
      await page.locator('#draft-project').selectOption('p0');
      await page.waitForFunction(() => document.querySelector('#draft-branch-default-label')?.textContent === 'main');
      assert.equal(await page.locator('#draft-branch-toggle .pill.active').getAttribute('data-branch-slot'),'custom');
      assert.equal((await page.locator('#draft-branch-custom-label').textContent()).trim(),'dev');
      await page.locator('#draft-branch-toggle [data-branch-slot="worktree"]').click();
      await page.waitForFunction(() => document.querySelector('#draft-branch-toggle .pill.active')?.dataset.branchSlot === 'worktree');
      assert.equal((await page.locator('#draft-branch-custom-label').textContent()).trim(),'dev');
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth),false);
      await page.locator('#message-input').fill('/rename Draft title'); await page.locator('#send').click();
      await page.waitForFunction(() => document.querySelector('#thread-title').textContent === 'Draft title');
      assert.equal(data.calls.filter(call => call.path === '/api/conversations').length,0);
      await page.locator('[data-draft-discard]').click();
      for (const [i,status] of ['blocked','pending','blocked','done'].entries()) {
        assert.equal(await page.locator(`#nav-projects [data-project="p${i}"] > summary .dot.${status}`).count(),1);
        assert.equal(await page.locator(`#dashboard-projects [data-project="p${i}"] .card-status-item:first-child.${status}`).count(),1);
      }
      assert.equal(await page.locator('#dashboard-projects [data-project="p1"].is-attention.is-pending').count(),1);
      assert.equal(await page.locator('#dashboard-projects [data-project="p0"] .thread-row[data-thread="thread-1"] .dot.working').evaluate(dot => getComputedStyle(dot).animationName),'hub-spin');
      await page.locator('#dashboard-projects [data-thread="thread-14"]').click();
      await page.locator('#messages [data-message="120"]').waitFor();
      await page.locator('#back').click();
      await page.waitForFunction(() => !document.querySelector('#nav-projects [data-project="p3"] > summary .dot.done') && !document.querySelector('#dashboard-projects [data-project="p3"] .card-status'));
      assert.equal(await page.locator('#dashboard-projects [data-project="p0"] .thread-row').count(),3);
      assert.deepEqual(
        await page.locator('#dashboard-projects [data-project="p0"] .thread-row').evaluateAll(rows => rows.map(row => row.dataset.thread)),
        ['thread-15','thread-1','thread-0'],
      );
      const p0Toggle = page.locator('#dashboard-projects [data-project="p0"] [data-load-more="p0"]');
      assert.equal(await p0Toggle.count(),1);
      assert.equal(await p0Toggle.getAttribute('aria-expanded'),'false');
      assert.equal((await p0Toggle.textContent()).trim(),'Show 11 more');
      await p0Toggle.click();
      assert.equal(await p0Toggle.getAttribute('aria-expanded'),'true');
      assert.equal((await p0Toggle.textContent()).trim(),'Show fewer');
      assert.equal(await page.evaluate(() => document.activeElement.matches('[data-load-more="p0"]')),true);
      assert.equal(await page.locator('#dashboard-projects [data-project="p0"] .thread-row').count(),14);
      assert.deepEqual(
        await page.locator('#dashboard-projects [data-project="p0"] .thread-row').evaluateAll(rows => rows.map(row => row.dataset.thread)),
        ['thread-15','thread-1','thread-0','thread-2','thread-3','thread-4','thread-5','thread-6','thread-7','thread-8','thread-9','thread-10','thread-11','thread-16'],
      );
      assert.equal(await page.locator('#dashboard-projects [data-thread="thread-2"].nested .thread-badge').textContent(),'subagent','a spawned child indents under its parent with a badge');
      assert.equal(await page.locator('#dashboard-projects [data-thread="thread-0"].nested').count(),0,'the parent stays top-level');
      assert.equal(await page.locator('#dashboard-projects [data-thread="thread-17"]').count(),0,'a finished subagent is hidden from the tree');
      assert.equal(await page.locator('#dashboard-projects .thread-row-action').count(),17);
      assert.equal(await page.locator('#dashboard-projects .thread-row img').count(),17);
      await page.locator('#dashboard-projects [data-thread="thread-0"]').click();
      await page.locator('#messages [data-message="120"]').waitFor();
      assert.equal(await page.locator('#thread-spawn .spawn-children summary').textContent(),'Children · 1','the parent conversation lists its spawned children');
      assert.equal(await page.locator('#thread-spawn .spawn-children li a').getAttribute('href'),'#task=thread-2');
      if (width >= 1100) {
        assert.equal(await page.locator('#subagent-panel').isVisible(),true,'the right-hand subagent panel opens with the parent');
        assert.equal(await page.locator('#subagent-panel .subagent-count').textContent(),'1','the panel counts the parent\'s subagents');
        assert.equal(await page.locator('#subagent-panel [data-subagent-card="thread-2"]').getAttribute('href'),'#task=thread-2','a panel card links to the child');
        assert.equal(await page.locator('#subagent-panel .subagent-card').count(),1,'only unfinished direct children are listed');
        assert.equal(await page.locator('#subagent-panel [data-subagent-card="thread-17"]').count(),0,'a finished subagent leaves the panel');
      } else {
        assert.equal(await page.locator('#subagent-panel').isVisible(),false,'the right-hand panel yields to the phone layout');
      }
      // Verify Antigravity swarm + native subagents right sidebar and subagent conversation thread viewer
      await page.evaluate(() => {location.hash = '#task=thread-5';});
      await page.waitForFunction(() => document.querySelector('#thread-title')?.textContent === 'Native thread 5');
      assert.equal(await page.locator('#toggle-subagents').isVisible(),true,'topbar subagents toggle is visible for Antigravity swarm thread');
      assert.equal(await page.locator('#topbar-subagent-count').textContent(),'2','topbar badge counts native Antigravity subagents');
      if (width < 1100) {
        await page.locator('#toggle-subagents').click();
        assert.equal(await page.locator('#subagent-panel').isVisible(),true,'mobile toggle opens the right subagent sidebar');
      }
      assert.equal(await page.locator('#subagent-panel .subagent-count').textContent(),'2');
      assert.equal(await page.locator('#subagent-panel [data-subagent-board="__swarm_board__"]').count(),1,'Antigravity swarm board button renders');
      assert.equal(await page.locator('#subagent-panel .subagent-card').count(),2,'both active and finished native Antigravity subagents are listed');
      await page.locator('#subagent-panel [data-subagent-filter="active"]').click();
      assert.equal(await page.locator('#subagent-panel .subagent-card').count(),1,'Active filter narrows to running subagents');
      await page.locator('#subagent-panel [data-subagent-filter="all"]').click();
      assert.equal(await page.locator('#subagent-panel .subagent-card').count(),2);
      await page.locator('#subagent-panel [data-subagent-card="agy-sub-1"]').click();
      await page.locator('#subagent-viewer:not([hidden])').waitFor();
      await page.waitForFunction(() => document.querySelector('#subagent-viewer-messages').textContent.includes('Implemented #subagent-viewer'));
      assert.equal(await page.locator('#subagent-viewer-title').textContent(),'Swarm Worker (frontend)');
      assert.equal(await page.locator('#subagent-viewer-messages .activity-row').count(),1,'subagent tool calls render in the subagent thread viewer');
      if (width < 1100) await page.locator('#subagent-viewer-list').click();
      await page.locator('#subagent-panel [data-subagent-board="__swarm_board__"]').click();
      await page.waitForFunction(() => document.querySelector('#subagent-viewer-messages').textContent.includes('Subagent thread viewer is live.'));
      await page.locator('#subagent-viewer-close').click();
      assert.equal(await page.locator('#subagent-viewer').isHidden(),true,'closing the subagent thread viewer hides it');
      // Verify Claude native subagent right sidebar and thread viewer
      await page.evaluate(() => {location.hash = '#task=thread-7';});
      await page.waitForFunction(() => document.querySelector('#thread-title')?.textContent === 'Native thread 7');
      if (width < 1100) await page.locator('#toggle-subagents').click();
      await page.locator('#subagent-panel [data-subagent-card="claude-sub-1"]').click();
      await page.waitForFunction(() => document.querySelector('#subagent-viewer-messages').textContent.includes('subagents/agent-<id>.jsonl'));
      assert.equal(await page.locator('#subagent-viewer-title').textContent(),'Explore subagent transcripts');
      await page.locator('#subagent-viewer-close').click();
      await page.evaluate(() => {location.hash = '#task=thread-0';});
      await page.waitForFunction(() => document.querySelector('#thread-title')?.textContent === 'Native thread 0');
      assert.equal(await page.locator('#inbox-count').textContent(),'4','a review-worthy subagent never enters Needs you');
      assert.equal(await page.locator('#open-drawer').isHidden(),true);
      if (width < 768) {
        assert.equal(await page.locator('#topbar-inbox').isVisible(),true,'Needs you remains directly reachable from a mobile thread');
        assert.equal(await page.locator('#topbar-inbox-count').textContent(),'4','the mobile thread header shows the live actionable count');
      }
      await page.locator('#message-input').fill('Keep my unsent draft');
      if (width < 768) await page.locator('#topbar-inbox').click();
      else await page.locator('#inbox-entry').click();
      await page.locator('#inbox-body .inbox-row-review').waitFor();
      await page.screenshot({path:`/tmp/agent-hub-implemented-${width < 768 ? 'mobile' : 'desktop'}-needs-you.png`});
      await page.locator('#inbox-body .inbox-row-review').click();
      await page.locator('#messages [data-message="120"]').waitFor();
      assert.equal(await page.locator('#message-input').inputValue(),'Keep my unsent draft','opening Needs you and returning to a result retains the composer');
      await page.keyboard.press('Control+k');
      await page.locator('#switcher-dialog[open]').waitFor();
      assert.equal(await page.evaluate(() => document.activeElement.id),'switcher-query','the switcher opens with its search field focused');
      await page.locator('#switcher-project').selectOption('p0');
      await page.locator('#switcher-query').fill('cache invalidation');
      await page.locator('.switcher-result-snippet').waitFor();
      assert((await page.locator('.switcher-result-snippet').textContent()).includes('message 119'));
      assert(data.searches.some(query => query.includes('projectId=p0') && query.includes('cache+invalidation')),'history search carries project scope and the text query');
      await page.screenshot({path:`/tmp/agent-hub-implemented-${width < 768 ? 'mobile' : 'desktop'}-switcher.png`});
      await page.locator('#switcher-results [data-switcher-action="thread"]').click();
      await page.locator('#messages [data-message="119"]').waitFor();
      await page.waitForFunction(() => document.activeElement?.dataset?.message === '119');
      assert.equal(await page.locator('#message-input').inputValue(),'Keep my unsent draft','switching from a composer preserves its unsent text');
      await page.evaluate(() => {location.hash = '#task=thread-0';});
      await page.locator('#messages [data-message="120"]').waitFor();
      await page.keyboard.press('Control+k');
      await page.locator('#switcher-results [data-switcher-view="git"]').click();
      assert.equal(await page.locator('[data-tab="git"]').getAttribute('aria-selected'),'true','the switcher can open a conversation view');
      await page.locator('#thread-actions > summary').click();
      await page.locator('#tab-button-conversation').click();
      assert.equal(await page.locator('.composer-caption').count(),0);
      assert.equal(await page.locator('#composer-agent').textContent(),'test-model');
      await page.locator('#checkpoint > summary').click();
      assert.equal(await page.locator('#checkpoint').isVisible(),true);
      assert((await page.locator('#checkpoint-text').textContent()).includes('Project: Website'));
      assert.equal(await page.locator('#thread-title').textContent(),'Native thread 0');
      assert.equal(await page.locator('#messages table').count(),1);
      assert.equal(await page.locator('#messages img').count(),0);
      assert.equal(await page.evaluate(() => Boolean(window.injected)),false);
      assert.equal(await page.locator('#messages a[href^="javascript:"]').count(),0);
      assert.equal(await page.locator('#messages pre code').textContent(),'console.log("ready");');
      assert.equal(await page.locator('#messages .prompt .prompt-choice').count(),2);
      assert.equal(await page.locator('#messages .prompt-picked .prompt-choice-label').textContent(),'SQLite');
      assert.equal(await page.locator('#messages .prompt button.prompt-choice').count(),0);
      assert.equal(await page.evaluate(() => typeof window.HubActivity?.markup === 'function'),true);
      await page.locator('#thread-actions > summary').click();
      await page.locator('[data-tab="git"]').click(); await page.locator('#git-branch strong').waitFor();
      assert.equal(await page.locator('.git-file').count(),3);
      assert.equal(await page.locator('.git-file [data-git-index="0"]').count(),2);
      await page.locator('.git-file [data-git-index="0"][data-git-staged="0"]').click();
      await page.locator('.git-file [data-git-index="0"][data-git-staged="1"]').click();
      await page.waitForFunction(() => document.querySelector('#git-diff-output').textContent === 'STAGED DIFF');
      assert(data.gets.some(get => get.query.includes('staged=1')));
      await page.locator('.git-file [data-git-index="2"][data-git-staged="0"]').click();
      await page.waitForFunction(() => document.querySelector('#git-diff-output').textContent === 'WORKTREE DIFF');
      assert(data.gets.some(get => get.query.includes('path=legacy%80.txt')));
      await page.locator('#thread-actions > summary').click();
      await page.locator('[data-tab="conversation"]').click();
      await page.locator('#message-input').fill('Keep my draft');
      await page.reload(); await page.locator('#messages [data-message="120"]').waitFor();
      assert.equal(await page.locator('#message-input').inputValue(),'Keep my draft');
      await page.locator('#older').click(); await page.locator('#messages [data-message="1"]').waitFor();
      assert.equal(await page.locator('#messages article').count(),120);
      await page.locator('#messages [data-message="119"]').scrollIntoViewIfNeeded();
      await page.locator('#messages [data-message="119"]').dispatchEvent('contextmenu');
      await page.locator('.message-popover-copy').waitFor();
      assert.equal(await page.locator('.message-popover-copy').textContent(),'Copy');
      await page.locator('.message-popover-copy').click();
      await page.waitForFunction(() => document.querySelector('#toast').textContent === 'Chat copied');
      assert.equal(await page.locator('#toast').textContent(),'Chat copied');
      assert.equal(await page.evaluate(() => navigator.clipboard.readText()),'Message 119');
      await page.waitForFunction(() => !document.querySelector('.message-popover'));
      await page.locator('#messages [data-message="119"]').dispatchEvent('contextmenu');
      await page.locator('.message-popover').waitFor();
      await page.locator('#thread-actions > summary').click();
      await page.locator('#tab-button-conversation').click();
      await page.waitForFunction(() => !document.querySelector('.message-popover'));
      await page.locator('#messages [data-message="120"]').dispatchEvent('contextmenu');
      assert.equal(await page.locator('.message-popover').count(),0);
      await page.locator('#message-input').fill('/');
      assert(await page.locator('#command-menu .command-option').count() >= 15);
      assert((await page.locator('#command-menu').textContent()).includes('/resume'));
      assert((await page.locator('#command-menu').textContent()).includes('/status'));
      await page.locator('#message-input').fill('/model');
      await page.locator('#command-menu .model-option').first().waitFor();
      assert((await page.locator('#command-menu').textContent()).includes('gpt-5.6-luna'));
      await page.locator('#command-menu [data-model="gpt-5.6-luna"]').click();
      await page.waitForFunction(() => document.querySelector('#message-input').value === '');
      assert(data.calls.some(c => c.path.endsWith('/model') && c.body.model === 'gpt-5.6-luna'));

      await page.locator('#message-input').fill('/status'); await page.locator('#send').click();
      await page.locator('#info-dialog').waitFor({state:'visible'}); assert((await page.locator('#info').textContent()).includes('tmux'));
      assert((await page.locator('#info').textContent()).includes('Thinking'));
      assert(!(await page.locator('#info').textContent()).includes('Last reported'));
      assert((await page.locator('#info').textContent()).includes('Model'));
      await page.locator('#info-dialog [data-close]').click();
      await page.locator('#back').click();
      await page.locator('#dashboard-projects [data-thread="thread-1"]').click();
      await page.locator('#messages [data-message="120"]').waitFor();
      await page.locator('#message-input').fill('Queue this mobile message'); await page.locator('#send').click();
      await page.locator('.queued-message .queued-text').waitFor();
      assert.equal(await page.locator('.queued-message .queued-text').textContent(),'Queue this mobile message');
      await page.locator('.queued-message').scrollIntoViewIfNeeded();
      await page.locator('.queued-message').dispatchEvent('contextmenu');
      await page.locator('.message-popover-copy').waitFor();
      await page.locator('.message-popover-copy').click();
      assert.equal(await page.evaluate(() => navigator.clipboard.readText()),'Queue this mobile message');
      await page.waitForFunction(() => !document.querySelector('.message-popover'));
      assert.equal(await page.locator('#message-input').inputValue(),'');
      // A queued message must not vanish when its turn is dispatched: it stays visible
      // and settles to sent until the real message shows up in the thread.
      await page.locator('#stop').click();
      await page.waitForFunction(() => document.querySelector('.queued-message')?.dataset.queueStatus === 'sent');
      assert.equal(await page.locator('.queued-message .queued-text').textContent(),'Queue this mobile message');
      await page.locator('#back').click();
      if (await page.locator('#dashboard-projects [data-load-more="p0"][aria-expanded="false"]').count()) await page.locator('#dashboard-projects [data-load-more="p0"][aria-expanded="false"]').click();
      await page.locator('#dashboard-projects [data-thread="thread-5"]').click();
      await page.locator('#messages [data-message="120"]').waitFor();
      await page.locator('#message-input').fill('/model');
      await page.locator('#command-menu .model-option').first().waitFor();
      assert((await page.locator('#command-menu').textContent()).includes('gemini-3.8-flash-high'));
      await page.locator('#command-menu [data-model="gemini-3.8-flash-high"]').click();
      await page.waitForFunction(() => document.querySelector('#message-input').value === '');
      assert(data.calls.some(c => c.path.endsWith('/model') && c.body.model === 'gemini-3.8-flash-high'));
      await page.locator('#back').click();
      await page.locator('#dashboard-projects [data-thread="thread-12"]').click();
      await page.locator('.prompt-live').waitFor();
      assert.equal(await page.locator('#messages > :last-child').evaluate(node => node.classList.contains('prompt-live')),true);
      assert((await page.locator('.prompt-live .prompt-head').textContent()).includes('Question'));
      assert.equal(await page.locator('.prompt-live .prompt-question').textContent(),'Which store should the worker use?');
      assert.equal(await page.locator('.prompt-live button.prompt-choice').count(),2);
      assert.equal(await page.locator('.prompt-live .prompt-choice-description').first().textContent(),'Existing managed database.');
      assert(await page.locator('.prompt-live button.prompt-choice').first().evaluate(el => el.getBoundingClientRect().height >= 44));
      await page.locator('.prompt-live button.prompt-choice').nth(1).click();
      await page.waitForFunction(() => !document.querySelector('.prompt-live'));
      const answer = data.calls.find(call => call.path.endsWith('/answer'));
      assert.equal(answer.body.promptId,'call-live');
      assert.equal(answer.body.choice,1);
      assert(answer.body.requestId.length >= 8);
      assert.equal(await page.locator('#messages .prompt button.prompt-choice').count(),0);
      await page.locator('#back').click();
      await page.locator('#dashboard-projects [data-thread="thread-13"]').click();
      await page.locator('.prompt-live').waitFor();
      assert((await page.locator('.prompt-live .prompt-head').textContent()).includes('Confirmation'));
      assert.equal(await page.locator('.prompt-live .prompt-question').textContent(),'Waiting for your approval');
      assert.equal(await page.locator('.prompt-live button.prompt-choice').count(),0);
      assert.equal(await page.locator('.prompt-live .prompt-detail').textContent(),'Codex is holding a confirmation prompt in the terminal.');
      await page.locator('.prompt-live [data-prompt-terminal]').click();
      assert.equal(await page.locator('[data-tab="terminal"]').getAttribute('aria-selected'),'true');
      await page.locator('#thread-actions > summary').click();
      await page.locator('[data-tab="conversation"]').click();
      await page.locator('#back').click();
      // A question that only arrives over the SSE stream must render too: no message changes,
      // just the pending prompt on the conversation object.
      data.liveQuestion();
      await page.locator('#dashboard-projects [data-thread="thread-14"]').click();
      await page.locator('#messages [data-message="120"]').waitFor();
      assert.equal(await page.locator('.prompt-live').count(),0);
      await page.locator('.prompt-live').waitFor();
      assert.equal(await page.locator('.prompt-live .prompt-question').textContent(),'Which store should the worker use?');
      assert.equal(await page.locator('.prompt-live button.prompt-choice').count(),2);
      await page.locator('#back').click();
      if (await page.locator('#dashboard-projects [data-load-more="p0"][aria-expanded="false"]').count()) await page.locator('#dashboard-projects [data-load-more="p0"][aria-expanded="false"]').click();
      await page.locator('#dashboard-projects [data-thread="thread-0"]').click();
      await page.locator('#messages [data-message="120"]').waitFor();
      await page.locator('#message-input').fill('/model gpt-5.6-luna'); await page.locator('#send').click();
      await page.waitForFunction(() => document.querySelector('#message-input').value === '');
      assert(data.calls.some(c => c.path.endsWith('/model') && c.body.model === 'gpt-5.6-luna'));
      await page.locator('#message-input').fill('/rename Inline conversation title'); await page.locator('#send').click();
      await page.waitForFunction(() => document.querySelector('#thread-title').textContent === 'Inline conversation title');
      assert.equal(await page.locator('#rename-dialog').evaluate(d => d.open),false);
      await page.locator('#thread-actions > summary').click(); await page.locator('[data-action="rename"]').click();
      await page.locator('#rename-input').fill('A clearer native thread title'); await page.locator('#rename-form [type=submit]').click();
      await page.waitForFunction(() => document.querySelector('#thread-title').textContent === 'A clearer native thread title');
      await page.locator('#thread-actions > summary').click(); await page.locator('[data-action="archive"]').click();
      await page.waitForFunction(() => document.querySelector('#message-input').disabled);
      await page.locator('#conversation-notice [data-action="restore"]').click();
      await page.waitForFunction(() => !document.querySelector('#message-input').disabled);
      await page.locator('#message-input').fill('Start another task'); await page.locator('#send').click(); await page.waitForFunction(() => !document.querySelector('#stop').hidden);
      // The message is shown immediately and settles to sent without waiting for the
      // server to echo it back into the thread.
      assert.equal(await page.locator('#message-input').inputValue(),'');
      assert.equal(await page.locator('.queued-message .queued-text').textContent(),'Start another task');
      await page.waitForFunction(() => document.querySelector('.queued-message')?.dataset.queueStatus === 'sent');
      await page.locator('#message-input').fill('Draft while working');
      assert.equal(await page.locator('#message-input').isEnabled(),true);
      await page.locator('#stop').click(); await page.waitForFunction(() => document.querySelector('#stop').hidden);
      await page.locator('#thread-actions > summary').click();
      await page.locator('[data-tab="terminal"]').click(); assert.equal(await page.locator('#terminal-resume').isVisible(),true);
      await page.locator('#terminal-resume').click();
      await page.waitForFunction(() => document.querySelector('#terminal-status').textContent.includes('Connected'));
      const resumes = data.calls.filter(call => call.path.endsWith('/terminal/resume'));
      assert.equal(resumes.length,1); assert.deepEqual(resumes[0].body,{});
      assert(await page.evaluate(() => window.__sockets.some(socket => socket.url.endsWith('/api/conversations/thread-0/terminal/ws'))));
      await page.locator('[data-terminal-input="ctrl-c"]').click();
      await page.waitForFunction(() => window.__wsMessages.some(message => JSON.parse(message.value).type === 'input' && JSON.parse(message.value).data === '\u0003'));
      await page.waitForFunction(() => window.__wsMessages.some(message => JSON.parse(message.value).type === 'resize'));
      await page.locator('#thread-actions > summary').click();
      await page.locator('[data-tab="conversation"]').click();
      if (width < 768) {
        await page.setViewportSize({width,height:500});
        const box = await page.locator('#composer').boundingBox(); assert(box.y + box.height <= 500);
        await page.setViewportSize({width,height:844});
        await page.locator('#back').click();
        await page.locator('#open-drawer').click(); assert.equal(await page.locator('#drawer').evaluate(d=>d.open),true);
        await page.locator('#search').fill('Native thread 11');
        assert.equal(await page.locator('#nav-projects .thread-row').count(),1);
        await page.locator('#search').fill('');
        await page.locator('#close-drawer').focus();
        await page.keyboard.press('Escape'); await page.waitForFunction(() => !document.querySelector('#drawer').open);
          if (await page.locator('#dashboard-projects [data-load-more="p0"][aria-expanded="false"]').count()) await page.locator('#dashboard-projects [data-load-more="p0"][aria-expanded="false"]').click();
        await page.locator('#dashboard-projects [data-thread="thread-0"]').click();
        await page.locator('#messages [data-message="120"]').waitFor();
      }
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth),false);
      await page.locator('#thread-actions > summary').click();
      await page.locator('#thread-actions [data-new]').click(); await page.locator('#draft-settings').waitFor();
      await page.locator('#draft-agent-toggle [data-agent="cmd"]').click();
      assert.equal(await page.locator('#draft-agent').inputValue(),'cmd');
      assert.equal(await page.locator('#draft-access').inputValue(),'yolo');
      assert.equal(await page.locator('#draft-access [value="yolo"]').evaluate(el => el.hidden),false);
      await page.locator('#draft-model').selectOption('claude-sonnet-4-6');
      await page.locator('#message-input').fill('Create CMD draft'); await page.locator('#send').click();
      await page.waitForFunction(() => document.querySelector('#thread-title').textContent === 'Create CMD draft');
      const createCmd = data.calls.find(call => call.path === '/api/conversations' && call.body.prompt === 'Create CMD draft');
      assert.equal(createCmd.body.agent,'cmd'); assert.equal(createCmd.body.name,null); assert.equal(createCmd.body.permissionMode,'yolo'); assert.equal(createCmd.body.readOnly,false);
      assert.equal(createCmd.body.model,'claude-sonnet-4-6');
      await page.locator('#back').click();
      await page.locator('#topbar-new').click(); await page.locator('#draft-settings').waitFor();
      await page.locator('#draft-agent-toggle [data-agent="agy"]').click();
      assert.equal(await page.locator('#draft-agent').inputValue(),'agy');
      await page.locator('#draft-model').selectOption('gemini-3.8-flash-high');
      await page.locator('#draft-access').selectOption('yolo');
      await page.locator('#message-input').fill('Create AGY draft'); await page.locator('#send').click();
      await page.waitForFunction(() => document.querySelector('#thread-title').textContent === 'Create AGY draft');
      const create = data.calls.find(call => call.path === '/api/conversations' && call.body.prompt === 'Create AGY draft');
      assert.equal(create.body.agent,'agy'); assert.equal(create.body.name,null); assert.equal(create.body.permissionMode,'yolo'); assert.equal(create.body.readOnly,false);
      assert.equal(create.body.model,'gemini-3.8-flash-high');
      await page.locator('#back').click();
      await page.locator('#topbar-new').click(); await page.locator('#draft-settings').waitFor();
      await page.locator('#draft-agent-toggle [data-agent="codex"]').click();
      for (const command of ['/model gpt-6.1-sol', '/reasoning high', '/fast off']) {
        await page.locator('#message-input').fill(command); await page.locator('#send').click();
        await page.waitForFunction(() => document.querySelector('#message-input').value === '');
      }
      assert((await page.locator('#composer-agent').textContent()).includes('High'));
      await page.locator('#message-input').fill('Create Codex with explicit settings'); await page.locator('#send').click();
      await page.waitForFunction(() => document.querySelector('#thread-title').textContent === 'Create Codex with explicit settings');
      const codexCreate = data.calls.find(call => call.path === '/api/conversations' && call.body.prompt === 'Create Codex with explicit settings');
      assert.equal(codexCreate.body.model, 'gpt-6.1-sol');
      assert.equal(codexCreate.body.reasoningEffort, 'high');
      assert.equal(codexCreate.body.serviceTier, 'default');
      await page.locator('#back').click();
      if (await page.locator('#dashboard-projects [data-load-more="p0"][aria-expanded="false"]').count()) await page.locator('#dashboard-projects [data-load-more="p0"][aria-expanded="false"]').click();
      await page.locator('#dashboard-projects [data-thread="thread-0"]').click(); await page.locator('#messages [data-message="120"]').waitFor();
      // A live SCX thread now stays in the native terminal for normal messages.
      data.threads[0].terminal_live = true; data.threads[0].source = 'terminal'; data.threads[0].can_send = true;
      data.threads[0].last_turn_settings = {model:'gpt-6.1-sol', reasoning_effort:'high'};
      await page.reload(); await page.locator('#messages [data-message="120"]').waitFor();
      assert.equal(await page.locator('#composer-agent').textContent(), 'gpt-5.6-luna');
      const beforeSettings = data.calls.length;
      for (const command of ['/model gpt-6.1-sol', '/reasoning high', '/fast off']) {
        await page.locator('#message-input').fill(command); await page.locator('#send').click();
        assert((await page.locator('#toast').textContent()).includes('Pause the terminal'));
      }
      assert.equal(data.calls.length, beforeSettings);
      const beforeFollowups = data.calls.filter(c => c.path.endsWith('/follow-up')).length;
      await page.locator('#message-input').fill('A message for the live SCX session'); await page.locator('#send').click();
      await page.waitForFunction(() => document.querySelector('#message-input').value === '');
      const followups = data.calls.filter(c => c.path.endsWith('/follow-up'));
      assert.equal(followups.length, beforeFollowups + 1); assert.equal(followups.at(-1).body.prompt, 'A message for the live SCX session');
      await page.locator('#back').click();
      if (await page.locator('#dashboard-projects [data-load-more="p0"][aria-expanded="false"]').count()) await page.locator('#dashboard-projects [data-load-more="p0"][aria-expanded="false"]').click();
      // Phone cards hide row actions (they live in the drawer), so dispatch instead of clicking.
      await page.locator('#dashboard-projects [data-thread-archive="thread-2"]').dispatchEvent('click');
      await page.waitForFunction(() => !document.querySelector('#dashboard-projects [data-thread="thread-2"]'));
      assert.equal(data.calls.at(-1).path,'/api/conversations/thread-2/archive');
      await page.locator('#topbar-new').click(); await page.locator('#draft-settings').waitFor();
      await page.locator('#draft-agent-toggle [data-agent="agy"]').click();
      await page.locator('#draft-model').selectOption('gemini-3.8-flash-high');
      await page.locator('#draft-access').selectOption('read-only');
      await page.locator('#draft-branch-toggle [data-branch-slot="custom"]').click();
      await page.waitForFunction(() => document.querySelector('#draft-branch-toggle .pill.active')?.dataset.branchSlot === 'custom');
      await page.locator('#message-input').fill('Retry this safely');
      const draftId = await page.evaluate(() => JSON.parse(localStorage.getItem('hub:new_draft')).id);
      await page.evaluate(() => {location.hash = '#task=thread-0';});
      await page.locator('#messages [data-message="120"]').waitFor();
      await page.evaluate(() => {location.hash = '#draft';});
      await page.locator('#draft-settings').waitFor();
      await page.reload();
      await page.locator('#draft-settings').waitFor();
      assert.equal(await page.locator('#message-input').inputValue(),'Retry this safely');
      assert.equal(await page.locator('#draft-agent').inputValue(),'agy');
      assert.equal(await page.locator('#draft-model').inputValue(),'gemini-3.8-flash-high');
      assert.equal(await page.locator('#draft-access').inputValue(),'read-only');
      assert.equal(await page.locator('#draft-branch-toggle .pill.active').getAttribute('data-branch-slot'),'custom');
      assert.equal((await page.locator('#draft-branch-custom-label').textContent()).trim(),'dev');
      assert.equal(await page.evaluate(() => JSON.parse(localStorage.getItem('hub:new_draft')).id),draftId,'the new conversation keeps the same identity across route changes and reload');
      await page.setInputFiles('#image-input',{name:'shot.png',mimeType:'image/png',buffer:Buffer.from(PNG,'base64')});
      await page.waitForFunction(id => (state.attachments.get(id) || []).some(attachment => attachment.status === 'ready'),draftId,{timeout:20000});
      assert.equal(data.uploads.length,1,'the create retry fixture stores its image');
      assert.equal(data.visions.length,1,'the fixture also returns the image description');
      data.failNextCreate();
      await page.locator('#send').click();
      await page.waitForFunction(() => document.querySelector('#retry-banner:not([hidden])'));
      const firstAttempt = data.calls.filter(call => call.path === '/api/conversations').at(-1);
      assert.equal(firstAttempt.body.agent,'agy'); assert.equal(firstAttempt.body.model,'gemini-3.8-flash-high');
      assert.equal(firstAttempt.body.readOnly,true); assert.equal(firstAttempt.body.permissionMode,'read-only');
      assert.equal(firstAttempt.body.branchMode,'custom'); assert.equal(firstAttempt.body.branch,'dev');
      assert.equal(firstAttempt.body.prompt,'[Image attached: assets/upload/fixture-shot.png]\nA red square on a white background.\n\nRetry this safely');
      assert.equal((firstAttempt.body.prompt.match(/\[Image attached:/g) || []).length,1,'the request contains one image block');
      const persistedRequest = await page.evaluate(() => JSON.parse(localStorage.getItem('hub:new_draft')).createRequest);
      assert.deepEqual(persistedRequest,firstAttempt.body,'the immutable create request, including its image context, is persisted');
      assert.equal(await page.evaluate(() => JSON.parse(localStorage.getItem('hub:new_draft')).prompt),'Retry this safely','the visible composer prompt remains separate from the composed request');
      await page.reload();
      await page.locator('#draft-settings').waitFor();
      assert.equal(await page.locator('#message-input').inputValue(),'Retry this safely');
      assert.equal(await page.locator('.attachment').count(),0,'page-local attachment chips are gone after reload');
      assert.deepEqual(await page.evaluate(() => JSON.parse(localStorage.getItem('hub:new_draft')).createRequest),firstAttempt.body,'reload restores the exact request body');
      await page.locator('#send').click();
      await page.waitForFunction(() => document.querySelector('#draft-settings').hidden && location.hash.startsWith('#task='));
      const attempts = data.calls.filter(call => call.path === '/api/conversations' && call.body.prompt === firstAttempt.body.prompt);
      assert.equal(attempts.length,2);
      assert.equal(attempts[0].body.requestId,attempts[1].body.requestId,'retry after reload reuses the request id to avoid duplicate creation');
      assert.deepEqual(attempts[1].body,attempts[0].body,'retry after reload resends the exact JSON body, including image path and description');
      assert.equal((attempts[1].body.prompt.match(/\[Image attached:/g) || []).length,1,'retry does not duplicate the image block');
      assert.equal(await page.evaluate(() => localStorage.getItem('hub:new_draft')),null,'the draft is cleared only after creation succeeds');
      // The folder button asks the Hub to start the Management Hub, then leaves for it.
      assert.equal(await page.locator('#open-management').isVisible(),true);
      await page.locator('#open-management').click();
      await page.waitForURL('http://127.0.0.1:18420/');
      assert.equal(data.calls.at(-1).path,'/api/management/ensure');
      assert.equal(await page.title(),'Management Hub');
      assert.equal(errors.length,0,errors.join(String.fromCharCode(10)));
      console.log(`${width}px: collapsed projects, all rows/icons, status dots, Markdown/XSS, pagination, drafts, rename/archive/restore, send/stop, live SCX messaging, Management Hub link passed`);
      await context.close();
    }
    await runResilienceChecks(browser);
  } finally {await browser.close();}
})().catch(error => {console.error(error); process.exitCode = 1;});

async function runResilienceChecks(browser) {
  const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
  const context = await browser.newContext({viewport:{width:1280,height:844},serviceWorkers:'block'});
  const threads = [
    {id:'t-term',title:'Terminal Task',project_id:'p0',project_name:'Website',agent:'codex',status:'idle',activity_status:'idle',updated_at:'2026-09-08T12:00:00Z',archived_at:null,can_send:true,source:'terminal',tmux_session:'sess-1',terminal_live:true,queued_count:0,queued_messages:[]},
    {id:'t-idle',title:'Idle Task',project_id:'p0',project_name:'Website',agent:'codex',status:'finished',activity_status:'idle',updated_at:'2026-09-08T12:00:00Z',archived_at:null,can_send:true,source:'hub',tmux_session:null,terminal_live:false,queued_count:0,queued_messages:[]},
  ];
  const projects = [{id:'p0',name:'Website',path:'/workspace'}];
  const ifNoneMatches = [];
  let listCalls = 0;

  await context.route('**/api/**', async route => {
    const req = route.request(), url = new URL(req.url()), parts = url.pathname.split('/').filter(Boolean);
    if (url.pathname === '/api/slow-test') return; // intentionally hang to test AbortController timeout
    if (url.pathname === '/api/usage') return route.fulfill({status:200,contentType:'application/json',body:JSON.stringify({fetchedAt:new Date().toISOString(),agents:[]})});
    if (url.pathname === '/api/models') return route.fulfill({status:200,contentType:'application/json',body:JSON.stringify({codex:[],agy:[],cmd:[],claude:[]})});
    if (parts.length === 2 && parts[1] === 'conversations') {
      listCalls++;
      const inm = req.headers()['if-none-match'] || '';
      if (inm) ifNoneMatches.push(inm);
      if (inm === '"conv-v1"') return route.fulfill({status:304,headers:{'ETag':'"conv-v1"'}});
      return route.fulfill({status:200,headers:{'Content-Type':'application/json','ETag':'"conv-v1"'},body:JSON.stringify({projects,conversations:threads})});
    }
    const t = threads.find(x => x.id === parts[2]);
    if (parts.length === 3 && t) return route.fulfill({status:200,contentType:'application/json',body:JSON.stringify(t)});
    if (parts[3] === 'messages') return route.fulfill({status:200,contentType:'application/json',body:JSON.stringify({messages:[],has_more:false,before:null,cursor:10})});
    return route.fulfill({status:404,body:'{}'});
  });

  const page = await context.newPage();
  const errors = [];
  page.on('pageerror', e => errors.push(e.message));
  await page.addInitScript(() => {
    window.__wsMessages = [];
    window.__sockets = [];
    window.__eventSources = [];
    class MockWebSocket {
      static CONNECTING = 0; static OPEN = 1; static CLOSING = 2; static CLOSED = 3;
      constructor(url) {
        this.url = url;
        this.readyState = MockWebSocket.CONNECTING;
        window.__sockets.push(this);
        setTimeout(() => {this.readyState = MockWebSocket.OPEN; this.onopen?.();}, 0);
      }
      send(value) {window.__wsMessages.push({url:this.url,value});}
      close(code = 1000, reason = '') {this.readyState = MockWebSocket.CLOSED; this.onclose?.({code, reason});}
      emit(data) {this.onmessage?.({data});}
      fail(code = 1006, reason = '') {this.onerror?.(new Event('error')); this.readyState = MockWebSocket.CLOSED; this.onclose?.({code, reason});}
    }
    class MockEventSource {
      static CONNECTING = 0; static OPEN = 1; static CLOSED = 2;
      constructor(url) {
        this.url = url;
        this.readyState = MockEventSource.OPEN;
        this.listeners = new Map();
        window.__eventSources.push(this);
        setTimeout(() => {this.onopen?.();}, 0);
      }
      addEventListener(type, fn) {
        const list = this.listeners.get(type) || [];
        list.push(fn);
        this.listeners.set(type, list);
      }
      dispatch(type, data) {
        for (const fn of (this.listeners.get(type) || [])) fn({data: typeof data === 'string' ? data : JSON.stringify(data)});
      }
      close() {this.readyState = MockEventSource.CLOSED;}
    }
    window.WebSocket = MockWebSocket;
    window.EventSource = MockEventSource;
  });

  await page.goto(base);
  await page.locator('#dashboard-projects [data-thread="t-term"]').waitFor();

  // 1. ETag / 304 handling in loadList()
  await page.evaluate(() => loadList(true));
  assert(listCalls >= 2, 'second loadList ran');
  assert(ifNoneMatches.includes('"conv-v1"'), 'loadList sends If-None-Match ETag header');

  // 2. api() AbortController timeout
  const timeoutName = await page.evaluate(async () => {
    try { await api('/api/slow-test', undefined, 'GET', {timeoutMs: 60}); return 'resolved'; }
    catch (err) { return err.name + ':' + err.message; }
  });
  assert(timeoutName.startsWith('TimeoutError:'), `api() timeout should reject with TimeoutError, got ${timeoutName}`);

  // 3. highlightCode size cap (>50k chars)
  const bigHighlight = await page.evaluate(() => highlightCode('const x = 1;\n'.repeat(5000), 'js'));
  assert(!bigHighlight.includes('tok-kw'), 'highlightCode >50k falls back without regex tokenizing');

  // 4. Terminal resilience: split UTF-8, resize debounce/dedupe/hidden-skip, error preservation, auto-reconnect, 1008/1000, headless turn status
  await page.locator('#dashboard-projects [data-thread="t-term"]').click();
  await page.locator('#thread-actions > summary').click();
  await page.locator('[data-tab="terminal"]').click();
  await page.waitForFunction(() => document.querySelector('#terminal-status').textContent.includes('Connected'));

  // Split 4-byte UTF-8 emoji across two ArrayBuffer frames
  const written = await page.evaluate(() => {
    const orig = state.terminal.term.write.bind(state.terminal.term);
    const chunks = [];
    state.terminal.term.write = d => { chunks.push(d); return orig(d); };
    const ws = window.__sockets.at(-1);
    ws.emit(new Uint8Array([0xF0, 0x9F]).buffer);
    ws.emit(new Uint8Array([0x98, 0x80]).buffer);
    return chunks.join('');
  });
  assert.equal(written, '😀', 'split multi-byte UTF-8 must decode cleanly without replacement chars');

  // Debounce + dedupe + hidden skip for resizeTerminal()
  await page.evaluate(() => {
    window.__wsMessages = [];
    state.terminal.lastResize = null;
    resizeTerminal(); resizeTerminal(); resizeTerminal();
  });
  await sleep(220);
  const resizeCount1 = await page.evaluate(() => window.__wsMessages.filter(m => JSON.parse(m.value).type === 'resize').length);
  assert.equal(resizeCount1, 1, 'rapid resizeTerminal calls debounce into one resize message');

  await page.evaluate(() => { resizeTerminal(); });
  await sleep(220);
  const resizeCount2 = await page.evaluate(() => window.__wsMessages.filter(m => JSON.parse(m.value).type === 'resize').length);
  assert.equal(resizeCount2, 1, 'unchanged cols/rows must not send duplicate resize');

  await page.evaluate(() => {
    state.terminal.lastResize = null;
    document.querySelector('#tab-terminal').hidden = true;
    resizeTerminal();
  });
  await sleep(220);
  const resizeCountHidden = await page.evaluate(() => window.__wsMessages.filter(m => JSON.parse(m.value).type === 'resize').length);
  assert.equal(resizeCountHidden, 1, 'resizeTerminal skips when #tab-terminal is hidden');
  await page.evaluate(() => { document.querySelector('#tab-terminal').hidden = false; });

  // Error preservation + auto-reconnect on transient close (1006)
  const errStatus = await page.evaluate(() => {
    window.__sockets.at(-1).fail(1006, '');
    return document.querySelector('#terminal-status').textContent;
  });
  assert(errStatus.includes('Terminal connection failed'), `ws.onclose must preserve ws.onerror message, got: ${errStatus}`);
  await page.waitForFunction(() => window.__sockets.length >= 2 && document.querySelector('#terminal-status').textContent.includes('Connected'), null, {timeout: 4000});

  // Authoritative close 1008 must NOT auto-reconnect
  await page.evaluate(() => { window.__sockets.at(-1).close(1008, 'Terminal is no longer available'); });
  await sleep(1300);
  assert.equal(await page.evaluate(() => window.__sockets.length), 2, '1008 close must not auto-reconnect');
  assert((await page.locator('#terminal-status').textContent()).includes('Terminal is no longer available'));

  // Clean close 1000 shows tmux closed and does NOT auto-reconnect
  await page.locator('#terminal-reconnect').click();
  await page.waitForFunction(() => window.__sockets.length === 3 && document.querySelector('#terminal-status').textContent.includes('Connected'));
  await page.evaluate(() => { window.__sockets.at(-1).close(1000, ''); });
  await sleep(1300);
  assert.equal(await page.evaluate(() => window.__sockets.length), 3, '1000 close must not auto-reconnect');
  assert((await page.locator('#terminal-status').textContent()).includes('Terminal session closed in tmux'));

  // Headless Hub turn clarity
  await page.evaluate(() => { merge({id:'t-term',status:'running',activity_status:'working',terminal_live:false}); });
  assert((await page.locator('#terminal-status').textContent()).includes('Agent turn is running in background worker'));

  // 5. SSE stream-error + zero-replay reconnect with updated cursor
  await page.evaluate(() => {
    const es = window.__eventSources.at(-1);
    es.dispatch('update', {conversation: state.threads.find(t => t.id === 't-term'), messages: [{id: 55, role: 'assistant', text: 'hi', created_at: '2026-09-08T12:00:00Z'}], cursor: 55, dev_cursor: 7});
    es.dispatch('stream-error', {error: 'transient'});
  });
  await page.waitForFunction(() => window.__eventSources.length >= 2, null, {timeout: 3000});
  const newEsUrl = await page.evaluate(() => window.__eventSources.at(-1).url);
  assert(newEsUrl.includes('after=55&devAfter=7'), `reopened EventSource must use updated cursors, got ${newEsUrl}`);

  // 6. Composer oninput must not rebuild #conversation-notice DOM node
  await page.locator('#thread-actions > summary').click();
  await page.locator('[data-tab="conversation"]').click();
  const domStable = await page.evaluate(() => {
    const notice = document.querySelector('#conversation-notice');
    const marker = document.createElement('span');
    marker.id = 'dom-stability-marker';
    notice.appendChild(marker);
    const input = document.querySelector('#message-input');
    input.value = 'typing fast';
    input.dispatchEvent(new Event('input', {bubbles: true}));
    return Boolean(document.querySelector('#dom-stability-marker'));
  });
  assert.equal(domStable, true, 'typing in #message-input must not thrash/rebuild #conversation-notice DOM');

  // 7. Usage heartbeat fix: idle heartbeat does NOT trigger backgroundRefresh; running -> finished calls backgroundRefresh(false)
  await page.evaluate(() => {
    window.__usageBgCalls = [];
    window.HubUsage.backgroundRefresh = force => { window.__usageBgCalls.push(force); };
    merge({id:'t-idle',status:'finished',activity_status:'idle'});
  });
  await sleep(100);
  await page.evaluate(() => {
    merge({id:'t-idle',status:'running',activity_status:'working'});
    merge({id:'t-idle',status:'finished',activity_status:'idle'});
  });
  await page.waitForFunction(() => window.__usageBgCalls.length === 1, null, {timeout: 5000});
  assert.deepEqual(await page.evaluate(() => window.__usageBgCalls), [false], 'running->finished schedules non-forced backgroundRefresh(false) only');

  assert.equal(errors.length, 0, errors.join('\n'));
  console.log('Resilience & speed checks passed: terminal reconnect/UTF-8/resize, SSE stream-error, ETag/304, api timeout, composer stability, usage heartbeat');
  await context.close();
}
