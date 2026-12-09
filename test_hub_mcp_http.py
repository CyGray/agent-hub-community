import base64
import hashlib
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import hub_mcp
import hub_mcp_auth as auth
import hub_mcp_events as events_module
import hub_mcp_tools as tools

SECRET = 'whsec_' + base64.b64encode(b'k' * 32).decode()


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode()


def read_http(sock: socket.socket) -> bytes:
    data = b''
    while b'\r\n\r\n' not in data:
        chunk = sock.recv(4096)
        if not chunk:
            return data
        data += chunk
    head, _, rest = data.partition(b'\r\n\r\n')
    length = 0
    for line in head.split(b'\r\n')[1:]:
        name, _, value = line.partition(b':')
        if name.strip().lower() == b'content-length':
            length = int(value.strip())
    while len(rest) < length:
        chunk = sock.recv(4096)
        if not chunk:
            break
        rest += chunk
    return head + b'\r\n\r\n' + rest


class FakeIdentity:
    def verify(self, token, now=None):
        if token == 'bad':
            raise auth.AuthError('invalid_token', 'bad token', 401)
        return {'uid': 'uid-one', 'email': 'fixture-1d11d3d8f5@example.test', 'auth_time': int(time.time())}


class FakeHub:
    def request(self, method, path, payload=None):
        if path == '/api/projects':
            return {'projects': [{'id': 'agent-hub', 'name': 'Agent Hub', 'path': '/p', 'default_branch': 'main'}]}
        return {'id': 'x', 'title': 't', 'status': 'running', 'queued_count': 0}


def config(directory, *, code_mode=False):
    return {
        'issuer': 'https://hub.example', 'resource': 'https://hub.example/mcp',
        'hub_url': 'http://127.0.0.1:8787',
        'allowed_emails': ['fixture-1d11d3d8f5@example.test'], 'firebase': {'projectId': 'p', 'apiKey': 'k', 'authDomain': 'p.firebaseapp.com'},
        'allowed_redirects': [auth.CHATGPT_REDIRECT, auth.CLAUDE_REDIRECT], 'allow_loopback_redirects': True,
        'cimd_allowed_hosts': [], 'db_path': os.path.join(directory, 'mcp.sqlite3'),
        'events_path': os.path.join(directory, 'mcp-events.json'), 'events_enabled': False,
        'code_mode': code_mode,
        'workflow': {'coordinator': False, 'db_path': os.path.join(directory, 'workflows.sqlite3')},
        'workspaces': {'db_path': os.path.join(directory, 'workspaces.sqlite3'),
                       'workspace_root': os.path.join(directory, 'worktrees')},
        'listen_host': '127.0.0.1', 'listen_port': 0,
    }


class HttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.cfg = config(cls.tmp.name)
        cls.gateway = hub_mcp.Gateway(cls.cfg)
        cls.gateway.store.identity = FakeIdentity()
        cls.gateway.tools.hub = FakeHub()
        cls.gateway.tools = tools.Tools(cls.gateway.tools.hub, server_info={
            'name': hub_mcp.SERVER_NAME, 'version': hub_mcp.SERVER_VERSION,
            'protocol_versions': list(hub_mcp.SUPPORTED_VERSIONS), 'code_mode': False},
            workspaces=cls.gateway.workspaces)
        cls.gateway.events.hub = cls.gateway.tools.hub
        handler = type('Bound', (hub_mcp.Handler,), {'gateway': cls.gateway})
        cls.server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f'http://127.0.0.1:{cls.port}'

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.gateway.close()
        cls.gateway.store.db.close()
        cls.tmp.cleanup()

    def request(self, method, path, body=None, headers=None, form=False):
        data = None
        extra = dict(headers or {})
        if body is not None:
            if form:
                data = urllib.parse.urlencode(body).encode()
                extra['Content-Type'] = 'application/x-www-form-urlencoded'
            else:
                data = json.dumps(body).encode()
                extra['Content-Type'] = 'application/json'
        req = urllib.request.Request(self.base + path, data=data, headers=extra, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as response:
                return response.status, dict(response.headers), response.read()
        except urllib.error.HTTPError as error:
            return error.code, dict(error.headers), error.read()

    def token(self, scope='hub:write'):
        client = self.gateway.store.register_client({
            'redirect_uris': [auth.CHATGPT_REDIRECT], 'grant_types': ['authorization_code'], 'response_types': ['code'],
        })
        verifier = 'v' * 64
        request_id = self.gateway.store.create_pending({
            'client_id': client['client_id'], 'redirect_uri': auth.CHATGPT_REDIRECT, 'response_type': 'code',
            'state': 's', 'code_challenge': b64(hashlib.sha256(verifier.encode()).digest()),
            'code_challenge_method': 'S256', 'resource': 'https://hub.example/mcp', 'scope': scope,
        })
        redirect = self.gateway.store.approve(request_id, 'token', True)
        code = urllib.parse.parse_qs(urllib.parse.urlsplit(redirect).query)['code'][0]
        return self.gateway.store.exchange_code(code, client['client_id'], auth.CHATGPT_REDIRECT, verifier, 'https://hub.example/mcp')

    def test_metadata(self):
        status, _, body = self.request('GET', '/.well-known/oauth-authorization-server')
        self.assertEqual(status, 200)
        metadata = json.loads(body)
        self.assertEqual(metadata['issuer'], 'https://hub.example')
        self.assertEqual(metadata['token_endpoint_auth_methods_supported'], ['none', 'client_secret_post'])
        self.assertTrue(metadata['authorization_response_iss_parameter_supported'])
        status, _, body = self.request('GET', '/.well-known/oauth-protected-resource/mcp')
        self.assertEqual(json.loads(body)['resource'], 'https://hub.example/mcp')

    def test_register_and_authorize_redirect(self):
        status, _, body = self.request('POST', '/register', {'redirect_uris': [auth.CLAUDE_REDIRECT], 'response_types': ['code']})
        self.assertEqual(status, 201)
        client = json.loads(body)
        query = urllib.parse.urlencode({
            'client_id': client['client_id'], 'redirect_uri': auth.CLAUDE_REDIRECT, 'response_type': 'code',
            'state': 's', 'code_challenge': b64(hashlib.sha256(b'v' * 64).digest()), 'code_challenge_method': 'S256',
            'resource': 'https://hub.example/mcp', 'scope': 'hub:read',
        })
        req = urllib.request.Request(self.base + '/authorize?' + query)
        opener = urllib.request.build_opener(NoRedirect)
        with self.assertRaises(urllib.error.HTTPError) as caught:
            opener.open(req, timeout=5)
        self.assertEqual(caught.exception.code, 302)
        self.assertIn('/oauth/consent?request_id=', caught.exception.headers['Location'])

    def test_gemini_dcr_register_authorize_without_client_secret(self):
        redirect = ('https://oauth-redirect.googleusercontent.com/r/'
                    'user_bound_custom-mcp-118244053983896679832-hub_example')
        status, _, body = self.request('POST', '/register', {
            'client_name': 'Gemini', 'redirect_uris': [redirect],
            'grant_types': ['authorization_code', 'refresh_token'],
            'response_types': ['code'], 'token_endpoint_auth_method': 'none',
        })
        self.assertEqual(status, 201)
        client = json.loads(body)
        self.assertNotIn('client_secret', client)
        query = urllib.parse.urlencode({
            'client_id': client['client_id'], 'redirect_uri': redirect,
            'response_type': 'code', 'state': 'gemini-state',
            'code_challenge': b64(hashlib.sha256(b'v' * 64).digest()),
            'code_challenge_method': 'S256', 'scope': 'hub:read hub:write',
        })
        opener = urllib.request.build_opener(NoRedirect)
        with self.assertRaises(urllib.error.HTTPError) as caught:
            opener.open(self.base + '/authorize?' + query, timeout=5)
        self.assertEqual(caught.exception.code, 302)
        self.assertIn('/oauth/consent?request_id=', caught.exception.headers['Location'])

    def test_gemini_six_redirects_secret_post_full_oauth_exchange(self):
        hosts = ('oauth-redirect-sandbox.googleusercontent.com',
                 'oauth-redirect-test.googleusercontent.com',
                 'oauth-redirect.googleusercontent.com')
        suffix = '/user_bound_custom-mcp-118244053983896679832-hub_example'
        redirects = ['https://' + host + '/' + prefix + suffix
                     for host in hosts for prefix in ('r', 'a')]
        status, _, body = self.request('POST', '/register', {
            'client_name': 'Gemini custom app', 'redirect_uris': redirects,
            'grant_types': ['authorization_code', 'refresh_token'],
            'response_types': ['code'], 'token_endpoint_auth_method': 'client_secret_post',
        })
        self.assertEqual(status, 201)
        client = json.loads(body)
        self.assertEqual(client['token_endpoint_auth_method'], 'client_secret_post')
        self.assertTrue(client.get('client_secret'))
        verifier = 'v' * 64
        query = urllib.parse.urlencode({
            'client_id': client['client_id'], 'redirect_uri': redirects[4],
            'response_type': 'code', 'state': 'gemini-state',
            'code_challenge': b64(hashlib.sha256(verifier.encode()).digest()),
            'code_challenge_method': 'S256', 'scope': 'hub:read hub:write',
        })
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.build_opener(NoRedirect).open(self.base + '/authorize?' + query, timeout=5)
        self.assertEqual(caught.exception.code, 302)
        request_id = urllib.parse.parse_qs(urllib.parse.urlsplit(caught.exception.headers['Location']).query)['request_id'][0]
        accepted_redirect = self.gateway.store.approve(request_id, 'token', True)
        code = urllib.parse.parse_qs(urllib.parse.urlsplit(accepted_redirect).query)['code'][0]
        form = {'grant_type': 'authorization_code', 'client_id': client['client_id'],
                'code': code, 'redirect_uri': redirects[4], 'code_verifier': verifier}
        status, _, _ = self.request('POST', '/token', form, form=True)
        self.assertEqual(status, 401)  # No secret must not consume the code
        status, _, _ = self.request('POST', '/token', {**form, 'client_secret': 'wrong'}, form=True)
        self.assertEqual(status, 401)
        status, _, body = self.request('POST', '/token', {**form, 'client_secret': client['client_secret']}, form=True)
        self.assertEqual(status, 200)
        tokens = json.loads(body)
        self.assertTrue(tokens.get('access_token'))
        refresh = {'grant_type': 'refresh_token', 'client_id': client['client_id'],
                   'refresh_token': tokens['refresh_token']}
        status, _, _ = self.request('POST', '/token', refresh, form=True)
        self.assertEqual(status, 401)
        status, _, body = self.request('POST', '/token', {**refresh, 'client_secret': client['client_secret']}, form=True)
        self.assertEqual(status, 200)
        self.assertNotEqual(json.loads(body)['refresh_token'], tokens['refresh_token'])

    def test_register_rejects_foreign_redirect(self):
        status, _, body = self.request('POST', '/register', {'redirect_uris': ['https://evil.example/cb']})
        self.assertEqual(status, 400)

    def test_authorize_error_renders_html_not_500(self):
        status, headers, body = self.request(
            'GET', '/authorize?client_id=https%3A%2F%2Fchatgpt.com%2Foauth%2Fclient.json'
                   '&redirect_uri=https%3A%2F%2Fchatgpt.com%2Fconnector_platform_oauth_redirect'
                   '&response_type=code&state=s&code_challenge=short&code_challenge_method=S256'
                   '&resource=https%3A%2F%2Fhub.example%2Fmcp')
        self.assertEqual(status, 400)
        self.assertIn('text/html', headers['Content-Type'])
        self.assertIn(b'Connection failed', body)

    def test_consent_page(self):
        status, headers, body = self.request('GET', '/oauth/consent?request_id=abc')
        self.assertEqual(status, 200)
        self.assertIn(b'Sign in with Google', body)
        self.assertIn("script-src 'self' 'nonce-", headers['Content-Security-Policy'])
        self.assertNotIn(b'__NONCE__', body)
        self.assertIn(b'nonce="', body)

    def test_mcp_requires_token(self):
        status, headers, body = self.request('POST', '/mcp', {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize'})
        self.assertEqual(status, 401)
        self.assertIn('resource_metadata=', headers['WWW-Authenticate'])

    def test_rejected_post_keeps_keep_alive_framing(self):
        payload = json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize'}).encode()
        with socket.create_connection(('127.0.0.1', self.port), timeout=5) as sock:
            sock.sendall(
                b'POST /mcp HTTP/1.1\r\nHost: hub.example\r\nContent-Type: application/json\r\n'
                b'Content-Length: ' + str(len(payload)).encode() + b'\r\n\r\n' + payload)
            first = read_http(sock)
            self.assertIn(b' 401 ', first.split(b'\r\n', 1)[0])
            sock.sendall(b'GET /healthz HTTP/1.1\r\nHost: hub.example\r\n\r\n')
            second = read_http(sock)
        self.assertIn(b' 200 ', second.split(b'\r\n', 1)[0])
        self.assertIn(b'"ok": true', second)

    def test_mcp_initialize_and_tools(self):
        tokens = self.token()
        headers = {'Authorization': 'Bearer ' + tokens['access_token']}
        status, _, body = self.request('POST', '/mcp', {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'protocolVersion': '2025-06-18'}}, headers)
        result = json.loads(body)['result']
        self.assertEqual(result['protocolVersion'], '2025-06-18')
        self.assertEqual(result['serverInfo']['version'], '1.1')
        self.assertEqual(result['capabilities']['events'], {})
        self.assertIn('help_tools', result['instructions'])
        status, _, body = self.request('POST', '/mcp', {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'}, headers)
        tools_list = json.loads(body)['result']['tools']
        names = [tool['name'] for tool in tools_list]
        self.assertIn('start_conversation', names)
        self.assertNotIn('run_command', names)
        self.assertIn('start_workflow', names)
        self.assertIn('wait_for_workflow', names)
        self.assertIn('create_coding_workspace', names)
        self.assertIn('workspace_read_file', names)
        status, _, body = self.request('POST', '/mcp', {'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call', 'params': {'name': 'get_profile', 'arguments': {}}}, headers)
        self.assertEqual(json.loads(body)['result']['structuredContent']['email'], 'fixture-1d11d3d8f5@example.test')

    def test_gemini_tool_annotations_match_effects(self):
        # Gemini can treat genuinely read-only tools as low-risk; never mislabel
        # shell execution, state changes or deletions to suppress confirmation.
        by_name = {item['name']: item for item in tools.TOOL_DEFINITIONS}
        for tool in by_name.values():
            if tool['annotations'].get('readOnlyHint') is True:
                self.assertIs(tool['annotations']['destructiveHint'], False, tool['name'])
        for name in ('start_conversation', 'send_message', 'run_command', 'write_file',
                     'archive_conversation', 'stop_conversation'):
            self.assertIs(by_name[name]['annotations']['readOnlyHint'], False, name)
        self.assertIs(by_name['run_command']['annotations']['destructiveHint'], True)

    def test_mcp_exposes_help_and_insight_tools(self):
        tokens = self.token()
        headers = {'Authorization': 'Bearer ' + tokens['access_token']}
        status, _, body = self.request('POST', '/mcp', {'jsonrpc': '2.0', 'id': 4, 'method': 'tools/list'}, headers)
        entries = {tool['name']: tool for tool in json.loads(body)['result']['tools']}
        for name in ('help_tools', 'get_tool_reference', 'get_guide', 'get_examples', 'get_capabilities',
                     'get_hub_overview', 'get_project_overview', 'get_project_git_status', 'get_agent_tree',
                     'get_agent_output', 'get_agent_usage', 'list_worktrees', 'get_worktree_diff',
                     'get_host_health'):
            self.assertIn(name, entries)
            self.assertTrue(entries[name]['annotations']['readOnlyHint'], name)
            self.assertEqual(entries[name]['securitySchemes'], [{'type': 'oauth2', 'scopes': ['hub:read']}], name)
        status, _, body = self.request(
            'POST', '/mcp',
            {'jsonrpc': '2.0', 'id': 5, 'method': 'tools/call',
             'params': {'name': 'help_tools', 'arguments': {'limit': 5}}},
            headers)
        catalog = json.loads(body)['result']['structuredContent']
        self.assertEqual(catalog['total'], len(self.gateway.tools.definitions()))
        self.assertEqual(len(catalog['tools']), 5)
        self.assertIn('catalog_revision', catalog)
        status, _, body = self.request(
            'POST', '/mcp',
            {'jsonrpc': '2.0', 'id': 6, 'method': 'tools/call',
             'params': {'name': 'get_tool_reference', 'arguments': {'name': 'start_conversation'}}},
            headers)
        reference = json.loads(body)['result']['structuredContent']
        self.assertEqual(reference['required'], ['project_id', 'prompt'])
        self.assertIn('hub:write', reference['scopes'])
        status, _, body = self.request(
            'POST', '/mcp',
            {'jsonrpc': '2.0', 'id': 7, 'method': 'tools/call',
             'params': {'name': 'get_guide', 'arguments': {'name': 'overview'}}},
            headers)
        guide = json.loads(body)['result']['structuredContent']
        self.assertTrue(guide['content'])
        self.assertTrue(guide['source'].startswith('docs/mcp/guides/'))
        status, _, body = self.request(
            'POST', '/mcp',
            {'jsonrpc': '2.0', 'id': 8, 'method': 'tools/call',
             'params': {'name': 'get_capabilities', 'arguments': {}}},
            headers)
        capabilities = json.loads(body)['result']['structuredContent']
        self.assertTrue(capabilities['documentation']['valid'])
        self.assertEqual(capabilities['server']['version'], '1.1')

    def test_help_tools_do_not_require_write_scope(self):
        client = self.gateway.store.register_client({
            'redirect_uris': [auth.CHATGPT_REDIRECT], 'grant_types': ['authorization_code'], 'response_types': ['code'],
        })
        verifier = 'v' * 64
        request_id = self.gateway.store.create_pending({
            'client_id': client['client_id'], 'redirect_uri': auth.CHATGPT_REDIRECT, 'response_type': 'code',
            'state': 's', 'code_challenge': b64(hashlib.sha256(verifier.encode()).digest()),
            'code_challenge_method': 'S256', 'resource': 'https://hub.example/mcp', 'scope': 'hub:read',
        })
        redirect = self.gateway.store.approve(request_id, 'token', True)
        code = urllib.parse.parse_qs(urllib.parse.urlsplit(redirect).query)['code'][0]
        tokens = self.gateway.store.exchange_code(
            code, client['client_id'], auth.CHATGPT_REDIRECT, verifier, 'https://hub.example/mcp')
        headers = {'Authorization': 'Bearer ' + tokens['access_token']}
        status, _, body = self.request(
            'POST', '/mcp',
            {'jsonrpc': '2.0', 'id': 9, 'method': 'tools/call',
             'params': {'name': 'get_capabilities', 'arguments': {}}},
            headers)
        self.assertFalse(json.loads(body)['result'].get('isError'))
        status, _, body = self.request(
            'POST', '/mcp',
            {'jsonrpc': '2.0', 'id': 10, 'method': 'tools/call',
             'params': {'name': 'start_conversation', 'arguments': {'project_id': 'p', 'prompt': 'x'}}},
            headers)
        payload = json.loads(body)
        self.assertEqual(payload['error'], 'insufficient_scope')

    def test_events_list_requires_only_read_scope(self):
        headers = {'Authorization': 'Bearer ' + self.token('hub:read')['access_token']}
        status, _, body = self.request('POST', '/mcp', {'jsonrpc': '2.0', 'id': 20, 'method': 'events/list'}, headers)
        self.assertEqual(status, 200)
        names = [item['name'] for item in json.loads(body)['result']['events']]
        for expected in ('agent.completed', 'agent.failed', 'agent.needs_input',
                         'workflow.completed', 'workflow.failed', 'workflow.needs_approval'):
            self.assertIn(expected, names)
        status, _, body = self.request(
            'POST', '/mcp',
            {'jsonrpc': '2.0', 'id': 21, 'method': 'events/subscribe',
             'params': {'name': 'agent.completed', 'arguments': {},
                        'delivery': {'mode': 'webhook', 'url': 'https://receiver.example.com/cb', 'secret': SECRET}}},
            headers)
        self.assertEqual(status, 403)
        self.assertEqual(json.loads(body)['error'], 'insufficient_scope')

    def test_events_subscribe_verifies_and_unsubscribes(self):
        headers = {'Authorization': 'Bearer ' + self.token()['access_token']}

        def echo(url, request_headers, body, timeout=10.0):
            value = json.loads(body.decode())
            return 200, json.dumps({'challenge': value['challenge']}).encode()

        params = {'name': 'agent.completed', 'arguments': {'project_id': 'agent-hub'},
                  'delivery': {'mode': 'webhook', 'url': 'https://receiver.example.com/cb', 'secret': SECRET}}
        with mock.patch.object(events_module, 'post_callback', echo):
            status, _, body = self.request(
                'POST', '/mcp', {'jsonrpc': '2.0', 'id': 22, 'method': 'events/subscribe', 'params': params}, headers)
        result = json.loads(body)['result']
        self.assertTrue(result['id'].startswith('sub_'))
        self.assertTrue(result['refreshBefore'].endswith('Z'))
        self.assertIsNone(result['cursor'])

        bad = json.loads(json.dumps(params))
        bad['delivery']['secret'] = 'nope'
        status, _, body = self.request(
            'POST', '/mcp', {'jsonrpc': '2.0', 'id': 23, 'method': 'events/subscribe', 'params': bad}, headers)
        error = json.loads(body)['error']
        self.assertEqual(error['code'], -32602)
        self.assertEqual(error['data']['reason'], 'invalid_secret')

        tampered = json.loads(json.dumps(params))
        tampered['delivery']['url'] = 'https://receiver.example.com/other'
        with mock.patch.object(events_module, 'post_callback', lambda *a, **k: (200, b'{"challenge": "nope"}')):
            status, _, body = self.request(
                'POST', '/mcp', {'jsonrpc': '2.0', 'id': 24, 'method': 'events/subscribe', 'params': tampered}, headers)
        error = json.loads(body)['error']
        self.assertEqual(error['code'], -32015)
        self.assertEqual(error['data']['reason'], 'challenge_failed')

        status, _, body = self.request(
            'POST', '/mcp',
            {'jsonrpc': '2.0', 'id': 25, 'method': 'events/unsubscribe',
             'params': {'name': 'agent.completed', 'arguments': {'project_id': 'agent-hub'},
                        'delivery': {'mode': 'webhook', 'url': 'https://receiver.example.com/cb'}}},
            headers)
        self.assertEqual(json.loads(body)['result'], {})

    def test_notifications_return_202_empty(self):
        tokens = self.token()
        status, _, body = self.request('POST', '/mcp', {'jsonrpc': '2.0', 'method': 'notifications/initialized'},
                                       {'Authorization': 'Bearer ' + tokens['access_token']})
        self.assertEqual(status, 202)
        self.assertEqual(body, b'')

    def test_unknown_method(self):
        tokens = self.token()
        status, _, body = self.request('POST', '/mcp', {'jsonrpc': '2.0', 'id': 9, 'method': 'nope'},
                                       {'Authorization': 'Bearer ' + tokens['access_token']})
        self.assertEqual(json.loads(body)['error']['code'], -32601)


class CodeModeHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.cfg = config(cls.tmp.name, code_mode=True)
        # Verify omitted code_mode defaults to True when loaded from config
        del cls.cfg['code_mode']
        cls.gateway = hub_mcp.Gateway(cls.cfg)
        cls.gateway.store.identity = FakeIdentity()
        cls.gateway.tools.hub = FakeHub()
        cls.gateway.tools = tools.Tools(cls.gateway.tools.hub, server_info={
            'name': hub_mcp.SERVER_NAME, 'version': hub_mcp.SERVER_VERSION,
            'protocol_versions': list(hub_mcp.SUPPORTED_VERSIONS), 'code_mode': True},
            workspaces=cls.gateway.workspaces)
        cls.gateway.events.hub = cls.gateway.tools.hub
        handler = type('BoundCodeMode', (hub_mcp.Handler,), {'gateway': cls.gateway})
        cls.server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f'http://127.0.0.1:{cls.port}'

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.gateway.close()
        cls.gateway.store.db.close()
        cls.tmp.cleanup()

    def request(self, method, path, body=None, headers=None):
        data = None if body is None else json.dumps(body).encode()
        extra = dict(headers or {})
        if body is not None:
            extra['Content-Type'] = 'application/json'
        req = urllib.request.Request(self.base + path, data=data, headers=extra, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as response:
                return response.status, dict(response.headers), response.read()
        except urllib.error.HTTPError as error:
            return error.code, dict(error.headers), error.read()

    def token(self, scope='hub:read hub:write'):
        client = self.gateway.store.register_client({
            'redirect_uris': [auth.CHATGPT_REDIRECT], 'grant_types': ['authorization_code'], 'response_types': ['code'],
        })
        verifier = 'v' * 64
        request_id = self.gateway.store.create_pending({
            'client_id': client['client_id'], 'redirect_uri': auth.CHATGPT_REDIRECT, 'response_type': 'code',
            'state': 's', 'code_challenge': b64(hashlib.sha256(verifier.encode()).digest()),
            'code_challenge_method': 'S256', 'resource': 'https://hub.example/mcp', 'scope': scope,
        })
        redirect = self.gateway.store.approve(request_id, 'token', True)
        code = urllib.parse.parse_qs(urllib.parse.urlsplit(redirect).query)['code'][0]
        return self.gateway.store.exchange_code(code, client['client_id'], auth.CHATGPT_REDIRECT, verifier, 'https://hub.example/mcp')

    def test_code_mode_default_surface_discovery_execution_and_scopes(self):
        ro_headers = {'Authorization': 'Bearer ' + self.token('hub:read')['access_token']}
        rw_headers = {'Authorization': 'Bearer ' + self.token('hub:read hub:write')['access_token']}

        status, _, body = self.request('POST', '/mcp', {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'protocolVersion': '2025-11-25'}}, ro_headers)
        self.assertEqual(status, 200)
        init_res = json.loads(body)['result']
        self.assertIn('execute_readonly', init_res['instructions'])

        status, _, body = self.request('POST', '/mcp', {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'}, ro_headers)
        self.assertEqual(status, 200)
        listed = json.loads(body)['result']['tools']
        self.assertEqual([t['name'] for t in listed], ['search', 'execute_readonly', 'execute'])
        by_name = {t['name']: t for t in listed}
        self.assertTrue(by_name['search']['annotations']['readOnlyHint'])
        self.assertFalse(by_name['search']['annotations']['destructiveHint'])
        self.assertTrue(by_name['execute_readonly']['annotations']['readOnlyHint'])
        self.assertFalse(by_name['execute_readonly']['annotations']['destructiveHint'])
        self.assertFalse(by_name['execute']['annotations']['readOnlyHint'])
        self.assertTrue(by_name['execute']['annotations']['destructiveHint'])

        # Legacy direct tool calls are rejected with -32602 when Code Mode is active
        status, _, body = self.request('POST', '/mcp', {'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call', 'params': {'name': 'list_projects', 'arguments': {}}}, rw_headers)
        self.assertEqual(json.loads(body)['error']['code'], -32602)

        # Search + inline schemas
        status, _, body = self.request('POST', '/mcp', {
            'jsonrpc': '2.0', 'id': 4, 'method': 'tools/call',
            'params': {'name': 'search', 'arguments': {'query': 'list_projects', 'include_schemas': True}},
        }, ro_headers)
        self.assertEqual(status, 200)
        search_res = json.loads(body)['result']['structuredContent']
        self.assertEqual(search_res['tools'][0]['name'], 'list_projects')
        self.assertIn('inputSchema', search_res['tools'][0])

        # Read-only script runs with hub:read token
        status, _, body = self.request('POST', '/mcp', {
            'jsonrpc': '2.0', 'id': 5, 'method': 'tools/call',
            'params': {'name': 'execute_readonly', 'arguments': {
                'code': (
                    'caps = call_tool("get_capabilities", {})\n'
                    'projects = call_tool("list_projects", {})["projects"]\n'
                    '{"code_mode": caps["features"]["code_mode"], "projects": [p["id"] for p in projects]}\n'
                ),
            }},
        }, ro_headers)
        self.assertEqual(status, 200)
        ro_res = json.loads(body)['result']
        self.assertFalse(ro_res['isError'])
        self.assertEqual(ro_res['structuredContent']['result'], {'code_mode': True, 'projects': ['agent-hub']})

        # execute_readonly rejects mutating calls even with hub:write token
        status, _, body = self.request('POST', '/mcp', {
            'jsonrpc': '2.0', 'id': 6, 'method': 'tools/call',
            'params': {'name': 'execute_readonly', 'arguments': {
                'code': 'call_tool("start_conversation", {"project_id": "agent-hub", "prompt": "hi"})',
            }},
        }, rw_headers)
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)['result']['isError'])

        # execute fails with HTTP 403 insufficient_scope on a hub:read-only token
        status, headers, body = self.request('POST', '/mcp', {
            'jsonrpc': '2.0', 'id': 7, 'method': 'tools/call',
            'params': {'name': 'execute', 'arguments': {
                'code': 'call_tool("start_conversation", {"project_id": "agent-hub", "prompt": "hi"})',
            }},
        }, ro_headers)
        self.assertEqual(status, 403)
        self.assertIn('WWW-Authenticate', headers)
        self.assertEqual(json.loads(body)['error'], 'insufficient_scope')

        # execute succeeds with hub:write token
        status, _, body = self.request('POST', '/mcp', {
            'jsonrpc': '2.0', 'id': 8, 'method': 'tools/call',
            'params': {'name': 'execute', 'arguments': {
                'code': 'call_tool("start_conversation", {"project_id": "agent-hub", "prompt": "hi"})',
            }},
        }, rw_headers)
        self.assertEqual(status, 200)
        rw_res = json.loads(body)['result']
        self.assertFalse(rw_res['isError'])
        self.assertEqual(rw_res['structuredContent']['result']['id'], 'x')

        # MCP Events remain active on /mcp in Code Mode
        status, _, body = self.request('POST', '/mcp', {'jsonrpc': '2.0', 'id': 9, 'method': 'events/list'}, ro_headers)
        self.assertEqual(status, 200)
        self.assertIn('agent.completed', [e['name'] for e in json.loads(body)['result']['events']])

        # Tool error returns valid JSON-RPC payload with partial tool_calls audit log
        status, _, body = self.request('POST', '/mcp', {
            'jsonrpc': '2.0', 'id': 10, 'method': 'tools/call',
            'params': {'name': 'execute', 'arguments': {
                'code': (
                    'call_tool("start_conversation", {"project_id": "agent-hub", "prompt": "hi"})\n'
                    '1 / 0\n'
                ),
            }},
        }, rw_headers)
        self.assertEqual(status, 200)
        err_rpc = json.loads(body)['result']
        self.assertTrue(err_rpc['isError'])
        err_detail = json.loads(err_rpc['content'][0]['text'])
        self.assertEqual(err_detail['tool_call_count'], 1)
        self.assertEqual(err_detail['tool_calls'][0]['name'], 'start_conversation')
        self.assertTrue(err_detail['tool_calls'][0]['mutating'])
        self.assertTrue(err_detail['tool_calls'][0]['ok'])

        # Unexpected internal exception returns JSON-RPC tool error, never HTTP 500
        with mock.patch.object(self.gateway.code_mode, 'call_tool', side_effect=RuntimeError('boom')):
            status, _, body = self.request('POST', '/mcp', {
                'jsonrpc': '2.0', 'id': 11, 'method': 'tools/call',
                'params': {'name': 'execute_readonly', 'arguments': {'code': '1 + 1'}},
            }, ro_headers)
        self.assertEqual(status, 200)
        unhandled_rpc = json.loads(body)['result']
        self.assertTrue(unhandled_rpc['isError'])
        self.assertEqual(json.loads(unhandled_rpc['content'][0]['text'])['status'], 500)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


if __name__ == '__main__':
    unittest.main()
