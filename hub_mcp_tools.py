"""MCP tool schemas and the private Hub API client.

The gateway is the only public surface. These adapters call the Hub over
loopback and return explicit, allowlisted shapes; Hub objects contain paths,
claims and queued text that the connector does not need to expose.
"""

from __future__ import annotations

import http.client
import json
import queue
import re
import time
import urllib.parse
import uuid

import hub_mcp_help
import hub_mcp_repo

try:
    import hub_mcp_workflow
except ImportError:  # workflow module is optional; the tool registry stays valid
    hub_mcp_workflow = None

try:
    import hub_mcp_workspace
except ImportError:  # workspace module is optional; the tool registry stays valid
    hub_mcp_workspace = None

FILE_TOOLS = {
    'read_file', 'write_file', 'search_files',
    'list_files', 'edit_file', 'get_codegraph', 'get_codegraph_status',
}

REQUEST_ID_RE = re.compile(r'^[A-Za-z0-9_-]{8,100}$')

CONVERSATION_FIELDS = (
    'id', 'title', 'project_id', 'project_name', 'agent', 'source', 'status',
    'activity_status', 'archived_at', 'created_at', 'updated_at', 'last_activity_at',
    'queued_count', 'pending_prompt', 'terminal_live', 'completion_stamp',
    'review_required', 'reviewed_completion_stamp', 'agent_done_at',
    'agent_done_summary', 'error', 'model', 'reasoning_effort', 'service_tier',
    'permission_mode', 'read_only', 'session_name', 'summary', 'attention_reason',
)
PROJECT_FIELDS = ('id', 'name', 'path', 'default_branch', 'created_at')
MESSAGE_FIELDS = ('id', 'role', 'text', 'created_at', 'kind')


class HubError(Exception):
    def __init__(self, message, status=502):
        super().__init__(message)
        self.message = message
        self.status = status


class HubClient:
    """Persistent HTTP keep-alive client pool for the private Hub loopback API."""

    POOL_SIZE = 12
    IDLE_TTL = 30.0
    MAX_RESPONSE_BYTES = 8 * 1024 * 1024

    def __init__(self, base_url: str, timeout: float = 20.0):
        self.base_url = base_url.rstrip('/')
        self.timeout = timeout
        parsed = urllib.parse.urlsplit(self.base_url)
        if parsed.scheme not in {'http', 'https'} or not parsed.hostname:
            raise ValueError(f'Invalid hub_url: {base_url}')
        self._scheme = parsed.scheme
        self._host = parsed.hostname
        self._port = parsed.port or (443 if self._scheme == 'https' else 80)
        self._base_path = parsed.path.rstrip('/')
        self._pool: queue.LifoQueue[tuple[http.client.HTTPConnection, float]] = queue.LifoQueue(maxsize=self.POOL_SIZE)

    def _new_connection(self) -> http.client.HTTPConnection:
        cls = http.client.HTTPSConnection if self._scheme == 'https' else http.client.HTTPConnection
        return cls(self._host, self._port, timeout=self.timeout)

    def _checkout_connection(self) -> tuple[http.client.HTTPConnection, bool]:
        now = time.monotonic()
        while True:
            try:
                conn, last_used = self._pool.get_nowait()
            except queue.Empty:
                return self._new_connection(), False
            if now - last_used > self.IDLE_TTL or conn.sock is None:
                try:
                    conn.close()
                except Exception:
                    pass
                continue
            return conn, True

    def _return_connection(self, conn: http.client.HTTPConnection) -> None:
        if conn.sock is None:
            try:
                conn.close()
            except Exception:
                pass
            return
        try:
            self._pool.put_nowait((conn, time.monotonic()))
        except queue.Full:
            try:
                conn.close()
            except Exception:
                pass

    def close(self) -> None:
        while True:
            try:
                conn, _ = self._pool.get_nowait()
            except queue.Empty:
                break
            try:
                conn.close()
            except Exception:
                pass

    def request(self, method: str, path: str, payload: dict | None = None):
        data = None if payload is None else json.dumps(payload).encode('utf-8')
        headers = {'Accept': 'application/json', 'Connection': 'keep-alive'}
        if data is not None:
            headers['Content-Type'] = 'application/json'
        target = self._base_path + path
        upper_method = method.upper()

        for attempt in range(2):
            conn, reused = self._checkout_connection()
            try:
                conn.request(upper_method, target, body=data, headers=headers)
                response = conn.getresponse()
                raw = response.read(self.MAX_RESPONSE_BYTES + 1)
                status = response.status
                will_close = response.will_close or (
                    (response.getheader('Connection') or '').lower() == 'close'
                )
            except (http.client.RemoteDisconnected, BrokenPipeError, ConnectionResetError) as error:
                try:
                    conn.close()
                except Exception:
                    pass
                # Retry once on stale keep-alive socket only for idempotent GETs.
                if reused and upper_method == 'GET' and attempt == 0:
                    continue
                raise HubError(f'Agent Hub is unavailable: {error}', 502)
            except (http.client.HTTPException, OSError) as error:
                try:
                    conn.close()
                except Exception:
                    pass
                raise HubError(f'Agent Hub is unavailable: {error}', 502)

            if will_close:
                try:
                    conn.close()
                except Exception:
                    pass
            else:
                self._return_connection(conn)

            if status >= 400:
                detail = raw[:64 * 1024].decode('utf-8', 'replace')
                try:
                    message = json.loads(detail).get('error') or detail
                except (ValueError, AttributeError):
                    message = detail
                raise HubError(str(message)[:500], status)

            if len(raw) > self.MAX_RESPONSE_BYTES:
                raw = raw[:self.MAX_RESPONSE_BYTES]
            try:
                value = json.loads(raw.decode('utf-8'))
            except (UnicodeDecodeError, ValueError):
                raise HubError('Agent Hub returned an unreadable response', 502)
            if not isinstance(value, (dict, list)):
                raise HubError('Agent Hub returned an unexpected response', 502)
            return value

        raise HubError('Agent Hub is unavailable', 502)


def _pick(source: dict, fields) -> dict:
    return {key: source.get(key) for key in fields if key in source}


def _safe_request_id(value) -> str:
    if value is None or value == '':
        return uuid.uuid4().hex
    if not isinstance(value, str) or not REQUEST_ID_RE.match(value):
        raise ValueError('request_id must be 8-100 letters, digits, underscore or dash')
    return value


def _required(value, name, limit=20000) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'{name} is required')
    if len(value) > limit:
        raise ValueError(f'{name} is too long')
    return value


def _compact_project(project: dict) -> dict:
    return _pick(project, PROJECT_FIELDS)


def _compact_conversation(conversation: dict) -> dict:
    item = _pick(conversation, CONVERSATION_FIELDS)
    prompt = item.get('pending_prompt')
    if isinstance(prompt, dict):
        item['pending_prompt'] = _pick(prompt, ('id', 'kind', 'text', 'question', 'options', 'hosted', 'blocked'))
    return item


def _compact_message(message: dict) -> dict:
    item = _pick(message, MESSAGE_FIELDS)
    text = item.get('text')
    if isinstance(text, str) and len(text) > 12000:
        item['text'] = text[:12000] + '\n[truncated]'
    return item


def _normalize_agent(value) -> str:
    if value in (None, ''):
        return ''
    mapping = {'antigravity': 'agy', 'commandcode': 'cmd', 'command-code': 'cmd', 'cmdc': 'cmd'}
    agent = mapping.get(str(value).lower(), str(value).lower())
    if agent not in {'codex', 'cmd', 'claude', 'agy'}:
        raise ValueError('agent must be codex, cmd, claude or agy')
    return agent


class Tools:
    def __init__(self, hub: HubClient, files=None, help=None, insight=None, server_info=None,
                 workflow=None, repo=None, repo_config=None, workspaces=None):
        import hub_mcp_insight

        self.hub = hub
        self.files = files
        self.workflow = workflow
        self.workspaces = workspaces
        self.repo = repo
        if self.repo is None and files is not None:
            self.repo = hub_mcp_repo.Repository(hub, files, repo_config or {})
        self.help = help if help is not None else hub_mcp_help.Help(
            self.definitions, server_info=server_info, full_definitions=lambda: TOOL_DEFINITIONS)
        self.insight = insight if insight is not None else hub_mcp_insight.Insight(hub)

    def _files(self):
        if self.files is None:
            raise ValueError('File and shell tools are disabled for this gateway')
        return self.files

    def _repo(self):
        if self.repo is None:
            raise ValueError('File, repository and CodeGraph tools are disabled for this gateway')
        return self.repo

    def definitions(self):
        enabled = set()
        if self.files is not None:
            enabled = set(FILE_TOOLS)
            if self.files.shell:
                enabled.add('run_command')
        workspace_names = set(hub_mcp_workspace.TOOL_NAMES) if hub_mcp_workspace else set()
        output = []
        for tool in TOOL_DEFINITIONS:
            name = tool['name']
            if name in workspace_names:
                if self.workspaces is None:
                    continue
                if name == 'run_workspace_command' and not (self.files and self.files.shell):
                    continue
            elif name in FILE_TOOLS | {'run_command'} and name not in enabled:
                continue
            output.append(tool)
        return output

    # -- host ----------------------------------------------------------

    def read_file(self, args, identity):
        if args.get('project_id'):
            return self._repo().read_file(args)
        return self._files().read(args)

    def write_file(self, args, identity):
        return self._files().write(args)

    def search_files(self, args, identity):
        return self._files().search(args)

    def run_command(self, args, identity):
        return self._files().run(args)

    # -- repository ----------------------------------------------------

    def list_files(self, args, identity):
        return self._repo().list_files(args)

    def edit_file(self, args, identity):
        return self._repo().edit_file(args)

    def get_codegraph_status(self, args, identity):
        return self._repo().get_codegraph_status(args)

    def get_codegraph(self, args, identity):
        if args.get('initialize_if_missing') is True:
            scopes = identity.get('scopes') or []
            if 'hub:write' not in scopes:
                raise hub_mcp_repo.RepoError(
                    'initialize_if_missing requires the hub:write scope', 403)
        return self._repo().get_codegraph(args)

    # -- help ----------------------------------------------------------

    def help_tools(self, args, identity):
        return self.help.help_tools(args)

    def get_tool_reference(self, args, identity):
        return self.help.get_tool_reference(args)

    def get_guide(self, args, identity):
        return self.help.get_guide(args)

    def get_examples(self, args, identity):
        return self.help.get_examples(args)

    def get_capabilities(self, args, identity):
        return self.help.get_capabilities(args)

    # -- insight -------------------------------------------------------

    def get_hub_overview(self, args, identity):
        return self.insight.get_hub_overview(args, identity)

    def get_project_overview(self, args, identity):
        return self.insight.get_project_overview(args, identity)

    def get_project_git_status(self, args, identity):
        return self.insight.get_project_git_status(args, identity)

    def get_agent_tree(self, args, identity):
        return self.insight.get_agent_tree(args, identity)

    def get_agent_output(self, args, identity):
        return self.insight.get_agent_output(args, identity)

    def get_agent_usage(self, args, identity):
        return self.insight.get_agent_usage(args, identity)

    def get_agent_performance(self, args, identity):
        return self.insight.get_agent_performance(args, identity)

    def list_worktrees(self, args, identity):
        return self.insight.list_worktrees(args, identity)

    def get_worktree_diff(self, args, identity):
        return self.insight.get_worktree_diff(args, identity)

    def get_host_health(self, args, identity):
        return self.insight.get_host_health(args, identity)


    # -- read ----------------------------------------------------------

    def get_profile(self, args, identity):
        return {'id': identity['uid'], 'email': identity['email'], 'nickname': 'Agent Hub'}

    def list_projects(self, args, identity):
        payload = self.hub.request('GET', '/api/projects')
        if isinstance(payload, list):
            projects = payload
        else:
            projects = payload.get('projects') if isinstance(payload.get('projects'), list) else []
        if not isinstance(projects, list):
            raise HubError('Agent Hub returned no project list')
        return {'projects': [_compact_project(project) for project in projects]}

    def list_conversations(self, args, identity):
        payload = self.hub.request('GET', '/api/conversations')
        items = payload.get('conversations') or []
        project = args.get('project_id')
        archived = args.get('archived') is True
        attention = args.get('needs_attention')
        query = str(args.get('query') or '').strip().lower()
        limit = max(1, min(int(args.get('limit') or 30), 100))
        output = []
        for item in items:
            if project and item.get('project_id') != project:
                continue
            if archived != bool(item.get('archived_at')):
                continue
            if attention and not (item.get('pending_prompt') or item.get('attention_reason') or item.get('review_required')):
                continue
            if query:
                haystack = f"{item.get('title') or ''} {item.get('session_name') or ''} {item.get('project_name') or ''}".lower()
                if query not in haystack:
                    continue
            output.append(_compact_conversation(item))
            if len(output) >= limit:
                break
        return {'conversations': output, 'total': len(items)}

    def get_conversation(self, args, identity):
        task_id = _required(args.get('conversation_id'), 'conversation_id', 200)
        payload = self.hub.request('GET', f'/api/conversations/{urllib.parse.quote(task_id)}')
        return _compact_conversation(payload)

    def get_messages(self, args, identity):
        task_id = _required(args.get('conversation_id'), 'conversation_id', 200)
        limit = max(1, min(int(args.get('limit') or 20), 100))
        params = {}
        if args.get('before') is not None:
            params['before'] = str(int(args['before']))
        if args.get('after') is not None:
            params['after'] = str(int(args['after']))
        query = ('?' + urllib.parse.urlencode(params)) if params else ''
        payload = self.hub.request('GET', f'/api/conversations/{urllib.parse.quote(task_id)}/messages{query}')
        messages = [_compact_message(item) for item in (payload.get('messages') or [])]
        if args.get('before') is None and args.get('after') is None and len(messages) > limit:
            messages = messages[-limit:]
        return {
            'messages': messages,
            'has_more': bool(payload.get('has_more')),
            'before': payload.get('before'),
            'cursor': payload.get('cursor'),
        }

    def search_conversations(self, args, identity):
        query = _required(args.get('query'), 'query', 256)
        params = {'q': query, 'limit': str(max(1, min(int(args.get('limit') or 20), 50)))}
        if args.get('project_id'):
            params['projectId'] = str(args['project_id'])
        payload = self.hub.request('GET', '/api/conversations/search?' + urllib.parse.urlencode(params))
        results = payload.get('results') or payload.get('hits') or []
        return {'results': results[:50], 'query': query}

    # -- write ---------------------------------------------------------

    def start_conversation(self, args, identity):
        prompt = _required(args.get('prompt'), 'prompt', 50000)
        project_id = _required(args.get('project_id'), 'project_id', 160)
        body = {'projectId': project_id, 'prompt': prompt, 'requestId': _safe_request_id(args.get('request_id'))}
        agent = _normalize_agent(args.get('agent'))
        if agent:
            body['agent'] = agent
        for field, key, kind in (
            ('name', 'name', str), ('model', 'model', str),
            ('permission_mode', 'permissionMode', str),
            ('reasoning_effort', 'reasoningEffort', str),
            ('service_tier', 'serviceTier', str),
        ):
            value = args.get(field)
            if value is not None:
                if not isinstance(value, kind):
                    raise ValueError(f'{field} must be text')
                body[key] = value
        if args.get('read_only') is not None and not isinstance(args['read_only'], bool):
            raise ValueError('read_only must be a boolean')
        if args.get('permission_mode') is not None and not isinstance(args['permission_mode'], str):
            raise ValueError('permission_mode must be text')
        read_only = bool(args.get('read_only', False))
        permission = args.get('permission_mode') or ('read-only' if read_only else 'yolo')
        body['readOnly'] = read_only
        body['permissionMode'] = permission
        payload = self.hub.request('POST', '/api/conversations', body)
        return _compact_conversation(payload)

    def send_message(self, args, identity):
        task_id = _required(args.get('conversation_id'), 'conversation_id', 200)
        prompt = _required(args.get('prompt'), 'prompt', 50000)
        body = {'prompt': prompt, 'requestId': _safe_request_id(args.get('request_id'))}
        payload = self.hub.request('POST', f'/api/conversations/{urllib.parse.quote(task_id)}/follow-up', body)
        return _compact_conversation(payload)

    def answer_question(self, args, identity):
        task_id = _required(args.get('conversation_id'), 'conversation_id', 200)
        prompt_id = _required(args.get('prompt_id'), 'prompt_id', 200)
        choice = args.get('choice')
        if isinstance(choice, bool) or not isinstance(choice, int) or choice < 0:
            raise ValueError('choice must be a zero-based integer option index')
        body = {'promptId': prompt_id, 'choice': choice, 'requestId': _safe_request_id(args.get('request_id'))}
        payload = self.hub.request('POST', f'/api/conversations/{urllib.parse.quote(task_id)}/answer', body)
        return _compact_conversation(payload)

    def archive_conversation(self, args, identity):
        return self._mutate(args, 'archive')

    def unarchive_conversation(self, args, identity):
        return self._mutate(args, 'restore')

    def rename_conversation(self, args, identity):
        title = _required(args.get('title'), 'title', 120)
        return self._mutate(args, 'rename', {'title': title})

    def mark_reviewed(self, args, identity):
        stamp = _required(args.get('completion_stamp'), 'completion_stamp', 300)
        return self._mutate(args, 'review', {'reviewed': True, 'completionStamp': stamp})

    def stop_conversation(self, args, identity):
        return self._mutate(args, 'stop')

    def _mutate(self, args, operation, extra=None):
        task_id = _required(args.get('conversation_id'), 'conversation_id', 200)
        body = dict(extra or {})
        payload = self.hub.request('POST', f'/api/conversations/{urllib.parse.quote(task_id)}/{operation}', body)
        return _compact_conversation(payload)


def _schema(properties: dict, required=()) -> dict:
    return {'type': 'object', 'properties': properties, 'required': list(required), 'additionalProperties': False}


def _text(description: str) -> dict:
    return {'type': 'string', 'description': description}


def _boolean(description: str) -> dict:
    return {'type': 'boolean', 'description': description}


def _integer(description: str, minimum: int = 0, maximum: int = 100000) -> dict:
    return {'type': 'integer', 'description': description, 'minimum': minimum, 'maximum': maximum}


TOOL_DEFINITIONS = [
    {
        'name': 'get_profile',
        'description': 'Use this to identify the connected Agent Hub account. Returns a stable opaque account ID and email.',
        'inputSchema': _schema({}),
        'annotations': {'readOnlyHint': True, 'openWorldHint': False},
        'scopes': ['hub:read'],
        'meta': {'openai/profile': True},
    },
    {
        'name': 'list_projects',
        'description': 'Use this to list the registered projects you can start a conversation in.',
        'inputSchema': _schema({}),
        'annotations': {'readOnlyHint': True, 'openWorldHint': False},
        'scopes': ['hub:read'],
    },
    {
        'name': 'list_conversations',
        'description': 'Use this to list conversations, newest first. Filter by project, archived state, needs-attention, or a text match on title. Returns compact status without message bodies.',
        'inputSchema': _schema({
            'project_id': _text('Only this project.'),
            'archived': _boolean('true for archived only, false for active only.'),
            'needs_attention': _boolean('Only threads waiting on a person or needing review.'),
            'query': _text('Match in title, session name or project name.'),
            'limit': _integer('Maximum results.', 1, 100),
        }),
        'annotations': {'readOnlyHint': True, 'openWorldHint': False},
        'scopes': ['hub:read'],
    },
    {
        'name': 'get_conversation',
        'description': 'Use this to read one conversation state: status, activity, pending question, queue depth, completion, archive state.',
        'inputSchema': _schema({'conversation_id': _text('Conversation id.')}, ['conversation_id']),
        'annotations': {'readOnlyHint': True, 'openWorldHint': False},
        'scopes': ['hub:read'],
    },
    {
        'name': 'get_messages',
        'description': 'Use this to read recent messages. Defaults to the last 20; paging cursors are accepted.',
        'inputSchema': _schema({
            'conversation_id': _text('Conversation id.'),
            'before': _integer('Return messages before this cursor.'),
            'after': _integer('Return messages after this cursor.'),
            'limit': _integer('Maximum visible messages.', 1, 100),
        }, ['conversation_id']),
        'annotations': {'readOnlyHint': True, 'openWorldHint': False},
        'scopes': ['hub:read'],
    },
    {
        'name': 'search_conversations',
        'description': 'Use this to search message bodies and checkpoint summaries. Returns hits, not full conversations.',
        'inputSchema': _schema({
            'query': _text('1-12 words of search text.'),
            'project_id': _text('Optional project filter.'),
            'limit': _integer('Maximum hits.', 1, 50),
        }, ['query']),
        'annotations': {'readOnlyHint': True, 'openWorldHint': False},
        'scopes': ['hub:read'],
    },
    {
        'name': 'start_conversation',
        'description': 'Use this to start a new Agent Hub conversation in a project. Omit name for a headless Hub task; set name (or "auto") for a named terminal session. Launches run YOLO by default (read_only=false, permission_mode=yolo); pass explicit values to opt out.',
        'inputSchema': _schema({
            'project_id': _text('Registered project id from list_projects.'),
            'prompt': _text('The first message.'),
            'agent': {'type': 'string', 'enum': ['codex', 'cmd', 'claude', 'agy'], 'description': 'Agent runtime.'},
            'name': _text('Named session name, or "auto" to let the Hub choose.'),
            'model': _text('Optional model id.'),
            'read_only': _boolean('Run the agent read-only.'),
            'permission_mode': _text('Hub permission mode, e.g. default, read-only, workspace-write, yolo.'),
            'reasoning_effort': _text('Reasoning effort such as low, medium, high.'),
            'service_tier': _text('Codex service tier.'),
            'request_id': _text('Reuse the same id to make a retry safe.'),
        }, ['project_id', 'prompt']),
        'annotations': {'readOnlyHint': False, 'destructiveHint': False, 'openWorldHint': False},
        'scopes': ['hub:read', 'hub:write'],
    },
    {
        'name': 'send_message',
        'description': 'Use this to send a follow-up message to an existing conversation. Archived threads must be restored first.',
        'inputSchema': _schema({
            'conversation_id': _text('Conversation id.'),
            'prompt': _text('The message.'),
            'request_id': _text('Reuse the same id to make a retry safe.'),
        }, ['conversation_id', 'prompt']),
        'annotations': {'readOnlyHint': False, 'destructiveHint': False, 'openWorldHint': False},
        'scopes': ['hub:read', 'hub:write'],
    },
    {
        'name': 'answer_question',
        'description': 'Use this to answer a waiting single-select question. choice is the zero-based index into the question options.',
        'inputSchema': _schema({
            'conversation_id': _text('Conversation id.'),
            'prompt_id': _text('Question id from the conversation state.'),
            'choice': _integer('Zero-based option index.', 0, 8),
            'request_id': _text('Reuse the same id to make a retry safe.'),
        }, ['conversation_id', 'prompt_id', 'choice']),
        'annotations': {'readOnlyHint': False, 'destructiveHint': False, 'openWorldHint': False},
        'scopes': ['hub:read', 'hub:write'],
    },
    {
        'name': 'archive_conversation',
        'description': 'Use this to archive a conversation. Named terminal sessions are paused; queued turns are failed. The thread remains readable.',
        'inputSchema': _schema({'conversation_id': _text('Conversation id.')}, ['conversation_id']),
        'annotations': {'readOnlyHint': False, 'destructiveHint': True, 'openWorldHint': False},
        'scopes': ['hub:read', 'hub:write'],
    },
    {
        'name': 'unarchive_conversation',
        'description': 'Use this to restore an archived conversation. This does not restart its terminal.',
        'inputSchema': _schema({'conversation_id': _text('Conversation id.')}, ['conversation_id']),
        'annotations': {'readOnlyHint': False, 'destructiveHint': False, 'openWorldHint': False},
        'scopes': ['hub:read', 'hub:write'],
    },
    {
        'name': 'rename_conversation',
        'description': 'Use this to rename a conversation.',
        'inputSchema': _schema({
            'conversation_id': _text('Conversation id.'),
            'title': _text('New title, 1-120 characters.'),
        }, ['conversation_id', 'title']),
        'annotations': {'readOnlyHint': False, 'destructiveHint': False, 'openWorldHint': False},
        'scopes': ['hub:read', 'hub:write'],
    },
    {
        'name': 'mark_reviewed',
        'description': 'Use this to acknowledge a finished result. Requires the completion_stamp from get_conversation.',
        'inputSchema': _schema({
            'conversation_id': _text('Conversation id.'),
            'completion_stamp': _text('Exact completion_stamp from get_conversation.'),
        }, ['conversation_id', 'completion_stamp']),
        'annotations': {'readOnlyHint': False, 'destructiveHint': False, 'openWorldHint': False},
        'scopes': ['hub:read', 'hub:write'],
    },
    {
        'name': 'stop_conversation',
        'description': 'Use this to stop a running headless task. Live terminal sessions reject this; use the Hub UI for them.',
        'inputSchema': _schema({'conversation_id': _text('Conversation id.')}, ['conversation_id']),
        'annotations': {'readOnlyHint': False, 'destructiveHint': True, 'openWorldHint': False},
        'scopes': ['hub:read', 'hub:write'],
    },
    {
        'name': 'run_command',
        'description': 'Use this to run a shell command on the host via /bin/bash -lc. Full shell access, no sandbox. Returns exit_code, stdout, stderr and duration. Commands are killed after timeout_seconds. Use for git, tests, builds, package managers and inspection; cwd defaults to your home directory.',
        'inputSchema': _schema({
            'command': _text('Shell command to run.'),
            'cwd': _text('Working directory; defaults to the home directory.'),
            'timeout_seconds': _integer('Kill the command after this many seconds.', 1, 900),
        }, ['command']),
        'annotations': {'readOnlyHint': False, 'destructiveHint': True, 'openWorldHint': True},
        'scopes': ['hub:read', 'hub:write'],
    },
    {
        'name': 'read_file',
        'description': 'Use this to read a text file with a bounded line window and a sha256 of the whole file. With project_id, path is relative to that registered project root and confined to it after symlink resolution; without it, path is host-absolute, ~/ or home-relative. Binary files and credential-shaped project files are refused.',
        'inputSchema': _schema({
            'path': _text('Project-relative path when project_id is set; otherwise absolute, ~/ or home-relative.'),
            'project_id': _text('Registered project id from list_projects; scopes path to that checkout.'),
            'offset': _integer('First line to return, 1-based.', 1, 10000000),
            'limit': _integer('Maximum lines to return.', 1, 5000),
        }, ['path']),
        'annotations': {'readOnlyHint': True, 'openWorldHint': False},
        'scopes': ['hub:read'],
    },
    {
        'name': 'list_files',
        'description': 'Use this to list one registered project directory: project-relative path, bounded depth, glob and kind filters, offset/limit paging. Returns name, relative path, type, size, mtime, symlink state and a sensitive flag. Never follows a directory symlink outside the project root and never accepts absolute or ~ paths.',
        'inputSchema': _schema({
            'project_id': _text('Registered project id from list_projects.'),
            'path': _text('Project-relative directory; empty for the project root.'),
            'depth': _integer('Directory levels below path to descend.', 1, 10),
            'glob': _text('Shell-style glob matched against the relative path or file name, e.g. *.py.'),
            'kind': {'type': 'string', 'enum': ['all', 'file', 'directory'], 'description': 'Entry type filter.'},
            'offset': _integer('Skip this many matching entries.', 0, 100000),
            'limit': _integer('Maximum entries returned.', 1, 500),
            'include_hidden': _boolean('Include dotfiles and dot-directories (.git is always skipped).'),
            'include_symlinks': _boolean('Include symlink entries; false hides them (default true).'),
        }, ['project_id']),
        'annotations': {'readOnlyHint': True, 'openWorldHint': False},
        'scopes': ['hub:read'],
    },
    {
        'name': 'edit_file',
        'description': 'Use this to make precise edits to an existing project-relative file with unique exact search/replace, without rewriting the whole file. Rejects ambiguous or missing matches, stale expected_sha256, escaping paths, credential-shaped files and oversized results. Writes atomically, preserves mode and best-effort ownership, and returns the applied edits, unified diff and new sha256. Set dry_run to preview without writing.',
        'inputSchema': _schema({
            'project_id': _text('Registered project id from list_projects.'),
            'path': _text('Project-relative file path.'),
            'edits': {
                'type': 'array',
                'description': 'Applied in order; each old_string must match exactly once unless replace_all is true.',
                'minItems': 1,
                'maxItems': 50,
                'items': {
                    'type': 'object',
                    'properties': {
                        'old_string': _text('Exact text to replace; include enough context to be unique.'),
                        'new_string': _text('Replacement text; may be empty to delete.'),
                        'replace_all': _boolean('Replace every occurrence instead of requiring exactly one.'),
                    },
                    'required': ['old_string', 'new_string'],
                    'additionalProperties': False,
                },
            },
            'expected_sha256': _text('Optional sha256 from read_file; rejects the edit if the file changed.'),
            'dry_run': _boolean('Validate and return the diff without writing.'),
        }, ['project_id', 'path', 'edits']),
        'annotations': {'readOnlyHint': False, 'destructiveHint': False, 'openWorldHint': False},
        'scopes': ['hub:read', 'hub:write'],
    },
    {
        'name': 'get_codegraph_status',
        'description': 'Use this to inspect CodeGraph for one registered project without changing it: installed CLI path and version, whether .codegraph exists, index counts, last index time, pending changes, gitignore coverage and free disk against the initialization threshold. It never initializes an index.',
        'inputSchema': _schema({
            'project_id': _text('Registered project id from list_projects.'),
        }, ['project_id']),
        'annotations': {'readOnlyHint': True, 'openWorldHint': False},
        'scopes': ['hub:read'],
    },
    {
        'name': 'get_codegraph',
        'description': 'Use this to answer symbol, caller/callee, impact, file-structure or exploration questions from a project CodeGraph index. Modes map to the installed CLI: explore, query, files, node, callers, callees, impact, context. The CLI runs as an argv subprocess with the project root as cwd and a timeout. When the index is missing, pass initialize_if_missing=true (needs hub:write) to build it once; concurrent initializations are serialized and disk space is checked first.',
        'inputSchema': _schema({
            'project_id': _text('Registered project id from list_projects.'),
            'mode': {'type': 'string', 'enum': list(hub_mcp_repo.CODEGRAPH_MODES),
                     'description': 'CodeGraph operation to run.'},
            'query': _text('Search text, exploration phrase or context task.'),
            'symbol': _text('Exact or partial symbol name for node, callers, callees or impact.'),
            'file': _text('Project-relative file for node file mode.'),
            'glob': _text('Optional file glob for files mode.'),
            'limit': _integer('Maximum results or nodes.', 1, 100),
            'depth': _integer('Impact traversal depth or tree depth.', 1, 6),
            'max_files': _integer('Maximum source files in explore mode.', 1, 30),
            'offset': _integer('file mode start line, 1-based.', 1, 10000000),
            'initialize_if_missing': _boolean('Build the index when absent (requires hub:write).'),
        }, ['project_id']),
        'annotations': {'readOnlyHint': False, 'destructiveHint': False, 'openWorldHint': False},
        'scopes': ['hub:read'],
    },
    {
        'name': 'write_file',
        'description': 'Use this to create or overwrite a text file on the host. Parent directories are created, writes are atomic, and the existing file mode is preserved.',
        'inputSchema': _schema({
            'path': _text('Absolute path, ~/ path, or path relative to the home directory.'),
            'content': _text('Complete file content.'),
        }, ['path', 'content']),
        'annotations': {'readOnlyHint': False, 'destructiveHint': True, 'openWorldHint': False},
        'scopes': ['hub:read', 'hub:write'],
    },
    {
        'name': 'search_files',
        'description': 'Use this to search file contents or file names with ripgrep. Set query to search text; omit it to list files matching glob. Paths are absolute or relative to the home directory.',
        'inputSchema': _schema({
            'query': _text('Text or regular expression to find.'),
            'glob': _text('File glob such as *.py or src/**/*.ts.'),
            'path': _text('Directory to search; defaults to the home directory.'),
            'case_sensitive': _boolean('Match case exactly.'),
            'max_results': _integer('Maximum matches or files.', 1, 100),
        }),
        'annotations': {'readOnlyHint': True, 'openWorldHint': False},
        'scopes': ['hub:read'],
    },
]

TOOL_DEFINITIONS.extend([
    {
        'name': 'help_tools',
        'description': 'Use this first when unsure which tool to call. Returns a live catalog entry for every tool this connection can call, filtered by text query, category or read-only state, with the current catalog revision. Derived from the same registry as tools/list.',
        'inputSchema': _schema({
            'query': _text('Match tool name, description or category text.'),
            'category': _text('Only this category, e.g. help, conversation, orchestration, project, agent, worktree, host, usage.'),
            'read_only': _boolean('true for read-only tools only, false for tools that change state.'),
            'limit': _integer('Maximum tools to return.', 1, 50),
            'offset': _integer('Skip this many tools.', 0, 10000),
        }),
        'annotations': {'readOnlyHint': True, 'openWorldHint': False},
        'scopes': ['hub:read'],
    },
    {
        'name': 'get_tool_reference',
        'description': 'Use this to get the exact current schema for one tool (or every tool when name is omitted): required arguments, parameter types and bounds, scopes, read/write/destructive effects, the guides that reference it and validated example arguments. Never guess an argument name; read it here.',
        'inputSchema': _schema({
            'name': _text('Tool name from help_tools. Omit for all tools.'),
        }),
        'annotations': {'readOnlyHint': True, 'openWorldHint': False},
        'scopes': ['hub:read'],
    },
    {
        'name': 'get_guide',
        'description': 'Use this to read the human-maintained MCP guides: overview, conversations, orchestration, project audit, diagnostics, release review. Omit name to list guides with freshness and source paths; pass name for the full body, boundaries and validation status.',
        'inputSchema': _schema({
            'name': _text('Guide slug from the listing, such as overview or orchestration.'),
            'limit': _integer('Maximum guides in the listing.', 1, 50),
            'offset': _integer('Skip this many guides in the listing.', 0, 10000),
        }),
        'annotations': {'readOnlyHint': True, 'openWorldHint': False},
        'scopes': ['hub:read'],
    },
    {
        'name': 'get_examples',
        'description': 'Use this to read validated workflow examples: orchestration, project audit, diagnostics, release review, tool discovery. Each example carries real mcp_call argument objects checked against the live schemas; omit name/workflow to list them.',
        'inputSchema': _schema({
            'name': _text('Example slug, such as spawn-and-monitor.'),
            'workflow': _text('Alias for name.'),
            'limit': _integer('Maximum examples in the listing.', 1, 50),
            'offset': _integer('Skip this many examples in the listing.', 0, 10000),
        }),
        'annotations': {'readOnlyHint': True, 'openWorldHint': False},
        'scopes': ['hub:read'],
    },
    {
        'name': 'get_capabilities',
        'description': 'Use this to learn what this connector supports right now: server version and protocol, tool count and catalog revision, enabled features (shell, files, insights), scopes, documentation freshness and validation, and deliberately deferred features.',
        'inputSchema': _schema({}),
        'annotations': {'readOnlyHint': True, 'openWorldHint': False},
        'scopes': ['hub:read'],
    },
    {
        'name': 'get_hub_overview',
        'description': 'Use this for a live Hub snapshot: task counts, active agents with model and project, runtime mix, errors and per-project activity. Fast by default; set include_attention for waiting-question and review counts from the full conversation listing (slower). Read-only and bounded.',
        'inputSchema': _schema({
            'include_attention': _boolean('Include question and review counts from the full listing; slower under load.'),
        }),
        'annotations': {'readOnlyHint': True, 'openWorldHint': False},
        'scopes': ['hub:read'],
    },
    {
        'name': 'get_project_overview',
        'description': 'Use this for project context: metadata and canonical checkout, active and working conversations, active sibling agents, file claims, recent completions and memories. Omit project_id for every project (without radar detail).',
        'inputSchema': _schema({
            'project_id': _text('Registered project id from list_projects.'),
            'limit': _integer('Maximum projects returned.', 1, 50),
        }),
        'annotations': {'readOnlyHint': True, 'openWorldHint': False},
        'scopes': ['hub:read'],
    },
    {
        'name': 'get_project_git_status',
        'description': 'Use this to read a project checkout without touching it: current branch, HEAD commit and subject, upstream and ahead/behind divergence, staged/modified/untracked/deleted counts and a clean flag. Read-only git commands with a short timeout.',
        'inputSchema': _schema({
            'project_id': _text('Registered project id from list_projects.'),
        }, ['project_id']),
        'annotations': {'readOnlyHint': True, 'openWorldHint': False},
        'scopes': ['hub:read'],
    },
    {
        'name': 'get_agent_tree',
        'description': 'Use this to see real parent/child agent relations from Hub spawn metadata, including cross-agent children, depth and bounded result summaries. Archived subagents are hidden by default; set include_finished for an explicit audit.',
        'inputSchema': _schema({
            'root_task_id': _text('Only this conversation subtree.'),
            'include_finished': _boolean('Include archived and finished subagents (audit).'),
            'max_depth': _integer('Maximum child depth to expand.', 1, 10),
            'limit': _integer('Maximum nodes in the response.', 1, 200),
        }),
        'annotations': {'readOnlyHint': True, 'openWorldHint': False},
        'scopes': ['hub:read'],
    },
    {
        'name': 'get_agent_output',
        'description': 'Use this for a structured result read: completion summary, latest checkpoint, error, exit code, branch, commit and PR, plus optionally the last few messages. Returns only fields the Hub actually stores; missing data stays absent.',
        'inputSchema': _schema({
            'conversation_id': _text('Conversation or spawned agent id.'),
            'messages': _integer('Include this many trailing messages (0 for none).', 0, 10),
        }, ['conversation_id']),
        'annotations': {'readOnlyHint': True, 'openWorldHint': False},
        'scopes': ['hub:read'],
    },
    {
        'name': 'get_agent_usage',
        'description': 'Use this to read each agent runtime usage windows: plan, credits note, used and remaining percent, reset time and exceeded flag. Optionally filter to one agent. Bounded to four groups and twelve windows per agent.',
        'inputSchema': _schema({
            'agent': _text('Only this runtime, e.g. codex, cmd, claude, agy.'),
        }),
        'annotations': {'readOnlyHint': True, 'openWorldHint': False},
        'scopes': ['hub:read'],
    },
    {
        'name': 'get_agent_performance',
        'description': 'Use this to inspect full agent and model performance: per-agent and per-model health scorecards, per-task and per-turn durations and TTFA, initial prompts, canonical/reported models, tool-call counts and thrash/error rates, delivery reliability, ship rate, deduplicated token/cost breakdowns, ranked underperformers, recent/worst tasks, single-task per-turn drill-down via task_id, and Go edge HTTP route p50/p95 latencies.',
        'inputSchema': _schema({
            'days': _integer('Lookback window in days (default 7; pass 0 for all time).', 0, 365),
            'agent': _text('Only this runtime, e.g. codex, cmd, claude, agy.'),
            'model': _text('Only this model identifier (or "unspecified").'),
            'project_id': _text('Only tasks in this registered project id.'),
            'source': _text('Filter by task origin: all, hub, imported, or subagent.'),
            'status': _text('Filter by task status: finished, failed, stopped, or running.'),
            'sort': _text('Sort recent_tasks by: recent, slowest, turns, tokens, or worst.'),
            'include_turns': _boolean('Include per-turn breakdowns on returned tasks (default false).'),
            'task_id': _text('Inspect a single task with its complete per-turn breakdown (model, prompt, timings, tools, tokens, cost).'),
            'refresh': _boolean('Force an immediate incremental metrics sync before reading.'),
            'limit': _integer('Maximum recent/worst tasks returned.', 1, 25),
        }),
        'annotations': {'readOnlyHint': True, 'openWorldHint': False},
        'scopes': ['hub:read'],
    },
    {
        'name': 'list_worktrees',
        'description': 'Use this to inspect agent worktrees read-only: owner task, branch, status, dirty flag and changed-file count, existence, age and stale candidates. It never deletes or mutates a worktree. Finished worktrees are hidden unless include_finished is set.',
        'inputSchema': _schema({
            'include_finished': _boolean('Include worktrees of finished or archived tasks.'),
            'check_dirty': _boolean('Read git status per worktree (default true).'),
            'limit': _integer('Maximum worktrees returned.', 1, 25),
        }),
        'annotations': {'readOnlyHint': True, 'openWorldHint': False},
        'scopes': ['hub:read'],
    },
    {
        'name': 'get_worktree_diff',
        'description': 'Use this to read a conversation worktree change set: omit path for the bounded file list, or pass a repository-relative path for its diff (staged or unstaged). Read-only and size-bounded.',
        'inputSchema': _schema({
            'conversation_id': _text('Conversation whose worktree to inspect.'),
            'path': _text('Repository-relative file path for a diff.'),
            'staged': _boolean('Read the staged diff.'),
            'limit': _integer('Maximum files in the listing.', 1, 200),
        }, ['conversation_id']),
        'annotations': {'readOnlyHint': True, 'openWorldHint': False},
        'scopes': ['hub:read'],
    },
    {
        'name': 'get_host_health',
        'description': 'Use this for host health: CPU count and load, memory, disk and inode usage for / and the home filesystem, state of the Agent Hub services, and the Hub health and readiness payload. No shell and no secrets.',
        'inputSchema': _schema({}),
        'annotations': {'readOnlyHint': True, 'openWorldHint': False},
        'scopes': ['hub:read'],
    },
])

TOOL_CATEGORIES = {
    'help_tools': 'help',
    'get_tool_reference': 'help',
    'get_guide': 'help',
    'get_examples': 'help',
    'get_capabilities': 'help',
    'get_profile': 'conversation',
    'list_projects': 'project',
    'list_conversations': 'conversation',
    'get_conversation': 'conversation',
    'get_messages': 'conversation',
    'search_conversations': 'conversation',
    'start_conversation': 'orchestration',
    'send_message': 'orchestration',
    'answer_question': 'orchestration',
    'archive_conversation': 'orchestration',
    'unarchive_conversation': 'orchestration',
    'rename_conversation': 'orchestration',
    'mark_reviewed': 'orchestration',
    'stop_conversation': 'orchestration',
    'run_command': 'host',
    'read_file': 'host',
    'write_file': 'host',
    'search_files': 'host',
    'list_files': 'repository',
    'edit_file': 'repository',
    'get_codegraph_status': 'repository',
    'get_codegraph': 'repository',
    'get_hub_overview': 'hub',
    'get_project_overview': 'project',
    'get_project_git_status': 'project',
    'get_agent_tree': 'agent',
    'get_agent_output': 'agent',
    'get_agent_usage': 'usage',
    'get_agent_performance': 'agent',
    'list_worktrees': 'worktree',
    'get_worktree_diff': 'worktree',
    'get_host_health': 'host',
}

for _tool in TOOL_DEFINITIONS:
    _tool['category'] = TOOL_CATEGORIES[_tool['name']]

# The workflow module owns its own definitions (category, scopes, schemas) and
# is merged here so help_tools, get_tool_reference and tools/list stay in sync.
WORKFLOW_DEFINITIONS = tuple(hub_mcp_workflow.TOOL_DEFINITIONS) if hub_mcp_workflow else ()
if WORKFLOW_DEFINITIONS:
    TOOL_DEFINITIONS = TOOL_DEFINITIONS + list(WORKFLOW_DEFINITIONS)

# Direct-coding workspaces follow the same contract and are likewise derived
# from the module, never duplicated in this file.
WORKSPACE_DEFINITIONS = tuple(hub_mcp_workspace.TOOL_DEFINITIONS) if hub_mcp_workspace else ()
if WORKSPACE_DEFINITIONS:
    TOOL_DEFINITIONS = TOOL_DEFINITIONS + list(WORKSPACE_DEFINITIONS)

# Explicit harmlessness for genuinely read-only operations helps MCP clients
# avoid needless confirmation. Never claim read-only for tools that mutate data.
for _tool in TOOL_DEFINITIONS:
    _annotations = _tool['annotations']
    if _annotations.get('readOnlyHint') is True:
        _annotations.setdefault('destructiveHint', False)
        _annotations.setdefault('idempotentHint', True)
        _annotations.setdefault('openWorldHint', False)
    else:
        _annotations.setdefault('idempotentHint', False)
        _annotations.setdefault('openWorldHint', False)

TOOLS_BY_NAME = {tool['name']: tool for tool in TOOL_DEFINITIONS}


def call_tool(tools: Tools, name: str, args: dict, identity: dict) -> dict:
    definition = TOOLS_BY_NAME.get(name)
    if definition is None:
        raise ValueError(f'Unknown tool: {name}')
    if not isinstance(args, dict):
        raise ValueError('Tool arguments must be an object')
    handler = getattr(tools, name, None)
    if handler is None:
        if hub_mcp_workflow is not None and name in hub_mcp_workflow.TOOL_NAMES:
            if tools.workflow is None:
                raise ValueError('Workflow tools are disabled for this gateway')
            return hub_mcp_workflow.call_tool(tools.workflow, name, args, identity)
        if hub_mcp_workspace is not None and name in hub_mcp_workspace.TOOL_NAMES:
            if tools.workspaces is None:
                raise ValueError('Coding workspace tools are disabled for this gateway')
            return hub_mcp_workspace.call_tool(tools.workspaces, name, args, identity)
        raise ValueError(f'Unknown tool: {name}')
    return handler(args, identity)
