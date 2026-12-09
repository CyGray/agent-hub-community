const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

(async () => {
  const source = fs.readFileSync(__dirname+'/sw.js','utf8');
  const current = /const CACHE = '([^']+)'/.exec(source)[1];
  const version = Number(/(\d+)/.exec(current.replace('agent-hub-chat-v',''))[1]);
  const obsolete = Array.from({length:version - 1},(_,index) => `agent-hub-chat-v${index + 1}`);
  const handlers = {}, stored = new Map(), removed = [], notifications = [];
  let response = new Response('working shell'), offline = false;
  const context = {
    URL, Response,
    self: {location:{origin:'https://hub.test'}, addEventListener:(name,fn) => handlers[name] = fn, clients:{claim:async () => {}}, skipWaiting:async () => {}, registration:{showNotification:async (title,options) => notifications.push({title,options})}},
    fetch:async () => {if (offline) throw new Error('offline'); return response.clone();},
    caches:{
      open:async () => ({put:async (request,value) => stored.set(request.url,value), addAll:async () => {}}),
      match:async request => stored.get(request.url)?.clone(),
      keys:async () => [...obsolete,current,'other-app'],
      delete:async key => removed.push(key),
    },
  };
  vm.runInNewContext(fs.readFileSync(__dirname+'/sw.js','utf8'),context);
  const request = {method:'GET',url:'https://hub.test/'};
  async function load(value=request) {let result; handlers.fetch({request:value,respondWith:promise => result=promise}); return result;}
  assert.equal(await (await load()).text(),'working shell');
  response = new Response('Untrusted host or origin',{status:403});
  assert.equal((await load()).status,403);
  offline = true;
  assert.equal(await (await load()).text(),'working shell');
  stored.set(request.url,new Response('old cached error',{status:403}));
  assert.equal((await load()).status,503);
  assert.equal(await load({method:'GET',url:'https://hub.test/api/conversations'}),undefined);
  assert.equal(await load({method:'GET',url:'https://other.test/'}),undefined);
  let push;
  handlers.push({data:{json:() => ({title:'Question: Build',body:'Choose a target',data:{url:'/#task=task-1',taskId:'task-1',kind:'question'}})},waitUntil:promise => push=promise});
  await push;
  assert.equal(notifications[0].title,'Question: Build');
  assert.equal(notifications[0].options.tag,'hub-attention-task-1');
  assert.equal(notifications[0].options.renotify,false);
  assert.equal(notifications[0].options.data.url,'/#task=task-1');
  let ignored = false;
  handlers.push({data:{json:() => ({title:'Done',body:'Complete',data:{taskId:'task-1',kind:'completion'}})},waitUntil:() => ignored=true});
  assert.equal(ignored,false,'completion is not a server push notification kind');
  let activation;
  handlers.activate({waitUntil:promise => activation=promise});
  await activation;
  assert.deepEqual(removed,obsolete);
  console.log('PWA cache regressions passed: failed responses, offline errors, API isolation, old-cache cleanup');
})().catch(error => {console.error(error);process.exitCode=1;});
