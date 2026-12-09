const assert = require('node:assert/strict');
const {execFileSync} = require('node:child_process');
const path = require('node:path');

// Load the mod the same way Command Code does (jiti compiles the TypeScript), in a
// child process so each scenario gets its own environment - the mod reads the Hub
// env at load time.
const MOD_PATH = path.join(__dirname, 'mods', 'agent-hub-ask.ts');
const RUNNER = `
const path = require('node:path');
const {createJiti} = require('jiti');
const jiti = createJiti(path.join(process.cwd(), 'runner.cjs'));
const loaded = jiti(process.env.MOD_PATH);
const factory = (loaded && loaded.default) || loaded;
const tools = [], hooks = [];
let active = ['ask_user_question', 'shell_command'];
const cmd = {
  addTool: tool => tools.push(tool),
  hooks: hook => hooks.push(hook),
  getActiveTools: () => active,
  setActiveTools: names => { active = names; },
};
factory(cmd);
hooks.filter(hook => hook.onSessionStart).forEach(hook => hook.onSessionStart({source: 'startup'}));
const results = hooks.filter(hook => hook.beforeToolCall).map(hook => hook.beforeToolCall({toolName: 'ask_user_question'}));
const unrelated = hooks.filter(hook => hook.beforeToolCall).map(hook => hook.beforeToolCall({toolName: 'shell_command'}));
process.stdout.write(JSON.stringify({
  tools: tools.map(tool => tool.schema.name),
  block: results.some(value => value && value.block === true),
  context: (results[0] && results[0].additionalContext) || '',
  unrelatedBlocks: unrelated.some(value => value && value.block === true),
  active,
}));
`;

// jiti ships inside the installed command-code package; find it through the global root.
const globalRoot = execFileSync('npm', ['root', '-g'], {encoding: 'utf8'}).trim();
const CC_MODULES = path.join(globalRoot, 'command-code', 'node_modules');

function load({hubUrl, session}) {
  const env = {...process.env, MOD_PATH: MOD_PATH, NODE_PATH: CC_MODULES, PATH: process.env.PATH};
  if (hubUrl) env.AGENT_HUB_URL = hubUrl;
  else delete env.AGENT_HUB_URL;
  if (session) env.AGENT_HUB_SESSION = session;
  else delete env.AGENT_HUB_SESSION;
  delete env.AGENT_HUB_TASK;
  const raw = execFileSync(process.execPath, ['-e', RUNNER], {cwd: __dirname, env, encoding: 'utf8'});
  return JSON.parse(raw);
}

(async () => {
  const hub = load({hubUrl: 'http://127.0.0.1:8787', session: 'hub-cmd'});
  assert.deepEqual(hub.tools, [
    'hub_ask_user_question', 'hub_mark_done',
    'hub_spawn_agent', 'hub_agent_status', 'hub_wait_agent', 'hub_list_agents',
  ], 'the Hub tools are registered in a Hub session');
  assert.equal(hub.block, true, 'the native ask_user_question is blocked');
  assert.match(hub.context, /hub_ask_user_question/, 'the redirect names the Hub tool');
  assert.equal(hub.unrelatedBlocks, false, 'other tools pass through');
  assert.ok(!hub.active.includes('ask_user_question'), 'the native tool is hidden from the model');

  const raw = load({});
  assert.deepEqual(raw.tools, [], 'nothing is registered without the Hub env');
  assert.equal(raw.block, false, 'the native tool is left alone in a raw session');

  console.log('hub ask mod: ok');
})();
