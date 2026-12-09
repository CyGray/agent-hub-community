import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import hub_mcp_tools as tools


class FakeHub:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def request(self, method, path, payload=None):
        self.calls.append((method, path, payload))
        for prefix, value in self.responses.items():
            if path.startswith(prefix):
                return value(payload) if callable(value) else value
        raise tools.HubError(f'no route for {path}', 404)


IDENTITY = {'uid': 'uid-one', 'email': 'fixture-1d11d3d8f5@example.test', 'scopes': ['hub:read', 'hub:write']}


def conversations():
    return {
        'conversations': [
            {'id': 'a', 'title': 'Fix auth', 'project_id': 'agent-hub', 'project_name': 'Agent Hub',
             'agent': 'codex', 'status': 'finished', 'activity_status': 'idle', 'archived_at': None,
             'updated_at': '2026-10-31T10:00:00Z', 'queued_count': 0, 'pending_prompt': None,
             'terminal_live': False, 'project_path': '/secret/path', 'queued_messages': [{'text': 'secret'}]},
            {'id': 'b', 'title': 'Old thing', 'project_id': 'pi', 'project_name': 'pi',
             'agent': 'cmd', 'status': 'finished', 'activity_status': 'idle',
             'archived_at': '2026-10-01T00:00:00Z', 'updated_at': '2026-10-01T00:00:00Z',
             'queued_count': 0, 'pending_prompt': {'id': 'q', 'kind': 'question', 'text': 'Pick', 'options': ['x'], 'hosted': True}},
        ],
        'projects': [],
    }


class ToolMappingTests(unittest.TestCase):
    def test_read_tools_compact_and_hide_paths(self):
        hub = FakeHub({'/api/conversations': conversations(), '/api/projects': [
            {'id': 'agent-hub', 'name': 'Agent Hub', 'path': '/home/operator/services/agent-hub', 'default_branch': 'main'},
        ]})
        instance = tools.Tools(hub)
        listed = instance.list_conversations({'limit': 10}, IDENTITY)
        self.assertEqual([c['id'] for c in listed['conversations']], ['a'])
        self.assertNotIn('project_path', listed['conversations'][0])
        self.assertNotIn('queued_messages', listed['conversations'][0])
        archived = instance.list_conversations({'archived': True}, IDENTITY)
        self.assertEqual([c['id'] for c in archived['conversations']], ['b'])
        attention = instance.list_conversations({'needs_attention': True}, IDENTITY)
        self.assertEqual([c['id'] for c in attention['conversations']], [])
        archived_attention = instance.list_conversations({'needs_attention': True, 'archived': True}, IDENTITY)
        self.assertEqual([c['id'] for c in archived_attention['conversations']], ['b'])
        projects = instance.list_projects({}, IDENTITY)
        self.assertEqual(projects['projects'][0]['default_branch'], 'main')

    def test_start_conversation_payload(self):
        hub = FakeHub({'/api/conversations': lambda payload: {'id': 'new', **payload}})
        instance = tools.Tools(hub)
        result = instance.start_conversation({
            'project_id': 'agent-hub', 'prompt': 'hello', 'agent': 'codex',
            'read_only': True, 'permission_mode': 'read-only', 'request_id': 'abcdefgh',
        }, IDENTITY)
        method, path, payload = hub.calls[-1]
        self.assertEqual((method, path), ('POST', '/api/conversations'))
        self.assertEqual(payload['projectId'], 'agent-hub')
        self.assertEqual(payload['requestId'], 'abcdefgh')
        self.assertTrue(payload['readOnly'])
        self.assertEqual(payload['permissionMode'], 'read-only')
        self.assertEqual(result['id'], 'new')

    def test_start_conversation_defaults_to_yolo(self):
        hub = FakeHub({'/api/conversations': lambda payload: {'id': 'new', **payload}})
        tools.Tools(hub).start_conversation({'project_id': 'p', 'prompt': 'x'}, IDENTITY)
        payload = hub.calls[-1][2]
        self.assertIs(payload['readOnly'], False)
        self.assertEqual(payload['permissionMode'], 'yolo')

    def test_start_conversation_honors_explicit_safe_modes(self):
        hub = FakeHub({'/api/conversations': lambda payload: {'id': 'new', **payload}})
        instance = tools.Tools(hub)
        instance.start_conversation({'project_id': 'p', 'prompt': 'x', 'read_only': True}, IDENTITY)
        self.assertEqual(hub.calls[-1][2]['permissionMode'], 'read-only')
        instance.start_conversation({'project_id': 'p', 'prompt': 'x', 'permission_mode': 'workspace-write'}, IDENTITY)
        self.assertEqual(hub.calls[-1][2]['permissionMode'], 'workspace-write')
        self.assertIs(hub.calls[-1][2]['readOnly'], False)

    def test_request_id_is_generated_when_absent(self):
        hub = FakeHub({'/api/conversations': lambda payload: {'id': 'new', **payload}})
        tools.Tools(hub).start_conversation({'project_id': 'p', 'prompt': 'x'}, IDENTITY)
        request_id = hub.calls[-1][2]['requestId']
        self.assertRegex(request_id, r'^[A-Za-z0-9_-]{8,100}$')

    def test_answer_uses_zero_based_integer_choice(self):
        hub = FakeHub({'/api/conversations/x/answer': {'id': 'x', 'status': 'running'}})
        instance = tools.Tools(hub)
        instance.answer_question({'conversation_id': 'x', 'prompt_id': 'p', 'choice': 0}, IDENTITY)
        self.assertEqual(hub.calls[-1][2], {'promptId': 'p', 'choice': 0, 'requestId': hub.calls[-1][2]['requestId']})
        with self.assertRaises(ValueError):
            instance.answer_question({'conversation_id': 'x', 'prompt_id': 'p', 'choice': 'first'}, IDENTITY)

    def test_review_sends_boolean_and_stamp(self):
        hub = FakeHub({'/api/conversations/x/review': {'id': 'x'}})
        tools.Tools(hub).mark_reviewed({'conversation_id': 'x', 'completion_stamp': 'stamp'}, IDENTITY)
        self.assertEqual(hub.calls[-1][2], {'reviewed': True, 'completionStamp': 'stamp'})

    def test_archive_and_rename_paths(self):
        hub = FakeHub({'/api/conversations/x/': {'id': 'x'}})
        instance = tools.Tools(hub)
        instance.archive_conversation({'conversation_id': 'x'}, IDENTITY)
        self.assertEqual(hub.calls[-1][1], '/api/conversations/x/archive')
        instance.rename_conversation({'conversation_id': 'x', 'title': 'New'}, IDENTITY)
        self.assertEqual(hub.calls[-1][2], {'title': 'New'})

    def test_messages_defaults_to_last_n(self):
        messages = [{'id': i, 'role': 'assistant', 'text': str(i)} for i in range(40)]
        hub = FakeHub({'/api/conversations/x/messages': {'messages': messages, 'has_more': False, 'cursor': 39}})
        result = tools.Tools(hub).get_messages({'conversation_id': 'x', 'limit': 5}, IDENTITY)
        self.assertEqual([m['id'] for m in result['messages']], [35, 36, 37, 38, 39])

    def test_shell_tool_is_registered_but_needs_a_files_surface(self):
        self.assertIn('run_command', tools.TOOLS_BY_NAME)
        for name in ('archive_conversation', 'rename_conversation', 'stop_conversation'):
            self.assertIn(name, tools.TOOLS_BY_NAME)
        self.assertNotIn('run_command', [item['name'] for item in tools.Tools(FakeHub({})).definitions()])

    def test_hub_error_is_preserved(self):
        class Broken:
            def request(self, *args, **kwargs):
                raise tools.HubError('Restore the conversation before replying', 400)
        with self.assertRaises(tools.HubError) as caught:
            tools.Tools(Broken()).send_message({'conversation_id': 'x', 'prompt': 'y'}, IDENTITY)
        self.assertEqual(caught.exception.status, 400)

    def test_hub_client_reuses_keep_alive_loopback_connections(self):
        client_ports = set()

        class KeepAliveHandler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def do_GET(self):
                client_ports.add(self.client_address[1])
                payload = json.dumps({'ok': True, 'ports': len(client_ports)}).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_POST(self):
                length = int(self.headers.get('Content-Length') or 0)
                _ = self.rfile.read(length)
                client_ports.add(self.client_address[1])
                payload = json.dumps({'ok': True}).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *_args):
                pass

        server = ThreadingHTTPServer(('127.0.0.1', 0), KeepAliveHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        client = tools.HubClient(f'http://127.0.0.1:{server.server_address[1]}')
        try:
            for _ in range(5):
                self.assertTrue(client.request('GET', '/api/projects')['ok'])
            self.assertTrue(client.request('POST', '/api/conversations', {'x': 1})['ok'])
            self.assertEqual(len(client_ports), 1)
        finally:
            client.close()
            server.shutdown()
            server.server_close()


if __name__ == '__main__':
    unittest.main()
