import base64
import hashlib
import hmac
import json
import os
import sys
import tempfile
import time
import unittest
import urllib.parse
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import hub_mcp_events as events


SECRET = 'whsec_' + base64.b64encode(b'k' * 32).decode()
KEY = b'k' * 32
IDENTITY = {'uid': 'uid-one', 'email': 'fixture-1d11d3d8f5@example.test', 'scopes': ['hub:read', 'hub:write']}
URL = 'https://receiver.example.com/mcp-events/callback'


class FakeHub:
    def __init__(self, journal=None):
        self.journal = journal if journal is not None else {'items': [], 'cursor': 0}
        self.health = {'latest_event_id': 0}
        self.calls = []

    def request(self, method, path, payload=None):
        self.calls.append((method, path))
        if path == '/api/health':
            return self.health
        if path == '/api/projects':
            return {'projects': [{'id': 'agent-hub', 'name': 'Agent Hub'}]}
        if path.startswith('/api/conversations/'):
            conversation_id = urllib.parse.unquote(path.rsplit('/', 1)[-1])
            if conversation_id == 'missing':
                return {}
            return {
                'id': conversation_id,
                'project_id': 'agent-hub',
                'status': 'finished',
                'agent_done_summary': 'Shipped the release. Authorization: Bearer sk-abcdefghijklmnopqrstuvwx',
                'summary': 'done',
                'pending_prompt': None,
            }
        if path.startswith('/api/journal'):
            return self.journal
        raise AssertionError(f'unexpected Hub path {path}')


def config(directory, **overrides):
    value = {
        'issuer': 'https://hub.example',
        'resource': 'https://hub.example/mcp',
        'hub_url': 'http://127.0.0.1:8787',
        'allowed_emails': ['fixture-1d11d3d8f5@example.test'],
        'db_path': os.path.join(directory, 'mcp.sqlite3'),
        'events_path': os.path.join(directory, 'mcp-events.json'),
        'events_enabled': False,
    }
    value.update(overrides)
    return value


class EchoCallback:
    """Signed-callback double that echoes the verification challenge."""

    def __init__(self, status=200, tamper=False, record=None):
        self.status = status
        self.tamper = tamper
        self.record = record if record is not None else []

    def __call__(self, url, headers, body, timeout=10.0):
        value = json.loads(body.decode())
        self.record.append({'url': url, 'headers': headers, 'body': value})
        if value.get('type') == 'verification':
            challenge = 'wrong' if self.tamper else value['challenge']
            return self.status, json.dumps({'challenge': challenge}).encode()
        return self.status, b'{}'


class ManagerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.hub = FakeHub()
        self.manager = events.EventsManager(config(self.tmp.name), self.hub, 'https://hub.example', start_threads=False)

    def tearDown(self):
        self.manager.close()
        self.tmp.cleanup()

    def subscribe(self, identity=IDENTITY, name='agent.completed', arguments=None, url=URL, secret=SECRET, **extra):
        callback = EchoCallback()
        with mock.patch.object(events, 'post_callback', callback):
            result = self.manager.handle_subscribe(identity, {
                'name': name,
                'arguments': arguments or {},
                'delivery': {'mode': 'webhook', 'url': url, 'secret': secret},
                **extra,
            })
        return result, callback

    # -- catalog -------------------------------------------------------

    def test_catalog_lists_required_events_with_schemas(self):
        names = [item['name'] for item in self.manager.catalog()]
        for expected in ('agent.completed', 'agent.failed', 'agent.needs_input',
                         'workflow.completed', 'workflow.failed', 'workflow.needs_approval'):
            self.assertIn(expected, names)
        for item in self.manager.catalog():
            self.assertEqual(item['delivery'], ['webhook'])
            self.assertEqual(item['inputSchema']['type'], 'object')
            self.assertEqual(item['payloadSchema']['type'], 'object')
            self.assertTrue(item['payloadSchema']['required'])

    # -- deterministic identity ---------------------------------------

    def test_subscription_id_is_deterministic_and_canonical(self):
        first = events.subscription_id('uid', URL, 'agent.completed', {'project_id': 'p', 'conversation_id': 'c'})
        second = events.subscription_id('uid', URL, 'agent.completed', {'conversation_id': 'c', 'project_id': 'p'})
        other = events.subscription_id('uid2', URL, 'agent.completed', {'project_id': 'p', 'conversation_id': 'c'})
        self.assertEqual(first, second)
        self.assertNotEqual(first, other)
        self.assertTrue(first.startswith('sub_'))

    # -- secrets -------------------------------------------------------

    def test_secret_must_be_whsec_base64_24_to_64_bytes(self):
        self.assertEqual(len(events.parse_secret(SECRET)), 32)
        for bad in ('not-a-secret', 'whsec_', 'whsec_' + base64.b64encode(b'short').decode(),
                    'whsec_' + base64.b64encode(b'x' * 65).decode(), 'whsec_!!!!'):
            with self.assertRaises(events.EventError):
                events.parse_secret(bad)

    # -- subscribe / verification -------------------------------------

    def test_subscribe_verifies_with_signed_fresh_challenge(self):
        result, callback = self.subscribe(arguments={'project_id': 'agent-hub'})
        self.assertTrue(result['id'].startswith('sub_'))
        self.assertTrue(result['refreshBefore'].endswith('Z'))
        self.assertIsNone(result['cursor'])
        self.assertFalse(result['truncated'])
        self.assertEqual(len(callback.record), 1)
        request = callback.record[0]
        self.assertEqual(request['url'], URL)
        self.assertEqual(request['body']['type'], 'verification')
        headers = request['headers']
        expected = events.sign_standard_webhooks(
            KEY, headers['webhook-id'], int(headers['webhook-timestamp']),
            json.dumps(request['body'], sort_keys=True, separators=(',', ':')).encode())
        self.assertEqual(headers['webhook-signature'], expected)
        self.assertEqual(headers['X-MCP-Subscription-Id'], result['id'])

    def test_subscribe_is_idempotent_and_refreshes_existing(self):
        first, _ = self.subscribe()
        second, callback = self.subscribe()
        self.assertEqual(first['id'], second['id'])
        self.assertEqual(len(self.manager.store.all()), 1)
        # The verification cache suppresses a second challenge.
        self.assertEqual(len(callback.record), 0)
        with mock.patch.object(events, 'post_callback', EchoCallback()):
            refreshed = self.manager.handle_subscribe(IDENTITY, {
                'name': 'agent.completed', 'arguments': {},
                'delivery': {'mode': 'webhook', 'url': URL},
                'ttlMs': 1000,
            })
        self.assertEqual(refreshed['id'], first['id'])

    def test_subscribe_challenge_mismatch_is_callback_error(self):
        with mock.patch.object(events, 'post_callback', EchoCallback(tamper=True)):
            with self.assertRaises(events.CallbackError) as caught:
                self.manager.handle_subscribe(IDENTITY, {
                    'name': 'agent.completed', 'arguments': {},
                    'delivery': {'mode': 'webhook', 'url': URL, 'secret': SECRET}})
        self.assertEqual(caught.exception.code, -32015)
        self.assertEqual(caught.exception.data['reason'], 'challenge_failed')
        self.assertEqual(self.manager.store.all(), [])

    def test_subscribe_rejects_non_2xx_verification(self):
        with mock.patch.object(events, 'post_callback', EchoCallback(status=500)):
            with self.assertRaises(events.CallbackError):
                self.manager.handle_subscribe(IDENTITY, {
                    'name': 'agent.completed', 'arguments': {},
                    'delivery': {'mode': 'webhook', 'url': URL, 'secret': SECRET}})

    # -- authorization -------------------------------------------------

    def test_subscribe_rejects_unknown_target_and_foreign_email(self):
        with self.assertRaises(events.EventError):
            self.subscribe(arguments={'conversation_id': 'missing'})
        # FakeHub returns a conversation for any id, so use an unknown project.
        with self.assertRaises(events.EventError):
            self.subscribe(arguments={'project_id': 'nope'})
        outsider = dict(IDENTITY, email='someone@else.example')
        with self.assertRaises(events.EventError):
            self.subscribe(identity=outsider)

    def test_workflow_events_require_workflow_id(self):
        with self.assertRaises(events.EventError):
            self.subscribe(name='workflow.completed', arguments={})

    def test_unsubscribe_is_idempotent_and_principal_scoped(self):
        result, _ = self.subscribe()
        other = dict(IDENTITY, uid='uid-two')
        self.manager.handle_unsubscribe(other, {'name': 'agent.completed', 'arguments': {},
                                                'delivery': {'mode': 'webhook', 'url': URL}})
        self.assertEqual(len(self.manager.store.all()), 1)
        self.manager.handle_unsubscribe(IDENTITY, {'name': 'agent.completed', 'arguments': {},
                                                    'delivery': {'mode': 'webhook', 'url': URL}})
        self.assertEqual(self.manager.store.all(), [])
        self.manager.handle_unsubscribe(IDENTITY, {'name': 'agent.completed', 'arguments': {},
                                                    'delivery': {'mode': 'webhook', 'url': URL}})

    # -- SSRF ----------------------------------------------------------

    def test_callback_url_requires_https_and_no_credentials(self):
        for bad in ('http://example.com/cb', 'https://user:pass@example.com/cb',
                    'https://example.com:8443/cb', 'https://example.com/cb#frag', 'ftp://example.com/cb'):
            with self.assertRaises(events.CallbackError):
                events.validate_callback_url(bad)
        self.assertEqual(events.validate_callback_url(URL).hostname, 'receiver.example.com')

    def test_private_addresses_are_blocked(self):
        for host in ('127.0.0.1', '10.0.0.5', '169.254.169.254', '192.168.1.1', '::1', 'fd00::1'):
            with self.assertRaises(events.CallbackError):
                events.resolve_public_addresses(host)

    def test_post_callback_pins_resolved_public_address(self):
        attempts = []

        class Connection:
            def __init__(self, host, address, port=443, timeout=10.0):
                attempts.append((host, address))

            def request(self, method, target, body=None, headers=None):
                attempts.append(('request', method, target, headers))

            def getresponse(self):
                outer = self

                class Response:
                    status = 204

                    def read(self, limit):
                        return b''

                return Response()

            def close(self):
                pass

        with mock.patch.object(events, 'resolve_public_addresses', return_value=[('93.184.216.34', 2)]), \
                mock.patch.object(events, '_PinnedHTTPSConnection', Connection):
            status, _ = events.post_callback(URL, {'webhook-id': 'x'}, b'{}')
        self.assertEqual(status, 204)
        self.assertEqual(attempts[0], ('receiver.example.com', '93.184.216.34'))

    # -- signing -------------------------------------------------------

    def test_standard_webhooks_signature_format(self):
        signature = events.sign_standard_webhooks(KEY, 'msg_1', 1700000000, b'{"a":1}')
        prefix, digest = signature.split(',', 1)
        self.assertEqual(prefix, 'v1')
        expected = base64.b64encode(hmac.new(KEY, b'msg_1.1700000000.{"a":1}', hashlib.sha256).digest()).decode()
        self.assertEqual(digest, expected)

    # -- delivery ------------------------------------------------------

    def _seed(self):
        result, _ = self.subscribe(arguments={'project_id': 'agent-hub'})
        return result

    def test_delivery_headers_retry_backoff_and_stop_codes(self):
        subscription = self._seed()
        event = {
            'eventId': 'evt_42', 'name': 'agent.completed', 'timestamp': '2026-10-31T00:00:00Z',
            'data': {'conversation_id': 'task-1', 'project_id': 'agent-hub', 'status': 'finished'},
            'conversation_id': 'task-1', 'project_id': 'agent-hub',
        }
        self.manager.store.set_outbox([{'subscription_id': subscription['id'], 'event': event,
                                        'attempts': 0, 'next_at': 0}])
        seen = []

        def failing(url, headers, body, timeout=10.0):
            seen.append(headers)
            return 500, b''

        with mock.patch.object(events, 'post_callback', failing):
            self.assertEqual(self.manager.deliver_due(now=1000), 0)
        pending = self.manager.store.outbox()
        self.assertEqual(pending[0]['attempts'], 1)
        self.assertGreater(pending[0]['next_at'], 1000)
        first = seen[0]
        self.assertEqual(first['webhook-id'], 'evt_42')
        self.assertEqual(first['X-MCP-Subscription-Id'], subscription['id'])
        self.assertTrue(first['webhook-signature'].startswith('v1,'))

        with mock.patch.object(events, 'post_callback', lambda *a, **k: (410, b'')):
            self.manager.deliver_due(now=10_000)
        self.assertEqual(self.manager.store.outbox(), [])

    def test_successful_delivery_removes_outbox_entry(self):
        subscription = self._seed()
        event = {'eventId': 'evt_7', 'name': 'agent.completed', 'timestamp': 't',
                 'data': {'conversation_id': 'c', 'project_id': 'agent-hub'}}
        self.manager.store.set_outbox([{'subscription_id': subscription['id'], 'event': event,
                                        'attempts': 0, 'next_at': 0}])
        with mock.patch.object(events, 'post_callback', lambda *a, **k: (200, b'')):
            self.assertEqual(self.manager.deliver_due(now=1), 1)
        self.assertEqual(self.manager.store.outbox(), [])

    def test_oversized_payload_is_dropped(self):
        subscription = self._seed()
        event = {'eventId': 'evt_big', 'name': 'agent.completed', 'timestamp': 't',
                 'data': {'conversation_id': 'c', 'project_id': 'agent-hub', 'summary': 'x' * (300 * 1024)}}
        self.manager.store.set_outbox([{'subscription_id': subscription['id'], 'event': event,
                                        'attempts': 0, 'next_at': 0}])
        with mock.patch.object(events, 'post_callback', lambda *a, **k: (200, b'')):
            self.assertEqual(self.manager.deliver_due(now=1), 0)
        self.assertEqual(self.manager.store.outbox(), [])

    # -- persistence ---------------------------------------------------

    def test_subscriptions_and_cursor_survive_restart(self):
        subscription = self._seed()
        self.manager.store.set_cursor(321)
        self.manager.store.save()
        reloaded = events.EventsManager(config(self.tmp.name), self.hub, 'https://hub.example', start_threads=False)
        reloaded.close()
        self.assertEqual(reloaded.store.cursor(), 321)
        self.assertEqual([item['id'] for item in reloaded.store.all()], [subscription['id']])

    def test_expired_subscriptions_are_pruned(self):
        subscription = self._seed()
        raw = self.manager.store.state['subscriptions'][subscription['id']]
        raw['expires_at'] = time.time() - 1
        self.manager.store.save()
        reloaded = events.EventsManager(config(self.tmp.name), self.hub, 'https://hub.example', start_threads=False)
        reloaded.close()
        self.assertEqual(reloaded.store.all(), [])

    # -- event generation ---------------------------------------------

    def test_poll_once_correlates_completion_from_journal(self):
        self.subscribe()
        self.hub.journal = {'items': [{
            'id': 900, 'task_id': 'task-9', 'created_at': '2026-10-31T10:00:00Z',
            'name': 'completion', 'status': 'finished', 'project_id': 'agent-hub',
            'title': 'Release build', 'pending': False,
        }], 'cursor': 900}
        produced = self.manager.poll_once()
        self.assertEqual(produced, 1)
        self.assertEqual(self.manager.store.cursor(), 900)
        outbox = self.manager.store.outbox()
        self.assertEqual(len(outbox), 1)
        event = outbox[0]['event']
        self.assertEqual(event['name'], 'agent.completed')
        self.assertEqual(event['eventId'], 'evt_900')
        self.assertEqual(event['data']['conversation_id'], 'task-9')
        self.assertNotIn('prompt', event['data'])
        self.assertNotIn('sk-', event['data']['summary'])
        self.assertIn('[redacted]', event['data']['summary'])

    def test_poll_once_maps_failure_and_needs_input(self):
        with mock.patch.object(events, 'post_callback', EchoCallback()):
            self.manager.handle_subscribe(IDENTITY, {
                'name': 'agent.failed', 'arguments': {},
                'delivery': {'mode': 'webhook', 'url': URL, 'secret': SECRET}})
            self.manager.handle_subscribe(IDENTITY, {
                'name': 'agent.needs_input', 'arguments': {},
                'delivery': {'mode': 'webhook', 'url': URL, 'secret': SECRET}})
        self.hub.journal = {'items': [
            {'id': 1, 'task_id': 'a', 'name': 'error', 'status': 'failed', 'project_id': 'agent-hub'},
            {'id': 2, 'task_id': 'b', 'name': 'status', 'status': 'running', 'project_id': 'agent-hub', 'pending': True},
        ], 'cursor': 2}
        self.assertEqual(self.manager.poll_once(), 2)
        names = sorted(item['event']['name'] for item in self.manager.store.outbox())
        self.assertEqual(names, ['agent.failed', 'agent.needs_input'])

    def test_first_subscription_baselines_cursor_to_head(self):
        self.hub.health = {'latest_event_id': 777}
        self.subscribe()
        self.assertEqual(self.manager.store.cursor(), 777)

    def test_first_poll_baselines_to_journal_head(self):
        self.hub.health = {'latest_event_id': 500}
        self.subscribe()
        self.hub.journal = {'items': [], 'cursor': 500}
        self.manager.poll_once()
        self.assertEqual(self.manager.store.cursor(), 500)
        self.assertIn(('GET', '/api/journal?after=500&limit=100'), self.hub.calls)

    def test_needs_input_fires_once_per_pending_transition(self):
        with mock.patch.object(events, 'post_callback', EchoCallback()):
            self.manager.handle_subscribe(IDENTITY, {
                'name': 'agent.needs_input', 'arguments': {},
                'delivery': {'mode': 'webhook', 'url': URL, 'secret': SECRET}})
        base = {'task_id': 'task-1', 'name': 'status', 'status': 'running', 'project_id': 'agent-hub'}
        self.hub.journal = {'items': [dict(base, id=1, pending=True)], 'cursor': 1}
        self.assertEqual(self.manager.poll_once(), 1)
        self.hub.journal = {'items': [dict(base, id=2, pending=True)], 'cursor': 2}
        self.assertEqual(self.manager.poll_once(), 0)
        self.hub.journal = {'items': [dict(base, id=3, pending=False)], 'cursor': 3}
        self.assertEqual(self.manager.poll_once(), 0)
        self.hub.journal = {'items': [dict(base, id=4, pending=True)], 'cursor': 4}
        self.assertEqual(self.manager.poll_once(), 1)

    def test_filters_suppress_unmatched_events(self):
        self.subscribe(arguments={'project_id': 'agent-hub'})
        self.hub.journal = {'items': [{
            'id': 5, 'task_id': 'x', 'name': 'completion', 'status': 'finished',
            'project_id': 'other-project', 'title': 't',
        }], 'cursor': 5}
        self.manager.poll_once()
        self.assertEqual(self.manager.store.outbox(), [])

    def test_journal_unavailable_does_not_advance_cursor(self):
        class Broken:
            def request(self, method, path, payload=None):
                raise RuntimeError('down')
        self.manager.hub = Broken()
        self.assertEqual(self.manager.poll_once(), 0)
        self.assertEqual(self.manager.store.cursor(), 0)

    def _attach_workflows(self):
        class Store:
            def __init__(self):
                self.events = []
                self.workflows = []

            def max_event_id(self):
                return max([int(item['id']) for item in self.events], default=0)

            def events_after(self, after_id=0, limit=100, workflow_id=None):
                return [item for item in self.events if int(item['id']) > after_id][:limit]

            def get_workflow_by_id(self, workflow_id):
                return next((item for item in self.workflows if item['id'] == workflow_id), None)

            def list_workflows(self, principal, status=None, limit=20, offset=0):
                return [item for item in self.workflows if item.get('status') == status][:limit]

        store = Store()
        service = type('Service', (), {'store': store})()
        self.manager.workflows = service
        self.manager.store.set_workflow_cursor(0)
        return store

    def test_workflow_completion_and_failure_events_flow_to_outbox(self):
        store = self._attach_workflows()
        with mock.patch.object(events, 'post_callback', EchoCallback()):
            self.manager.handle_subscribe(IDENTITY, {
                'name': 'workflow.completed', 'arguments': {'workflow_id': 'wf-1'},
                'delivery': {'mode': 'webhook', 'url': URL, 'secret': SECRET}})
            self.manager.handle_subscribe(IDENTITY, {
                'name': 'workflow.failed', 'arguments': {'workflow_id': 'wf-2'},
                'delivery': {'mode': 'webhook', 'url': URL, 'secret': SECRET}})
        store.workflows = [
            {'id': 'wf-1', 'project_id': 'agent-hub', 'status': 'completed'},
            {'id': 'wf-2', 'project_id': 'agent-hub', 'status': 'cancelled'},
        ]
        store.events = [
            {'id': 11, 'type': 'workflow.completed', 'workflow_id': 'wf-1', 'created_at': 't', 'data': {}},
            {'id': 12, 'type': 'workflow.cancelled', 'workflow_id': 'wf-2', 'created_at': 't', 'data': {}},
        ]
        self.assertEqual(self.manager.poll_once(), 2)
        emitted = {item['event']['name']: item['event'] for item in self.manager.store.outbox()}
        self.assertEqual(set(emitted), {'workflow.completed', 'workflow.failed'})
        self.assertEqual(emitted['workflow.completed']['eventId'], 'evt_wf_11')
        self.assertEqual(emitted['workflow.completed']['data']['project_id'], 'agent-hub')
        self.assertEqual(emitted['workflow.failed']['data']['workflow_id'], 'wf-2')

    def test_workflow_needs_approval_is_emitted_once_per_step_set(self):
        store = self._attach_workflows()
        with mock.patch.object(events, 'post_callback', EchoCallback()):
            self.manager.handle_subscribe(IDENTITY, {
                'name': 'workflow.needs_approval', 'arguments': {'workflow_id': 'wf-9'},
                'delivery': {'mode': 'webhook', 'url': URL, 'secret': SECRET}})
        store.workflows = [{
            'id': 'wf-9', 'project_id': 'p', 'status': 'awaiting_approval',
            'steps': [{'step_key': 'fix', 'status': 'awaiting_approval'}],
        }]
        self.assertEqual(self.manager.poll_once(), 1)
        self.assertEqual(self.manager.poll_once(), 0)
        event = self.manager.store.outbox()[0]['event']
        self.assertEqual(event['name'], 'workflow.needs_approval')
        self.assertEqual(event['data']['status'], 'awaiting_approval')
        store.workflows[0]['steps'].append({'step_key': 'deploy', 'status': 'awaiting_approval'})
        self.assertEqual(self.manager.poll_once(), 1)

    def test_redaction_strips_secrets(self):
        text = 'token=abcdef whsec_abc123 sk-0123456789abcdefghij Authorization: Bearer xyz'
        cleaned = events.redact_secrets(text)
        for leaked in ('abcdef', 'whsec_abc123', 'sk-0123456789abcdefghij'):
            self.assertNotIn(leaked, cleaned)


if __name__ == '__main__':
    unittest.main()
