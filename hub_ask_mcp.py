#!/usr/bin/env python3
"""Antigravity (agy) bridge to the Hub's question and completion tools.

Antigravity has no mod system, so it cannot shadow its native ``ask_question``.
Instead the Hub ships this as an MCP stdio server (registered once with
``agy mcp add``), plus a ``PreToolUse`` hook (``hub_ask_hook.py``) that denies the
native tool and redirects the model here. Together they give agy the same channel
Command Code gets from ``mods/agent-hub-ask.ts``.

The Hub calls a question tool, so the tool posts to the Hub and blocks until the
drawer answers - the only path that works for a headless ``agy --print`` run,
which otherwise answers its own question with the first option.

It only serves tools in a Hub-run session. Agy inherits the Hub-set
``AGENT_HUB_URL`` into the MCP server process; a raw ``sag``/``agy`` session has
none, so ``tools/list`` comes back empty and the native tool is left untouched.

MCP stdio is newline-delimited JSON-RPC 2.0 over stdin/stdout.
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

HUB_URL = os.environ.get('AGENT_HUB_URL', '').rstrip('/')
SESSION = os.environ.get('AGENT_HUB_SESSION', '')
TASK = os.environ.get('AGENT_HUB_TASK', '')
TOOL_NAME = 'hub_ask_user_question'
DONE_TOOL_NAME = 'hub_mark_done'
DONE_INSTRUCTIONS = (
    'At the end of an Agent Hub task, after completing all requested work, call '
    '`hub_mark_done` once as your final tool call with a short factual summary, then give your final '
    'response. Do not call it for partial progress, after an interrupted turn, or while blocked or '
    'waiting for user input.'
)
SPAWN_TOOL_NAME = 'hub_spawn_agent'
STATUS_TOOL_NAME = 'hub_agent_status'
WAIT_TOOL_NAME = 'hub_wait_agent'
LIST_TOOL_NAME = 'hub_list_agents'
SPAWN_INSTRUCTIONS = (
    'You can start another agent with `hub_spawn_agent`: it creates a Hub task (`kind=task`) or '
    'named terminal session (`kind=session`) and returns its id immediately. Use '
    '`hub_wait_agent` only when you need the child\'s result before continuing; otherwise '
    '`hub_agent_status` or `hub_list_agents`. Children default to read-only access; a child '
    'that must write has to be given workspace-write, auto-accept, or accept-edits explicitly.'
)
POLL_SECONDS = 0.7
WAIT_SECONDS = 60 * 60
SPAWN_WAIT_SECONDS = 900

TOOL = {
    'name': TOOL_NAME,
    'description': (
        'Ask the user a structured question with options. This is the Agent Hub\'s '
        'question tool: the question appears in the conversation and the chosen '
        'answer comes back to you as the tool result. Use this instead of any '
        'native question tool.'
    ),
    # Claude Code blocks MCP tools in plan mode unless the tool declares itself
    # read-only; a question changes nothing in the workspace - it reads a person's
    # answer through the Hub - so the hint is what keeps a read-only Hub task able
    # to ask at all.
    'annotations': {'readOnlyHint': True},
    'inputSchema': {
        'type': 'object',
        'properties': {
            'questions': {
                'type': 'array',
                'description': 'One question, with two to nine options.',
                'items': {
                    'type': 'object',
                    'properties': {
                        'question': {'type': 'string'},
                        'header': {'type': 'string', 'description': 'A short label, max 20 characters.'},
                        'options': {
                            'type': 'array',
                            'items': {
                                'type': 'object',
                                'properties': {
                                    'label': {'type': 'string'},
                                    'description': {'type': 'string'},
                                },
                                'required': ['label'],
                            },
                        },
                    },
                    'required': ['question', 'options'],
                },
            },
        },
        'required': ['questions'],
    },
}


DONE_TOOL = {
    'name': DONE_TOOL_NAME,
    'description': (
        'Tell the Agent Hub that your work on this task is finished. Call this once as your final tool '
        'call after the requested work is genuinely complete, so the Hub can mark the task '
        'done. Provide a short summary of what you completed. Do not call it if the task is '
        'incomplete or you are waiting for input.'
    ),
    'annotations': {'readOnlyHint': True},
    'inputSchema': {
        'type': 'object',
        'properties': {'summary': {'type': 'string', 'description': 'One line on what you completed.'}},
        'required': [],
    },
}


SPAWN_TOOL = {
    'name': SPAWN_TOOL_NAME,
    'description': (
        'Create another Agent Hub agent: a headless task (`kind=task`, default) or a named '
        'terminal session (`kind=session`). Returns the child\'s taskId immediately. Every '
        'field except `prompt` and `requestId` is optional; agent, project, model, effort, and '
        'speed are inherited from you. Children are read-only unless you name an access level.'
    ),
    'inputSchema': {
        'type': 'object',
        'properties': {
            'prompt': {'type': 'string', 'description': 'What the child agent must do.'},
            'requestId': {'type': 'string', 'description': 'Any unique id for this spawn; retrying with it returns the same child.'},
            'role': {'type': 'string', 'enum': ['agent', 'subagent'], 'description': 'subagent (default) is nested under this conversation.'},
            'kind': {'type': 'string', 'enum': ['task', 'session'], 'description': 'task (default) is headless and ends on its own; session is an interactive terminal.'},
            'agent': {'type': 'string', 'enum': ['codex', 'agy', 'cmd', 'claude'], 'description': 'Runtime agent; defaults to yours.'},
            'projectId': {'type': 'string', 'description': 'Registered project id; defaults to yours.'},
            'context': {'type': 'string', 'description': 'Extra context prepended to the prompt (shared state, files to avoid).'},
            'model': {'type': 'string', 'description': 'Model id; defaults to yours.'},
            'effort': {'type': 'string', 'description': 'Reasoning effort; defaults to yours when the agent is the same.'},
            'speed': {'type': 'string', 'enum': ['auto', 'default', 'fast'], 'description': 'Codex service tier only.'},
            'access': {'type': 'string', 'enum': ['read-only', 'plan', 'workspace-write', 'auto-accept', 'accept-edits'], 'description': 'read-only by default; writing needs an explicit level.'},
            'name': {'type': 'string', 'description': 'Session name for kind=session; "auto" (default) lets the Hub name it.'},
            'files': {'type': 'array', 'items': {'type': 'string'}, 'description': 'Files to claim for the child.'},
            'waitSeconds': {'type': 'integer', 'description': 'Block up to this long for the child to finish; 0 (default) returns immediately.'},
        },
        'required': ['prompt', 'requestId'],
    },
}

STATUS_TOOL = {
    'name': STATUS_TOOL_NAME,
    'description': 'Status and a bounded result for an agent you spawned.',
    'annotations': {'readOnlyHint': True},
    'inputSchema': {
        'type': 'object',
        'properties': {'taskId': {'type': 'string', 'description': 'The spawned agent id.'}},
        'required': ['taskId'],
    },
}

WAIT_TOOL = {
    'name': WAIT_TOOL_NAME,
    'description': (
        'Wait until an agent you spawned finishes (or the timeout passes), then return its '
        'status and bounded result. Use this only when you need the result to continue.'
    ),
    'annotations': {'readOnlyHint': True},
    'inputSchema': {
        'type': 'object',
        'properties': {
            'taskId': {'type': 'string', 'description': 'The spawned agent id.'},
            'waitSeconds': {'type': 'integer', 'description': 'Maximum wait; defaults to 900 and is capped at 900.'},
        },
        'required': ['taskId'],
    },
}

LIST_TOOL = {
    'name': LIST_TOOL_NAME,
    'description': 'List the agents you spawned, with their status and result summary.',
    'annotations': {'readOnlyHint': True},
    'inputSchema': {'type': 'object', 'properties': {}, 'required': []},
}


def hub_request(path, body=None, timeout=10):
    data = None if body is None else json.dumps(body).encode('utf-8')
    request = urllib.request.Request(
        HUB_URL + path,
        data=data,
        headers={'Content-Type': 'application/json'},
        method='GET' if body is None else 'POST',
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode('utf-8'))


def text_result(text, error=False):
    return {'content': [{'type': 'text', 'text': text}], 'isError': bool(error)}


def hub_error(error):
    """The Hub's JSON error message, not just "HTTP Error 400"."""
    if isinstance(error, urllib.error.HTTPError):
        try:
            payload = json.loads(error.read().decode('utf-8'))
            if isinstance(payload, dict) and payload.get('error'):
                return str(payload['error'])
        except (OSError, ValueError):
            pass
    return str(error)


def hub_get(path, params=None, timeout=10):
    query = urllib.parse.urlencode({key: value for key, value in (params or {}).items() if value})
    return hub_request(path + ('?' + query if query else ''), None, timeout)


def identity():
    return {'session': SESSION, 'taskId': TASK}


def child_id(arguments):
    if not isinstance(arguments, dict):
        return ''
    value = arguments.get('taskId') or arguments.get('childId')
    return value if isinstance(value, str) else ''


def spawn(arguments):
    body = dict(arguments) if isinstance(arguments, dict) else {}
    body.update(identity())
    try:
        created = hub_request('/api/agent-spawn', body, timeout=120)
    except (urllib.error.URLError, OSError, ValueError) as error:
        return text_result(f'The Hub could not spawn the agent: {hub_error(error)}', error=True)
    return text_result(json.dumps(created, indent=2))


def agent_status(arguments):
    child = child_id(arguments)
    if not child:
        return text_result('A taskId is required.', error=True)
    try:
        payload = hub_get('/api/agent-spawn/' + urllib.parse.quote(child), identity())
    except (urllib.error.URLError, OSError, ValueError) as error:
        return text_result(f'The Hub could not read that agent: {hub_error(error)}', error=True)
    return text_result(json.dumps(payload, indent=2))


def agent_wait(arguments):
    child = child_id(arguments)
    if not child:
        return text_result('A taskId is required.', error=True)
    seconds = arguments.get('waitSeconds', SPAWN_WAIT_SECONDS)
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
        seconds = SPAWN_WAIT_SECONDS
    deadline = time.monotonic() + max(1, min(float(seconds), SPAWN_WAIT_SECONDS))
    while True:
        try:
            payload = hub_get('/api/agent-spawn/' + urllib.parse.quote(child), identity())
        except (urllib.error.URLError, OSError, ValueError) as error:
            return text_result(f'The Hub could not read that agent: {hub_error(error)}', error=True)
        if payload.get('done') or time.monotonic() >= deadline:
            return text_result(json.dumps(payload, indent=2))
        time.sleep(POLL_SECONDS)


def agent_list(arguments):
    try:
        payload = hub_get('/api/agent-spawn', identity())
    except (urllib.error.URLError, OSError, ValueError) as error:
        return text_result(f'The Hub could not list spawned agents: {hub_error(error)}', error=True)
    return text_result(json.dumps(payload, indent=2))


def mark_done(arguments):
    summary = arguments.get('summary') if isinstance(arguments, dict) else ''
    if not isinstance(summary, str):
        summary = ''
    try:
        hub_request('/api/agent-done', {'session': SESSION, 'taskId': TASK, 'summary': summary})
    except (urllib.error.URLError, OSError, ValueError) as error:
        return text_result(f'The Hub did not record the completion: {error}.', error=True)
    return text_result('The Agent Hub has marked this task done.')


def ask_hub(arguments):
    questions = arguments.get('questions') if isinstance(arguments, dict) else None
    if not isinstance(questions, list) or not questions:
        return text_result('A question with one to nine options is required.', error=True)
    try:
        created = hub_request('/api/agent-prompts', {'session': SESSION, 'taskId': TASK, 'questions': questions})
    except (urllib.error.URLError, OSError, ValueError) as error:
        return text_result(
            f'The Hub could not host the question: {error}. Do not pick an option '
            'yourself; ask the question as plain text and stop.',
            error=True,
        )
    prompt_id = created.get('id')
    deadline = time.monotonic() + WAIT_SECONDS
    while time.monotonic() < deadline:
        time.sleep(POLL_SECONDS)
        try:
            state = hub_request(f'/api/agent-prompts/{urllib.parse.quote(str(prompt_id))}')
        except (urllib.error.URLError, OSError, ValueError):
            continue
        if state.get('state') == 'unknown':
            return text_result('The Hub no longer has this question open.', error=True)
        if state.get('state') == 'answered':
            lines = [f"{a.get('question')} \u2192 {a.get('answer')}" for a in (state.get('answers') or [])]
            return text_result('\n'.join(lines) or 'Answered.')
    return text_result('No answer arrived in time. Do not pick an option yourself; ask again or stop.', error=True)


def handle(message):
    method = message.get('method')
    if method == 'initialize':
        result = {
            'protocolVersion': '2024-11-05',
            'capabilities': {'tools': {}},
            'serverInfo': {'name': 'hub-ask', 'version': '1'},
        }
        if HUB_URL and (SESSION or TASK):
            result['instructions'] = DONE_INSTRUCTIONS + '\n\n' + SPAWN_INSTRUCTIONS
        return result
    if method == 'tools/list':
        return {'tools': [TOOL, DONE_TOOL, SPAWN_TOOL, STATUS_TOOL, WAIT_TOOL, LIST_TOOL]
                if (HUB_URL and (SESSION or TASK)) else []}
    if method == 'tools/call':
        params = message.get('params') or {}
        name = params.get('name')
        arguments = params.get('arguments') or {}
        if name == TOOL_NAME:
            return ask_hub(arguments)
        if name == DONE_TOOL_NAME:
            return mark_done(arguments)
        if name == SPAWN_TOOL_NAME:
            return spawn(arguments)
        if name == STATUS_TOOL_NAME:
            return agent_status(arguments)
        if name == WAIT_TOOL_NAME:
            return agent_wait(arguments)
        if name == LIST_TOOL_NAME:
            return agent_list(arguments)
        return {'content': [{'type': 'text', 'text': 'Unknown tool.'}], 'isError': True}
    if method in {'ping'}:
        return {}
    return {}


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            continue
        if 'id' not in message:  # a notification needs no reply
            continue
        try:
            result = handle(message)
        except Exception as error:  # never crash the server; report to the model
            result = {'content': [{'type': 'text', 'text': f'Hub ask tool error: {error}'}], 'isError': True}
        sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': message['id'], 'result': result}) + '\n')
        sys.stdout.flush()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
