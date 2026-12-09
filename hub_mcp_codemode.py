"""Server-side Code Mode for the Agent Hub MCP gateway.

Collapses the full Agent Hub tool catalog behind three progressive-discovery
meta-tools (`search`, `execute_readonly`, `execute`) backed by the isolated
`pydantic-monty` Python sandbox. Credentials and OAuth tokens remain strictly
on the host; sandbox scripts invoke internal tools only through host callbacks
`call_tool(name, params=None)` and `call_tools_parallel(calls)` that enforce
enabled flags, OAuth scopes, read-only isolation for `execute_readonly`, call
caps, audit logging, and sanitized error reporting.
"""

from __future__ import annotations

import concurrent.futures
import json
import re
import threading
import time

try:
    import pydantic_monty as _monty
except ImportError:  # pragma: no cover - surfaced clearly at execute time
    _monty = None

import hub_mcp_files
import hub_mcp_repo
import hub_mcp_tools

try:
    import hub_mcp_workflow
except ImportError:
    hub_mcp_workflow = None

try:
    import hub_mcp_workspace
except ImportError:
    hub_mcp_workspace = None

DEFAULT_MAX_DURATION_SECS = 10.0
DEFAULT_MAX_MEMORY = 50_000_000
DEFAULT_MAX_RECURSION_DEPTH = 200
DEFAULT_MAX_TOOL_CALLS = 50
DEFAULT_MAX_WALL_SECONDS = 35.0
DEFAULT_MAX_PARALLEL_WORKERS = 6
MAX_PARALLEL_WORKERS_CAP = 6
DEFAULT_MAX_PROCESSES = 4
DEFAULT_MAX_CODE_BYTES = 32_768
DEFAULT_MAX_STDOUT_BYTES = 16_384

# CodeGraph queries are read-only unless initialize_if_missing=true is passed.
CONDITIONAL_READONLY_TOOLS = frozenset({'get_codegraph', 'workspace_codegraph'})

_INTERNAL_URL_RE = re.compile(r'https?://(?:127\.0\.0\.1|localhost|\[::1\])(?::\d+)?(?:/\S*)?', re.IGNORECASE)
_BEARER_RE = re.compile(r'(?i)\bbearer\s+[A-Za-z0-9._~+/-]+=*')


class CodeModeError(Exception):
    """Expected sandbox or Code Mode validation/execution error."""

    def __init__(
        self,
        message: str,
        status: int = 400,
        *,
        tool_calls: list[dict] | None = None,
        duration_ms: int | None = None,
        stdout: str = '',
    ):
        super().__init__(message)
        self.message = message
        self.status = status
        self.tool_calls = list(tool_calls) if tool_calls is not None else []
        self.duration_ms = duration_ms
        self.stdout = stdout or ''


class InsufficientScopeError(CodeModeError):
    """Raised when a sandbox script attempts a tool call outside caller scopes."""

    def __init__(
        self,
        scopes: list[str],
        message: str = 'The connection lacks a required scope',
        *,
        tool_calls: list[dict] | None = None,
        duration_ms: int | None = None,
        stdout: str = '',
    ):
        super().__init__(message, status=403, tool_calls=tool_calls, duration_ms=duration_ms, stdout=stdout)
        self.scopes = list(scopes)


def _schema(properties: dict, required=()) -> dict:
    return {
        'type': 'object',
        'properties': properties,
        'required': list(required),
        'additionalProperties': False,
    }


META_TOOL_DEFINITIONS = [
    {
        'name': 'search',
        'category': 'code_mode',
        'description': (
            'Discover available Agent Hub tools and fetch exact JSON input schemas before '
            'calling execute_readonly or execute. Filter by query, category (agent, '
            'conversation, help, host, hub, orchestration, project, repository, usage, '
            'workflow, workspace, worktree), or read_only flag, or pass names=[...] (1-20 '
            'tool names) to inspect exact schemas directly. Pass include_schemas=true to '
            'discover tools and receive full parameter schemas in a single call.'
        ),
        'inputSchema': _schema({
            'query': {
                'type': 'string',
                'description': 'Keywords matching tool name, category, description, or parameter names.',
            },
            'category': {
                'type': 'string',
                'description': 'Only tools in this category.',
            },
            'read_only': {
                'type': 'boolean',
                'description': 'true for strictly read-only tools, false for mutating tools.',
            },
            'names': {
                'type': 'array',
                'description': 'Fetch exact full JSON schemas for 1-20 specific tool names (skips search filtering).',
                'items': {'type': 'string'},
                'minItems': 1,
                'maxItems': 20,
            },
            'include_schemas': {
                'type': 'boolean',
                'description': 'Include full inputSchema inline on search matches (caps limit to 10).',
            },
            'limit': {
                'type': 'integer',
                'description': 'Maximum tools returned (default 20, max 100; capped at 10 when include_schemas=true).',
                'minimum': 1,
                'maximum': 100,
            },
            'offset': {
                'type': 'integer',
                'description': 'Skip this many matching tools.',
                'minimum': 0,
                'maximum': 10000,
            },
        }),
        'annotations': {
            'title': 'Search Agent Hub Tools',
            'readOnlyHint': True,
            'destructiveHint': False,
            'idempotentHint': True,
            'openWorldHint': False,
        },
        'scopes': ['hub:read'],
    },
    {
        'name': 'execute_readonly',
        'category': 'code_mode',
        'description': (
            'Run a read-only synchronous Python script inside a server-side Monty sandbox to '
            'inspect Agent Hub projects, conversations, messages, files, git status, worktrees, '
            'codegraphs, workflows, and host health. Use call_tool(name, params={}) or '
            'call_tools_parallel([{"name": name, "params": params}, ...]) (bounded fan-out, max 6 '
            'concurrent workers) synchronously — do NOT use async/await or top-level return. '
            'Leave a compact JSON-serializable dict/list/value as the final expression (print() '
            'stdout and per-call tool_calls audit entries are also returned). Pure-Python stdlib '
            'modules json, re, math, datetime, collections, itertools, and functools are available; '
            'filesystem, network, subprocess, time.sleep, and os.environ are blocked. '
            'Host-enforced read-only: any write/mutating/shell tool or initialize_if_missing=true '
            'is rejected before running (use execute for writes).'
        ),
        'inputSchema': _schema({
            'code': {
                'type': 'string',
                'description': (
                    'Synchronous Python script for the Monty sandbox using only read-only '
                    'call_tool(name, params) / call_tools_parallel(calls) calls; make the final '
                    'expression a compact summary.'
                ),
            },
        }, ['code']),
        'annotations': {
            'title': 'Run Read-Only Agent Hub Script',
            'readOnlyHint': True,
            'destructiveHint': False,
            'idempotentHint': True,
            'openWorldHint': False,
        },
        'scopes': ['hub:read'],
    },
    {
        'name': 'execute',
        'category': 'code_mode',
        'description': (
            'Run a synchronous Python script inside a server-side Monty sandbox with full access '
            'to enabled read and write Agent Hub tools (starting/messaging/archiving conversations, '
            'editing/writing files, workflows, workspaces, and host commands when enabled). Use '
            'call_tool(name, params={}) or call_tools_parallel([{"name": name, "params": params}, '
            '...]) (bounded fan-out, max 6 concurrent workers) synchronously — do NOT use '
            'async/await or top-level return. Leave a compact JSON-serializable dict/list/value as '
            'the final expression (print() stdout and per-call tool_calls audit entries are also '
            'returned, including on timeout/error). Standard modules json, re, math, datetime, '
            'collections, itertools, and functools are available; filesystem, network, subprocess, '
            'time.sleep, and os.environ are blocked inside the sandbox. Prefer execute_readonly '
            'whenever no mutation is needed. Requires hub:write scope; call limits and timeouts apply.'
        ),
        'inputSchema': _schema({
            'code': {
                'type': 'string',
                'description': (
                    'Synchronous Python script for the Monty sandbox using call_tool(name, params) '
                    'or call_tools_parallel(calls); make the final expression a compact JSON-serializable summary.'
                ),
            },
        }, ['code']),
        'annotations': {
            'title': 'Run Agent Hub Action Script',
            'readOnlyHint': False,
            'destructiveHint': True,
            'idempotentHint': False,
            'openWorldHint': True,
        },
        'scopes': ['hub:read', 'hub:write'],
    },
]

META_TOOLS_BY_NAME = {tool['name']: tool for tool in META_TOOL_DEFINITIONS}
META_TOOL_NAMES = frozenset(META_TOOLS_BY_NAME)


def _first_sentence(text: str) -> str:
    text = (text or '').strip()
    for sep in ('. ', '.\n'):
        idx = text.find(sep)
        if idx != -1:
            return text[:idx + 1]
    return text


def _sanitize_error(message: str, limit: int = 320) -> str:
    text = str(message or 'Tool execution failed').strip()
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if lines and lines[0].startswith('Traceback (most recent call last):'):
        text = lines[-1]
    elif len(lines) > 4:
        text = ' | '.join(lines[-3:])
    text = _INTERNAL_URL_RE.sub('[internal]', text)
    text = _BEARER_RE.sub('Bearer [redacted]', text)
    if len(text) > limit:
        text = text[:limit] + '...'
    return text or 'Tool execution failed'


def _normalize_json(value):
    try:
        return json.loads(json.dumps(value, ensure_ascii=False, default=str))
    except (TypeError, ValueError):
        return str(value)


def _known_tool_errors() -> tuple[type[Exception], ...]:
    errors: list[type[Exception]] = [
        ValueError,
        hub_mcp_tools.HubError,
        hub_mcp_files.FileError,
        hub_mcp_repo.RepoError,
    ]
    if hub_mcp_workflow is not None and hasattr(hub_mcp_workflow, 'WorkflowError'):
        errors.append(hub_mcp_workflow.WorkflowError)
    if hub_mcp_workspace is not None and hasattr(hub_mcp_workspace, 'WorkspaceError'):
        errors.append(hub_mcp_workspace.WorkspaceError)
    return tuple(errors)


KNOWN_TOOL_ERRORS = _known_tool_errors()


def _tool_is_strictly_readonly(definition: dict) -> bool:
    annotations = definition.get('annotations') or {}
    scopes = definition.get('scopes') or []
    return (
        annotations.get('readOnlyHint') is True
        and annotations.get('destructiveHint') is False
        and 'hub:write' not in scopes
    )


def _execution_tool_label(definition: dict) -> str:
    if _tool_is_strictly_readonly(definition):
        return 'execute_readonly'
    if definition.get('name') in CONDITIONAL_READONLY_TOOLS:
        return 'execute_readonly (query) or execute (initialize_if_missing)'
    return 'execute'


def _tool_is_mutating(tool_name: str, definition: dict, call_args: dict) -> bool:
    if _tool_is_strictly_readonly(definition):
        return False
    if tool_name in CONDITIONAL_READONLY_TOOLS:
        init_flag = call_args.get('initialize_if_missing')
        return not (init_flag is None or init_flag is False)
    return True


def _check_readonly_call(tool_name: str, definition: dict, call_args: dict) -> str | None:
    if _tool_is_strictly_readonly(definition):
        return None
    if tool_name in CONDITIONAL_READONLY_TOOLS:
        init_flag = call_args.get('initialize_if_missing')
        if init_flag is None or init_flag is False:
            return None
        return (
            f"Tool '{tool_name}' with initialize_if_missing requires write access and "
            "is not allowed in execute_readonly; call execute instead."
        )
    return f"Tool '{tool_name}' can modify state and is not allowed in execute_readonly; call execute instead."


class CodeMode:
    """Progressive discovery + Monty sandbox executor over hub_mcp_tools.Tools."""

    def __init__(self, tools, config: dict | None = None):
        cfg = dict(config or {})
        self._get_tools = tools if callable(tools) else (lambda: tools)
        self.max_duration_secs = max(0.2, min(float(cfg.get('max_duration_secs', DEFAULT_MAX_DURATION_SECS)), 30.0))
        self.max_memory = max(5_000_000, min(int(cfg.get('max_memory', DEFAULT_MAX_MEMORY)), 256_000_000))
        self.max_recursion_depth = max(20, min(int(cfg.get('max_recursion_depth', DEFAULT_MAX_RECURSION_DEPTH)), 1000))
        self.max_tool_calls = max(1, min(int(cfg.get('max_tool_calls', DEFAULT_MAX_TOOL_CALLS)), 200))
        self.max_wall_seconds = max(0.2, min(float(cfg.get('max_wall_seconds', DEFAULT_MAX_WALL_SECONDS)), 120.0))
        self.max_parallel_workers = max(1, min(int(cfg.get('max_parallel_workers', DEFAULT_MAX_PARALLEL_WORKERS)), MAX_PARALLEL_WORKERS_CAP))
        self.max_processes = max(1, min(int(cfg.get('max_processes', DEFAULT_MAX_PROCESSES)), 16))
        self.max_code_bytes = max(1024, min(int(cfg.get('max_code_bytes', DEFAULT_MAX_CODE_BYTES)), 131_072))
        self.max_stdout_bytes = max(1024, min(int(cfg.get('max_stdout_bytes', DEFAULT_MAX_STDOUT_BYTES)), 65_536))
        self._pool = None
        self._lock = threading.Lock()

    @property
    def tools(self) -> hub_mcp_tools.Tools:
        return self._get_tools()

    def _get_pool(self):
        if _monty is None:
            raise CodeModeError('pydantic-monty is not installed in this Python environment', 503)
        with self._lock:
            if self._pool is None:
                pool = _monty.Monty(
                    max_processes=self.max_processes,
                    request_timeout=max(15.0, self.max_wall_seconds + 5.0),
                )
                pool.__enter__()
                self._pool = pool
            return self._pool

    def _reset_pool(self, expected_pool=None) -> None:
        with self._lock:
            pool = self._pool
            if pool is None or (expected_pool is not None and pool is not expected_pool):
                return
            self._pool = None
        try:
            pool.__exit__(None, None, None)
        except Exception:
            pass

    def _pool_is_healthy(self, pool) -> bool:
        if _monty is None or pool is None:
            return False
        try:
            with pool.checkout(limits={'max_feed_duration_secs': 2.0, 'max_turn_duration_secs': 2.0, 'max_memory': 5_000_000}) as session:
                return session.feed_run('1 + 1') == 2
        except Exception:
            return False

    def _bounded_stdout(self, printer) -> str:
        stdout = (getattr(printer, 'output', None) or '')
        if len(stdout.encode('utf-8')) > self.max_stdout_bytes:
            return stdout[:self.max_stdout_bytes] + '\n[truncated]'
        return stdout

    def close(self) -> None:
        self._reset_pool()

    def definitions(self) -> list[dict]:
        return list(META_TOOL_DEFINITIONS)

    # -- dispatch ------------------------------------------------------

    def call_tool(self, name: str, args: dict, identity: dict) -> dict:
        if not isinstance(args, dict):
            raise ValueError('Tool arguments must be an object')
        if name == 'search':
            return self.search(args, identity)
        if name == 'execute_readonly':
            return self.execute_readonly(args, identity)
        if name == 'execute':
            return self.execute(args, identity)
        raise ValueError(f'Unknown Code Mode tool: {name}')

    # -- discovery -----------------------------------------------------

    def search(self, args: dict, identity: dict) -> dict:
        if args.get('names') is not None:
            return self.get_schemas(args, identity)

        query = str(args.get('query') or '').strip().lower()
        category = str(args.get('category') or '').strip().lower()
        read_only = args.get('read_only')
        if read_only is not None and not isinstance(read_only, bool):
            raise ValueError('read_only must be a boolean')
        include_schemas = args.get('include_schemas')
        if include_schemas is not None and not isinstance(include_schemas, bool):
            raise ValueError('include_schemas must be a boolean')
        include_schemas = bool(include_schemas)

        raw_limit = args.get('limit')
        raw_offset = args.get('offset')
        if isinstance(raw_limit, bool) or (raw_limit is not None and not isinstance(raw_limit, int)):
            raise ValueError('limit must be an integer')
        if isinstance(raw_offset, bool) or (raw_offset is not None and not isinstance(raw_offset, int)):
            raise ValueError('offset must be an integer')
        default_limit = 10 if include_schemas else 20
        max_limit = 10 if include_schemas else 100
        limit = max(1, min(raw_limit if raw_limit is not None else default_limit, max_limit))
        offset = max(0, min(raw_offset if raw_offset is not None else 0, 10000))

        tools_obj = self.tools
        definitions = tools_obj.definitions()
        tokens = [tok for tok in query.split() if tok]
        categories: dict[str, int] = {}
        ranked: list[tuple[int, int, dict]] = []

        for index, tool in enumerate(definitions):
            tool_cat = (tool.get('category') or 'other').lower()
            categories[tool_cat] = categories.get(tool_cat, 0) + 1
            annotations = tool.get('annotations') or {}
            is_strict_ro = _tool_is_strictly_readonly(tool)
            if category and tool_cat != category:
                continue
            if read_only is True and not is_strict_ro:
                continue
            if read_only is False and is_strict_ro:
                continue
            schema = tool.get('inputSchema') or {}
            props = schema.get('properties') or {}
            param_names = ' '.join(str(k).lower() for k in props)
            name_low = tool['name'].lower()
            desc_low = (tool.get('description') or '').lower()
            haystack = f'{name_low} {tool_cat} {desc_low} {param_names}'
            rank = 3
            if tokens:
                if not all(tok in haystack for tok in tokens):
                    continue
                if query == name_low:
                    rank = 0
                elif all(tok in name_low for tok in tokens):
                    rank = 1
                elif all(tok in f'{name_low} {tool_cat} {param_names}' for tok in tokens):
                    rank = 2
                else:
                    rank = 3
            entry = {
                'name': tool['name'],
                'category': tool_cat,
                'read_only': bool(annotations.get('readOnlyHint')),
                'destructive': bool(annotations.get('destructiveHint')),
                'execution_tool': _execution_tool_label(tool),
                'scopes': list(tool.get('scopes') or []),
                'required': list(schema.get('required') or []),
                'summary': _first_sentence(tool.get('description', '')),
            }
            if include_schemas:
                entry['description'] = tool.get('description', '')
                entry['inputSchema'] = schema
                entry['idempotent'] = bool(annotations.get('idempotentHint'))
                entry['open_world'] = bool(annotations.get('openWorldHint'))
            ranked.append((rank, index, entry))

        ranked.sort(key=lambda item: (item[0], item[1]))
        selected = [item[2] for item in ranked]
        page = selected[offset:offset + limit]
        hint = (
            'Run read-only tools with execute_readonly(code=...) or mutating tools with execute(code=...) '
            'via call_tool(name, params).'
            if include_schemas else
            'Call search(names=[...]) for exact parameter schemas (or pass include_schemas=true), then '
            'execute_readonly(code=...) or execute(code=...) with call_tool(name, params).'
        )
        return {
            'tools': page,
            'total': len(selected),
            'offset': offset,
            'limit': limit,
            'has_more': offset + len(page) < len(selected),
            'categories': dict(sorted(categories.items())),
            'catalog_revision': tools_obj.help.catalog_revision(),
            'hint': hint,
        }

    def get_schemas(self, args: dict, identity: dict) -> dict:
        names = args.get('names')
        if not isinstance(names, list) or not names or len(names) > 20:
            raise ValueError('names must be a list of 1 to 20 tool names')
        tools_obj = self.tools
        enabled = {tool['name']: tool for tool in tools_obj.definitions()}
        schemas = {}
        unknown = []
        seen = set()
        for raw_name in names:
            if not isinstance(raw_name, str) or not raw_name.strip():
                raise ValueError('Each tool name must be a non-empty string')
            name = raw_name.strip()
            if name in seen:
                continue
            seen.add(name)
            tool = enabled.get(name)
            if tool is None:
                unknown.append(name)
                continue
            annotations = tool.get('annotations') or {}
            schemas[name] = {
                'name': tool['name'],
                'category': tool.get('category') or 'other',
                'description': tool.get('description', ''),
                'inputSchema': tool.get('inputSchema') or {},
                'scopes': list(tool.get('scopes') or []),
                'read_only': bool(annotations.get('readOnlyHint')),
                'destructive': bool(annotations.get('destructiveHint')),
                'idempotent': bool(annotations.get('idempotentHint')),
                'open_world': bool(annotations.get('openWorldHint')),
                'execution_tool': _execution_tool_label(tool),
            }
        if not schemas:
            close = [cand for cand in enabled if any(u.lower() in cand.lower() for u in unknown)][:5]
            hint = f'; did you mean {close}?' if close else ''
            raise ValueError(f'Unknown or disabled tool(s): {", ".join(unknown)}{hint}')
        return {
            'schemas': schemas,
            'unknown': unknown,
            'catalog_revision': tools_obj.help.catalog_revision(),
        }

    # -- execution -----------------------------------------------------

    def execute_readonly(self, args: dict, identity: dict) -> dict:
        return self._run_sandbox(args, identity, readonly=True)

    def execute(self, args: dict, identity: dict) -> dict:
        return self._run_sandbox(args, identity, readonly=False)

    def _run_sandbox(self, args: dict, identity: dict, *, readonly: bool) -> dict:
        code = args.get('code')
        if not isinstance(code, str) or not code.strip():
            raise ValueError('code is required')
        if len(code.encode('utf-8')) > self.max_code_bytes:
            raise ValueError(f'code exceeds {self.max_code_bytes} byte limit')

        tools_obj = self.tools
        enabled = {tool['name']: tool for tool in tools_obj.definitions()}
        effective_identity = dict(identity or {})
        if readonly:
            effective_identity['scopes'] = [
                scope for scope in (effective_identity.get('scopes') or []) if scope != 'hub:write'
            ]
        caller_scopes = set(effective_identity.get('scopes') or [])
        started = time.monotonic()
        deadline = started + self.max_wall_seconds
        state_lock = threading.Lock()
        state: dict = {'calls': 0, 'seq': 0, 'scope_scopes': None}
        audit_log: list[dict] = []
        recorded_seqs: set[int] = set()

        def _audit_snapshot() -> list[dict]:
            with state_lock:
                return sorted((dict(entry) for entry in audit_log), key=lambda item: item['seq'])

        def _record_audit(seq: int, tool_name: str, mutating: bool, status: int, ok: bool, duration_ms: int) -> None:
            with state_lock:
                if seq in recorded_seqs:
                    return
                recorded_seqs.add(seq)
                audit_log.append({
                    'seq': seq,
                    'name': tool_name,
                    'mutating': mutating,
                    'status': status,
                    'ok': ok,
                    'duration_ms': duration_ms,
                })

        def _check_deadline() -> None:
            if time.monotonic() > deadline:
                raise TimeoutError(f'Execution wall-clock limit exceeded ({self.max_wall_seconds:g}s)')

        def _prepare_call(name, params=None) -> tuple[str, dict, dict, list[str], bool]:
            _check_deadline()
            if not isinstance(name, str) or not name.strip():
                raise ValueError('call_tool name must be a non-empty string')
            tool_name = name.strip()
            if tool_name in META_TOOL_NAMES:
                raise ValueError(f'Code Mode meta-tool cannot be called inside execute: {tool_name}')
            definition = enabled.get(tool_name)
            if definition is None:
                raise ValueError(f'Unknown or disabled tool: {tool_name}')
            if params is None:
                call_args = {}
            elif isinstance(params, dict):
                call_args = _normalize_json(params)
            else:
                raise ValueError('call_tool params must be a dict or None')
            if readonly:
                rejection = _check_readonly_call(tool_name, definition, call_args)
                if rejection is not None:
                    raise PermissionError(rejection)
            required = list(definition.get('scopes') or [])
            missing = [scope for scope in required if scope not in caller_scopes]
            if missing:
                with state_lock:
                    state['scope_scopes'] = required
                raise PermissionError(f'insufficient_scope: missing {", ".join(missing)}')
            return tool_name, definition, call_args, required, _tool_is_mutating(tool_name, definition, call_args)

        def _reserve_specs(specs: list[tuple[str, dict, dict, list[str], bool]]) -> list[tuple[int, str, dict, dict, list[str], bool]]:
            with state_lock:
                if state['calls'] + len(specs) > self.max_tool_calls:
                    raise RuntimeError(f'Tool call limit exceeded (max {self.max_tool_calls} calls per execution)')
                reserved = []
                for spec in specs:
                    state['calls'] += 1
                    state['seq'] += 1
                    reserved.append((state['seq'], *spec))
                return reserved

        def _execute_reserved(seq: int, tool_name: str, definition: dict, call_args: dict, required: list[str], mutating: bool):
            if time.monotonic() > deadline:
                _record_audit(seq, tool_name, mutating, 408, False, 0)
                raise TimeoutError(f'Execution wall-clock limit exceeded ({self.max_wall_seconds:g}s)')
            t0 = time.monotonic()
            try:
                raw_result = hub_mcp_tools.call_tool(tools_obj, tool_name, call_args, effective_identity)
            except KNOWN_TOOL_ERRORS as error:
                elapsed = int((time.monotonic() - t0) * 1000)
                status = int(getattr(error, 'status', 400) or 400)
                _record_audit(seq, tool_name, mutating, status, False, elapsed)
                message = _sanitize_error(getattr(error, 'message', None) or str(error))
                if status == 403:
                    if readonly:
                        raise PermissionError(f'{message}; call execute instead.')
                    with state_lock:
                        state['scope_scopes'] = list(set(required) | {'hub:write'})
                    raise PermissionError(f'insufficient_scope: {message}')
                raise RuntimeError(message)
            except Exception:
                elapsed = int((time.monotonic() - t0) * 1000)
                _record_audit(seq, tool_name, mutating, 500, False, elapsed)
                raise RuntimeError(f'Tool {tool_name} failed')
            elapsed = int((time.monotonic() - t0) * 1000)
            _record_audit(seq, tool_name, mutating, 200, True, elapsed)
            return _normalize_json(raw_result)

        def bridge_call_tool(name, params=None):
            spec = _prepare_call(name, params)
            seq, tool_name, definition, call_args, required, mutating = _reserve_specs([spec])[0]
            return _execute_reserved(seq, tool_name, definition, call_args, required, mutating)

        def bridge_call_tools_parallel(calls):
            _check_deadline()
            if not isinstance(calls, (list, tuple)):
                raise ValueError('call_tools_parallel requires a list of call objects')
            if not calls:
                return []
            prepared: list[tuple[str, dict, dict, list[str], bool]] = []
            for item in calls:
                if isinstance(item, dict):
                    unknown_keys = set(item.keys()) - {'name', 'params'}
                    if unknown_keys:
                        raise ValueError(f'call_tools_parallel item has unsupported keys: {", ".join(sorted(unknown_keys))}')
                    if 'name' not in item:
                        raise ValueError('call_tools_parallel item requires name')
                    item_name = item.get('name')
                    item_params = item.get('params')
                elif isinstance(item, (list, tuple)) and 1 <= len(item) <= 2:
                    item_name = item[0]
                    item_params = item[1] if len(item) == 2 else None
                else:
                    raise ValueError('Each call_tools_parallel item must be {"name": ..., "params": {...}}')
                prepared.append(_prepare_call(item_name, item_params))

            reserved = _reserve_specs(prepared)
            max_workers = min(self.max_parallel_workers, len(reserved))
            results: list = [None] * len(reserved)
            errors: list[tuple[int, Exception]] = []
            inflight_started: dict[int, tuple[int, str, bool, float]] = {}

            def _run_one(idx: int, item_spec):
                seq, tool_name, definition, call_args, required, mutating = item_spec
                with state_lock:
                    inflight_started[idx] = (seq, tool_name, mutating, time.monotonic())
                return _execute_reserved(seq, tool_name, definition, call_args, required, mutating)

            pool_exec = concurrent.futures.ThreadPoolExecutor(max_workers=max_workers)
            try:
                futures = [pool_exec.submit(_run_one, idx, spec) for idx, spec in enumerate(reserved)]
                remaining = max(0.001, deadline - time.monotonic())
                done, not_done = concurrent.futures.wait(futures, timeout=remaining)
                if not_done:
                    for fut in not_done:
                        fut.cancel()
                    # Give any already-running call a brief moment to settle its audit record
                    concurrent.futures.wait(not_done, timeout=0.05)
                    now_mono = time.monotonic()
                    for idx, fut in enumerate(futures):
                        if not fut.done():
                            seq, tool_name, _, _, mutating = reserved[idx][0], reserved[idx][1], reserved[idx][2], reserved[idx][3], reserved[idx][5]
                            with state_lock:
                                info = inflight_started.get(idx)
                            if info is not None:
                                _record_audit(seq, tool_name, mutating, 408, False, int((now_mono - info[3]) * 1000))
                    raise TimeoutError(f'Execution wall-clock limit exceeded ({self.max_wall_seconds:g}s)')
                for idx, fut in enumerate(futures):
                    try:
                        results[idx] = fut.result()
                    except Exception as error:
                        errors.append((idx, error))
            finally:
                pool_exec.shutdown(wait=False, cancel_futures=True)

            if errors:
                for _, err in errors:
                    if isinstance(err, (PermissionError, TimeoutError)):
                        raise err
                raise errors[0][1]
            return results

        pool = self._get_pool()
        limits = {
            'max_feed_duration_secs': self.max_wall_seconds,
            'max_turn_duration_secs': min(self.max_duration_secs, self.max_wall_seconds),
            'max_memory': self.max_memory,
            'max_recursion_depth': self.max_recursion_depth,
            'max_suspensions': self.max_tool_calls * 2 + 50,
            'max_total_sleep_secs': 0.0,
        }
        printer = _monty.CollectString()
        try:
            with pool.checkout(limits=limits) as session:
                output = session.feed_run(
                    code,
                    external_lookup={
                        'call_tool': bridge_call_tool,
                        'call_tools_parallel': bridge_call_tools_parallel,
                    },
                    print_callback=printer,
                )
        except (_monty.MontySyntaxError, _monty.MontyTypingError, _monty.MontyConversionError, _monty.MontyConfigurationError) as error:
            duration_ms = int((time.monotonic() - started) * 1000)
            stdout = self._bounded_stdout(printer)
            msg = _sanitize_error(str(error))
            if isinstance(error, _monty.MontySyntaxError) and ('return' in msg.lower() or 'await' in msg.lower()):
                msg += ' (note: call_tool is synchronous; leave the final expression without async/await)'
            prefix = 'Syntax error: ' if isinstance(error, _monty.MontySyntaxError) else ''
            raise CodeModeError(
                f'{prefix}{msg}',
                400,
                tool_calls=_audit_snapshot(),
                duration_ms=duration_ms,
                stdout=stdout,
            )
        except _monty.MontyRuntimeError as error:
            duration_ms = int((time.monotonic() - started) * 1000)
            stdout = self._bounded_stdout(printer)
            audit_snapshot = _audit_snapshot()
            with state_lock:
                scope_scopes = state['scope_scopes']
            if scope_scopes and 'insufficient_scope' in str(error):
                raise InsufficientScopeError(
                    scope_scopes,
                    tool_calls=audit_snapshot,
                    duration_ms=duration_ms,
                    stdout=stdout,
                )
            raw_msg = str(error)
            msg = _sanitize_error(raw_msg)
            if "can't be awaited" in msg.lower():
                msg += ' (note: call_tool is synchronous; do not use await)'
            is_timeout = (
                'TimeoutError' in raw_msg
                or 'wall-clock limit' in msg.lower()
                or 'time limit' in msg.lower()
                or 'timed out' in msg.lower()
                or (time.monotonic() - started >= self.max_wall_seconds)
            )
            raise CodeModeError(
                msg,
                408 if is_timeout else 400,
                tool_calls=audit_snapshot,
                duration_ms=duration_ms,
                stdout=stdout,
            )
        except _monty.MontyError as error:
            duration_ms = int((time.monotonic() - started) * 1000)
            stdout = self._bounded_stdout(printer)
            audit_snapshot = _audit_snapshot()
            fatal_pool_err = isinstance(error, (_monty.MontyShutdown, _monty.MontyConnectError, _monty.MontyRefusedError))
            if fatal_pool_err or not self._pool_is_healthy(pool):
                self._reset_pool(expected_pool=pool)
            raise CodeModeError(
                f'Sandbox error: {_sanitize_error(str(error))}',
                500,
                tool_calls=audit_snapshot,
                duration_ms=duration_ms,
                stdout=stdout,
            )

        duration_ms = int((time.monotonic() - started) * 1000)
        stdout = self._bounded_stdout(printer)
        audit_snapshot = _audit_snapshot()
        response = {
            'result': _normalize_json(output),
            'tool_calls': audit_snapshot,
            'tool_call_count': len(audit_snapshot),
            'duration_ms': duration_ms,
        }
        if stdout:
            response['stdout'] = stdout
        if output is None and not stdout:
            response['hint'] = 'Script returned None; place your compact result dict/list as the final expression (no top-level return).'
        return response
