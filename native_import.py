"""Native agent transcript discovery, parsing, prompt delivery verification, and event presentation."""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any


def native_title(conv: Any, native_id: str | None) -> str | None:
    """Resolve Codex thread_name from ~/.codex/session_index.jsonl with mtime caching."""
    if not native_id:
        return None
    try:
        stat = conv.NATIVE_INDEX.stat()
        stamp = (str(conv.NATIVE_INDEX), stat.st_mtime_ns, stat.st_size)
        with conv._names_lock:
            if stamp != conv._names_stamp:
                names: dict[str, str] = {}
                with conv.NATIVE_INDEX.open() as handle:
                    for line in handle:
                        try:
                            row = json.loads(line)
                            if isinstance(row.get('id'), str) and isinstance(row.get('thread_name'), str):
                                names[row['id']] = row['thread_name']
                        except (ValueError, AttributeError):
                            continue
                conv._names, conv._names_stamp = names, stamp
            return conv._names.get(native_id)
    except OSError:
        return None


def cmd_project_slug(project: str | Path) -> str:
    """Command Code's directory slug for a cwd (camelCase-split, lowercase)."""
    slug = re.sub(r'([a-z0-9])([A-Z])', r'\1-\2', str(project))
    slug = re.sub(r'([A-Z]+)([A-Z][a-z])', r'\1-\2', slug)
    return re.sub(r'[^a-z0-9]+', '-', slug.lower()).strip('-')


def cmd_transcript_cwd(path: Path) -> str | None:
    """The working directory recorded in a Command Code transcript, if any."""
    try:
        with path.open(encoding='utf-8') as handle:
            row = json.loads(next(handle))
    except (OSError, ValueError, StopIteration):
        return None
    cwd = row.get('cwd') if isinstance(row, dict) else None
    return cwd if isinstance(cwd, str) else None


def cmd_transcript_matches(path: Path, project: str | Path) -> bool:
    """True when a Command Code transcript's recorded cwd matches project."""
    cwd = cmd_transcript_cwd(path)
    if not cwd:
        return False
    try:
        return os.path.realpath(cwd) == os.path.realpath(str(project))
    except OSError:
        return False


def cmd_transcript_elsewhere(native_id: str, project: str | Path | None) -> bool:
    """True when a Command Code native_id belongs to another project's transcript."""
    cmd_dir = Path.home() / '.commandcode/projects'
    if not project or not cmd_dir.is_dir():
        return False
    for p in cmd_dir.glob(f'*/{native_id}.jsonl'):
        if p.name.endswith(('.checkpoints.jsonl', '.prompts.jsonl')):
            continue
        cwd = cmd_transcript_cwd(p)
        if not cwd:
            continue
        try:
            if os.path.realpath(cwd) != os.path.realpath(str(project)):
                return True
        except OSError:
            continue
    return False


def claude_project_slugs(project: str | Path) -> list[str]:
    """Claude Code's project directory names for a cwd."""
    raw = str(project)
    return [name for name in dict.fromkeys((raw.replace('/', '-'), re.sub(r'[/.]', '-', raw))) if name]


def claude_transcript_cwd(path: Path) -> str | None:
    """The working directory recorded in a Claude Code transcript, if any."""
    try:
        with path.open(encoding='utf-8') as handle:
            for index, line in enumerate(handle):
                if index >= 40:
                    break
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and isinstance(row.get('cwd'), str):
                    return row['cwd']
    except OSError:
        pass
    return None


def claude_transcript_matches(path: Path, project: str | Path) -> bool:
    """True when a Claude Code transcript's recorded cwd matches project."""
    cwd = claude_transcript_cwd(path)
    if not cwd:
        return False
    try:
        return os.path.realpath(cwd) == os.path.realpath(str(project))
    except OSError:
        return False


def claude_transcript_elsewhere(conv: Any, native_id: str, project: str | Path | None) -> bool:
    """True when a Claude native_id belongs to another project's transcript."""
    if not project or not conv.CLAUDE_PROJECTS_DIR.is_dir():
        return False
    for p in conv.CLAUDE_PROJECTS_DIR.glob(f'*/{native_id}.jsonl'):
        if not p.is_file():
            continue
        cwd = claude_transcript_cwd(p)
        if not cwd:
            continue
        try:
            if os.path.realpath(cwd) != os.path.realpath(str(project)):
                return True
        except OSError:
            continue
    return False


def native_transcript_elsewhere(conv: Any, agent: str, native_id: str, project: str | Path | None) -> bool:
    if agent == 'cmd':
        return conv.cmd_transcript_elsewhere(native_id, project)
    if agent == 'claude':
        return conv.claude_transcript_elsewhere(native_id, project)
    return False


def native_path(conv: Any, native_id: str | None, project: str | Path | None, agent: str = 'codex') -> str | None:
    """Locate the agent's native transcript file on disk for native_id and project."""
    if not native_id:
        return None
    if agent == 'agy':
        brain_path = Path.home() / '.gemini/antigravity-cli/brain' / native_id / '.system_generated/logs/transcript.jsonl'
        if brain_path.is_file():
            return str(brain_path)
        brain_dir = Path.home() / '.gemini/antigravity-cli/brain'
        if brain_dir.is_dir():
            for p in brain_dir.glob(f'*{native_id}*/**/transcript.jsonl'):
                if p.is_file():
                    return str(p)
        return None
    if agent == 'cmd':
        cmd_dir = Path.home() / '.commandcode/projects'
        if cmd_dir.is_dir():
            if project:
                for name in dict.fromkeys((conv.cmd_project_slug(project), str(project).strip('/').replace('/', '-'))):
                    specific = cmd_dir / name / f'{native_id}.jsonl'
                    if specific.is_file():
                        return str(specific)
                for p in cmd_dir.glob(f'*/{native_id}.jsonl'):
                    if p.is_file() and conv.cmd_transcript_matches(p, project):
                        return str(p)
                return None
            for p in cmd_dir.glob(f'*/{native_id}.jsonl'):
                if p.is_file() and not p.name.endswith(('.checkpoints.jsonl', '.prompts.jsonl')):
                    return str(p)
        return None
    if agent == 'claude':
        claude_dir = conv.CLAUDE_PROJECTS_DIR
        if claude_dir.is_dir():
            if project:
                for name in conv.claude_project_slugs(project):
                    specific = claude_dir / name / f'{native_id}.jsonl'
                    if specific.is_file():
                        return str(specific)
                for p in claude_dir.glob(f'*/{native_id}.jsonl'):
                    if p.is_file() and conv.claude_transcript_matches(p, project):
                        return str(p)
                return None
            for p in claude_dir.glob(f'*/{native_id}.jsonl'):
                if p.is_file():
                    return str(p)
        return None
    fallback = None
    for path in conv.NATIVE_DIR.rglob('*' + native_id + '*.jsonl'):
        try:
            with path.open() as handle:
                row = json.loads(next(handle))
            payload = row.get('payload', {})
            if row.get('type') == 'session_meta' and native_id in {payload.get('session_id'), payload.get('id')}:
                if project and payload.get('cwd') == project:
                    return str(path)
                if fallback is None:
                    fallback = str(path)
        except (OSError, ValueError, StopIteration):
            continue
    return fallback


def is_valid_native_path(path: str | Path | None, native_id: str | None = None) -> bool:
    if not path:
        return False
    path_str = str(path)
    if path_str.endswith(('.checkpoints.jsonl', '.prompts.jsonl')):
        return False
    if native_id and native_id not in path_str:
        return False
    return Path(path_str).is_file()


def resolve_native_path(conv: Any, native_id: str | None, project: str | Path | None, agent: str = 'codex') -> str | None:
    """Resolve native transcript path with a TTL negative cache for missing files."""
    if not native_id:
        return None
    cache_key = (agent, str(native_id), str(project or ''), str(conv.NATIVE_DIR), str(conv.CLAUDE_PROJECTS_DIR))
    now = time.monotonic()
    with conv._terminal_cache_lock:
        missing_at = conv._native_path_missing_cache.get(cache_key)
        if missing_at is not None and now - missing_at < conv.NATIVE_PATH_MISSING_TTL:
            return None
    resolved = conv.native_path(native_id, project, agent=agent)
    with conv._terminal_cache_lock:
        if resolved:
            conv._native_path_missing_cache.pop(cache_key, None)
        else:
            if len(conv._native_path_missing_cache) > 4096:
                conv._native_path_missing_cache.clear()
            conv._native_path_missing_cache[cache_key] = time.monotonic()
    return resolved


def native_call_from_db(db: Any, task_id: str | None, call_id: str | None) -> dict[str, Any] | None:
    for row in db.execute("SELECT text FROM events WHERE task_id=? AND stream='native' ORDER BY id", (task_id,)):
        try:
            message = json.loads(row['text'])
        except (ValueError, TypeError):
            continue
        details = message.get('activity') if isinstance(message, dict) else None
        if isinstance(details, dict) and details.get('phase') == 'call' and details.get('call_id') == call_id:
            raw = message.get('raw')
            if isinstance(raw, dict):
                return raw
    return None


def native_message_text(record: Any) -> str | None:
    payload = record.get('payload') if isinstance(record, dict) else None
    if not isinstance(payload, dict) or payload.get('type') != 'message':
        return None
    content = payload.get('content', [])
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return None
    parts = [part.get('text', '') for part in content if isinstance(part, dict) and isinstance(part.get('text'), str)]
    return '\n'.join(parts)


def claude_message_parts(record: dict[str, Any]) -> tuple[list[str], list[dict[str, Any]], list[dict[str, Any]]]:
    """(texts, tool_uses, tool_results) from a Claude Code transcript or stream record."""
    message = record.get('message') if isinstance(record.get('message'), dict) else {}
    content = message.get('content', record.get('content'))
    texts, tool_uses, tool_results = [], [], []
    if isinstance(content, str):
        texts.append(content)
    elif isinstance(content, list):
        for part in content:
            if isinstance(part, dict):
                ptype = part.get('type')
                if ptype == 'text' and isinstance(part.get('text'), str):
                    texts.append(part['text'])
                elif ptype == 'tool_use':
                    tool_uses.append(part)
                elif ptype == 'tool_result':
                    tool_results.append(part)
            elif isinstance(part, str):
                texts.append(part)
    return texts, tool_uses, tool_results


def native_message(conv: Any, record: Any, task_id: str | None = None, db: Any = None) -> dict[str, Any] | None:
    """Normalize a Codex response_item record into a Hub chat or activity dict."""
    if not isinstance(record, dict) or record.get('type') != 'response_item':
        return None
    payload = record.get('payload', {})
    if not isinstance(payload, dict):
        return None
    if payload.get('type') == 'message' and payload.get('role') in {'user', 'assistant'}:
        text = conv.native_message_text(record)
        if text is None:
            return None
        if payload['role'] == 'user' and (
            text.startswith('# AGENTS.md instructions')
            or text.startswith('<environment_context>')
            or text.startswith('SCX bootstrap: reply exactly SCX_READY.')
            or text.strip() == conv.CAVEMAN_COMMAND
        ):
            return None
        if payload['role'] == 'assistant' and text.strip() == 'SCX_READY':
            return None
        if text.strip():
            message = {'role': payload['role'], 'text': conv.harness.redact(text)}
            phase = payload.get('phase') or record.get('phase')
            if isinstance(phase, str):
                message['phase'] = phase
            return message
    if payload.get('type') in {'function_call', 'custom_tool_call'}:
        if conv.open_question(
            db, task_id,
            payload.get('name') or payload.get('tool') or '',
            conv.json_object(payload.get('arguments', payload.get('input', {}))),
            payload.get('call_id') or payload.get('id'),
        ):
            return None
        normalized = conv.activity.normalize(record)
        if normalized:
            call_id = normalized.get('activity', {}).get('call_id')
            if call_id:
                key = (task_id, call_id)
                conv._native_calls[key] = record
                while len(conv._native_calls) > conv.NATIVE_CALL_CACHE_LIMIT:
                    conv._native_calls.pop(next(iter(conv._native_calls)))
            return normalized
    if payload.get('type') in {'function_call_output', 'custom_tool_call_output'}:
        answered = conv.close_question(
            db, task_id, payload.get('call_id') or payload.get('id'), record, payload.get('output', payload.get('result', '')),
        )
        if answered:
            return answered
    normalized = conv.activity.normalize(record)
    if normalized:
        call_id = normalized.get('activity', {}).get('call_id')
        key = (task_id, call_id) if call_id else None
        call = conv._native_calls.pop(key, None) if key else None
        if call is None and call_id and db is not None:
            call = native_call_from_db(db, task_id, call_id)
        return conv.activity.normalize(record, call=call) if call else normalized
    return None


def native_history_path(conv: Any, task: dict[str, Any]) -> str | None:
    agent = task.get('agent') or 'codex'
    if agent not in conv.TERMINAL_AGENTS:
        return None
    native_id = task.get('native_session_id')
    with conv.harness.db() as db:
        meta = db.execute('SELECT native_path FROM conversation_meta WHERE task_id=?', (task['id'],)).fetchone()
    saved = meta['native_path'] if meta else None
    if conv.is_valid_native_path(saved, native_id):
        return saved
    resolved = conv.resolve_native_path(native_id, task.get('worktree') or conv.session_project_path(task), agent=agent)
    if resolved and conv.is_valid_native_path(resolved, native_id):
        with conv.harness.db() as db:
            db.execute('UPDATE conversation_meta SET native_path=?,native_offset=0,import_error=NULL WHERE task_id=?', (resolved, task['id']))
        return resolved
    return saved or resolved


def native_prompt_delivered(conv: Any, task: dict[str, Any], prompt: str, offset: int = 0) -> bool:
    """Confirm prompt receipt in native JSONL transcripts after byte offset."""
    path = conv.native_history_path(task)
    if not path:
        return False
    agent = task.get('agent') or 'codex'
    try:
        with Path(path).open('rb') as handle:
            if Path(path).stat().st_size < offset:
                return False
            handle.seek(offset)
            for line in handle:
                if not line.endswith(b'\n'):
                    break
                try:
                    record = json.loads(line)
                except (ValueError, TypeError):
                    continue
                if agent == 'agy':
                    if record.get('type') == 'USER_INPUT':
                        c = record.get('content') or ''
                        m = re.search(r'<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>', c, re.DOTALL)
                        text = m.group(1).strip() if m else c.strip()
                        if text == prompt.strip():
                            return True
                elif agent == 'cmd':
                    role = record.get('role') or record.get('author')
                    content = record.get('content') or record.get('text')
                    if role == 'user' and str(content).strip() == prompt.strip():
                        return True
                elif agent == 'claude':
                    if record.get('type') == 'user':
                        texts, _, _ = conv.claude_message_parts(record)
                        if prompt.strip() in {text.strip() for text in texts if text.strip()}:
                            return True
                else:
                    payload = record.get('payload') if isinstance(record, dict) else None
                    if (
                        isinstance(payload, dict)
                        and payload.get('type') == 'message'
                        and payload.get('role') == 'user'
                        and conv.native_message_text(record) == prompt
                    ):
                        return True
    except OSError:
        return False
    return False


def native_history_size(conv: Any, task: dict[str, Any]) -> int:
    path = conv.native_history_path(task)
    try:
        return Path(path).stat().st_size if path else 0
    except OSError:
        return 0


def wait_for_prompt_delivery(conv: Any, task: dict[str, Any], prompt: str, offset: int = 0, timeout: float | None = None) -> bool:
    timeout = conv.SCX_DELIVERY_TIMEOUT if timeout is None else timeout
    deadline = time.monotonic() + timeout
    while True:
        if conv.native_prompt_delivered(task, prompt, offset):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)
