// Hub tool routing for Command Code (ask + completion).
//
// Command Code's native ask_user_question renders differently in every host: the
// Hub can only scrape a terminal pane for it, and a headless run auto-answers the
// first option. This mod replaces that with one Hub-owned channel: it registers a
// tool that posts the question to the Hub and waits for the answer, and it blocks
// the native tool so the model is redirected to it.
//
// It also registers hub_mark_done: the agent's own completion declaration. The Hub
// treats that, not a turn ending, as the task being done.
//
// A mod tool may not shadow a built-in name (the collision is dropped), which is
// exactly why the redirect needs both halves: add our tool, block theirs.
//
// It only acts in a Hub-run session. The Hub sets AGENT_HUB_URL and either
// AGENT_HUB_SESSION (a terminal session, routed by name) or AGENT_HUB_TASK (a
// headless task, routed by id) when it spawns the agent; a raw `scc`/`cmd`
// session has neither, so this mod registers nothing and the native tool is left
// untouched.
//
// Install: symlink this file into ~/.commandcode/mods/ (see README).

import type {ModApi} from '@commandcode/harness';

const HUB_URL = process.env.AGENT_HUB_URL || '';
const SESSION = process.env.AGENT_HUB_SESSION || '';
const TASK = process.env.AGENT_HUB_TASK || '';
const TOOL_NAME = 'hub_ask_user_question';
const DONE_TOOL_NAME = 'hub_mark_done';
const DONE_INSTRUCTIONS =
	'At the end of an Agent Hub task, after completing all requested work, call ' +
	'`hub_mark_done` once as your final tool call with a short factual summary, then give your final ' +
	'response. Do not call it for partial progress, after an interrupted turn, or while blocked or ' +
	'waiting for user input.';
const SPAWN_TOOL_NAME = 'hub_spawn_agent';
const STATUS_TOOL_NAME = 'hub_agent_status';
const WAIT_TOOL_NAME = 'hub_wait_agent';
const LIST_TOOL_NAME = 'hub_list_agents';
const SPAWN_INSTRUCTIONS =
	'You can start another agent with `hub_spawn_agent`: it creates a Hub task (`kind=task`) or ' +
	'named terminal session (`kind=session`) and returns its id immediately. Use ' +
	'`hub_wait_agent` only when you need the child\'s result before continuing; otherwise ' +
	'`hub_agent_status` or `hub_list_agents`. Children default to read-only access; a child ' +
	'that must write has to be given workspace-write, auto-accept, or accept-edits explicitly.';
const NATIVE_TOOL = 'ask_user_question';
const POLL_MS = 700;
const MAX_WAIT_MS = 60 * 60 * 1000;
const SPAWN_WAIT_MS = 900 * 1000;

interface HubAnswer {
	question?: string;
	answer?: string;
}

async function postJson(path: string, body: object): Promise<any> {
	const response = await fetch(HUB_URL + path, {
		method: 'POST',
		headers: {'Content-Type': 'application/json'},
		body: JSON.stringify(body),
	});
	const data = await response.json().catch(() => ({}));
	if (!response.ok)
		throw new Error(data?.error || `Hub request failed (${response.status})`);
	return data;
}

async function getJson(path: string, params: Record<string, string> = {}): Promise<any> {
	const query = new URLSearchParams(Object.entries(params).filter(([, value]) => value)).toString();
	const response = await fetch(HUB_URL + path + (query ? `?${query}` : ''));
	const data = await response.json().catch(() => ({}));
	if (!response.ok)
		throw new Error(data?.error || `Hub request failed (${response.status})`);
	return data;
}

const identity = {session: SESSION, taskId: TASK};

function text(value: any) {
	return {ok: true, content: [{type: 'text' as const, text: JSON.stringify(value, null, 2)}]};
}

export default function (cmd: ModApi): void {
	if (!HUB_URL || !(SESSION || TASK)) return;
	cmd.hooks({appendSystemPrompt: () => DONE_INSTRUCTIONS + '\n\n' + SPAWN_INSTRUCTIONS});

	cmd.addTool({
		schema: {
			name: TOOL_NAME,
			description:
				'Ask the user a structured question with options. This is the Hub\'s ' +
				'question tool: the question appears in the conversation and the chosen ' +
				'answer comes back to you as the tool result.',
			input_schema: {
				type: 'object',
				properties: {
					questions: {
						type: 'array',
						description: 'One question, with two to nine options.',
						items: {
							type: 'object',
							properties: {
								question: {type: 'string'},
								header: {type: 'string', description: 'A short label, max 20 characters.'},
								options: {
									type: 'array',
									items: {
										type: 'object',
										properties: {
											label: {type: 'string'},
											description: {type: 'string'},
										},
										required: ['label'],
									},
								},
							},
							required: ['question', 'options'],
						},
					},
				},
				required: ['questions'],
			},
		},
		run: async ({input, signal}) => {
			const questions = Array.isArray((input as any)?.questions) ? (input as any).questions : [];
			let created: any;
			try {
				created = await postJson('/api/agent-prompts', {session: SESSION, taskId: TASK, questions});
			} catch (error) {
				return {
					ok: false,
					error:
						`The Hub could not host the question: ${String(error)}. Do not pick an ` +
						`option yourself; ask the question as plain text and stop.`,
				};
			}
			const deadline = Date.now() + MAX_WAIT_MS;
			while (Date.now() < deadline) {
				if (signal?.aborted)
					return {ok: false, error: 'The question was cancelled. Do not pick an option yourself.'};
				await new Promise(resolve => setTimeout(resolve, POLL_MS));
				let state: any;
				try {
					const response = await fetch(`${HUB_URL}/api/agent-prompts/${encodeURIComponent(created.id)}`);
					state = await response.json();
				} catch {
					continue;
				}
				if (state?.state === 'unknown')
					return {ok: false, error: 'The Hub no longer has this question open.'};
				if (state?.state === 'answered') {
					const answers: HubAnswer[] = Array.isArray(state.answers) ? state.answers : [];
					const text = answers
						.map(answer => `${answer.question} \u2192 ${answer.answer}`)
						.join('\n');
					return {ok: true, content: [{type: 'text', text: text || 'Answered.'}]};
				}
			}
			return {ok: false, error: 'No answer arrived in time. Do not pick an option yourself; ask again or stop.'};
		},
	});

	// The explicit completion declaration: the Hub treats this, not a turn ending or
	// the process exiting, as the task being done, so an idle turn never reads as
	// finished work the agent did not actually finish.
	cmd.addTool({
		schema: {
			name: DONE_TOOL_NAME,
		description:
				'Tell the Agent Hub that your work on this task is finished. Call this once as your final tool ' +
				'call after the requested work is genuinely complete, so the Hub can mark the task done. Provide a short ' +
				'summary of what you completed. Do not call it if the task is incomplete or you are waiting for input.',
			input_schema: {
				type: 'object',
				properties: {
					summary: {type: 'string', description: 'One line on what you completed.'},
				},
				required: [],
			},
		},
		run: async ({input}) => {
			const summary = typeof (input as any)?.summary === 'string' ? (input as any).summary : '';
			try {
				await postJson('/api/agent-done', {session: SESSION, taskId: TASK, summary});
			} catch (error) {
				return {ok: false, error: `The Hub did not record the completion: ${String(error)}.`};
			}
			return {ok: true, content: [{type: 'text', text: 'The Agent Hub has marked this task done.'}]};
		},
	});

	// Spawning: one agent starting another. The Hub owns validation, limits, and
	// the parent/child contract; this mod only forwards the request and its id.
	cmd.addTool({
		schema: {
			name: SPAWN_TOOL_NAME,
			description:
				'Create another Agent Hub agent: a headless task (`kind=task`, default) or a named ' +
				'terminal session (`kind=session`). Returns the child\'s taskId immediately. Every ' +
				'field except `prompt` and `requestId` is optional; agent, project, model, effort, and ' +
				'speed are inherited from you. Children are read-only unless you name an access level.',
			input_schema: {
				type: 'object',
				properties: {
					prompt: {type: 'string', description: 'What the child agent must do.'},
					requestId: {type: 'string', description: 'Any unique id for this spawn; retrying with it returns the same child.'},
					role: {type: 'string', enum: ['agent', 'subagent'], description: 'subagent (default) is nested under this conversation.'},
					kind: {type: 'string', enum: ['task', 'session'], description: 'task (default) is headless; session is an interactive terminal.'},
					agent: {type: 'string', enum: ['codex', 'agy', 'cmd', 'claude'], description: 'Runtime agent; defaults to yours.'},
					projectId: {type: 'string', description: 'Registered project id; defaults to yours.'},
					context: {type: 'string', description: 'Extra context prepended to the prompt.'},
					model: {type: 'string', description: 'Model id; defaults to yours.'},
					effort: {type: 'string', description: 'Reasoning effort; defaults to yours.'},
					speed: {type: 'string', enum: ['auto', 'default', 'fast'], description: 'Codex service tier only.'},
					access: {type: 'string', enum: ['read-only', 'plan', 'workspace-write', 'auto-accept', 'accept-edits'], description: 'read-only by default; writing needs an explicit level.'},
					name: {type: 'string', description: 'Session name for kind=session; "auto" (default) lets the Hub name it.'},
					files: {type: 'array', items: {type: 'string'}, description: 'Files to claim for the child.'},
					waitSeconds: {type: 'integer', description: 'Block up to this long for the child to finish; 0 (default) returns immediately.'},
				},
				required: ['prompt', 'requestId'],
			},
		},
		run: async ({input}) => {
			const body = {...(input as any), ...identity};
			try {
				return text(await postJson('/api/agent-spawn', body));
			} catch (error) {
				return {ok: false, error: `The Hub could not spawn the agent: ${String(error)}`};
			}
		},
	});

	cmd.addTool({
		schema: {
			name: STATUS_TOOL_NAME,
			description: 'Status and a bounded result for an agent you spawned.',
			input_schema: {
				type: 'object',
				properties: {taskId: {type: 'string', description: 'The spawned agent id.'}},
				required: ['taskId'],
			},
		},
		run: async ({input}) => {
			const taskId = String((input as any)?.taskId || '');
			if (!taskId) return {ok: false, error: 'A taskId is required.'};
			try {
				return text(await getJson(`/api/agent-spawn/${encodeURIComponent(taskId)}`, identity));
			} catch (error) {
				return {ok: false, error: `The Hub could not read that agent: ${String(error)}`};
			}
		},
	});

	cmd.addTool({
		schema: {
			name: WAIT_TOOL_NAME,
			description:
				'Wait until an agent you spawned finishes (or the timeout passes), then return its ' +
				'status and bounded result. Use this only when you need the result to continue.',
			input_schema: {
				type: 'object',
				properties: {
					taskId: {type: 'string', description: 'The spawned agent id.'},
					waitSeconds: {type: 'integer', description: 'Maximum wait; defaults to 900 and is capped at 900.'},
				},
				required: ['taskId'],
			},
		},
		run: async ({input, signal}) => {
			const taskId = String((input as any)?.taskId || '');
			if (!taskId) return {ok: false, error: 'A taskId is required.'};
			const requested = Number((input as any)?.waitSeconds);
			const seconds = Number.isFinite(requested) && requested > 0 ? requested : SPAWN_WAIT_MS / 1000;
			const deadline = Date.now() + Math.min(seconds, SPAWN_WAIT_MS / 1000) * 1000;
			while (true) {
				if (signal?.aborted) return {ok: false, error: 'The wait was cancelled.'};
				let payload: any;
				try {
					payload = await getJson(`/api/agent-spawn/${encodeURIComponent(taskId)}`, identity);
				} catch (error) {
					return {ok: false, error: `The Hub could not read that agent: ${String(error)}`};
				}
				if (payload?.done || Date.now() >= deadline) return text(payload);
				await new Promise(resolve => setTimeout(resolve, POLL_MS));
			}
		},
	});

	cmd.addTool({
		schema: {
			name: LIST_TOOL_NAME,
			description: 'List the agents you spawned, with their status and result summary.',
			input_schema: {type: 'object', properties: {}, required: []},
		},
		run: async () => {
			try {
				return text(await getJson('/api/agent-spawn', identity));
			} catch (error) {
				return {ok: false, error: `The Hub could not list spawned agents: ${String(error)}`};
			}
		},
	});

	// Hide the native tool from the model outright, so it never reaches the
	// headless auto-answer path (which silently takes the first, often
	// "(Recommended)", option). The block hook below is the fallback for a call
	// that slips through anyway - hiding is not a guarantee the schema is gone.
	cmd.hooks({
		onSessionStart: () => {
			try {
				const active = cmd.getActiveTools?.() ?? [];
				if (!active.includes(NATIVE_TOOL)) return;
				cmd.setActiveTools(active.filter(name => name !== NATIVE_TOOL));
			} catch {
				// The block hook still guards the native tool if the filter is unavailable.
			}
		},
	});

	cmd.hooks({
		beforeToolCall: ({toolName}) => {
			if (toolName !== NATIVE_TOOL) return undefined;
			return {
				block: true,
				additionalContext:
					`In the Agent Hub, ask with the ${TOOL_NAME} tool, not the native ` +
					`${NATIVE_TOOL}: the Hub renders the question in the conversation and ` +
					`returns the user's real answer. Never select an option on the user's ` +
					`behalf. If ${TOOL_NAME} is unavailable, ask the question as plain text ` +
					`and stop.`,
			};
		},
	});
}
