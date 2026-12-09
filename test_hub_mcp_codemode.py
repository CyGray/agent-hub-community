import json
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import hub_mcp
import hub_mcp_codemode as codemode
import hub_mcp_files as files_module
import hub_mcp_tools as tools


IDENTITY_RW = {'uid': 'uid-one', 'email': 'fixture-1d11d3d8f5@example.test', 'scopes': ['hub:read', 'hub:write']}
IDENTITY_RO = {'uid': 'uid-one', 'email': 'fixture-1d11d3d8f5@example.test', 'scopes': ['hub:read']}


class FakeHub:
    def __init__(self):
        self.calls = []
        self.projects = [
            {'id': 'agent-hub', 'name': 'Agent Hub', 'path': '/home/operator/services/agent-hub', 'default_branch': 'main'},
            {'id': 'sample-app', 'name': 'sample-app', 'path': '/home/operator/projects/sample-app', 'default_branch': 'main'},
        ]
        self.conversations = [
            {'id': 'task-1', 'title': 'Fix OAuth', 'project_id': 'agent-hub', 'project_name': 'Agent Hub',
             'agent': 'claude', 'status': 'running', 'activity_status': 'working', 'archived_at': None},
            {'id': 'task-2', 'title': 'Check UI', 'project_id': 'sample-app', 'project_name': 'sample-app',
             'agent': 'agy', 'status': 'finished', 'activity_status': 'idle', 'archived_at': None},
        ]

    def request(self, method, path, payload=None):
        self.calls.append((method, path, payload))
        if method == 'GET' and path == '/api/projects':
            return {'projects': self.projects}
        if method == 'GET' and path == '/api/conversations':
            return {'conversations': self.conversations}
        if method == 'POST' and path == '/api/conversations':
            return {'id': 'task-new', 'project_id': payload['projectId'], 'title': payload['prompt'][:20], 'status': 'running'}
        if path == '/api/health':
            return {'status': 'ready', 'ready': True}
        raise tools.HubError(f'Unexpected internal call to http://127.0.0.1:8787{path} with Bearer secret_tok_123', 502)


class CodeModeTests(unittest.TestCase):
    def setUp(self):
        self.hub = FakeHub()
        self.tools = tools.Tools(self.hub, server_info={
            'name': hub_mcp.SERVER_NAME,
            'version': hub_mcp.SERVER_VERSION,
            'protocol_versions': list(hub_mcp.SUPPORTED_VERSIONS),
            'code_mode': True,
        })
        self.cm = codemode.CodeMode(lambda: self.tools, {'max_duration_secs': 2.0, 'max_tool_calls': 10})

    def tearDown(self):
        self.cm.close()

    def test_surface_and_token_footprint_reduction(self):
        legacy_tools = hub_mcp.public_tool_list(tools.TOOL_DEFINITIONS)
        cm_tools = hub_mcp.public_tool_list(self.cm.definitions())
        self.assertEqual([t['name'] for t in cm_tools], ['search', 'execute_readonly', 'execute'])
        legacy_bytes = len(json.dumps(legacy_tools, ensure_ascii=False))
        cm_bytes = len(json.dumps(cm_tools, ensure_ascii=False))
        reduction = 1.0 - (cm_bytes / legacy_bytes)
        self.assertGreater(reduction, 0.85, f'Expected >85% reduction, got {reduction:.2%}')

    def test_annotations_match_mcp_spec_for_gemini_claude_chatgpt(self):
        by_name = {entry['name']: entry for entry in hub_mcp.public_tool_list(self.cm.definitions())}
        for name, expected_ann, expected_scopes in (
            ('search', {'title': 'Search Agent Hub Tools', 'readOnlyHint': True, 'destructiveHint': False,
                        'idempotentHint': True, 'openWorldHint': False}, ['hub:read']),
            ('execute_readonly', {'title': 'Run Read-Only Agent Hub Script', 'readOnlyHint': True, 'destructiveHint': False,
                                  'idempotentHint': True, 'openWorldHint': False}, ['hub:read']),
            ('execute', {'title': 'Run Agent Hub Action Script', 'readOnlyHint': False, 'destructiveHint': True,
                         'idempotentHint': False, 'openWorldHint': True}, ['hub:read', 'hub:write']),
        ):
            self.assertEqual(by_name[name]['annotations'], expected_ann, name)
            self.assertEqual(by_name[name]['securitySchemes'], [{'type': 'oauth2', 'scopes': expected_scopes}], name)

        for tool in tools.TOOL_DEFINITIONS:
            ann = tool['annotations']
            self.assertIn('openWorldHint', ann, tool['name'])
            self.assertIn('idempotentHint', ann, tool['name'])
            if ann.get('readOnlyHint') is True:
                self.assertIs(ann['destructiveHint'], False, tool['name'])
                self.assertIs(ann['idempotentHint'], True, tool['name'])

    def test_search_filtering_pagination_and_inline_schemas(self):
        res = self.cm.call_tool('search', {'query': 'conversation', 'read_only': True, 'limit': 50}, IDENTITY_RW)
        names = [t['name'] for t in res['tools']]
        self.assertIn('list_conversations', names)
        self.assertNotIn('start_conversation', names)
        self.assertTrue(all(t['execution_tool'] == 'execute_readonly' for t in res['tools']))
        self.assertNotIn('inputSchema', res['tools'][0])

        inline = self.cm.call_tool('search', {'query': 'project', 'include_schemas': True, 'limit': 50}, IDENTITY_RW)
        self.assertLessEqual(inline['limit'], 10)
        self.assertLessEqual(len(inline['tools']), 10)
        self.assertIn('inputSchema', inline['tools'][0])
        self.assertIn('description', inline['tools'][0])

        paged = self.cm.call_tool('search', {'limit': 3, 'offset': 2}, IDENTITY_RW)
        self.assertEqual(len(paged['tools']), 3)
        self.assertEqual(paged['offset'], 2)

    def test_search_names_returns_exact_schemas_and_hides_disabled_tools(self):
        lookup = self.cm.call_tool('search', {
            'names': ['list_projects', 'start_conversation', 'get_codegraph', 'run_command', 'nonexistent_tool'],
        }, IDENTITY_RW)
        schemas = lookup['schemas']
        self.assertEqual(schemas['list_projects']['execution_tool'], 'execute_readonly')
        self.assertEqual(schemas['start_conversation']['execution_tool'], 'execute')
        # files/shell disabled on self.tools -> run_command and get_codegraph are omitted
        self.assertNotIn('run_command', schemas)
        self.assertNotIn('get_codegraph', schemas)
        self.assertEqual(set(lookup['unknown']), {'get_codegraph', 'run_command', 'nonexistent_tool'})

        with self.assertRaises(ValueError) as caught:
            self.cm.call_tool('search', {'names': ['list_proj']}, IDENTITY_RW)
        self.assertIn('did you mean', str(caught.exception))

    def test_discovery_and_execute_readonly_multistep_workflow(self):
        discovered = self.cm.call_tool('search', {'query': 'list_projects', 'include_schemas': True}, IDENTITY_RW)
        self.assertEqual(discovered['tools'][0]['name'], 'list_projects')

        res = self.cm.call_tool('execute_readonly', {
            'code': (
                'projects = call_tool("list_projects", {})["projects"]\n'
                'counts = {}\n'
                'for p in projects:\n'
                '    convs = call_tool("list_conversations", {"project_id": p["id"]})["conversations"]\n'
                '    counts[p["id"]] = [c["id"] for c in convs]\n'
                'print("projects=" + str(len(projects)))\n'
                '{"project_count": len(projects), "conversations": counts}\n'
            ),
        }, IDENTITY_RO)
        self.assertEqual(res['result'], {'project_count': 2, 'conversations': {'agent-hub': ['task-1'], 'sample-app': ['task-2']}})
        self.assertEqual(res['tool_call_count'], 3)
        self.assertEqual(len(res['tool_calls']), 3)
        self.assertEqual([entry['seq'] for entry in res['tool_calls']], [1, 2, 3])
        self.assertEqual([entry['name'] for entry in res['tool_calls']], ['list_projects', 'list_conversations', 'list_conversations'])
        self.assertTrue(all(entry['ok'] and entry['status'] == 200 and not entry['mutating'] for entry in res['tool_calls']))
        self.assertEqual(res['stdout'], 'projects=2\n')
        self.assertIsInstance(res['duration_ms'], int)

        none_res = self.cm.call_tool('execute_readonly', {'code': 'x = 1 + 2'}, IDENTITY_RO)
        self.assertIsNone(none_res['result'])
        self.assertIn('hint', none_res)

    def test_execute_readonly_blocks_writes_and_strips_write_scope(self):
        with tempfile.TemporaryDirectory() as tmp:
            files = files_module.Files({
                'file_access': True,
                'shell_access': True,
                'command_timeout': 5,
                'max_command_timeout': 10,
                'max_read_bytes': 10000,
                'max_write_bytes': 10000,
                'max_output_bytes': 10000,
            })
            full_tools = tools.Tools(self.hub, files=files, workflow=object(), workspaces=object())
            seen_identities = []
            seen_codegraph = []

            def fake_call_tool(tools_obj, tool_name, call_args, ident):
                seen_identities.append((tool_name, list(ident.get('scopes') or [])))
                if tool_name in ('get_codegraph', 'workspace_codegraph'):
                    seen_codegraph.append((tool_name, call_args))
                    return {'ok': True, 'mode': call_args.get('mode', 'explore')}
                raise AssertionError(f'Handler should not have been invoked for {tool_name}')

            cm = codemode.CodeMode(full_tools, {'max_duration_secs': 2.0})
            try:
                blocked_calls = [
                    ('start_conversation', {'project_id': 'agent-hub', 'prompt': 'hi'}),
                    ('send_message', {'conversation_id': 'task-1', 'prompt': 'hi'}),
                    ('edit_file', {'project_id': 'agent-hub', 'path': 'a.py', 'edits': []}),
                    ('write_file', {'path': os.path.join(tmp, 'x.txt'), 'content': 'bad'}),
                    ('run_command', {'command': 'echo nope'}),
                    ('archive_conversation', {'conversation_id': 'task-1'}),
                    ('stop_conversation', {'conversation_id': 'task-1'}),
                    ('cancel_workflow', {'workflow_id': 'wf-1'}),
                    ('get_codegraph', {'project_id': 'agent-hub', 'mode': 'query', 'query': 'foo', 'initialize_if_missing': True}),
                    ('workspace_codegraph', {'workspace_id': 'ws-1', 'mode': 'query', 'query': 'foo', 'initialize_if_missing': True}),
                ]
                orig = tools.call_tool
                tools.call_tool = fake_call_tool
                try:
                    for name, params in blocked_calls:
                        with self.subTest(tool=name):
                            with self.assertRaises(codemode.CodeModeError) as caught:
                                cm.execute_readonly({'code': f'call_tool({name!r}, {params!r})'}, IDENTITY_RW)
                            self.assertEqual(caught.exception.status, 400)
                            self.assertIn('execute', caught.exception.message)
                    self.assertEqual(seen_identities, [])

                    # Read-only codegraph queries are allowed with hub:write stripped
                    res = cm.execute_readonly({
                        'code': (
                            'a = call_tool("get_codegraph", {"project_id": "agent-hub", "mode": "query", "query": "Auth"})\n'
                            'b = call_tool("workspace_codegraph", {"workspace_id": "ws-1", "initialize_if_missing": False})\n'
                            '{"a": a, "b": b}\n'
                        ),
                    }, IDENTITY_RW)
                    self.assertEqual(res['tool_call_count'], 2)
                    self.assertEqual(len(res['tool_calls']), 2)
                    self.assertTrue(all(not entry['mutating'] for entry in res['tool_calls']))
                    self.assertEqual(seen_identities, [
                        ('get_codegraph', ['hub:read']),
                        ('workspace_codegraph', ['hub:read']),
                    ])
                finally:
                    tools.call_tool = orig
            finally:
                cm.close()

    def test_execute_runs_writes_and_enforces_scopes_without_leaking_tokens(self):
        with self.assertRaises(codemode.InsufficientScopeError) as caught:
            self.cm.execute({'code': 'call_tool("start_conversation", {"project_id": "agent-hub", "prompt": "hi"})'}, IDENTITY_RO)
        self.assertEqual(caught.exception.status, 403)
        self.assertIn('hub:write', caught.exception.scopes)

        profile = self.cm.execute_readonly({'code': 'call_tool("get_profile", {})'}, IDENTITY_RO)
        self.assertEqual(profile['result']['email'], 'fixture-1d11d3d8f5@example.test')

        created = self.cm.execute({
            'code': (
                'projects = call_tool("list_projects", {})["projects"]\n'
                'conv = call_tool("start_conversation", {"project_id": projects[0]["id"], "prompt": "Audit code"})\n'
                '{"started": conv["id"], "project": conv["project_id"]}\n'
            ),
        }, IDENTITY_RW)
        self.assertEqual(created['result'], {'started': 'task-new', 'project': 'agent-hub'})
        self.assertEqual(created['tool_call_count'], 2)
        self.assertEqual([e['mutating'] for e in created['tool_calls']], [False, True])

    def test_sandbox_security_boundaries_and_error_sanitization(self):
        blocked_scripts = [
            ('os_environ', 'import os\nos.environ'),
            ('os_getenv', 'import os\nos.getenv("HOME")'),
            ('os_listdir', 'import os\nos.listdir("/")'),
            ('open_passwd', 'open("/etc/passwd").read()'),
            ('pathlib_read', 'from pathlib import Path\nPath("/etc/passwd").read_text()'),
            ('urllib', 'import urllib.request\nurllib.request.urlopen("http://127.0.0.1:8787")'),
            ('socket', 'import socket\nsocket.socket()'),
            ('subprocess', 'import subprocess\nsubprocess.run(["id"])'),
            ('sleep', 'import time\ntime.sleep(2)'),
            ('recursion', 'def f(n):\n    return f(n + 1)\nf(0)'),
            ('memory', 'x = "a" * 100_000_000\nlen(x)'),
            ('infinite_loop', 'while True:\n    pass'),
        ]
        for label, code in blocked_scripts:
            with self.subTest(probe=label):
                with self.assertRaises(codemode.CodeModeError):
                    self.cm.execute_readonly({'code': code}, IDENTITY_RO)

        # Max tool calls cap (set to 10 in setUp)
        with self.assertRaises(codemode.CodeModeError) as caught:
            self.cm.execute_readonly({'code': '[call_tool("list_projects", {}) for _ in range(15)]'}, IDENTITY_RO)
        self.assertIn('Tool call limit exceeded', caught.exception.message)

        # Meta-tools cannot be invoked inside sandbox
        for meta_name in ('search', 'execute_readonly', 'execute'):
            with self.assertRaises(codemode.CodeModeError):
                self.cm.execute_readonly({'code': f'call_tool({meta_name!r}, {{}})'}, IDENTITY_RO)

        # Code size limit
        with self.assertRaises(ValueError):
            self.cm.execute_readonly({'code': 'x = 1\n' * 10000}, IDENTITY_RO)

        # Sanitized internal URLs and bearer tokens on hub errors
        with self.assertRaises(codemode.CodeModeError) as caught:
            self.cm.execute_readonly({'code': 'call_tool("get_conversation", {"conversation_id": "missing"})'}, IDENTITY_RO)
        self.assertNotIn('127.0.0.1:8787', caught.exception.message)
        self.assertNotIn('secret_tok_123', caught.exception.message)
        self.assertIn('[internal]', caught.exception.message)
        self.assertIn('Bearer [redacted]', caught.exception.message)

        # Helpful hint when using await
        with self.assertRaises(codemode.CodeModeError) as caught:
            self.cm.execute_readonly({'code': 'await call_tool("list_projects", {})'}, IDENTITY_RO)
        self.assertIn('synchronous', caught.exception.message)

    def test_call_tools_parallel_speedup_order_cap_and_audit(self):
        active = 0
        peak = 0
        lock = threading.Lock()
        orig = tools.call_tool

        def slow_call(tools_obj, tool_name, call_args, ident):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            try:
                time.sleep(0.12)
                return {'tool': tool_name, 'idx': call_args.get('idx')}
            finally:
                with lock:
                    active -= 1

        tools.call_tool = slow_call
        try:
            started = time.monotonic()
            res = self.cm.execute_readonly({
                'code': (
                    'specs = [{"name": "list_projects", "params": {"idx": i}} for i in range(9)]\n'
                    'out = call_tools_parallel(specs)\n'
                    '[item["idx"] for item in out]\n'
                ),
            }, IDENTITY_RO)
            elapsed = time.monotonic() - started
        finally:
            tools.call_tool = orig

        self.assertEqual(res['result'], list(range(9)))
        self.assertLess(elapsed, 0.75)
        self.assertLessEqual(peak, 6)
        self.assertGreaterEqual(peak, 2)
        self.assertEqual(res['tool_call_count'], 9)
        self.assertEqual([e['seq'] for e in res['tool_calls']], list(range(1, 10)))

        # Reject mutating batch inside execute_readonly before executing any item
        invoked = []
        tools.call_tool = lambda *a: invoked.append(a[1])
        try:
            with self.assertRaises(codemode.CodeModeError):
                self.cm.execute_readonly({
                    'code': (
                        'call_tools_parallel(['
                        '{"name": "list_projects", "params": {}},'
                        '{"name": "start_conversation", "params": {"project_id": "agent-hub", "prompt": "hi"}}'
                        '])'
                    ),
                }, IDENTITY_RW)
            self.assertEqual(invoked, [])

            # Enforce max_tool_calls across batch
            with self.assertRaises(codemode.CodeModeError) as caught:
                self.cm.execute_readonly({
                    'code': 'call_tools_parallel([{"name": "list_projects", "params": {}} for _ in range(11)])',
                }, IDENTITY_RO)
            self.assertIn('Tool call limit exceeded', caught.exception.message)
        finally:
            tools.call_tool = orig

    def test_partial_tool_calls_audit_preserved_on_error_and_timeout(self):
        # Partial audit preserved when write commits before subsequent failure
        with self.assertRaises(codemode.CodeModeError) as caught:
            self.cm.execute({
                'code': (
                    'print("before write")\n'
                    'call_tool("start_conversation", {"project_id": "agent-hub", "prompt": "write first"})\n'
                    'call_tool("get_conversation", {"conversation_id": "missing"})\n'
                ),
            }, IDENTITY_RW)
        err = caught.exception
        self.assertEqual(err.status, 400)
        self.assertEqual(err.stdout, 'before write\n')
        self.assertEqual(len(err.tool_calls), 2)
        self.assertEqual(err.tool_calls[0]['name'], 'start_conversation')
        self.assertTrue(err.tool_calls[0]['mutating'])
        self.assertTrue(err.tool_calls[0]['ok'])
        self.assertEqual(err.tool_calls[0]['status'], 200)
        self.assertEqual(err.tool_calls[1]['name'], 'get_conversation')
        self.assertFalse(err.tool_calls[1]['ok'])
        self.assertEqual(err.tool_calls[1]['status'], 502)

        # Partial audit preserved on wall-clock timeout
        orig = tools.call_tool
        cm_fast = codemode.CodeMode(lambda: self.tools, {'max_duration_secs': 2.0, 'max_wall_seconds': 0.25, 'max_tool_calls': 10})
        try:
            def timed_call(tools_obj, tool_name, call_args, ident):
                if tool_name == 'get_conversation':
                    time.sleep(0.5)
                return orig(tools_obj, tool_name, call_args, ident)

            tools.call_tool = timed_call
            with self.assertRaises(codemode.CodeModeError) as caught_to:
                cm_fast.execute({
                    'code': (
                        'call_tool("start_conversation", {"project_id": "agent-hub", "prompt": "committed"})\n'
                        'call_tools_parallel([{"name": "get_conversation", "params": {"conversation_id": "task-1"}}])\n'
                    ),
                }, IDENTITY_RW)
            to_err = caught_to.exception
            self.assertEqual(to_err.status, 408)
            self.assertGreaterEqual(len(to_err.tool_calls), 1)
            self.assertEqual(to_err.tool_calls[0]['name'], 'start_conversation')
            self.assertTrue(to_err.tool_calls[0]['ok'])
            self.assertTrue(to_err.tool_calls[0]['mutating'])
        finally:
            tools.call_tool = orig
            cm_fast.close()

    def test_pool_not_reset_on_runtime_errors_or_healthy_pool(self):
        pool_before = self.cm._get_pool()
        with mock.patch.object(self.cm, '_reset_pool', wraps=self.cm._reset_pool) as reset_spy:
            for bad_code in ('def f(:\n  pass', '1 / 0'):
                with self.assertRaises(codemode.CodeModeError):
                    self.cm.execute_readonly({'code': bad_code}, IDENTITY_RO)
            reset_spy.assert_not_called()

            # Single-session MontyError when pool stays healthy must NOT reset shared pool
            class _FakeMontyError(Exception):
                pass

            class _FakeSession:
                def __init__(self, fail_once=False):
                    self.fail_once = fail_once
                def __enter__(self):
                    return self
                def __exit__(self, *args):
                    return False
                def feed_run(self, code, **_kwargs):
                    if self.fail_once:
                        raise _FakeMontyError('single session aborted')
                    return 2

            class _FakePool:
                def __init__(self):
                    self.calls = 0
                def checkout(self, **_kwargs):
                    self.calls += 1
                    return _FakeSession(fail_once=self.calls == 1)
                def __exit__(self, *_args):
                    return None

            fake_pool = _FakePool()
            self.cm._pool = fake_pool
            with (
                mock.patch.object(codemode._monty, 'MontyError', _FakeMontyError),
                mock.patch.object(self.cm, '_reset_pool', wraps=self.cm._reset_pool) as reset_spy,
            ):
                with self.assertRaises(codemode.CodeModeError) as caught:
                    self.cm.execute_readonly({'code': '1 + 1'}, IDENTITY_RO)
                self.assertEqual(caught.exception.status, 500)
                reset_spy.assert_not_called()
            self.assertIs(self.cm._pool, fake_pool)

            # Still executes cleanly on the same pool; then restore real pool
            ok_fake = self.cm.execute_readonly({'code': '1 + 1'}, IDENTITY_RO)
            self.assertEqual(ok_fake['result'], 2)

            self.cm._pool = pool_before
            ok = self.cm.execute_readonly({'code': '40 + 2'}, IDENTITY_RO)
            self.assertEqual(ok['result'], 42)


if __name__ == '__main__':
    unittest.main()
