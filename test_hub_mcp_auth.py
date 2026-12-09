import base64
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
import urllib.parse
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import hub_mcp_auth as auth


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode()


def pkce(verifier: str) -> str:
    return b64(hashlib.sha256(verifier.encode()).digest())


class FakeIdentity:
    def __init__(self, uid='uid-one', email='fixture-1d11d3d8f5@example.test'):
        self.uid = uid
        self.email = email
        self.calls = []

    def verify(self, token, now=None):
        self.calls.append(token)
        if token == 'bad':
            raise auth.AuthError('invalid_token', 'bad token', 401)
        return {'uid': self.uid, 'email': self.email, 'auth_time': int(time.time())}


class FakeJWKS:
    def verify(self, message, signature, kid):
        return True


def make_config(directory):
    return {
        'issuer': 'https://hub.example',
        'resource': 'https://hub.example/mcp',
        'hub_url': 'http://127.0.0.1:8787',
        'allowed_emails': ['fixture-1d11d3d8f5@example.test', 'fixture-2edb15130b@example.test'],
        'firebase': {'projectId': 'proj', 'apiKey': 'key', 'authDomain': 'proj.firebaseapp.com'},
        'allowed_redirects': [auth.CHATGPT_REDIRECT, auth.CLAUDE_REDIRECT],
        'allow_loopback_redirects': True,
        'cimd_allowed_hosts': [],
        'db_path': os.path.join(directory, 'mcp.sqlite3'),
        'listen_host': '127.0.0.1',
        'listen_port': 0,
    }


def make_store(directory, identity=None):
    return auth.AuthStore(make_config(directory), identity=identity or FakeIdentity())


class LoadConfigTests(unittest.TestCase):
    def test_rejects_bad_issuer_and_empty_allowlist(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, 'mcp.json')
            base = {
                'issuer': 'http://hub.example', 'allowed_emails': ['a@b.c'],
                'firebase': {'projectId': 'p', 'apiKey': 'k'},
            }
            with open(path, 'w') as handle:
                json.dump(base, handle)
            with self.assertRaises(ValueError):
                auth.load_config(path)
            base['issuer'] = 'https://hub.example'
            base['allowed_emails'] = []
            with open(path, 'w') as handle:
                json.dump(base, handle)
            with self.assertRaises(ValueError):
                auth.load_config(path)


class LegacyDatabaseMigrationTests(unittest.TestCase):
    def test_existing_public_clients_still_work_after_confidential_dcr_migration(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, 'mcp.sqlite3')
            with sqlite3.connect(path) as db:
                db.execute('CREATE TABLE oauth_clients ('
                           'client_id TEXT PRIMARY KEY, client_name TEXT NOT NULL DEFAULT \'\', '
                           'redirect_uris TEXT NOT NULL, grant_types TEXT NOT NULL, '
                           'created_at INTEGER NOT NULL, used INTEGER NOT NULL DEFAULT 0)')
                db.execute('INSERT INTO oauth_clients(client_id,client_name,redirect_uris,grant_types,created_at) '
                           'VALUES(?,?,?,?,?)', ('legacy-client', 'Existing client',
                           json.dumps([auth.CHATGPT_REDIRECT]), 'authorization_code refresh_token', int(time.time())))
            store = make_store(directory)
            try:
                store.authenticate_client('legacy-client')
                self.assertEqual(store.resolve_client('legacy-client')['redirect_uris'], [auth.CHATGPT_REDIRECT])
                with store.db.connection() as db:
                    row = db.execute('SELECT auth_method,client_secret_hash FROM oauth_clients WHERE client_id=?',
                                     ('legacy-client',)).fetchone()
                self.assertEqual((row['auth_method'], row['client_secret_hash']), ('none', ''))
            finally:
                store.db.close()


class RegistrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = make_store(self.tmp.name)

    def tearDown(self):
        self.store.db.close()
        self.tmp.cleanup()

    def test_allows_official_redirects_and_loopback(self):
        for redirect in (auth.CHATGPT_REDIRECT, auth.CLAUDE_REDIRECT, 'http://127.0.0.1:33418/callback'):
            client = self.store.register_client({
                'redirect_uris': [redirect], 'grant_types': ['authorization_code'],
                'response_types': ['code'], 'token_endpoint_auth_method': 'none',
            })
            self.assertEqual(client['redirect_uris'], [redirect])
            self.assertEqual(client['token_endpoint_auth_method'], 'none')

    def test_gemini_dcr_callback_is_bound_to_issuer_host(self):
        redirect = ('https://oauth-redirect.googleusercontent.com/r/'
                    'user_bound_custom-mcp-118244053983896679832-hub_example')
        client = self.store.register_client({
            'client_name': 'Gemini', 'redirect_uris': [redirect],
            'grant_types': ['authorization_code', 'refresh_token'],
            'response_types': ['code'], 'token_endpoint_auth_method': 'none',
        })
        self.assertEqual(client['redirect_uris'], [redirect])
        self.assertEqual(client['token_endpoint_auth_method'], 'none')
        self.assertNotIn('client_secret', client)
        self.assertEqual(self.store.resolve_client(client['client_id'])['redirect_uris'], [redirect])

    def test_gemini_confidential_dcr_six_redirects_and_secret_validation(self):
        suffix = '/user_bound_custom-mcp-118244053983896679832-hub_example'
        hosts = ('oauth-redirect-sandbox.googleusercontent.com',
                 'oauth-redirect-test.googleusercontent.com',
                 'oauth-redirect.googleusercontent.com')
        redirects = ['https://' + host + '/' + path + suffix
                     for host in hosts for path in ('r', 'a')]
        client = self.store.register_client({
            'client_name': 'Gemini', 'redirect_uris': redirects,
            'grant_types': ['authorization_code', 'refresh_token'],
            'response_types': ['code'], 'token_endpoint_auth_method': 'client_secret_post',
        })
        self.assertEqual(client['redirect_uris'], redirects)
        self.assertEqual(client['token_endpoint_auth_method'], 'client_secret_post')
        self.assertEqual(client['client_secret_expires_at'], 0)
        secret = client['client_secret']
        with self.store.db.connection() as db:
            stored = db.execute('SELECT auth_method,client_secret_hash FROM oauth_clients WHERE client_id=?',
                                (client['client_id'],)).fetchone()
        self.assertEqual(stored['auth_method'], 'client_secret_post')
        self.assertEqual(stored['client_secret_hash'], auth.token_hash(secret))
        self.assertNotEqual(stored['client_secret_hash'], secret)
        self.store.authenticate_client(client['client_id'], secret)
        for invalid in ('', 'wrong-secret', secret[:-1] + ('x' if secret[-1] != 'x' else 'y')):
            with self.subTest(invalid=invalid[:8]), self.assertRaises(auth.AuthError):
                self.store.authenticate_client(client['client_id'], invalid)
        with self.assertRaises(auth.AuthError):
            self.store.register_client({'redirect_uris': redirects + redirects[:1]})

    def test_gemini_callback_google_relay_only_and_opaque_path(self):
        valid = ('https://oauth-redirect.googleusercontent.com/r/'
                 'user_bound_custom-mcp-118244053983896679832-hub_example')
        # Google's opaque app ids and sanitized domains may change; only its
        # exact callback origins, /r/ and /a/ and a single unreserved segment
        # are trusted. Registered clients are pinned to the exact URI.
        for redirect in (
            valid,
            valid.replace('hub_example', 'kr_kyleuy_com'),
            valid.replace('hub_example', 'hub-kyleuy-com'),
            valid.replace('118244053983896679832', 'non_numeric.id'),
            valid.replace('/r/', '/a/'),
        ):
            with self.subTest(redirect=redirect):
                client = self.store.register_client({'redirect_uris': [redirect]})
                self.assertEqual(client['redirect_uris'], [redirect])
                self.assertEqual(self.store.resolve_client(client['client_id'])['redirect_uris'], [redirect])
        invalid = [
            valid.replace('oauth-redirect.googleusercontent.com', 'evil.example'),
            valid.replace('oauth-redirect.googleusercontent.com', 'oauth-redirect.googleusercontent.com.evil.example'),
            valid.replace('https://', 'http://'),
            valid.replace('googleusercontent.com/', 'googleusercontent.com:443/'),
            valid.replace('/r/', '/another/'),
            valid.replace('/r/', '/r//'),
            valid.replace('hub_example', 'bad%2Fpath'),
            valid + '?redirect=https://evil.example',
            valid + '#fragment',
            valid + '/steal',
            'https://oauth-redirect.googleusercontent.com/r/short',
        ]
        for redirect in invalid:
            with self.subTest(redirect=redirect), self.assertRaises(auth.AuthError):
                self.store.register_client({'redirect_uris': [redirect]})

    def test_rejects_foreign_redirect(self):
        with self.assertRaises(auth.AuthError):
            self.store.register_client({'redirect_uris': ['https://evil.example/cb']})

    def test_rejects_wrong_loopback_path(self):
        with self.assertRaises(auth.AuthError):
            self.store.register_client({'redirect_uris': ['http://127.0.0.1:33418/steal']})

    def test_rejects_unsupported_client_auth_methods(self):
        for method in ('client_secret_basic', 'private_key_jwt'):
            with self.subTest(method=method), self.assertRaises(auth.AuthError):
                self.store.register_client({
                    'redirect_uris': [auth.CHATGPT_REDIRECT], 'token_endpoint_auth_method': method,
                })

    def test_public_client_rejects_secret(self):
        client = self.store.register_client({'redirect_uris': [auth.CHATGPT_REDIRECT]})
        self.store.authenticate_client(client['client_id'])
        with self.assertRaises(auth.AuthError):
            self.store.authenticate_client(client['client_id'], 'not-a-public-secret')

    def test_rejects_unregistered_client_metadata_host(self):
        with self.assertRaises(auth.AuthError):
            self.store.resolve_client('https://evil.example/client.json')

    def test_cimd_accepts_private_key_jwt_when_none_is_supported(self):
        self.store.cimd_hosts = {'chatgpt.com'}
        document = {
            'client_id': 'https://chatgpt.com/oauth/client.json',
            'redirect_uris': [auth.CHATGPT_REDIRECT],
            'token_endpoint_auth_method': 'private_key_jwt',
            'token_endpoint_auth_methods_supported': ['none', 'private_key_jwt'],
        }
        with patch.object(auth, 'fetch_json_no_redirect', return_value=document):
            client = self.store.resolve_client('https://chatgpt.com/oauth/client.json')
        self.assertEqual(client['redirect_uris'], [auth.CHATGPT_REDIRECT])

    def test_cimd_rejects_client_without_public_exchange(self):
        self.store.cimd_hosts = {'chatgpt.com'}
        document = {
            'client_id': 'https://chatgpt.com/oauth/client.json',
            'redirect_uris': [auth.CHATGPT_REDIRECT],
            'token_endpoint_auth_method': 'private_key_jwt',
            'token_endpoint_auth_methods_supported': ['private_key_jwt'],
        }
        with patch.object(auth, 'fetch_json_no_redirect', return_value=document):
            with self.assertRaises(auth.AuthError):
                self.store.resolve_client('https://chatgpt.com/oauth/client.json')

    def test_cimd_fetch_identifies_itself_with_a_real_user_agent(self):
        # claude.ai sits behind Cloudflare, which answers 403 (error 1010) to
        # urllib's default User-Agent, so the fetch must send its own.
        seen = {}

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self, _size):
                return b'{"client_id": "https://claude.ai/oauth/mcp-oauth-client-metadata"}'

        class FakeOpener:
            def open(self, request, timeout=None):
                seen['agent'] = {k.lower(): v for k, v in request.header_items()}.get('user-agent', '')
                return FakeResponse()

        address = (2, 1, 6, '', ('93.184.216.34', 443))
        with patch.object(auth.socket, 'getaddrinfo', return_value=[address]), \
                patch.object(auth.urllib.request, 'build_opener', return_value=FakeOpener()):
            auth.fetch_json_no_redirect(
                'https://claude.ai/oauth/mcp-oauth-client-metadata', 4096, {'claude.ai'})
        self.assertTrue(seen['agent'])
        self.assertNotIn('python-urllib', seen['agent'].lower())


class AuthorizationFlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.identity = FakeIdentity()
        self.store = make_store(self.tmp.name, self.identity)
        self.client = self.store.register_client({
            'redirect_uris': [auth.CHATGPT_REDIRECT],
            'grant_types': ['authorization_code', 'refresh_token'],
            'response_types': ['code'], 'token_endpoint_auth_method': 'none',
        })
        self.verifier = 'v' * 64

    def tearDown(self):
        self.store.db.close()
        self.tmp.cleanup()

    def pending(self, **overrides):
        params = {
            'client_id': self.client['client_id'],
            'redirect_uri': auth.CHATGPT_REDIRECT,
            'response_type': 'code',
            'state': 'state-123',
            'code_challenge': pkce(self.verifier),
            'code_challenge_method': 'S256',
            'resource': 'https://hub.example/mcp',
            'scope': 'hub:write',
        }
        params.update(overrides)
        return self.store.create_pending(params)

    def test_full_code_flow_and_scope(self):
        request_id = self.pending()
        details = self.store.describe_pending(request_id, 'uid-one')
        self.assertEqual(details['scopes'], ['hub:read', 'hub:write'])
        redirect = self.store.approve(request_id, 'token', True)
        code = urllib.parse.parse_qs(urllib.parse.urlsplit(redirect).query)['code'][0]
        tokens = self.store.exchange_code(code, self.client['client_id'], auth.CHATGPT_REDIRECT, self.verifier, 'https://hub.example/mcp')
        identity = self.store.verify_access(tokens['access_token'], 'hub:write')
        self.assertEqual(identity['uid'], 'uid-one')
        with self.assertRaises(auth.AuthError):
            self.store.exchange_code(code, self.client['client_id'], auth.CHATGPT_REDIRECT, self.verifier, 'https://hub.example/mcp')

    def test_pkce_mismatch_rejected(self):
        request_id = self.pending()
        redirect = self.store.approve(request_id, 'token', True)
        code = urllib.parse.parse_qs(urllib.parse.urlsplit(redirect).query)['code'][0]
        with self.assertRaises(auth.AuthError):
            self.store.exchange_code(code, self.client['client_id'], auth.CHATGPT_REDIRECT, 'w' * 64, 'https://hub.example/mcp')

    def test_gemini_long_state_survives_authorization(self):
        state = 'g' * 1500
        request_id = self.pending(state=state)
        redirect = self.store.approve(request_id, 'token', True)
        self.assertEqual(urllib.parse.parse_qs(urllib.parse.urlsplit(redirect).query)['state'], [state])
        with self.assertRaises(auth.AuthError):
            self.pending(state='z' * 4097)

    def test_plain_pkce_rejected(self):
        with self.assertRaises(auth.AuthError):
            self.pending(code_challenge_method='plain')

    def test_wrong_resource_rejected(self):
        with self.assertRaises(auth.AuthError):
            self.pending(resource='https://evil.example/mcp')

    def test_consent_account_switch_rejected(self):
        request_id = self.pending()
        self.store.describe_pending(request_id, 'uid-one')
        self.identity.uid = 'uid-two'
        with self.assertRaises(auth.AuthError):
            self.store.approve(request_id, 'token', True)

    def test_denial_carries_iss_and_state(self):
        request_id = self.pending()
        redirect = self.store.approve(request_id, 'token', False)
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(redirect).query)
        self.assertEqual(query['error'], ['access_denied'])
        self.assertEqual(query['iss'], ['https://hub.example'])
        self.assertEqual(query['state'], ['state-123'])

    def test_refresh_rotation_and_replay_revokes(self):
        request_id = self.pending()
        redirect = self.store.approve(request_id, 'token', True)
        code = urllib.parse.parse_qs(urllib.parse.urlsplit(redirect).query)['code'][0]
        tokens = self.store.exchange_code(code, self.client['client_id'], auth.CHATGPT_REDIRECT, self.verifier, 'https://hub.example/mcp')
        rotated = self.store.refresh(tokens['refresh_token'], self.client['client_id'], 'https://hub.example/mcp')
        self.assertNotEqual(rotated['refresh_token'], tokens['refresh_token'])
        with self.assertRaises(auth.AuthError):
            self.store.refresh(tokens['refresh_token'], self.client['client_id'], 'https://hub.example/mcp')
        with self.assertRaises(auth.AuthError):
            self.store.verify_access(rotated['access_token'])

    def test_wrong_client_cannot_refresh(self):
        request_id = self.pending()
        redirect = self.store.approve(request_id, 'token', True)
        code = urllib.parse.parse_qs(urllib.parse.urlsplit(redirect).query)['code'][0]
        tokens = self.store.exchange_code(code, self.client['client_id'], auth.CHATGPT_REDIRECT, self.verifier, 'https://hub.example/mcp')
        other = self.store.register_client({'redirect_uris': [auth.CLAUDE_REDIRECT]})
        with self.assertRaises(auth.AuthError):
            self.store.refresh(tokens['refresh_token'], other['client_id'], 'https://hub.example/mcp')

    def test_revoke_invalidates_access(self):
        request_id = self.pending()
        redirect = self.store.approve(request_id, 'token', True)
        code = urllib.parse.parse_qs(urllib.parse.urlsplit(redirect).query)['code'][0]
        tokens = self.store.exchange_code(code, self.client['client_id'], auth.CHATGPT_REDIRECT, self.verifier, 'https://hub.example/mcp')
        self.store.revoke(tokens['access_token'], self.client['client_id'])
        with self.assertRaises(auth.AuthError):
            self.store.verify_access(tokens['access_token'])


class IdentityTests(unittest.TestCase):
    def token(self, payload):
        header = {'alg': 'RS256', 'kid': 'kid'}
        return b64(json.dumps(header).encode()) + '.' + b64(json.dumps(payload).encode()) + '.' + b64(b'sig')

    def identity(self):
        return auth.Identity(
            {'projectId': 'proj', 'apiKey': 'k'},
            ['fixture-1d11d3d8f5@example.test', 'fixture-2edb15130b@example.test'],
            jwks=FakeJWKS(),
        )

    def payload(self, **overrides):
        now = int(time.time())
        value = {
            'iss': 'https://securetoken.google.com/proj', 'aud': 'proj',
            'sub': 'uid-one', 'user_id': 'uid-one', 'exp': now + 300, 'iat': now - 10,
            'auth_time': now - 10, 'email': 'fixture-1d11d3d8f5@example.test',
            'email_verified': True, 'firebase': {'sign_in_provider': 'google.com'},
        }
        value.update(overrides)
        return value

    def test_accepts_allowlisted_google_identity(self):
        identity = self.identity().verify(self.token(self.payload()))
        self.assertEqual(identity['uid'], 'uid-one')

    def test_rejects_unlisted_email(self):
        with self.assertRaises(auth.AuthError):
            self.identity().verify(self.token(self.payload(email='other@example.com')))

    def test_rejects_unverified_email(self):
        with self.assertRaises(auth.AuthError):
            self.identity().verify(self.token(self.payload(email_verified=False)))

    def test_rejects_non_google_provider(self):
        with self.assertRaises(auth.AuthError):
            self.identity().verify(self.token(self.payload(firebase={'sign_in_provider': 'password'})))

    def test_rejects_expired_and_wrong_audience(self):
        now = int(time.time())
        bad = [self.payload(exp=now - 1), self.payload(aud='other'), self.payload(iss='https://evil')]
        for payload in bad:
            with self.assertRaises(auth.AuthError):
                self.identity().verify(self.token(payload))

    def test_rejects_wrong_algorithm(self):
        header = b64(json.dumps({'alg': 'none', 'kid': 'kid'}).encode())
        payload = b64(json.dumps(self.payload()).encode())
        with self.assertRaises(auth.AuthError):
            self.identity().verify(header + '.' + payload + '.' + b64(b'sig'))


class ScopeAndRedirectTests(unittest.TestCase):
    def test_normalize_scopes(self):
        self.assertEqual(auth.normalize_scopes('hub:read'), ['hub:read'])
        self.assertEqual(auth.normalize_scopes('hub:write'), ['hub:read', 'hub:write'])
        with self.assertRaises(auth.AuthError):
            auth.normalize_scopes('hub:write admin')

    def test_loopback_allowlist(self):
        allowed = [auth.CHATGPT_REDIRECT]
        self.assertTrue(auth.is_allowlisted('http://localhost:51234/callback', allowed, True))
        self.assertFalse(auth.is_allowlisted('http://localhost:51234/cb', allowed, True))
        self.assertFalse(auth.is_allowlisted('https://localhost:51234/callback', allowed, True))
        self.assertFalse(auth.is_allowlisted('http://10.0.0.1:51234/callback', allowed, True))
        self.assertFalse(auth.is_allowlisted('http://127.0.0.1:51234/callback', allowed, False))


class RSATests(unittest.TestCase):
    def setUp(self):
        import shutil
        if not shutil.which('openssl'):
            self.skipTest('openssl is unavailable')

    def keypair(self):
        import subprocess
        directory = tempfile.mkdtemp()
        key = os.path.join(directory, 'key.pem')
        message = os.path.join(directory, 'message.txt')
        signature = os.path.join(directory, 'signature.bin')
        subprocess.run(['openssl', 'genrsa', '-out', key, '2048'], check=True, capture_output=True)
        with open(message, 'wb') as handle:
            handle.write(b'agent hub connector')
        subprocess.run(['openssl', 'dgst', '-sha256', '-sign', key, '-out', signature, message], check=True, capture_output=True)
        modulus_line = subprocess.run(['openssl', 'rsa', '-in', key, '-noout', '-modulus'],
                                      check=True, capture_output=True, text=True).stdout.strip()
        modulus = int(modulus_line.split('=', 1)[1], 16)
        with open(signature, 'rb') as handle:
            signed = handle.read()
        return modulus, signed

    def test_pkcs1_sha256_verify_with_openssl(self):
        modulus, signed = self.keypair()
        self.assertTrue(auth.rsa_pkcs1_sha256_verify(b'agent hub connector', signed, modulus, 65537))
        self.assertFalse(auth.rsa_pkcs1_sha256_verify(b'tampered', signed, modulus, 65537))

    def test_parse_jwks_keeps_modulus_as_int(self):
        modulus, _ = self.keypair()
        payload = {'keys': [{
            'kty': 'RSA', 'kid': 'key-1',
            'n': b64(modulus.to_bytes((modulus.bit_length() + 7) // 8, 'big')),
            'e': b64(b'\x01\x00\x01'),
        }]}
        keys = auth.parse_jwks(payload)
        self.assertIsInstance(keys['key-1'][0], int)
        self.assertEqual(keys['key-1'][1], 65537)

    def test_jwk_cache_verifies_signed_message(self):
        modulus, signed = self.keypair()
        cache = auth.JWKCache('https://unused.example', ttl=3600)
        cache._keys = {'key-1': (modulus, 65537)}
        cache._fetched_at = time.time()
        self.assertTrue(cache.verify(b'agent hub connector', signed, 'key-1'))
        self.assertFalse(cache.verify(b'tampered', signed, 'key-1'))


if __name__ == '__main__':
    unittest.main()
