"""OAuth 2.1 authorization server and identity verification for the Agent Hub
MCP gateway.

Stdlib only. The gateway is a public-facing process that fronts the private,
unauthenticated Hub API; every decision here is security-relevant.
"""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import os
import re
import secrets
import socket
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

SCOPE_READ = 'hub:read'
SCOPE_WRITE = 'hub:write'
SCOPES = (SCOPE_READ, SCOPE_WRITE)

PENDING_TTL = 10 * 60
CODE_TTL = 2 * 60
ACCESS_TTL = 60 * 60
REFRESH_TTL = 30 * 24 * 60 * 60
CLIENT_RETENTION = 30 * 24 * 60 * 60
MAX_PENDING = 500
MAX_CLIENTS = 1000
BODY_LIMIT = 16 * 1024

CHATGPT_REDIRECT = 'https://chatgpt.com/connector_platform_oauth_redirect'
CLAUDE_REDIRECT = 'https://claude.ai/api/mcp/auth_callback'
GEMINI_REDIRECT_HOSTS = frozenset({
    'oauth-redirect.googleusercontent.com',
    'oauth-redirect-test.googleusercontent.com',
    'oauth-redirect-sandbox.googleusercontent.com',
})
FIREBASE_JWKS = 'https://www.googleapis.com/service_accounts/v1/jwk/securetoken@system.gserviceaccount.com'
GOOGLE_JWKS = 'https://www.googleapis.com/oauth2/v3/certs'
CLIENT_METADATA_UA = 'AgentHub-MCP/1.0 (+https://hub.example.invalid)'
SHA256_DIGEST_INFO = bytes.fromhex('3031300d060960864801650304020105000420')

SECRET_RE = re.compile(r'^[A-Za-z0-9_-]{43}$')
VERIFIER_RE = re.compile(r'^[A-Za-z0-9\-._~]{43,128}$')
STATE_RE = re.compile(r'^[^\r\n]{1,4096}$')  # Gemini sends ~1.4 KB opaque OAuth state.


class AuthError(Exception):
    def __init__(self, code, message='', status=400):
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.status = status


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode('ascii')


def b64url_decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + '=' * (-len(value) % 4))


def random_secret() -> str:
    return b64url(secrets.token_bytes(32))


def token_hash(value: str) -> str:
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def constant_equal(left: str, right: str) -> bool:
    return secrets.compare_digest(left, right)


def is_allowlisted(redirect: str, allowed: list[str], allow_loopback: bool) -> bool:
    if redirect in allowed:
        return True
    if not allow_loopback:
        return False
    try:
        url = urllib.parse.urlsplit(redirect)
    except ValueError:
        return False
    if url.scheme != 'http' or url.hostname not in {'127.0.0.1', 'localhost'}:
        return False
    if not url.port or url.path != '/callback':
        return False
    return url.query == '' and url.fragment == '' and url.username is None and url.password is None


def is_gemini_redirect(redirect: str) -> bool:
    """Validate Google's six DCR callback origins and route shapes.

    Gemini constructs an opaque, app-bound callback path that may not match
    our issuer-derived suffix convention. Trust only Google's three exact
    relay hosts, /r/ or /a/ with one unreserved URL segment, and a bare HTTPS
    authority. Each client stays pinned to the exact URIs in its registration;
    authorization codes remain PKCE-bound and confidential tokens secret-bound.
    """
    if not isinstance(redirect, str):
        return False
    try:
        uri = urllib.parse.urlsplit(redirect)
    except ValueError:
        return False
    return (uri.scheme == 'https' and uri.netloc in GEMINI_REDIRECT_HOSTS
            and not uri.query and not uri.fragment
            and re.fullmatch(r'/(?:r|a)/[A-Za-z0-9._~-]{12,256}', uri.path) is not None)


def load_config(path: str) -> dict:
    with open(path, 'r', encoding='utf-8') as handle:
        raw = json.load(handle)
    if not isinstance(raw, dict):
        raise ValueError('MCP config must be a JSON object')
    issuer = str(raw.get('issuer', '')).rstrip('/')
    if not issuer.startswith('https://') or urllib.parse.urlsplit(issuer).path not in {'', '/'}:
        raise ValueError('issuer must be an https origin')
    resource = str(raw.get('resource') or issuer + '/mcp')
    if resource != issuer + '/mcp':
        raise ValueError('resource must be issuer + /mcp')
    emails = raw.get('allowed_emails')
    if not isinstance(emails, list) or not emails:
        raise ValueError('allowed_emails must be a non-empty list')
    allowed = sorted({str(email).strip().lower() for email in emails if str(email).strip()})
    if not allowed:
        raise ValueError('allowed_emails must be non-empty')
    firebase = raw.get('firebase')
    if not isinstance(firebase, dict) or not firebase.get('projectId') or not firebase.get('apiKey'):
        raise ValueError('firebase.projectId and firebase.apiKey are required')
    config = {
        'issuer': issuer,
        'resource': resource,
        'hub_url': str(raw.get('hub_url') or 'http://127.0.0.1:8787').rstrip('/'),
        'allowed_emails': allowed,
        'firebase': {
            'projectId': str(firebase['projectId']),
            'apiKey': str(firebase['apiKey']),
            'authDomain': str(firebase.get('authDomain') or firebase['projectId'] + '.firebaseapp.com'),
        },
        'allowed_redirects': list(raw.get('allowed_redirects') or [CHATGPT_REDIRECT, CLAUDE_REDIRECT]),
        'allow_loopback_redirects': bool(raw.get('allow_loopback_redirects', True)),
        'cimd_allowed_hosts': [str(host).lower() for host in (raw.get('cimd_allowed_hosts') or [])],
        'db_path': os.path.expanduser(str(raw.get('db_path') or '~/.local/share/agent-hub/mcp.sqlite3')),
        'listen_host': str(raw.get('listen_host') or '127.0.0.1'),
        'listen_port': int(raw.get('listen_port') or 8790),
        'file_access': bool(raw.get('file_access', True)),
        'shell_access': bool(raw.get('shell_access', True)),
        'command_timeout': int(raw.get('command_timeout') or 120),
        'max_command_timeout': int(raw.get('max_command_timeout') or 900),
        'max_read_bytes': int(raw.get('max_read_bytes') or 100_000),
        'max_write_bytes': int(raw.get('max_write_bytes') or 2_000_000),
        'max_output_bytes': int(raw.get('max_output_bytes') or 60_000),
        'max_commands': int(raw.get('max_commands') or 4),
        'events_path': os.path.expanduser(str(raw.get('events_path') or '')) or None,
        'events_enabled': bool(raw.get('events_enabled', True)),
        'code_mode': bool(raw.get('code_mode', True)),
        'code_mode_config': dict(raw.get('code_mode_config') or {}),
        'workflow': dict(raw.get('workflow') or {}),
    }
    for redirect in config['allowed_redirects']:
        if not str(redirect).startswith('https://'):
            raise ValueError('allowed redirects must be https')
    return config


class Database:
    def __init__(self, path: str):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        try:
            os.chmod(os.path.dirname(path), 0o700)
        except OSError:
            pass
        self._local = threading.local()
        self.path = path
        with self.connection() as db:
            db.executescript(
                '''
                CREATE TABLE IF NOT EXISTS oauth_clients (
                    client_id TEXT PRIMARY KEY,
                    client_name TEXT NOT NULL DEFAULT '',
                    redirect_uris TEXT NOT NULL,
                    grant_types TEXT NOT NULL,
                    auth_method TEXT NOT NULL DEFAULT 'none',
                    client_secret_hash TEXT NOT NULL DEFAULT '',
                    created_at INTEGER NOT NULL,
                    used INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS oauth_pending (
                    request_hash TEXT PRIMARY KEY,
                    client_id TEXT NOT NULL,
                    redirect_uri TEXT NOT NULL,
                    resource TEXT NOT NULL,
                    scopes TEXT NOT NULL,
                    state TEXT NOT NULL,
                    code_challenge TEXT NOT NULL,
                    created_at INTEGER NOT NULL,
                    expires_at INTEGER NOT NULL,
                    viewed_uid TEXT NOT NULL DEFAULT '',
                    used INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS oauth_codes (
                    code_hash TEXT PRIMARY KEY,
                    client_id TEXT NOT NULL,
                    uid TEXT NOT NULL,
                    email TEXT NOT NULL,
                    redirect_uri TEXT NOT NULL,
                    resource TEXT NOT NULL,
                    scopes TEXT NOT NULL,
                    code_challenge TEXT NOT NULL,
                    created_at INTEGER NOT NULL,
                    expires_at INTEGER NOT NULL,
                    used INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS oauth_grants (
                    id TEXT PRIMARY KEY,
                    uid TEXT NOT NULL,
                    email TEXT NOT NULL,
                    client_id TEXT NOT NULL,
                    resource TEXT NOT NULL,
                    scopes TEXT NOT NULL,
                    created_at INTEGER NOT NULL,
                    expires_at INTEGER NOT NULL,
                    revoked INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS oauth_access (
                    token_hash TEXT PRIMARY KEY,
                    grant_id TEXT NOT NULL,
                    created_at INTEGER NOT NULL,
                    expires_at INTEGER NOT NULL,
                    revoked INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS oauth_refresh (
                    token_hash TEXT PRIMARY KEY,
                    grant_id TEXT NOT NULL,
                    created_at INTEGER NOT NULL,
                    expires_at INTEGER NOT NULL,
                    used INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS oauth_audit (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    at INTEGER NOT NULL,
                    event TEXT NOT NULL,
                    uid TEXT NOT NULL DEFAULT '',
                    client_id TEXT NOT NULL DEFAULT '',
                    detail TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS oauth_pending_expiry ON oauth_pending(expires_at);
                CREATE INDEX IF NOT EXISTS oauth_access_grant ON oauth_access(grant_id);
                CREATE INDEX IF NOT EXISTS oauth_refresh_grant ON oauth_refresh(grant_id);
                '''
            )
            # Existing deployed databases predate confidential DCR clients.
            columns = {row['name'] for row in db.execute('PRAGMA table_info(oauth_clients)')}
            if 'auth_method' not in columns:
                db.execute("ALTER TABLE oauth_clients ADD COLUMN auth_method TEXT NOT NULL DEFAULT 'none'")
            if 'client_secret_hash' not in columns:
                db.execute("ALTER TABLE oauth_clients ADD COLUMN client_secret_hash TEXT NOT NULL DEFAULT ''")
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass

    def connection(self) -> sqlite3.Connection:
        db = getattr(self._local, 'db', None)
        if db is None:
            db = sqlite3.connect(self.path, timeout=10)
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('PRAGMA foreign_keys=ON')
            self._local.db = db
        return db

    def close(self) -> None:
        db = getattr(self._local, 'db', None)
        if db is not None:
            db.close()
            self._local.db = None


class RateLimiter:
    def __init__(self, limit: int = 60, window: int = 60, max_keys: int = 4096):
        self.limit = limit
        self.window = window
        self.max_keys = max_keys
        self._lock = threading.Lock()
        self._hits: dict[str, list[float]] = {}

    def allow(self, key: str, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        with self._lock:
            hits = [stamp for stamp in self._hits.get(key, []) if now - stamp < self.window]
            if len(hits) >= self.limit:
                self._hits[key] = hits
                return False
            hits.append(now)
            self._hits[key] = hits
            if len(self._hits) > self.max_keys:
                for stale in [k for k, v in self._hits.items() if not v or now - v[-1] > self.window][: self.max_keys // 4]:
                    self._hits.pop(stale, None)
            return True


class JWKCache:
    """Caches Google JWK sets and verifies RS256 signatures with stdlib only."""

    def __init__(self, url: str, ttl: int = 3600):
        self.url = url
        self.ttl = ttl
        self._lock = threading.Lock()
        self._keys: dict[str, tuple[int, int]] = {}
        self._fetched_at = 0.0

    def _refresh(self) -> None:
        request = urllib.request.Request(self.url, headers={'Accept': 'application/json'})
        with urllib.request.urlopen(request, timeout=10) as response:
            payload = json.loads(response.read(512 * 1024).decode('utf-8'))
        keys = parse_jwks(payload)
        if not keys:
            raise ValueError('JWK set contained no usable RSA keys')
        self._keys = keys
        self._fetched_at = time.time()

    def key(self, kid: str, force: bool = False) -> tuple[int, int] | None:
        with self._lock:
            if force or not self._keys or time.time() - self._fetched_at > self.ttl:
                try:
                    self._refresh()
                except (urllib.error.URLError, OSError, ValueError):
                    if force:
                        raise
            return self._keys.get(kid)

    def verify(self, message: bytes, signature: bytes, kid: str) -> bool:
        for force in (False, True):
            try:
                entry = self.key(kid, force=force)
            except (urllib.error.URLError, OSError, ValueError):
                continue
            if entry is None:
                continue
            modulus, exponent = entry
            size = (modulus.bit_length() + 7) // 8
            if len(signature) != size:
                continue
            if rsa_pkcs1_sha256_verify(message, signature, modulus, exponent):
                return True
        return False


def parse_jwks(payload: dict) -> dict[str, tuple[int, int]]:
    """Parse an RSA JWK set into (modulus:int, exponent:int) pairs.

    The modulus must stay an integer: the verification path does modular
    arithmetic on it. Storing decoded bytes silently breaks every token.
    """
    keys: dict[str, tuple[int, int]] = {}
    for key in payload.get('keys', []) if isinstance(payload, dict) else []:
        if not isinstance(key, dict):
            continue
        if key.get('kty') == 'RSA' and key.get('kid') and key.get('n') and key.get('e'):
            try:
                modulus = int.from_bytes(b64url_decode(key['n']), 'big')
                exponent = int.from_bytes(b64url_decode(key['e']), 'big')
            except (ValueError, TypeError):
                continue
            if modulus > 0 and exponent > 0:
                keys[str(key['kid'])] = (modulus, exponent)
    return keys


def rsa_pkcs1_sha256_verify(message: bytes, signature: bytes, modulus: int, exponent: int) -> bool:
    size = (modulus.bit_length() + 7) // 8
    if len(signature) != size:
        return False
    value = int.from_bytes(signature, 'big')
    if value >= modulus:
        return False
    decoded = pow(value, exponent, modulus).to_bytes(size, 'big')
    digest = hashlib.sha256(message).digest()
    expected = b'\x00\x01' + b'\xff' * (size - 3 - len(SHA256_DIGEST_INFO) - len(digest)) + b'\x00' + SHA256_DIGEST_INFO + digest
    return constant_equal(decoded, expected)


class Identity:
    """Verifies Firebase ID tokens (Google sign-in) and enforces the allowlist."""

    def __init__(self, firebase: dict, allowed_emails: list[str], jwks=None):
        self.project = firebase['projectId']
        self.allowed = set(allowed_emails)
        self.jwks = jwks or JWKCache(FIREBASE_JWKS)

    def verify(self, id_token: str, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        try:
            header_b64, payload_b64, signature_b64 = id_token.split('.')
            header = json.loads(b64url_decode(header_b64))
            payload = json.loads(b64url_decode(payload_b64))
            signature = b64url_decode(signature_b64)
        except (ValueError, json.JSONDecodeError, UnicodeDecodeError):
            raise AuthError('invalid_token', 'Malformed identity token', 401)
        if header.get('alg') != 'RS256' or not header.get('kid'):
            raise AuthError('invalid_token', 'Unsupported token algorithm', 401)
        if not self.jwks.verify(f'{header_b64}.{payload_b64}'.encode('ascii'), signature, str(header['kid'])):
            raise AuthError('invalid_token', 'Token signature is invalid', 401)
        issuer = f'https://securetoken.google.com/{self.project}'
        if payload.get('iss') != issuer or payload.get('aud') != self.project:
            raise AuthError('invalid_token', 'Token audience or issuer is wrong', 401)
        for claim in ('exp', 'iat', 'auth_time'):
            if not isinstance(payload.get(claim), (int, float)):
                raise AuthError('invalid_token', f'Token is missing {claim}', 401)
        if payload['exp'] <= now or payload['iat'] > now + 300 or payload['auth_time'] > now + 300:
            raise AuthError('invalid_token', 'Token is expired or not yet valid', 401)
        uid = payload.get('sub') or payload.get('user_id')
        email = str(payload.get('email') or '').strip().lower()
        provider = (payload.get('firebase') or {}).get('sign_in_provider')
        if not uid or payload.get('user_id') not in {None, uid}:
            raise AuthError('invalid_token', 'Token subject is invalid', 401)
        if provider != 'google.com' or payload.get('email_verified') is not True:
            raise AuthError('invalid_token', 'A verified Google account is required', 401)
        if email not in self.allowed:
            raise AuthError('access_denied', 'This account is not allowed to use Agent Hub', 403)
        return {'uid': uid, 'email': email, 'auth_time': int(payload['auth_time'])}


class AuthStore:
    def __init__(self, config: dict, identity: Identity | None = None):
        self.config = config
        self.db = Database(config['db_path'])
        self.identity = identity or Identity(config['firebase'], config['allowed_emails'])
        self.issuer = config['issuer']
        self.resource = config['resource']
        self.allowed_redirects = config['allowed_redirects']
        self.allow_loopback = config['allow_loopback_redirects']
        self.cimd_hosts = set(config['cimd_allowed_hosts'])
        self._cimd_cache: dict[str, tuple[dict, float]] = {}
        self._lock = threading.Lock()

    # -- clients -------------------------------------------------------

    def _validate_redirect(self, redirect: str) -> None:
        if not isinstance(redirect, str) or not (
            is_allowlisted(redirect, self.allowed_redirects, self.allow_loopback)
            or is_gemini_redirect(redirect)
        ):
            raise AuthError('invalid_client_metadata', 'Redirect URI is not allowed', 400)

    def register_client(self, payload: dict) -> dict:
        redirects = payload.get('redirect_uris')
        if not isinstance(redirects, list) or not redirects or len(redirects) > 6:
            raise AuthError('invalid_client_metadata', 'redirect_uris must contain 1 to 6 URLs', 400)
        for redirect in redirects:
            self._validate_redirect(redirect)
        grant_types = payload.get('grant_types') or ['authorization_code']
        if not isinstance(grant_types, list) or any(g not in {'authorization_code', 'refresh_token'} for g in grant_types):
            raise AuthError('invalid_client_metadata', 'Unsupported grant types', 400)
        response_types = payload.get('response_types') or ['code']
        if response_types != ['code']:
            raise AuthError('invalid_client_metadata', 'Only code responses are supported', 400)
        method = payload.get('token_endpoint_auth_method') or 'none'
        if method not in {'none', 'client_secret_post'}:
            raise AuthError('invalid_client_metadata', 'Unsupported client authentication method', 400)
        # Google's DCR client requests client_secret_post and six callback URLs.
        # Return its secret once; only its hash is persisted on the gateway.
        client_secret = random_secret() if method == 'client_secret_post' else None
        client_id = random_secret()
        now = int(time.time())
        with self.db.connection() as db:
            db.execute('DELETE FROM oauth_pending WHERE expires_at <= ?', (now,))
            db.execute('DELETE FROM oauth_clients WHERE used=0 AND created_at <= ?', (now - CLIENT_RETENTION,))
            count = db.execute('SELECT COUNT(*) FROM oauth_clients').fetchone()[0]
            if count >= MAX_CLIENTS:
                raise AuthError('temporarily_unavailable', 'Too many registered clients', 429)
            db.execute(
                'INSERT INTO oauth_clients(client_id,client_name,redirect_uris,grant_types,auth_method,client_secret_hash,created_at) VALUES(?,?,?,?,?,?,?)',
                (client_id, str(payload.get('client_name') or '')[:255], json.dumps(redirects),
                 ' '.join(dict.fromkeys(grant_types)), method, token_hash(client_secret) if client_secret else '', now),
            )
        result = {
            'client_id': client_id,
            'client_id_issued_at': now,
            'redirect_uris': redirects,
            'grant_types': list(dict.fromkeys(grant_types)),
            'response_types': ['code'],
            'token_endpoint_auth_method': method,
        }
        if client_secret:
            result.update({'client_secret': client_secret, 'client_secret_expires_at': 0})
        return result

    def authenticate_client(self, client_id: str, client_secret: str = '') -> None:
        """Require the generated DCR secret on every confidential token request."""
        with self.db.connection() as db:
            row = db.execute('SELECT auth_method,client_secret_hash FROM oauth_clients WHERE client_id=?',
                             (client_id,)).fetchone()
        if row is None:
            # Published client metadata (ChatGPT/Claude) remains public only.
            if client_secret:
                raise AuthError('invalid_client', 'Client authentication failed', 401)
            self.resolve_client(client_id)
            return
        method = row['auth_method']
        if method == 'none' and not client_secret:
            return
        if (method == 'client_secret_post' and client_secret
                and constant_equal(row['client_secret_hash'], token_hash(client_secret))):
            return
        raise AuthError('invalid_client', 'Client authentication failed', 401)

    def resolve_client(self, client_id: str) -> dict:
        with self.db.connection() as db:
            row = db.execute('SELECT * FROM oauth_clients WHERE client_id=?', (client_id,)).fetchone()
        if row:
            return {'client_id': client_id, 'redirect_uris': json.loads(row['redirect_uris']), 'grant_types': row['grant_types']}
        if client_id.startswith('https://'):
            return self._resolve_cimd(client_id)
        raise AuthError('invalid_client', 'Unknown client', 400)

    def _resolve_cimd(self, url: str) -> dict:
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme != 'https' or not parsed.hostname or parsed.hostname.lower() not in self.cimd_hosts:
            raise AuthError('invalid_client', 'Client metadata host is not allowed', 400)
        now = time.time()
        with self._lock:
            cached = self._cimd_cache.get(url)
        if cached and now - cached[1] < 300:
            return cached[0]
        document = fetch_json_no_redirect(url, limit=4096, allowed_hosts=self.cimd_hosts)
        if document.get('client_id') != url:
            raise AuthError('invalid_client', 'Client metadata does not identify itself', 400)
        redirects = document.get('redirect_uris')
        if not isinstance(redirects, list) or not redirects:
            raise AuthError('invalid_client', 'Client metadata has no redirect URIs', 400)
        method = document.get('token_endpoint_auth_method')
        supported = document.get('token_endpoint_auth_methods_supported')
        methods = supported if isinstance(supported, list) else ([method] if method else [])
        if 'none' not in methods and method not in (None, '', 'none'):
            raise AuthError('invalid_client', 'This client does not support public token exchange', 400)
        client = {'client_id': url, 'redirect_uris': [str(item) for item in redirects], 'grant_types': 'authorization_code'}
        with self._lock:
            self._cimd_cache[url] = (client, now)
        return client

    # -- authorization -------------------------------------------------

    def create_pending(self, params: dict) -> str:
        client_id = str(params.get('client_id') or '')
        redirect = str(params.get('redirect_uri') or '')
        challenge = str(params.get('code_challenge') or '')
        method = params.get('code_challenge_method')
        state = params.get('state')
        resource = params.get('resource') or self.resource
        scopes = params.get('scope') or f'{SCOPE_READ} {SCOPE_WRITE}'
        if params.get('response_type') != 'code':
            raise AuthError('invalid_request', 'response_type must be code', 400)
        if method != 'S256' or not SECRET_RE.match(challenge):
            raise AuthError('invalid_request', 'PKCE S256 is required', 400)
        if not isinstance(state, str) or not STATE_RE.match(state):
            raise AuthError('invalid_request', 'state is required', 400)
        if resource != self.resource:
            raise AuthError('invalid_target', 'Unknown resource', 400)
        normalized = normalize_scopes(scopes)
        client = self.resolve_client(client_id)
        if redirect not in client['redirect_uris']:
            raise AuthError('invalid_request', 'Redirect URI is not registered for this client', 400)
        request_id = random_secret()
        now = int(time.time())
        with self.db.connection() as db:
            db.execute('DELETE FROM oauth_pending WHERE expires_at <= ?', (now,))
            pending = db.execute('SELECT COUNT(*) FROM oauth_pending WHERE expires_at > ? AND used=0', (now,)).fetchone()[0]
            if pending >= MAX_PENDING:
                raise AuthError('slow_down', 'Too many pending authorization requests', 429)
            db.execute(
                'INSERT INTO oauth_pending(request_hash,client_id,redirect_uri,resource,scopes,state,code_challenge,created_at,expires_at) VALUES(?,?,?,?,?,?,?,?,?)',
                (token_hash(request_id), client_id, redirect, resource, ' '.join(normalized), state, challenge, now, now + PENDING_TTL),
            )
        return request_id

    def describe_pending(self, request_id: str, uid: str | None = None) -> dict:
        with self.db.connection() as db:
            row = self._pending_row(db, request_id)
            if row['expires_at'] <= int(time.time()):
                raise AuthError('not_found', 'Authorization request expired', 404)
            if uid:
                db.execute('UPDATE oauth_pending SET viewed_uid=? WHERE request_hash=? AND viewed_uid=""', (uid, token_hash(request_id)))
                row = self._pending_row(db, request_id)
        return {
            'request_id': request_id,
            'client_name': self._client_label(row['client_id']),
            'redirect_host': urllib.parse.urlsplit(row['redirect_uri']).hostname or '',
            'scopes': row['scopes'].split(),
            'expires_at': row['expires_at'],
        }

    def _pending_row(self, db, request_id: str):
        row = db.execute('SELECT * FROM oauth_pending WHERE request_hash=? AND used=0', (token_hash(request_id),)).fetchone()
        if not row:
            raise AuthError('not_found', 'Authorization request is unavailable', 404)
        return row

    def _client_label(self, client_id: str) -> str:
        if not client_id.startswith('https://'):
            with self.db.connection() as db:
                row = db.execute('SELECT client_name FROM oauth_clients WHERE client_id=?', (client_id,)).fetchone()
            if row and row['client_name']:
                return row['client_name'][:80]
            return 'MCP client'
        host = (urllib.parse.urlsplit(client_id).hostname or '').lower()
        if host.endswith('claude.ai') or host.endswith('claude.com'):
            return 'Claude'
        if host.endswith('chatgpt.com') or host.endswith('openai.com'):
            return 'ChatGPT'
        return 'MCP client'

    def approve(self, request_id: str, id_token: str, approved: bool) -> str:
        identity = self.identity.verify(id_token)
        uid = identity['uid']
        now = int(time.time())
        db = self.db.connection()
        try:
            db.execute('BEGIN IMMEDIATE')
            row = self._pending_row(db, request_id)
            if row['expires_at'] <= now:
                raise AuthError('not_found', 'Authorization request expired', 404)
            if row['viewed_uid'] and row['viewed_uid'] != uid:
                raise AuthError('access_denied', 'Approve from the account that opened the page', 403)
            redirect = urllib.parse.urlsplit(row['redirect_uri'])
            params = urllib.parse.parse_qsl(redirect.query, keep_blank_values=True)
            db.execute('UPDATE oauth_pending SET used=1 WHERE request_hash=? AND used=0', (token_hash(request_id),))
            if not approved:
                params += [('error', 'access_denied'), ('state', row['state']), ('iss', self.issuer)]
            else:
                code = random_secret()
                db.execute(
                    'INSERT INTO oauth_codes(code_hash,client_id,uid,email,redirect_uri,resource,scopes,code_challenge,created_at,expires_at) VALUES(?,?,?,?,?,?,?,?,?,?)',
                    (token_hash(code), row['client_id'], uid, identity['email'], row['redirect_uri'], row['resource'], row['scopes'], row['code_challenge'], now, now + CODE_TTL),
                )
                db.execute('UPDATE oauth_clients SET used=1 WHERE client_id=?', (row['client_id'],))
                params += [('code', code), ('state', row['state']), ('iss', self.issuer)]
            db.commit()
        except Exception:
            db.rollback()
            raise
        return urllib.parse.urlunsplit((redirect.scheme, redirect.netloc, redirect.path, urllib.parse.urlencode(params), ''))

    # -- tokens --------------------------------------------------------

    def exchange_code(self, code: str, client_id: str, redirect_uri: str, verifier: str, resource: str) -> dict:
        now = int(time.time())
        if not SECRET_RE.match(code) or not VERIFIER_RE.match(verifier or ''):
            raise AuthError('invalid_grant', 'Invalid code or verifier')
        if resource and resource != self.resource:
            raise AuthError('invalid_target', 'Unknown resource')
        db = self.db.connection()
        try:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM oauth_codes WHERE code_hash=?', (token_hash(code),)).fetchone()
            expected = b64url(hashlib.sha256(verifier.encode('ascii')).digest())
            if (not row or row['used'] or row['expires_at'] <= now or row['client_id'] != client_id
                    or row['redirect_uri'] != redirect_uri or row['resource'] != self.resource
                    or not constant_equal(row['code_challenge'], expected)):
                raise AuthError('invalid_grant', 'Invalid or expired code')
            db.execute('UPDATE oauth_codes SET used=1 WHERE code_hash=? AND used=0', (token_hash(code),))
            grant_id = random_secret()
            expires = now + REFRESH_TTL
            db.execute(
                'INSERT INTO oauth_grants(id,uid,email,client_id,resource,scopes,created_at,expires_at) VALUES(?,?,?,?,?,?,?,?)',
                (grant_id, row['uid'], row['email'], client_id, self.resource, row['scopes'], now, expires),
            )
            access, refresh = self._issue(db, grant_id, row['scopes'], now)
            db.execute('INSERT INTO oauth_audit(at,event,uid,client_id,detail) VALUES(?,?,?,?,?)',
                       (now, 'token.issue', row['uid'], client_id, 'authorization_code'))
            db.commit()
        except Exception:
            db.rollback()
            raise
        return self._token_response(access, refresh, row['scopes'], now, expires)

    def _issue(self, db, grant_id: str, scopes: str, now: int) -> tuple[str, str]:
        access = random_secret()
        refresh = random_secret()
        db.execute('INSERT INTO oauth_access(token_hash,grant_id,created_at,expires_at) VALUES(?,?,?,?)',
                   (token_hash(access), grant_id, now, now + ACCESS_TTL))
        db.execute('INSERT INTO oauth_refresh(token_hash,grant_id,created_at,expires_at) VALUES(?,?,?,?)',
                   (token_hash(refresh), grant_id, now, now + REFRESH_TTL))
        return access, refresh

    @staticmethod
    def _token_response(access: str, refresh: str, scopes: str, now: int, grant_expires: int) -> dict:
        return {
            'access_token': access,
            'refresh_token': refresh,
            'token_type': 'Bearer',
            'expires_in': min(ACCESS_TTL, max(0, grant_expires - now)),
            'scope': scopes,
        }

    def refresh(self, refresh_token: str, client_id: str, resource: str, scope: str | None = None) -> dict:
        now = int(time.time())
        if not SECRET_RE.match(refresh_token or ''):
            raise AuthError('invalid_grant', 'Invalid refresh token')
        if resource and resource != self.resource:
            raise AuthError('invalid_target', 'Unknown resource')
        db = self.db.connection()
        try:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute(
                'SELECT r.*, g.uid, g.email, g.client_id AS grant_client, g.resource AS grant_resource, g.scopes AS grant_scopes, g.expires_at AS grant_expires, g.revoked '
                'FROM oauth_refresh r JOIN oauth_grants g ON g.id=r.grant_id WHERE r.token_hash=?',
                (token_hash(refresh_token),),
            ).fetchone()
            if not row or row['grant_client'] != client_id or row['grant_resource'] != self.resource:
                raise AuthError('invalid_grant', 'Invalid refresh token')
            if row['used']:
                db.execute('UPDATE oauth_grants SET revoked=1 WHERE id=?', (row['grant_id'],))
                db.execute('UPDATE oauth_access SET revoked=1 WHERE grant_id=?', (row['grant_id'],))
                db.execute('INSERT INTO oauth_audit(at,event,uid,client_id,detail) VALUES(?,?,?,?,?)',
                           (now, 'token.replay', row['uid'], client_id, row['grant_id']))
                db.commit()
                raise AuthError('invalid_grant', 'Refresh token reuse detected')
            if row['revoked'] or row['expires_at'] <= now or row['grant_expires'] <= now:
                raise AuthError('invalid_grant', 'Grant expired or revoked')
            requested = normalize_scopes(scope) if scope else row['grant_scopes'].split()
            if any(item not in row['grant_scopes'].split() for item in requested):
                raise AuthError('invalid_scope', 'Refresh cannot expand scopes')
            db.execute('UPDATE oauth_refresh SET used=1 WHERE token_hash=? AND used=0', (token_hash(refresh_token),))
            access, next_refresh = self._issue(db, row['grant_id'], ' '.join(requested), now)
            db.execute('INSERT INTO oauth_audit(at,event,uid,client_id,detail) VALUES(?,?,?,?,?)',
                       (now, 'token.refresh', row['uid'], client_id, row['grant_id']))
            db.commit()
        except Exception:
            db.rollback()
            raise
        return self._token_response(access, next_refresh, ' '.join(requested), now, row['grant_expires'])

    def verify_access(self, token: str, required_scope: str | None = None) -> dict:
        now = int(time.time())
        if not SECRET_RE.match(token or ''):
            raise AuthError('invalid_token', 'Invalid access token', 401)
        db = self.db.connection()
        row = db.execute(
            'SELECT a.*, g.uid, g.email, g.client_id, g.resource, g.scopes, g.expires_at AS grant_expires, g.revoked '
            'FROM oauth_access a JOIN oauth_grants g ON g.id=a.grant_id WHERE a.token_hash=?',
            (token_hash(token),),
        ).fetchone()
        if not row or row['revoked'] or row['grant_expires'] <= now or row['expires_at'] <= now:
            raise AuthError('invalid_token', 'Access token expired or revoked', 401)
        scopes = row['scopes'].split()
        if required_scope and required_scope not in scopes:
            error = AuthError('insufficient_scope', 'The token lacks the required scope', 403)
            error.scopes = scopes
            raise error
        return {'uid': row['uid'], 'email': row['email'], 'client_id': row['client_id'], 'scopes': scopes, 'grant_id': row['grant_id']}

    def revoke(self, token: str, client_id: str) -> None:
        now = int(time.time())
        db = self.db.connection()
        for table in ('oauth_access', 'oauth_refresh'):
            row = db.execute(f'SELECT grant_id FROM {table} WHERE token_hash=?', (token_hash(token),)).fetchone()
            if not row:
                continue
            grant = db.execute('SELECT client_id FROM oauth_grants WHERE id=?', (row['grant_id'],)).fetchone()
            if grant and grant['client_id'] == client_id:
                db.execute('UPDATE oauth_grants SET revoked=1 WHERE id=?', (row['grant_id'],))
                db.execute('UPDATE oauth_access SET revoked=1 WHERE grant_id=?', (row['grant_id'],))
                db.execute('INSERT INTO oauth_audit(at,event,client_id,detail) VALUES(?,?,?,?)',
                           (now, 'token.revoke', client_id, row['grant_id']))
        db.commit()


def normalize_scopes(value) -> list[str]:
    items = value.split() if isinstance(value, str) else list(value or [])
    if not items:
        return [SCOPE_READ]
    seen = []
    for item in items:
        if item not in SCOPES:
            raise AuthError('invalid_scope', 'Unknown scope')
        if item not in seen:
            seen.append(item)
    if SCOPE_READ not in seen and SCOPE_WRITE not in seen:
        raise AuthError('invalid_scope', 'hub:read is required')
    return [SCOPE_READ, SCOPE_WRITE] if SCOPE_WRITE in seen else [SCOPE_READ]


def _public_address(value: str) -> bool:
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False
    return not (address.is_private or address.is_loopback or address.is_link_local
                or address.is_multicast or address.is_reserved or address.is_unspecified)


def fetch_json_no_redirect(url: str, limit: int, allowed_hosts: set[str]) -> dict:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != 'https' or not parsed.hostname or parsed.hostname.lower() not in allowed_hosts:
        raise AuthError('invalid_client', 'Client metadata URL is not allowed', 400)
    try:
        addresses = {item[4][0] for item in socket.getaddrinfo(parsed.hostname, 443, type=socket.SOCK_STREAM)}
    except OSError:
        raise AuthError('invalid_client', 'Client metadata host could not be resolved', 400)
    if not addresses or any(not _public_address(address) for address in addresses):
        raise AuthError('invalid_client', 'Client metadata host is not public', 400)

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            raise urllib.error.HTTPError(req.full_url, code, 'redirect refused', headers, fp)

    opener = urllib.request.build_opener(NoRedirect, urllib.request.ProxyHandler({}))
    try:
        request = urllib.request.Request(url, headers={'Accept': 'application/json', 'User-Agent': CLIENT_METADATA_UA})
        with opener.open(request, timeout=5) as response:
            body = response.read(limit + 1)
    except (urllib.error.URLError, OSError) as error:
        raise AuthError('invalid_client', f'Client metadata fetch failed: {error}', 400)
    if len(body) > limit:
        raise AuthError('invalid_client', 'Client metadata document is too large', 400)
    try:
        document = json.loads(body.decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise AuthError('invalid_client', 'Client metadata is not JSON', 400)
    if not isinstance(document, dict):
        raise AuthError('invalid_client', 'Client metadata is not an object', 400)
    return document
