"""MCP Events for the Agent Hub gateway (ChatGPT Work and dots).

Implements the server side of the MCP Events extension described at
https://developers.openai.com/plugins/build/mcp-events:

- ``events/list``, ``events/subscribe`` and ``events/unsubscribe`` as JSON-RPC
  methods on the same authenticated ``/mcp`` endpoint as the tools.
- Durable, idempotent subscriptions keyed by a deterministic id derived from
  the authenticated principal, callback URL, event name and canonical
  arguments.
- HTTPS callback verification with a signed, single-use challenge, and
  Standard Webhooks signed delivery of one event per request.
- Durable event generation from the Hub's event journal (agent lifecycle
  transitions), not from polling the full conversation list.

All outbound requests are SSRF-guarded: the destination is resolved at
connection time, every resolved address must be public, and the connection is
pinned to the verified address while TLS still validates the original
hostname. Redirects are never followed.

Secrets are never written to logs. Event payloads never include raw agent
prompts.
"""

from __future__ import annotations

import base64
import datetime
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import re
import secrets
import socket
import ssl
import threading
import time
import urllib.parse

try:
    import hub_mcp_workflow as workflow_module
except ImportError:  # workflow module is optional
    workflow_module = None

MAX_PAYLOAD = 256 * 1024
DEFAULT_TTL_MS = 7 * 24 * 60 * 60 * 1000
MAX_TTL_MS = 30 * 24 * 60 * 60 * 1000
VERIFY_CACHE_TTL = 12 * 60 * 60
DELIVERY_TIMEOUT = 10.0
MAX_ATTEMPTS = 8
BACKOFF_CAP = 60 * 60
STORE_VERSION = 1
MAX_SUBSCRIPTIONS = 200
MAX_OUTBOX = 2000
MAX_SUMMARY = 1000
USER_AGENT = 'AgentHub-MCP-Events/1.0 (+https://hub.example.invalid)'

SECRET_RE = re.compile(r'^whsec_[A-Za-z0-9+/=_-]+$')
IPV4_MAPPED = ipaddress.ip_network('::ffff:0:0/96')

CATALOG = (
    {
        'name': 'agent.completed',
        'description': 'An Agent Hub task or spawned agent finished successfully.',
        'properties': {
            'project_id': 'Only tasks in this project.',
            'conversation_id': 'Only this conversation or spawned agent.',
        },
        'required_data': ('conversation_id', 'project_id', 'status'),
    },
    {
        'name': 'agent.failed',
        'description': 'An Agent Hub task or spawned agent failed, disappeared or was stopped.',
        'properties': {
            'project_id': 'Only tasks in this project.',
            'conversation_id': 'Only this conversation or spawned agent.',
        },
        'required_data': ('conversation_id', 'project_id', 'status'),
    },
    {
        'name': 'agent.needs_input',
        'description': 'An Agent Hub agent is blocked on a question that needs an answer.',
        'properties': {
            'project_id': 'Only tasks in this project.',
            'conversation_id': 'Only this conversation or spawned agent.',
        },
        'required_data': ('conversation_id', 'project_id', 'status'),
    },
    {
        'name': 'workflow.completed',
        'description': 'A durable Agent Hub workflow reached a completed state.',
        'properties': {
            'project_id': 'Only workflows in this project.',
            'workflow_id': 'Only this workflow.',
        },
        'required_data': ('workflow_id', 'project_id', 'status'),
    },
    {
        'name': 'workflow.failed',
        'description': 'A durable Agent Hub workflow reached a failed or cancelled state.',
        'properties': {
            'project_id': 'Only workflows in this project.',
            'workflow_id': 'Only this workflow.',
        },
        'required_data': ('workflow_id', 'project_id', 'status'),
    },
    {
        'name': 'workflow.needs_approval',
        'description': 'A durable Agent Hub workflow is waiting for human approval.',
        'properties': {
            'project_id': 'Only workflows in this project.',
            'workflow_id': 'Only this workflow.',
        },
        'required_data': ('workflow_id', 'project_id', 'status'),
    },
)

EVENT_NAMES = tuple(item['name'] for item in CATALOG)
WORKFLOW_EVENTS = frozenset(name for name in EVENT_NAMES if name.startswith('workflow.'))


class EventError(Exception):
    """Protocol error mapped to a JSON-RPC error response."""

    def __init__(self, message, code=-32602, data=None):
        super().__init__(message)
        self.message = message
        self.code = code
        self.data = data


class CallbackError(EventError):
    def __init__(self, reason, message=None):
        super().__init__(message or 'Callback URL could not be verified', -32015, {'reason': reason})
        self.reason = reason


def canonical_json(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False)


def normalize_arguments(value) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise EventError('arguments must be an object')
    return json.loads(canonical_json(value))


def subscription_id(principal: str, url: str, name: str, arguments: dict) -> str:
    material = canonical_json({
        'principal': principal,
        'url': url,
        'name': name,
        'arguments': arguments,
    })
    return 'sub_' + hashlib.sha256(material.encode('utf-8')).hexdigest()[:32]


def parse_secret(secret: str) -> bytes:
    if not isinstance(secret, str) or not SECRET_RE.match(secret):
        raise EventError('delivery.secret must start with whsec_', -32602, {'reason': 'invalid_secret'})
    encoded = secret[len('whsec_'):]
    try:
        key = base64.b64decode(encoded, validate=True)
    except (ValueError, TypeError):
        raise EventError('delivery.secret is not valid base64', -32602, {'reason': 'invalid_secret'})
    if not 24 <= len(key) <= 64:
        raise EventError('delivery.secret must decode to 24-64 bytes', -32602, {'reason': 'invalid_secret'})
    return key


def sign_standard_webhooks(key: bytes, message_id: str, timestamp: int, body: bytes) -> str:
    content = f'{message_id}.{timestamp}.'.encode('utf-8') + body
    digest = hmac.new(key, content, hashlib.sha256).digest()
    return 'v1,' + base64.b64encode(digest).decode('ascii')


def _is_public(address: ipaddress._BaseAddress) -> bool:
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return not (
        address.is_private or address.is_loopback or address.is_link_local
        or address.is_multicast or address.is_reserved or address.is_unspecified
    )


def validate_callback_url(url) -> urllib.parse.SplitResult:
    if not isinstance(url, str) or not url or len(url) > 2048:
        raise CallbackError('invalid_url', 'delivery.url is required')
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        raise CallbackError('invalid_url', 'delivery.url is invalid')
    if parsed.scheme != 'https':
        raise CallbackError('insecure_url', 'Callback URL must use https')
    if not parsed.hostname:
        raise CallbackError('invalid_url', 'Callback URL needs a host')
    if parsed.username or parsed.password:
        raise CallbackError('invalid_url', 'Callback URL must not include credentials')
    if parsed.fragment:
        raise CallbackError('invalid_url', 'Callback URL must not include a fragment')
    if parsed.port not in (None, 443):
        raise CallbackError('invalid_url', 'Callback URL must use port 443')
    return parsed


def resolve_public_addresses(host: str) -> list[tuple[str, int]]:
    try:
        infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except OSError:
        raise CallbackError('dns_failed', 'Callback host did not resolve')
    addresses = []
    seen = set()
    for info in infos:
        raw = info[4][0]
        try:
            address = ipaddress.ip_address(raw)
        except ValueError:
            raise CallbackError('invalid_address', 'Callback host resolved to an invalid address')
        if not _is_public(address):
            raise CallbackError('private_address', 'Callback host resolves to a non-public address')
        if raw not in seen:
            seen.add(raw)
            addresses.append((raw, info[0]))
    if not addresses:
        raise CallbackError('dns_failed', 'Callback host did not resolve')
    return addresses


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS connection pinned to a verified IP while validating the hostname."""

    def __init__(self, host: str, address: str, port: int = 443, timeout: float = DELIVERY_TIMEOUT):
        super().__init__(host, port, timeout=timeout, context=ssl.create_default_context())
        self._pinned_address = address

    def connect(self):
        self.sock = socket.create_connection((self._pinned_address, self.port), self.timeout)
        self.sock = self._context.wrap_socket(self.sock, server_hostname=self.host)


def post_callback(url: str, headers: dict, body: bytes, timeout: float = DELIVERY_TIMEOUT) -> tuple[int, bytes]:
    """POST once to an HTTPS callback, pinned to a verified public address."""
    parsed = validate_callback_url(url)
    addresses = resolve_public_addresses(parsed.hostname)
    address, family = addresses[0]
    target = parsed.path or '/'
    if parsed.query:
        target += '?' + parsed.query
    request_headers = {
        'Content-Type': 'application/json',
        'User-Agent': USER_AGENT,
        'Content-Length': str(len(body)),
        'Host': parsed.hostname,
    }
    request_headers.update(headers)
    connection = _PinnedHTTPSConnection(parsed.hostname, address, timeout=timeout)
    try:
        connection.request('POST', target, body=body, headers=request_headers)
        response = connection.getresponse()
        payload = response.read(64 * 1024)
        return response.status, payload
    except (OSError, ssl.SSLError, http.client.HTTPException) as error:
        raise CallbackError('transport_error', f'Callback request failed: {type(error).__name__}')
    finally:
        try:
            connection.close()
        except Exception:
            pass


class SubscriptionStore:
    """Durable JSON store for subscriptions, outbox and the journal cursor."""

    def __init__(self, path: str):
        self.path = path
        self.lock = threading.RLock()
        self.state = {'version': STORE_VERSION, 'cursor': 0, 'subscriptions': {},
                      'outbox': [], 'verifications': {}, 'pending': {},
                      'workflow_cursor': 0, 'workflow_approvals': {}}
        self._load()

    def _load(self) -> None:
        try:
            with open(self.path, 'r', encoding='utf-8') as handle:
                value = json.load(handle)
        except FileNotFoundError:
            return
        except (OSError, ValueError):
            return
        if not isinstance(value, dict):
            return
        subscriptions = value.get('subscriptions')
        if isinstance(subscriptions, dict):
            self.state['subscriptions'] = {key: item for key, item in subscriptions.items() if isinstance(item, dict)}
        if isinstance(value.get('outbox'), list):
            self.state['outbox'] = [item for item in value['outbox'] if isinstance(item, dict)][-MAX_OUTBOX:]
        if isinstance(value.get('verifications'), dict):
            self.state['verifications'] = value['verifications']
        if isinstance(value.get('pending'), dict):
            self.state['pending'] = {str(key): bool(item) for key, item in value['pending'].items()}
        if isinstance(value.get('workflow_approvals'), dict):
            self.state['workflow_approvals'] = {
                str(key): [str(item) for item in (steps or [])]
                for key, steps in value['workflow_approvals'].items() if isinstance(steps, list)}
        try:
            self.state['workflow_cursor'] = max(0, int(value.get('workflow_cursor') or 0))
        except (TypeError, ValueError):
            self.state['workflow_cursor'] = 0
        try:
            self.state['cursor'] = max(0, int(value.get('cursor') or 0))
        except (TypeError, ValueError):
            self.state['cursor'] = 0

    def save(self) -> None:
        with self.lock:
            directory = os.path.dirname(self.path)
            if directory:
                os.makedirs(directory, exist_ok=True)
            temporary = f'{self.path}.{os.getpid()}.{threading.get_ident()}.tmp'
            with open(temporary, 'w', encoding='utf-8') as handle:
                json.dump(self.state, handle, ensure_ascii=False, sort_keys=True)
            os.chmod(temporary, 0o600)
            os.replace(temporary, self.path)

    # -- cursor --------------------------------------------------------

    def cursor(self) -> int:
        with self.lock:
            return int(self.state.get('cursor') or 0)

    def set_cursor(self, value: int) -> None:
        with self.lock:
            self.state['cursor'] = max(0, int(value))

    # -- pending transitions ------------------------------------------

    def pending(self, key: str) -> bool:
        with self.lock:
            return bool(self.state['pending'].get(key))

    def set_workflow_cursor(self, value: int) -> None:
        with self.lock:
            self.state['workflow_cursor'] = max(0, int(value))

    def set_workflow_approvals(self, workflow_id: str, steps: list[str]) -> None:
        with self.lock:
            approvals = self.state['workflow_approvals']
            if steps:
                approvals[workflow_id] = list(steps)
            else:
                approvals.pop(workflow_id, None)

    def set_pending(self, key: str, value: bool) -> None:
        with self.lock:
            pending = self.state['pending']
            if value:
                pending[key] = True
                if len(pending) > 500:
                    for stale in list(pending)[:len(pending) - 400]:
                        pending.pop(stale, None)
            else:
                pending.pop(key, None)

    # -- subscriptions -------------------------------------------------

    def all(self) -> list[dict]:
        with self.lock:
            return [dict(item) for item in self.state['subscriptions'].values()]

    def get(self, key: str) -> dict | None:
        with self.lock:
            item = self.state['subscriptions'].get(key)
            return dict(item) if item else None

    def put(self, item: dict) -> None:
        with self.lock:
            self.state['subscriptions'][item['id']] = item

    def remove(self, key: str) -> bool:
        with self.lock:
            return self.state['subscriptions'].pop(key, None) is not None

    # -- outbox --------------------------------------------------------

    def outbox(self) -> list[dict]:
        with self.lock:
            return list(self.state['outbox'])

    def set_outbox(self, items: list[dict]) -> None:
        with self.lock:
            self.state['outbox'] = items[-MAX_OUTBOX:]

    # -- verification cache -------------------------------------------

    def verification_valid(self, key: str, now: float) -> bool:
        with self.lock:
            entry = self.state['verifications'].get(key)
            return bool(entry and float(entry) > now)

    def mark_verified(self, key: str, until: float) -> None:
        with self.lock:
            self.state['verifications'][key] = until


def _iso(timestamp: float) -> str:
    return datetime.datetime.fromtimestamp(timestamp, datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


class EventsManager:
    def __init__(self, config: dict, hub, issuer: str, start_threads: bool = True, workflows=None):
        self.workflows = workflows
        path = config.get('events_path')
        if not path:
            base = os.path.dirname(os.path.expanduser(config.get('db_path') or '~/.local/share/agent-hub/mcp.sqlite3'))
            path = os.path.join(base, 'mcp-events.json')
        self.store = SubscriptionStore(path)
        self.hub = hub
        self.issuer = issuer.rstrip('/')
        self.allowed_emails = {str(email).strip().lower() for email in config.get('allowed_emails') or []}
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._wake = threading.Event()
        self._failure_logged = False
        self._summary_cache: dict[str, tuple[float, dict]] = {}
        self._project_cache: dict[str, tuple[float, bool]] = {}
        self._prune()
        self.store.save()
        if start_threads:
            for target in (self._watch_loop, self._delivery_loop):
                thread = threading.Thread(target=target, daemon=True)
                thread.start()
                self._threads.append(thread)

    # -- lifecycle -----------------------------------------------------

    def close(self) -> None:
        self._stop.set()
        self._wake.set()
        for thread in self._threads:
            thread.join(timeout=2)

    def _prune(self) -> None:
        now = time.time()
        with self.store.lock:
            subscriptions = self.store.state['subscriptions']
            for key in list(subscriptions):
                item = subscriptions[key]
                expires = item.get('expires_at')
                if expires is not None and float(expires) <= now:
                    subscriptions.pop(key, None)
            verifications = self.store.state['verifications']
            for key in list(verifications):
                if float(verifications[key]) <= now:
                    verifications.pop(key, None)

    # -- catalog -------------------------------------------------------

    def catalog(self) -> list[dict]:
        events = []
        for entry in CATALOG:
            properties = {name: {'type': 'string', 'description': text}
                          for name, text in entry['properties'].items()}
            events.append({
                'name': entry['name'],
                'description': entry['description'],
                'delivery': ['webhook'],
                'inputSchema': {
                    'type': 'object',
                    'properties': properties,
                    'additionalProperties': False,
                },
                'payloadSchema': {
                    'type': 'object',
                    'properties': {
                        'conversation_id': {'type': 'string'},
                        'workflow_id': {'type': 'string'},
                        'project_id': {'type': 'string'},
                        'status': {'type': 'string'},
                        'summary': {'type': 'string'},
                        'url': {'type': 'string'},
                    },
                    'required': list(entry['required_data']),
                    'additionalProperties': False,
                },
            })
        return events

    def _definition(self, name: str) -> dict:
        for entry in CATALOG:
            if entry['name'] == name:
                return entry
        raise EventError(f'Unknown event: {name}', -32602, {'reason': 'unknown_event'})

    # -- filters -------------------------------------------------------

    def _validate_arguments(self, name: str, arguments: dict) -> dict:
        definition = self._definition(name)
        allowed = set(definition['properties'])
        unknown = sorted(set(arguments) - allowed)
        if unknown:
            raise EventError(f'Unknown filter: {unknown[0]}', -32602, {'reason': 'unknown_filter'})
        for key, value in arguments.items():
            if not isinstance(value, str) or not value.strip() or len(value) > 200:
                raise EventError(f'{key} must be a non-empty string', -32602, {'reason': 'invalid_filter'})
        if name in WORKFLOW_EVENTS and not arguments.get('workflow_id'):
            raise EventError('workflow_id is required for workflow events', -32602, {'reason': 'invalid_filter'})
        return arguments

    def _authorize_arguments(self, identity: dict, name: str, arguments: dict) -> None:
        """Reject filters that reference targets this principal cannot see."""
        if identity.get('email', '').lower() not in self.allowed_emails:
            raise EventError('Not authorized', -32602, {'reason': 'unauthorized'})
        conversation_id = arguments.get('conversation_id')
        if conversation_id:
            conversation = self._fetch_conversation(conversation_id)
            if conversation is None:
                raise EventError('Conversation not found', -32602, {'reason': 'unknown_target'})
            project_id = arguments.get('project_id')
            if project_id and conversation.get('project_id') and conversation['project_id'] != project_id:
                raise EventError('Conversation is not in that project', -32602, {'reason': 'unauthorized'})
        project_id = arguments.get('project_id')
        if project_id:
            if not self._project_exists(project_id):
                raise EventError('Project not found', -32602, {'reason': 'unknown_target'})

    def _project_exists(self, project_id: str) -> bool:
        cached = self._project_cache.get(project_id)
        now = time.time()
        if cached and cached[0] > now:
            return cached[1]
        try:
            result = self.hub.request('GET', '/api/projects')
            exists = any(str(item.get('id')) == project_id for item in result.get('projects') or [])
        except Exception:
            exists = False
        self._project_cache = {key: value for key, value in self._project_cache.items() if value[0] > now}
        self._project_cache[project_id] = (now + 60, exists)
        return exists

    def _fetch_conversation(self, conversation_id: str) -> dict | None:
        now = time.time()
        cached = self._summary_cache.get(conversation_id)
        if cached and cached[0] > now:
            return cached[1] or None
        try:
            value = self.hub.request('GET', '/api/conversations/' + urllib.parse.quote(conversation_id, safe=''))
        except Exception:
            self._summary_cache = {key: item for key, item in self._summary_cache.items() if item[0] > now}
            self._summary_cache[conversation_id] = (now + 30, {})
            return None
        if not isinstance(value, dict) or not value:
            return None
        self._summary_cache = {key: item for key, item in self._summary_cache.items() if item[0] > now}
        self._summary_cache[conversation_id] = (now + 30, value)
        return value

    # -- JSON-RPC methods ---------------------------------------------

    def handle_list(self, identity: dict, params: dict) -> dict:
        return {'events': self.catalog()}

    def handle_subscribe(self, identity: dict, params: dict) -> dict:
        if not isinstance(params, dict):
            raise EventError('params must be an object')
        name = params.get('name')
        if not isinstance(name, str):
            raise EventError('name is required')
        arguments = normalize_arguments(params.get('arguments'))
        self._validate_arguments(name, arguments)
        self._authorize_arguments(identity, name, arguments)
        delivery = params.get('delivery')
        if not isinstance(delivery, dict) or delivery.get('mode') != 'webhook':
            raise EventError('delivery.mode must be webhook', -32602, {'reason': 'unsupported_delivery'})
        url = delivery.get('url')
        validate_callback_url(url)
        principal = str(identity.get('uid') or identity.get('email') or '')
        if not principal:
            raise EventError('Not authorized', -32602, {'reason': 'unauthorized'})
        key = subscription_id(principal, url, name, arguments)
        existing = self.store.get(key)
        secret_value = delivery.get('secret')
        if secret_value is None:
            if not existing:
                raise EventError('delivery.secret is required', -32602, {'reason': 'invalid_secret'})
            secret_key = base64.b64decode(existing['secret'][len('whsec_'):])
            stored_secret = existing['secret']
        else:
            secret_key = parse_secret(secret_value)
            stored_secret = secret_value

        verification_key = hashlib.sha256(f'{principal}\n{url}'.encode('utf-8')).hexdigest()
        now = time.time()
        if not self.store.verification_valid(verification_key, now):
            self._verify_callback(url, key, secret_key)
            self.store.mark_verified(verification_key, now + VERIFY_CACHE_TTL)

        ttl_ms = params.get('ttlMs')
        if ttl_ms is None:
            lifetime = DEFAULT_TTL_MS
        elif isinstance(ttl_ms, bool) or not isinstance(ttl_ms, int) or ttl_ms <= 0:
            raise EventError('ttlMs must be a positive integer or null', -32602, {'reason': 'invalid_ttl'})
        else:
            lifetime = min(ttl_ms, MAX_TTL_MS)
        expires_at = now + lifetime / 1000.0

        record = {
            'id': key,
            'principal': principal,
            'email': str(identity.get('email') or '').lower(),
            'name': name,
            'arguments': arguments,
            'url': url,
            'secret': stored_secret,
            'created_at': existing.get('created_at') if existing else now,
            'updated_at': now,
            'expires_at': expires_at,
        }
        self._enforce_quota()
        if not existing and not self.store.all() and not self.store.outbox():
            head = self._baseline_cursor()
            if head:
                self.store.set_cursor(head)
            workflow_store = self._workflow_store()
            if workflow_store is not None:
                try:
                    self.store.set_workflow_cursor(int(workflow_store.max_event_id() or 0))
                except Exception:
                    pass
        self.store.put(record)
        self.store.save()
        return {
            'id': key,
            'refreshBefore': _iso(expires_at),
            'cursor': None,
            'truncated': False,
        }

    def handle_unsubscribe(self, identity: dict, params: dict) -> dict:
        if not isinstance(params, dict):
            raise EventError('params must be an object')
        principal = str(identity.get('uid') or identity.get('email') or '')
        provided = params.get('id')
        if isinstance(provided, str) and provided:
            record = self.store.get(provided)
            if record and record.get('principal') == principal:
                self.store.remove(provided)
                self.store.save()
            return {}
        name = params.get('name')
        arguments = normalize_arguments(params.get('arguments'))
        delivery = params.get('delivery') if isinstance(params.get('delivery'), dict) else {}
        url = delivery.get('url')
        if not isinstance(name, str) or not isinstance(url, str):
            raise EventError('name and delivery.url are required', -32602, {'reason': 'invalid_request'})
        key = subscription_id(principal, url, name, arguments)
        if self.store.remove(key):
            self.store.save()
        return {}

    def _enforce_quota(self) -> None:
        subscriptions = self.store.all()
        if len(subscriptions) < MAX_SUBSCRIPTIONS:
            return
        oldest = sorted(subscriptions, key=lambda item: float(item.get('updated_at') or 0))[0]
        self.store.remove(oldest['id'])

    # -- callback verification ----------------------------------------

    def _verify_callback(self, url: str, subscription: str, secret_key: bytes) -> None:
        challenge = secrets.token_urlsafe(32)
        message_id = 'msg_verification_' + secrets.token_hex(12)
        body = canonical_json({'type': 'verification', 'challenge': challenge}).encode('utf-8')
        timestamp = int(time.time())
        headers = {
            'webhook-id': message_id,
            'webhook-timestamp': str(timestamp),
            'webhook-signature': sign_standard_webhooks(secret_key, message_id, timestamp, body),
            'X-MCP-Subscription-Id': subscription,
        }
        try:
            status, payload = post_callback(url, headers, body)
        except CallbackError:
            raise
        if not 200 <= status < 300:
            raise CallbackError('challenge_failed', f'Callback verification returned {status}')
        try:
            value = json.loads(payload.decode('utf-8'))
        except (UnicodeDecodeError, ValueError):
            raise CallbackError('challenge_failed', 'Callback did not return JSON')
        echoed = value.get('challenge') if isinstance(value, dict) else None
        if not isinstance(echoed, str) or not hmac.compare_digest(echoed, challenge):
            raise CallbackError('challenge_failed', 'Callback challenge did not match')

    # -- event generation ---------------------------------------------

    def _watch_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.poll_once()
            except Exception as error:  # never let the watcher die
                if not self._failure_logged:
                    sys_stderr(f'event watcher paused: {type(error).__name__}')
                    self._failure_logged = True
            self._wake.wait(5.0)
            self._wake.clear()

    def _baseline_cursor(self) -> int:
        """Start at the current journal head instead of replaying history."""
        try:
            health = self.hub.request('GET', '/api/health')
            return max(0, int(health.get('latest_event_id') or 0))
        except Exception:
            return 0

    def poll_once(self) -> int:
        cursor = self.store.cursor()
        if cursor == 0:
            cursor = self._baseline_cursor()
            if cursor:
                self.store.set_cursor(cursor)
                self.store.save()
        try:
            page = self.hub.request('GET', f'/api/journal?after={cursor}&limit=100')
        except Exception:
            return 0
        if not isinstance(page, dict):
            return 0
        items = page.get('items') or []
        new_cursor = cursor
        produced = 0
        for item in items:
            if not isinstance(item, dict):
                continue
            try:
                event_id = int(item.get('id') or 0)
            except (TypeError, ValueError):
                continue
            new_cursor = max(new_cursor, event_id)
            for event in self._events_for_item(item):
                if self._enqueue(event):
                    produced += 1
        if new_cursor != cursor:
            self.store.set_cursor(new_cursor)
            self.store.save()
        produced += self._poll_workflow_events()
        produced += self._poll_approvals()
        return produced

    # -- workflow outbox ----------------------------------------------

    def _workflow_store(self):
        store = getattr(self.workflows, 'store', None)
        if store is None or workflow_module is None:
            return None
        return store

    def _workflow_project(self, workflow_id: str) -> str:
        store = self._workflow_store()
        if store is None:
            return ''
        try:
            workflow = store.get_workflow_by_id(workflow_id)
            return str(workflow.get('project_id') or '') if workflow else ''
        except Exception:
            return ''

    def _poll_workflow_events(self) -> int:
        store = self._workflow_store()
        if store is None:
            return 0
        cursor = int(self.store.state.get('workflow_cursor') or 0)
        try:
            records = workflow_module.drain_events(store, after_id=cursor, limit=100)
        except Exception:
            return 0
        produced = 0
        for record in records:
            try:
                event_id = int(record.get('id') or 0)
            except (TypeError, ValueError):
                continue
            cursor = max(cursor, event_id)
            event = self._workflow_event(record)
            if event and self._enqueue(event):
                produced += 1
        if int(self.store.state.get('workflow_cursor') or 0) != cursor:
            self.store.set_workflow_cursor(cursor)
            self.store.save()
        return produced

    def _workflow_event(self, record: dict) -> dict | None:
        kind = str(record.get('type') or '')
        name = None
        if kind == 'workflow.completed':
            name = 'workflow.completed'
        elif kind in {'workflow.failed', 'workflow.cancelled'}:
            name = 'workflow.failed'
        if name is None:
            return None
        workflow_id = str(record.get('workflow_id') or '')
        if not workflow_id:
            return None
        project_id = self._workflow_project(workflow_id)
        status = 'completed' if name == 'workflow.completed' else 'failed'
        return {
            'eventId': 'evt_wf_' + str(record.get('id')),
            'name': name,
            'timestamp': record.get('created_at') or _iso(time.time()),
            'data': {
                'workflow_id': workflow_id,
                'project_id': project_id,
                'status': status,
                'url': self.issuer + '/?workflow=' + urllib.parse.quote(workflow_id, safe=''),
            },
            'workflow_id': workflow_id,
            'project_id': project_id,
        }

    def _poll_approvals(self) -> int:
        store = self._workflow_store()
        if store is None:
            return 0
        principals = {item.get('principal') for item in self.store.all()
                      if item.get('name') == 'workflow.needs_approval'}
        produced = 0
        for principal in principals:
            if not principal:
                continue
            try:
                workflows = store.list_workflows(principal, status='awaiting_approval', limit=50)
            except Exception:
                continue
            for workflow in workflows:
                workflow_id = str(workflow.get('id') or '')
                if not workflow_id:
                    continue
                steps = [str(step.get('step_key')) for step in workflow.get('steps') or []
                         if step.get('status') == 'awaiting_approval' and step.get('step_key')]
                seen = set(self.store.state['workflow_approvals'].get(workflow_id) or [])
                fresh = sorted(set(steps) - seen)
                self.store.set_workflow_approvals(workflow_id, sorted(set(steps)))
                if not fresh:
                    continue
                digest = hashlib.sha256(f'{workflow_id}:{",".join(fresh)}'.encode('utf-8')).hexdigest()[:16]
                project_id = str(workflow.get('project_id') or '')
                if self._enqueue({
                    'eventId': 'evt_wfa_' + digest,
                    'name': 'workflow.needs_approval',
                    'timestamp': _iso(time.time()),
                    'data': {
                        'workflow_id': workflow_id,
                        'project_id': project_id,
                        'status': 'awaiting_approval',
                        'url': self.issuer + '/?workflow=' + urllib.parse.quote(workflow_id, safe=''),
                    },
                    'workflow_id': workflow_id,
                    'project_id': project_id,
                }):
                    produced += 1
        if produced:
            self.store.save()
        return produced

    def _events_for_item(self, item: dict) -> list[dict]:
        name = str(item.get('name') or '')
        status = str(item.get('status') or '').lower()
        conversation_id = str(item.get('task_id') or '')
        project_id = str(item.get('project_id') or '')
        pending = bool(item.get('pending'))
        event_name = None
        if name == 'completion' and status in {'finished', 'completed', 'done', 'succeeded'}:
            event_name = 'agent.completed'
        elif name == 'error' or status in {'failed', 'stopped', 'error'}:
            event_name = 'agent.failed'
        elif pending and conversation_id and not self.store.pending(conversation_id):
            event_name = 'agent.needs_input'
        if conversation_id:
            self.store.set_pending(conversation_id, pending)
        if not event_name or not conversation_id:
            return []
        return [self._agent_event(event_name, item, conversation_id, project_id)]

    def _agent_event(self, event_name: str, item: dict, conversation_id: str, project_id: str) -> dict:
        summary = ''
        if event_name in {'agent.completed', 'agent.needs_input'}:
            conversation = self._fetch_conversation(conversation_id)
            if conversation:
                summary = redact_secrets(str(conversation.get('agent_done_summary') or conversation.get('summary') or ''))[:MAX_SUMMARY]
        timestamp = item.get('created_at') or _iso(time.time())
        data = {
            'conversation_id': conversation_id,
            'project_id': project_id,
            'status': str(item.get('status') or ''),
            'url': self._conversation_url(conversation_id),
        }
        if summary:
            data['summary'] = summary
        event_id = item.get('id')
        return {
            'eventId': 'evt_' + str(event_id),
            'name': event_name,
            'timestamp': timestamp,
            'data': data,
            'conversation_id': conversation_id,
            'project_id': project_id,
        }

    def _conversation_url(self, conversation_id: str) -> str:
        return f'{self.issuer}/?conversation={urllib.parse.quote(conversation_id, safe="")}'

    def _enqueue(self, event: dict) -> bool:
        now = time.time()
        matched = []
        for subscription in self.store.all():
            if subscription.get('name') != event['name']:
                continue
            if not self._matches(subscription, event):
                continue
            if float(subscription.get('expires_at') or 0) <= now:
                continue
            matched.append(subscription['id'])
        if not matched:
            return False
        outbox = self.store.outbox()
        for subscription_id_value in matched:
            outbox.append({
                'subscription_id': subscription_id_value,
                'event': event,
                'attempts': 0,
                'next_at': now,
            })
        self.store.set_outbox(outbox)
        self.store.save()
        self._wake.set()
        return True

    @staticmethod
    def _matches(subscription: dict, event: dict) -> bool:
        arguments = subscription.get('arguments') or {}
        data = event.get('data') or {}
        if arguments.get('conversation_id') and arguments['conversation_id'] != data.get('conversation_id'):
            return False
        if arguments.get('workflow_id') and arguments['workflow_id'] != data.get('workflow_id'):
            return False
        if arguments.get('project_id') and arguments['project_id'] != data.get('project_id'):
            return False
        return True

    # -- delivery -----------------------------------------------------

    def _delivery_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.deliver_due()
            except Exception as error:
                if not self._failure_logged:
                    sys_stderr(f'event delivery paused: {type(error).__name__}')
                    self._failure_logged = True
            self._wake.wait(2.0)
            self._wake.clear()

    def deliver_due(self, now: float | None = None) -> int:
        now = time.time() if now is None else now
        outbox = self.store.outbox()
        if not outbox:
            return 0
        remaining = []
        delivered = 0
        changed = False
        for entry in outbox:
            if float(entry.get('next_at') or 0) > now:
                remaining.append(entry)
                continue
            subscription = self.store.get(str(entry.get('subscription_id')))
            event = entry.get('event') or {}
            if subscription is None or float(subscription.get('expires_at') or 0) <= now:
                changed = True
                continue
            if not self._delivery_authorized(subscription, event):
                changed = True
                continue
            status = self._deliver(subscription, event)
            if status is None:
                changed = True
                continue
            if 200 <= status < 300:
                changed = True
                delivered += 1
                continue
            if status in {410, 413}:
                changed = True
                continue
            attempts = int(entry.get('attempts') or 0) + 1
            if attempts >= MAX_ATTEMPTS:
                changed = True
                continue
            entry['attempts'] = attempts
            entry['next_at'] = now + min(BACKOFF_CAP, 2 ** attempts)
            remaining.append(entry)
            changed = True
        if changed:
            self.store.set_outbox(remaining)
            self.store.save()
        return delivered

    def _delivery_authorized(self, subscription: dict, event: dict) -> bool:
        email = str(subscription.get('email') or '').lower()
        if self.allowed_emails and email not in self.allowed_emails:
            return False
        project_id = (subscription.get('arguments') or {}).get('project_id') or event.get('project_id')
        if project_id and not self._project_exists(str(project_id)):
            self.store.remove(subscription['id'])
            return False
        return True

    def _deliver(self, subscription: dict, event: dict) -> int | None:
        body_obj = {
            'eventId': event['eventId'],
            'name': event['name'],
            'timestamp': event['timestamp'],
            'data': event['data'],
            'cursor': None,
        }
        body = json.dumps(body_obj, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')
        if len(body) > MAX_PAYLOAD:
            return None
        try:
            secret_key = base64.b64decode(subscription['secret'][len('whsec_'):])
        except (KeyError, ValueError):
            return None
        timestamp = int(time.time())
        headers = {
            'webhook-id': event['eventId'],
            'webhook-timestamp': str(timestamp),
            'webhook-signature': sign_standard_webhooks(secret_key, event['eventId'], timestamp, body),
            'X-MCP-Subscription-Id': subscription['id'],
        }
        try:
            status, _ = post_callback(subscription['url'], headers, body)
        except CallbackError:
            return 0
        return status


def redact_secrets(text: str) -> str:
    """Conservative scrub so delivered summaries never carry obvious secrets."""
    if not text:
        return ''
    text = re.sub(r'whsec_[A-Za-z0-9+/=_-]+', '[redacted]', text)
    text = re.sub(r'(?i)(authorization|api[_-]?key|token|secret|password)\s*[:=]\s*\S+', r'\1=[redacted]', text)
    text = re.sub(r'\bsk-[A-Za-z0-9_-]{16,}', '[redacted]', text)
    return text


def sys_stderr(message: str) -> None:
    try:
        import sys
        sys.stderr.write(f'agent-hub-mcp-events: {message}\n')
        sys.stderr.flush()
    except Exception:
        pass
