"""Read and edit files referenced in Agent Hub conversations."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

HARNESS_ROOT = (Path(__file__).resolve().parent / "agent-harness")
if str(HARNESS_ROOT) not in sys.path:
    sys.path.insert(0, str(HARNESS_ROOT))
import harness


MAX_READ_BYTES = 1_500_000
MAX_WRITE_BYTES = 2_000_000
BINARY_SAMPLE_BYTES = 8192
MAX_SEARCH_CANDIDATES = 20
MAX_WALK_ENTRIES = 15_000

SKIP_DIRS = frozenset({
    '.git',
    'node_modules',
    '.next',
    '.venv',
    'venv',
    '__pycache__',
    'target',
    'dist',
    'build',
    '.cache',
    '.turbo',
    '.pytest_cache',
    '.mypy_cache',
})

EXTENSION_LANGUAGES = {
    '.py': 'py',
    '.pyi': 'py',
    '.js': 'js',
    '.mjs': 'js',
    '.cjs': 'js',
    '.ts': 'ts',
    '.mts': 'ts',
    '.cts': 'ts',
    '.jsx': 'jsx',
    '.tsx': 'tsx',
    '.go': 'go',
    '.rs': 'rs',
    '.rb': 'rb',
    '.php': 'php',
    '.java': 'java',
    '.kt': 'kt',
    '.kts': 'kt',
    '.swift': 'swift',
    '.c': 'c',
    '.cc': 'cpp',
    '.cpp': 'cpp',
    '.cxx': 'cpp',
    '.h': 'c',
    '.hpp': 'cpp',
    '.cs': 'cs',
    '.css': 'css',
    '.scss': 'css',
    '.sass': 'css',
    '.less': 'css',
    '.html': 'html',
    '.htm': 'html',
    '.xml': 'xml',
    '.svg': 'xml',
    '.vue': 'html',
    '.svelte': 'html',
    '.astro': 'html',
    '.json': 'json',
    '.jsonc': 'json',
    '.jsonl': 'json',
    '.yaml': 'yaml',
    '.yml': 'yaml',
    '.toml': 'yaml',
    '.ini': 'yaml',
    '.conf': 'yaml',
    '.cfg': 'yaml',
    '.env': 'sh',
    '.sh': 'sh',
    '.bash': 'sh',
    '.zsh': 'sh',
    '.fish': 'sh',
    '.sql': 'sql',
    '.md': 'md',
    '.mdx': 'md',
    '.diff': 'diff',
    '.patch': 'diff',
    '.txt': 'text',
    '.log': 'text',
    '.output': 'text',
    '.service': 'yaml',
    '.timer': 'yaml',
}

FILENAME_LANGUAGES = {
    'Makefile': 'sh',
    'Dockerfile': 'sh',
    'Containerfile': 'sh',
    'Procfile': 'sh',
    '.gitignore': 'sh',
    '.env': 'sh',
}

_FRAGMENT_LINE_RE = re.compile(r'^L(\d+)(?:C\d+)?(?:-L?(\d+)(?:C\d+)?)?$', re.IGNORECASE)
_COLON_LINE_RE = re.compile(r'^(.*?):(\d+)(?::\d+)?(?:-(\d+)(?::\d+)?)?$')
_HASH_LINE_RE = re.compile(r'^(.*?)#L(\d+)(?:C\d+)?(?:-L?(\d+)(?:C\d+)?)?$', re.IGNORECASE)


class FileViewerError(ValueError):
    """Domain error with an HTTP status code and optional metadata."""

    def __init__(self, message: str, status: int = 400, extra: dict[str, Any] | None = None):
        super().__init__(message)
        self.message = message
        self.status = status
        self.extra = extra or {}


def _safe_int(value: str | None) -> int | None:
    if not value:
        return None
    try:
        parsed = int(value)
        return parsed if parsed > 0 else None
    except ValueError:
        return None


def parse_requested_path(raw: str) -> tuple[str, int | None, int | None]:
    """Extract filesystem path string and optional 1-based line range from a reference."""
    if not isinstance(raw, str):
        raise FileViewerError('File path must be a string', 400)
    value = raw.strip()
    if not value:
        raise FileViewerError('File path is required', 400)
    if '\x00' in value:
        raise FileViewerError('Invalid null byte in file path', 400)

    line_start: int | None = None
    line_end: int | None = None

    if value.lower().startswith('file://'):
        parsed = urlparse(value)
        if parsed.netloc and parsed.netloc.lower() != 'localhost':
            # Unc-like or unexpected host; include netloc only if path missing
            path_part = unquote(parsed.path or '')
        else:
            path_part = unquote(parsed.path or '')
        if parsed.fragment:
            frag_match = _FRAGMENT_LINE_RE.match(parsed.fragment.strip())
            if frag_match:
                line_start = _safe_int(frag_match.group(1))
                line_end = _safe_int(frag_match.group(2)) or line_start
        value = path_part
    else:
        hash_match = _HASH_LINE_RE.match(value)
        if hash_match:
            value = hash_match.group(1)
            line_start = _safe_int(hash_match.group(2))
            line_end = _safe_int(hash_match.group(3)) or line_start
        else:
            colon_match = _COLON_LINE_RE.match(value)
            if colon_match and colon_match.group(1):
                value = colon_match.group(1)
                line_start = _safe_int(colon_match.group(2))
                line_end = _safe_int(colon_match.group(3)) or line_start

    value = value.strip()
    if not value:
        raise FileViewerError('File path is required', 400)
    if '\x00' in value:
        raise FileViewerError('Invalid null byte in file path', 400)
    if line_start and line_end and line_end < line_start:
        line_start, line_end = line_end, line_start
    return value, line_start, line_end


def _add_root(roots: list[Path], seen: set[str], raw_dir: object) -> None:
    if not raw_dir or not isinstance(raw_dir, (str, os.PathLike)):
        return
    try:
        resolved = Path(raw_dir).expanduser().resolve(strict=False)
    except OSError:
        return
    if not resolved.is_dir():
        return
    key = str(resolved)
    if key not in seen:
        seen.add(key)
        roots.append(resolved)


def _task_meta_row(task_id: str) -> dict[str, Any]:
    try:
        with harness.db() as db:
            row = db.execute(
                'SELECT session_project_path, parent_task_id, project_id FROM conversation_meta WHERE task_id=?',
                (task_id,),
            ).fetchone()
            return dict(row) if row else {}
    except Exception:
        return {}


def resolve_task_roots(task_id: str | None = None, project_id: str | None = None) -> list[Path]:
    """Return ordered existing candidate workspace root directories for a task/project."""
    roots: list[Path] = []
    seen: set[str] = set()

    task: dict[str, Any] | None = None
    if task_id:
        try:
            task = harness.get_task(task_id)
        except ValueError:
            task = None
        if task:
            meta = _task_meta_row(task_id)
            _add_root(roots, seen, task.get('worktree'))
            _add_root(roots, seen, meta.get('session_project_path'))
            _add_root(roots, seen, task.get('project_path'))
            eff_project_id = project_id or meta.get('project_id') or task.get('project_id')
            if eff_project_id:
                try:
                    proj = harness.get_project(eff_project_id)
                    _add_root(roots, seen, proj.get('path'))
                except ValueError:
                    pass
            parent_id = meta.get('parent_task_id')
            if parent_id and parent_id != task_id:
                try:
                    parent = harness.get_task(parent_id)
                    _add_root(roots, seen, parent.get('worktree'))
                    _add_root(roots, seen, parent.get('project_path'))
                except ValueError:
                    pass

    if project_id and not roots:
        try:
            proj = harness.get_project(project_id)
            _add_root(roots, seen, proj.get('path'))
        except ValueError:
            pass

    return roots


def _find_matching_files(root: Path, rel: str) -> list[Path]:
    """Bounded search inside `root` for tracked/project files matching `rel`."""
    rel_clean = rel.lstrip('./')
    if not rel_clean:
        return []
    want_suffix = ('/' + rel_clean) if '/' in rel_clean else None
    want_name = Path(rel_clean).name

    candidates: list[str] = []
    if (root / '.git').exists():
        try:
            completed = subprocess.run(
                ['git', '--no-optional-locks', '-C', str(root), 'ls-files', '--cached', '--others', '--exclude-standard', '-z'],
                capture_output=True,
                timeout=2.5,
            )
            if completed.returncode == 0:
                candidates = [
                    item.decode('utf-8', 'surrogateescape')
                    for item in completed.stdout.split(b'\0')
                    if item
                ]
        except (OSError, subprocess.TimeoutExpired):
            candidates = []

    if not candidates:
        rg = shutil.which('rg')
        if rg:
            try:
                completed = subprocess.run(
                    [rg, '--files', '--no-config', '--max-filesize', '5M', '--glob', f'**/{want_name}', str(root)],
                    capture_output=True,
                    timeout=2.5,
                    cwd=str(root),
                )
                if completed.returncode in (0, 1):
                    for line in completed.stdout.decode('utf-8', 'replace').splitlines():
                        if not line.strip():
                            continue
                        try:
                            candidates.append(str(Path(line).relative_to(root)))
                        except ValueError:
                            continue
            except (OSError, subprocess.TimeoutExpired):
                candidates = []

    if not candidates:
        visited = 0
        for current, dirs, files in os.walk(root):
            dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
            cur_path = Path(current)
            for fname in files:
                visited += 1
                if visited > MAX_WALK_ENTRIES:
                    break
                if fname == want_name:
                    try:
                        candidates.append(str((cur_path / fname).relative_to(root)))
                    except ValueError:
                        pass
            if visited > MAX_WALK_ENTRIES:
                break

    matched_rel: list[str] = []
    for entry in candidates:
        norm = entry.replace('\\', '/')
        if want_suffix:
            if norm == rel_clean or norm.endswith(want_suffix):
                matched_rel.append(norm)
        elif Path(norm).name == want_name:
            matched_rel.append(norm)

    matched_rel.sort(key=lambda item: (item.count('/'), len(item), item))
    resolved: list[Path] = []
    seen: set[str] = set()
    for item in matched_rel:
        cand = (root / item).resolve(strict=False)
        if not cand.is_relative_to(root):
            continue
        if not cand.is_file():
            continue
        key = str(cand)
        if key not in seen:
            seen.add(key)
            resolved.append(cand)
            if len(resolved) >= MAX_SEARCH_CANDIDATES:
                break
    return resolved


def resolve_file_path(
    raw: str,
    roots: list[Path],
    *,
    allow_basename_search: bool = True,
) -> tuple[Path, list[Path], int | None, int | None]:
    """Resolve `raw` (plus optional line range) into an existing file path."""
    cleaned, line_start, line_end = parse_requested_path(raw)
    expanded = os.path.expanduser(cleaned) if cleaned == '~' or cleaned.startswith('~/') else cleaned
    candidate = Path(expanded)

    if candidate.is_absolute():
        resolved = candidate.resolve(strict=False)
        if resolved.exists():
            return resolved, [resolved], line_start, line_end
        # Fallback: agents sometimes write repo-root paths with a leading slash, e.g. `/src/app.js`.
        if cleaned.startswith('/') and not cleaned.startswith('//') and roots:
            stripped = cleaned.lstrip('/')
            for root in roots:
                alt = (root / stripped).resolve(strict=False)
                if alt.is_relative_to(root) and alt.is_file():
                    return alt, [alt], line_start, line_end
        # Fallback: reaped worktree path `/home/.../agent-worktrees/<project>/<task>/<rel>` -> resolve in active project root.
        parts = candidate.parts
        if 'agent-worktrees' in parts and roots:
            wt_idx = parts.index('agent-worktrees')
            if len(parts) > wt_idx + 3:
                rel_after_wt = Path(*parts[wt_idx + 3:])
                for root in roots:
                    alt = (root / rel_after_wt).resolve(strict=False)
                    if alt.is_relative_to(root) and alt.is_file():
                        return alt, [alt], line_start, line_end
        raise FileViewerError(f'File not found: {cleaned}', 404)

    if not roots:
        raise FileViewerError('No project directory is available to resolve this relative path', 400)

    rel_variants = [cleaned]
    if cleaned.startswith('./'):
        rel_variants.append(cleaned[2:])
    if cleaned.startswith(('a/', 'b/')):
        rel_variants.append(cleaned[2:])

    had_valid_containment = False
    for root in roots:
        for variant in rel_variants:
            target = (root / variant).resolve(strict=False)
            if not target.is_relative_to(root):
                continue
            had_valid_containment = True
            if target.exists():
                return target, [target], line_start, line_end

    if not had_valid_containment:
        raise FileViewerError('Relative file path cannot escape the project directory', 403)

    if allow_basename_search:
        for root in roots:
            matches = _find_matching_files(root, cleaned)
            if matches:
                return matches[0], matches, line_start, line_end

    raise FileViewerError(f'File not found: {cleaned}', 404)


def language_for_path(path: Path) -> str:
    if path.name in FILENAME_LANGUAGES:
        return FILENAME_LANGUAGES[path.name]
    ext = path.suffix.lower()
    if ext in EXTENSION_LANGUAGES:
        return EXTENSION_LANGUAGES[ext]
    if path.name.startswith('.env'):
        return 'sh'
    return 'text'


def display_path_for(target: Path, roots: list[Path]) -> str:
    for root in roots:
        if target.is_relative_to(root):
            try:
                rel = target.relative_to(root)
                return str(rel) if str(rel) else target.name
            except ValueError:
                pass
    return str(target)


def _detect_eol(text: str) -> str:
    crlf = text.count('\r\n')
    if crlf == 0:
        return '\n'
    lf_without_cr = text.replace('\r\n', '').count('\n')
    return '\r\n' if lf_without_cr == 0 else '\n'


def _read_regular_bytes(target: Path, limit: int) -> tuple[bytes, os.stat_result]:
    try:
        st = target.stat()
    except FileNotFoundError as exc:
        raise FileViewerError(f'File not found: {target}', 404) from exc
    except OSError as exc:
        raise FileViewerError(f'Cannot stat file: {exc}', 400) from exc
    if not stat.S_ISREG(st.st_mode):
        raise FileViewerError('Only regular files can be opened in the file viewer', 400)
    try:
        with target.open('rb') as handle:
            data = handle.read(limit + 1)
    except PermissionError as exc:
        raise FileViewerError('Permission denied reading file', 403) from exc
    except OSError as exc:
        raise FileViewerError(f'Failed to read file: {exc}', 500) from exc
    return data, st


def read_file(raw_path: str, task_id: str | None = None, project_id: str | None = None) -> dict[str, Any]:
    """Read a referenced text file safely for display and editing."""
    roots = resolve_task_roots(task_id=task_id, project_id=project_id)
    target, matches, line_start, line_end = resolve_file_path(raw_path, roots, allow_basename_search=True)
    raw, st = _read_regular_bytes(target, MAX_READ_BYTES)

    if b'\x00' in raw[:BINARY_SAMPLE_BYTES]:
        raise FileViewerError('Binary files cannot be opened in the text viewer', 415)

    truncated = len(raw) > MAX_READ_BYTES
    payload_bytes = raw[:MAX_READ_BYTES] if truncated else raw
    sha256_hex = None if truncated else hashlib.sha256(payload_bytes).hexdigest()

    utf8_clean = True
    try:
        content = payload_bytes.decode('utf-8')
    except UnicodeDecodeError:
        utf8_clean = False
        content = payload_bytes.decode('utf-8', 'replace')

    eol = _detect_eol(content)
    writable = os.access(target, os.W_OK)
    read_only_reason: str | None = None
    if truncated:
        read_only_reason = f'File exceeds the {MAX_READ_BYTES // 1000} KB view/edit limit and is opened read-only.'
    elif not utf8_clean:
        read_only_reason = 'File is not valid UTF-8 and is opened read-only to prevent encoding loss.'
    elif not writable:
        read_only_reason = 'File is not writable by the Agent Hub user.'

    editable = not truncated and utf8_clean and writable
    line_count = len(content.splitlines()) if content else 1

    match_entries = [
        {'path': str(m), 'display_path': display_path_for(m, roots)}
        for m in matches
    ] if len(matches) > 1 else []

    return {
        'path': str(target),
        'display_path': display_path_for(target, roots),
        'name': target.name,
        'extension': target.suffix.lstrip('.').lower(),
        'language': language_for_path(target),
        'content': content,
        'sha256': sha256_hex,
        'mtime_ns': st.st_mtime_ns,
        'size': st.st_size,
        'line_count': line_count,
        'truncated': truncated,
        'editable': editable,
        'read_only_reason': read_only_reason,
        'eol': 'crlf' if eol == '\r\n' else 'lf',
        'line_start': line_start,
        'line_end': line_end,
        'matches': match_entries,
    }


def _atomic_write_bytes(path: Path, data: bytes, mode: int) -> None:
    handle, temporary = tempfile.mkstemp(dir=str(path.parent), prefix='.hub-edit-')
    try:
        with os.fdopen(handle, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def write_file(
    raw_path: str,
    content: object,
    task_id: str | None = None,
    project_id: str | None = None,
    expected_sha256: str | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Atomically save edited text back to an existing regular file."""
    if not isinstance(content, str):
        raise FileViewerError('content must be a string', 400)
    if '\x00' in content:
        raise FileViewerError('content cannot contain null bytes', 400)

    roots = resolve_task_roots(task_id=task_id, project_id=project_id)
    target, _, _, _ = resolve_file_path(raw_path, roots, allow_basename_search=False)
    current_raw, st = _read_regular_bytes(target, MAX_WRITE_BYTES)

    if len(current_raw) > MAX_WRITE_BYTES:
        raise FileViewerError(f'Target file exceeds the {MAX_WRITE_BYTES // 1000} KB edit limit', 413)
    if b'\x00' in current_raw[:BINARY_SAMPLE_BYTES]:
        raise FileViewerError('Binary files cannot be edited as text', 415)
    if not os.access(target, os.W_OK):
        raise FileViewerError('Permission denied writing file', 403)

    current_sha = hashlib.sha256(current_raw).hexdigest()
    if expected_sha256 and not force and expected_sha256 != current_sha:
        raise FileViewerError(
            'File changed on disk since you opened it.',
            409,
            extra={'conflict': True, 'current_sha256': current_sha},
        )

    try:
        current_text = current_raw.decode('utf-8')
    except UnicodeDecodeError as exc:
        if not force:
            raise FileViewerError('Cannot overwrite non-UTF-8 file', 415) from exc
        current_text = current_raw.decode('utf-8', 'replace')

    eol = _detect_eol(current_text)
    normalized = content.replace('\r\n', '\n')
    out_text = normalized.replace('\n', '\r\n') if eol == '\r\n' else normalized
    out_bytes = out_text.encode('utf-8')
    if len(out_bytes) > MAX_WRITE_BYTES:
        raise FileViewerError(f'Edited content exceeds the {MAX_WRITE_BYTES // 1000} KB limit', 413)

    mode = stat.S_IMODE(st.st_mode)
    try:
        _atomic_write_bytes(target, out_bytes, mode)
    except PermissionError as exc:
        raise FileViewerError('Permission denied writing file', 403) from exc
    except OSError as exc:
        raise FileViewerError(f'Failed to write file: {exc}', 500) from exc

    new_st = target.stat()
    new_sha = hashlib.sha256(out_bytes).hexdigest()
    return {
        'ok': True,
        'path': str(target),
        'display_path': display_path_for(target, roots),
        'name': target.name,
        'extension': target.suffix.lstrip('.').lower(),
        'language': language_for_path(target),
        'content': out_text,
        'sha256': new_sha,
        'mtime_ns': new_st.st_mtime_ns,
        'size': new_st.st_size,
        'line_count': len(out_text.splitlines()) if out_text else 1,
        'truncated': False,
        'editable': True,
        'read_only_reason': None,
        'eol': 'crlf' if eol == '\r\n' else 'lf',
    }
