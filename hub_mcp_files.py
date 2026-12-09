"""Filesystem and shell tools for the MCP connector.

The VPS is the trust boundary: these tools run as the gateway user with no
path sandbox. The only limits are practical ones that keep the HTTP gateway
responsive — output caps, a command timeout, and a small command semaphore.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from pathlib import Path


class FileError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.message = message
        self.status = status


def _clamp(value, default, minimum, maximum):
    if value is None or value == '':
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise FileError('Expected a number')
    return max(minimum, min(int(value), maximum))


def _tail(path, limit: int) -> tuple[str, bool]:
    path.flush()
    size = path.seek(0, os.SEEK_END)
    path.seek(max(0, size - limit))
    data = path.read()
    return data.decode('utf-8', 'replace'), size > limit


class Files:
    def __init__(self, config: dict):
        self.home = Path(os.path.expanduser('~')).resolve()
        self.max_read = int(config.get('max_read_bytes') or 100_000)
        self.max_write = int(config.get('max_write_bytes') or 2_000_000)
        self.max_output = int(config.get('max_output_bytes') or 60_000)
        self.default_timeout = int(config.get('command_timeout') or 120)
        self.max_timeout = int(config.get('max_command_timeout') or 900)
        self.shell = bool(config.get('shell_access', True))
        self.rg = shutil.which('rg')
        self.slots = threading.BoundedSemaphore(int(config.get('max_commands') or 4))

    # -- shared --------------------------------------------------------

    def resolve(self, raw, must_exist: bool = False) -> Path:
        if not isinstance(raw, str) or not raw.strip():
            raise FileError('path is required')
        candidate = Path(raw.strip()).expanduser()
        if not candidate.is_absolute():
            candidate = self.home / candidate
        target = candidate.resolve()
        if must_exist and not target.exists():
            raise FileError(f'Path not found: {raw.strip()}', 404)
        return target

    def _json(self, value) -> dict:
        payload = json.dumps(value, ensure_ascii=False)
        if len(payload) > 120_000:
            raise FileError('Result is too large; narrow the request', 413)
        return value

    # -- search --------------------------------------------------------

    def search(self, args) -> dict:
        if not self.rg:
            raise FileError('ripgrep is not installed on this host', 500)
        query = args.get('query')
        pattern = args.get('glob')
        base = self.resolve(args.get('path') or '.', must_exist=True)
        if not base.is_dir():
            raise FileError('path must be a directory')
        if query is not None and (not isinstance(query, str) or not query.strip()):
            raise FileError('query must be text')
        if pattern is not None and not isinstance(pattern, str):
            raise FileError('glob must be text')
        limit = _clamp(args.get('max_results'), 50, 1, 100)
        command = [self.rg, '--no-config', '--max-filesize', '2M']
        if query:
            command += ['--json', '--max-count', '20', '--max-columns', '400', '--max-columns-preview', '-e', query]
            if not args.get('case_sensitive'):
                command.append('--ignore-case')
        else:
            command.append('--files')
        if pattern:
            command += ['--glob', pattern]
        command += ['--', str(base)] if query else [str(base)]
        try:
            completed = subprocess.run(command, capture_output=True, timeout=30, cwd=str(base))
        except subprocess.TimeoutExpired:
            raise FileError('Search timed out; narrow the path or glob', 408)
        if completed.returncode not in (0, 1):
            raise FileError(completed.stderr.decode('utf-8', 'replace')[:500] or 'Search failed', 500)
        text = completed.stdout.decode('utf-8', 'replace')
        budget = 90_000
        if query:
            matches = []
            for line in text.splitlines():
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if event.get('type') != 'match':
                    continue
                data = event.get('data') or {}
                path = (data.get('path') or {}).get('text') or ''
                snippet = ((data.get('lines') or {}).get('text') or '').rstrip('\n')[:500]
                matches.append({'path': path, 'line': data.get('line_number'), 'text': snippet})
                budget -= len(path) + len(snippet) + 40
                if len(matches) >= limit or budget <= 0:
                    break
            return self._json({'matches': matches, 'truncated': budget <= 0 or len(matches) >= limit})
        files = []
        for line in text.splitlines():
            if not line.strip():
                continue
            files.append(line.strip())
            budget -= len(line)
            if len(files) >= limit or budget <= 0:
                break
        return self._json({'files': files, 'truncated': budget <= 0 or len(files) >= limit})

    # -- read / write --------------------------------------------------

    def read(self, args) -> dict:
        path = self.resolve(args.get('path'), must_exist=True)
        if not path.is_file():
            raise FileError('path is not a regular file')
        size = path.stat().st_size
        with path.open('rb') as handle:
            raw = handle.read(self.max_read + 1)
        if b'\x00' in raw[:8192]:
            raise FileError('Binary files cannot be read as text', 415)
        truncated = len(raw) > self.max_read
        lines = raw[:self.max_read].decode('utf-8', 'replace').splitlines()
        offset = _clamp(args.get('offset'), 1, 1, 10_000_000)
        limit = _clamp(args.get('limit'), 2000, 1, 5000)
        selected = lines[offset - 1:offset - 1 + limit]
        return self._json({
            'path': str(path),
            'start_line': offset,
            'lines_returned': len(selected),
            'content': '\n'.join(selected),
            'truncated': truncated or offset - 1 + limit < len(lines),
            'size': size,
        })

    def atomic_write(self, path: Path, data: bytes, mode: int | None = None,
                     owner: tuple[int, int] | None = None) -> None:
        """Replace `path` atomically, preserving mode and best-effort ownership."""
        path.parent.mkdir(parents=True, exist_ok=True)
        handle, temporary = tempfile.mkstemp(dir=str(path.parent), prefix='.mcp-write-')
        try:
            with os.fdopen(handle, 'wb') as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            if mode is not None:
                os.chmod(temporary, mode)
            if owner is not None:
                try:
                    os.chown(temporary, owner[0], owner[1])
                except OSError:
                    pass
            os.replace(temporary, path)
        except BaseException:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise

    def write(self, args) -> dict:
        content = args.get('content')
        if not isinstance(content, str):
            raise FileError('content must be text')
        data = content.encode('utf-8')
        if len(data) > self.max_write:
            raise FileError(f'content exceeds the {self.max_write} byte limit', 413)
        path = self.resolve(args.get('path'))
        if path.exists() and path.is_dir():
            raise FileError('path is a directory')
        created = not path.exists()
        mode = 0o644 if created else path.stat().st_mode & 0o777
        self.atomic_write(path, data, mode)
        return {'path': str(path), 'bytes': len(data), 'created': created}

    # -- shell ---------------------------------------------------------

    def run(self, args) -> dict:
        if not self.shell:
            raise FileError('Shell access is disabled', 403)
        command = args.get('command')
        if not isinstance(command, str) or not command.strip():
            raise FileError('command is required')
        cwd = self.resolve(args.get('cwd') or '.', must_exist=True)
        if not cwd.is_dir():
            raise FileError('cwd must be a directory')
        timeout = _clamp(args.get('timeout_seconds'), self.default_timeout, 1, self.max_timeout)
        if not self.slots.acquire(blocking=False):
            raise FileError('Too many commands are already running; retry shortly', 429)
        started = time.monotonic()
        try:
            environment = os.environ.copy()
            environment.update({
                'TERM': 'dumb', 'PAGER': 'cat', 'GIT_PAGER': 'cat',
                'GIT_TERMINAL_PROMPT': '0', 'CI': '1',
            })
            with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
                process = subprocess.Popen(
                    ['/bin/bash', '-lc', command],
                    cwd=str(cwd), stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                    env=environment, start_new_session=True,
                )
                timed_out = False
                try:
                    process.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    timed_out = True
                    try:
                        os.killpg(os.getpgid(process.pid), signal.SIGKILL)
                    except OSError:
                        process.kill()
                    process.wait()
                stdout, stdout_cut = _tail(out, self.max_output)
                stderr, stderr_cut = _tail(err, self.max_output)
        finally:
            self.slots.release()
        return self._json({
            'command': command,
            'cwd': str(cwd),
            'exit_code': process.returncode,
            'timed_out': timed_out,
            'duration_ms': int((time.monotonic() - started) * 1000),
            'stdout': stdout,
            'stderr': stderr,
            'stdout_truncated': stdout_cut,
            'stderr_truncated': stderr_cut,
        })
