"""HTTP boundary checks use no live task database."""
import http.client
import json
import os
import re
import socket
import time
import threading
import unittest
from unittest import mock

import server


class BoundaryTests(unittest.TestCase):
    def setUp(self):
        self.httpd = server.ThreadingHTTPServer(('127.0.0.1', 0), server.Handler)
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3)

    def request(self, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection(*self.httpd.server_address, timeout=3)
        try:
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            return response.status, response.read(), response.getheader('Connection')
        finally:
            connection.close()

    def test_untrusted_and_malformed_hosts(self):
        for headers in ({'Host': 'evil.example'}, {'Host': '[broken'}):
            self.assertEqual(self.request('GET', '/', headers=headers)[0], 403)
        for headers in ({'Origin': 'null'}, {'Origin': 'http://evil.example'}, {'Sec-Fetch-Site': 'cross-site'}):
            self.assertEqual(self.request('GET', '/api/conversations', headers=headers)[0], 403)

    def test_terminal_requires_browser_origin(self):
        with mock.patch.object(server.conversations, 'get') as get:
            self.assertEqual(self.request('GET', '/api/conversations/test/terminal/ws')[0], 400)
            get.assert_not_called()

    def test_trusted_home_navigation_allows_external_entry_only(self):
        headers = {'Sec-Fetch-Site': 'cross-site', 'Sec-Fetch-Mode': 'navigate', 'Sec-Fetch-Dest': 'document'}
        self.assertEqual(self.request('GET', '/', headers=headers)[0], 200)
        self.assertEqual(self.request('GET', '/?thread=example', headers=headers)[0], 200)
        self.assertEqual(self.request('GET', '/api/conversations', headers=headers)[0], 403)
        self.assertEqual(self.request('GET', '/', headers=headers | {'Host': 'evil.example'})[0], 403)
        self.assertEqual(self.request('POST', '/', b'{}', headers | {'Content-Type': 'application/json'})[0], 403)

    def test_origin_allowlist_uses_configured_origin_and_actual_loopback_port(self):
        own_origin = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        status, _, _ = self.request('GET', '/api/health/live', headers={'Origin': own_origin})
        self.assertEqual(status, 200)
        for origin in ('http://127.0.0.1:1', 'https://127.0.0.1:' + str(self.httpd.server_address[1])):
            self.assertEqual(self.request('GET', '/api/health/live', headers={'Origin': origin})[0], 403)

        reflected = {
            'Host': 'localhost:9999',
            'Origin': 'http://localhost:9999',
        }
        self.assertEqual(self.request('GET', '/api/health/live', headers=reflected)[0], 403)

        public = 'https://hub.example.invalid'
        with mock.patch.dict(os.environ, {'AGENT_HUB_ALLOWED_ORIGINS': public}):
            self.assertEqual(self.request('GET', '/api/health/live', headers={'Origin': public})[0], 200)
            self.assertEqual(self.request('GET', '/api/health/live', headers={'Origin': public + ':444'})[0], 403)

    def test_health_separates_liveness_from_database_and_dispatcher_readiness(self):
        with mock.patch.object(server.conversations, 'health', return_value={
            'queue_dispatcher_alive': True,
            'queue_depth': 0,
        }) as health:
            status, body, _ = self.request('GET', '/api/health/ready')
        payload = json.loads(body)
        self.assertEqual(status, 200)
        self.assertTrue(payload['database_ready'])
        self.assertTrue(payload['queue_dispatcher_ready'])
        self.assertEqual(payload['status'], 'ready')
        self.assertTrue(payload.get('database_checked_at'))
        self.assertTrue(payload.get('queue_dispatcher_checked_at'))
        health.assert_called_once()

        with mock.patch.object(server.conversations, 'health', side_effect=RuntimeError('fixture failure')) as health:
            live_status, _, _ = self.request('GET', '/api/health/live')
            status, body, _ = self.request('GET', '/api/health/ready')
        payload = json.loads(body)
        self.assertEqual(live_status, 200)
        self.assertEqual(status, 503)
        self.assertFalse(payload['database_ready'])
        self.assertFalse(payload['queue_dispatcher_ready'])
        self.assertEqual(payload['status'], 'not_ready')
        self.assertTrue(payload.get('database_checked_at'))
        health.assert_called_once()

    def test_health_ready_under_go_state_allows_disabled_py_dispatcher(self):
        with mock.patch.dict(os.environ, {'AGENT_HUB_DISABLE_PY_BG_WORKERS': '1'}):
            with mock.patch.object(server.conversations, 'health', return_value={
                'queue_dispatcher_alive': False,
                'queue_depth': 0,
            }):
                status, body, _ = self.request('GET', '/api/health/ready')
            payload = json.loads(body)
            self.assertEqual(status, 200)
            self.assertTrue(payload['database_ready'])
            self.assertTrue(payload['ready'])
            self.assertEqual(payload['status'], 'ready')

            with mock.patch.object(server.conversations, 'health', side_effect=RuntimeError('db down')):
                status, body, _ = self.request('GET', '/api/health/ready')
            payload = json.loads(body)
            self.assertEqual(status, 503)
            self.assertFalse(payload['database_ready'])
            self.assertFalse(payload['ready'])
            self.assertEqual(payload['status'], 'not_ready')

    def test_conversation_list_etag_and_search_route(self):
        listing = {'conversations': [], 'projects': []}
        with mock.patch.object(server.conversations, 'listing_snapshot', return_value=listing):
            status, body, _ = self.request('GET', '/api/conversations')
            etag = None
            # The helper intentionally returns only status/body/connection; read the ETag directly here.
            connection = http.client.HTTPConnection(*self.httpd.server_address, timeout=3)
            try:
                connection.request('GET', '/api/conversations')
                response = connection.getresponse()
                etag = response.getheader('ETag')
                response.read()
            finally:
                connection.close()
            conditional = self.request('GET', '/api/conversations', headers={'If-None-Match': etag})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), listing)
        self.assertTrue(etag)
        self.assertEqual(conditional[0], 304)

        sample = {
            'conversations': [
                {'id': 'a', 'title': 'Active new', 'updated_at': '2026-11-20T02:00:00Z'},
                {'id': 'b', 'title': 'Archived', 'updated_at': '2026-11-20T01:00:00Z', 'archived_at': '2026-11-20T01:30:00Z'},
                {'id': 'c', 'title': 'Active old', 'updated_at': '2026-11-19T00:00:00Z'},
            ],
            'projects': [],
            'failed_count': 0,
        }
        with mock.patch.object(server.conversations, 'listing_snapshot', return_value=sample):
            f_status, f_body, _ = self.request('GET', '/api/conversations?archived=0&limit=1')
            self.assertEqual(f_status, 200)
            f_data = json.loads(f_body)
            self.assertEqual([c['id'] for c in f_data['conversations']], ['a'])
            self.assertEqual(f_data['total'], 2)
            self.assertTrue(f_data['has_more'])

            s_status, s_body, _ = self.request('GET', '/api/conversations?since=2026-11-20T00:00:00Z')
            self.assertEqual(s_status, 200)
            self.assertEqual([c['id'] for c in json.loads(s_body)['conversations']], ['a', 'b'])

            bad_status, _, _ = self.request('GET', '/api/conversations?limit=0')
            self.assertEqual(bad_status, 400)

        expected = {'results': [{'task_id': 'fixture', 'source': 'message'}], 'truncated': False}
        with mock.patch.object(server.conversations, 'search', return_value=expected) as search:
            status, body, _ = self.request('GET', '/api/conversations/search?q=hello&projectId=work&limit=5')
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), expected)
        search.assert_called_once_with('hello', 'work', 5)

    def test_unexpected_get_errors_are_500_and_validation_errors_are_400(self):
        with mock.patch.object(server.conversations, 'model_options', side_effect=RuntimeError('private detail')):
            status, body, _ = self.request('GET', '/api/models')
        self.assertEqual(status, 500)
        self.assertEqual(json.loads(body), {'error': 'Internal server error'})
        with mock.patch.object(server.conversations, 'model_options', side_effect=ValueError('bad input')):
            status, body, _ = self.request('GET', '/api/models')
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body)['error'], 'bad input')

    def test_review_mutation_and_push_subscription_routes(self):
        reviewed = {'id': 'fixture', 'completion_stamp': 'stamp', 'review_required': False, 'reviewed_completion_stamp': 'stamp'}
        with mock.patch.object(server.conversations, 'mutate', return_value=reviewed) as mutate:
            status, body, _ = self.request(
                'POST', '/api/conversations/fixture/review',
                json.dumps({'reviewed': True, 'completionStamp': 'stamp'}).encode(),
                {'Content-Type': 'application/json'},
            )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), reviewed)
        mutate.assert_called_once_with('fixture', 'review', {'reviewed': True, 'completionStamp': 'stamp'})

        with mock.patch.object(server.push_notifications, 'public_vapid_key', return_value='public-key'):
            status, body, _ = self.request('GET', '/api/push/vapid-public-key')
        self.assertEqual((status, json.loads(body)), (200, {'publicKey': 'public-key'}))

        subscription = {'endpoint': 'https://push.example.test/example', 'keys': {'p256dh': 'key', 'auth': 'auth'}}
        with mock.patch.object(server.push_notifications, 'subscribe') as subscribe:
            status, body, _ = self.request(
                'POST', '/api/push/subscriptions', json.dumps(subscription).encode(),
                {'Content-Type': 'application/json'},
            )
        self.assertEqual((status, json.loads(body)), (201, {'ok': True}))
        subscribe.assert_called_once_with(subscription)

        with mock.patch.object(server.push_notifications, 'unsubscribe') as unsubscribe:
            status, body, _ = self.request(
                'DELETE', '/api/push/subscriptions', json.dumps({'endpoint': subscription['endpoint']}).encode(),
                {'Content-Type': 'application/json'},
            )
        self.assertEqual((status, body), (204, b''))
        unsubscribe.assert_called_once_with(subscription['endpoint'])

    def test_pwa_static_fetch_modes_do_not_bypass_api_protection(self):
        for mode in ('navigate', 'cors', 'no-cors'):
            headers = {'Origin':'null', 'Sec-Fetch-Site':'cross-site', 'Sec-Fetch-Mode':mode}
            for path in ('/', '/sw.js', '/manifest.webmanifest'):
                self.assertEqual(self.request('GET', path, headers=headers)[0], 200)
            self.assertEqual(self.request('GET', '/api/conversations', headers=headers)[0], 403)
            self.assertEqual(self.request('GET', '/api/conversations/test/terminal/ws', headers=headers)[0], 403)

    def test_every_shell_asset_is_served(self):
        """Tie the shell's three asset lists together.

        The server serves an explicit path map and never a filesystem path, so a new shell asset
        that nobody added to STATIC works under any generic file server and 404s in production.
        index.html's references, sw.js's precache list, and STATIC must agree.
        """
        shell = (server.ROOT / 'index.html').read_text(encoding='utf-8')
        referenced = set(re.findall(r'(?:href|src)="(/[^"]+)"', shell))
        self.assertTrue(referenced, 'index.html should reference local assets')

        worker = (server.ROOT / 'sw.js').read_text(encoding='utf-8')
        self.assertIn('const SHELL = [', worker)
        precache = set(re.findall(r"'([^']+)'", worker.split('const SHELL = [', 1)[1].split('];', 1)[0]))

        for label, wanted in (('index.html', referenced), ('sw.js', precache)):
            unserved = sorted(path for path in wanted if path not in server.STATIC)
            self.assertEqual(unserved, [], f'{label} references assets the server does not serve: {unserved}')

        for path, (file_path, _) in server.STATIC.items():
            self.assertTrue(file_path.is_file(), f'{path} maps to a missing file: {file_path}')

        for path in sorted((referenced | precache) - {'/'}):
            self.assertEqual(self.request('GET', path)[0], 200, f'{path} should be served')

    def test_json_and_frame_limits(self):
        headers = {'Content-Type': 'application/json'}
        for body in (b'[]', b'{bad', b'null'):
            self.assertEqual(self.request('POST', '/api/conversations', body, headers)[0], 400)
        self.assertEqual(self.request('POST', '/api/conversations', b'', headers | {'Content-Length': str(256 * 1024 + 1)})[0], 413)
        self.assertEqual(self.request('POST', '/api/conversations', b'', headers | {'Transfer-Encoding': 'chunked'})[0], 400)

    def test_fragmented_body_is_read_completely(self):
        with socket.create_connection(self.httpd.server_address, timeout=3) as connection:
            connection.sendall(b'POST /not-a-route HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\nContent-Length: 7\r\nConnection: close\r\n\r\n{"a":')
            time.sleep(0.05)
            connection.sendall(b'1}')
            response = http.client.HTTPResponse(connection)
            response.begin()
            self.assertEqual(response.status, 404)
            response.read()

    def test_idle_keepalive_timeout_is_60s_and_suppresses_info_warning_spam(self):
        handler = object.__new__(server.Handler)
        handler.raw_requestline = b""
        with mock.patch.object(server.logger, "info") as log_info, \
                mock.patch.object(server.logger, "warning") as log_warn:
            handler.log_error("Request timed out: %r", TimeoutError("timed out"))
        log_info.assert_not_called()
        log_warn.assert_not_called()

        handler.raw_requestline = b"GET / HTTP/1.1\r\n"
        with mock.patch.object(server.logger, "info") as log_info:
            handler.log_error("Request timed out: %r", TimeoutError("timed out"))
        log_info.assert_called_once()

        with socket.create_connection(self.httpd.server_address, timeout=3) as connection:
            connection.sendall(b"GET /api/health/live HTTP/1.1\r\nHost: localhost\r\n\r\n")
            response = http.client.HTTPResponse(connection)
            response.begin()
            self.assertEqual(response.status, 200)
            response.read()

    def test_handler_setup_sets_60s_timeout_and_conversations_uses_wire_cache(self):
        fake_conn = mock.Mock()
        handler = object.__new__(server.Handler)
        handler.connection = fake_conn
        handler.rfile = mock.Mock()
        handler.wfile = mock.Mock()
        with mock.patch.object(server.BaseHTTPRequestHandler, "setup"):
            handler.setup()
        fake_conn.settimeout.assert_called_once_with(60)

        payload = {"conversations": [{"id": f"t-{i}", "title": "alpha " * 20} for i in range(10)], "projects": []}
        with mock.patch.object(server.conversations, "listing_snapshot", return_value=payload):
            connection = http.client.HTTPConnection(*self.httpd.server_address, timeout=3)
            try:
                connection.request("GET", "/api/conversations", headers={"Accept-Encoding": "gzip"})
                response = connection.getresponse()
                raw = response.read()
                self.assertEqual(response.status, 200)
                self.assertEqual(response.getheader("Content-Encoding"), "gzip")
                self.assertEqual(response.getheader("Cache-Control"), "private, no-cache")
                import gzip
                self.assertEqual(json.loads(gzip.decompress(raw)), payload)
            finally:
                connection.close()

    def test_empty_precompressed_bytes_never_emit_gzip_empty_body(self):
        payload = {"conversations": [{"id": f"t-{i}", "title": "alpha " * 20} for i in range(10)], "projects": []}
        encoded = json.dumps(payload, ensure_ascii=True).encode("utf-8")
        with mock.patch.object(server.conversations, "listing_snapshot_wire", return_value=('W/"tag"', encoded, b"")):
            connection = http.client.HTTPConnection(*self.httpd.server_address, timeout=3)
            try:
                connection.request("GET", "/api/conversations", headers={"Accept-Encoding": "gzip"})
                response = connection.getresponse()
                raw = response.read()
                self.assertEqual(response.status, 200)
                self.assertIsNone(response.getheader("Content-Encoding"))
                self.assertEqual(raw, encoded)
            finally:
                connection.close()


if __name__ == '__main__':
    unittest.main()
