"""Project-scoped repository tools for the MCP connector.

Every path here is resolved from a project id registered in the Hub, then
interpreted relative to that project root and confined to it after symlink
resolution. These tools never accept an arbitrary absolute host path. The
project checkout itself is the authorization boundary: the gateway runs as the
same user that already owns the write and shell tools.

CodeGraph commands are built as argv arrays and run with the project root as
the working directory. The CLI is identified before use because installed
versions differ; only flags this module has verified are emitted.
"""

from __future__ import annotations

import datetime
import difflib
import fnmatch
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import threading
import time
from pathlib import Path

SECRET_NAMES = {
    '.env', '.netrc', '.pgpass', '.htpasswd',
    'id_rsa', 'id_dsa', 'id_ecdsa', 'id_ed25519',
    'credentials', 'credentials.json', 'secrets.json', 'service-account.json',
}
SECRET_SUFFIXES = ('.pem', '.key', '.p12', '.pfx', '.jks', '.keystore', '.kdbx')
SECRET_ALLOWED = {'.env.example', '.env.sample', '.env.template', '.env.dist'}
SECRET_PATTERNS = (
    re.compile(r'\bsk-[A-Za-z0-9_-]{8,}'),
    re.compile(r'\b(?:ghp|gho|ghs|ghu)_[A-Za-z0-9]{20,}'),
    re.compile(r'\bxox[abprs]-[A-Za-z0-9-]{10,}'),
    re.compile(r'\bwhsec_[A-Za-z0-9+/=]{16,}'),
    re.compile(r'(?i)\bbearer\s+[A-Za-z0-9._-]{20,}'),
    re.compile(r'(?i)\b(?:api[_-]?key|password|passwd|secret|token)\s*[:=]\s*["\']?[A-Za-z0-9_./+=-]{16,}'),
)
SKIP_DIRECTORIES = {'.git'}
SKIP_ALWAYS_FILES = {'mcp.sqlite3', 'tasks.sqlite3', 'state.sqlite3'}

CODEGRAPH_MODES = (
    'explore', 'query', 'files', 'node', 'callers', 'callees', 'impact', 'context',
)


class RepoError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.message = message
        self.status = status


def _clamp(value, default, minimum, maximum):
    if value is None or value == '':
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RepoError('Expected a number')
    return max(minimum, min(int(value), maximum))


def _text(value, name, limit=4096) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RepoError(f'{name} is required')
    value = value.strip()
    if len(value) > limit:
        raise RepoError(f'{name} is too long')
    return value


def _iso(timestamp: float) -> str:
    return datetime.datetime.fromtimestamp(timestamp, datetime.timezone.utc).replace(microsecond=0).isoformat()


def _redact(text: str) -> str:
    for pattern in SECRET_PATTERNS:
        text = pattern.sub('[redacted]', text)
    return text


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _secret_path(path: Path) -> bool:
    name = path.name.lower()
    if name in SECRET_ALLOWED:
        return False
    if name in SECRET_NAMES:
        return True
    if any(part.lower() in {'.ssh', '.aws', '.gnupg'} for part in path.parts):
        return True
    return name.endswith(SECRET_SUFFIXES)


def _matches(relative: str, name: str, pattern: str | None) -> bool:
    if not pattern:
        return True
    return fnmatch.fnmatchcase(relative, pattern) or fnmatch.fnmatchcase(name, pattern)


class Projects:
    """Project id -> checkout root, read from the Hub's own registry."""

    def __init__(self, hub, ttl_seconds: float = 30.0):
        self.hub = hub
        self.ttl = max(1.0, float(ttl_seconds))
        self._lock = threading.Lock()
        self._cache = None
        self._at = 0.0

    def _fetch(self) -> list[dict]:
        if self.hub is None:
            raise RepoError('Agent Hub is unavailable', 502)
        payload = self.hub.request('GET', '/api/projects')
        items = payload if isinstance(payload, list) else (payload or {}).get('projects')
        if not isinstance(items, list):
            raise RepoError('Agent Hub returned no project list', 502)
        projects = []
        for item in items:
            if not isinstance(item, dict):
                continue
            project_id, path = item.get('id'), item.get('path')
            if isinstance(project_id, str) and isinstance(path, str) and path.strip():
                projects.append({'id': project_id, 'path': path.strip()})
        return projects

    def list(self) -> list[dict]:
        now = time.monotonic()
        with self._lock:
            if self._cache is not None and now - self._at < self.ttl:
                return self._cache
        projects = self._fetch()
        with self._lock:
            self._cache, self._at = projects, time.monotonic()
        return projects

    def root(self, raw) -> tuple[str, Path]:
        project_id = _text(raw, 'project_id', 200)
        project = next((item for item in self.list() if item['id'] == project_id), None)
        if project is None:
            raise RepoError(f'Unknown project: {project_id}', 404)
        candidate = Path(project['path']).expanduser()
        if not candidate.is_absolute():
            raise RepoError('Project checkout path is not absolute', 500)
        root = candidate.resolve()
        if not root.is_dir():
            raise RepoError(f'Project checkout is not available: {project_id}', 409)
        if root == Path(root.anchor) or root == Path(os.path.expanduser('~')).resolve():
            raise RepoError('Project checkout path is not a usable root', 500)
        return project_id, root


class Repository:
    def __init__(self, hub, files, config: dict | None = None):
        config = config or {}
        self.files = files
        self.projects = Projects(hub, float(config.get('project_cache_seconds') or 30))
        self.max_edit = min(int(config.get('max_edit_bytes') or 2_000_000), 8_000_000)
        self.codegraph_enabled = bool(config.get('codegraph_enabled', True))
        self.cg_timeout = int(config.get('codegraph_timeout_seconds') or 120)
        self.cg_init_timeout = int(config.get('codegraph_init_timeout_seconds') or 600)
        self.cg_max_output = int(config.get('codegraph_max_output_bytes') or 40_000)
        self.cg_min_free = int(config.get('codegraph_min_free_bytes') or 256 * 1024 * 1024)
        self._cli_lock = threading.Lock()
        self._cli_cache = None
        self._cli_at = 0.0
        self._init_guard = threading.Lock()
        self._init_locks = {}

    # -- path safety ---------------------------------------------------

    def _root(self, raw) -> tuple[str, Path]:
        return self.projects.root(raw)

    def _resolve(self, root: Path, raw, must_exist: bool = False) -> Path:
        if raw is None:
            raw = ''
        if not isinstance(raw, str):
            raise RepoError('path must be text')
        raw = raw.strip()
        if raw.startswith(('/', '~')) or re.match(r'^[A-Za-z]:[\\/]', raw):
            raise RepoError('path must be relative to the project root')
        candidate = root / raw if raw else root
        try:
            resolved = candidate.resolve()
        except (OSError, RuntimeError):
            raise RepoError('Path could not be resolved')
        if resolved != root and not resolved.is_relative_to(root):
            raise RepoError('Path escapes the project root', 403)
        if must_exist and not resolved.exists():
            raise RepoError(f'Path not found: {raw or "."}', 404)
        return resolved

    @staticmethod
    def _relative(root: Path, path: Path) -> str:
        return path.relative_to(root).as_posix() if path != root else ''

    def _guard_secret(self, root: Path, path: Path) -> None:
        relative = self._relative(root, path)
        if _secret_path(Path(relative)):
            raise RepoError('Credential-shaped files are not exposed by project tools', 403)

    # -- listing -------------------------------------------------------

    def list_files(self, args) -> dict:
        project_id, root = self._root(args.get('project_id'))
        base = self._resolve(root, args.get('path') or '', must_exist=True)
        if not base.is_dir():
            raise RepoError('path must be a directory')
        depth = _clamp(args.get('depth'), 1, 1, 10)
        limit = _clamp(args.get('limit'), 200, 1, 500)
        offset = _clamp(args.get('offset'), 0, 0, 100_000)
        pattern = args.get('glob')
        if pattern is not None and not isinstance(pattern, str):
            raise RepoError('glob must be text')
        pattern = (pattern or '').strip() or None
        kind = args.get('kind') or 'all'
        if kind not in {'all', 'file', 'directory'}:
            raise RepoError('kind must be all, file or directory')
        include_hidden = args.get('include_hidden') is True
        include_symlinks = args.get('include_symlinks') is not False

        entries = []
        scanned = 0
        truncated = False
        base_prefix = self._relative(root, base)
        stack = [(base, 1, f'{base_prefix}/' if base_prefix else '')]

        while stack and not truncated:
            directory, level, prefix = stack.pop()
            try:
                with os.scandir(directory) as scan:
                    children = sorted(scan, key=lambda entry: entry.name)
            except (OSError, PermissionError):
                continue
            subdirectories = []
            for entry in children:
                scanned += 1
                if scanned > 20_000:
                    truncated = True
                    break
                name = entry.name
                if not include_hidden and name.startswith('.'):
                    continue
                if name in SKIP_DIRECTORIES:
                    continue
                relative = f'{prefix}{name}'
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                is_link = entry.is_symlink()
                if is_link and not include_symlinks:
                    continue
                is_directory = entry.is_dir(follow_symlinks=False)
                if is_link:
                    try:
                        target_inside = Path(entry.path).resolve().is_relative_to(root)
                    except (OSError, RuntimeError):
                        target_inside = False
                else:
                    target_inside = True
                item_kind = 'directory' if is_directory else 'file'
                if kind != 'all' and item_kind != kind:
                    matched = False
                else:
                    matched = _matches(relative, name, pattern)
                if matched:
                    entries.append({
                        'path': self._relative(root, root / relative),
                        'name': name,
                        'type': item_kind,
                        'size': None if is_directory else info.st_size,
                        'modified': _iso(info.st_mtime),
                        'symlink': is_link,
                        'symlink_target_inside_project': target_inside if is_link else None,
                        'sensitive': _secret_path(Path(relative)),
                    })
                if is_directory and not is_link and level < depth:
                    subdirectories.append((Path(entry.path), level + 1, f'{relative}/'))
            stack.extend(reversed(subdirectories))

        page = entries[offset:offset + limit]
        return {
            'project_id': project_id,
            'path': self._relative(root, base),
            'depth': depth,
            'kind': kind,
            'entries': page,
            'returned': len(page),
            'offset': offset,
            'limit': limit,
            'truncated': truncated or offset + len(page) < len(entries),
        }

    # -- read ----------------------------------------------------------

    def read_file(self, args) -> dict:
        project_id = args.get('project_id')
        if not project_id:
            return self.files.read(args)
        project_id, root = self._root(project_id)
        path = self._resolve(root, args.get('path'), must_exist=True)
        self._guard_secret(root, path)
        if not path.is_file():
            raise RepoError('path is not a regular file')
        result = self.files.read({
            'path': str(path),
            'offset': args.get('offset'),
            'limit': args.get('limit'),
        })
        raw = path.read_bytes()
        result['path'] = self._relative(root, path)
        result['project_id'] = project_id
        result['sha256'] = _sha256(raw)
        return result

    # -- edit ----------------------------------------------------------

    def edit_file(self, args) -> dict:
        project_id, root = self._root(args.get('project_id'))
        path = self._resolve(root, args.get('path'), must_exist=True)
        self._guard_secret(root, path)
        if not path.is_file():
            raise RepoError('path is not a regular file')
        if not os.access(path, os.W_OK):
            raise RepoError('file is not writable by the gateway user', 403)
        raw = path.read_bytes()
        if len(raw) > self.max_edit:
            raise RepoError(f'file exceeds the {self.max_edit} byte edit limit', 413)
        try:
            before_text = raw.decode('utf-8')
        except UnicodeDecodeError:
            raise RepoError('Binary or non-UTF-8 files cannot be edited', 415)
        before_hash = _sha256(raw)

        expected = args.get('expected_sha256')
        if expected is not None:
            if not isinstance(expected, str) or not re.fullmatch(r'[A-Fa-f0-9]{64}', expected.strip()):
                raise RepoError('expected_sha256 must be a 64-character hex digest')
            if expected.strip().lower() != before_hash:
                raise RepoError('File changed since it was read; re-read and retry', 409)

        edits = args.get('edits')
        if not isinstance(edits, list) or not edits:
            raise RepoError('edits must be a non-empty array')
        if len(edits) > 50:
            raise RepoError('At most 50 edits are allowed')
        after_text = before_text
        applied = []
        for index, edit in enumerate(edits):
            if not isinstance(edit, dict):
                raise RepoError(f'edits[{index}] must be an object')
            old = edit.get('old_string')
            new = edit.get('new_string')
            if not isinstance(old, str) or not old:
                raise RepoError(f'edits[{index}].old_string is required')
            if not isinstance(new, str):
                raise RepoError(f'edits[{index}].new_string must be text')
            if old == new:
                raise RepoError(f'edits[{index}] does not change anything')
            if len(old) > self.max_edit or len(new) > self.max_edit:
                raise RepoError(f'edits[{index}] is too large', 413)
            replace_all = edit.get('replace_all') is True
            occurrences = after_text.count(old)
            if occurrences == 0:
                raise RepoError(f'edits[{index}].old_string was not found', 409)
            if occurrences > 1 and not replace_all:
                raise RepoError(
                    f'edits[{index}].old_string is ambiguous ({occurrences} matches); '
                    'add context or set replace_all', 409)
            replaced = occurrences if replace_all else 1
            after_text = after_text.replace(old, new) if replace_all else after_text.replace(old, new, 1)
            applied.append({
                'index': index,
                'replacements': replaced,
                'old_lines': old.count('\n') + 1,
                'new_lines': new.count('\n') + 1,
            })

        after_raw = after_text.encode('utf-8')
        if len(after_raw) > self.max_edit:
            raise RepoError(f'edited file would exceed the {self.max_edit} byte limit', 413)
        after_hash = _sha256(after_raw)
        relative = self._relative(root, path)
        diff_lines = list(difflib.unified_diff(
            before_text.splitlines(keepends=True),
            after_text.splitlines(keepends=True),
            fromfile=f'a/{relative}', tofile=f'b/{relative}', n=3))
        diff = _redact(''.join(diff_lines))
        diff_truncated = len(diff) > 20_000
        if diff_truncated:
            diff = diff[:20_000] + '\n[truncated]'
        changed = before_text != after_text
        result = {
            'project_id': project_id,
            'path': relative,
            'changed': changed,
            'dry_run': args.get('dry_run') is True,
            'applied': applied,
            'hunks': sum(1 for line in diff.splitlines() if line.startswith('@@')),
            'sha256_before': before_hash,
            'sha256_after': after_hash,
            'bytes_before': len(raw),
            'bytes_after': len(after_raw),
            'diff': diff,
            'diff_truncated': diff_truncated,
        }
        if not changed or args.get('dry_run') is True:
            result['written'] = False
            return result
        info = path.stat()
        self.files.atomic_write(path, after_raw, stat.S_IMODE(info.st_mode), (info.st_uid, info.st_gid))
        result['written'] = True
        return result

    # -- CodeGraph -----------------------------------------------------

    def _cli(self) -> dict:
        now = time.monotonic()
        with self._cli_lock:
            if self._cli_cache is not None and now - self._cli_at < 300:
                return self._cli_cache
        executable = shutil.which('codegraph')
        if not executable:
            value = {'available': False, 'reason': 'codegraph CLI is not installed for the gateway user'}
        else:
            try:
                version = subprocess.run(
                    [executable, '--version'], capture_output=True, text=True, timeout=15,
                    stdin=subprocess.DEVNULL, env=self._env())
                help_text = subprocess.run(
                    [executable, '--help'], capture_output=True, text=True, timeout=15,
                    stdin=subprocess.DEVNULL, env=self._env())
            except (OSError, subprocess.SubprocessError) as error:
                value = {'available': False, 'reason': f'codegraph CLI could not be run: {error}'}
            else:
                signature = (help_text.stdout or '') + (help_text.stderr or '')
                recognized = 'codegraph' in signature.lower() and 'explore' in signature.lower()
                if version.returncode != 0 or not recognized:
                    value = {'available': False, 'reason': 'unrecognized codegraph CLI', 'path': executable}
                else:
                    lines = (version.stdout or version.stderr or '').strip().splitlines()
                    value = {
                        'available': True,
                        'path': executable,
                        'version': (lines[0] if lines else 'unknown')[:40],
                    }
        with self._cli_lock:
            self._cli_cache, self._cli_at = value, time.monotonic()
        return value

    @staticmethod
    def _env() -> dict:
        environment = os.environ.copy()
        environment.update({
            'NO_COLOR': '1', 'CI': '1', 'TERM': 'dumb', 'PAGER': 'cat',
            'GIT_TERMINAL_PROMPT': '0',
        })
        return environment

    def _run(self, root: Path, argv: list[str], timeout: int) -> dict:
        started = time.monotonic()
        try:
            completed = subprocess.run(
                argv, cwd=str(root), capture_output=True, timeout=timeout,
                stdin=subprocess.DEVNULL, env=self._env())
        except subprocess.TimeoutExpired:
            raise RepoError(f'codegraph timed out after {timeout}s', 504)
        except OSError as error:
            raise RepoError(f'codegraph could not be run: {error}', 500)
        return {
            'argv': argv,
            'exit_code': completed.returncode,
            'duration_ms': int((time.monotonic() - started) * 1000),
            'stdout': completed.stdout.decode('utf-8', 'replace'),
            'stderr': completed.stderr.decode('utf-8', 'replace'),
        }

    def _status_raw(self, root: Path, timeout: int = 30) -> dict:
        cli = self._cli()
        if not cli.get('available'):
            return {'cli': cli, 'initialized': False}
        run = self._run(root, [cli['path'], 'status', '-j'], min(timeout, 60))
        try:
            parsed = json.loads(run['stdout'])
        except ValueError:
            parsed = None
        if not isinstance(parsed, dict):
            return {'cli': cli, 'initialized': False, 'error': _redact(run['stderr'].strip()[:300] or 'unreadable status')}
        return {'cli': cli, 'status': parsed, 'initialized': parsed.get('initialized') is True}

    def get_codegraph_status(self, args, *, workspace_root: Path | None = None) -> dict:
        # WorkspaceService validates owner before supplying this internal root.
        project_id, root = (args.get('project_id'), workspace_root) if workspace_root is not None else self._root(args.get('project_id'))
        report = self._status_raw(root)
        cli = report['cli']
        payload = {
            'project_id': project_id,
            'codegraph': cli,
            'enabled': self.codegraph_enabled,
        }
        if not cli.get('available'):
            payload['initialized'] = False
            return payload
        status = report.get('status') or {}
        disk = shutil.disk_usage(root)
        gitignored = self._gitignored(root)
        payload.update({
            'initialized': bool(status.get('initialized')),
            'version': status.get('version'),
            'index_path': '.codegraph',
            'last_indexed': status.get('lastIndexed'),
            'files': status.get('fileCount'),
            'nodes': status.get('nodeCount'),
            'edges': status.get('edgeCount'),
            'db_bytes': status.get('dbSizeBytes'),
            'languages': status.get('languages') or [],
            'pending_changes': status.get('pendingChanges'),
            'index_state': (status.get('index') or {}).get('state'),
            'reindex_recommended': (status.get('index') or {}).get('reindexRecommended'),
            'gitignored': gitignored,
            'disk': {
                'free_bytes': disk.free,
                'total_bytes': disk.total,
                'free_percent': round(disk.free * 100 / disk.total, 1) if disk.total else None,
                'init_min_free_bytes': self.cg_min_free,
                'init_allowed': disk.free >= self.cg_min_free,
            },
            'hint': (None if status.get('initialized') else
                     'Index missing. Call get_codegraph with initialize_if_missing=true (hub:write required) to build it.'),
        })
        if report.get('error'):
            payload['error'] = report['error']
        return payload

    def _gitignored(self, root: Path) -> bool | None:
        if not shutil.which('git'):
            return None
        try:
            completed = subprocess.run(
                ['git', '-C', str(root), 'check-ignore', '-q', '.codegraph'],
                capture_output=True, timeout=10, stdin=subprocess.DEVNULL, env=self._env())
        except (OSError, subprocess.SubprocessError):
            return None
        if completed.returncode == 0:
            return True
        if completed.returncode == 1:
            return False
        return None

    def _ensure_index(self, project_id: str, root: Path, allow_initialize: bool) -> dict:
        report = self._status_raw(root)
        if not report['cli'].get('available'):
            raise RepoError(report['cli'].get('reason') or 'codegraph CLI is unavailable', 503)
        if report.get('initialized'):
            return {'initialized_now': False, 'status': report.get('status') or {}}
        if not self.codegraph_enabled:
            raise RepoError('CodeGraph is disabled for this gateway', 403)
        if not allow_initialize:
            raise RepoError(
                'CodeGraph index is missing for this project; call get_codegraph_status, then retry '
                'with initialize_if_missing=true', 409)
        disk = shutil.disk_usage(root)
        if disk.free < self.cg_min_free:
            raise RepoError(
                f'Not enough free disk to initialize CodeGraph '
                f'({disk.free} bytes free, {self.cg_min_free} required)', 507)
        lock = self._init_lock(root)
        with lock:
            report = self._status_raw(root)
            if report.get('initialized'):
                return {'initialized_now': False, 'status': report.get('status') or {}}
            cli = report['cli']
            run = self._run(root, [cli['path'], 'init', '-y', str(root)], self.cg_init_timeout)
            if run['exit_code'] != 0:
                detail = _redact((run['stderr'].strip() or run['stdout'].strip())[:400])
                raise RepoError(f'codegraph init failed: {detail or "unknown error"}', 500)
            verified = self._status_raw(root)
            if not verified.get('initialized'):
                raise RepoError('codegraph init finished but the index is not usable', 500)
            return {
                'initialized_now': True,
                'status': verified.get('status') or {},
                'gitignored': self._gitignored(root),
            }

    def _init_lock(self, root: Path) -> threading.Lock:
        key = str(root)
        with self._init_guard:
            return self._init_locks.setdefault(key, threading.Lock())

    def get_codegraph(self, args, *, workspace_root: Path | None = None) -> dict:
        project_id, root = (args.get('project_id'), workspace_root) if workspace_root is not None else self._root(args.get('project_id'))
        mode = args.get('mode') or 'explore'
        if mode not in CODEGRAPH_MODES:
            raise RepoError('mode must be one of: ' + ', '.join(CODEGRAPH_MODES))
        initialize = args.get('initialize_if_missing') is True
        ensured = self._ensure_index(project_id, root, initialize)
        cli = self._cli()
        executable = cli['path']

        query = args.get('query')
        symbol = args.get('symbol')
        file_path = args.get('file')
        limit = _clamp(args.get('limit'), 20, 1, 100)
        depth = _clamp(args.get('depth'), 2, 1, 6)
        max_files = _clamp(args.get('max_files'), 8, 1, 30)
        offset = _clamp(args.get('offset'), 1, 1, 10_000_000)

        def positional(value, name):
            value = _text(value, name, 500)
            if value.startswith('-'):
                raise RepoError(f'{name} must not start with "-"')
            return value

        if mode == 'explore':
            argv = [executable, 'explore', '--max-files', str(max_files), positional(query, 'query')]
            structured = False
        elif mode == 'query':
            argv = [executable, 'query', positional(query, 'query'), '-l', str(limit), '-j']
            structured = True
        elif mode == 'files':
            argv = [executable, 'files', '-j', '--format', 'flat',
                    '--max-depth', str(depth), '-p', str(root)]
            pattern = args.get('glob')
            if pattern:
                if not isinstance(pattern, str):
                    raise RepoError('glob must be text')
                argv += ['--pattern', pattern[:200]]
            structured = True
        elif mode == 'node':
            if file_path:
                relative = self._resolve(root, file_path, must_exist=True)
                argv = [executable, 'node', '-p', str(root), '-f', self._relative(root, relative),
                        '--offset', str(offset), '--limit', str(min(limit * 10, 500))]
            else:
                argv = [executable, 'node', '-p', str(root), positional(symbol, 'symbol')]
            structured = False
        elif mode == 'callers':
            argv = [executable, 'callers', positional(symbol, 'symbol'), '-l', str(limit), '-j']
            structured = True
        elif mode == 'callees':
            argv = [executable, 'callees', positional(symbol, 'symbol'), '-l', str(limit), '-j']
            structured = True
        elif mode == 'impact':
            argv = [executable, 'impact', positional(symbol, 'symbol'), '-d', str(depth), '-j']
            structured = True
        else:  # context
            argv = [executable, 'context', positional(query, 'query'), '-f', 'json',
                    '-n', str(limit), '--no-code']
            structured = True

        run = self._run(root, argv, self.cg_timeout)
        result = {
            'project_id': project_id,
            'mode': mode,
            'initialized': bool((ensured.get('status') or {}).get('initialized', True)),
            'initialized_now': ensured['initialized_now'],
            'exit_code': run['exit_code'],
            'duration_ms': run['duration_ms'],
            'index': {
                key: (ensured.get('status') or {}).get(key)
                for key in ('fileCount', 'nodeCount', 'edgeCount', 'lastIndexed')
                if (ensured.get('status') or {}).get(key) is not None
            },
        }
        text = run['stdout']
        truncated = len(text) > self.cg_max_output
        if truncated:
            text = text[:self.cg_max_output]
        if run['exit_code'] != 0:
            result['error'] = _redact((run['stderr'].strip() or text.strip())[:1000])
            result['truncated'] = truncated
            return result
        if structured:
            try:
                parsed = json.loads(run['stdout']) if not truncated else None
            except ValueError:
                parsed = None
            if parsed is not None:
                result['result'] = parsed
            else:
                result['result'] = _redact(text)
                result['truncated'] = True
        else:
            result['result'] = _redact(text)
            result['truncated'] = truncated
        return result
