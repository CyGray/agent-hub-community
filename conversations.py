"""Conversation metadata and a read-only bridge to named terminal histories."""
from __future__ import annotations

import concurrent.futures
import datetime as dt
import fcntl
import gzip
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
import unicodedata
from contextlib import contextmanager, nullcontext
from pathlib import Path

import activity
import harness
import hub_logger
import hub_notify
import hub_prompts
import interactive
import performance
import session_namer
import model_catalog
import native_import
import tmux_bridge

_conv = lambda: sys.modules[__name__]

logger = hub_logger.get_logger("conversations")

SCX_DIR = Path.home() / '.local/state/scx'
SAGY_DIR = Path.home() / '.local/state/sagy'
SAG_DIR = Path.home() / '.local/state/sag'
SCMD_DIR = Path.home() / '.local/state/scmd'
SCC_DIR = Path.home() / '.local/state/scc'
SCLAUDE_DIR = Path.home() / '.local/state/sclaude'
PROJECTS_DIR = Path.home() / 'projects'
SCX_BIN = (Path(__file__).resolve().parent / 'bin' / 'scx')
SAG_BIN = (Path(__file__).resolve().parent / 'bin' / 'sag')
SCC_BIN = (Path(__file__).resolve().parent / 'bin' / 'scc')
SCLAUDE_BIN = (Path(__file__).resolve().parent / 'bin' / 'sclaude')
CLAUDE_PROJECTS_DIR = Path.home() / '.claude' / 'projects'
NATIVE_DIR = Path.home() / '.codex/sessions'
NATIVE_INDEX = Path.home() / '.codex/session_index.jsonl'
SCX_NAME_PATTERN = r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}'
SCX_START_TIMEOUT = 120
SCX_DELIVERY_TIMEOUT = 10
SCX_ARCHIVE_RETENTION = dt.timedelta(days=7)
TERMINAL_KEEPALIVE_WINDOW = dt.timedelta(seconds=90)
CHECKPOINT_QUIET_PERIOD = dt.timedelta(minutes=5)
CHECKPOINT_MAX_TEXT = 12000
SEARCH_INDEX_BATCH_SIZE = 500
SCX_TUI_READY_MARKER = 'Ask Codex to do anything'
CAVEMAN_COMMAND = '/caveman'
CAVEMAN_UNSUPPORTED_DIAGNOSTIC = 'Unrecognized command \'/caveman\'. Type "/" for a list of supported commands.'
CAVEMAN_COMPOSER_RE = re.compile(r'^\s*[›❯]\s*/caveman\s*$')
TERMINAL_AGENTS = ('codex', 'agy', 'cmd', 'claude')
TERMINAL_RUNNERS = {'codex': 'scx', 'agy': 'sag', 'cmd': 'scc', 'claude': 'sclaude'}
# Agents the Hub can hand its own question tool to. Command Code takes it through a
# mod (add tool + block native); Antigravity and Claude Code take it through a global
# MCP server plus a PreToolUse hook (neither has a mod system). All are gated on the
# Hub env set here.
HUB_PROMPT_AGENTS = frozenset({'cmd', 'agy', 'claude'})
HUB_PROMPT_TRANSPORT = 'hub'
NATIVE_CALL_CACHE_LIMIT = 512
class _TrackedRLock:
    """Reentrant lock tracking current thread ownership for lock-hygiene checks."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._state_lock = threading.Lock()
        self._owner: int | None = None
        self._depth = 0

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        ok = self._lock.acquire(blocking) if timeout < 0 else self._lock.acquire(blocking, timeout)
        if ok:
            tid = threading.get_ident()
            with self._state_lock:
                if self._owner == tid:
                    self._depth += 1
                else:
                    self._owner = tid
                    self._depth = 1
        return ok

    def release(self) -> None:
        tid = threading.get_ident()
        with self._state_lock:
            if self._owner != tid or self._depth <= 0:
                raise RuntimeError("cannot release un-acquired lock")
            if self._depth == 1:
                self._owner = None
                self._depth = 0
            else:
                self._depth -= 1
        self._lock.release()

    def held_by_current_thread(self) -> bool:
        tid = threading.get_ident()
        with self._state_lock:
            return self._owner == tid and self._depth > 0

    def __enter__(self) -> "_TrackedRLock":
        self.acquire()
        return self

    def __exit__(self, *_args: object) -> bool:
        self.release()
        return False


LOCK = _TrackedRLock()
_names_lock = threading.Lock()
_models_lock = threading.Lock()
_names_stamp = None
_names = {}
_native_calls = {}
_keepalive_seen = {}
_queue_wakeup = threading.Event()
QUEUE_DISPATCH_FALLBACK_SECONDS = 2.0
CHECKPOINT_SWEEP_INTERVAL = 30.0
CHECKPOINT_SWEEP_BATCH = 20
_checkpoint_checked_events = {}
_answer_cursor_cache = {}
_answer_cursor_lock = threading.Lock()
AUTO_NAME_SYNC_WAIT = 1.5
# create requests may ask the lightweight namer instead of supplying a name.
AUTO_SESSION_NAME = 'auto'
# Tasks whose agent-side naming is still in flight; their terminal record is
# written once with the decided name rather than twice with a placeholder.
_naming_pending = set()
_naming_pending_lock = threading.Lock()
EXTERNAL_PROJECT_ID = 'external'
HIDDEN_PROJECT_IDS = frozenset({'harness-test'})
EXTERNAL_PROJECT = {
    'id': EXTERNAL_PROJECT_ID,
    'name': 'External',
    'path': None,
    'default_branch': None,
    'created_at': None,
    'external': True,
}
MODEL_CACHE_PATH = Path.home() / '.codex/models_cache.json'
CMD_MODEL_CACHE_DIR = Path.home() / '.commandcode/cache/model-catalog/v1'
MODEL_CACHE_TTL = 300
MODEL_FALLBACKS = {
    'codex': (
        ('gpt-6.1-sol', 'GPT-6.1 Sol (Recommended)'),
        ('gpt-6-astra', 'GPT-6 Astra'),
        ('gpt-6-sol', 'GPT-6 Sol'),
        ('gpt-6-luna', 'GPT-6 Luna'),
        ('gpt-5.6-sol', 'GPT-5.6 Sol'),
        ('gpt-5.6-terra', 'GPT-5.6 Terra'),
        ('gpt-5.6-luna', 'GPT-5.6 Luna'),
    ),
    'agy': (
        ('gemini-3.8-flash-high', 'Gemini 3.8 Flash (High)'),
        ('gemini-3.7-flash-high', 'Gemini 3.7 Flash (High)'),
        ('claude-sonnet-4-6', 'Claude Sonnet 4.6 (Thinking)'),
        ('claude-opus-4-6-thinking', 'Claude Opus 4.6 (Thinking)'),
        ('gpt-oss-120b-medium', 'GPT-OSS 120B (Medium)'),
    ),
    'cmd': (
        ('claude-sonnet-5-5', 'Claude Sonnet 5.5 (Recommended)'),
        ('claude-sonnet-5', 'Claude Sonnet 5'),
        ('claude-sonnet-4-6', 'Claude Sonnet 4.6'),
        ('claude-opus-5-5', 'Claude Opus 5.5'),
        ('claude-haiku-4-5', 'Claude Haiku 4.5'),
        ('gpt-6-astra', 'GPT-6 Astra'),
        ('gpt-6.1-sol', 'GPT-6.1 Sol'),
        ('gpt-6-sol', 'GPT-6 Sol'),
        ('gpt-5.6-sol', 'GPT-5.6 Sol'),
        ('gpt-5.5', 'GPT-5.5'),
    ),
    # Claude Code resolves aliases to the latest model of each family; it exposes no
    # machine-readable catalog, so these aliases are the catalog.
    'claude': (
        ('opus', 'Opus (Latest)'),
        ('sonnet', 'Sonnet (Latest)'),
        ('haiku', 'Haiku (Latest)'),
        ('fable', 'Fable (Latest)'),
    ),
}
_models_stamp = 0
_models = None
_queue_thread = None


def _format_cmd_model_label(model_id: str, desc: str) -> str:
    return model_catalog.format_cmd_model_label(model_id, desc)


def model_options():
    return model_catalog.model_options(_conv())

def redacted_json_value(value):
    if isinstance(value, str):
        return harness.redact(value)
    if isinstance(value, list):
        return [redacted_json_value(item) for item in value]
    if isinstance(value, dict):
        return {key: redacted_json_value(item) for key, item in value.items()}
    return value


def clean_summary(text: object, limit: int = 280) -> str:
    if not text:
        return ''
    cleaned = str(text)
    cleaned = re.sub(r'<PROJECT_RADAR>[\s\S]*?</PROJECT_RADAR>', '', cleaned)
    cleaned = re.sub(r'<task-notification>[\s\S]*?</task-notification>', '', cleaned)
    cleaned = re.sub(r'<subagent_notification>[\s\S]*?</subagent_notification>', '', cleaned)
    cleaned = re.sub(r'```[\s\S]*?```', ' ', cleaned)
    cleaned = re.sub(r'`([^`]+)`', r'\1', cleaned)
    cleaned = re.sub(r'!\[([^\]]*)\]\([^)]+\)', r'\1', cleaned)
    cleaned = re.sub(r'\[([^\]]+)\]\([^)]+\)', r'\1', cleaned)
    cleaned = re.sub(r'^#{1,6}\s+', '', cleaned, flags=re.M)
    cleaned = re.sub(r'[*_]{1,3}([^*_]+)[*_]{1,3}', r'\1', cleaned)
    cleaned = re.sub(r'^>\s+', '', cleaned, flags=re.M)
    cleaned = re.sub(r'^[\s*+-]+\s+', '', cleaned, flags=re.M)
    cleaned = re.sub(r'\s+', ' ', cleaned).strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[:limit - 1].rstrip() + '…'


def extract_question_info(args: object) -> dict | None:
    if not isinstance(args, dict):
        return None
    raw = args.get('questions') or args.get('question')
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            return {'question': raw, 'options': [], 'is_multi_select': False}
    if isinstance(raw, list) and raw:
        item = raw[0]
        if isinstance(item, dict):
            return {
                'question': item.get('question') or '',
                'options': item.get('options') or [],
                'is_multi_select': bool(item.get('is_multi_select', False)),
            }
        return {'question': str(item), 'options': [], 'is_multi_select': False}
    if isinstance(raw, dict):
        return {
            'question': raw.get('question') or '',
            'options': raw.get('options') or [],
            'is_multi_select': bool(raw.get('is_multi_select', False)),
        }
    return None


def init():
    harness.init_db()
    with harness.db() as db:
        db.executescript('''
            CREATE TABLE IF NOT EXISTS conversation_meta (
                task_id TEXT PRIMARY KEY REFERENCES tasks(id), title TEXT,
                archived_at TEXT, scx_name TEXT, native_path TEXT,
                native_offset INTEGER NOT NULL DEFAULT 0, import_error TEXT,
                native_activity TEXT, last_activity_at TEXT, project_id TEXT, session_project_path TEXT,
                checkpoint_text TEXT, checkpoint_at TEXT, checkpoint_source_id INTEGER, checkpoint_source TEXT,
                caveman_defaulted INTEGER NOT NULL DEFAULT 0, caveman_unavailable INTEGER NOT NULL DEFAULT 0,
                pending_prompt TEXT, dismissed_prompt TEXT
            );
            CREATE TABLE IF NOT EXISTS conversation_requests (
                id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, task_id TEXT,
                status TEXT NOT NULL DEFAULT 'pending', prompt TEXT, kind TEXT,
                native_offset INTEGER, created_at TEXT, delivered_at TEXT, error TEXT
            );
            CREATE TABLE IF NOT EXISTS conversation_queue (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                request_id TEXT NOT NULL UNIQUE,
                prompt TEXT NOT NULL,
                kind TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'queued',
                created_at TEXT NOT NULL,
                queue_order INTEGER,
                delivered_at TEXT,
                error TEXT
            );
            CREATE INDEX IF NOT EXISTS conversation_queue_status_id ON conversation_queue(status, id);
            CREATE TABLE IF NOT EXISTS project_branch_prefs (
                project_id TEXT PRIMARY KEY REFERENCES projects(id) ON DELETE CASCADE,
                mode TEXT NOT NULL DEFAULT 'worktree',
                custom_branch TEXT,
                updated_at TEXT NOT NULL
            );
        ''')
        meta_columns = {row['name'] for row in db.execute('PRAGMA table_info(conversation_meta)')}
        for column, definition in (
            ('native_activity', 'TEXT'), ('last_activity_at', 'TEXT'), ('project_id', 'TEXT'), ('session_project_path', 'TEXT'),
            ('checkpoint_text', 'TEXT'), ('checkpoint_at', 'TEXT'), ('checkpoint_source_id', 'INTEGER'), ('checkpoint_source', 'TEXT'),
            ('caveman_defaulted', 'INTEGER NOT NULL DEFAULT 0'), ('caveman_unavailable', 'INTEGER NOT NULL DEFAULT 0'),
            ('pending_prompt', 'TEXT'),
            ('attention_reason', 'TEXT'), ('last_summary', 'TEXT'), ('session_name', 'TEXT'),
            ('agent_done_at', 'TEXT'), ('agent_done_summary', 'TEXT'),
            ('last_turn_settings', 'TEXT'), ('reviewed_completion_stamp', 'TEXT'), ('pending_settings', 'TEXT'), ('settings_error', 'TEXT'),
            ('resolved_error', 'TEXT'), ('dismissed_prompt', 'TEXT'),
            ('parent_task_id', 'TEXT'), ('spawn_role', 'TEXT'), ('spawn_kind', 'TEXT'),
            ('spawn_depth', 'INTEGER NOT NULL DEFAULT 0'), ('spawn_origin', 'TEXT'), ('spawn_settings', 'TEXT'),
        ):
            if column not in meta_columns:
                db.execute(f'ALTER TABLE conversation_meta ADD COLUMN {column} {definition}')
        db.execute('CREATE INDEX IF NOT EXISTS conversation_meta_parent ON conversation_meta(parent_task_id)')
        request_columns = {row['name'] for row in db.execute('PRAGMA table_info(conversation_requests)')}
        for column, definition in (
            ('status', "TEXT NOT NULL DEFAULT 'pending'"),
            ('prompt', 'TEXT'),
            ('kind', 'TEXT'),
            ('native_offset', 'INTEGER'),
            ('created_at', 'TEXT'),
            ('delivered_at', 'TEXT'),
            ('error', 'TEXT'),
            ('session_name', 'TEXT'),
        ):
            if column not in request_columns:
                db.execute(f'ALTER TABLE conversation_requests ADD COLUMN {column} {definition}')
        # Explicit ordering is what makes a queued turn movable. Rows written before this
        # column existed are numbered by their insertion id, so a later insert (max+1) still
        # lands behind every one of them instead of jumping the queue.
        queue_columns = {row['name'] for row in db.execute('PRAGMA table_info(conversation_queue)')}
        if 'queue_order' not in queue_columns:
            db.execute('ALTER TABLE conversation_queue ADD COLUMN queue_order INTEGER')
        db.execute('UPDATE conversation_queue SET queue_order=id WHERE queue_order IS NULL')
        db.execute('CREATE INDEX IF NOT EXISTS conversation_queue_task_order ON conversation_queue(task_id, queue_order)')
        # Interrupted delivery is ambiguous: it may have reached the agent, so only an
        # explicitly confirmed retry may send it again.
        db.execute(
            "UPDATE conversation_queue SET status='uncertain',delivered_at=?,"
            "error='Delivery was interrupted by a service restart; resend if the agent never received it.' "
            "WHERE status='dispatching'",
            (harness.now(),),
        )
        # Older releases stored this same restart state as an ordinary failed row.
        db.execute(
            "UPDATE conversation_queue SET status='uncertain' "
            "WHERE status='failed' AND error='Delivery was interrupted by a service restart; resend if the agent never received it.'"
        )
        db.execute('CREATE TABLE IF NOT EXISTS conversation_search_schema (version INTEGER PRIMARY KEY)')
    _ensure_search_index()


_SEARCH_TRIGGERS = (
    'conversation_events_fts_insert', 'conversation_events_fts_delete', 'conversation_events_fts_update',
    'conversation_checkpoints_fts_insert', 'conversation_checkpoints_fts_delete', 'conversation_checkpoints_fts_update',
)


def _search_fts_supported(db):
    version = tuple(int(part) for part in db.execute('SELECT sqlite_version()').fetchone()[0].split('.'))
    if version < (3, 43, 0):
        raise RuntimeError('Conversation search requires SQLite 3.43.0 or newer (FTS5 contentless-delete support)')
    try:
        db.execute("CREATE VIRTUAL TABLE temp.__agent_hub_fts_probe USING fts5(text, content='', contentless_delete=1)")
        db.execute('DROP TABLE temp.__agent_hub_fts_probe')
    except Exception as exc:
        raise RuntimeError('Conversation search requires SQLite FTS5 contentless-delete support') from exc


def _ensure_search_index():
    """Install the derived FTS indexes, then backfill them in restartable batches."""
    with harness.db() as db:
        _search_fts_supported(db)
        db.execute('BEGIN IMMEDIATE')
        versions = [row[0] for row in db.execute('SELECT version FROM conversation_search_schema')]
        if versions and max(versions) > 2:
            raise RuntimeError(f'Conversation search schema {max(versions)} is newer than this Hub')
        columns = {row['name'] for row in db.execute('PRAGMA table_info(conversation_search_schema)')}
        state_columns_present = {
            'event_cursor', 'event_max_id', 'checkpoint_cursor', 'checkpoint_max_rowid',
        }.issubset(columns)
        for name, definition in (
            ('event_cursor', 'INTEGER NOT NULL DEFAULT 0'),
            ('event_max_id', 'INTEGER NOT NULL DEFAULT 0'),
            ('checkpoint_cursor', 'INTEGER NOT NULL DEFAULT 0'),
            ('checkpoint_max_rowid', 'INTEGER NOT NULL DEFAULT 0'),
        ):
            if name not in columns:
                db.execute(f'ALTER TABLE conversation_search_schema ADD COLUMN {name} {definition}')
        objects = {row['name']: row['sql'] or '' for row in db.execute(
            "SELECT name,sql FROM sqlite_master WHERE type='table' AND name IN ('conversation_events_fts','conversation_checkpoints_fts')"
        )}
        triggers = {row[0] for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger' AND name IN (" + ','.join('?' for _ in _SEARCH_TRIGGERS) + ')',
            _SEARCH_TRIGGERS,
        )}
        current = bool(versions == [2] and state_columns_present and len(objects) == 2
                       and all('contentless_delete=1' in sql.replace(' ', '').lower() for sql in objects.values())
                       and triggers == set(_SEARCH_TRIGGERS))
        if not current:
            # Only the derived indexes are replaced. Source events and checkpoints remain intact.
            for trigger in _SEARCH_TRIGGERS:
                db.execute(f'DROP TRIGGER IF EXISTS {trigger}')
            db.execute('DROP TABLE IF EXISTS conversation_events_fts')
            db.execute('DROP TABLE IF EXISTS conversation_checkpoints_fts')
            db.execute("CREATE VIRTUAL TABLE conversation_events_fts USING fts5(text, content='', contentless_delete=1, tokenize='unicode61 remove_diacritics 2')")
            db.execute("CREATE VIRTUAL TABLE conversation_checkpoints_fts USING fts5(checkpoint_text, content='', contentless_delete=1, tokenize='unicode61 remove_diacritics 2')")
            db.execute('''CREATE TRIGGER conversation_events_fts_insert AFTER INSERT ON events BEGIN
                INSERT OR REPLACE INTO conversation_events_fts(rowid,text) VALUES (new.id,new.text); END''')
            db.execute('''CREATE TRIGGER conversation_events_fts_delete AFTER DELETE ON events BEGIN
                DELETE FROM conversation_events_fts WHERE rowid=old.id; END''')
            db.execute('''CREATE TRIGGER conversation_events_fts_update AFTER UPDATE OF text ON events BEGIN
                DELETE FROM conversation_events_fts WHERE rowid=old.id;
                INSERT OR REPLACE INTO conversation_events_fts(rowid,text) VALUES (new.id,new.text); END''')
            db.execute('''CREATE TRIGGER conversation_checkpoints_fts_insert AFTER INSERT ON conversation_meta
                WHEN new.checkpoint_text IS NOT NULL BEGIN
                INSERT OR REPLACE INTO conversation_checkpoints_fts(rowid,checkpoint_text) VALUES (new.rowid,new.checkpoint_text); END''')
            db.execute('''CREATE TRIGGER conversation_checkpoints_fts_delete AFTER DELETE ON conversation_meta
                WHEN old.checkpoint_text IS NOT NULL BEGIN
                DELETE FROM conversation_checkpoints_fts WHERE rowid=old.rowid; END''')
            db.execute('''CREATE TRIGGER conversation_checkpoints_fts_update AFTER UPDATE OF checkpoint_text ON conversation_meta BEGIN
                DELETE FROM conversation_checkpoints_fts WHERE rowid=old.rowid;
                INSERT OR REPLACE INTO conversation_checkpoints_fts(rowid,checkpoint_text)
                    SELECT new.rowid,new.checkpoint_text WHERE new.checkpoint_text IS NOT NULL; END''')
            event_max = db.execute('SELECT COALESCE(MAX(id),0) FROM events').fetchone()[0]
            checkpoint_max = db.execute('SELECT COALESCE(MAX(rowid),0) FROM conversation_meta').fetchone()[0]
            db.execute('DELETE FROM conversation_search_schema')
            db.execute('''INSERT INTO conversation_search_schema
                (version,event_cursor,event_max_id,checkpoint_cursor,checkpoint_max_rowid)
                VALUES (2,0,?,0,?)''', (event_max, checkpoint_max))

    for table, cursor_column, max_column, source_query, fts_table, fts_column in (
        ('events', 'event_cursor', 'event_max_id',
         'SELECT id AS rowid,text FROM events WHERE id>? AND id<=? ORDER BY id LIMIT ?',
         'conversation_events_fts', 'text'),
        ('conversation_meta', 'checkpoint_cursor', 'checkpoint_max_rowid',
         'SELECT rowid,checkpoint_text AS text FROM conversation_meta WHERE rowid>? AND rowid<=? AND checkpoint_text IS NOT NULL ORDER BY rowid LIMIT ?',
         'conversation_checkpoints_fts', 'checkpoint_text'),
    ):
        while True:
            with harness.db() as db:
                db.execute('BEGIN IMMEDIATE')
                state = db.execute(
                    f'SELECT {cursor_column},{max_column} FROM conversation_search_schema WHERE version=2'
                ).fetchone()
                if state is None:
                    raise RuntimeError('Conversation search migration state disappeared')
                cursor, maximum = state[0], state[1]
                if cursor >= maximum:
                    break
                rows = db.execute(source_query, (cursor, maximum, SEARCH_INDEX_BATCH_SIZE)).fetchall()
                if rows:
                    db.executemany(
                        f'INSERT OR REPLACE INTO {fts_table}(rowid,{fts_column}) VALUES (?,?)',
                        [(row['rowid'], row['text']) for row in rows],
                    )
                    next_cursor = rows[-1]['rowid']
                else:
                    next_cursor = maximum
                db.execute(
                    f'UPDATE conversation_search_schema SET {cursor_column}=? WHERE version=2',
                    (next_cursor,),
                )


def native_title(native_id):
    return native_import.native_title(_conv(), native_id)

def title(text):
    clean = re.sub(r'<PROJECT_RADAR>[\s\S]*?</PROJECT_RADAR>', '', str(text or '')).strip()
    clean = re.sub(r'<task-notification>[\s\S]*?</task-notification>', '', clean).strip()
    return (' '.join((clean or str(text or '')).split()) or 'New conversation')[:120]


def sanitize_record_model(data, path=None):
    model = data.get('model')
    if model is None:
        return None
    if not isinstance(model, str):
        data['model'] = None
        return None
    model_str = model.strip()
    if not model_str:
        data['model'] = None
        return None
    if '\t' in model_str or ' ' in model_str:
        parts = re.split(r'[\t\s]+', model_str)
        if parts:
            clean = parts[0]
            if len(parts) > 1 and not data.get('worktree') and Path(parts[1]).is_absolute():
                data['worktree'] = parts[1]
            if re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:/-]{0,119}', clean):
                data['model'] = clean
            else:
                data['model'] = None
            if path and Path(path).is_file():
                try:
                    tmp = Path(path).with_name(f'.{Path(path).name}.{os.getpid()}.tmp')
                    tmp.write_text(json.dumps(data, indent=2) + '\n', encoding='utf-8')
                    tmp.chmod(0o600)
                    tmp.replace(path)
                except OSError:
                    pass
            return data['model']
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:/-]{0,119}', model_str):
        data['model'] = None
        return None
    data['model'] = model_str
    return model_str


def scx_records():
    for path in SCX_DIR.glob('*.json'):
        try:
            data = json.loads(path.read_text())
            name, native_id = data['name'], data['codex_session_id']
            if any(not isinstance(data.get(key), str) for key in ('project', 'codex_display_name', 'created_at', 'last_resumed_at', 'mode')):
                continue
            if (not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}', name)
                    or data['tmux_session'] != name or path.stem != name
                    or not isinstance(native_id, str) or not re.fullmatch(r'[a-fA-F0-9-]{36}', native_id)
                    or data['mode'] not in {'read-only', 'safe', 'yolo'} or not Path(data['project']).is_absolute()):
                continue
            sanitize_record_model(data, path)
            dt.datetime.fromisoformat(data['created_at'].replace('Z', '+00:00'))
            yield data
        except (OSError, ValueError, KeyError, TypeError):
            continue


def terminal_state_dirs(agent):
    if agent == 'codex':
        return [SCX_DIR]
    if agent == 'agy':
        return [SAGY_DIR, SAG_DIR]
    if agent == 'cmd':
        return [SCMD_DIR, SCC_DIR]
    if agent == 'claude':
        return [SCLAUDE_DIR]
    return []


def terminal_state_dir(agent):
    return {'codex': SCX_DIR, 'agy': SAGY_DIR, 'cmd': SCMD_DIR, 'claude': SCLAUDE_DIR}[agent]


def terminal_binary(agent):
    return {'codex': SCX_BIN, 'agy': SAG_BIN, 'cmd': SCC_BIN, 'claude': SCLAUDE_BIN}[agent]


def terminal_record_data(agent, data, path):
    if agent == 'codex':
        native_id = data.get('codex_session_id')
        display_name = data.get('codex_display_name')
    else:
        native_id = data.get('native_session_id') or data.get('conversation_id' if agent == 'agy' else 'session_id')
        display_name = data.get('display_name') or data.get('name')
    if (data.get('agent', agent) != agent or not isinstance(data.get('name'), str)
            or path.stem != data['name'] or data.get('tmux_session') != data['name']
            or not isinstance(native_id, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,159}', native_id)
            or any(not isinstance(data.get(key), str) for key in ('project', 'created_at', 'last_resumed_at', 'mode'))
            or not re.fullmatch(SCX_NAME_PATTERN, data['name'])
            or data['mode'] not in {'read-only', 'safe', 'yolo'} or not Path(data['project']).is_absolute()
            or not isinstance(display_name, str)):
        return None
    sanitize_record_model(data, path)
    if agent == 'codex':
        try:
            data = data | {
                'reasoning_effort': harness.normalize_reasoning_effort(data.get('reasoning_effort')),
                'service_tier': harness.normalize_service_tier(data.get('service_tier')),
            }
        except ValueError:
            return None
    try:
        dt.datetime.fromisoformat(data['created_at'].replace('Z', '+00:00'))
        dt.datetime.fromisoformat(data['last_resumed_at'].replace('Z', '+00:00'))
    except (TypeError, ValueError):
        return None
    normalized = dict(data)
    normalized.update(
        agent=agent,
        runner=TERMINAL_RUNNERS[agent],
        native_session_id=native_id,
        display_name=display_name,
        state_path=str(path),
    )
    return normalized


def terminal_records(agent=None):
    agents = (agent,) if agent else TERMINAL_AGENTS
    for current in agents:
        if current not in TERMINAL_AGENTS:
            raise ValueError('Unsupported terminal agent')
        if current == 'codex':
            for data in scx_records():
                record = terminal_record_data(current, data, SCX_DIR / (data['name'] + '.json'))
                if record:
                    yield record
            continue
        seen = set()
        for directory in terminal_state_dirs(current):
            if not directory.is_dir():
                continue
            for path in sorted(directory.glob('*.json')):
                if path.stem in seen:
                    continue
                try:
                    data = json.loads(path.read_text())
                    record = terminal_record_data(current, data, path)
                except (OSError, ValueError, TypeError):
                    continue
                if record:
                    seen.add(path.stem)
                    yield record


# Named-session reads happen several times a second for every conversation the UI is
# showing (the listing poll plus one stream per open thread), so one short-lived
# snapshot is shared instead of re-reading every state file and shelling out to tmux
# on each call. Writers (discover) invalidate it.
TERMINAL_CACHE_TTL = 0.5
# The /proc ownership scan is the single most expensive call on the read path (it walks
# every pid's cmdline, exe link and fds). Display reads tolerate a slightly longer window
# than the tmux snapshot; lifecycle/verification paths pass fresh=True and never cache.
NATIVE_PROCESS_TTL = 2.0
NATIVE_PATH_MISSING_TTL = 300.0
_terminal_records_cache = {}
_tmux_panes_cache = {}
_pane_lines_cache = {}
_native_processes_cache = {}
_native_path_missing_cache = {}
# One `tmux list-panes -a` answers every session at once, so a listing pass that asks about
# ~140 conversations forks tmux once instead of once per conversation.
_tmux_all_cache = {'at': 0.0, 'panes': {}, 'ok': True}
_terminal_cache_lock = threading.Lock()


def clear_native_path_missing_cache():
    with _terminal_cache_lock:
        _native_path_missing_cache.clear()


def _invalidate_short_terminal_caches():
    with _terminal_cache_lock:
        _terminal_records_cache.clear()
        _tmux_panes_cache.clear()
        _pane_lines_cache.clear()
        _native_processes_cache.clear()
        _tmux_all_cache['at'] = 0.0
        _tmux_all_cache['panes'] = {}
        _tmux_all_cache['ok'] = True


def invalidate_terminal_cache():
    _invalidate_short_terminal_caches()
    with _terminal_cache_lock:
        _native_path_missing_cache.clear()
    with _answer_cursor_lock:
        _answer_cursor_cache.clear()


def terminal_records_cached(agent):
    if agent not in TERMINAL_AGENTS:
        return list(terminal_records(agent))
    now = time.monotonic()
    with _terminal_cache_lock:
        hit = _terminal_records_cache.get(agent)
        if hit and now - hit[0] < TERMINAL_CACHE_TTL:
            return hit[1]
    records = list(terminal_records(agent))
    with _terminal_cache_lock:
        _terminal_records_cache[agent] = (time.monotonic(), records)
    return records


def _tmux_panes_all_with_status():
    return tmux_bridge.tmux_panes_all_with_status(_conv())


def tmux_panes_all():
    return tmux_bridge.tmux_panes_all(_conv())


def tmux_panes_cached(name):
    return tmux_bridge.tmux_panes_cached(_conv(), name)


def terminal_tmux_name(record):
    return tmux_bridge.terminal_tmux_name(record)


def terminal_agent_label(agent):
    return tmux_bridge.terminal_agent_label(agent)


def live_agent_native_id(agent, pid):
    return tmux_bridge.live_agent_native_id(_conv(), agent, pid)


def native_processes_cached(native_id, agent=None, fresh=False):
    return tmux_bridge.native_processes_cached(_conv(), native_id, agent, fresh)


def terminal_native_processes(task, fresh=False):
    return tmux_bridge.terminal_native_processes(_conv(), task, fresh)


def tmux_panes(name=None):
    return tmux_bridge.tmux_panes(_conv(), name)


def tmux_session_state(name):
    return tmux_bridge.tmux_session_state(_conv(), name)


def tmux_snapshot(name):
    return tmux_bridge.tmux_snapshot(_conv(), name)


def tui_ready(name, agent='codex'):
    return tmux_bridge.tui_ready(_conv(), name, agent)


def wait_for_tui_ready_after_change(name, before, timeout=None):
    return tmux_bridge.wait_for_tui_ready_after_change(_conv(), name, before, timeout)


def caveman_unsupported_composer(snapshot):
    return tmux_bridge.caveman_unsupported_composer(_conv(), snapshot)


def wait_for_caveman_feedback(name, before, timeout=None):
    return tmux_bridge.wait_for_caveman_feedback(_conv(), name, before, timeout)

def scx_record(name):
    record = next((record for record in scx_records() if record['name'] == name), None)
    if record:
        return record
    path = SCX_DIR / f"{name}.json"
    if path.is_file():
        try:
            data = json.loads(path.read_text())
            sanitize_record_model(data, path)
            rec = terminal_record_data('codex', data, path)
            if rec:
                invalidate_terminal_cache()
                return rec
        except Exception:
            pass
    return None


def terminal_record_by_name(agent, name):
    record = next((record for record in terminal_records_cached(agent) if record['name'] == name), None)
    if record:
        return record
    for directory in terminal_state_dirs(agent):
        path = directory / f"{name}.json"
        if path.is_file():
            try:
                data = json.loads(path.read_text())
                sanitize_record_model(data, path)
                rec = terminal_record_data(agent, data, path)
                if rec:
                    invalidate_terminal_cache()
                    return rec
            except Exception:
                pass
    return None


def ensure_terminal_record_fallback(task):
    if not task:
        return None
    agent = task.get('agent')
    if agent not in TERMINAL_AGENTS:
        return None
    task_id = task.get('id')
    native_id = task.get('native_session_id')
    with harness.db() as db:
        meta = db.execute(
            'SELECT scx_name, session_project_path, native_path FROM conversation_meta WHERE task_id=?',
            (task_id,),
        ).fetchone() if task_id else None
    scx_name = (meta['scx_name'] if meta and meta['scx_name'] else task.get('scx_name'))

    for directory in terminal_state_dirs(agent):
        if not directory.is_dir():
            continue
        if scx_name:
            direct_path = directory / f"{scx_name}.json"
            if direct_path.is_file():
                try:
                    data = json.loads(direct_path.read_text())
                    sanitize_record_model(data, direct_path)
                    record = terminal_record_data(agent, data, direct_path)
                    if record:
                        invalidate_terminal_cache()
                        return record
                except Exception:
                    pass
        if native_id:
            for path in directory.glob('*.json'):
                try:
                    data = json.loads(path.read_text())
                    rec_native = (
                        data.get('codex_session_id' if agent == 'codex' else 'native_session_id')
                        or data.get('conversation_id')
                        or data.get('session_id')
                    )
                    if rec_native == native_id:
                        sanitize_record_model(data, path)
                        record = terminal_record_data(agent, data, path)
                        if record:
                            invalidate_terminal_cache()
                            return record
                except Exception:
                    pass

    if scx_name and native_id and re.fullmatch(SCX_NAME_PATTERN, scx_name):
        project_dir = task.get('worktree') or task.get('project_path') or (meta['session_project_path'] if meta else None)
        if not project_dir:
            try:
                project = harness.get_project(str(task.get('project_id', '')))
                project_dir = project.get('path') if project else None
            except Exception:
                project_dir = None
        if project_dir and Path(project_dir).is_absolute():
            state_dir = terminal_state_dir(agent)
            state_dir.mkdir(parents=True, exist_ok=True)
            target_path = state_dir / f"{scx_name}.json"
            created_at = task.get('created_at') or harness.now()
            last_resumed = task.get('finished_at') or created_at
            mode = task.get('permission_mode') or ('yolo' if not task.get('read_only') else 'safe')
            if mode not in {'read-only', 'safe', 'yolo'}:
                mode = 'safe'
            display_name = scx_name
            if agent == 'codex':
                data = {
                    "name": scx_name,
                    "project": str(Path(project_dir).resolve()),
                    "tmux_session": scx_name,
                    "codex_session_id": native_id,
                    "codex_display_name": display_name,
                    "created_at": created_at,
                    "last_resumed_at": last_resumed,
                    "mode": mode,
                    "model": task.get('model') or None,
                    "worktree": task.get('worktree') or None,
                    "base_repo": task.get('project_path') if task.get('worktree') else None,
                    "worktree_branch": task.get('branch') or None,
                }
            else:
                data = {
                    "agent": agent,
                    "name": scx_name,
                    "project": str(Path(project_dir).resolve()),
                    "tmux_session": scx_name,
                    "native_session_id": native_id,
                    "display_name": display_name,
                    "created_at": created_at,
                    "last_resumed_at": last_resumed,
                    "mode": mode,
                    "model": task.get('model') or None,
                    "worktree": task.get('worktree') or None,
                }
            try:
                tmp = target_path.with_name(f".{target_path.name}.{os.getpid()}.tmp")
                tmp.write_text(json.dumps(data, indent=2) + '\n', encoding='utf-8')
                tmp.chmod(0o600)
                tmp.replace(target_path)
                invalidate_terminal_cache()
                record = terminal_record_data(agent, data, target_path)
                if record:
                    logger.info("Reconstructed missing terminal metadata for task %s (%s)", task_id, scx_name)
                    return record
            except Exception as exc:
                logger.warning("Failed to reconstruct terminal metadata for task %s: %s", task_id, exc)

    return None


def terminal_record(task):
    if not task:
        return None
    agent = task.get('agent')
    native_id = task.get('native_session_id')
    if native_id:
        record = next((r for r in terminal_records_cached(agent) if r['native_session_id'] == native_id), None)
        if record:
            return record
    with harness.db() as db:
        row = db.execute('SELECT scx_name FROM conversation_meta WHERE task_id=?', (task.get('id'),)).fetchone()
    if row and row['scx_name']:
        record = terminal_record_by_name(agent, row['scx_name'])
        if record:
            return record
    return ensure_terminal_record_fallback(task)


def scx_name_for_task(task):
    record = terminal_record(task)
    if record:
        return record['name']
    with harness.db() as db:
        row = db.execute('SELECT scx_name FROM conversation_meta WHERE task_id=?', (task.get('id'),)).fetchone()
    return validate_scx_name(row['scx_name']) if row and row['scx_name'] else None

def validate_scx_name(value):

    if not isinstance(value, str) or not re.fullmatch(SCX_NAME_PATTERN, value):
        raise ValueError('Name must contain 1–64 letters, numbers, dot, underscore, or hyphen')
    return value


def hub_agent_env(agent, name=None, task_id=None):
    return tmux_bridge.hub_agent_env(_conv(), agent, name, task_id)


def run_scx(arguments, project, env=None):
    return run_terminal('codex', arguments, project, env)


def run_terminal(agent, arguments, project, env=None):
    return tmux_bridge.run_terminal(_conv(), agent, arguments, project, env)

def verified_terminal(task):
    return tmux_bridge.verified_terminal(_conv(), task)


def wait_for_terminal(task, timeout=10):
    return tmux_bridge.wait_for_terminal(_conv(), task, timeout)


def normalize_terminal_text(value):
    return tmux_bridge.normalize_terminal_text(value)


_send_phase = tmux_bridge._send_phase


def begin_terminal_send():
    return tmux_bridge.begin_terminal_send()


def mark_terminal_typed():
    return tmux_bridge.mark_terminal_typed()


def terminal_send_typed():
    return tmux_bridge.terminal_send_typed()


def send_terminal_value(task, value):
    return tmux_bridge.send_terminal_value(_conv(), task, value)


def send_terminal_text(task, value):
    send_terminal_value(task, normalize_terminal_text(value))


def write_terminal_settings(task, record):
    return tmux_bridge.write_terminal_settings(_conv(), task, record)


def resume_terminal(task):
    return tmux_bridge.resume_terminal(_conv(), task)


def resume_scx(task):
    return resume_terminal(task)


def send_terminal_prompt(task, prompt):
    return tmux_bridge.send_terminal_prompt(_conv(), task, prompt)


def send_scx_prompt(task, prompt):
    send_terminal_prompt(task, prompt)

def ensure_default_caveman(task):
    if task.get('agent') != 'codex' or task.get('source') != 'terminal':
        return
    with harness.db() as db:
        row = db.execute('SELECT caveman_defaulted,caveman_unavailable FROM conversation_meta WHERE task_id=?', (task['id'],)).fetchone()
    if row and (row['caveman_defaulted'] or row['caveman_unavailable']):
        return
    # Do not interrupt an active native turn. Apply default on next idle send.
    if task.get('terminal_live') and task.get('activity_status') in {'working', 'pending'}:
        return
    if not task.get('terminal_live'):
        resume_scx(task)
    record = terminal_record(task)
    if not record:
        raise ValueError('Terminal identity changed. Refresh the conversation first.')
    tmux_name = terminal_tmux_name(record)
    before = tmux_snapshot(tmux_name)
    send_terminal_text(task, CAVEMAN_COMMAND)
    state, snapshot = wait_for_caveman_feedback(tmux_name, before)
    if state == 'unsupported':
        # Clear only the exact Hub-owned command that Codex reported as unsupported.
        # Recheck the native session/pane mapping immediately before sending C-u.
        verified = verified_terminal(task)
        if (verified.get('native_session_id') != record.get('native_session_id')
                or terminal_tmux_name(verified) != tmux_name
                or not caveman_unsupported_composer(snapshot)):
            raise ValueError('Terminal identity changed. Refresh the conversation first.')
        target = '=' + tmux_name + ':'
        subprocess.run(['tmux', 'send-keys', '-t', target, 'C-e'], check=True, timeout=3)
        subprocess.run(['tmux', 'send-keys', '-t', target, 'C-u'], check=True, timeout=3)
        invalidate_terminal_cache()
        if not wait_for_tui_ready_after_change(tmux_name, snapshot):
            raise RuntimeError('The unsupported /caveman command was not cleared from the terminal; the message was not sent.')
        note = 'Codex does not support the default /caveman command in this terminal; the default style is unavailable.'
        with harness.db() as db:
            db.execute('INSERT OR IGNORE INTO conversation_meta(task_id) VALUES (?)', (task['id'],))
            changed = db.execute(
                'UPDATE conversation_meta SET caveman_unavailable=1,caveman_defaulted=0 '
                'WHERE task_id=? AND caveman_unavailable=0', (task['id'],),
            ).rowcount
            if changed:
                db.execute('INSERT INTO events(task_id,created_at,stream,text) VALUES (?,?,?,?)',
                           (task['id'], harness.now(), 'system', harness.redact(note)))
        return
    if state != 'applied':
        raise RuntimeError('The default /caveman command did not return the terminal to its ready prompt; the message was not sent.')
    with harness.db() as db:
        db.execute('INSERT OR IGNORE INTO conversation_meta(task_id) VALUES (?)', (task['id'],))
        db.execute('UPDATE conversation_meta SET caveman_defaulted=1 WHERE task_id=?', (task['id'],))


def request_row(request_id):
    with harness.db() as db:
        return db.execute('SELECT * FROM conversation_requests WHERE id=?', (request_id,)).fetchone()


def begin_request(request_id, fingerprint, task_id=None, prompt=None, kind=None, native_offset=None, session_name=None):
    with harness.db() as db:
        db.execute(
            '''INSERT OR IGNORE INTO conversation_requests
               (id,fingerprint,task_id,status,prompt,kind,native_offset,created_at,session_name)
               VALUES (?,?,?,'pending',?,?,?,?,?)''',
            (request_id, fingerprint, task_id, prompt, kind, native_offset, harness.now(), session_name),
        )
        db.execute(
            '''UPDATE conversation_requests
               SET task_id=COALESCE(task_id,?), prompt=COALESCE(prompt,?),
                   kind=COALESCE(kind,?), native_offset=COALESCE(native_offset,?),
                   session_name=COALESCE(session_name,?)
               WHERE id=?''',
            (task_id, prompt, kind, native_offset, session_name, request_id),
        )


def mark_request_delivered(request_id, task_id):
    with harness.db() as db:
        db.execute(
            '''UPDATE conversation_requests
               SET task_id=?,status='delivered',delivered_at=?,error=NULL
               WHERE id=?''',
            (task_id, harness.now(), request_id),
        )


def mark_request_uncertain(request_id, message, retryable=False):
    """Record a failed send; retryable means no text ever reached the terminal.

    A pre-typing failure cannot have delivered anything, so the same request id may
    retry. Once typing starts the attempt stays uncertain: the agent may already own
    the prompt, and only native evidence can say otherwise.
    """
    logger.warning("Conversation request %s marked %s: %s", request_id, 'failed' if retryable else 'uncertain', message)
    with harness.db() as db:
        db.execute(
            "UPDATE conversation_requests SET status=?,error=? WHERE id=?",
            ('failed' if retryable else 'uncertain', harness.redact(str(message)), request_id),
        )


def scx_lifecycle_lock(name):
    validate_scx_name(name)
    lock_dir = SCX_DIR / 'locks'
    lock_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    return (lock_dir / (name + '.lock')).open('a')


def terminal_lifecycle_lock(agent, name):
    validate_scx_name(name)
    if agent == 'codex':
        return scx_lifecycle_lock(name)
    lock_dir = terminal_state_dir(agent) / 'locks'
    lock_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    return (lock_dir / (name + '.lock')).open('a')


@contextmanager
def lifecycle_guard(name, agent='codex'):
    if not name:
        yield
        return
    handle = terminal_lifecycle_lock(agent, name)
    try:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError(f'{terminal_agent_label(agent)} session is changing. Please retry shortly.') from None
        yield
    finally:
        try:
            fcntl.flock(handle, fcntl.LOCK_UN)
        finally:
            handle.close()


def without_global_lock(callback):
    """Run lifecycle I/O without starving listing, SSE, or native sync callers."""
    depth = 0
    while True:
        try:
            LOCK.release()
            depth += 1
        except RuntimeError:
            break
    try:
        return callback()
    finally:
        for _ in range(depth):
            LOCK.acquire()


def lifecycle_name(task, operation, data):
    if operation == 'create' and (data.get('agent') in TERMINAL_AGENTS or data.get('agent') == 'cmdc') and data.get('name') is not None:
        return validate_scx_name(data['name'])
    if task and task.get('source') == 'terminal':
        record = terminal_record(task)
        return record['name'] if record else None
    return None


def create_scx_conversation(data, prompt, request_id=None, fingerprint=None):
    project = harness.get_project(str(data.get('projectId', '')))
    if project['id'] == EXTERNAL_PROJECT_ID:
        raise ValueError('Choose a registered project for a new Codex session')
    project_path = Path(project['path']).resolve()
    if not project_path.is_dir():
        raise ValueError('The selected project directory is unavailable')
    name = validate_scx_name(data.get('name'))
    if name in terminal_session_names():
        raise ValueError(f'The session name {name} is already in use by another conversation')
    if data.get('mode', 'direct') != 'direct':
        raise ValueError('Branch mode is not available until SCX branch support is installed')
    arguments = ['new', name]
    read_only = data.get('readOnly', data.get('agent') != 'codex')
    permission_mode = data.get('permissionMode') or ('read-only' if read_only else 'default')
    if read_only or permission_mode in {'read-only', 'plan'}:
        arguments.append('--read-only')
    elif permission_mode == 'workspace-write':
        arguments.append('--safe')
    elif permission_mode in {'yolo', 'default'}:
        arguments.append('--yolo')
    else:
        raise ValueError('SCX supports only read-only, workspace-write, or yolo Codex sessions')
    model = data.get('model')
    if model:
        arguments.extend(['--model', model])
    effort = reasoning_setting(data.get('reasoningEffort'))
    tier = harness.normalize_service_tier(data.get('serviceTier'))
    if effort:
        arguments.extend(['--reasoning-effort', effort])
    if tier:
        arguments.extend(['--service-tier', tier])
    run_scx(arguments, project_path)
    discover()
    record = scx_record(name)
    if not record or record['project'] != str(project_path):
        raise RuntimeError('SCX created a session, but its metadata could not be read safely')
    with harness.db() as db:
        db.execute('UPDATE tasks SET reasoning_effort=?,service_tier=? WHERE agent=? AND native_session_id=?',
                   (effort, tier, 'codex', record['codex_session_id']))
    task = get('scx-' + record['codex_session_id'])
    if request_id:
        offset = native_history_size(task)
        begin_request(request_id, fingerprint or '', task['id'], prompt, 'create', offset)
        try:
            ensure_default_caveman(task)
            send_terminal_text(task, prompt)
        except Exception as error:
            mark_request_uncertain(request_id, error)
            raise
        mark_request_delivered(request_id, task['id'])
    else:
        send_terminal_text(task, prompt)
    return get(task['id'])


def create_terminal_conversation(data, prompt, request_id=None, fingerprint=None):
    agent = data.get('agent')
    if agent == 'cmdc':
        agent = 'cmd'
    if agent not in {'agy', 'cmd', 'claude'}:
        raise ValueError('Named terminal sessions support Antigravity, Command Code, or Claude')
    project = harness.get_project(str(data.get('projectId', '')))
    if project['id'] == EXTERNAL_PROJECT_ID:
        raise ValueError(f'Choose a registered project for a new {terminal_agent_label(agent)} session')
    project_path = Path(project['path']).resolve()
    if not project_path.is_dir():
        raise ValueError('The selected project directory is unavailable')
    name = validate_scx_name(data.get('name'))
    if name in terminal_session_names():
        raise ValueError(f'The session name {name} is already in use by another conversation')
    if data.get('mode') not in {None, 'direct'}:
        raise ValueError('Branch mode is not available for named terminal sessions')
    read_only = data.get('readOnly', False if agent in {'cmd', 'claude'} else True)
    permission_mode = data.get('permissionMode') or ('read-only' if read_only else 'default')
    mode = (
        'read-only' if read_only or permission_mode in {'read-only', 'plan'}
        else 'yolo' if permission_mode == 'yolo' or (agent == 'cmd' and permission_mode == 'default')
        else 'safe'
    )
    arguments = ['new', name, '--' + mode]
    model = data.get('model')
    if model:
        arguments.extend(['--model', model])
    effort = harness.normalize_agent_effort(agent, data.get('reasoningEffort'))
    if effort:
        arguments.extend(['--effort', effort])
    run_terminal(agent, arguments, project_path, hub_agent_env(agent, name=name))
    discover()
    record = terminal_record_by_name(agent, name)
    if not record or record['project'] != str(project_path):
        raise RuntimeError(f'{terminal_agent_label(agent)} created a session, but its metadata could not be read safely')
    with harness.db() as db:
        db.execute('UPDATE tasks SET reasoning_effort=? WHERE agent=? AND native_session_id=?',
                   (effort, agent, record['native_session_id']))
    task = get(f"{record['runner']}-{record['native_session_id']}")
    if request_id:
        begin_request(request_id, fingerprint or '', task['id'], prompt, 'create', None)
    try:
        send_terminal_prompt(task, prompt)
        if agent != 'codex':
            harness.append_event(task['id'], 'input', harness.redact(prompt))
    except Exception as error:
        if request_id:
            mark_request_uncertain(request_id, error)
        raise
    if request_id:
        mark_request_delivered(request_id, task['id'])
    return get(task['id'])


def recover_scx_create_request(data, request_id):
    """Reconcile a named SCX create whose response was lost before task mapping."""
    if data.get('agent') != 'codex' or not isinstance(data.get('name'), str):
        return None, False
    try:
        name = validate_scx_name(data['name'])
        project = harness.get_project(str(data.get('projectId', '')))
        if project['id'] == EXTERNAL_PROJECT_ID or not project.get('path'):
            return None, False
        project_path = Path(project['path']).resolve()
    except (KeyError, TypeError, ValueError, OSError):
        # Keep the durable reservation. Deleting it after a failed response
        # permits a duplicate create with the same client identity.
        return None, False
    discover()
    record = scx_record(name)
    if record:
        if record['project'] != str(project_path):
            return None, False
        task = get('scx-' + record['codex_session_id'])
        row = request_row(request_id)
        normalized_prompt = normalize_terminal_text(data.get('prompt')).strip()
        begin_request(
            request_id,
            row['fingerprint'] if row else '',
            task['id'],
            normalized_prompt,
            'create',
            None,
        )
        offset = row['native_offset'] if row and row['native_offset'] is not None else 0
        if native_history_size(task) >= offset and native_prompt_delivered(task, normalized_prompt, offset):
            mark_request_delivered(request_id, task['id'])
            return task, True
        # A named session may be live, but this read-only reconciliation must
        # never claim that the lost create prompt was delivered without proof.
        return None, False
    if tmux_session_state(name) != 'absent':
        return None, False
    # Keep the reservation: an unavailable tmux server is not proof that creation failed.
    return None, True


def recover_terminal_create_request(data, request_id):
    agent = data.get('agent')
    if agent == 'codex':
        return recover_scx_create_request(data, request_id)
    if agent not in {'agy', 'cmd', 'claude'} or not isinstance(data.get('name'), str):
        return None, False
    try:
        name = validate_scx_name(data['name'])
        project = harness.get_project(str(data.get('projectId', '')))
        if project['id'] == EXTERNAL_PROJECT_ID or not project.get('path'):
            return None, False
        project_path = str(Path(project['path']).resolve())
        normalized_prompt = normalize_terminal_text(data.get('prompt')).strip()
    except (KeyError, TypeError, ValueError, OSError):
        return None, False
    discover()
    record = terminal_record_by_name(agent, name)
    if not record:
        return (None, True) if tmux_session_state(name) == 'absent' else (None, False)
    if record['project'] != project_path:
        return None, False
    task = get(f"{record['runner']}-{record['native_session_id']}")
    row = request_row(request_id)
    fingerprint = row['fingerprint'] if row else ''
    begin_request(request_id, fingerprint, task['id'], normalized_prompt, 'create', None)
    with harness.db() as db:
        delivered = db.execute(
            "SELECT 1 FROM events WHERE task_id=? AND stream='input' AND text=? LIMIT 1",
            (task['id'], harness.redact(normalized_prompt)),
        ).fetchone()
    if delivered:
        mark_request_delivered(request_id, task['id'])
        return task, True
    try:
        without_global_lock(lambda: send_terminal_prompt(task, normalized_prompt))
        harness.append_event(task['id'], 'input', harness.redact(normalized_prompt))
    except Exception as error:
        mark_request_uncertain(request_id, error)
        return None, False
    mark_request_delivered(request_id, task['id'])
    return get(task['id']), True


def cmd_project_slug(project):
    return native_import.cmd_project_slug(project)


def cmd_transcript_cwd(path):
    return native_import.cmd_transcript_cwd(path)


def cmd_transcript_matches(path, project):
    return native_import.cmd_transcript_matches(path, project)


def cmd_transcript_elsewhere(native_id, project):
    return native_import.cmd_transcript_elsewhere(native_id, project)


def claude_project_slugs(project):
    return native_import.claude_project_slugs(project)


def claude_transcript_cwd(path):
    return native_import.claude_transcript_cwd(path)


def claude_transcript_matches(path, project):
    return native_import.claude_transcript_matches(path, project)


def claude_transcript_elsewhere(native_id, project):
    return native_import.claude_transcript_elsewhere(_conv(), native_id, project)


def native_transcript_elsewhere(agent, native_id, project):
    return native_import.native_transcript_elsewhere(_conv(), agent, native_id, project)


def native_path(native_id, project, agent='codex'):
    return native_import.native_path(_conv(), native_id, project, agent)


def is_valid_native_path(path, native_id=None):
    return native_import.is_valid_native_path(path, native_id)


def resolve_native_path(native_id, project, agent='codex'):
    return native_import.resolve_native_path(_conv(), native_id, project, agent)

def linked_worktree_parent(path):
    """Return the main worktree root when path is a linked Git worktree, else None.

    Branch worktrees are often created beside a repository (here: under ~/projects),
    and their `.git` entry is a file pointing at <main>/.git/worktrees/<name>.
    Scanning for `.git` alone cannot tell them apart from a real checkout, which is
    how duplicate copies of the same project ended up registered.
    """
    try:
        marker = Path(path) / '.git'
        if not marker.is_file():
            return None
        text = marker.read_text(encoding='utf-8', errors='ignore').strip()
    except OSError:
        return None
    if not text.startswith('gitdir:'):
        return None
    git_dir = Path(text[len('gitdir:'):].strip())
    if not git_dir.is_absolute():
        git_dir = Path(path) / git_dir
    try:
        git_dir = git_dir.resolve()
    except (OSError, RuntimeError):
        return None
    if git_dir.parent.name == 'worktrees' and git_dir.parent.parent.name == '.git':
        return str(git_dir.parent.parent.parent)
    return None


def worktree_project_aliases(projects):
    """Map project ids that are linked worktrees onto their parent project id."""
    by_path = {}
    for project in projects:
        path = project.get('path')
        if not path:
            continue
        try:
            by_path[str(Path(path).resolve())] = project['id']
        except (OSError, RuntimeError, TypeError):
            continue
    aliases = {}
    for project in projects:
        path = project.get('path')
        if not path or str(project['id']).startswith('terminal-'):
            continue
        parent_path = linked_worktree_parent(path)
        parent_id = by_path.get(parent_path) if parent_path else None
        if parent_id and parent_id != project['id']:
            aliases[project['id']] = parent_id
    return aliases


def display_projects(projects, conversations=()):
    """Fold worktree copies into their parent project and drop dead entries.

    A worktree conversation keeps its own `worktree`/`project_path` for Git views,
    but is listed under the parent so the dashboard shows one card per repository.
    """
    aliases = worktree_project_aliases(projects)
    by_id = {project['id']: project for project in projects}
    for conversation in conversations:
        parent_id = aliases.get(conversation.get('project_id'))
        if parent_id and parent_id in by_id:
            conversation['worktree_project_id'] = conversation['project_id']
            conversation['project_id'] = parent_id
            conversation['project_name'] = by_id[parent_id]['name']
    active = {conversation.get('project_id') for conversation in conversations}
    visible = []
    for project in projects:
        if project['id'] in HIDDEN_PROJECT_IDS or str(project['id']).startswith('terminal-'):
            continue
        if project['id'] in aliases:
            continue
        path = project.get('path')
        if path and not Path(path).exists() and project['id'] not in active:
            continue
        visible.append(project)
    return visible


def discover_projects():
    changed = False
    try:
        candidates = sorted(PROJECTS_DIR.iterdir(), key=lambda item: item.name.lower())
    except OSError:
        return
    # ponytail: scan one level because this workspace keeps project roots in ~/projects; recurse only if that layout changes.
    for candidate in candidates:
        if not candidate.is_dir() or not (candidate / '.git').exists():
            continue
        # Linked worktrees belong to an already registered repository; recording each
        # branch checkout as its own project is what produced the duplicate rows.
        if linked_worktree_parent(candidate):
            continue
        try:
            project_path = candidate.resolve()
            with harness.db() as db:
                existing = db.execute('SELECT id FROM projects WHERE path=?', (str(project_path),)).fetchone()
                collision = db.execute('SELECT path FROM projects WHERE id=?', (candidate.name,)).fetchone()
            if collision and Path(collision['path']).resolve() != project_path:
                continue
            if existing and not existing['id'].startswith('terminal-'):
                continue
            if existing:
                branch = harness.git_output(['git', '-C', str(project_path), 'branch', '--show-current']) or None
                with harness.db() as db:
                    db.execute('PRAGMA defer_foreign_keys=ON')
                    db.execute('BEGIN IMMEDIATE')
                    for table in ('tasks', 'dev_sessions', 'conversation_meta'):
                        db.execute(f'UPDATE {table} SET project_id=? WHERE project_id=?', (candidate.name, existing['id']))
                    db.execute(
                        'UPDATE projects SET id=?,name=?,default_branch=? WHERE id=?',
                        (candidate.name, candidate.name, branch, existing['id']),
                    )
                changed = True
                continue
            harness.register_project(candidate.name, str(project_path), candidate.name)
            changed = True
        except (OSError, ValueError):
            continue
    if changed:
        invalidate_projects_cache()


_project_icon_cache: dict[str, tuple[float, Path | None]] = {}
PROJECT_ICON_CACHE_TTL = 60.0
PROJECTS_LIST_CACHE_TTL = 8.0
_projects_list_cache: dict[tuple[str, int], tuple[float, list[dict]]] = {}
_projects_list_lock = threading.Lock()
PROJECT_ICON_EXTENSIONS = frozenset({'.gif', '.ico', '.jpeg', '.jpg', '.png', '.svg', '.webp'})
PROJECT_ICON_CANDIDATES = (
    '.hub/icon',
    'app/icon', 'src/app/icon',
    'public/logo', 'public/icon', 'public/favicon',
    'web/icons/Icon-192.png', 'web/icons/Icon-512.png', 'assets/icon/app_icon.png',
    'favicon', 'icon', 'logo',
)


def invalidate_projects_cache() -> None:
    with _projects_list_lock:
        _projects_list_cache.clear()


def clear_project_icon_cache() -> None:
    _project_icon_cache.clear()
    invalidate_projects_cache()


def cached_projects_list(*, refresh: bool = False) -> list[dict]:
    """Return visible projects with icon URLs, cached briefly to avoid repeated filesystem stats."""
    key = (str(harness.DB_PATH), id(harness.list_projects))
    now = time.monotonic()
    if not refresh:
        with _projects_list_lock:
            hit = _projects_list_cache.get(key)
            if hit is not None and (now - hit[0]) < PROJECTS_LIST_CACHE_TTL:
                return [dict(item) for item in hit[1]]
    projects = display_projects(harness.list_projects())
    enriched = []
    for proj in projects:
        p_dict = dict(proj)
        icon_path = resolve_project_icon(p_dict.get('path'))
        p_dict['icon_url'] = f"/api/projects/{p_dict['id']}/icon" if icon_path else None
        enriched.append(p_dict)
    with _projects_list_lock:
        if len(_projects_list_cache) > 16:
            _projects_list_cache.clear()
        _projects_list_cache[key] = (time.monotonic(), enriched)
    return [dict(item) for item in enriched]


DEFAULT_BRANCH_PREF = {'mode': 'worktree', 'custom_branch': None}
BRANCH_PREF_MODES = frozenset({'worktree', 'default', 'custom'})


def _normalize_branch_pref(mode, custom_branch):
    clean_custom = custom_branch.strip() if isinstance(custom_branch, str) and custom_branch.strip() else None
    clean_mode = mode if mode in BRANCH_PREF_MODES else 'worktree'
    if clean_mode == 'custom' and not clean_custom:
        clean_mode = 'worktree'
    return {'mode': clean_mode, 'custom_branch': clean_custom}


def all_project_branch_prefs(db=None):
    try:
        if db is None:
            with harness.db() as conn:
                rows = conn.execute('SELECT project_id, mode, custom_branch FROM project_branch_prefs').fetchall()
        else:
            rows = db.execute('SELECT project_id, mode, custom_branch FROM project_branch_prefs').fetchall()
    except sqlite3.OperationalError:
        return {}
    return {
        row['project_id']: _normalize_branch_pref(row['mode'], row['custom_branch'])
        for row in rows
    }


def attach_project_branch_prefs(projects, db=None):
    prefs = all_project_branch_prefs(db=db)
    for project in projects:
        if not isinstance(project, dict) or project.get('external') or project.get('id') == EXTERNAL_PROJECT_ID:
            continue
        project['branch_preference'] = prefs.get(project.get('id'), dict(DEFAULT_BRANCH_PREF))
    return projects


def get_project_branch_preference(project_id):
    harness.get_project(project_id)
    try:
        with harness.db() as db:
            row = db.execute(
                'SELECT mode, custom_branch FROM project_branch_prefs WHERE project_id=?',
                (project_id,),
            ).fetchone()
    except sqlite3.OperationalError:
        row = None
    if not row:
        return dict(DEFAULT_BRANCH_PREF)
    return _normalize_branch_pref(row['mode'], row['custom_branch'])


def set_project_branch_preference(project_id, data):
    init()
    if not isinstance(data, dict):
        raise ValueError('JSON object required')
    project_id = str(project_id or '').strip()
    if not project_id or project_id == EXTERNAL_PROJECT_ID:
        raise ValueError('Choose a registered project')
    project = harness.get_project(project_id)
    with harness.db() as db:
        existing = db.execute(
            'SELECT mode, custom_branch FROM project_branch_prefs WHERE project_id=?',
            (project['id'],),
        ).fetchone()
        custom_branch = existing['custom_branch'] if existing else None
        cleared_custom = False
        if 'customBranch' in data:
            raw_custom = data.get('customBranch')
            if raw_custom is None or (isinstance(raw_custom, str) and not raw_custom.strip()):
                custom_branch = None
                cleared_custom = True
            else:
                if not isinstance(raw_custom, str):
                    raise ValueError('customBranch must be text')
                custom_branch = harness.validate_branch_name(raw_custom)

        if 'mode' in data and data.get('mode') is not None:
            raw_mode = data.get('mode')
            if not isinstance(raw_mode, str) or raw_mode.strip() not in BRANCH_PREF_MODES:
                raise ValueError("mode must be 'worktree', 'default', or 'custom'")
            mode = raw_mode.strip()
        elif 'customBranch' in data:
            if custom_branch:
                mode = 'custom'
            else:
                existing_mode = existing['mode'] if existing else 'worktree'
                mode = 'worktree' if existing_mode == 'custom' else existing_mode
        else:
            raise ValueError("mode must be 'worktree', 'default', or 'custom'")

        if mode == 'custom' and not custom_branch:
            if cleared_custom:
                mode = 'worktree'
            else:
                raise ValueError('Choose a branch for the custom slot')

        stamp = harness.now()
        db.execute(
            '''INSERT INTO project_branch_prefs(project_id, mode, custom_branch, updated_at)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(project_id) DO UPDATE SET
                   mode=excluded.mode,
                   custom_branch=excluded.custom_branch,
                   updated_at=excluded.updated_at''',
            (project['id'], mode, custom_branch, stamp),
        )
    invalidate_listing_snapshot()
    return {
        'project_id': project['id'],
        'mode': mode,
        'custom_branch': custom_branch,
        'updated_at': stamp,
    }


def project_branches(project_id):
    init()
    project_id = str(project_id or '').strip()
    if not project_id or project_id == EXTERNAL_PROJECT_ID:
        raise ValueError('Choose a registered project')
    project = harness.get_project(project_id)
    info = harness.list_project_branches(project)
    info['preference'] = get_project_branch_preference(project['id'])
    return info


def resolve_project_icon(project_path: str | Path | None) -> Path | None:
    if not project_path:
        return None
    try:
        root = Path(project_path).resolve()
        if not root.is_dir():
            return None
    except (OSError, RuntimeError, TypeError, ValueError):
        return None

    key = str(root)
    now = time.monotonic()
    cached = _project_icon_cache.get(key)
    if cached and now - cached[0] < PROJECT_ICON_CACHE_TTL:
        return cached[1]

    found = None
    for config_name in ('.hub.json', 'package.json'):
        try:
            config = json.loads((root / config_name).read_text(encoding='utf-8'))
            icon = config.get('icon') if isinstance(config, dict) else None
            if isinstance(icon, str) and icon:
                candidate = (root / icon).resolve()
                if (candidate.is_relative_to(root) and candidate.suffix.lower() in PROJECT_ICON_EXTENSIONS
                        and candidate.is_file()):
                    found = candidate
                    break
        except (OSError, RuntimeError, ValueError, TypeError):
            pass

    if found is None:
        for pattern in PROJECT_ICON_CANDIDATES:
            base = root / pattern
            suffixes = (base.suffix,) if base.suffix else ('.svg', '.png', '.webp', '.ico', '.jpg', '.jpeg', '.gif')
            for suffix in suffixes:
                if suffix.lower() not in PROJECT_ICON_EXTENSIONS:
                    continue
                candidate = base if base.suffix else base.with_suffix(suffix)
                try:
                    resolved = candidate.resolve()
                    if resolved.is_relative_to(root) and resolved.is_file():
                        found = resolved
                        break
                except (OSError, RuntimeError, ValueError):
                    continue
            if found is not None:
                break

    _project_icon_cache[key] = (now, found)
    return found


def slugify_terminal_name(text, max_length=32):
    if not isinstance(text, str):
        return ''
    cleaned = re.sub(r'[^A-Za-z0-9\s_-]+', '', text)
    slug = re.sub(r'[\s_]+', '-', cleaned).strip('-').lower()
    if not slug:
        return ''
    if len(slug) > max_length:
        truncated = slug[:max_length]
        slug = truncated.rsplit('-', 1)[0] if '-' in truncated else truncated
    slug = re.sub(r'^[^a-z0-9]+', '', slug)
    return slug[:64]


def short_session_name(text):
    """The session-name contract without the model: lowercase, dashes, three words."""
    slug = slugify_terminal_name(text)
    if not slug:
        return ''
    return '-'.join([word for word in slug.split('-') if word][:session_namer.NAME_WORDS])


def unique_session_name(name, existing_names):
    candidate = name
    counter = 2
    while candidate in existing_names:
        suffix = f'-{counter}'
        max_base_len = 64 - len(suffix)
        candidate = f'{name[:max_base_len]}{suffix}'
        counter += 1
    return candidate


def terminal_session_names():
    """Names of sessions that already exist on disk or in Hub metadata."""
    names = set()
    for agent in TERMINAL_AGENTS:
        for directory in terminal_state_dirs(agent):
            if directory.is_dir():
                names.update(path.stem for path in directory.glob('*.json'))
    with harness.db() as db:
        for row in db.execute('SELECT scx_name FROM conversation_meta').fetchall():
            if row['scx_name']:
                names.add(row['scx_name'])
    return names


def reserved_session_names():
    """Agent-decided names keyed by task, for sessions not yet materialized."""
    with harness.db() as db:
        rows = db.execute('SELECT task_id, session_name FROM conversation_meta WHERE session_name IS NOT NULL').fetchall()
    return {row['task_id']: row['session_name'] for row in rows if row['session_name']}


def generate_terminal_name(task, meta, existing_names):
    candidate = meta.get('title') or native_title(task.get('native_session_id')) or task.get('prompt') or ''
    if candidate.strip().lower() == 'new conversation':
        candidate = task.get('prompt') or ''
    slug = slugify_terminal_name(candidate)
    if not slug:
        base_id = task.get('id') or task.get('native_session_id') or 'session'
        slug = slugify_terminal_name(base_id, max_length=48) or 'session'
    return unique_session_name(slug, existing_names)


def is_auto_session_name(value):
    return isinstance(value, str) and value.strip().lower() == AUTO_SESSION_NAME


def naming_pending(task_id):
    with _naming_pending_lock:
        return task_id in _naming_pending


def mark_naming_pending(task_id, pending):
    with _naming_pending_lock:
        if pending:
            _naming_pending.add(task_id)
        else:
            _naming_pending.discard(task_id)


def store_session_name(task_id, name):
    with harness.db() as db:
        db.execute('INSERT OR IGNORE INTO conversation_meta(task_id) VALUES (?)', (task_id,))
        db.execute('UPDATE conversation_meta SET session_name=? WHERE task_id=?', (name, task_id))


def reserve_session_name(task_id, prompt):
    """Let the lightweight namer pick this task's session name in the background.

    The terminal record for the task is deferred until the name is known, so a
    session never appears under a placeholder it would have to be renamed from.
    """
    if not session_namer.enabled() or not (prompt or '').strip():
        return
    mark_naming_pending(task_id, True)

    def worker():
        try:
            name = session_namer.decide(prompt)
            if name:
                with LOCK:
                    store_session_name(task_id, name)
                invalidate_listing_snapshot()
                logger.info("Agent named session %s for %s", name, task_id)
        except Exception as error:  # naming must never break task creation
            logger.warning("Session naming failed for %s: %s", task_id, error)
        finally:
            mark_naming_pending(task_id, False)
            getattr(harness, 'close_db_pool', lambda: None)()

    try:
        threading.Thread(target=worker, name='session-namer', daemon=True).start()
    except RuntimeError as error:
        # Without a pending marker the record falls back to the slug instead of
        # waiting forever for a name that will never arrive.
        mark_naming_pending(task_id, False)
        logger.warning("Session naming could not start for %s: %s", task_id, error)


def auto_session_name(data, previous):
    """Resolve a create request that asked the agent to name its session.

    The decided name is reused from the request row so a retry after a lost
    response recreates the same session identity instead of a second one.
    Sync wait is capped at AUTO_NAME_SYNC_WAIT so slow namers never stall
    POST /api/conversations; if naming finishes later it updates title in the background.
    """
    if previous and previous['session_name']:
        return previous['session_name']
    prompt = data.get('prompt') if isinstance(data.get('prompt'), str) else ''
    decided = None
    if session_namer.enabled() and prompt.strip():
        done = threading.Event()
        state_lock = threading.Lock()
        state = {'name': None, 'timed_out': False}
        request_id = data.get('requestId')

        def worker():
            try:
                chosen = session_namer.decide(prompt, timeout=session_namer.REQUEST_TIMEOUT)
                with state_lock:
                    state['name'] = chosen
                    should_backfill = bool(chosen and state['timed_out'])
                if should_backfill and isinstance(request_id, str) and request_id:
                    try:
                        for _ in range(10):
                            with harness.db() as db:
                                req = db.execute('SELECT task_id FROM conversation_requests WHERE id=?', (request_id,)).fetchone()
                                if req and req['task_id']:
                                    db.execute('INSERT OR IGNORE INTO conversation_meta(task_id) VALUES (?)', (req['task_id'],))
                                    db.execute('UPDATE conversation_meta SET title=? WHERE task_id=? AND title IS NULL',
                                               (chosen, req['task_id']))
                                    invalidate_listing_snapshot()
                                    break
                            time.sleep(0.05)
                    except Exception:
                        pass
            except Exception as error:
                logger.warning("Async auto session naming failed: %s", error)
            finally:
                done.set()
                getattr(harness, 'close_db_pool', lambda: None)()

        try:
            threading.Thread(target=worker, name='auto-session-namer', daemon=True).start()
            done.wait(AUTO_NAME_SYNC_WAIT)
            with state_lock:
                decided = state['name']
                if not decided:
                    state['timed_out'] = True
        except RuntimeError:
            decided = None
    name = decided or short_session_name(prompt)
    if not name:
        name = short_session_name(data.get('projectId')) or 'session'
    return unique_session_name(name, terminal_session_names() | set(reserved_session_names().values()))


def write_terminal_state(path, data):
    """Replace a terminal state file atomically, readable only by its owner."""
    temporary = path.with_name('.' + path.name + '.tmp')
    temporary.write_text(json.dumps(data, indent=2) + '\n', encoding='utf-8')
    temporary.chmod(0o600)
    os.replace(temporary, path)


def sync_hub_terminal_records(agent=None):
    agents = (agent,) if agent else TERMINAL_AGENTS
    existing_names = terminal_session_names()
    changed = False
    with harness.db() as db:
        for cur_agent in agents:
            if cur_agent not in TERMINAL_AGENTS:
                continue
            rows = db.execute('''
                SELECT t.id, t.agent, t.native_session_id, t.project_path, t.worktree, t.branch,
                       t.created_at, t.finished_at, t.permission_mode, t.read_only, t.model, t.reasoning_effort, t.service_tier, t.prompt,
                       m.scx_name, m.title, m.archived_at AS meta_archived_at, m.session_project_path,
                       m.last_activity_at, m.native_path AS meta_native_path, m.session_name AS meta_session_name
                FROM tasks t
                LEFT JOIN conversation_meta m ON t.id = m.task_id
                WHERE t.agent = ? AND t.native_session_id IS NOT NULL AND t.archived_at IS NULL
                  AND (m.archived_at IS NULL OR m.archived_at = '')
                ORDER BY t.created_at ASC
            ''', (cur_agent,)).fetchall()

            target_dir = terminal_state_dir(cur_agent)

            for r in rows:
                task = dict(r)
                native_id = task.get('native_session_id')
                if not isinstance(native_id, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,159}', native_id):
                    continue

                wt_dir = task['worktree'] if task.get('worktree') and Path(task['worktree']).is_dir() else None
                session_dir = task['session_project_path'] if task.get('session_project_path') and Path(task['session_project_path']).is_dir() else None
                proj_dir = task['project_path'] if task.get('project_path') and Path(task['project_path']).is_dir() else None
                effective_proj = wt_dir or session_dir or proj_dir
                if not effective_proj:
                    continue

                existing_scx = task.get('scx_name')
                reserved = task.get('meta_session_name') or ''
                if not re.fullmatch(SCX_NAME_PATTERN, reserved):
                    reserved = ''
                if existing_scx and re.fullmatch(SCX_NAME_PATTERN, existing_scx):
                    session_name = existing_scx
                    existing_names.add(session_name)
                elif reserved:
                    session_name = unique_session_name(reserved, existing_names)
                    existing_names.add(session_name)
                elif naming_pending(task['id']):
                    # The agent is still deciding; write no placeholder record.
                    continue
                else:
                    session_name = generate_terminal_name(task, task, existing_names)
                    existing_names.add(session_name)

                state_file = target_dir / f"{session_name}.json"
                # The decided name is the session's identity, so it labels the
                # record instead of the prompt the session happened to start from.
                display_name = (
                    task.get('title')
                    or native_title(native_id)
                    or session_name
                    or title(task.get('prompt'))
                )

                if state_file.is_file():
                    try:
                        existing_data = json.loads(state_file.read_text())
                        if existing_data.get('native_session_id') == native_id or (cur_agent == 'codex' and existing_data.get('codex_session_id') == native_id):
                            if task.get('scx_name') != session_name:
                                db.execute('INSERT OR IGNORE INTO conversation_meta(task_id) VALUES (?)', (task['id'],))
                                db.execute('UPDATE conversation_meta SET scx_name=?,session_name=? WHERE task_id=?',
                                           (session_name, session_name, task['id']))
                            if (existing_data.get('display_name') == title(task.get('prompt'))
                                    and display_name != existing_data.get('display_name')):
                                # A record written before the session was named still
                                # carries its prompt; give it the session name once.
                                update_fields = {'display_name': display_name}
                                if cur_agent == 'codex':
                                    update_fields['codex_display_name'] = display_name
                                write_terminal_state(state_file, existing_data | update_fields)
                                changed = True
                            continue
                    except (OSError, ValueError, TypeError):
                        pass

                resolved_native = task.get('meta_native_path') or resolve_native_path(native_id, effective_proj, agent=cur_agent)
                read_only = bool(task.get('read_only')) or task.get('permission_mode') in {'read-only', 'plan'}
                mode = (
                    'read-only' if read_only
                    else 'safe' if task.get('permission_mode') in {'safe', 'workspace-write'}
                    else 'yolo'
                )
                created_at_val = task.get('created_at') or harness.now()
                last_resumed_at_val = task.get('last_activity_at') or task.get('finished_at') or task.get('created_at') or harness.now()
                use_worktree = bool(wt_dir)
                state_data = {
                    'agent': cur_agent,
                    'name': session_name,
                    'tmux_session': session_name,
                    'native_session_id': native_id,
                    'conversation_id': native_id if cur_agent == 'agy' else None,
                    'session_id': native_id if cur_agent in {'cmd', 'claude'} else None,
                    'codex_session_id': native_id if cur_agent == 'codex' else None,
                    'display_name': display_name,
                    'codex_display_name': display_name if cur_agent == 'codex' else None,
                    'project': str(Path(effective_proj).resolve()),
                    'created_at': created_at_val,
                    'last_resumed_at': last_resumed_at_val,
                    'mode': mode,
                    'model': task.get('model') or None,
                    'reasoning_effort': task.get('reasoning_effort'),
                    'service_tier': task.get('service_tier'),
                    'native_path': resolved_native,
                    'worktree': str(Path(wt_dir).resolve()) if use_worktree else None,
                    'worktree_branch': task.get('branch') if use_worktree else None,
                    'base_repo': str(Path(task['project_path']).resolve()) if use_worktree and task.get('project_path') else None,
                }
                try:
                    target_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                    write_terminal_state(state_file, state_data)
                    changed = True
                    db.execute('INSERT OR IGNORE INTO conversation_meta(task_id) VALUES (?)', (task['id'],))
                    db.execute('UPDATE conversation_meta SET scx_name=?,session_name=?,native_path=COALESCE(native_path,?) WHERE task_id=?',
                               (session_name, session_name, resolved_native, task['id']))
                except OSError as err:
                    logger.warning("Failed to write terminal state file for %s: %s", task['id'], err)
    return changed


def discover():
    with LOCK:
        sync_hub_terminal_records()
        # Drop the short-lived terminal/tmux snapshots without wiping the negative native_path cache.
        _invalidate_short_terminal_caches()
        records = list(terminal_records())
        if not records:
            return
        with harness.db() as db:
            tasks_by_id = {}
            tasks_by_agent_native = {}
            for row in db.execute('SELECT id,agent,native_session_id,created_at FROM tasks ORDER BY created_at ASC'):
                task_row = dict(row)
                tasks_by_id[task_row['id']] = task_row
                if task_row['native_session_id']:
                    tasks_by_agent_native.setdefault((task_row['agent'], task_row['native_session_id']), task_row['id'])
            meta_by_task = {
                row['task_id']: dict(row)
                for row in db.execute('SELECT task_id,scx_name,native_path,import_error FROM conversation_meta')
            }
            tasks_by_agent_scx = {}
            for row in db.execute('''
                SELECT t.agent, m.scx_name, t.id FROM tasks t
                JOIN conversation_meta m ON t.id = m.task_id
                WHERE m.scx_name IS NOT NULL
                ORDER BY t.created_at ASC
            '''):
                tasks_by_agent_scx.setdefault((row['agent'], row['scx_name']), row['id'])
            projects_by_path = {row['path']: row['id'] for row in db.execute('SELECT id,path FROM projects')}

            in_tx = False

            def ensure_tx():
                nonlocal in_tx
                if not in_tx:
                    if db.in_transaction:
                        db.commit()
                    db.execute('BEGIN IMMEDIATE')
                    in_tx = True

            for record in records:
                agent = record['agent']
                native_id, project = record['native_session_id'], record['project']
                runner = record['runner']
                task_id = runner + '-' + native_id

                found_id = tasks_by_agent_native.get((agent, native_id))
                if not found_id and task_id in tasks_by_id:
                    found_id = task_id
                if not found_id:
                    found_id = tasks_by_agent_scx.get((agent, record['name']))

                if found_id:
                    existing_task = tasks_by_id[found_id]
                    if existing_task['native_session_id'] != native_id:
                        ensure_tx()
                        db.execute('UPDATE tasks SET native_session_id=? WHERE id=?', (native_id, found_id))
                        existing_task['native_session_id'] = native_id
                        tasks_by_agent_native.setdefault((agent, native_id), found_id)
                    meta = meta_by_task.get(found_id)
                    if meta is None:
                        ensure_tx()
                        db.execute('INSERT OR IGNORE INTO conversation_meta(task_id,scx_name) VALUES (?,?)', (found_id, record['name']))
                        meta = {'task_id': found_id, 'scx_name': record['name'], 'native_path': None, 'import_error': None}
                        meta_by_task[found_id] = meta
                        tasks_by_agent_scx.setdefault((agent, record['name']), found_id)
                    elif meta.get('scx_name') != record['name']:
                        ensure_tx()
                        db.execute('UPDATE conversation_meta SET scx_name=? WHERE task_id=?', (record['name'], found_id))
                        meta['scx_name'] = record['name']
                        tasks_by_agent_scx.setdefault((agent, record['name']), found_id)
                    # Check existing meta validity FIRST before scanning the filesystem.
                    if not is_valid_native_path(meta.get('native_path'), native_id):
                        resolved = resolve_native_path(native_id, project, agent=agent)
                        if resolved:
                            ensure_tx()
                            db.execute(
                                'UPDATE conversation_meta SET native_path=?,native_offset=0,import_error=NULL WHERE task_id=?',
                                (resolved, found_id),
                            )
                            meta['native_path'] = resolved
                            meta['import_error'] = None
                    if meta.get('import_error') == 'Saved terminal history is unavailable.' and agent != 'codex':
                        ensure_tx()
                        db.execute('UPDATE conversation_meta SET import_error=NULL WHERE task_id=?', (found_id,))
                        meta['import_error'] = None
                    continue

                ensure_tx()
                project_id = projects_by_path.get(project)
                if not project_id:
                    project_id = 'terminal-' + hashlib.sha256(project.encode()).hexdigest()[:12]
                    db.execute(
                        'INSERT INTO projects(id,name,path,created_at) VALUES (?,?,?,?)',
                        (project_id, Path(project).name or project, project, harness.now()),
                    )
                    projects_by_path[project] = project_id
                read_only = record['mode'] == 'read-only'
                permission = 'read-only' if read_only else ('workspace-write' if record['mode'] == 'safe' else 'yolo')
                created_at = record.get('created_at') or harness.now()
                db.execute('''INSERT OR IGNORE INTO tasks(id,project_id,project_path,agent,native_session_id,prompt,
                    created_at,status,log_path,read_only,model,permission_mode,reasoning_effort,service_tier)
                    VALUES (?,?,?,?,?,?,?,'finished',?,?,?,?,?,?)''',
                    (task_id, project_id, project, agent, native_id, record.get('display_name') or record['name'],
                     created_at, str(harness.LOG_DIR / (task_id + '.log')),
                     int(read_only), record.get('model'), permission,
                     record.get('reasoning_effort'), record.get('service_tier')))
                resolved = resolve_native_path(native_id, project, agent=agent)
                stored_native = resolved or ('' if agent == 'codex' else None)
                db.execute('INSERT OR IGNORE INTO conversation_meta(task_id,scx_name,native_path) VALUES (?,?,?)',
                           (task_id, record['name'], stored_native))
                tasks_by_id[task_id] = {
                    'id': task_id, 'agent': agent, 'native_session_id': native_id, 'created_at': created_at,
                }
                tasks_by_agent_native.setdefault((agent, native_id), task_id)
                tasks_by_agent_scx.setdefault((agent, record['name']), task_id)
                meta_by_task[task_id] = {
                    'task_id': task_id, 'scx_name': record['name'], 'native_path': stored_native, 'import_error': None,
                }


def native_call_from_db(db, task_id, call_id):
    return native_import.native_call_from_db(db, task_id, call_id)


def native_message(record, task_id=None, db=None):
    return native_import.native_message(_conv(), record, task_id, db)


def native_message_text(record):
    return native_import.native_message_text(record)


def claude_message_parts(record):
    return native_import.claude_message_parts(record)


def native_history_path(task):
    return native_import.native_history_path(_conv(), task)


def native_prompt_delivered(task, prompt, offset=0):
    return native_import.native_prompt_delivered(_conv(), task, prompt, offset)


def native_history_size(task):
    return native_import.native_history_size(_conv(), task)

def reconcile_request_delivery(row):
    """Mark a pending/uncertain SCX request delivered from native evidence only."""
    if not row or not row['task_id'] or not row['prompt'] or row['native_offset'] is None:
        return False
    try:
        task = harness.get_task(row['task_id'])
        offset = int(row['native_offset'])
        if native_history_size(task) < offset:
            return False
        delivered = native_prompt_delivered(task, row['prompt'], offset)
    except (KeyError, TypeError, ValueError, OSError):
        return False
    if delivered:
        mark_request_delivered(row['id'], task['id'])
    return delivered


def request_provably_unsent(row):
    """True when a failed send left the native transcript byte-for-byte untouched.

    A prompt that never reached the agent writes nothing, so retrying it under the same
    request id cannot duplicate a delivered turn. If the transcript moved at all, the
    attempt may still land and the request stays unconfirmed.
    """
    if not row or not row['task_id'] or row['native_offset'] is None:
        return False
    try:
        task = harness.get_task(row['task_id'])
        path = native_history_path(task)
        return bool(path) and Path(path).stat().st_size == int(row['native_offset'])
    except (KeyError, TypeError, ValueError, OSError):
        return False


def wait_for_prompt_delivery(task, prompt, offset=0, timeout=None):
    return native_import.wait_for_prompt_delivery(_conv(), task, prompt, offset=offset, timeout=timeout)

def touch_activity(task_id, timestamp=None):
    value = timestamp or harness.now()
    with harness.db() as db:
        db.execute('INSERT OR IGNORE INTO conversation_meta(task_id) VALUES (?)', (task_id,))
        db.execute('UPDATE conversation_meta SET last_activity_at=? WHERE task_id=?', (value, task_id))


def json_object(value):
    if isinstance(value, dict):
        return value
    try:
        decoded = json.loads(value)
        return decoded if isinstance(decoded, dict) else {}
    except (TypeError, ValueError):
        return {}


def stored_prompt(db, task_id):
    """The question or confirmation this conversation is currently waiting on."""
    row = db.execute('SELECT pending_prompt FROM conversation_meta WHERE task_id=?', (task_id,)).fetchone()
    return json_object(row['pending_prompt']) if row and row['pending_prompt'] else None


def store_prompt(db, task_id, prompt):
    db.execute('INSERT OR IGNORE INTO conversation_meta(task_id) VALUES (?)', (task_id,))
    if prompt:
        db.execute(
            'UPDATE conversation_meta SET pending_prompt=?, dismissed_prompt=NULL WHERE task_id=?',
            (json.dumps(redacted_json_value(prompt), ensure_ascii=False), task_id),
        )
    else:
        db.execute('UPDATE conversation_meta SET pending_prompt=NULL WHERE task_id=?', (task_id,))


def clear_pending_prompt(task_id):
    """Clear any waiting question or attention prompt when new work starts or completes."""
    hub_prompts.discard_for_task(task_id)
    with harness.db() as db:
        row = db.execute(
            'SELECT native_activity, attention_reason FROM conversation_meta WHERE task_id=?',
            (task_id,),
        ).fetchone()
        if not row:
            return
        next_activity = 'idle' if row['native_activity'] == 'pending' else row['native_activity']
        next_attention = row['attention_reason']
        if next_attention:
            try:
                parsed = json.loads(next_attention)
            except (ValueError, TypeError):
                parsed = None
            if not isinstance(parsed, dict) or parsed.get('type') != 'error':
                next_attention = None
        db.execute(
            'UPDATE conversation_meta SET pending_prompt=NULL, dismissed_prompt=NULL, native_activity=?, attention_reason=? WHERE task_id=?',
            (next_activity, next_attention, task_id),
        )


def open_question(db, task_id, name, arguments, call_id):
    """Hold a question open until its result arrives; True when it was hosted.

    The call itself emits nothing: the Hub shows the question while it waits and
    the answered record when the result lands.
    """
    prompt = interactive.question_prompt(name, arguments, call_id)
    if db is None or not prompt or not prompt.get('id'):
        return False
    store_prompt(db, task_id, prompt)
    return True


def close_question(db, task_id, prompt_id, record, output):
    """Turn the matching tool result into the answered record; None when unrelated.

    A conversation with no attached terminal cannot have a user answer, so its
    recorded answer is marked as the agent's own default.
    """
    if db is None:
        return None
    prompt = stored_prompt(db, task_id)
    if not prompt or prompt.get('kind') != 'question' or not prompt_id or prompt.get('id') != prompt_id:
        return None
    answers = interactive.result_answers(record, output)
    store_prompt(db, task_id, None)
    row = db.execute('SELECT scx_name FROM conversation_meta WHERE task_id=?', (task_id,)).fetchone()
    return interactive.resolved_message(prompt, answers, record, assumed=not (row and row['scx_name']))


def hub_task_for_session(session):
    """The conversation an agent's Hub session name belongs to, or None."""
    if not isinstance(session, str) or not re.fullmatch(SCX_NAME_PATTERN, session):
        return None
    for refresh in (False, True):
        with harness.db() as db:
            row = db.execute('SELECT task_id FROM conversation_meta WHERE scx_name=?', (session,)).fetchone()
        if row:
            return get(row['task_id'])
        if refresh:
            break
        discover()
    return None


def hub_task_for_id(task_id):
    """The conversation a Hub task id names, or None when it is unknown."""
    if not isinstance(task_id, str) or not task_id:
        return None
    try:
        return get(task_id)
    except ValueError:
        return None


def create_hub_prompt(session, questions, call_id='', task_id=None):
    """Host an agent's question asked through the Hub tool; returns (task, prompt).

    A terminal session is routed by its Hub session name; a headless task has no
    pane, so it routes by the task id the Hub handed it. Either way the prompt id
    is the drawer's prompt id, so answering it through the normal conversations
    route resolves the waiting tool call in hub_prompts.
    """
    task = hub_task_for_id(task_id) if task_id else hub_task_for_session(session)
    if task is None:
        raise ValueError('Unknown Hub session; this question cannot be routed')
    prompt = interactive.prompt_from_questions({'questions': questions}, call_id or hub_prompts.new_id())
    if not prompt or not interactive.answerable(prompt):
        raise ValueError('A question with one to nine options is required')
    prompt['transport'] = HUB_PROMPT_TRANSPORT
    hub_prompts.register(prompt['id'], task['id'], prompt)
    with harness.db() as db:
        store_prompt(db, task['id'], prompt)
    hub_notify.notify(task['id'])
    return task, prompt


def answer_hub_prompt(task, prompt_id, choice):
    """Answer a Hub-tool question: deliver the choice to the waiting tool call."""
    with harness.db() as db:
        prompt = stored_prompt(db, task['id'])
    if not prompt or prompt.get('id') != prompt_id or prompt.get('transport') != HUB_PROMPT_TRANSPORT:
        raise ValueError('That question is no longer waiting for an answer')
    if not interactive.answerable(prompt):
        raise ValueError(interactive.blocked_reason(prompt))
    options = prompt['questions'][0]['options']
    if isinstance(choice, bool) or not isinstance(choice, int) or not 0 <= choice < len(options):
        raise ValueError('Choose one of the answers this question offered')
    answers = [{'question': prompt['questions'][0]['question'], 'answer': options[choice]['label']}]
    if hub_prompts.answer(prompt_id, answers) is None:
        with harness.db() as db:
            store_prompt(db, task['id'], None)
        clear_pending_prompt(task['id'])
        hub_notify.notify(task['id'])
        raise ValueError('That question is no longer waiting for an answer')
    record = interactive.resolved_message(prompt, answers, {})
    with harness.db() as db:
        store_prompt(db, task['id'], None)
        db.execute('INSERT INTO events(task_id,created_at,stream,text) VALUES (?,?,?,?)',
                   (task['id'], harness.now(), 'native',
                    json.dumps(redacted_json_value(record), ensure_ascii=False)))
    hub_notify.notify(task['id'])
    wake_queue_dispatcher()


def mark_agent_done(session, task_id=None, summary=''):
    """Record that an agent declared its own work finished through the Hub tool.

    This declaration - not a turn ending or a process exiting - is the Hub's
    authoritative 'done' signal, so the Hub never calls work finished that the
    agent did not. Work resuming clears it again (see clear_agent_done).
    """
    task = hub_task_for_id(task_id) if task_id else hub_task_for_session(session)
    if task is None:
        raise ValueError('Unknown Hub session; this completion cannot be routed')
    if task.get('archived_at'):
        raise ValueError('Restore the conversation before marking it done')
    note = interactive.compact(harness.redact(str(summary or '')), interactive.TEXT_MAX)
    clear_pending_prompt(task['id'])
    with harness.db() as db:
        db.execute('INSERT OR IGNORE INTO conversation_meta(task_id) VALUES (?)', (task['id'],))
        db.execute('UPDATE conversation_meta SET agent_done_at=?, agent_done_summary=? WHERE task_id=?',
                   (harness.now(), note or None, task['id']))
        db.execute('INSERT INTO events(task_id,created_at,stream,text) VALUES (?,?,?,?)',
                   (task['id'], harness.now(), 'system',
                    'Agent marked the work done' + (f': {note}' if note else '')))
    hub_notify.notify(task['id'])
    wake_queue_dispatcher()
    updated = get(task['id'])
    return {'taskId': task['id'], 'agent_done_at': updated.get('agent_done_at'),
            'agent_done_summary': updated.get('agent_done_summary')}


def _input_after_declaration(input_stamp, done_stamp):
    """Whether newly read user input is newer than the agent's completion declaration."""
    if not done_stamp or not input_stamp:
        return True
    input_time, done_time = parse_timestamp(input_stamp), parse_timestamp(done_stamp)
    if input_time is None or done_time is None:
        return input_stamp >= done_stamp
    return input_time >= done_time


def clear_agent_done(task_id):
    """A turn resumed, so a previous completion declaration no longer stands."""
    with harness.db() as db:
        db.execute('UPDATE conversation_meta SET agent_done_at=NULL, agent_done_summary=NULL WHERE task_id=?',
                   (task_id,))


SPAWN_ROLES = frozenset({'agent', 'subagent'})
SPAWN_KINDS = frozenset({'task', 'session'})
SPAWN_ACCESS = frozenset({'read-only', 'workspace-write', 'auto-accept', 'accept-edits', 'plan'})
SPAWN_MODEL_PATTERN = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:/-]{0,119}')
SPAWN_RESULT_MAX = 4000


def spawn_limits():
    """Process-wide recursion and fan-out guards, all overridable by env."""
    def number(key, default, minimum=0):
        try:
            value = int(os.environ.get(key, default))
        except (TypeError, ValueError):
            return default
        return max(minimum, value)
    return {
        'enabled': str(os.environ.get('AGENT_HUB_SPAWN', '1')).strip().lower() not in {'0', 'false', 'no', 'off'},
        'max_depth': number('AGENT_HUB_SPAWN_MAX_DEPTH', 2, 0),
        'max_children': number('AGENT_HUB_SPAWN_MAX_CHILDREN', 6, 1),
        'max_active': number('AGENT_HUB_SPAWN_MAX_ACTIVE', 8, 1),
        'wait_max': number('AGENT_HUB_SPAWN_WAIT_MAX', 900, 1),
    }


def spawn_caller(session, task_id):
    """The conversation an agent's Hub identity names; it must exist and be live."""
    task = hub_task_for_id(task_id) if task_id else hub_task_for_session(session)
    if task is None:
        raise ValueError('Unknown Hub session; this agent cannot be identified')
    if task.get('archived_at'):
        raise ValueError('Restore the conversation before spawning an agent')
    return task


def spawn_access(agent, access):
    """Map an agent-facing access name onto readOnly/permissionMode.

    YOLO is unreachable from here on purpose: a writing child must name
    workspace-write (Codex), auto-accept (Command Code), or accept-edits
    (Antigravity/Claude), which never falls through to the Codex default -> YOLO path.
    """
    if access == 'read-only':
        return True, 'read-only'
    if access == 'plan':
        return True, 'plan'
    if access == 'workspace-write':
        if agent != 'codex':
            raise ValueError('workspace-write access is only available to Codex')
        return False, 'workspace-write'
    if access == 'auto-accept':
        if agent != 'cmd':
            raise ValueError('auto-accept access is only available to Command Code')
        return False, 'auto-accept'
    if access == 'accept-edits':
        if agent not in {'agy', 'claude'}:
            raise ValueError('accept-edits access is only available to Antigravity or Claude')
        return False, 'accept-edits'
    raise ValueError('Choose a supported access level')


def spawn_agent(session, caller_task_id, data):
    """Create a task or named session on behalf of a Hub-run agent.

    Reuses the regular create path so validation, idempotency, and notification
    behavior stay identical; the child is then annotated with its lineage.
    """
    if not isinstance(data, dict):
        raise ValueError('A spawn request body is required')
    limits = spawn_limits()
    if not limits['enabled']:
        raise ValueError('Agent spawning is disabled')
    role = data.get('role') or 'subagent'
    kind = data.get('kind') or 'task'
    if role not in SPAWN_ROLES:
        raise ValueError('role must be agent or subagent')
    if kind not in SPAWN_KINDS:
        raise ValueError('kind must be task or session')
    access = data.get('access') or 'read-only'
    if access not in SPAWN_ACCESS:
        raise ValueError('Choose a supported access level')
    prompt = data.get('prompt')
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError('A prompt is required')
    prompt = prompt.strip()
    context = data.get('context')
    if context is not None:
        if not isinstance(context, str):
            raise ValueError('context must be text')
        if context.strip():
            prompt = context.strip() + '\n\n' + prompt
    if len(prompt) > 32_000:
        raise ValueError('Prompt is too long')
    request_id = data.get('requestId')
    if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 200:
        raise ValueError('A requestId is required')
    files = data.get('files') or []
    if not isinstance(files, list) or len(files) > 50 or any(not isinstance(item, str) for item in files):
        raise ValueError('files must be a list of paths')

    with LOCK:
        caller = spawn_caller(session, caller_task_id)
        agent = data.get('agent') or caller.get('agent') or 'codex'
        if agent == 'cmdc':
            agent = 'cmd'
        harness.validate_agent(agent)
        read_only, permission_mode = spawn_access(agent, access)
        # Only inherit a model from an identical runtime: another agent's model id
        # is not portable, so a cross-agent child takes its own default instead.
        model = data.get('model')
        if model is None and agent == caller.get('agent'):
            model = caller.get('model')
        if model is not None and (not isinstance(model, str) or not SPAWN_MODEL_PATTERN.fullmatch(model)):
            raise ValueError('Choose a valid model')
        explicit_effort = data.get('effort') is not None
        effort = data.get('effort')
        if effort is None and agent == caller.get('agent'):
            effort = caller.get('reasoning_effort')
        try:
            effort = harness.normalize_agent_effort(agent, effort)
        except ValueError:
            if explicit_effort:
                raise
            effort = None
        speed = data.get('speed')
        if speed is not None:
            if agent != 'codex':
                raise ValueError('Speed is only supported for Codex agents')
            speed = harness.normalize_service_tier(speed)
        elif agent == 'codex':
            speed = caller.get('service_tier')
        project_id = data.get('projectId') or caller.get('project_id')
        if not isinstance(project_id, str) or not project_id.strip():
            raise ValueError('Choose a project')
        project = harness.get_project(project_id.strip())
        if project['id'] == EXTERNAL_PROJECT_ID or project['id'] in HIDDEN_PROJECT_IDS or not project.get('path'):
            raise ValueError('Choose a registered project for a spawned agent')
        depth = int(caller.get('spawn_depth') or 0) + 1
        if depth > limits['max_depth']:
            raise ValueError('This agent cannot spawn that deep. Ask the user to start it directly.')
        with harness.db() as db:
            children = db.execute(
                'SELECT COUNT(*) FROM conversation_meta m LEFT JOIN tasks t ON t.id=m.task_id '
                'WHERE m.parent_task_id=? AND m.archived_at IS NULL AND t.archived_at IS NULL',
                (caller['id'],),
            ).fetchone()[0]
            active = db.execute(
                "SELECT COUNT(*) FROM conversation_meta m JOIN tasks t ON t.id=m.task_id "
                "WHERE m.parent_task_id IS NOT NULL AND m.archived_at IS NULL "
                "AND t.status IN ('queued','running','waiting')",
            ).fetchone()[0]
        if children >= limits['max_children']:
            raise ValueError('This conversation already has the maximum number of spawned agents')
        if active >= limits['max_active']:
            raise ValueError('Too many spawned agents are active. Wait for one to finish.')

        payload = {
            'agent': agent,
            'projectId': project['id'],
            'prompt': prompt,
            'readOnly': read_only,
            'permissionMode': permission_mode,
            'requestId': 'spawn-' + hashlib.sha256(f"{caller['id']}:{request_id}".encode()).hexdigest()[:32],
        }
        if kind == 'session':
            payload['name'] = data.get('name') or AUTO_SESSION_NAME
        if model is not None:
            payload['model'] = model
        if effort is not None:
            payload['reasoningEffort'] = effort
        if speed is not None:
            payload['serviceTier'] = speed
    # Create outside this lock. mutate() acquires it itself and releases it around
    # the slow start; an outer acquisition here would keep the listing blocked for
    # the whole terminal/session start instead.
    child = mutate(None, 'create', payload)
    with LOCK:
        settings = json.dumps({
            'role': role, 'kind': kind, 'agent': agent, 'projectId': project['id'],
            'model': model, 'effort': effort, 'speed': speed, 'access': access,
        }, sort_keys=True)
        with harness.db() as db:
            db.execute('INSERT OR IGNORE INTO conversation_meta(task_id) VALUES (?)', (child['id'],))
            db.execute(
                'UPDATE conversation_meta SET parent_task_id=?,spawn_role=?,spawn_kind=?,spawn_depth=?,'
                'spawn_origin=?,spawn_settings=? WHERE task_id=?',
                (caller['id'], role, kind, depth, caller['id'], settings, child['id']),
            )
        if files:
            try:
                harness.claim_files(project['id'], child['id'], files)
            except Exception as error:
                logger.warning('Could not claim files for spawned agent %s: %s', child['id'], error)
        harness.append_event(caller['id'], 'system',
                             f'Spawned {role} {child["id"]} ({agent}, {kind}, {access})')
        hub_notify.notify(caller['id'])
    invalidate_listing_snapshot()
    result = _spawn_result(get(child['id'], sync=False))
    wait_seconds = data.get('waitSeconds')
    if isinstance(wait_seconds, (int, float)) and not isinstance(wait_seconds, bool) and wait_seconds > 0:
        result = _spawn_wait(child['id'], wait_seconds, limits['wait_max'])
    return result


def _spawn_result(child, waited_seconds=None):
    """A bounded status/result for a spawned agent; never the whole transcript."""
    answer = latest_assistant_answer(child['id'])
    result = child.get('agent_done_summary')
    if not result and answer and answer.get('text'):
        result = answer['text']
    if not result and child.get('checkpoint_text'):
        checkpoint = child['checkpoint_text']
        result = checkpoint.split('\n\n', 1)[-1] if '\n\n' in checkpoint else checkpoint
    if not result and child.get('error'):
        result = child['error']
    done = bool(child.get('agent_done_at')) or child.get('status') in {'finished', 'failed', 'stopped'}
    payload = {
        'taskId': child['id'],
        'title': child.get('title'),
        'role': child.get('spawn_role'),
        'kind': child.get('spawn_kind'),
        'agent': child.get('agent'),
        'model': child.get('model'),
        'effort': child.get('reasoning_effort'),
        'speed': child.get('service_tier'),
        'status': child.get('status'),
        'activityStatus': child.get('activity_status'),
        'done': done,
        'agentDone': bool(child.get('agent_done_at')),
        'summary': child.get('summary'),
        'result': harness.redact(str(result or ''))[:SPAWN_RESULT_MAX],
        'commitSha': child.get('commit_sha'),
        'prUrl': child.get('pr_url'),
        'error': child.get('error'),
        'archived': bool(child.get('archived_at')),
        'parentTaskId': child.get('parent_task_id'),
        'createdAt': child.get('created_at'),
        'finishedAt': child.get('finished_at'),
    }
    if waited_seconds is not None:
        payload['waitedSeconds'] = waited_seconds
    return payload


def _spawn_wait(child_id, seconds, limit):
    seconds = max(0, min(int(seconds), limit))
    started = time.monotonic()
    while True:
        child = get(child_id, sync=False)
        result = _spawn_result(child, round(time.monotonic() - started))
        if result['done'] or time.monotonic() - started >= seconds:
            return result
        time.sleep(0.5)


def spawn_status(session, caller_task_id, child_id):
    """Status and a bounded result for one child, authorized by its spawner."""
    caller = spawn_caller(session, caller_task_id) if (session or caller_task_id) else None
    if not isinstance(child_id, str) or not child_id:
        raise ValueError('A spawned agent id is required')
    try:
        child = get(child_id, sync=False)
    except ValueError:
        raise ValueError('Unknown spawned agent') from None
    if caller is not None and child.get('parent_task_id') != caller['id']:
        raise ValueError('That agent was not spawned by this conversation')
    if caller is None and not child.get('parent_task_id'):
        raise ValueError('That conversation was not spawned by an agent')
    return _spawn_result(child)


def spawn_list(session, caller_task_id):
    """The caller's children, or every spawned conversation for the human UI."""
    caller = spawn_caller(session, caller_task_id) if (session or caller_task_id) else None
    with harness.db() as db:
        if caller is not None:
            rows = db.execute(
                'SELECT task_id FROM conversation_meta WHERE parent_task_id=? ORDER BY task_id',
                (caller['id'],),
            ).fetchall()
        else:
            rows = db.execute(
                'SELECT task_id FROM conversation_meta WHERE parent_task_id IS NOT NULL ORDER BY task_id'
            ).fetchall()
    agents = []
    for row in rows:
        try:
            agents.append(_spawn_result(get(row['task_id'], sync=False)))
        except ValueError:
            continue
    return {'agents': agents}


SUBAGENT_ID_PATTERN = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,159}')
SWARM_BOARD_SUBAGENT_ID = '__swarm_board__'
_subagent_file_cache = {}
_subagent_file_cache_lock = threading.Lock()
_AGY_SYSTEM_MSG_RE = re.compile(
    r'<SYSTEM_MESSAGE>\s*\[Message\]\s+timestamp=(\S+)\s+sender=(\S+)\s+priority=(\S+)\s+content=([\s\S]*?)\s*</SYSTEM_MESSAGE>'
)


def _iso_from_mtime(path: Path) -> str | None:
    try:
        return dt.datetime.fromtimestamp(path.stat().st_mtime, dt.timezone.utc).isoformat().replace('+00:00', 'Z')
    except OSError:
        return None


def _unwrap_agy_arg(value):
    if isinstance(value, str) and len(value) >= 2 and value.startswith('"') and value.endswith('"'):
        try:
            return json.loads(value)
        except Exception:
            return value[1:-1]
    return value


def _agy_brain_dir(task: dict, meta: dict | None = None) -> Path | None:
    meta = meta or {}
    path = meta.get('native_path') or task.get('native_path')
    if not path and task.get('native_session_id'):
        path = resolve_native_path(
            task.get('native_session_id'),
            task.get('worktree') or meta.get('session_project_path') or task.get('project_path'),
            agent='agy',
        )
    if isinstance(path, str) and path:
        p = Path(path)
        if p.name in {'transcript.jsonl', 'transcript_full.jsonl'} and p.parent.name == 'logs' and p.parent.parent.name == '.system_generated':
            brain_dir = p.parents[2]
            if brain_dir.is_dir():
                return brain_dir
    native_id = task.get('native_session_id')
    if isinstance(native_id, str) and SUBAGENT_ID_PATTERN.fullmatch(native_id):
        brain_dir = Path.home() / '.gemini/antigravity-cli/brain' / native_id
        if brain_dir.is_dir():
            return brain_dir
    return None


def _claude_subagents_dir(task: dict, meta: dict | None = None) -> Path | None:
    meta = meta or {}
    path = meta.get('native_path') or task.get('native_path')
    if not path and task.get('native_session_id'):
        path = resolve_native_path(
            task.get('native_session_id'),
            task.get('worktree') or meta.get('session_project_path') or task.get('project_path'),
            agent='claude',
        )
    if isinstance(path, str) and path:
        p = Path(path)
        if p.suffix == '.jsonl':
            sub_dir = p.with_suffix('') / 'subagents'
            if sub_dir.is_dir():
                return sub_dir
    native_id = task.get('native_session_id')
    if isinstance(native_id, str) and SUBAGENT_ID_PATTERN.fullmatch(native_id) and CLAUDE_PROJECTS_DIR.is_dir():
        for candidate in CLAUDE_PROJECTS_DIR.glob(f'*/{native_id}/subagents'):
            if candidate.is_dir():
                return candidate
    return None


def _parse_agy_subagent_transcript(transcript_path: Path, full_mode: bool = False) -> dict:
    mtime_ns, size = 0, 0
    try:
        st = transcript_path.stat()
        mtime_ns, size = st.st_mtime_ns, st.st_size
    except OSError:
        return {
            'model': None, 'created_at': None, 'updated_at': None,
            'message_count': 0, 'tool_count': 0, 'prompt': '', 'summary': '',
            'last_type': None, 'last_status': None, 'last_tools': [],
            'last_has_content': False, 'has_done_post': False,
            'has_send_message': False, 'has_error': False, 'messages': [],
        }

    cache_key = ('agy', str(transcript_path), mtime_ns, size)
    if not full_mode:
        with _subagent_file_cache_lock:
            cached = _subagent_file_cache.get(cache_key)
            if cached is not None:
                return cached

    full_lines = None
    full_path = transcript_path.with_name('transcript_full.jsonl')

    def get_full_record(line_idx: int, fallback: dict) -> dict:
        nonlocal full_lines
        if not full_mode or not fallback.get('truncated_fields'):
            return fallback
        if full_lines is None:
            try:
                full_lines = full_path.read_text(encoding='utf-8', errors='replace').splitlines() if full_path.is_file() else []
            except OSError:
                full_lines = []
        if 0 <= line_idx < len(full_lines):
            try:
                parsed = json.loads(full_lines[line_idx])
                if isinstance(parsed, dict):
                    return parsed
            except (ValueError, TypeError):
                pass
        return fallback

    model = None
    created_at = None
    updated_at = None
    message_count = 0
    tool_count = 0
    prompt = ''
    latest_report = ''
    latest_tool_summary = ''
    last_type = None
    last_status = None
    last_tools = []
    last_has_content = False
    has_done_post = False
    has_send_message = False
    has_error = False
    messages = []
    next_id = 1

    try:
        raw_lines = transcript_path.read_text(encoding='utf-8', errors='replace').splitlines()
    except OSError:
        raw_lines = []

    for idx, line in enumerate(raw_lines):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except (ValueError, TypeError):
            continue
        if not isinstance(record, dict):
            continue

        rtype = record.get('type')
        if rtype in {'USER_INPUT', 'SYSTEM_MESSAGE', 'PLANNER_RESPONSE'} and full_mode and record.get('truncated_fields'):
            record = get_full_record(idx, record)

        stamp = record.get('created_at') or record.get('timestamp')
        if isinstance(stamp, str) and stamp:
            if created_at is None:
                created_at = stamp
            updated_at = stamp
        if isinstance(record.get('model'), str) and record['model'].strip():
            model = record['model'].strip()

        last_type = rtype
        last_status = record.get('status')
        calls = record.get('tool_calls') if isinstance(record.get('tool_calls'), list) else []
        last_tools = [c.get('name') for c in calls if isinstance(c, dict) and c.get('name')]
        last_has_content = bool((record.get('content') or '').strip())

        if rtype == 'USER_INPUT':
            content = record.get('content') or ''
            m = re.search(r'<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>', content, re.DOTALL)
            text = m.group(1).strip() if m else content.strip()
            if text and not text.startswith(('SAGENT bootstrap:', 'SCX bootstrap:')):
                if not prompt:
                    prompt = text
                message_count += 1
                if full_mode:
                    messages.append({
                        'id': next_id,
                        'role': 'user',
                        'text': harness.redact(text),
                        'created_at': stamp or created_at or harness.now(),
                    })
                    next_id += 1

        elif rtype == 'SYSTEM_MESSAGE':
            content = record.get('content') or ''
            m = _AGY_SYSTEM_MSG_RE.search(content)
            if m:
                msg_ts, sender, _prio, body = m.group(1), m.group(2), m.group(3), m.group(4).strip()
                if not re.search(r'/task-\d+$', sender) and not body.startswith('[swarm] new board message'):
                    if not prompt:
                        prompt = body
                    message_count += 1
                    if full_mode:
                        messages.append({
                            'id': next_id,
                            'role': 'user',
                            'text': harness.redact(body),
                            'created_at': msg_ts or stamp or created_at or harness.now(),
                        })
                        next_id += 1

        elif rtype == 'ERROR_MESSAGE':
            has_error = True
            err_msg = str(record.get('content') or record.get('error') or 'Subagent error').strip()
            if err_msg:
                latest_report = err_msg
                if full_mode:
                    messages.append({
                        'id': next_id,
                        'role': 'error',
                        'text': harness.redact(err_msg),
                        'created_at': stamp or updated_at or harness.now(),
                    })
                    next_id += 1

        elif rtype == 'PLANNER_RESPONSE':
            content = (record.get('content') or '').strip()
            if content and content not in {'SAGENT_READY', 'SCX_READY'}:
                latest_report = content
                message_count += 1
                if full_mode:
                    messages.append({
                        'id': next_id,
                        'role': 'assistant',
                        'text': harness.redact(content),
                        'created_at': stamp or updated_at or harness.now(),
                    })
                    next_id += 1

            for call_idx, call in enumerate(calls):
                if not isinstance(call, dict):
                    continue
                cname = call.get('name') or 'tool'
                raw_args = call.get('args') if isinstance(call.get('args'), dict) else {}
                args = {k: _unwrap_agy_arg(v) for k, v in raw_args.items()}
                tool_count += 1

                cmd = args.get('CommandLine') or args.get('command') or args.get('cmd')
                path_arg = args.get('AbsolutePath') or args.get('TargetFile') or args.get('Path') or args.get('path')
                query = args.get('Query') or args.get('Pattern') or args.get('query')
                norm_record = {
                    'type': 'response_item',
                    'payload': {
                        'type': 'custom_tool_call',
                        'name': cname,
                        'command': cmd,
                        'path': path_arg,
                        'query': query,
                        'arguments': args,
                        'call_id': f"{record.get('step_index', idx)}-{call_idx}-{cname}",
                    },
                }
                normalized = activity.normalize(norm_record)
                if normalized:
                    act_tool = normalized.get('activity', {}).get('tool') or cname
                    latest_tool_summary = f"{normalized.get('activity', {}).get('classification', 'Tool')}: {act_tool}"
                    if full_mode:
                        messages.append(redacted_json_value(normalized) | {
                            'id': next_id,
                            'created_at': stamp or updated_at or harness.now(),
                        })
                        next_id += 1

                if cname in {'send_message', 'post_message'}:
                    report_text = str(args.get('Message') or args.get('text') or '').strip()
                    if cname == 'send_message':
                        has_send_message = True
                    if cname == 'post_message' and '[done]' in report_text.lower():
                        has_done_post = True
                    if report_text:
                        latest_report = report_text
                        if report_text != content:
                            message_count += 1
                            if full_mode:
                                header = '**Posted to swarm board**\n\n' if cname == 'post_message' else '**Sent to coordinator**\n\n'
                                messages.append({
                                    'id': next_id,
                                    'role': 'assistant',
                                    'text': harness.redact(header + report_text),
                                    'created_at': stamp or updated_at or harness.now(),
                                })
                                next_id += 1

    if not updated_at:
        updated_at = _iso_from_mtime(transcript_path)
    if not created_at:
        created_at = updated_at
    summary = clean_summary(latest_report) or clean_summary(latest_tool_summary) or clean_summary(prompt)
    result = {
        'model': model,
        'created_at': created_at,
        'updated_at': updated_at,
        'message_count': message_count,
        'tool_count': tool_count,
        'prompt': harness.redact(prompt)[:SPAWN_RESULT_MAX] if prompt else '',
        'summary': harness.redact(summary),
        'last_type': last_type,
        'last_status': last_status,
        'last_tools': last_tools,
        'last_has_content': last_has_content,
        'has_done_post': has_done_post,
        'has_send_message': has_send_message,
        'has_error': has_error,
        'messages': messages if full_mode else [],
    }
    if not full_mode:
        with _subagent_file_cache_lock:
            if len(_subagent_file_cache) > 512:
                _subagent_file_cache.clear()
            _subagent_file_cache[cache_key] = result
    return result


def _parse_claude_subagent_transcript(jsonl_path: Path, full_mode: bool = False) -> dict:
    mtime_ns, size = 0, 0
    try:
        st = jsonl_path.stat()
        mtime_ns, size = st.st_mtime_ns, st.st_size
    except OSError:
        return {
            'model': None, 'created_at': None, 'updated_at': None,
            'message_count': 0, 'tool_count': 0, 'prompt': '', 'summary': '',
            'has_error': False, 'messages': [],
        }

    cache_key = ('claude', str(jsonl_path), mtime_ns, size)
    if not full_mode:
        with _subagent_file_cache_lock:
            cached = _subagent_file_cache.get(cache_key)
            if cached is not None:
                return cached

    model = None
    created_at = None
    updated_at = None
    message_count = 0
    tool_count = 0
    prompt = ''
    latest_report = ''
    latest_tool_summary = ''
    has_error = False
    messages = []
    next_id = 1

    try:
        raw_lines = jsonl_path.read_text(encoding='utf-8', errors='replace').splitlines()
    except OSError:
        raw_lines = []

    for idx, line in enumerate(raw_lines):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except (ValueError, TypeError):
            continue
        if not isinstance(record, dict):
            continue

        rtype = record.get('type')
        if rtype in {'api-request', 'api-request-blob', 'attachment'}:
            continue
        stamp = record.get('timestamp') or record.get('created_at')
        if isinstance(stamp, str) and stamp:
            if created_at is None:
                created_at = stamp
            updated_at = stamp
        msg_obj = record.get('message') if isinstance(record.get('message'), dict) else {}
        if isinstance(msg_obj.get('model'), str) and msg_obj['model'].strip():
            model = msg_obj['model'].strip()

        if rtype == 'user':
            texts, _, tool_results = claude_message_parts(record)
            text = '\n'.join(texts)
            text = re.sub(r'<system-reminder>.*?</system-reminder>', '', text, flags=re.DOTALL).strip()
            if (text and not tool_results and text not in {'SAGENT_READY', 'SCX_READY'}
                    and not text.startswith(('SAGENT bootstrap:', 'SCX bootstrap:', '<command-name>', '<local-command', 'Caveat: The messages below'))):
                if not prompt:
                    prompt = text
                message_count += 1
                if full_mode:
                    messages.append({
                        'id': next_id,
                        'role': 'user',
                        'text': harness.redact(text),
                        'created_at': stamp or created_at or harness.now(),
                    })
                    next_id += 1

        elif rtype == 'assistant':
            texts, tool_uses, _ = claude_message_parts(record)
            text = '\n'.join(texts).strip()
            if text and text not in {'SAGENT_READY', 'SCX_READY'} and not text.startswith(('SAGENT bootstrap:', 'SCX bootstrap:')):
                latest_report = text
                message_count += 1
                if full_mode:
                    messages.append({
                        'id': next_id,
                        'role': 'assistant',
                        'text': harness.redact(text),
                        'created_at': stamp or updated_at or harness.now(),
                    })
                    next_id += 1
            for t_idx, tool_use in enumerate(tool_uses):
                if not isinstance(tool_use, dict):
                    continue
                tool_count += 1
                tool_name = tool_use.get('name', 'tool')
                tool_input = tool_use.get('input') if isinstance(tool_use.get('input'), dict) else {}
                norm_record = {
                    'type': 'response_item',
                    'payload': {
                        'type': 'custom_tool_call',
                        'name': activity.claude_tool(tool_name),
                        'command': tool_input.get('command'),
                        'path': tool_input.get('file_path') or tool_input.get('path') or tool_input.get('notebook_path'),
                        'query': tool_input.get('pattern') or tool_input.get('query'),
                        'arguments': tool_input,
                        'call_id': tool_use.get('id', f"{record.get('uuid', idx)}-{t_idx}-{tool_name}"),
                    },
                }
                normalized = activity.normalize(norm_record)
                if normalized:
                    act_tool = normalized.get('activity', {}).get('tool') or tool_name
                    latest_tool_summary = f"{normalized.get('activity', {}).get('classification', 'Tool')}: {act_tool}"
                    if full_mode:
                        messages.append(redacted_json_value(normalized) | {
                            'id': next_id,
                            'created_at': stamp or updated_at or harness.now(),
                        })
                        next_id += 1

        elif rtype == 'result':
            subtype = str(record.get('subtype') or '')
            outcome = record.get('result')
            if record.get('is_error') or subtype.startswith('error'):
                has_error = True
                err_text = str(outcome or subtype or 'Subagent error').strip()
                latest_report = err_text
                if full_mode:
                    messages.append({
                        'id': next_id,
                        'role': 'error',
                        'text': harness.redact(err_text),
                        'created_at': stamp or updated_at or harness.now(),
                    })
                    next_id += 1
            elif isinstance(outcome, str) and outcome.strip():
                latest_report = outcome.strip()
                if full_mode and (not messages or messages[-1].get('text') != harness.redact(outcome.strip())):
                    message_count += 1
                    messages.append({
                        'id': next_id,
                        'role': 'assistant',
                        'text': harness.redact(outcome.strip()),
                        'phase': 'final_answer',
                        'created_at': stamp or updated_at or harness.now(),
                    })
                    next_id += 1

    if not updated_at:
        updated_at = _iso_from_mtime(jsonl_path)
    if not created_at:
        created_at = updated_at
    summary = clean_summary(latest_report) or clean_summary(latest_tool_summary) or clean_summary(prompt)
    result = {
        'model': model,
        'created_at': created_at,
        'updated_at': updated_at,
        'message_count': message_count,
        'tool_count': tool_count,
        'prompt': harness.redact(prompt)[:SPAWN_RESULT_MAX] if prompt else '',
        'summary': harness.redact(summary),
        'has_error': has_error,
        'messages': messages if full_mode else [],
    }
    if not full_mode:
        with _subagent_file_cache_lock:
            if len(_subagent_file_cache) > 512:
                _subagent_file_cache.clear()
            _subagent_file_cache[cache_key] = result
    return result


def _discover_agy_subagents(task: dict, meta: dict | None, parent_active: bool) -> tuple[list[dict], dict | None]:
    brain_dir = _agy_brain_dir(task, meta)
    if not brain_dir:
        return [], None
    brains_root = brain_dir.parent
    parent_cid = brain_dir.name

    swarm_dir = brain_dir / '.system_generated' / 'swarm'
    swarm_info = None
    members_by_cid = {}
    if swarm_dir.is_dir():
        members_path = swarm_dir / 'members.json'
        board_path = swarm_dir / 'board.jsonl'
        swarm_title = ''
        if members_path.is_file():
            try:
                mdata = json.loads(members_path.read_text(encoding='utf-8', errors='replace'))
                if isinstance(mdata, dict):
                    swarm_title = str(mdata.get('title') or '').strip()
                    raw_members = mdata.get('members') if isinstance(mdata.get('members'), dict) else {}
                    for rname, mval in raw_members.items():
                        if isinstance(mval, dict) and isinstance(mval.get('conversation_id'), str):
                            cid = mval['conversation_id']
                            members_by_cid[cid] = dict(mval) | {'roster_name': rname}
            except (OSError, ValueError, TypeError):
                pass
        board_count = 0
        board_updated = None
        if board_path.is_file():
            try:
                board_lines = [ln for ln in board_path.read_text(encoding='utf-8', errors='replace').splitlines() if ln.strip()]
                board_count = len(board_lines)
                board_updated = _iso_from_mtime(board_path)
            except OSError:
                pass
        if members_by_cid or board_count:
            swarm_info = {
                'title': harness.redact(swarm_title) if swarm_title else 'Swarm',
                'board_count': board_count,
                'members_count': len([m for cid, m in members_by_cid.items() if cid != parent_cid and m.get('role') != 'coordinator']),
                'updated_at': board_updated or _iso_from_mtime(members_path),
            }

    descriptors_by_cid = {}
    subagents_dir = brain_dir / '.system_generated' / 'subagents'
    if subagents_dir.is_dir():
        for sf in sorted(subagents_dir.glob('*.json')):
            try:
                sdata = json.loads(sf.read_text(encoding='utf-8', errors='replace'))
                if isinstance(sdata, dict):
                    cid = sdata.get('conversationId') or sf.stem
                    if isinstance(cid, str) and SUBAGENT_ID_PATTERN.fullmatch(cid) and cid != parent_cid:
                        descriptors_by_cid[cid] = sdata
            except (OSError, ValueError, TypeError):
                continue

    for cid, mval in members_by_cid.items():
        if cid == parent_cid or mval.get('role') == 'coordinator':
            continue
        if SUBAGENT_ID_PATTERN.fullmatch(cid) and cid not in descriptors_by_cid:
            descriptors_by_cid[cid] = {
                'conversationId': cid,
                'subagentDescriptor': {
                    'typeName': mval.get('role') or 'worker',
                    'role': f"Swarm Worker ({mval.get('roster_name') or cid[:8]})",
                },
                'state': 'SUBAGENT_STATE_KILLED' if mval.get('killed') else 'SUBAGENT_STATE_ALIVE',
            }

    items = []
    for cid, desc_data in descriptors_by_cid.items():
        member = members_by_cid.get(cid, {})
        sub_desc = desc_data.get('subagentDescriptor') if isinstance(desc_data.get('subagentDescriptor'), dict) else {}
        type_name = str(sub_desc.get('typeName') or member.get('role') or 'subagent').strip()
        role = str(sub_desc.get('role') or '').strip()
        roster_name = member.get('roster_name')
        raw_state = str(desc_data.get('state') or '').strip()
        killed = bool(member.get('killed') or member.get('phase') == 'KILLED' or raw_state == 'SUBAGENT_STATE_KILLED')
        workspaces = desc_data.get('workspaceUris') if isinstance(desc_data.get('workspaceUris'), list) else []
        workspace = member.get('workspace') or (str(workspaces[0]).removeprefix('file://') if workspaces else None)
        workspace_mode = member.get('workspace_mode')

        child_transcript = brains_root / cid / '.system_generated' / 'logs' / 'transcript.jsonl'
        parsed = _parse_agy_subagent_transcript(child_transcript, full_mode=False)
        model = parsed.get('model') or member.get('applied_model') or member.get('model') or member.get('desired_model')

        if parsed.get('has_error'):
            status, activity_status = 'failed', 'blocked'
        elif killed:
            status, activity_status = 'finished', 'done'
        elif 'swarm_wait' in (parsed.get('last_tools') or []):
            if not parent_active or parsed.get('has_done_post'):
                status, activity_status = 'finished', 'done'
            else:
                status, activity_status = 'waiting', 'pending'
        elif parsed.get('last_type') == 'PLANNER_RESPONSE' and not parsed.get('last_tools') and (parsed.get('last_has_content') or parsed.get('has_send_message')):
            status, activity_status = 'finished', 'done'
        elif parsed.get('has_send_message') and parsed.get('last_type') == 'PLANNER_RESPONSE':
            status, activity_status = 'finished', 'done'
        elif parent_active and (parsed.get('last_status') == 'RUNNING' or member.get('wake_mode') == 'working' or parsed.get('last_type') in {'SYSTEM_MESSAGE', 'USER_INPUT', 'GENERIC', 'PLANNER_RESPONSE'}):
            status, activity_status = 'running', 'working'
        else:
            status, activity_status = 'finished', 'done'

        display_title = role or (f"@{roster_name}" if roster_name else '') or type_name or cid[:12]
        items.append({
            'id': cid,
            'parent_task_id': task['id'],
            'source': 'native',
            'agent': 'agy',
            'kind': 'swarm' if (roster_name or type_name == 'worker') else 'subagent',
            'type_name': type_name,
            'role': harness.redact(role or type_name),
            'roster_name': roster_name,
            'title': harness.redact(display_title),
            'model': model,
            'effort': None,
            'status': status,
            'activity_status': activity_status,
            'state': raw_state or member.get('phase'),
            'workspace': workspace,
            'workspace_mode': workspace_mode,
            'spawn_depth': 1,
            'spawn_step': desc_data.get('spawnStepIndex'),
            'tool_use_id': f"step-{desc_data['spawnStepIndex']}" if desc_data.get('spawnStepIndex') is not None else None,
            'message_count': parsed.get('message_count', 0),
            'tool_count': parsed.get('tool_count', 0),
            'summary': parsed.get('summary') or '',
            'created_at': parsed.get('created_at') or task.get('created_at'),
            'updated_at': parsed.get('updated_at') or task.get('created_at'),
        })

    items.sort(key=lambda item: (
        0 if item['activity_status'] == 'working' else 1 if item['activity_status'] == 'pending' else 2 if item['activity_status'] == 'blocked' else 3,
        item.get('spawn_step') if isinstance(item.get('spawn_step'), int) else 999999,
        item.get('title') or '',
    ))
    return items, swarm_info


def _discover_claude_subagents(task: dict, meta: dict | None, parent_active: bool) -> list[dict]:
    sub_dir = _claude_subagents_dir(task, meta)
    if not sub_dir:
        return []
    items = []
    for meta_file in sorted(sub_dir.glob('agent-*.meta.json')):
        agent_id = meta_file.name.removeprefix('agent-').removesuffix('.meta.json')
        if not SUBAGENT_ID_PATTERN.fullmatch(agent_id):
            continue
        try:
            mdata = json.loads(meta_file.read_text(encoding='utf-8', errors='replace'))
        except (OSError, ValueError, TypeError):
            mdata = {}
        if not isinstance(mdata, dict):
            mdata = {}
        jsonl_file = sub_dir / f'agent-{agent_id}.jsonl'
        parsed = _parse_claude_subagent_transcript(jsonl_file, full_mode=False) if jsonl_file.is_file() else {}

        agent_type = str(mdata.get('agentType') or 'subagent').strip()
        description = str(mdata.get('description') or '').strip()
        model = parsed.get('model') or mdata.get('pickedEffortModel') or mdata.get('model')
        effort = mdata.get('effort')
        finished = bool(mdata.get('finished'))
        stopped = bool(mdata.get('stoppedByUser'))

        if parsed.get('has_error'):
            status, activity_status = 'failed', 'blocked'
        elif stopped:
            status, activity_status = 'stopped', 'idle'
        elif finished:
            status, activity_status = 'finished', 'done'
        elif parent_active:
            status, activity_status = 'running', 'working'
        else:
            status, activity_status = 'finished', 'done'

        display_title = description or agent_type or agent_id[:12]
        items.append({
            'id': agent_id,
            'parent_task_id': task['id'],
            'source': 'native',
            'agent': 'claude',
            'kind': 'subagent',
            'type_name': agent_type,
            'role': harness.redact(agent_type),
            'roster_name': None,
            'title': harness.redact(display_title),
            'model': model,
            'effort': effort if isinstance(effort, str) else None,
            'status': status,
            'activity_status': activity_status,
            'state': 'stopped' if stopped else ('finished' if finished else 'running'),
            'workspace': None,
            'workspace_mode': mdata.get('requestShape'),
            'spawn_depth': int(mdata.get('spawnDepth') or 1),
            'tool_use_id': mdata.get('toolUseId') if isinstance(mdata.get('toolUseId'), str) else None,
            'message_count': parsed.get('message_count', 0),
            'tool_count': parsed.get('tool_count', 0),
            'summary': parsed.get('summary') or '',
            'created_at': parsed.get('created_at') or _iso_from_mtime(meta_file) or task.get('created_at'),
            'updated_at': parsed.get('updated_at') or _iso_from_mtime(jsonl_file) or _iso_from_mtime(meta_file) or task.get('created_at'),
        })

    items.sort(key=lambda item: (
        0 if item['activity_status'] == 'working' else 1 if item['activity_status'] == 'pending' else 2 if item['activity_status'] == 'blocked' else 3,
        item.get('created_at') or '',
        item.get('title') or '',
    ))
    return items


def native_subagents_overview(task: dict, meta: dict | None = None, *, terminal_live: bool = False) -> tuple[list[dict], dict | None]:
    """Discover native subagents and optional swarm metadata for an Antigravity or Claude conversation."""
    agent = task.get('agent')
    parent_active = task.get('status') in {'running', 'queued', 'waiting'} or bool(terminal_live)
    if agent == 'agy':
        return _discover_agy_subagents(task, meta, parent_active)
    if agent == 'claude':
        return _discover_claude_subagents(task, meta, parent_active), None
    return [], None


def subagents_overview(task_id: str) -> dict:
    """All native and Hub-spawned subagents for one conversation."""
    conversation = get(task_id, sync=True, include_details=True)
    native_list = list(conversation.get('subagents') or [])
    hub_children = spawn_list(None, task_id).get('agents', [])
    return {
        'task_id': task_id,
        'agent': conversation.get('agent'),
        'title': conversation.get('title'),
        'swarm': conversation.get('swarm'),
        'subagents': native_list,
        'hub_subagents': hub_children,
    }


def _agy_swarm_board_thread(task: dict, meta: dict | None, swarm_info: dict | None) -> dict:
    brain_dir = _agy_brain_dir(task, meta)
    if not brain_dir:
        raise ValueError('Swarm board is unavailable for this conversation')
    board_path = brain_dir / '.system_generated' / 'swarm' / 'board.jsonl'
    if not board_path.is_file():
        raise ValueError('No swarm board found for this conversation')
    messages = []
    next_id = 1
    try:
        lines = board_path.read_text(encoding='utf-8', errors='replace').splitlines()
    except OSError as error:
        raise ValueError('Could not read swarm board') from error
    for line in lines:
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except (ValueError, TypeError):
            continue
        if not isinstance(entry, dict):
            continue
        sender = str(entry.get('agent') or 'agent').strip()
        seq = entry.get('seq')
        kind = str(entry.get('kind') or 'post').strip()
        stamp = str(entry.get('time') or '').strip()
        text = str(entry.get('text') or '').strip()
        if not text:
            continue
        role = 'user' if sender == 'coordinator' else 'assistant'
        header = f"**@{sender}**" + (f" · #{seq}" if seq is not None else '') + (f" · `{kind}`" if kind else '') + (f" · {stamp}" if stamp else '')
        messages.append({
            'id': next_id,
            'role': role,
            'text': harness.redact(f"{header}\n\n{text}"),
            'created_at': stamp or harness.now(),
        })
        next_id += 1
    title_str = (swarm_info or {}).get('title') or 'Swarm Message Board'
    return {
        'task_id': task['id'],
        'subagent': {
            'id': SWARM_BOARD_SUBAGENT_ID,
            'parent_task_id': task['id'],
            'source': 'native',
            'agent': 'agy',
            'kind': 'swarm-board',
            'type_name': 'board',
            'role': 'Swarm Shared Message Board',
            'title': title_str,
            'status': 'finished',
            'activity_status': 'idle',
            'message_count': len(messages),
            'tool_count': 0,
            'summary': f"{len(messages)} shared board messages",
            'updated_at': (swarm_info or {}).get('updated_at'),
        },
        'messages': messages,
    }


def subagent_thread(task_id: str, subagent_id: str) -> dict:
    """Full conversation messages and metadata for one subagent of task_id."""
    if not isinstance(subagent_id, str) or (
        subagent_id != SWARM_BOARD_SUBAGENT_ID and not SUBAGENT_ID_PATTERN.fullmatch(subagent_id)
    ):
        raise ValueError('Invalid subagent identifier')
    task = harness.get_task(task_id)
    with harness.db() as db:
        row = db.execute('SELECT * FROM conversation_meta WHERE task_id=?', (task_id,)).fetchone()
    meta = dict(row) if row else {}
    record = terminal_record(task | {'session_project_path': meta.get('session_project_path'), '_meta_session_project_path_checked': True})
    panes = tmux_panes_cached(terminal_tmux_name(record)) if record else []
    terminal_live = bool(record and panes)
    native_list, swarm_info = native_subagents_overview(task, meta, terminal_live=terminal_live)

    if subagent_id == SWARM_BOARD_SUBAGENT_ID:
        if task.get('agent') != 'agy':
            raise ValueError('Swarm board is only available for Antigravity conversations')
        return _agy_swarm_board_thread(task, meta, swarm_info)

    matched = next((item for item in native_list if item['id'] == subagent_id), None)
    if matched is not None:
        if task.get('agent') == 'agy':
            brain_dir = _agy_brain_dir(task, meta)
            if not brain_dir:
                raise ValueError('Antigravity brain directory is unavailable')
            child_transcript = brain_dir.parent / subagent_id / '.system_generated' / 'logs' / 'transcript.jsonl'
            parsed = _parse_agy_subagent_transcript(child_transcript, full_mode=True)
            return {
                'task_id': task_id,
                'subagent': matched | {'prompt': parsed.get('prompt') or ''},
                'messages': parsed.get('messages', []),
            }
        if task.get('agent') == 'claude':
            sub_dir = _claude_subagents_dir(task, meta)
            if not sub_dir:
                raise ValueError('Claude subagents directory is unavailable')
            jsonl_file = sub_dir / f'agent-{subagent_id}.jsonl'
            parsed = _parse_claude_subagent_transcript(jsonl_file, full_mode=True)
            return {
                'task_id': task_id,
                'subagent': matched | {'prompt': parsed.get('prompt') or ''},
                'messages': parsed.get('messages', []),
            }

    # Fallback: check if subagent_id is a Hub-spawned child conversation of task_id.
    try:
        child = get(subagent_id, sync=True, include_details=False)
    except (ValueError, KeyError):
        child = None
    if child and child.get('parent_task_id') == task_id:
        page = messages(subagent_id)
        return {
            'task_id': task_id,
            'subagent': {
                'id': child['id'],
                'parent_task_id': task_id,
                'source': 'hub',
                'agent': child.get('agent'),
                'kind': child.get('spawn_kind') or 'task',
                'type_name': child.get('spawn_role') or 'subagent',
                'role': child.get('spawn_role') or 'subagent',
                'title': child.get('title') or child['id'],
                'model': child.get('model'),
                'effort': child.get('reasoning_effort'),
                'status': child.get('status'),
                'activity_status': child.get('activity_status'),
                'message_count': len(page.get('messages') or []),
                'tool_count': sum(1 for m in (page.get('messages') or []) if m.get('role') == 'activity'),
                'summary': child.get('summary') or '',
                'created_at': child.get('created_at'),
                'updated_at': child.get('updated_at'),
            },
            'messages': page.get('messages') or [],
        }

    raise ValueError('Unknown subagent for this conversation')


def pending_prompt(meta, terminal_verified, terminal_session=False, record=None, agent='', task_id=None):
    """The hosted prompt for a conversation, marked answerable only when it truly is.

    Command Code keeps a waiting question out of its session file until the turn
    finishes, so a verified pane is read directly while the prompt is still open.
    """
    dismissed = meta.get('dismissed_prompt')
    prompt = json_object(meta.get('pending_prompt'))
    if prompt and prompt.get('id') and prompt.get('id') == dismissed:
        prompt = None
    if prompt and prompt.get('transport') == HUB_PROMPT_TRANSPORT:
        if not hub_prompts.is_waiting(prompt.get('id'), task_id):
            if task_id:
                try:
                    with harness.db() as db:
                        db.execute(
                            'UPDATE conversation_meta SET pending_prompt=NULL WHERE task_id=? AND pending_prompt=?',
                            (task_id, meta.get('pending_prompt')),
                        )
                except Exception:
                    pass
            prompt = None
    terminal_session = bool(terminal_session or record)
    if not prompt and terminal_session and terminal_verified and agent == 'cmd':
        # Display path: a short-lived pane snapshot keeps the capture out of the hot loop;
        # answering still re-reads the pane before sending any key.
        candidate = pane_prompt(record, pane_lines_cached(terminal_tmux_name(record)))
        if candidate and (not candidate.get('id') or candidate.get('id') != dismissed):
            prompt = candidate
    if not prompt:
        return None
    if prompt.get('transport') == HUB_PROMPT_TRANSPORT:
        # Asked through the Hub's own tool, so a Hub answer is the only one that
        # counts and no terminal pane is involved.
        hosted = interactive.answerable(prompt)
        reason = '' if hosted else interactive.blocked_reason(prompt)
        return prompt | {'hosted': hosted, 'reason': reason, 'terminal': bool(terminal_session)}
    hosted = bool(terminal_verified) and interactive.answerable(prompt)
    if hosted:
        reason = ''
    elif terminal_session and not terminal_verified and interactive.answerable(prompt):
        reason = 'The terminal is offline. Resume the terminal to answer, or dismiss this question.'
    elif terminal_session:
        reason = interactive.blocked_reason(prompt)
    else:
        reason = 'This prompt is waiting in the agent session, not in a Hub terminal.'
    return prompt | {'hosted': hosted, 'reason': reason, 'terminal': bool(terminal_session)}


def pane_lines(name):
    """The visible pane only; scrollback is not proof of a live prompt."""
    try:
        result = without_global_lock(
            lambda: subprocess.run(
                ['tmux', 'capture-pane', '-p', '-t', '=' + name + ':'],
                capture_output=True, text=True, timeout=3,
            )
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return harness.redact(result.stdout) if result.returncode == 0 else None


def pane_lines_cached(name):
    """A display-only pane read; the answering paths still read the pane fresh."""
    now = time.monotonic()
    with _terminal_cache_lock:
        hit = _pane_lines_cache.get(name)
        if hit and now - hit[0] < TERMINAL_CACHE_TTL:
            return hit[1]
    pane = pane_lines(name)
    with _terminal_cache_lock:
        _pane_lines_cache[name] = (time.monotonic(), pane)
    return pane


PANE_CHOICE = re.compile(r'^(?P<indent> *)(?P<cursor>❯ +)?(?P<number>\d+)\. +(?P<label>\S.*)$')
PANE_CHECKBOX = re.compile(r'^\[\s*(?:[✓✔√xX])?\s*\]\s*')
PANE_TAB = re.compile(r'^(?P<marker>[●✔◯○])\s*(?P<header>[^|]+?)\s*(?:\|.*)?$')
PANE_ESCAPE_LABEL = 'type something'
PANE_REVIEW_LABELS = {'submit', 'cancel'}
PANE_REVIEW_HINT = 'to go back and edit'
# Lines cmd draws under the numbered rows rather than as a row: the navigation hint
# a multi-question chooser adds, the Next/Submit row a multi-select one adds, and the
# notes/image rows the design flow adds. The choice block is read past all of them.
PANE_TRAILER_LABELS = {'next', 'submit'}
PANE_NAV_HINT = 'arrow keys to navigate'
PANE_IMAGE_ROW = re.compile(r'\[\s*image\s*#\d+', re.IGNORECASE)
PANE_CURSOR_PREFIX = re.compile(r'^[❯>]\s*')
# A horizontal rule: the panel border cmd draws above a question, never part of it.
PANE_RULE = re.compile(r'^[─━═╌╍┄┅\-_]{3,}$')
# The plan-approval screen, which cmd renders outside its numbered chooser grammar.
PANE_PLAN_REVIEW_HINTS = ('plan review:', 'executes the plan')


def pane_trailer(line):
    """True for a line cmd draws below the choice rows rather than a choice itself."""
    if not isinstance(line, str) or not line.strip():
        return True
    text = line.strip()
    if PANE_REVIEW_HINT in text or PANE_NAV_HINT in text.lower():
        return True
    if PANE_IMAGE_ROW.search(text):
        return True
    bare = PANE_CURSOR_PREFIX.sub('', text).strip().lower()
    return bare.startswith('notes:') or bare in PANE_TRAILER_LABELS


def pane_choices(pane):
    """Read one numbered choice block off the bottom of the visible pane.

    Command Code renders a waiting prompt as a question line over numbered rows,
    with the focused row marked by a cursor and descriptive text indented under a
    row. Hint, auxiliary and description lines can follow the rows - a prompt with
    no free-text row ends on the last option's description - so the block is found
    by its last numbered row rather than by the last visible line.
    Returns the block, its rows in order, and the row the cursor is on.
    """
    if not isinstance(pane, str):
        return None
    lines = pane.splitlines()
    last = None
    for index in range(len(lines) - 1, -1, -1):
        line = lines[index]
        if pane_trailer(line):
            continue
        if PANE_CHOICE.match(line):
            last = index
            break
        # A row's description is indented under it. A prompt with no free-text row - an
        # approval or confirmation - ends on its last option's description, so an
        # indented continuation line is read past rather than ending the search.
        if line[:1].isspace():
            continue
        last = None
        break
    if last is None:
        return None
    end = last
    while end + 1 < len(lines):
        following = lines[end + 1]
        if not following.strip() or not following[:1].isspace() or pane_trailer(following):
            break
        end += 1
    first = last
    while first - 1 >= 0:
        previous = lines[first - 1]
        if PANE_CHOICE.match(previous) or (previous.strip() and previous[:1].isspace()):
            first -= 1
            continue
        break
    rows = []
    for position in range(first, end + 1):
        line = lines[position]
        match = PANE_CHOICE.match(line)
        if match:
            label = match['label'].strip()
            # A multi-select row carries a checkbox after its number; the box is not
            # part of the label and its presence marks the question multi-select.
            boxed = bool(PANE_CHECKBOX.match(label))
            rows.append({'line': position, 'indent': len(match['indent']), 'cursor': bool(match['cursor']),
                         'number': int(match['number']), 'label': PANE_CHECKBOX.sub('', label) if boxed else label,
                         'multiSelect': boxed, 'description': ''})
        elif rows and line.strip():
            rows[-1]['description'] = ' '.join(part for part in (rows[-1]['description'], line.strip()) if part)
    if not rows:
        return None
    return {'rows': rows, 'start': first, 'multiSelect': any(row['multiSelect'] for row in rows),
            'cursor': next((position for position, row in enumerate(rows) if row['cursor']), None)}


def pane_question(pane):
    """The question Command Code is waiting on in the visible pane, or None.

    Only a fresh chooser qualifies: rows must offer real choices, the free-text
    row is dropped, and the review screen that confirms an already-made choice is
    not a waiting question.
    """
    block = pane_choices(pane)
    if not block:
        return None
    rows = block['rows']
    if any(row['label'].strip().lower() in PANE_REVIEW_LABELS for row in rows):
        return None
    options = [{'label': row['label'], 'description': interactive.compact(row['description'], interactive.DESCRIPTION_MAX)}
               for row in rows if not row['label'].strip().lower().startswith(PANE_ESCAPE_LABEL)]
    if len(options) < 2 or len(options) > interactive.OPTION_MAX:
        return None
    lines = pane.splitlines()
    parts, index = [], block['start'] - 1
    while index >= 0:
        line = lines[index]
        if not line.strip():
            if parts:
                break
            index -= 1
            continue
        if PANE_CHOICE.match(line) or PANE_TAB.match(line.strip()) or PANE_RULE.match(line.strip()):
            break
        parts.insert(0, line.strip())
        index -= 1
    question = interactive.compact(' '.join(parts), interactive.TEXT_MAX)
    if len(question) < 8:
        return None
    header, tabs = '', ''
    for line in reversed(lines[max(0, index - 3):index + 1]):
        match = PANE_TAB.match(line.strip())
        if match:
            header = interactive.compact(match['header'], interactive.LABEL_MAX)
            tabs = line
            break
    # The pane shows one question at a time, so a chooser whose tab strip names more
    # than one question cannot be answered from here: a single digit would only move
    # to the next question, and the Hub would mistake that for a finished answer.
    multiQuestion = sum(1 for part in tabs.split('|') if part.strip() and 'review' not in part.lower()) > 1
    return {'question': question, 'header': header, 'multiSelect': bool(block.get('multiSelect')),
            'multiQuestion': multiQuestion, 'options': options}


def pane_plan_review(pane):
    """The plan-approval panel cmd draws outside its numbered chooser grammar.

    It approves with ctrl+a rather than a digit, so the Hub must not answer it; it
    is surfaced as a display-only notice so an open thread is not silent while the
    agent waits, with a link to the terminal where it can be answered.
    """
    if not isinstance(pane, str) or not all(hint in pane.lower() for hint in PANE_PLAN_REVIEW_HINTS):
        return None
    return interactive.notice_prompt('permission', 'The agent is waiting for plan approval',
                                     'Approve the plan with ctrl+a, or cancel with esc, in the terminal.',
                                     'pane-plan-review')


def pane_prompt(record, pane=None):
    """Host the question the live pane is showing; its id is stable for that question."""
    if not record:
        return None
    lines = pane_lines(terminal_tmux_name(record)) if pane is None else pane
    if not lines:
        return None
    question = pane_question(lines)
    if not question:
        return pane_plan_review(lines)
    digest = hashlib.sha1(json.dumps(question, sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest()
    return {'id': 'pane-' + digest[:12], 'kind': 'question', 'question': question['question'],
            'header': question['header'], 'pane': True, 'questions': [question]}


def pane_review(pane, choice_label=''):
    """Read the confirmation screen that stands between a choice and the agent.

    Returns the key that submits it, or None when the screen is not up yet, is
    showing a different answer, or the caller cannot prove which answer it holds.
    """
    if not isinstance(pane, str) or PANE_REVIEW_HINT not in pane:
        return None
    block = pane_choices(pane)
    if not block:
        return None
    submit = next((row for row in block['rows'] if row['label'].strip().lower() == 'submit'), None)
    if not submit:
        return None
    shown = ' '.join(line.strip() for line in pane.splitlines()[max(0, submit['line'] - 6):submit['line']])
    if choice_label and interactive.compact(choice_label, interactive.LABEL_MAX).lower() not in shown.lower():
        return None
    return submit['number']


def prompt_on_screen(record, question):
    """Require the question on the visible screen before sending an answer key."""
    pane = pane_lines(terminal_tmux_name(record))
    if pane is None:
        return False
    screen = ' '.join(pane.split()).lower()
    text = ' '.join(str(question or '').split())
    needles = [text[:length] for length in (48, 32, 20, 12) if len(text) >= 12] or [text]
    return any(needle.lower() in screen for needle in needles if needle)


def wait_for_prompt_cleared(task_id, prompt_id, timeout=SCX_DELIVERY_TIMEOUT):
    """Poll native history until the terminal records the answer.

    Callers hold the global lock released for this work; sync_native re-acquires it.
    """
    deadline = time.monotonic() + timeout
    while True:
        sync_native(task_id)
        with harness.db() as db:
            current = stored_prompt(db, task_id)
        if not current or current.get('id') != prompt_id:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)


def wait_for_pane_prompt_cleared(record, prompt_id, timeout=SCX_DELIVERY_TIMEOUT):
    """Poll the pane until the hosted question is gone and no review is left open."""
    name = terminal_tmux_name(record)
    deadline = time.monotonic() + timeout
    while True:
        pane = pane_lines(name)
        if isinstance(pane, str) and PANE_REVIEW_HINT not in pane:
            prompt = pane_question(pane)
            if not prompt or pane_prompt(record, pane)['id'] != prompt_id:
                return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.2)


def submit_pane_answer(record, label, timeout=6):
    """Press the review screen's submit key, but only once the pane proves the row.

    Command Code asks in two steps: the digit moves the choice to a review screen
    and that screen submits it. Nothing is sent while the chooser is still up, and
    nothing is sent when the screen cannot be read back, so a stray key can never
    answer whatever the TUI shows next. Returns False when no submit was sent.
    """
    name = terminal_tmux_name(record)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        pane = pane_lines(name)
        if not isinstance(pane, str):
            return False
        if pane_review(pane, label) is None:
            if PANE_REVIEW_HINT in pane or pane_question(pane):
                time.sleep(0.2)
                continue
            return False
        subprocess.run(['tmux', 'send-keys', '-t', '=' + name + ':', '-l', str(pane_review(pane, label))],
                       check=True, timeout=3)
        return True
    return False


def send_prompt_answer(task, prompt_id, choice):
    """Answer a hosted question with the key the agent's own prompt expects.

    Only digits are sent; never Enter, so a missed key cannot submit whatever the
    TUI shows next.
    """
    with harness.db() as db:
        prompt = stored_prompt(db, task['id'])
    record = verified_terminal(task)
    from_pane = False
    if not prompt or prompt.get('id') != prompt_id:
        prompt = pane_prompt(record)
        if not prompt or prompt.get('id') != prompt_id:
            raise ValueError('That question is no longer waiting for an answer')
        from_pane = True
    if not interactive.answerable(prompt):
        raise ValueError(interactive.blocked_reason(prompt))
    options = prompt['questions'][0]['options']
    if isinstance(choice, bool) or not isinstance(choice, int) or not 0 <= choice < len(options):
        raise ValueError('Choose one of the answers this question offered')
    if not prompt_on_screen(record, prompt['questions'][0]['question']):
        raise ValueError('That question is not on screen in the terminal. Check the pane before answering')
    target = '=' + terminal_tmux_name(record) + ':'
    subprocess.run(['tmux', 'send-keys', '-t', target, '-l', str(choice + 1)], check=True, timeout=3)
    mark_terminal_typed()
    # The pane changed, so drop the display snapshot: the answered question must clear now.
    invalidate_terminal_cache()
    if from_pane:
        submit_pane_answer(record, options[choice]['label'])
        if not wait_for_pane_prompt_cleared(record, prompt_id):
            raise ValueError('The answer was sent, but the terminal did not record it. Check the terminal before retrying')
    elif not wait_for_prompt_cleared(task['id'], prompt_id):
        raise ValueError('The answer was sent, but the terminal did not record it. Check the terminal before retrying')


def _native_sync_state(meta_dict):
    """Return ('skip'|'missing'|'sync', resolved_path) without acquiring LOCK or DB write locks."""
    if not meta_dict:
        return 'skip', None
    if meta_dict.get('native_path') is None and not meta_dict.get('native_session_id'):
        return 'skip', None
    path = meta_dict.get('native_path')
    native_id = meta_dict.get('native_session_id')
    agent = meta_dict.get('agent')
    if path and is_valid_native_path(path, native_id):
        if meta_dict.get('native_activity') is not None and not meta_dict.get('import_error'):
            try:
                if Path(path).stat().st_size == meta_dict.get('native_offset'):
                    return 'skip', path
            except OSError:
                pass
        return 'sync', path
    project = meta_dict.get('worktree') or meta_dict.get('session_project_path') or meta_dict.get('project_path')
    resolved = resolve_native_path(native_id, project, agent=agent)
    if resolved and Path(resolved).is_file():
        return 'sync', resolved
    if agent == 'codex':
        if meta_dict.get('import_error') == 'Saved terminal history is unavailable.':
            return 'skip', None
        return 'missing', None
    if meta_dict.get('import_error') == 'Saved terminal history is unavailable.':
        return 'missing', None
    return 'skip', None


def sync_native(task_id):
    # Read-first check without LOCK or BEGIN IMMEDIATE so unchanged transcripts exit in microseconds.
    with harness.db() as db:
        row = db.execute(
            'SELECT m.*,t.agent,t.native_session_id,t.worktree,t.project_path,t.model '
            'FROM conversation_meta m JOIN tasks t ON t.id=m.task_id WHERE task_id=?',
            (task_id,),
        ).fetchone()
    if not row:
        return
    state, _ = _native_sync_state(dict(row))
    if state == 'skip':
        return

    wake_dispatcher = False
    usage_batch = None
    with LOCK, harness.db() as db:
        db.execute('BEGIN IMMEDIATE')
        meta = db.execute('SELECT m.*,t.agent,t.native_session_id,t.worktree,t.project_path,t.model FROM conversation_meta m JOIN tasks t ON t.id=m.task_id WHERE task_id=?', (task_id,)).fetchone()
        if not meta:
            return
        meta = dict(meta)
        agent = meta['agent']
        if meta['native_path'] is None and not meta['native_session_id']:
            return
        path = meta['native_path']
        native_id = meta['native_session_id']
        if not is_valid_native_path(path, native_id):
            resolved = resolve_native_path(native_id, meta['worktree'] or meta['session_project_path'] or meta['project_path'], agent=agent)
            if resolved and Path(resolved).is_file():
                path = resolved
                db.execute('UPDATE conversation_meta SET native_path=?,native_offset=0,import_error=NULL WHERE task_id=?', (path, task_id))
                meta = dict(meta)
                meta['native_path'] = path
                meta['native_offset'] = 0
        if not path or not Path(path).is_file():
            if agent == 'codex':
                if meta.get('import_error') != 'Saved terminal history is unavailable.':
                    db.execute('UPDATE conversation_meta SET import_error=? WHERE task_id=?', ('Saved terminal history is unavailable.', task_id))
            elif meta['import_error'] == 'Saved terminal history is unavailable.':
                db.execute('UPDATE conversation_meta SET import_error=NULL WHERE task_id=?', (task_id,))
            return
        if meta['native_activity'] is not None and not meta.get('import_error'):
            try:
                if Path(path).stat().st_size == meta['native_offset']:
                    return
            except OSError:
                pass
        try:
            meaningful_activity = False
            latest_activity = meta['native_activity']
            latest_attention = meta.get('attention_reason')
            latest_summary = meta.get('last_summary')
            message = None
            new_user_message = False
            new_user_message_at = None
            with Path(path).open('rb') as handle:
                offset = meta['native_offset']
                if os.fstat(handle.fileno()).st_size < offset:
                    raise ValueError('Saved terminal history changed unexpectedly; continuation is paused.')
                # Replay from byte 0 only until the head has been processed once
                # (native_activity is written at the end of the first pass). Gating this on
                # the model as well re-read the whole transcript on every poll for the many
                # sessions whose model the native format never reports — most agy and cmd
                # ones — which dominated the cost of every conversation read.
                handle.seek(0 if meta['native_activity'] is None else offset)
                while True:
                    line = handle.readline()
                    if not line or not line.endswith(b'\n'):
                        break
                    try:
                        record = json.loads(line)
                    except (ValueError, TypeError, AttributeError):
                        record = {}
                    if not isinstance(record, dict):
                        record = {}

                    message = None
                    if agent == 'codex':
                        message = native_message(record, task_id, db)
                        if message and message.get('role') == 'assistant' and message.get('text'):
                            summary_candidate = clean_summary(message['text'])
                            if summary_candidate:
                                latest_summary = summary_candidate
                                latest_attention = None
                        if record.get('type') == 'turn_context':
                            context = record.get('payload', {})
                            if isinstance(context, dict) and isinstance(context.get('model'), str):
                                db.execute('UPDATE tasks SET model=? WHERE id=? AND model IS NULL', (context['model'], task_id))
                                reported = {'model': context['model']}
                                for key, source in (('reasoning_effort', 'effort'), ('service_tier', 'service_tier')):
                                    if isinstance(context.get(source), str):
                                        reported[key] = context[source]
                                db.execute('UPDATE conversation_meta SET last_turn_settings=? WHERE task_id=?',
                                           (json.dumps(reported), task_id))
                            sandbox = context.get('sandbox_policy', {}) if isinstance(context, dict) else {}
                            if isinstance(sandbox, dict) and sandbox.get('type') in {'read-only', 'workspace-write', 'danger-full-access'}:
                                read_only = sandbox['type'] == 'read-only'
                                db.execute('UPDATE tasks SET read_only=?,permission_mode=? WHERE id=?',
                                           (int(read_only), 'read-only' if read_only else 'workspace-write', task_id))
                        if record.get('type') == 'event_msg':
                            event_payload = record.get('payload', {})
                            event_type = event_payload.get('type') if isinstance(event_payload, dict) else None
                            event_act = {'task_started': 'working', 'turn_started': 'working',
                                        'task_complete': 'idle', 'turn_complete': 'idle', 'turn_aborted': 'idle',
                                        'approval_requested': 'pending', 'error': 'blocked'}.get(event_type)
                            if event_act:
                                meaningful_activity = True
                                latest_activity = event_act
                                if event_act == 'pending':
                                    latest_attention = json.dumps({'type': 'approval', 'text': 'Agent is waiting for command approval.'})
                                elif event_act == 'blocked':
                                    latest_attention = json.dumps({'type': 'error', 'text': 'Agent encountered an error or was blocked.'})
                                elif event_act in {'working', 'idle'}:
                                    latest_attention = None
                                db.execute('UPDATE conversation_meta SET native_activity=? WHERE task_id=?', (event_act, task_id))
                                if event_type == 'approval_requested':
                                    store_prompt(db, task_id, interactive.notice_prompt(
                                        'permission', 'Waiting for your approval',
                                        'Codex is holding a confirmation prompt in the terminal.'))
                                elif event_act != 'pending':
                                    waiting = stored_prompt(db, task_id)
                                    if waiting and waiting.get('kind') == 'permission':
                                        store_prompt(db, task_id, None)

                    elif agent == 'agy':
                        t = record.get('type')
                        s = record.get('source')
                        status = record.get('status')

                        if status == 'RUNNING':
                            latest_activity = 'working'
                            latest_attention = None
                        elif t == 'USER_INPUT':
                            latest_activity = 'working'
                            latest_attention = None
                        elif t == 'ERROR_MESSAGE':
                            latest_activity = 'blocked'
                            err_msg = record.get('content') or record.get('error') or 'Agent error'
                            latest_attention = json.dumps({'type': 'error', 'text': clean_summary(err_msg, 160)})
                        elif record.get('tool_calls'):
                            calls = record.get('tool_calls')
                            is_ask_q = False
                            if isinstance(calls, list):
                                for c in calls:
                                    if isinstance(c, dict) and c.get('name') == 'ask_question':
                                        is_ask_q = True
                                        q_info = extract_question_info(c.get('args'))
                                        if q_info:
                                            latest_attention = json.dumps({
                                                'type': 'question',
                                                'text': q_info.get('question', ''),
                                                'options': q_info.get('options', []),
                                                'is_multi_select': q_info.get('is_multi_select', False),
                                            })
                                        break
                            if is_ask_q:
                                latest_activity = 'pending'
                                db.execute('UPDATE conversation_meta SET dismissed_prompt=NULL WHERE task_id=?', (task_id,))
                            else:
                                latest_activity = 'working'
                                latest_attention = None
                        elif t == 'GENERIC':
                            latest_activity = 'working'
                            latest_attention = None
                        elif t == 'PLANNER_RESPONSE' and record.get('content') and not record.get('tool_calls'):
                            latest_activity = 'idle'
                            latest_attention = None
                            ans = record.get('content').strip()
                            if ans and ans not in {'SAGENT_READY', 'SCX_READY'}:
                                latest_summary = clean_summary(ans)

                        if t == 'USER_INPUT':
                            content = record.get('content') or ''
                            m = re.search(r'<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>', content, re.DOTALL)
                            text = m.group(1).strip() if m else content.strip()
                            if text and not text.startswith('SAGENT bootstrap:') and not text.startswith('SCX bootstrap:'):
                                message = {'role': 'user', 'text': harness.redact(text)}
                        elif t == 'PLANNER_RESPONSE' and record.get('content'):
                            text = record.get('content').strip()
                            if text and text not in {'SAGENT_READY', 'SCX_READY'}:
                                message = {'role': 'assistant', 'text': harness.redact(text)}
                                latest_summary = clean_summary(text)
                        elif record.get('tool_calls'):
                            calls = record.get('tool_calls')
                            if isinstance(calls, list) and calls and isinstance(calls[0], dict):
                                call = calls[0]
                                raw_args = call.get('args', {}) if isinstance(call.get('args'), dict) else {}
                                args = {}
                                for k, v in raw_args.items():
                                    if isinstance(v, str) and v.startswith('"') and v.endswith('"'):
                                        try:
                                            v = json.loads(v)
                                        except Exception:
                                            pass
                                    args[k] = v
                                cmd = args.get('CommandLine') or args.get('command') or args.get('cmd')
                                path_arg = args.get('AbsolutePath') or args.get('TargetFile') or args.get('path')
                                query = args.get('Query') or args.get('Pattern') or args.get('query')
                                norm_record = {
                                    'type': 'response_item',
                                    'payload': {
                                        'type': 'custom_tool_call',
                                        'name': call.get('name', 'tool'),
                                        'command': cmd,
                                        'path': path_arg,
                                        'query': query,
                                        'arguments': args,
                                        'call_id': f"{record.get('step_index')}-{call.get('name')}",
                                    }
                                }
                                message = activity.normalize(norm_record)

                    elif agent == 'cmd':
                        msg = record.get('message') if isinstance(record.get('message'), dict) else record
                        role = msg.get('role') or record.get('role') or record.get('author')
                        raw_content = msg.get('content') or record.get('content') or record.get('text')

                        tool_uses = []
                        tool_results = []
                        text_parts = []
                        is_tool_result = False

                        if isinstance(raw_content, list):
                            for part in raw_content:
                                if isinstance(part, dict):
                                    ptype = part.get('type')
                                    if ptype == 'text' and isinstance(part.get('text'), str):
                                        text_parts.append(part['text'])
                                    elif ptype == 'tool_use':
                                        tool_uses.append(part)
                                    elif ptype == 'tool_result':
                                        is_tool_result = True
                                        tool_results.append(part)
                                elif isinstance(part, str):
                                    text_parts.append(part)
                        elif isinstance(raw_content, str):
                            text_parts.append(raw_content)

                        text = '\n'.join(text_parts).strip()

                        if role in {'user', 'assistant'} and text and not is_tool_result:
                            if text not in {'SAGENT_READY', 'SCX_READY'} and not text.startswith(('SAGENT bootstrap:', 'SCX bootstrap:')):
                                message = {'role': role, 'text': harness.redact(text)}
                                latest_activity = 'working' if role == 'user' else 'idle'
                                if role == 'assistant':
                                    latest_summary = clean_summary(text)
                                    latest_attention = None
                                elif role == 'user':
                                    latest_attention = None
                                    waiting = stored_prompt(db, task_id)
                                    if waiting and waiting.get('transport') != HUB_PROMPT_TRANSPORT:
                                        store_prompt(db, task_id, None)

                        for result in tool_results:
                            answered = close_question(db, task_id, result.get('tool_use_id'), record, result.get('content'))
                            if answered:
                                if not message:
                                    message = answered
                                break

                        if tool_uses:
                            hosted = any(open_question(db, task_id, tu.get('name', 'tool'),
                                                      tu.get('input') if isinstance(tu.get('input'), dict) else {},
                                                      tu.get('id')) for tu in tool_uses)
                            if not hosted and not message:
                                for tu in tool_uses:
                                    tu_name = tu.get('name', 'tool')
                                    tu_input = tu.get('input', {}) if isinstance(tu.get('input'), dict) else {}
                                    cmd_arg = tu_input.get('command') or tu_input.get('cmd')
                                    path_arg = tu_input.get('path') or tu_input.get('file_path') or (tu_input.get('paths')[0] if isinstance(tu_input.get('paths'), list) and tu_input.get('paths') else None)
                                    query_arg = tu_input.get('pattern') or tu_input.get('query')
                                    norm_record = {
                                        'type': 'response_item',
                                        'payload': {
                                            'type': 'custom_tool_call',
                                            'name': tu_name,
                                            'command': cmd_arg,
                                            'path': path_arg,
                                            'query': query_arg,
                                            'arguments': tu_input,
                                            'call_id': tu.get('id', f"{record.get('id')}-{tu_name}"),
                                        }
                                    }
                                    norm_msg = activity.normalize(norm_record)
                                    if norm_msg:
                                        message = norm_msg
                                        latest_activity = 'working'
                                        break

                        if not message:
                            normalized = activity.normalize(record)
                            if normalized:
                                message = normalized
                                latest_activity = 'working'

                    elif agent == 'claude':
                        record_type = record.get('type')
                        if record_type == 'assistant' and not record.get('isSidechain'):
                            texts, tool_uses, _ = claude_message_parts(record)
                            hosted = False
                            for tool_use in tool_uses:
                                if open_question(db, task_id, tool_use.get('name', 'tool'),
                                                 tool_use.get('input') if isinstance(tool_use.get('input'), dict) else {},
                                                 tool_use.get('id')):
                                    hosted = True
                            text = '\n'.join(texts).strip()
                            if text and text not in {'SAGENT_READY', 'SCX_READY'} and not text.startswith(('SAGENT bootstrap:', 'SCX bootstrap:')):
                                message = {'role': 'assistant', 'text': harness.redact(text)}
                                latest_summary = clean_summary(text)
                                latest_activity = 'pending' if hosted else 'idle'
                                latest_attention = None
                            elif hosted:
                                latest_activity = 'pending'
                                latest_attention = None
                            elif tool_uses:
                                for tool_use in tool_uses:
                                    tool_name = tool_use.get('name', 'tool')
                                    tool_input = tool_use.get('input') if isinstance(tool_use.get('input'), dict) else {}
                                    norm_record = {
                                        'type': 'response_item',
                                        'payload': {
                                            'type': 'custom_tool_call',
                                            'name': activity.claude_tool(tool_name),
                                            'command': tool_input.get('command'),
                                            'path': tool_input.get('file_path') or tool_input.get('path') or tool_input.get('notebook_path'),
                                            'query': tool_input.get('pattern') or tool_input.get('query'),
                                            'arguments': tool_input,
                                            'call_id': tool_use.get('id', f"{record.get('uuid')}-{tool_name}"),
                                        }
                                    }
                                    norm_msg = activity.normalize(norm_record)
                                    if norm_msg:
                                        message = norm_msg
                                        latest_activity = 'working'
                                        break
                        elif record_type == 'user' and not record.get('isSidechain'):
                            texts, _, tool_results = claude_message_parts(record)
                            for result in tool_results:
                                answered = close_question(db, task_id, result.get('tool_use_id'), record, result.get('content'))
                                if answered and not message:
                                    message = answered
                                    break
                            text = '\n'.join(texts)
                            text = re.sub(r'<system-reminder>.*?</system-reminder>', '', text, flags=re.DOTALL).strip()
                            if (text and not tool_results and text not in {'SAGENT_READY', 'SCX_READY'}
                                    and not text.startswith(('SAGENT bootstrap:', 'SCX bootstrap:', '<command-name>', '<local-command', 'Caveat: The messages below'))):
                                message = {'role': 'user', 'text': harness.redact(text)}
                                latest_activity = 'working'
                                latest_attention = None
                        elif record_type == 'result':
                            subtype = str(record.get('subtype') or '')
                            outcome = record.get('result')
                            if record.get('is_error') or subtype.startswith('error'):
                                latest_activity = 'blocked'
                                latest_attention = json.dumps({'type': 'error', 'text': clean_summary(outcome or subtype or 'Agent error', 160)})
                            elif isinstance(outcome, str) and outcome.strip():
                                message = {'role': 'assistant', 'text': harness.redact(outcome.strip()), 'phase': 'final_answer'}
                                latest_summary = clean_summary(outcome)
                                latest_activity = 'idle'
                                latest_attention = None

                    if handle.tell() > meta['native_offset']:
                        extracted = performance.extract_record_telemetry(agent, record)
                        if extracted:
                            if usage_batch is None:
                                usage_batch = {
                                    'agent': agent,
                                    'input_tokens': 0,
                                    'output_tokens': 0,
                                    'cache_read_tokens': 0,
                                    'cache_write_tokens': 0,
                                    'reasoning_tokens': 0,
                                    'thinking_duration_ms': 0,
                                    'cost_usd': None,
                                    'model': None,
                                    'reasoning_effort': None,
                                    'service_tier': None,
                                    'llm_calls': 0,
                                    'models_used': {},
                                    'cumulative': False,
                                    'seen_keys': {},
                                }
                            if extracted.get('model'):
                                usage_batch['model'] = extracted['model']
                            if extracted.get('effort'):
                                usage_batch['reasoning_effort'] = extracted['effort']
                            if extracted.get('service_tier'):
                                usage_batch['service_tier'] = extracted['service_tier']
                            if extracted.get('cumulative'):
                                usage_batch['cumulative'] = True
                                usage_batch['input_tokens'] = max(usage_batch['input_tokens'], extracted['input_tokens'])
                                usage_batch['output_tokens'] = max(usage_batch['output_tokens'], extracted['output_tokens'])
                                usage_batch['cache_read_tokens'] = max(usage_batch['cache_read_tokens'], extracted['cache_read_tokens'])
                                usage_batch['cache_write_tokens'] = max(usage_batch['cache_write_tokens'], extracted['cache_write_tokens'])
                                usage_batch['reasoning_tokens'] = max(usage_batch['reasoning_tokens'], extracted['reasoning_tokens'])
                            else:
                                d_inp = extracted['input_tokens']
                                d_out = extracted['output_tokens']
                                d_cr = extracted['cache_read_tokens']
                                d_cw = extracted['cache_write_tokens']
                                d_r = extracted['reasoning_tokens']
                                d_think = extracted['thinking_ms']
                                d_cost = extracted.get('cost_usd')
                                d_calls = 1 if extracted.get('is_llm_call') else 0
                                dkey = extracted.get('dedup_key')
                                if dkey:
                                    prev = usage_batch['seen_keys'].get(dkey)
                                    if prev is not None:
                                        d_inp = max(0, d_inp - prev[0])
                                        d_out = max(0, d_out - prev[1])
                                        d_cr = max(0, d_cr - prev[2])
                                        d_cw = max(0, d_cw - prev[3])
                                        d_r = max(0, d_r - prev[4])
                                        d_think = max(0, d_think - prev[5])
                                        if d_cost is not None and prev[6] is not None:
                                            d_cost = max(0.0, d_cost - prev[6])
                                        d_calls = 0
                                        usage_batch['seen_keys'][dkey] = (
                                            max(prev[0], extracted['input_tokens']),
                                            max(prev[1], extracted['output_tokens']),
                                            max(prev[2], extracted['cache_read_tokens']),
                                            max(prev[3], extracted['cache_write_tokens']),
                                            max(prev[4], extracted['reasoning_tokens']),
                                            max(prev[5], extracted['thinking_ms']),
                                            max(prev[6], extracted['cost_usd']) if (prev[6] is not None and extracted['cost_usd'] is not None) else (extracted['cost_usd'] if extracted['cost_usd'] is not None else prev[6]),
                                        )
                                    else:
                                        usage_batch['seen_keys'][dkey] = (
                                            extracted['input_tokens'],
                                            extracted['output_tokens'],
                                            extracted['cache_read_tokens'],
                                            extracted['cache_write_tokens'],
                                            extracted['reasoning_tokens'],
                                            extracted['thinking_ms'],
                                            extracted.get('cost_usd'),
                                        )
                                usage_batch['input_tokens'] += d_inp
                                usage_batch['output_tokens'] += d_out
                                usage_batch['cache_read_tokens'] += d_cr
                                usage_batch['cache_write_tokens'] += d_cw
                                usage_batch['reasoning_tokens'] += d_r
                                usage_batch['thinking_duration_ms'] += d_think
                                usage_batch['llm_calls'] += d_calls
                                if d_cost is not None:
                                    usage_batch['cost_usd'] = (usage_batch['cost_usd'] or 0.0) + d_cost
                                if d_calls:
                                    m_id = performance.normalize_model_id(agent, extracted.get('model') or usage_batch['model'])
                                    if m_id:
                                        usage_batch['models_used'][m_id] = usage_batch['models_used'].get(m_id, 0) + d_calls
                    if message and message.get('role') == 'user' and handle.tell() > meta['native_offset']:
                        new_user_message = True
                        stamp = record.get('timestamp') or record.get('created_at')
                        if isinstance(stamp, str) and (new_user_message_at is None or stamp > new_user_message_at):
                            new_user_message_at = stamp
                    if message and handle.tell() > meta['native_offset']:
                        meaningful_activity = True
                        event_ts = record.get('timestamp') or record.get('created_at') or harness.now()
                        db.execute('INSERT INTO events(task_id,created_at,stream,text) VALUES (?,?,?,?)',
                                   (task_id, event_ts, 'native',
                                    json.dumps(redacted_json_value(message), ensure_ascii=False)))
                    offset = handle.tell()

            if latest_activity:
                db.execute('UPDATE conversation_meta SET native_activity=?, attention_reason=?, last_summary=? WHERE task_id=?',
                           (latest_activity, latest_attention, latest_summary, task_id))
                if latest_activity in {'idle', 'blocked'}:
                    wake_dispatcher = True
            if new_user_message and _input_after_declaration(new_user_message_at, meta.get('agent_done_at')):
                # Only newly read user input invalidates an earlier completion. Tool
                # calls and turn-start events from the declaring turn must not undo
                # hub_mark_done, and a replay of the original prompt is not new work.
                db.execute('UPDATE conversation_meta SET agent_done_at=NULL, agent_done_summary=NULL WHERE task_id=?', (task_id,))
            db.execute('UPDATE conversation_meta SET native_path=?,native_offset=?,import_error=NULL WHERE task_id=?', (path, offset, task_id))
            if meaningful_activity:
                db.execute('UPDATE conversation_meta SET last_activity_at=? WHERE task_id=?', (harness.now(), task_id))
                wake_dispatcher = True
            db.execute("UPDATE conversation_meta SET native_activity='idle' WHERE task_id=? AND native_activity IS NULL", (task_id,))
        except (OSError, ValueError) as error:
            logger.warning("Failed reading native session for task %s at %s: %s", task_id, path, error)
            db.execute('UPDATE conversation_meta SET import_error=? WHERE task_id=?', (harness.redact(str(error)), task_id))
    if usage_batch is not None:
        performance.record_transcript_usage(
            task_id,
            usage_batch['agent'],
            input_tokens=usage_batch['input_tokens'],
            output_tokens=usage_batch['output_tokens'],
            cache_read_tokens=usage_batch['cache_read_tokens'],
            cache_write_tokens=usage_batch['cache_write_tokens'],
            reasoning_tokens=usage_batch['reasoning_tokens'],
            thinking_duration_ms=usage_batch['thinking_duration_ms'],
            cost_usd=usage_batch['cost_usd'],
            model=usage_batch['model'],
            reasoning_effort=usage_batch['reasoning_effort'],
            service_tier=usage_batch['service_tier'],
            llm_calls=usage_batch['llm_calls'],
            models_used=usage_batch['models_used'],
            cumulative=usage_batch['cumulative'],
        )
    if wake_dispatcher:
        wake_queue_dispatcher()


def session_project_path(task):
    saved = task.get('session_project_path')
    if isinstance(saved, str) and saved:
        return saved
    if task.get('_meta_session_project_path_checked'):
        return task.get('worktree') or task.get('project_path', '')
    with harness.db() as db:
        row = db.execute('SELECT session_project_path FROM conversation_meta WHERE task_id=?', (task.get('id'),)).fetchone()
    if row and row['session_project_path']:
        return row['session_project_path']
    # A Hub writing task runs inside its own worktree, so the runner records the
    # worktree while the task row keeps the base repository.
    return task.get('worktree') or task.get('project_path', '')


def resolve_directory(value):
    """Absolute real path for a saved directory, or None when it is unusable."""
    if not isinstance(value, str) or not value:
        return None
    try:
        return os.path.realpath(os.path.expanduser(value))
    except (OSError, ValueError):
        return None


def task_directories(task):
    """Directories this conversation may own, most specific first."""
    directories = []
    for value in (session_project_path(task), task.get('worktree'), task.get('project_path')):
        directory = resolve_directory(value)
        if directory and directory not in directories:
            directories.append(directory)
    return directories


def session_directory(task, record):
    """The session directory for a verified record, or None when it belongs to another task."""
    directory = resolve_directory((record or {}).get('project'))
    if not directory or directory not in task_directories(task):
        return None
    return directory


def terminal_directory(task, record):
    """Directory verification shared by every terminal action; always fails closed."""
    directory = session_directory(task, record)
    if not directory:
        found = resolve_directory((record or {}).get('project')) or 'unknown'
        raise ValueError(
            'Terminal working directory changed. Refresh its saved metadata first. '
            f"The saved session directory {found} is not part of this conversation."
        )
    return directory

def parse_timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        return dt.datetime.fromisoformat(value.replace('Z', '+00:00')).astimezone(dt.timezone.utc)
    except ValueError:
        return None


def checkpoint_path(task_id):
    if not isinstance(task_id, str) or not re.fullmatch(r'[A-Za-z0-9._-]{1,160}', task_id):
        return None
    return harness.STATE_DIR / 'checkpoints' / (task_id + '.txt')


def latest_assistant_answer(task_id, db=None):
    if db is None:
        with harness.db() as connection:
            rows = connection.execute(
                "SELECT id,created_at,stream,text FROM events WHERE task_id=? ORDER BY id DESC LIMIT 200",
                (task_id,),
            ).fetchall()
    else:
        rows = db.execute(
            "SELECT id,created_at,stream,text FROM events WHERE task_id=? ORDER BY id DESC LIMIT 200",
            (task_id,),
        ).fetchall()
    for row in rows:
        value = present(dict(row), imported=False)
        if value and value.get('role') == 'assistant' and isinstance(value.get('text'), str) and value['text'].strip():
            return {'id': row['id'], 'created_at': row['created_at'], 'text': value['text'], 'phase': value.get('phase')}
    return None


def checkpoint_document(task, answer, captured_at):
    source = 'Final answer' if answer.get('phase') == 'final_answer' else 'Last assistant answer'
    report = harness.redact(answer['text']).strip()[:CHECKPOINT_MAX_TEXT]
    return '\n'.join((
        'Agent Hub checkpoint (agent-reported)',
        f"Project: {task.get('project_name') or task.get('project_path') or 'Unknown'}",
        f"Directory: {task.get('worktree') or task.get('session_project_path') or task.get('project_path') or 'Unknown'}",
        f"Thread: {task.get('title') or task.get('id')}",
        f"Status: {task.get('status') or 'unknown'}",
        f"Captured: {captured_at}",
        f"Source: {source}",
        '',
        report,
    ))


def write_checkpoint_file(task_id, text):
    path = checkpoint_path(task_id)
    if not path:
        return
    temporary = path.with_name('.' + path.name + '.tmp')
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary.write_text(text, encoding='utf-8')
        temporary.chmod(0o600)
        os.replace(temporary, path)
    except OSError:
        try:
            temporary.unlink()
        except OSError:
            pass


def maybe_publish_checkpoint(task, meta, now=None):
    if not meta or task.get('status') in {'running', 'queued', 'waiting'} or task.get('terminal_live') or task.get('queued_count'):
        return meta
    quiet_at = parse_timestamp(meta.get('last_activity_at'))
    now = now or parse_timestamp(harness.now())
    if not quiet_at or not now or now - quiet_at < CHECKPOINT_QUIET_PERIOD:
        return meta
    answer = latest_assistant_answer(task['id'])
    if not answer or int(meta.get('checkpoint_source_id') or 0) >= int(answer['id']):
        return meta
    captured_at = harness.now()
    source = 'final_answer' if answer.get('phase') == 'final_answer' else 'last_assistant_answer'
    text = checkpoint_document(task, answer, captured_at)
    # ponytail: the DB is canonical; a failed derived export can be retried on the next read.
    write_checkpoint_file(task['id'], text)
    with harness.db() as db:
        db.execute('UPDATE conversation_meta SET checkpoint_text=?,checkpoint_at=?,checkpoint_source_id=?,checkpoint_source=? WHERE task_id=?',
                   (text, captured_at, answer['id'], source, task['id']))
    project_id = task.get('project_id') or meta.get('project_id')
    if project_id and project_id != 'external':
        clean_ans = clean_summary(answer.get('text', ''), limit=500)
        try:
            harness.add_project_memory(
                project_id=project_id,
                category='checkpoint',
                content=clean_ans,
                key=task.get('title') or task.get('id'),
                source_task_id=task['id'],
            )
        except Exception:
            pass
    return meta | {'checkpoint_text': text, 'checkpoint_at': captured_at, 'checkpoint_source_id': answer['id'], 'checkpoint_source': source}


def scx_retention_deadline(task, record=None):
    if not task.get('archived_at'):
        return None
    record = record or terminal_record(task)
    values = []
    for value in (task.get('archived_at'), task.get('last_activity_at'), record and record.get('last_resumed_at')):
        parsed = parse_timestamp(value)
        if parsed:
            values.append(parsed)
    if not values:
        return None
    deadline = max(values) + SCX_ARCHIVE_RETENTION

    return deadline.isoformat(timespec='seconds').replace('+00:00', 'Z')

def _cached_answer_cursor(task_id, max_event_id):
    if not max_event_id:
        return 0
    cache_key = (str(harness.DB_PATH), task_id)
    with _answer_cursor_lock:
        hit = _answer_cursor_cache.get(cache_key)
        if hit is not None and hit[0] == max_event_id:
            return hit[1]
    answer = latest_assistant_answer(task_id)
    cursor = answer['id'] if answer else 0
    with _answer_cursor_lock:
        if len(_answer_cursor_cache) > 4096:
            _answer_cursor_cache.clear()
        _answer_cursor_cache[cache_key] = (max_event_id, cursor)
    return cursor


def _build_conversation_summary(
    task,
    meta,
    project,
    latest,
    queued_count,
    queued_rows,
    queue_error,
    record,
    panes,
    matching,
    *,
    session_path,
    include_details=False,
    allow_answer_scan=True,
    max_event_id=None,
    dev=None,
    task_claims=(),
    claim_conflicts=(),
    meta_for_checkpoint=None,
):
    terminal_live = bool(record and panes)
    terminal_verified = bool(record and session_directory(task, record) and len(matching) == 1)
    archived = meta.get('archived_at') or task['archived_at']
    error = meta.get('import_error') or task.get('error')
    scx_name = record['name'] if record else meta.get('scx_name')
    # The agent-decided name is the session identity; it stays visible in the Hub
    # before the terminal record exists, not just once a session has started.
    session_name = scx_name or meta.get('session_name')
    retention_task = task | {'archived_at': archived, 'last_activity_at': meta.get('last_activity_at')}
    scx_delete_after = scx_retention_deadline(retention_task, record)
    hosted_prompt = pending_prompt(meta, terminal_verified, bool(record), record, task['agent'], task_id=task['id'])
    dismissed_attention = meta.get('dismissed_prompt') == '__attention__'
    if hosted_prompt:
        activity_status = 'pending'
    elif task['status'] in {'running', 'queued', 'waiting'}:
        if meta.get('native_activity') == 'pending' and not dismissed_attention:
            activity_status = 'pending'
        else:
            activity_status = 'working' if task['status'] == 'running' else 'pending'
    elif terminal_live:
        native_act = meta.get('native_activity') or 'idle'
        if native_act == 'pending' and dismissed_attention:
            native_act = 'idle'
        activity_status = native_act
    elif task['status'] in {'failed', 'blocked'} or meta.get('import_error'):
        activity_status = 'blocked'
    else:
        activity_status = 'idle'
    activity_stamp = latest or task['finished_at'] or task['created_at']
    if meta.get('native_path'):
        try:
            activity_stamp = max(
                activity_stamp,
                dt.datetime.fromtimestamp(Path(meta['native_path']).stat().st_mtime, dt.timezone.utc)
                .isoformat()
                .replace('+00:00', 'Z'),
            )
        except OSError:
            pass
    resolved_title = (
        meta.get('title')
        or (record.get('display_name') or record['name'] if record else None)
        or session_name
        or native_title(task['native_session_id'])
        or title(task['prompt'])
    )
    if meta_for_checkpoint is not None:
        meta = meta_for_checkpoint(
            task | {'project_name': project['name'], 'title': resolved_title, 'terminal_live': terminal_live, 'queued_count': queued_count},
            meta,
        )
    attention_reason = None
    if meta.get('attention_reason'):
        try:
            attention_reason = json.loads(meta['attention_reason'])
        except (ValueError, TypeError):
            attention_reason = {'type': 'attention', 'text': str(meta['attention_reason'])}
        if (isinstance(attention_reason, dict)
                and attention_reason.get('type') in {'pending', 'question', 'approval'}
                and (dismissed_attention
                     or (not hosted_prompt and not terminal_live and task['status'] not in {'running', 'queued', 'waiting'}))):
            attention_reason = None
    elif activity_status == 'pending':
        attention_reason = {'type': 'pending', 'text': 'Agent is waiting for input.'}
    elif activity_status == 'blocked':
        attention_reason = {'type': 'error', 'text': error or 'Agent is blocked.'}

    # An error stays on the task row for good (the harness never clears it), so the person
    # can acknowledge it. The acknowledgement is tied to the exact failure it was made
    # against: a different error text, or a later finish, produces a new signature and the
    # conversation surfaces again.
    error_signature = None
    shown_error = attention_reason if attention_reason and attention_reason.get('type') == 'error' else None
    if error or shown_error or activity_status == 'blocked':
        error_signature = json.dumps([error, shown_error and shown_error.get('text'), task['finished_at']])
    error_resolved = bool(error_signature and meta.get('resolved_error') == error_signature)
    if error_resolved:
        error = None
        if shown_error:
            attention_reason = None
        if activity_status == 'blocked':
            activity_status = 'idle'

    summary = meta.get('last_summary')
    latest_answer = None
    if not summary:
        if meta.get('checkpoint_text'):
            chk = meta['checkpoint_text']
            summary = clean_summary(chk.split('\n\n', 1)[-1] if '\n\n' in chk else chk)
        elif allow_answer_scan:
            latest_answer = latest_assistant_answer(task['id'])
            if latest_answer and latest_answer.get('text'):
                summary = clean_summary(latest_answer['text'])
                if summary:
                    try:
                        with harness.db() as db:
                            db.execute('INSERT OR IGNORE INTO conversation_meta(task_id) VALUES (?)', (task['id'],))
                            db.execute('UPDATE conversation_meta SET last_summary=? WHERE task_id=? AND last_summary IS NULL',
                                       (summary, task['id']))
                    except Exception:
                        pass
            elif task.get('prompt'):
                summary = clean_summary(task['prompt'])
        elif task.get('prompt'):
            summary = clean_summary(task['prompt'])

    completion_stamp = None
    if meta.get('agent_done_at') and activity_status not in {'working', 'pending'} and not hosted_prompt:
        if allow_answer_scan:
            if latest_answer is None:
                latest_answer = latest_assistant_answer(task['id'])
            answer_cursor = latest_answer['id'] if latest_answer else 0
        else:
            answer_cursor = _cached_answer_cursor(task['id'], max_event_id)
        completion_stamp = f"{meta['agent_done_at']}:{answer_cursor}"
    reviewed_completion_stamp = meta.get('reviewed_completion_stamp')
    if include_details and task.get('agent') in {'agy', 'claude'}:
        try:
            native_subagents, native_swarm = native_subagents_overview(task, meta, terminal_live=terminal_live)
        except Exception as sub_err:
            logger.warning("Failed discovering native subagents for %s: %s", task.get('id'), sub_err)
            native_subagents, native_swarm = [], None
    else:
        native_subagents, native_swarm = [], None

    return task | {
        'title': resolved_title,
        'last_turn_settings': json.loads(meta['last_turn_settings']) if meta.get('last_turn_settings') else None,
        'pending_settings': json.loads(meta['pending_settings']) if meta.get('pending_settings') else None,
        'settings_error': meta.get('settings_error'),
        'summary': summary,
        'attention_reason': attention_reason,
        'project_id': project['id'],
        'project_name': project['name'],
        'updated_at': activity_stamp, 'source': 'terminal' if meta.get('scx_name') else 'hub',
        'terminal_runner': record.get('runner') if record else None,
        'terminal_live': terminal_live, 'terminal_verified': terminal_verified,
        'scx': bool(scx_name), 'scx_name': scx_name,
        'tmux_session': scx_name,
        'session_name': session_name,
        'tmux_available': terminal_live, 'archived_at': archived,
        'last_activity_at': meta.get('last_activity_at'),
        'scx_delete_after': scx_delete_after,
        'checkpoint_text': meta.get('checkpoint_text'),
        'checkpoint_at': meta.get('checkpoint_at'),
        'checkpoint_source': meta.get('checkpoint_source'),
        'activity_status': activity_status,
        'agent_done_at': meta.get('agent_done_at'),
        'agent_done_summary': meta.get('agent_done_summary'),
        'parent_task_id': meta.get('parent_task_id'),
        'spawn_role': meta.get('spawn_role'),
        'spawn_kind': meta.get('spawn_kind'),
        'spawn_depth': meta.get('spawn_depth') or 0,
        'spawned_by': meta.get('spawn_origin'),
        'completion_stamp': completion_stamp,
        'reviewed_completion_stamp': reviewed_completion_stamp,
        # A spawned subagent's completion is reported to its parent through the spawn
        # tools; it must never queue as "ready for review" for the person.
        'review_required': bool(completion_stamp and reviewed_completion_stamp != completion_stamp
                                and meta.get('spawn_role') != 'subagent'),
        'pending_prompt': hosted_prompt,
        'can_send': not archived and not meta.get('import_error') and (
            task['agent'] == 'codex'
            or terminal_verified or bool(task['native_session_id']) and not terminal_live
            or task['status'] in {'queued', 'running', 'waiting'} and not terminal_live
        ),
        'queued_count': queued_count,
        'queued_messages': [
            {'id': f"queue-{item['id']}", 'queue_id': item['id'], 'order': item['queue_order'],
             'request_id': item['request_id'], 'role': 'user', 'text': item['prompt'],
             'kind': item['kind'], 'queue_status': item['status'], 'created_at': item['created_at'],
             'error': item['error'], 'queued': True}
            for item in queued_rows
        ],
        'queue_error': queue_error['error'] if queue_error and queue_error['status'] in {'failed', 'uncertain'} else None,
        'session_project_path': session_path,
        'project_assignment': bool(meta.get('project_id')),
        'error': error,
        'error_signature': None if error_resolved else error_signature,
        'error_resolved': error_resolved,
        'dev': dev,
        'file_claims': list(task_claims) if include_details else [],
        'claim_conflicts': list(claim_conflicts) if include_details else [],
        'subagents': native_subagents,
        'swarm': native_swarm,
    }


def get(task_id, sync=True, include_details=True):
    """One summary; list callers can skip detail fields their response omits."""
    if sync:
        sync_native(task_id)
    if LOCK.held_by_current_thread():
        without_global_lock(harness.reconcile_if_stale)
    task = harness.get_task(task_id)
    with harness.db() as db:
        row = db.execute('SELECT * FROM conversation_meta WHERE task_id=?', (task_id,)).fetchone()
        latest = db.execute('SELECT MAX(created_at) FROM events WHERE task_id=?', (task_id,)).fetchone()[0]
        queued_count = db.execute(
            "SELECT COUNT(*) FROM conversation_queue WHERE task_id=? AND status IN ('queued','dispatching')",
            (task_id,),
        ).fetchone()[0]
        queue_error = db.execute(
            "SELECT status,error FROM conversation_queue WHERE task_id=? ORDER BY id DESC LIMIT 1",
            (task_id,),
        ).fetchone()
        project_id = row['project_id'] if row and row['project_id'] else task['project_id']
        project = db.execute('SELECT * FROM projects WHERE id=?', (project_id,)).fetchone()
        if project and project['id'].startswith('terminal-'):
            project = db.execute(
                "SELECT * FROM projects WHERE path=? AND id NOT LIKE 'terminal-%'",
                (task['project_path'],),
            ).fetchone()
        # Failed rows are included so a dead letter stays visible in the thread as "Not
        # sent"; it used to vanish from the UI while the send was silently gone.
        queued_rows = db.execute(
            "SELECT id,request_id,prompt,kind,status,created_at,error,queue_order FROM conversation_queue "
            "WHERE task_id=? AND status IN ('queued','dispatching','failed','uncertain') "
            "ORDER BY COALESCE(queue_order,id),id LIMIT 50",
            (task_id,),
        ).fetchall()
    meta = dict(row) if row else {}
    project = dict(project) if project else EXTERNAL_PROJECT
    latest_stamp = parse_timestamp(latest)
    known_stamp = parse_timestamp(meta.get('last_activity_at'))
    if latest_stamp and (not known_stamp or latest_stamp > known_stamp):
        meta['last_activity_at'] = latest
        with harness.db() as db:
            db.execute('UPDATE conversation_meta SET last_activity_at=? WHERE task_id=?', (latest, task_id))
    session_path = meta.get('session_project_path') or task.get('worktree') or task.get('project_path', '')
    task_for_dir = task | {'session_project_path': meta.get('session_project_path'), '_meta_session_project_path_checked': True}
    record = terminal_record(task_for_dir)
    panes = tmux_panes_cached(terminal_tmux_name(record)) if record else []
    matching = [p for p in panes if p in terminal_native_processes(task_for_dir)]
    if panes and not matching and terminal_owned_elsewhere(task_for_dir, record, panes):
        panes, matching = [], []
    dev = harness.dev_for_task(task) if include_details else None
    if include_details:
        try:
            task_claims = harness.get_task_claims(task_id)
            claim_conflicts = harness.check_claim_conflicts(project['id'], task_id, [c['file_path'] for c in task_claims]) if project.get('id') else []
        except Exception:
            task_claims = []
            claim_conflicts = []
    else:
        task_claims = []
        claim_conflicts = []
    return _build_conversation_summary(
        task,
        meta,
        project,
        latest,
        queued_count,
        queued_rows,
        queue_error,
        record,
        panes,
        matching,
        session_path=session_path,
        include_details=include_details,
        allow_answer_scan=True,
        dev=dev,
        task_claims=task_claims,
        claim_conflicts=claim_conflicts,
        meta_for_checkpoint=maybe_publish_checkpoint,
    )


# The sidebar, inbox, and alerts render titles, status dots, badges and short summaries.
# They never show transcripts, dev logs, checkpoints, git metadata, or raw prompts, so
# listing() projects each row to lightweight summary fields and drops null/false defaults.
# The selected conversation gets full details from GET /api/conversations/<id> and SSE.
LISTING_SUMMARY_LIMIT = 140
LISTING_FIELDS = (
    'id', 'title', 'project_id', 'project_name', 'agent', 'source',
    'status', 'activity_status',
    'created_at', 'updated_at', 'finished_at', 'archived_at', 'last_activity_at',
    'parent_task_id', 'spawn_role',
    'pending_prompt', 'attention_reason', 'error', 'error_signature',
    'agent_done_at', 'completion_stamp', 'reviewed_completion_stamp', 'review_required',
    'terminal_live', 'session_name', 'can_send', 'queued_count',
    'model', 'reasoning_effort', 'service_tier', 'permission_mode', 'read_only',
    'summary',
)
LISTING_OMIT = ('checkpoint_text', 'dev', 'file_claims', 'claim_conflicts', 'log_path', 'session_project_path', 'prompt', 'subagents', 'swarm')
LISTING_MAX_LIMIT = 2000


def _listing_summary_entry(entry):
    """Project one conversation summary down to lightweight non-default list fields."""
    archived = bool(entry.get('archived_at') or entry.get('status') == 'archived')
    out = {}
    for key in LISTING_FIELDS:
        if key not in entry:
            continue
        value = entry[key]
        if key == 'summary':
            if archived or not isinstance(value, str) or not value:
                continue
            if len(value) > LISTING_SUMMARY_LIMIT:
                value = value[:LISTING_SUMMARY_LIMIT - 1] + '…'
        elif value is None or value is False or value == [] or value == {}:
            continue
        elif key in ('read_only', 'queued_count') and not value:
            continue
        out[key] = value
    return out


def _unavailable_conversation(task, error):
    """One row's fallback so a single unreadable conversation cannot 400 the sidebar."""
    stamp = task.get('finished_at') or task.get('created_at') or harness.now()
    return {
        'id': task['id'],
        'project_id': task['project_id'],
        'agent': task.get('agent'),
        'title': title(task.get('prompt')),
        'status': 'failed',
        'activity_status': 'blocked',
        'updated_at': stamp,
        'created_at': task.get('created_at'),
        'finished_at': task.get('finished_at'),
        'archived_at': task.get('archived_at'),
        'queued_count': 0,
        'queued_messages': [],
        'source': 'hub',
        'attention_reason': {'type': 'error', 'text': 'Conversation unavailable: ' + harness.redact(str(error))},
        'error': harness.redact(str(error)),
    }


_listing_mode = threading.local()
_snapshot_maintenance = {}
_snapshot_maintenance_lock = threading.Lock()
DISCOVER_PROJECTS_TTL = 60.0
DISCOVER_TTL = 30.0
CLEANUP_ARCHIVED_TTL = 60.0


def _terminal_state_dir_mtimes():
    mtimes = []
    for directory in (SCX_DIR, SAGY_DIR, SAG_DIR, SCMD_DIR, SCC_DIR, SCLAUDE_DIR):
        try:
            mtimes.append((str(directory), directory.stat().st_mtime_ns))
        except OSError:
            mtimes.append((str(directory), None))
    return tuple(mtimes)


def _run_snapshot_maintenance(db_key):
    now = time.monotonic()
    mtimes = _terminal_state_dir_mtimes()
    with _snapshot_maintenance_lock:
        state = _snapshot_maintenance.setdefault(db_key, {
            'projects_at': 0.0,
            'discover_at': 0.0,
            'discover_mtimes': None,
            'cleanup_at': 0.0,
        })
        run_projects = now - state['projects_at'] >= DISCOVER_PROJECTS_TTL
        run_discover = (now - state['discover_at'] >= DISCOVER_TTL) or (mtimes != state['discover_mtimes'])
        run_cleanup = now - state['cleanup_at'] >= CLEANUP_ARCHIVED_TTL
        if run_projects:
            state['projects_at'] = now
        if run_discover:
            state['discover_at'] = now
            state['discover_mtimes'] = mtimes
        if run_cleanup:
            state['cleanup_at'] = now
    if run_projects:
        discover_projects()
    if run_discover:
        discover()
    if run_cleanup:
        cleanup_archived()


def listing():
    if getattr(_listing_mode, 'in_snapshot', False):
        _run_snapshot_maintenance(str(harness.DB_PATH))
    else:
        discover_projects()
        discover()
        cleanup_archived()

    with harness.db() as db:
        tasks = [
            dict(row)
            for row in db.execute('SELECT * FROM tasks ORDER BY created_at DESC').fetchall()
            if row['project_id'] not in HIDDEN_PROJECT_IDS
        ]
        meta_by_task = {
            row['task_id']: dict(row)
            for row in db.execute('SELECT * FROM conversation_meta').fetchall()
        }

    needs_sync = []
    for task in tasks:
        meta = meta_by_task.get(task['id'])
        if not meta:
            continue
        combined = meta | {
            'agent': task['agent'],
            'native_session_id': task['native_session_id'],
            'worktree': task.get('worktree'),
            'project_path': task.get('project_path'),
        }
        state, _ = _native_sync_state(combined)
        if state != 'skip':
            needs_sync.append(task['id'])

    for task_id in needs_sync:
        try:
            sync_native(task_id)
        except Exception as error:
            logger.warning("Native sync failed during listing for %s: %s", task_id, error)

    with harness.db() as db:
        if needs_sync:
            placeholders = ','.join('?' for _ in needs_sync)
            refreshed_tasks = {
                row['id']: dict(row)
                for row in db.execute(f'SELECT * FROM tasks WHERE id IN ({placeholders})', needs_sync).fetchall()
            }
            tasks = [refreshed_tasks.get(task['id'], task) for task in tasks]
            for row in db.execute(f'SELECT * FROM conversation_meta WHERE task_id IN ({placeholders})', needs_sync).fetchall():
                meta_by_task[row['task_id']] = dict(row)

        event_stats = {
            row['task_id']: (row['latest'], row['max_id'])
            for row in db.execute('SELECT task_id, MAX(created_at) AS latest, MAX(id) AS max_id FROM events GROUP BY task_id').fetchall()
        }
        projects_rows = [dict(row) for row in db.execute('SELECT * FROM projects').fetchall()]
        queued_by_task = {}
        queued_counts = {}
        for row in db.execute(
            "SELECT id,task_id,request_id,prompt,kind,status,created_at,error,queue_order FROM conversation_queue "
            "WHERE status IN ('queued','dispatching','failed','uncertain') "
            "ORDER BY COALESCE(queue_order,id),id"
        ).fetchall():
            tid = row['task_id']
            if row['status'] in {'queued', 'dispatching'}:
                queued_counts[tid] = queued_counts.get(tid, 0) + 1
            bucket = queued_by_task.setdefault(tid, [])
            if len(bucket) < 50:
                bucket.append(dict(row))
        queue_errors = {
            row['task_id']: dict(row)
            for row in db.execute(
                'SELECT task_id,status,error FROM conversation_queue '
                'WHERE id IN (SELECT MAX(id) FROM conversation_queue GROUP BY task_id)'
            ).fetchall()
        }

        activity_updates = []
        for task in tasks:
            tid = task['id']
            meta = meta_by_task.get(tid)
            if not meta:
                continue
            latest = event_stats.get(tid, (None, None))[0]
            latest_stamp = parse_timestamp(latest)
            known_stamp = parse_timestamp(meta.get('last_activity_at'))
            if latest_stamp and (not known_stamp or latest_stamp > known_stamp):
                meta['last_activity_at'] = latest
                activity_updates.append((latest, tid))
        if activity_updates:
            db.execute('BEGIN IMMEDIATE')
            db.executemany('UPDATE conversation_meta SET last_activity_at=? WHERE task_id=?', activity_updates)

    projects_by_id = {p['id']: p for p in projects_rows}
    non_terminal_projects_by_path = {
        p['path']: p for p in projects_rows if not str(p['id']).startswith('terminal-')
    }

    records_by_agent_native = {}
    records_by_agent_name = {}
    for agent in TERMINAL_AGENTS:
        for rec in terminal_records_cached(agent):
            records_by_agent_native.setdefault((agent, rec['native_session_id']), rec)
            records_by_agent_name[(agent, rec['name'])] = rec
    all_panes, bulk_panes_ok = _tmux_panes_all_with_status()

    conversations = []
    failed = 0
    for task in tasks:
        try:
            tid = task['id']
            meta = meta_by_task.get(tid, {})
            latest, max_event_id = event_stats.get(tid, (None, None))
            project_id = meta.get('project_id') or task['project_id']
            project = projects_by_id.get(project_id)
            if project and str(project['id']).startswith('terminal-'):
                project = non_terminal_projects_by_path.get(task['project_path'])
            project = project or EXTERNAL_PROJECT

            agent = task.get('agent')
            native_id = task.get('native_session_id')
            record = records_by_agent_native.get((agent, native_id)) if native_id else None
            if not record and meta.get('scx_name'):
                record = records_by_agent_name.get((agent, meta['scx_name']))
            if not record and meta.get('scx_name') and native_id:
                record = ensure_terminal_record_fallback(task)

            session_path = meta.get('session_project_path') or task.get('worktree') or task.get('project_path', '')
            task_for_dir = task | {'session_project_path': meta.get('session_project_path'), '_meta_session_project_path_checked': True}
            if record:
                tname = terminal_tmux_name(record)
                panes = list(all_panes.get(tname, [])) if bulk_panes_ok else list(tmux_panes(tname) or [])
            else:
                panes = []
            if panes:
                matching = [p for p in panes if p in terminal_native_processes(task_for_dir)]
                if not matching and terminal_owned_elsewhere(task_for_dir, record, panes):
                    panes, matching = [], []
            else:
                matching = []

            entry = _build_conversation_summary(
                task,
                meta,
                project,
                latest,
                queued_counts.get(tid, 0),
                queued_by_task.get(tid, ()),
                queue_errors.get(tid),
                record,
                panes,
                matching,
                session_path=session_path,
                include_details=False,
                allow_answer_scan=False,
                max_event_id=max_event_id,
            )
            conversations.append(_listing_summary_entry(entry))
        except Exception as error:
            # A single bad row used to fail the whole comprehension, so every poll 400'd
            # the entire dashboard on every device until the row was fixed by hand.
            failed += 1
            logger.warning("Conversation %s could not be summarised: %s", task['id'], error)
            conversations.append(_listing_summary_entry(_unavailable_conversation(task, error)))
    conversations.sort(key=lambda item: dt.datetime.fromisoformat(item['updated_at'].replace('Z', '+00:00')).timestamp(), reverse=True)
    projects = display_projects(projects_rows, conversations)
    attach_project_branch_prefs(projects)
    projects.append(EXTERNAL_PROJECT.copy())
    # The sidebar builds project icons from this listing, so the icon URL has to travel
    # with the project here; /api/projects alone is never fetched by the frontend.
    for project in projects:
        icon_path = resolve_project_icon(project.get('path'))
        project['icon_url'] = f"/api/projects/{project['id']}/icon" if icon_path else None
    return {'conversations': conversations, 'projects': projects, 'failed_count': failed}


# listing() composes a full summary for every conversation. On a large archive that costs
# longer than the frontend's poll interval, so overlapping polls used to each start their
# own pass and the server fell behind permanently. One caller now computes while the rest
# wait for it and reuse the result, and the next TTL window is served from the snapshot.
LISTING_SNAPSHOT_TTL = 5.0
# If the computing pass wedges (a stuck subprocess, an unexpectedly huge read), waiters
# must not block forever: after this many seconds another caller takes the snapshot over.
LISTING_COMPUTE_TIMEOUT = 30.0
_listing_snapshot = {}
_listing_snapshot_gen = {}
_listing_snapshot_lock = threading.Condition()
_listing_wire_cache = {}
_listing_wire_lock = threading.Lock()


def invalidate_listing_snapshot():
    invalidate_projects_cache()
    key = str(harness.DB_PATH)
    with _listing_snapshot_lock:
        _listing_snapshot.pop(key, None)
        _listing_snapshot_gen[key] = _listing_snapshot_gen.get(key, 0) + 1
        _listing_snapshot_lock.notify_all()


def _compute_listing_for_snapshot(key, gen):
    previous_flag = getattr(_listing_mode, 'in_snapshot', False)
    _listing_mode.in_snapshot = True
    try:
        value = listing()
    except BaseException:
        with _listing_snapshot_lock:
            if _listing_snapshot_gen.get(key, 0) == gen:
                entry = _listing_snapshot.get(key)
                if entry and entry.get('value') is None:
                    _listing_snapshot.pop(key, None)
                elif entry:
                    entry['computing'] = False
            _listing_snapshot_lock.notify_all()
        raise
    finally:
        _listing_mode.in_snapshot = previous_flag
    with _listing_snapshot_lock:
        if _listing_snapshot_gen.get(key, 0) == gen:
            _listing_snapshot[key] = {'computing': False, 'at': time.monotonic(), 'value': value}
        _listing_snapshot_lock.notify_all()
    return value


def _start_listing_refresh_thread(key, gen):
    def worker():
        try:
            _compute_listing_for_snapshot(key, gen)
        except Exception as error:
            logger.warning("Background listing refresh failed: %s", error)
        finally:
            getattr(harness, 'close_db_pool', lambda: None)()

    try:
        threading.Thread(target=worker, name='listing-refresh', daemon=True).start()
    except RuntimeError:
        with _listing_snapshot_lock:
            entry = _listing_snapshot.get(key)
            if entry:
                entry['computing'] = False


def listing_snapshot():
    key = str(harness.DB_PATH)
    with _listing_snapshot_lock:
        while True:
            entry = _listing_snapshot.get(key)
            now = time.monotonic()
            if entry and entry.get('value') is not None:
                if now - entry['at'] < LISTING_SNAPSHOT_TTL:
                    return entry['value']
                if not entry.get('computing') or now - entry.get('started', 0.0) > LISTING_COMPUTE_TIMEOUT:
                    gen = _listing_snapshot_gen.get(key, 0)
                    entry['computing'] = True
                    entry['started'] = now
                    _start_listing_refresh_thread(key, gen)
                return entry['value']
            if entry and entry.get('computing'):
                if now - entry.get('started', 0.0) <= LISTING_COMPUTE_TIMEOUT:
                    _listing_snapshot_lock.wait(5)
                    continue
            gen = _listing_snapshot_gen.get(key, 0)
            _listing_snapshot[key] = {'computing': True, 'started': now, 'at': 0.0, 'value': None}
            break
    return _compute_listing_for_snapshot(key, gen)


def _normalize_listing_filters(limit=None, since=None, archived=None):
    parsed_limit = None
    if limit not in (None, ''):
        try:
            parsed_limit = int(limit)
        except (TypeError, ValueError) as error:
            raise ValueError('limit must be a positive integer') from error
        if parsed_limit < 1 or parsed_limit > LISTING_MAX_LIMIT:
            raise ValueError(f'limit must be between 1 and {LISTING_MAX_LIMIT}')

    parsed_since = None
    since_key = None
    if since not in (None, ''):
        parsed_since = parse_timestamp(str(since).strip())
        if parsed_since is None:
            raise ValueError('since must be a valid ISO-8601 timestamp')
        since_key = parsed_since.isoformat()

    archived_mode = 'all'
    if archived not in (None, ''):
        raw_archived = str(archived).strip().lower()
        if raw_archived in {'0', 'false', 'active'}:
            archived_mode = '0'
        elif raw_archived in {'1', 'true', 'archived'}:
            archived_mode = '1'
        elif raw_archived == 'all':
            archived_mode = 'all'
        else:
            raise ValueError('archived must be 0, 1, or all')

    return parsed_limit, parsed_since, since_key, archived_mode


def filter_listing(snapshot, *, limit=None, since=None, archived=None):
    parsed_limit, parsed_since, _since_key, archived_mode = _normalize_listing_filters(limit, since, archived)
    if parsed_limit is None and parsed_since is None and archived_mode == 'all':
        return snapshot

    items = snapshot.get('conversations') or []
    filtered = []
    for item in items:
        is_arch = bool(item.get('archived_at') or item.get('status') == 'archived')
        if archived_mode == '0' and is_arch:
            continue
        if archived_mode == '1' and not is_arch:
            continue
        if parsed_since is not None:
            stamp = parse_timestamp(
                item.get('updated_at') or item.get('last_activity_at')
                or item.get('finished_at') or item.get('created_at')
            )
            if stamp is None or stamp <= parsed_since:
                continue
        filtered.append(item)

    total = len(filtered)
    has_more = False
    if parsed_limit is not None and total > parsed_limit:
        filtered = filtered[:parsed_limit]
        has_more = True

    out = {
        'conversations': filtered,
        'projects': snapshot.get('projects', []),
        'failed_count': snapshot.get('failed_count', 0),
        'total': total,
    }
    if parsed_limit is not None:
        out['has_more'] = has_more
    return out


def listing_snapshot_wire(limit=None, since=None, archived=None):
    """Return (etag, encoded_json_bytes, gzipped_bytes) cached per snapshot and filter."""
    parsed_limit, parsed_since, since_key, archived_mode = _normalize_listing_filters(limit, since, archived)
    snapshot = listing_snapshot()
    snap_id = id(snapshot)
    cache_key = (snap_id, parsed_limit, since_key, archived_mode)
    with _listing_wire_lock:
        hit = _listing_wire_cache.get(cache_key)
        if hit is not None and hit[0] is snapshot:
            return hit[1], hit[2], hit[3]
    payload = snapshot if (parsed_limit is None and parsed_since is None and archived_mode == 'all') else filter_listing(
        snapshot, limit=parsed_limit, since=since_key, archived=archived_mode,
    )
    encoded = json.dumps(payload, ensure_ascii=True, separators=(',', ':')).encode('utf-8')
    etag = f'W/"{hashlib.sha256(encoded).hexdigest()}"'
    try:
        packed = gzip.compress(encoded, compresslevel=6, mtime=0)
    except (OSError, ValueError):
        packed = None
    gzipped = packed if packed and len(packed) < len(encoded) else None
    with _listing_wire_lock:
        if len(_listing_wire_cache) > 16:
            _listing_wire_cache.clear()
        _listing_wire_cache[cache_key] = (snapshot, etag, encoded, gzipped)
    return etag, encoded, gzipped


def terminal_check(task_id):
    """Lightweight terminal ownership check for WebSocket background rechecks.

    Uses cached terminal records and tmux_panes_cached without sync_native,
    maybe_publish_checkpoint, or fresh /proc scans.
    """
    task = harness.get_task(task_id)
    with harness.db() as db:
        row = db.execute(
            'SELECT archived_at, scx_name, session_project_path FROM conversation_meta WHERE task_id=?',
            (task_id,),
        ).fetchone()
    if task.get('archived_at') or (row and row['archived_at']):
        raise ValueError('Restore this conversation to use its terminal')
    agent = task.get('agent')
    native_id = task.get('native_session_id')
    meta_scx = row['scx_name'] if row else None
    meta_session_path = row['session_project_path'] if row else None
    record = None
    if native_id and agent in TERMINAL_AGENTS:
        record = next((r for r in terminal_records_cached(agent) if r['native_session_id'] == native_id), None)
    if not record and meta_scx and agent in TERMINAL_AGENTS:
        record = terminal_record_by_name(agent, meta_scx)
    if not record:
        raise ValueError(f"{terminal_agent_label(agent)} metadata is unavailable. The saved session was not changed.")
    task_for_dir = dict(task) | {'session_project_path': meta_session_path, '_meta_session_project_path_checked': True}
    if not session_directory(task_for_dir, record):
        raise ValueError('Terminal working directory changed. Refresh its saved metadata first.')
    name = validate_scx_name(terminal_tmux_name(record))
    panes = tmux_panes_cached(name)
    if not panes:
        raise ValueError(f"Cannot verify the live {terminal_agent_label(agent)} pane. Resume it and retry.")
    if terminal_owned_elsewhere(task_for_dir, record, panes, fresh=False):
        raise ValueError(f"Cannot verify the live {terminal_agent_label(agent)} pane. Resume it and retry.")
    return name


def push_candidates():
    """Lightweight attention candidates for push_notifications polling."""
    all_panes, bulk_panes_ok = _tmux_panes_all_with_status()
    hidden_placeholders = ','.join('?' for _ in HIDDEN_PROJECT_IDS)
    params = list(HIDDEN_PROJECT_IDS)
    cmd_clause = ''
    if bulk_panes_ok:
        if all_panes:
            pane_placeholders = ','.join('?' for _ in all_panes)
            cmd_clause = f' OR (t.agent = ? AND m.scx_name IN ({pane_placeholders}))'
            params.append('cmd')
            params.extend(all_panes.keys())
    else:
        cmd_clause = ' OR (t.agent = ? AND m.scx_name IS NOT NULL)'
        params.append('cmd')

    query = f'''
        SELECT t.id, t.project_id, t.project_path, t.worktree, t.agent, t.native_session_id,
               t.status, t.created_at, t.finished_at, t.archived_at, t.error,
               m.archived_at AS meta_archived_at, m.pending_prompt AS meta_pending_prompt,
               m.dismissed_prompt AS meta_dismissed_prompt,
               m.attention_reason AS meta_attention_reason, m.native_activity,
               m.scx_name, m.spawn_role, m.resolved_error, m.import_error,
               m.last_activity_at, m.native_path, m.session_project_path
        FROM tasks t
        LEFT JOIN conversation_meta m ON m.task_id = t.id
        WHERE t.project_id NOT IN ({hidden_placeholders})
          AND t.archived_at IS NULL
          AND (m.archived_at IS NULL OR m.archived_at = '')
          AND (
              t.status = 'failed'
              OR m.pending_prompt IS NOT NULL
              OR m.attention_reason IS NOT NULL
              OR m.native_activity = 'pending'
              {cmd_clause}
          )
    '''
    with harness.db() as db:
        rows = db.execute(query, params).fetchall()
    if not rows:
        return {'conversations': []}

    records_by_agent_native = {}
    records_by_agent_name = {}
    for agent in TERMINAL_AGENTS:
        for rec in terminal_records_cached(agent):
            records_by_agent_native.setdefault((agent, rec['native_session_id']), rec)
            records_by_agent_name[(agent, rec['name'])] = rec

    candidates = []
    for row in rows:
        task = dict(row)
        agent = task.get('agent')
        native_id = task.get('native_session_id')
        meta = {
            'pending_prompt': task.get('meta_pending_prompt'),
            'dismissed_prompt': task.get('meta_dismissed_prompt'),
            'attention_reason': task.get('meta_attention_reason'),
            'native_activity': task.get('native_activity'),
            'scx_name': task.get('scx_name'),
            'spawn_role': task.get('spawn_role'),
            'resolved_error': task.get('resolved_error'),
            'import_error': task.get('import_error'),
            'last_activity_at': task.get('last_activity_at'),
            'native_path': task.get('native_path'),
            'session_project_path': task.get('session_project_path'),
        }
        record = records_by_agent_native.get((agent, native_id)) if native_id else None
        if not record and meta.get('scx_name'):
            record = records_by_agent_name.get((agent, meta['scx_name']))
        task_for_dir = task | {'session_project_path': meta.get('session_project_path'), '_meta_session_project_path_checked': True}
        if record:
            tname = terminal_tmux_name(record)
            panes = list(all_panes.get(tname, [])) if bulk_panes_ok else list(tmux_panes(tname) or [])
        else:
            panes = []
        if panes:
            matching = [p for p in panes if p in terminal_native_processes(task_for_dir)]
            if not matching and terminal_owned_elsewhere(task_for_dir, record, panes):
                panes, matching = [], []
        else:
            matching = []
        terminal_live = bool(record and panes)
        terminal_verified = bool(record and session_directory(task_for_dir, record) and len(matching) == 1)
        hosted_prompt = pending_prompt(meta, terminal_verified, bool(record), record, agent, task_id=task['id'])
        dismissed_attention = meta.get('dismissed_prompt') == '__attention__'
        if hosted_prompt:
            activity_status = 'pending'
        elif task['status'] in {'running', 'queued', 'waiting'}:
            activity_status = 'pending' if (meta.get('native_activity') == 'pending' and not dismissed_attention) else ('working' if task['status'] == 'running' else 'pending')
        elif terminal_live:
            native_act = meta.get('native_activity') or 'idle'
            if native_act == 'pending' and dismissed_attention:
                native_act = 'idle'
            activity_status = native_act
        elif task['status'] in {'failed', 'blocked'} or meta.get('import_error'):
            activity_status = 'blocked'
        else:
            activity_status = 'idle'
        error = meta.get('import_error') or task.get('error')
        attention_reason = None
        if meta.get('attention_reason'):
            try:
                attention_reason = json.loads(meta['attention_reason'])
            except (ValueError, TypeError):
                attention_reason = {'type': 'attention', 'text': str(meta['attention_reason'])}
            if (isinstance(attention_reason, dict)
                    and attention_reason.get('type') in {'pending', 'question', 'approval'}
                    and (dismissed_attention
                         or (not hosted_prompt and not terminal_live and task['status'] not in {'running', 'queued', 'waiting'}))):
                attention_reason = None
        elif activity_status == 'pending':
            attention_reason = {'type': 'pending', 'text': 'Agent is waiting for input.'}
        elif activity_status == 'blocked':
            attention_reason = {'type': 'error', 'text': error or 'Agent is blocked.'}
        error_signature = None
        shown_error = attention_reason if attention_reason and attention_reason.get('type') == 'error' else None
        if error or shown_error or activity_status == 'blocked':
            error_signature = json.dumps([error, shown_error and shown_error.get('text'), task['finished_at']])
        error_resolved = bool(error_signature and meta.get('resolved_error') == error_signature)
        if error_resolved:
            if shown_error:
                attention_reason = None
            if activity_status == 'blocked':
                activity_status = 'idle'
        updated_at = meta.get('last_activity_at') or task.get('finished_at') or task.get('created_at')
        if meta.get('native_path'):
            try:
                native_mtime = dt.datetime.fromtimestamp(Path(meta['native_path']).stat().st_mtime, dt.timezone.utc).isoformat().replace('+00:00', 'Z')
                updated_at = max(updated_at, native_mtime) if updated_at else native_mtime
            except OSError:
                pass
        candidates.append({
            'id': task['id'],
            'status': 'finished' if error_resolved and task['status'] == 'failed' else task['status'],
            'archived_at': None,
            'spawn_role': meta.get('spawn_role'),
            'pending_prompt': hosted_prompt,
            'attention_reason': attention_reason,
            'updated_at': updated_at,
        })
    return {'conversations': candidates}


def health():
    """Cheap in-process counters for /api/health: no subprocesses and no full-table scans.

    The point is to make the queue and the database observable, since the dispatcher is a
    daemon thread whose failures used to be visible only indirectly through queue state.
    """
    queue = {}
    with harness.db() as db:
        for row in db.execute('SELECT status, COUNT(*) AS total FROM conversation_queue GROUP BY status'):
            queue[row['status']] = row['total']
        row = db.execute('SELECT MAX(id) AS latest FROM events').fetchone()
        latest_event = (row['latest'] or 0) if row else 0
    try:
        db_bytes = harness.DB_PATH.stat().st_size
    except OSError:
        db_bytes = 0
    return {
        'queue': queue,
        'queue_depth': sum(count for status, count in queue.items() if status in {'queued', 'dispatching'}),
        'queue_failed': queue.get('failed', 0),
        'latest_event_id': latest_event,
        'db_bytes': db_bytes,
        'queue_dispatcher_alive': bool(_queue_thread and _queue_thread.is_alive()),
        'pruned_events': _pruned_events,
        'event_retention_days': _env_int('AGENT_HUB_EVENT_RETENTION_DAYS', 30),
    }


_pruned_events = 0
_prune_lock = threading.Lock()


def _env_int(name, default):
    raw = os.environ.get(name)
    if raw is None or raw == '':
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def prune_history():
    """Delete old events for long-finished conversations, keeping a readable tail per task.

    `events` is by far the largest table and nothing had ever removed a row from it. Only
    conversations that already ended before the cutoff are considered, and the newest
    AGENT_HUB_EVENT_RETENTION_KEEP rows of each are kept so paging back still works near
    the end of a thread; older history for those threads is gone by design. Set
    AGENT_HUB_EVENT_RETENTION_DAYS=0 to disable, or raise it to keep more.
    """
    days = _env_int('AGENT_HUB_EVENT_RETENTION_DAYS', 30)
    keep = max(0, _env_int('AGENT_HUB_EVENT_RETENTION_KEEP', 2000))
    if days <= 0:
        return 0
    cutoff_stamp = parse_timestamp(
        (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)).isoformat(timespec='milliseconds').replace('+00:00', 'Z')
    )
    removed = 0
    with LOCK:
        with harness.db() as db:
            rows = db.execute(
                '''SELECT id, COALESCE(finished_at, created_at) AS ended FROM tasks
                    WHERE status IN ('finished','stopped','failed','archived')
                    ORDER BY ended ASC LIMIT 200'''
            ).fetchall()
            for row in rows:
                ended = parse_timestamp(row['ended'])
                if not ended or ended >= cutoff_stamp:
                    continue
                if keep:
                    boundary = db.execute(
                        'SELECT id FROM events WHERE task_id=? ORDER BY id DESC LIMIT 1 OFFSET ?',
                        (row['id'], keep - 1),
                    ).fetchone()
                    if not boundary:
                        continue
                    removed += db.execute('DELETE FROM events WHERE task_id=? AND id<?', (row['id'], boundary['id'])).rowcount
                else:
                    removed += db.execute('DELETE FROM events WHERE task_id=?', (row['id'],)).rowcount
    if removed:
        global _pruned_events
        with _prune_lock:
            _pruned_events += removed
        logger.info("Pruned %s events from conversations finished more than %s days ago", removed, days)
    return removed


def present(event, imported=False):
    stream, text = event['stream'], event['text']
    if stream == 'native':
        try:
            value = json.loads(text)
        except (TypeError, ValueError):
            return {'role': 'error', 'text': 'A saved activity event could not be read.'}
        if (isinstance(value, dict) and value.get('role') in {'user', 'assistant'}
                and value.get('text', '').strip() in {
                    'SCX_READY',
                    'SCX bootstrap: reply exactly SCX_READY. Do not use tools or modify files.',
                    'SAGENT_READY',
                    'SAGENT bootstrap: reply exactly SAGENT_READY. Do not use tools or modify files.',
                }):
            return None
        return value
    if imported and stream != 'system':
        return None
    if stream == 'input':
        return {'role': 'user', 'text': text}
    if stream == 'system':
        return {'role': 'error' if any(s in text.lower() for s in ('error', 'failed')) else 'activity', 'text': text}
    try:
        value = json.loads(text)
    except ValueError:
        return {'role': 'activity', 'text': text}
    if not isinstance(value, dict):
        return None
    item = value.get('item') or {}
    if value.get('type') == 'item.completed' and item.get('type') == 'agent_message':
        return {'role': 'assistant', 'text': str(item.get('text') or '')}
    if value.get('event') == 'result':
        result = value.get('result') if isinstance(value.get('result'), dict) else {}
        status = str(result.get('status') or '').strip().upper()
        response = result.get('response')
        if status not in {'', 'SUCCESS', 'COMPLETED', 'OK'}:
            return {'role': 'error', 'text': str(response or '').strip() or 'Agent reported status ' + status}
        if isinstance(response, str) and response.strip():
            return {'role': 'assistant', 'text': response}
        return None
    # Claude Code stream-json: the result record closes the turn. A successful run
    # already rendered its text in the assistant frames, so only failures surface
    # here. Command Code also reports a camelCase 'result' frame, which keeps its
    # own handling below.
    if value.get('type') == 'result' and ('is_error' in value or 'session_id' in value):
        subtype = str(value.get('subtype') or '')
        if value.get('is_error') or subtype.startswith('error'):
            return {'role': 'error', 'text': str(value.get('result') or 'Agent error')}
        return None
    normalized = activity.normalize(value)
    if normalized:
        return normalized
    if value.get('error') or value.get('subtype') == 'error':
        return {'role': 'error', 'text': str(value.get('error') or 'Agent error')}
    for key in ('finalText', 'response', 'result'):
        if isinstance(value.get(key), str) and value[key].strip():
            return {'role': 'assistant', 'text': value[key]}
    # Claude Code assistant frames (transcript and stream-json share the shape): text
    # renders as the message, tool blocks render as activity rows.
    if value.get('type') == 'assistant' and isinstance(value.get('message'), dict):
        texts, tool_uses, _ = claude_message_parts(value)
        text = '\n'.join(texts).strip()
        if text:
            return {'role': 'assistant', 'text': text}
        for tool_use in tool_uses:
            tool_name = tool_use.get('name', 'tool')
            tool_input = tool_use.get('input') if isinstance(tool_use.get('input'), dict) else {}
            norm_record = {
                'type': 'response_item',
                'payload': {
                    'type': 'custom_tool_call',
                    'name': activity.claude_tool(tool_name),
                    'command': tool_input.get('command'),
                    'path': tool_input.get('file_path') or tool_input.get('path') or tool_input.get('notebook_path'),
                    'query': tool_input.get('pattern') or tool_input.get('query'),
                    'arguments': tool_input,
                    'call_id': tool_use.get('id', f"{value.get('uuid')}-{tool_name}"),
                }
            }
            normalized = activity.normalize(norm_record)
            if normalized:
                return normalized
    return None


def messages(task_id, before=None, after=None):
    harness.get_task(task_id)
    sync_native(task_id)
    with harness.db() as db:
        meta = db.execute('SELECT native_path FROM conversation_meta WHERE task_id=?', (task_id,)).fetchone()
        imported = bool(meta and meta['native_path'] is not None)
        # Page over raw event IDs so invisible protocol events still advance the cursor.
        where, args = 'task_id=?', [task_id]
        if before is not None:
            where += ' AND id<?'; args.append(before)
        if after is not None:
            where += ' AND id>?'; args.append(after)
        order = 'ASC' if after is not None else 'DESC'
        rows = db.execute(f'SELECT * FROM events WHERE {where} ORDER BY id {order} LIMIT 101', args).fetchall()
        more = len(rows) > 100
        rows = rows[:100]
        if after is None:
            rows = list(reversed(rows))
        output = []
        for row in rows:
            item = present(row, imported)
            if item and item.get('text'):
                output.append(item | {'id': row['id'], 'created_at': row['created_at']})
        cursor = rows[-1]['id'] if rows else (after or 0)
        return {'messages': output, 'has_more': more, 'before': rows[0]['id'] if rows and more else None, 'cursor': cursor}


def _search_words(value):
    folded = unicodedata.normalize('NFKD', str(value)).casefold()
    folded = ''.join(char for char in folded if not unicodedata.combining(char))
    return re.findall(r'[^\W_]+', folded, flags=re.UNICODE)


def _search_snippet(value, terms, limit=280):
    text = ' '.join(harness.redact(str(value or '')).split())
    folded_terms = set(terms)
    match = next((item for item in re.finditer(r'[^\W_]+', text, flags=re.UNICODE)
                  if _search_words(item.group()) and _search_words(item.group())[0] in folded_terms), None)
    start = max(0, (match.start() if match else 0) - limit // 3)
    end = min(len(text), start + limit)
    return ('…' if start else '') + text[start:end].strip() + ('…' if end < len(text) else '')


def search(q, project_id=None, limit=20):
    """Search visible redacted messages and checkpoint reports using SQLite FTS5."""
    if not isinstance(q, str) or not q.strip() or len(q) > 256:
        raise ValueError('Search text must contain 1–256 characters')
    if project_id is not None and (not isinstance(project_id, str) or len(project_id) > 160):
        raise ValueError('Invalid project filter')
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 50:
        raise ValueError('Search limit must be between 1 and 50')
    terms = list(dict.fromkeys(_search_words(q)))
    if not terms or len(terms) > 12:
        raise ValueError('Search text must contain 1–12 words')
    match_query = ' AND '.join('"' + term + '"' for term in terms)
    project_id = project_id.strip() if project_id else None
    project_expr = "CASE WHEN base_project.id LIKE 'terminal-%' THEN COALESCE(path_project.id,'external') ELSE COALESCE(base_project.id,NULLIF(m.project_id,''),t.project_id,'external') END"
    project_name_expr = "CASE WHEN base_project.id LIKE 'terminal-%' THEN COALESCE(path_project.name,'External') ELSE COALESCE(base_project.name,'External') END"
    joins = '''
        JOIN tasks t ON t.id=e.task_id
        LEFT JOIN conversation_meta m ON m.task_id=t.id
        LEFT JOIN projects base_project ON base_project.id=COALESCE(NULLIF(m.project_id,''),t.project_id)
        LEFT JOIN projects path_project ON base_project.id LIKE 'terminal-%' AND path_project.path=t.project_path AND path_project.id NOT LIKE 'terminal-%'
    '''
    where = [f'{project_expr} NOT IN (' + ','.join('?' for _ in HIDDEN_PROJECT_IDS) + ')']
    args = list(HIDDEN_PROJECT_IDS)
    if project_id:
        where.append(f'{project_expr}=?')
        args.append(project_id)
    filter_sql = ' AND '.join(where)
    results = []
    truncated = False
    with harness.db() as db:
        cursor = 2**63 - 1
        scanned = 0
        while len(results) < limit and scanned < 5000:
            rows = db.execute(f'''
                SELECT e.id AS message_id,e.task_id,e.created_at,e.stream,e.text,
                       t.prompt,t.native_session_id,t.project_path,m.title,m.session_name,m.scx_name,m.native_path,
                       {project_expr} AS project_id,{project_name_expr} AS project_name
                FROM conversation_events_fts
                JOIN events e ON e.id=conversation_events_fts.rowid
                {joins}
                WHERE conversation_events_fts MATCH ? AND e.id<? AND {filter_sql}
                ORDER BY e.id DESC LIMIT 100
            ''', (match_query, cursor, *args)).fetchall()
            if not rows:
                break
            scanned += len(rows)
            cursor = rows[-1]['message_id']
            for row in rows:
                item = present(dict(row), imported=bool(row['native_path']))
                if not item or item.get('role') not in {'user', 'assistant'}:
                    continue
                text = harness.redact(str(item.get('text') or '')).strip()
                if not set(terms).issubset(_search_words(text)):
                    continue
                results.append({
                    'task_id': row['task_id'],
                    'title': row['title'] or row['session_name'] or row['scx_name'] or native_title(row['native_session_id']) or title(row['prompt']),
                    'project_id': row['project_id'],
                    'project_name': row['project_name'],
                    'source': 'message',
                    'message_id': row['message_id'],
                    'created_at': row['created_at'],
                    'role': item['role'],
                    'snippet': _search_snippet(text, terms),
                })
                if len(results) >= limit:
                    break
        if scanned >= 5000 and len(results) < limit:
            truncated = True

        checkpoint_rows = db.execute(f'''
            SELECT m.task_id,m.checkpoint_text,m.checkpoint_at,m.checkpoint_source_id,m.title,m.session_name,m.scx_name,
                   t.prompt,t.native_session_id,t.project_path,
                   {project_expr} AS project_id,{project_name_expr} AS project_name,
                   (SELECT id FROM events WHERE task_id=m.task_id AND id=m.checkpoint_source_id) AS message_id
            FROM conversation_checkpoints_fts
            JOIN conversation_meta m ON m.rowid=conversation_checkpoints_fts.rowid
            JOIN tasks t ON t.id=m.task_id
            LEFT JOIN projects base_project ON base_project.id=COALESCE(NULLIF(m.project_id,''),t.project_id)
            LEFT JOIN projects path_project ON base_project.id LIKE 'terminal-%' AND path_project.path=t.project_path AND path_project.id NOT LIKE 'terminal-%'
            WHERE conversation_checkpoints_fts MATCH ? AND {filter_sql}
            ORDER BY m.checkpoint_at DESC LIMIT 500
        ''', (match_query, *args)).fetchall()
        for row in checkpoint_rows:
            report = str(row['checkpoint_text'] or '').split('\n\n', 1)[-1]
            if not set(terms).issubset(_search_words(report)):
                continue
            results.append({
                'task_id': row['task_id'],
                'title': row['title'] or row['session_name'] or row['scx_name'] or native_title(row['native_session_id']) or title(row['prompt']),
                'project_id': row['project_id'],
                'project_name': row['project_name'],
                'source': 'checkpoint',
                'message_id': row['message_id'],
                'created_at': row['checkpoint_at'],
                'role': 'assistant',
                'snippet': _search_snippet(report, terms),
            })

    results.sort(key=lambda hit: parse_timestamp(hit['created_at']) or dt.datetime.min.replace(tzinfo=dt.timezone.utc), reverse=True)
    unique = []
    seen = set()
    for hit in results:
        key = (hit['task_id'], hit['message_id'] if hit['message_id'] is not None else hit['source'])
        if key not in seen:
            seen.add(key)
            unique.append(hit)
        if len(unique) >= limit:
            break
    return {'results': unique, 'truncated': truncated}


def terminal_owned_elsewhere(task, record, panes, fresh=False):
    """True when another conversation's native session owns this tmux pane.

    tmux session names are global but each runner names its state files per agent, so
    two conversations can share one name. The pane is the arbiter: when the native
    session behind it belongs to a different conversation, none of this conversation's
    process is running and its metadata must not claim the pane as live.
    """
    if not record or not panes:
        return False
    name = terminal_tmux_name(record)
    native_id = task.get('native_session_id')
    for other_agent in TERMINAL_AGENTS:
        for other in terminal_records_cached(other_agent):
            if other['native_session_id'] == native_id or terminal_tmux_name(other) != name:
                continue
            if any(p in native_processes_cached(other['native_session_id'], other_agent, fresh) for p in panes):
                return True
    return False


def stop_terminal(task):
    record = terminal_record(task)
    if not record:
        raise ValueError('Terminal identity changed. Refresh the conversation first.')
    directory = terminal_directory(task, record)
    tmux_name = terminal_tmux_name(record)
    panes = tmux_panes(tmux_name)
    if not panes:
        if terminal_native_processes(task, fresh=True):
            raise ValueError('Cannot verify the terminal process. Close it from the terminal before continuing here.')
        return
    matching = [p for p in panes if p in terminal_native_processes(task, fresh=True)]
    if len(matching) != 1:
        if terminal_owned_elsewhere(task, record, panes, fresh=True):
            # The shared name belongs to another conversation's live session; there is
            # no process of ours to stop, so pausing and archiving are safe.
            return
        raise ValueError('Cannot verify the terminal process. Close it from the terminal before continuing here.')
    # Ctrl-C only interrupts these CLIs, so stopping the session is the runner's job:
    # it interrupts the turn and then closes the tmux session, while the native
    # transcript stays on disk and remains resumable. Fail closed if the pane survives.
    run_terminal(task.get('agent', 'codex'), ['stop', record['name']], directory)
    invalidate_terminal_cache()
    if not tmux_panes(tmux_name):
        return
    raise ValueError('The terminal is still running. Stop it from the terminal tab and retry.')


def start_scx(task):
    return resume_scx(task)


def start_terminal(task):
    return resume_terminal(task)


def pause_scx(task):
    stop_terminal(task)


def pause_terminal(task):
    stop_terminal(task)


def restart_scx(task):
    pause_scx(task)
    return start_scx(task)


def restart_terminal(task):
    pause_terminal(task)
    return start_terminal(task)


def terminal_runtime_state(task):
    record = terminal_record(task)
    if not record:
        return 'missing', []
    name = terminal_tmux_name(record)
    panes = tmux_panes(name)
    if panes and terminal_owned_elsewhere(task, record, panes, fresh=True):
        return 'absent', []
    if panes:
        return 'live', panes
    return tmux_session_state(name), panes


def scx_runtime_state(task):
    return terminal_runtime_state(task)

def delete_scx(task):
    name = task.get('scx_name') or scx_name_for_task(task)
    if not name:
        raise ValueError('SCX metadata is unavailable. The saved session was not changed.')
    record = terminal_record(task)
    if record:
        terminal_directory(task, record)
        runtime, panes = scx_runtime_state(task)
        native = harness.native_processes(task['native_session_id'])
        if runtime == 'live' or native:
            pause_scx(task)
            runtime, panes = scx_runtime_state(task)
            native = harness.native_processes(task['native_session_id'])
        if runtime != 'absent' or panes or native:
            raise ValueError('The SCX session is not stopped or its ownership is unknown.')
    elif tmux_session_state(name) != 'absent' or harness.native_processes(task['native_session_id']):
        raise ValueError('The SCX session is not stopped or its ownership is unknown.')
    path = SCX_DIR / (name + '.json')
    if path.exists():
        current = scx_record(name)
        if not current or current['codex_session_id'] != task['native_session_id']:
            raise ValueError('SCX metadata changed during deletion; nothing was removed.')
        try:
            path.unlink()
        except OSError as error:
            raise RuntimeError('SCX metadata could not be deleted; the Hub conversation was kept.') from error
        invalidate_terminal_cache()
    with harness.db() as db:
        db.execute('DELETE FROM conversation_queue WHERE task_id=?', (task['id'],))
        db.execute('DELETE FROM conversation_requests WHERE task_id=?', (task['id'],))
        db.execute('DELETE FROM conversation_meta WHERE task_id=?', (task['id'],))
        db.execute('DELETE FROM tasks WHERE id=?', (task['id'],))
    return {'id': task['id'], 'deleted': True}


def delete_terminal(task):
    agent = task.get('agent')
    name = task.get('scx_name') or scx_name_for_task(task)
    if agent not in {'agy', 'cmd', 'claude'} or not name:
        raise ValueError(f'{terminal_agent_label(agent)} metadata is unavailable. The saved session was not changed.')
    record = terminal_record(task)
    if record:
        terminal_directory(task, record)
        runtime, panes = terminal_runtime_state(task)
        native = terminal_native_processes(task, fresh=True)
        if runtime == 'live' or native:
            pause_terminal(task)
            runtime, panes = terminal_runtime_state(task)
            native = terminal_native_processes(task, fresh=True)
        if runtime != 'absent' or panes or native:
            raise ValueError(f'The {terminal_agent_label(agent)} session is not stopped or its ownership is unknown.')
    elif tmux_session_state(name) != 'absent' or terminal_native_processes(task, fresh=True):
        raise ValueError(f'The {terminal_agent_label(agent)} session is not stopped or its ownership is unknown.')
    path = Path(record['state_path']) if record and record.get('state_path') else (terminal_state_dir(agent) / (name + '.json'))
    if path.exists():
        current = terminal_record_by_name(agent, name)
        if not current or current['native_session_id'] != task['native_session_id']:
            raise ValueError(f'{terminal_agent_label(agent)} metadata changed during deletion; nothing was removed.')
        try:
            path.unlink()
        except OSError as error:
            raise RuntimeError(f'{terminal_agent_label(agent)} metadata could not be deleted; the Hub conversation was kept.') from error
        invalidate_terminal_cache()
    with harness.db() as db:
        db.execute('DELETE FROM conversation_queue WHERE task_id=?', (task['id'],))
        db.execute('DELETE FROM conversation_requests WHERE task_id=?', (task['id'],))
        db.execute('DELETE FROM conversation_meta WHERE task_id=?', (task['id'],))
        db.execute('DELETE FROM tasks WHERE id=?', (task['id'],))
    return {'id': task['id'], 'deleted': True}


def terminal_view(task):
    return tmux_bridge.terminal_view(_conv(), task)


def validate_terminal_command(value):
    return tmux_bridge.validate_terminal_command(value)

def wake_queue_dispatcher():
    _queue_wakeup.set()


def queue_turn(task_id, request_id, fingerprint, prompt, kind):
    with harness.db() as db:
        db.execute(
            'INSERT INTO conversation_requests(id,fingerprint,task_id) VALUES (?,?,?)',
            (request_id, fingerprint, task_id),
        )
        db.execute(
            '''INSERT INTO conversation_queue(task_id,request_id,prompt,kind,created_at,queue_order)
               VALUES (?,?,?,?,?,(SELECT COALESCE(MAX(queue_order),0)+1 FROM conversation_queue WHERE task_id=?))''',
            (task_id, request_id, prompt, kind, harness.now(), task_id),
        )
        # The queued row is the delivery. Leaving the request row 'pending' with a NULL
        # prompt made a retry of the same requestId fail as "unconfirmed" (nothing could
        # prove a delivery from native history) even though the message was accepted.
        db.execute(
            "UPDATE conversation_requests SET status='delivered',delivered_at=?,error=NULL WHERE id=?",
            (harness.now(), request_id),
        )
    wake_queue_dispatcher()


def fail_queued_turn(row, message):
    hub_notify.notify(row['task_id'])
    safe = harness.redact(message)
    # db() rows are sqlite3.Row, which has no .get(); indexing is what keeps this failure
    # path from raising AttributeError and wedging the dispatcher on a stuck row.
    logger.warning("Queued turn failed for task %s (queue id %s): %s", row['task_id'], row['id'], safe)
    with harness.db() as db:
        db.execute(
            "UPDATE conversation_queue SET status='failed',delivered_at=?,error=? WHERE id=?",
            (harness.now(), safe, row['id']),
        )
    harness.append_event(row['task_id'], 'system', f'Queued turn failed: {safe}')


def drop_queued_turn(row, message):
    """Retire a queued row whose conversation is gone; no event, a deleted task cannot own one."""
    hub_notify.notify(row['task_id'])
    safe = harness.redact(message)
    logger.warning("Dropping queued turn for task %s (queue id %s): %s", row['task_id'], row['id'], safe)
    with harness.db() as db:
        db.execute(
            "UPDATE conversation_queue SET status='failed',delivered_at=?,error=? WHERE id=?",
            (harness.now(), safe, row['id']),
        )


QUEUE_ACTIONS = ('cancel', 'retry', 'up', 'down')


def queue_operation(task_id, queue_id, action, confirm_uncertain=False):
    """Cancel, retry, or reorder one queued turn.

    Ordering lives in an explicit `queue_order`, so a reorder swaps two numbers instead of
    rewriting ids. Only a turn still waiting to be sent can be moved: a `dispatching` row is
    already being written to the agent, and offering to cancel or reorder it would claim we
    stopped something that is in flight. A failed row can be retried, which sends it again at
    the back of the queue rather than in its old place, so it cannot overtake work that the
    user left ahead of it. An interrupted delivery is uncertain and requires an explicit
    acknowledgement before retry because it may already have reached the agent.
    """
    if action not in QUEUE_ACTIONS:
        raise ValueError('Unsupported queue action')
    if isinstance(queue_id, bool) or not isinstance(queue_id, int):
        raise ValueError('A numeric queue id is required')
    with harness.db() as db:
        row = db.execute(
            'SELECT * FROM conversation_queue WHERE id=? AND task_id=?', (queue_id, task_id)
        ).fetchone()
        if not row:
            raise ValueError('That queued turn no longer exists')
        if action == 'cancel':
            if row['status'] not in {'queued', 'failed'}:
                if row['status'] == 'uncertain':
                    raise ValueError('Delivery may already have reached the agent; it cannot be withdrawn')
                raise ValueError('That turn is already being sent to the agent')
            # Nothing reached the agent, so the turn is removed outright rather than
            # tombstoned. Leaving the queue row would keep a withdrawn message in the thread,
            # and leaving the request row (or reusing its request id) would make the user's
            # deliberate resend fail as a duplicate of the message they just withdrew.
            db.execute("DELETE FROM conversation_queue WHERE id=? AND status IN ('queued','failed')", (queue_id,))
            db.execute('DELETE FROM conversation_requests WHERE id=? AND task_id=?', (row['request_id'], task_id))
            return
        if action == 'retry':
            if row['status'] == 'uncertain' and confirm_uncertain is not True:
                raise ValueError('Confirm that this delivery may already have reached the agent before retrying')
            if row['status'] not in {'failed', 'uncertain'}:
                raise ValueError('Only a failed or confirmed uncertain turn can be retried')
            db.execute(
                '''UPDATE conversation_queue SET status='queued',delivered_at=NULL,error=NULL,
                   queue_order=(SELECT COALESCE(MAX(queue_order),0)+1 FROM conversation_queue WHERE task_id=?)
                   WHERE id=? AND status IN ('failed','uncertain') ''',
                (task_id, queue_id),
            )
            wake_queue_dispatcher()
            return
        if row['status'] != 'queued':
            raise ValueError('Only a turn still waiting to be sent can be reordered')
        waiting = db.execute(
            "SELECT id,queue_order FROM conversation_queue WHERE task_id=? AND status='queued' "
            "ORDER BY COALESCE(queue_order,id),id",
            (task_id,),
        ).fetchall()
        index = next((position for position, item in enumerate(waiting) if item['id'] == queue_id), None)
        if index is None:
            raise ValueError('That turn is no longer waiting to be sent')
        target = index - 1 if action == 'up' else index + 1
        if target < 0 or target >= len(waiting):
            raise ValueError('That turn is already at the end of the queue')
        other = waiting[target]
        # A swap keeps both rows in the same slot in the wider ordering; a row written before
        # ordering existed falls back to the id it was numbered by at migration time.
        first = row['queue_order'] if row['queue_order'] is not None else row['id']
        second = other['queue_order'] if other['queue_order'] is not None else other['id']
        db.execute('UPDATE conversation_queue SET queue_order=? WHERE id=?', (second, row['id']))
        db.execute('UPDATE conversation_queue SET queue_order=? WHERE id=?', (first, other['id']))


def dispatch_queued():
    """Start one queued turn once its conversation is no longer busy."""
    harness.reconcile_if_stale()
    tmux_panes_all()
    with LOCK:
        with harness.db() as db:
            rows = db.execute(
                "SELECT * FROM conversation_queue WHERE status='queued' ORDER BY COALESCE(queue_order,id),id"
            ).fetchall()
        for row in rows:
            try:
                task = get(row['task_id'])
            except Exception as error:
                drop_queued_turn(row, f'The conversation is unavailable: {error}')
                continue
            try:
                if task['status'] in {'running', 'queued', 'waiting'} or task.get('pending_settings') or (task['terminal_live'] and task['activity_status'] not in {'idle', 'blocked'}):
                    continue
                if task['status'] != 'finished' or task['archived_at'] or not task.get('native_session_id'):
                    fail_queued_turn(row, 'The current turn ended before this message could be sent.')
                    return True
                with harness.db() as db:
                    db.execute("UPDATE conversation_queue SET status='dispatching' WHERE id=? AND status='queued'", (row['id'],))
                hub_notify.notify(row['task_id'])
                try:
                    if task['terminal_live']:
                        with lifecycle_guard(lifecycle_name(task, 'follow-up', {}), task['agent']):
                            if row['kind'] == 'command':
                                without_global_lock(lambda: send_terminal_command(task, row['prompt']))
                            else:
                                if task['agent'] == 'codex':
                                    without_global_lock(lambda: ensure_default_caveman(task))
                                without_global_lock(lambda: send_terminal_prompt(task, row['prompt']))
                                if task['agent'] != 'codex':
                                    harness.append_event(task['id'], 'input', harness.redact(row['prompt']))
                    else:
                        without_global_lock(lambda: harness.send_followup(row['task_id'], row['prompt']))
                except Exception as error:
                    current = without_global_lock(lambda: harness.get_task(row['task_id']))
                    if current['status'] in {'running', 'queued', 'waiting'}:
                        with harness.db() as db:
                            db.execute("UPDATE conversation_queue SET status='delivered',delivered_at=? WHERE id=?", (harness.now(), row['id']))
                    else:
                        fail_queued_turn(row, str(error))
                else:
                    with harness.db() as db:
                        db.execute("UPDATE conversation_queue SET status='delivered',delivered_at=?,error=NULL WHERE id=?", (harness.now(), row['id']))
                    hub_notify.notify(row['task_id'])
            except Exception as error:
                # One malformed row must never stall every later queued turn behind it.
                # db() rows are sqlite3.Row (no .get()); indexing keeps this from raising
                # AttributeError here, which would skip the `continue` and wedge every
                # later queued turn behind a permanently failing row.
                logger.error("dispatch_queued failed for queue row %s: %s", row['id'], error, exc_info=True)
                continue
            return True
        return False


def keep_terminal_sessions_alive():
    """Hold a named terminal session open after its turn so a follow-up stays live.

    A Hub turn for a named session is one agent invocation that exits when the turn
    ends. Resuming that same runner session right after keeps the agent available for
    the next message instead of going offline until someone presses Resume terminal.
    Conversations with a queued turn or a live session are already attached and are
    left to the normal delivery path.
    """
    harness.reconcile_if_stale()
    tmux_panes_all()
    with LOCK:
        with harness.db() as db:
            rows = db.execute(
                '''SELECT t.id,t.finished_at FROM tasks t JOIN conversation_meta m ON m.task_id=t.id
                   WHERE t.agent IN ('codex','agy','cmd','claude') AND t.status='finished' AND t.finished_at IS NOT NULL
                     AND m.scx_name IS NOT NULL AND m.archived_at IS NULL
                     AND NOT EXISTS (SELECT 1 FROM conversation_queue q
                                     WHERE q.task_id=t.id AND q.status IN ('queued','dispatching'))
                   ORDER BY t.finished_at DESC LIMIT 5'''
            ).fetchall()
        deadline = dt.datetime.now(dt.timezone.utc) - TERMINAL_KEEPALIVE_WINDOW
        for seen_id in list(_keepalive_seen):
            entry = _keepalive_seen[seen_id]
            seen_stamp = parse_timestamp(entry[0] if isinstance(entry, tuple) else entry)
            if not seen_stamp or seen_stamp < deadline:
                _keepalive_seen.pop(seen_id, None)
        for row in rows:
            task_id, finished_at = row['id'], row['finished_at']
            entry = _keepalive_seen.get(task_id)
            if isinstance(entry, tuple) and entry[0] == finished_at:
                _, attempts, done = entry
                if done or attempts >= 3:
                    continue
            elif entry == finished_at:
                continue
            else:
                attempts = 0
            stamp = parse_timestamp(finished_at)
            if not stamp or stamp < deadline:
                continue
            try:
                task = get(task_id)
                if task.get('archived_at') or task['terminal_live'] or task.get('error'):
                    _keepalive_seen[task_id] = (finished_at, attempts, True)
                    continue
                if task['status'] != 'finished' or task.get('source') != 'terminal' or not task.get('native_session_id'):
                    _keepalive_seen[task_id] = (finished_at, attempts, True)
                    continue
                without_global_lock(lambda: resume_terminal(task))
                _keepalive_seen[task_id] = (finished_at, attempts + 1, True)
                hub_notify.notify(task_id)
                logger.info("Kept terminal session %s alive for task %s after its turn finished", task.get('scx_name'), task_id)
            except Exception as error:
                attempts += 1
                _keepalive_seen[task_id] = (finished_at, attempts, attempts >= 3)
                logger.warning("Terminal keep-alive failed for task %s (attempt %s/3): %s", task_id, attempts, harness.redact(str(error)))


def sweep_checkpoints(limit=CHECKPOINT_SWEEP_BATCH):
    """Publish checkpoints in bounded batches for quiet finished conversations."""
    now = parse_timestamp(harness.now())
    if not now:
        return 0
    with harness.db() as db:
        rows = db.execute(
            '''SELECT t.*, m.title, m.scx_name, m.session_name, m.last_activity_at,
                      m.checkpoint_text, m.checkpoint_at, m.checkpoint_source_id, m.project_id AS meta_project_id,
                      m.session_project_path, p.name AS project_name,
                      (SELECT MAX(e.id) FROM events e WHERE e.task_id = t.id) AS max_event_id
               FROM conversation_meta m
               JOIN tasks t ON t.id = m.task_id
               LEFT JOIN projects p ON p.id = COALESCE(m.project_id, t.project_id)
               WHERE t.status NOT IN ('running', 'queued', 'waiting')
                 AND t.archived_at IS NULL AND m.archived_at IS NULL
                 AND m.last_activity_at IS NOT NULL
                 AND (m.checkpoint_at IS NULL OR m.checkpoint_source_id IS NULL OR m.last_activity_at > m.checkpoint_at)
                 AND NOT EXISTS (SELECT 1 FROM conversation_queue q
                                 WHERE q.task_id = t.id AND q.status IN ('queued', 'dispatching'))
               ORDER BY m.last_activity_at DESC
               LIMIT ?''',
            (limit,),
        ).fetchall()
    if not rows:
        return 0
    all_panes = tmux_panes_all()
    published = 0
    for row in rows:
        item = dict(row)
        task_id = item['id']
        max_event_id = item.get('max_event_id') or 0
        if _checkpoint_checked_events.get(task_id) == max_event_id:
            continue
        quiet_at = parse_timestamp(item.get('last_activity_at'))
        if not quiet_at or now - quiet_at < CHECKPOINT_QUIET_PERIOD:
            continue
        scx_name = item.get('scx_name')
        if scx_name and all_panes.get(scx_name):
            continue
        _checkpoint_checked_events[task_id] = max_event_id
        task_title = item.get('title') or scx_name or item.get('session_name') or title(item.get('prompt'))
        task_arg = item | {
            'project_name': item.get('project_name') or 'External',
            'title': task_title,
            'terminal_live': False,
            'queued_count': 0,
        }
        updated = maybe_publish_checkpoint(task_arg, item, now=now)
        if updated.get('checkpoint_source_id') != item.get('checkpoint_source_id'):
            published += 1
    if len(_checkpoint_checked_events) > 4096:
        _checkpoint_checked_events.clear()
    return published


def start_queue_dispatcher():
    global _queue_thread
    if _queue_thread and _queue_thread.is_alive():
        return

    def run():
        cleanup_at = 0.0
        checkpoint_at = 0.0
        while True:
            _queue_wakeup.clear()
            now = time.monotonic()
            if now >= cleanup_at:
                try:
                    cleanup_archived()
                except Exception as error:
                    logger.warning("Queue cleanup_archived failed: %s", error, exc_info=True)
                try:
                    prune_history()
                except Exception as error:
                    logger.warning("Queue prune_history failed: %s", error, exc_info=True)
                cleanup_at = now + 60
            if now >= checkpoint_at:
                try:
                    sweep_checkpoints()
                except Exception as error:
                    logger.warning("Queue sweep_checkpoints failed: %s", error, exc_info=True)
                checkpoint_at = now + CHECKPOINT_SWEEP_INTERVAL
            dispatched = False
            try:
                apply_pending_settings()
                dispatched = bool(dispatch_queued())
            except Exception as error:
                logger.error("Queue dispatch_queued failed: %s", error, exc_info=True)
            try:
                keep_terminal_sessions_alive()
            except Exception as error:
                logger.error("Queue keep_terminal_sessions_alive failed: %s", error, exc_info=True)
            if dispatched:
                continue
            _queue_wakeup.wait(QUEUE_DISPATCH_FALLBACK_SECONDS)

    _queue_thread = threading.Thread(target=run, name='agent-hub-queue', daemon=True)
    _queue_thread.start()


def send_terminal_command(task, value):
    return tmux_bridge.send_terminal_command(_conv(), task, value)

def setting_task(task):
    if task['agent'] != 'codex':
        raise ValueError('Reasoning and fast mode are available for Codex conversations only')
    if task['archived_at']:
        raise ValueError('Restore the conversation before changing its settings')
    if task.get('terminal_live'):
        raise ValueError('Pause the terminal before changing Hub settings, or change them directly in the terminal.')


def reasoning_setting(value):
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError('Reasoning effort must be text')
    value = value.strip().lower()
    if value in {'default', 'reset'}:
        return None
    return harness.normalize_reasoning_effort(value)


def save_codex_setting(task, column, value):
    record = terminal_record(task)
    with lifecycle_guard(record['name'] if record else None):
        if record and tmux_panes(terminal_tmux_name(record)):
            raise ValueError('Pause the terminal before changing Hub settings, or change them directly in the terminal.')
        with harness.db() as db:
            db.execute(f'UPDATE tasks SET {column}=? WHERE id=?', (value, task['id']))
            stored = dict(db.execute('SELECT * FROM tasks WHERE id=?', (task['id'],)).fetchone())
            if record:
                write_terminal_settings(stored, record)


def settings_values(task, data):
    model = data.get('model')
    if not isinstance(model, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:/-]{0,119}', model):
        raise ValueError('Choose a valid model')
    effort = data.get('reasoningEffort')
    if isinstance(effort, str) and effort in {'default', 'reset'}:
        effort = None
    effort = harness.normalize_agent_effort(task['agent'], effort)
    tier = harness.normalize_service_tier(data.get('serviceTier')) if task['agent'] == 'codex' else None
    option = next((item for item in model_options().get(task['agent'], []) if item['id'] == model), None)
    if effort and option and option.get('reasoning_efforts') and effort not in option['reasoning_efforts']:
        raise ValueError('This model does not support that thinking level')
    return {'model': model, 'reasoning_effort': effort, 'service_tier': tier}


def store_settings(task, values):
    record = terminal_record(task)
    with harness.db() as db:
        db.execute('UPDATE tasks SET model=?,reasoning_effort=?,service_tier=? WHERE id=?',
                   (values['model'], values['reasoning_effort'], values['service_tier'], task['id']))
        if record:
            write_terminal_settings(task | values, record)


def apply_pending_settings(task_id=None):
    """Restart an idle terminal only; an active turn keeps its current process."""
    if not LOCK.held_by_current_thread():
        harness.reconcile_if_stale()
        tmux_panes_all()
    with LOCK:
        with harness.db() as db:
            query = 'SELECT task_id,pending_settings FROM conversation_meta WHERE pending_settings IS NOT NULL AND settings_error IS NULL'
            rows = db.execute(query + (' AND task_id=?' if task_id else ''), (task_id,) if task_id else ()).fetchall()
        for row in rows:
            task = get(row['task_id'])
            if task['archived_at'] or task['status'] in {'running', 'queued', 'waiting'} or task['activity_status'] not in {'idle', 'blocked'}:
                continue
            try:
                with lifecycle_guard(lifecycle_name(task, 'settings', {}), task['agent']):
                    invalidate_terminal_cache()
                    task = get(task['id'])
                    if task['activity_status'] not in {'idle', 'blocked'} or task['status'] in {'running', 'queued', 'waiting'}:
                        continue
                    values = json.loads(row['pending_settings'])
                    if task['terminal_live']:
                        without_global_lock(lambda: stop_terminal(task))
                    store_settings(task, values)
                    if values.get('restart'):
                        without_global_lock(lambda: resume_terminal(harness.get_task(task['id'])))
                    with harness.db() as db:
                        db.execute('UPDATE conversation_meta SET pending_settings=NULL,settings_error=NULL WHERE task_id=? AND pending_settings=?',
                                   (task['id'], row['pending_settings']))
            except Exception as error:
                with harness.db() as db:
                    db.execute('UPDATE conversation_meta SET settings_error=? WHERE task_id=? AND pending_settings=?',
                               (harness.redact(str(error)), task['id'], row['pending_settings']))
            invalidate_listing_snapshot()
            hub_notify.notify(task['id'])


def mutate(task_id, operation, data):
    """A mutation invalidates the sidebar snapshot so the next poll cannot show stale state.

    It also wakes the affected conversation stream so the client sees the result without
    waiting for its next poll - the change is already in SQLite by the time we notify.
    """
    try:
        return _mutate(task_id, operation, data)
    finally:
        clear_native_path_missing_cache()
        invalidate_projects_cache()
        invalidate_listing_snapshot()
        hub_notify.notify(task_id)
        wake_queue_dispatcher()


def _mutate(task_id, operation, data):
    harness.reconcile_if_stale()
    tmux_panes_all()
    with LOCK:
        task = get(task_id) if task_id else None
        if operation == 'review':
            if not task:
                raise ValueError('Unknown conversation')
            reviewed = data.get('reviewed')
            stamp = data.get('completionStamp')
            if not isinstance(reviewed, bool):
                raise ValueError('reviewed must be a boolean')
            if not isinstance(stamp, str) or not stamp or len(stamp) > 300:
                raise ValueError('A completionStamp is required')
            if task.get('activity_status') in {'working', 'pending'} or not task.get('completion_stamp'):
                raise ValueError('The completion changed; refresh before reviewing it')
            with harness.db() as db:
                # Serialize the completion cursor check with any concurrent transcript
                # append. Otherwise an answer could land after get() but before this
                # update and inherit an acknowledgement for the older answer.
                db.execute('BEGIN IMMEDIATE')
                meta = db.execute(
                    'SELECT agent_done_at,pending_prompt,native_activity FROM conversation_meta WHERE task_id=?',
                    (task_id,),
                ).fetchone()
                state = db.execute('SELECT status FROM tasks WHERE id=?', (task_id,)).fetchone()
                answer = latest_assistant_answer(task_id, db=db)
                if not meta or not meta['agent_done_at'] or not state or state['status'] in {'running', 'queued', 'waiting'} \
                        or meta['pending_prompt'] or meta['native_activity'] == 'pending':
                    raise ValueError('The completion changed; refresh before reviewing it')
                current_stamp = f"{meta['agent_done_at']}:{answer['id'] if answer else 0}"
                if stamp != current_stamp:
                    raise ValueError('The completion changed; refresh before reviewing it')
                db.execute(
                    'UPDATE conversation_meta SET reviewed_completion_stamp=? WHERE task_id=? AND agent_done_at=?',
                    (stamp if reviewed else None, task_id, meta['agent_done_at']),
                )
            return get(task_id, sync=False)
        if operation == 'resolve-error':
            if not task:
                raise ValueError('Unknown conversation')
            signature = data.get('errorSignature')
            if not isinstance(signature, str) or not signature or len(signature) > 6000:
                raise ValueError('An errorSignature is required')
            if signature != task.get('error_signature'):
                raise ValueError('The error changed; refresh before resolving it')
            with harness.db() as db:
                db.execute('UPDATE conversation_meta SET resolved_error=? WHERE task_id=?', (signature, task_id))
            return get(task_id, sync=False)
        if operation == 'dismiss-prompt':
            if not task:
                raise ValueError('Unknown conversation')
            prompt = task.get('pending_prompt')
            requested_id = data.get('promptId') if isinstance(data, dict) else None
            prompt_id = (
                requested_id.strip()
                if isinstance(requested_id, str) and requested_id.strip()
                else str((prompt or {}).get('id') or '__attention__')
            )
            if len(prompt_id) > 300:
                raise ValueError('Invalid promptId')
            hub_prompts.discard(prompt_id)
            hub_prompts.discard_for_task(task_id)
            with harness.db() as db:
                db.execute('INSERT OR IGNORE INTO conversation_meta(task_id) VALUES (?)', (task_id,))
                row = db.execute(
                    'SELECT native_activity, attention_reason FROM conversation_meta WHERE task_id=?',
                    (task_id,),
                ).fetchone()
                next_activity = row['native_activity'] if row else None
                if next_activity == 'pending':
                    next_activity = 'idle'
                next_attention = row['attention_reason'] if row else None
                if next_attention:
                    try:
                        parsed_att = json.loads(next_attention)
                    except (ValueError, TypeError):
                        parsed_att = None
                    if not isinstance(parsed_att, dict) or parsed_att.get('type') != 'error':
                        next_attention = None
                db.execute(
                    'UPDATE conversation_meta SET pending_prompt=NULL, dismissed_prompt=?, native_activity=?, attention_reason=? WHERE task_id=?',
                    (prompt_id, next_activity, next_attention, task_id),
                )
            invalidate_terminal_cache()
            return get(task_id, sync=False)
        if operation == 'queue':
            if not task:
                raise ValueError('Unknown conversation')
            queue_operation(task_id, data.get('queueId'), data.get('action'), data.get('confirmUncertain'))
            return get(task_id)
        if operation == 'command':
            if not task:
                raise ValueError('Unknown conversation')
            command = validate_terminal_command(data.get('command'))
            request_id = data.get('requestId')
            if not isinstance(request_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{8,100}', request_id):
                raise ValueError('A unique requestId is required')
            fingerprint = hashlib.sha256(json.dumps([task_id, operation, data], sort_keys=True).encode()).hexdigest()
            with harness.db() as db:
                previous = db.execute('SELECT * FROM conversation_requests WHERE id=?', (request_id,)).fetchone()
            if previous:
                if previous['fingerprint'] != fingerprint:
                    raise ValueError('Request identity was reused with a different command')
                if previous['task_id'] and previous['status'] == 'delivered':
                    return get(previous['task_id'])
                raise ValueError('Previous command is unconfirmed. Check the terminal before sending it again.')
            if task['archived_at']:
                raise ValueError('Restore the conversation before sending a command')
            if not task['terminal_live'] and (task['status'] in {'running', 'queued', 'waiting'} or task.get('queued_count')):
                queue_turn(task_id, request_id, fingerprint, command, 'command')
                return get(task_id)
            with lifecycle_guard(lifecycle_name(task, operation, data), task.get('agent', 'codex')):
                begin_request(request_id, fingerprint, task_id, command, 'command', None)
                try:
                    without_global_lock(lambda: send_terminal_command(task, command))
                except Exception as error:
                    mark_request_uncertain(request_id, error)
                    raise
                mark_request_delivered(request_id, task_id)
            return get(task_id)
        if operation == 'answer':
            if not task:
                raise ValueError('Unknown conversation')
            request_id = data.get('requestId')
            if not isinstance(request_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{8,100}', request_id):
                raise ValueError('A unique requestId is required')
            fingerprint = hashlib.sha256(json.dumps([task_id, operation, data], sort_keys=True).encode()).hexdigest()
            with harness.db() as db:
                previous = db.execute('SELECT * FROM conversation_requests WHERE id=?', (request_id,)).fetchone()
            if previous:
                if previous['fingerprint'] != fingerprint:
                    raise ValueError('Request identity was reused with a different answer')
                if previous['status'] == 'delivered':
                    return get(task_id)
                if previous['status'] == 'failed':
                    previous = None
                else:
                    raise ValueError('Previous answer is unconfirmed. Check the terminal before answering again.')
            if task['archived_at']:
                raise ValueError('Restore the conversation before answering')
            prompt_id = data.get('promptId')
            if not isinstance(prompt_id, str) or not prompt_id:
                raise ValueError('A promptId is required')
            with harness.db() as db:
                stored = stored_prompt(db, task['id'])
            hub_answer = (
                (stored or {}).get('id') == prompt_id and (stored or {}).get('transport') == HUB_PROMPT_TRANSPORT
            ) or hub_prompts.state(prompt_id) != 'unknown'
            with lifecycle_guard(lifecycle_name(task, operation, data), task.get('agent', 'codex')):
                begin_terminal_send()
                begin_request(request_id, fingerprint, task_id, None, 'answer', None)
                try:
                    if hub_answer:
                        without_global_lock(lambda: answer_hub_prompt(task, prompt_id, data.get('choice')))
                    else:
                        without_global_lock(lambda: send_prompt_answer(task, prompt_id, data.get('choice')))
                except Exception as error:
                    mark_request_uncertain(request_id, error, retryable=not terminal_send_typed())
                    raise
                mark_request_delivered(request_id, task_id)
            return get(task_id)
        if operation == 'settings':
            if not task or task['archived_at']:
                raise ValueError('Restore or select a conversation before changing settings')
            values = settings_values(task, data)
            if not task.get('pending_settings') and all(task.get(key) == value for key, value in values.items()):
                return task
            with lifecycle_guard(lifecycle_name(task, operation, data), task['agent']):
                invalidate_terminal_cache()
                task = get(task_id)
                restart = task['terminal_live'] or bool((task.get('pending_settings') or {}).get('restart'))
                if restart:
                    with harness.db() as db:
                        db.execute('INSERT OR IGNORE INTO conversation_meta(task_id) VALUES (?)', (task_id,))
                        db.execute('UPDATE conversation_meta SET pending_settings=?,settings_error=NULL WHERE task_id=?',
                                   (json.dumps(values | {'restart': True}), task_id))
                else:
                    store_settings(task, values)
            apply_pending_settings(task_id)
            return get(task_id)
        if operation == 'model':
            if not task:
                raise ValueError('Unknown conversation')
            model = data.get('model')
            if not isinstance(model, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,119}', model.strip()):
                raise ValueError('Model must contain 1–120 safe identifier characters')
            if task['archived_at']:
                raise ValueError('Restore the conversation before changing its model')
            if task.get('agent') == 'codex':
                setting_task(task)
                save_codex_setting(task, 'model', model.strip())
            else:
                with harness.db() as db:
                    db.execute('UPDATE tasks SET model=? WHERE id=?', (model.strip(), task_id))
            return get(task_id)
        if operation == 'reasoning':
            if not task:
                raise ValueError('Unknown conversation')
            setting_task(task)
            effort = reasoning_setting(data.get('effort'))
            save_codex_setting(task, 'reasoning_effort', effort)
            return get(task_id)
        if operation == 'fast':
            if not task:
                raise ValueError('Unknown conversation')
            setting_task(task)
            mode = data.get('mode', 'toggle')
            if not isinstance(mode, str) or mode.strip().lower() not in {'toggle', 'on', 'off', 'default', 'reset'}:
                raise ValueError('Fast mode must be on, off, toggle, or default')
            mode = mode.strip().lower()
            if mode == 'toggle':
                current = task.get('service_tier') or harness.codex_config_value('service_tier') or 'auto'
                service_tier = 'default' if current in {'fast', 'priority'} else 'fast'
            elif mode == 'on':
                service_tier = 'fast'
            elif mode == 'off':
                service_tier = 'default'
            else:
                service_tier = None
            save_codex_setting(task, 'service_tier', service_tier)
            return get(task_id)
        if operation == 'move':
            if not task or task.get('agent') not in {'codex', 'cmd'} or task.get('source') != 'terminal':
                raise ValueError('Only Codex and Command Code terminal sessions can be moved')
            project_id = data.get('projectId')
            if not isinstance(project_id, str) or not project_id.strip():
                raise ValueError('Choose a project')
            project = harness.get_project(project_id.strip())
            if project['id'] == EXTERNAL_PROJECT_ID or not project.get('path'):
                raise ValueError('Choose a registered project')
            project_path = str(Path(project['path']).expanduser().resolve())
            if not Path(project_path).is_dir():
                raise ValueError('The selected project directory is unavailable')
            if task.get('worktree') and task.get('agent') != 'cmd':
                raise ValueError('Branch worktrees keep their project assignment')
            session_path = session_project_path(task)
            with harness.db() as db:
                db.execute('INSERT OR IGNORE INTO conversation_meta(task_id) VALUES (?)', (task_id,))
                db.execute(
                    'UPDATE conversation_meta SET project_id=?,session_project_path=COALESCE(session_project_path,?) WHERE task_id=?',
                    (project['id'], session_path, task_id),
                )
                db.execute('UPDATE tasks SET project_id=?,project_path=? WHERE id=?', (project['id'], project_path, task_id))
            return get(task_id)
        if operation in {'follow-up', 'takeover', 'create'}:
            prompt = data.get('prompt')
            if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 32000:
                raise ValueError('Message must contain 1–32000 characters')
            request_id = data.get('requestId')
            if not isinstance(request_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{8,100}', request_id):
                raise ValueError('A unique requestId is required')
            fingerprint = hashlib.sha256(json.dumps([task_id, operation, data], sort_keys=True).encode()).hexdigest()
            if task and operation in {'follow-up', 'takeover'}:
                # More work was asked for, so an earlier done declaration or open prompt no longer stands.
                clear_agent_done(task_id)
                clear_pending_prompt(task_id)
            with harness.db() as db:
                previous = db.execute('SELECT * FROM conversation_requests WHERE id=?', (request_id,)).fetchone()
            auto_name = None
            if operation == 'create' and is_auto_session_name(data.get('name')):
                # The named session is created below, so the name must be settled
                # before recovery logic looks for it by name.
                data = dict(data)
                auto_name = without_global_lock(lambda: auto_session_name(data, previous))
                data['name'] = auto_name
            retry_create = False
            if previous:
                if previous['fingerprint'] != fingerprint:
                    raise ValueError('Request identity was reused with a different message')
                if previous['task_id'] and previous['status'] == 'delivered':
                    return get(previous['task_id'])
                if previous['task_id'] and operation in {'follow-up', 'create'}:
                    if reconcile_request_delivery(previous):
                        return get(previous['task_id'])
                if (operation == 'follow-up' and (
                        previous['status'] == 'failed'
                        or previous['status'] == 'pending' and request_provably_unsent(previous))):
                    # The previous attempt stopped before typing into the terminal, so the
                    # same request id can retry instead of pinning the conversation.
                    logger.info("Retrying request %s: the previous attempt never typed", request_id)
                    previous = None
                if operation == 'create':
                    recovered, retry = without_global_lock(lambda: recover_terminal_create_request(data, request_id))
                    if recovered:
                        return recovered
                    if retry:
                        retry_create = True
                if previous and not retry_create:
                    raise ValueError('Previous send is unconfirmed. Check the conversation before sending again.')
            if task and task['archived_at']:
                raise ValueError('Restore the conversation before replying')
            if task and task.get('error') and not task.get('native_session_id'):
                raise ValueError(task['error'])
            if task and operation == 'follow-up' and not task['terminal_live'] and (task['status'] in {'running', 'queued', 'waiting'} or task.get('queued_count')):
                queue_turn(task_id, request_id, fingerprint, prompt.strip(), 'message')
                return get(task_id)
            if task and operation == 'follow-up' and task.get('source') == 'terminal':
                if not harness.task_cwd(task).is_dir():
                    raise ValueError('The saved working directory is unavailable')
                if not terminal_record(task):
                    raise ValueError(f"{terminal_agent_label(task.get('agent'))} metadata is unavailable. The saved session was not changed.")
                if task.get('pending_settings'):
                    if task.get('settings_error'):
                        raise ValueError('Open model settings and confirm again to retry the saved settings')
                    queue_turn(task_id, request_id, fingerprint, prompt.strip(), 'message')
                    return get(task_id)
                normalized_prompt = normalize_terminal_text(prompt).strip()
                with lifecycle_guard(lifecycle_name(task, operation, data), task.get('agent', 'codex')):
                    offset = native_history_size(task)
                    begin_request(request_id, fingerprint, task_id, normalized_prompt, 'follow-up', offset)
                    try:
                        begin_terminal_send()
                        if task.get('agent') == 'codex':
                            without_global_lock(lambda: ensure_default_caveman(task))
                            begin_terminal_send()
                            without_global_lock(lambda: send_scx_prompt(task, normalized_prompt))
                        else:
                            without_global_lock(lambda: send_terminal_prompt(task, normalized_prompt))
                            harness.append_event(task_id, 'input', harness.redact(normalized_prompt))
                    except Exception as error:
                        mark_request_uncertain(request_id, error, retryable=not terminal_send_typed())
                        raise
                    mark_request_delivered(request_id, task_id)
                return get(task_id)
            if task and operation == 'follow-up' and (task['status'] in {'running', 'queued', 'waiting'} or task.get('queued_count')):
                if task['terminal_live']:
                    raise ValueError('Use Continue here to transfer this terminal conversation')
                queue_turn(task_id, request_id, fingerprint, prompt.strip(), 'message')
                return get(task_id)
            if operation == 'create':
                target_agent = 'cmd' if data.get('agent') == 'cmdc' else data.get('agent')
                if target_agent == 'codex':
                    reasoning_setting(data.get('reasoningEffort'))
                    harness.normalize_service_tier(data.get('serviceTier'))
                if not isinstance(data.get('readOnly', target_agent not in {'codex', 'cmd', 'claude'}), bool):
                    raise ValueError('readOnly must be a boolean')
                for key in ('projectId', 'agent', 'model', 'permissionMode', 'branchMode', 'branch'):
                    if data.get(key) is not None and not isinstance(data[key], str):
                        raise ValueError(key + ' must be text')
                branch_mode = data.get('branchMode')
                if branch_mode is not None:
                    branch_mode = branch_mode.strip() or None
                if branch_mode is not None and branch_mode not in BRANCH_PREF_MODES:
                    raise ValueError("branchMode must be 'worktree', 'default', or 'custom'")
                branch_name = data.get('branch').strip() if isinstance(data.get('branch'), str) and data.get('branch').strip() else None
                if branch_mode == 'custom' and not branch_name:
                    raise ValueError('Choose a branch before starting the conversation')
                if data.get('name') is not None and branch_mode == 'worktree':
                    raise ValueError('Branch worktree mode is not available for named terminal sessions')
            else:
                branch_mode = None
                branch_name = None
            if task:
                if not harness.task_cwd(task).is_dir():
                    raise ValueError('The saved working directory is unavailable')
                harness.validate_agent(task['agent'])
                sync_native(task_id)
                with harness.db() as db:
                    meta = db.execute('SELECT import_error FROM conversation_meta WHERE task_id=?', (task_id,)).fetchone()
                if meta and meta['import_error']:
                    raise ValueError(meta['import_error'])
            requested_agent = ('cmd' if data.get('agent') == 'cmdc' else data.get('agent')) if operation == 'create' else task.get('agent') if task else 'codex'
            state_dir = terminal_state_dir(requested_agent) if requested_agent in TERMINAL_AGENTS else SCX_DIR
            state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            with lifecycle_guard(lifecycle_name(task, operation, data), requested_agent):
                if operation == 'takeover':
                    without_global_lock(lambda: stop_terminal(task))
                begin_request(request_id, fingerprint, task['id'] if task else None, prompt.strip(), operation, None, auto_name)
                if operation == 'create' and data.get('agent') == 'codex' and data.get('name') is not None:
                    try:
                        result = without_global_lock(
                            lambda: create_scx_conversation(data, prompt.strip(), request_id, fingerprint)
                        )
                    except Exception as error:
                        mark_request_uncertain(request_id, error)
                        raise
                elif operation == 'create' and data.get('agent') in {'agy', 'cmd', 'cmdc', 'claude'} and data.get('name') is not None:
                    try:
                        result = without_global_lock(
                            lambda: create_terminal_conversation(data, prompt.strip(), request_id, fingerprint)
                        )
                    except Exception as error:
                        mark_request_uncertain(request_id, error)
                        raise
                elif operation == 'create':
                    try:
                        target_agent = 'cmd' if data.get('agent') == 'cmdc' else data.get('agent', '')
                        branch_kwargs = {}
                        if branch_mode is not None:
                            branch_kwargs['branch_mode'] = branch_mode
                        if branch_name is not None:
                            branch_kwargs['branch'] = branch_name
                        result = without_global_lock(
                            lambda: harness.create_task(
                                data.get('projectId', ''),
                                target_agent,
                                prompt,
                                data.get('readOnly', target_agent not in {'codex', 'cmd', 'claude'}),
                                data.get('model') or None,
                                data.get('permissionMode') or None,
                                reasoning_effort=harness.normalize_agent_effort(target_agent, data.get('reasoningEffort')),
                                service_tier=harness.normalize_service_tier(data.get('serviceTier')),
                                **branch_kwargs,
                            )
                        )
                        if target_agent in TERMINAL_AGENTS:
                            reserve_session_name(result['id'], prompt)
                    except ValueError:
                        with harness.db() as db:
                            db.execute('DELETE FROM conversation_requests WHERE id=? AND task_id IS NULL', (request_id,))
                        raise
                    except Exception as error:
                        mark_request_uncertain(request_id, error)
                        raise
                else:
                    try:
                        result = without_global_lock(lambda: harness.send_followup(task_id, prompt.strip()))
                    except Exception as error:
                        mark_request_uncertain(request_id, error)
                        raise
                mark_request_delivered(request_id, result['id'])
                return get(result['id'])
        terminal_operations = {'terminal-' + action for action in ('start', 'pause', 'restart', 'delete')} | {
            runner + '-' + action
            for runner in set(TERMINAL_RUNNERS.values()) | {'sagy', 'scmd', 'scmdc'}
            for action in ('start', 'pause', 'restart', 'delete')
        }
        if operation in terminal_operations:
            if not task or task.get('source') != 'terminal':
                raise ValueError('Only named terminal sessions support lifecycle controls')
            agent = task.get('agent')
            runner = TERMINAL_RUNNERS.get(agent)
            requested_runner, action = operation.split('-', 1)
            if requested_runner == 'terminal':
                requested_runner = runner
            requested_runner = {'sagy': 'sag', 'scmd': 'scc', 'scmdc': 'scc'}.get(requested_runner, requested_runner)
            if requested_runner != runner:
                raise ValueError('The requested terminal runner does not match this conversation')
            name = scx_name_for_task(task)
            with lifecycle_guard(name, agent):
                current = get(task_id)
                if current.get('source') != 'terminal':
                    raise ValueError('Only named terminal sessions support lifecycle controls')
                if action in {'start', 'restart'} and current.get('archived_at'):
                    raise ValueError(f'Restore the conversation before starting its {runner} session')
                if agent == 'codex':
                    actions = {'start': start_scx, 'pause': pause_scx, 'restart': restart_scx, 'delete': delete_scx}
                else:
                    actions = {'start': start_terminal, 'pause': pause_terminal, 'restart': restart_terminal, 'delete': delete_terminal}
                result = without_global_lock(lambda: actions[action](current))
            return result if action == 'delete' else get(task_id)
        if not task:

            raise ValueError('Unknown conversation')
        if operation == 'stop':
            if task['terminal_live']:
                raise ValueError('Use Continue here to transfer a terminal conversation')
            without_global_lock(lambda: harness.stop_task(task_id))
        elif operation == 'rename':
            with harness.db() as db:
                db.execute('INSERT OR IGNORE INTO conversation_meta(task_id) VALUES (?)', (task_id,))
                value = data.get('title')
                if not isinstance(value, str) or not value.strip() or len(value) > 120:
                    raise ValueError('Thread name must contain 1–120 characters')
                db.execute('UPDATE conversation_meta SET title=? WHERE task_id=?', (harness.redact(title(value)), task_id))
                row = db.execute('SELECT m.scx_name, t.agent FROM conversation_meta m JOIN tasks t ON t.id=m.task_id WHERE m.task_id=?', (task_id,)).fetchone()
                if row and row['scx_name'] and row['agent'] in TERMINAL_AGENTS:
                    state_file = terminal_state_dir(row['agent']) / f"{row['scx_name']}.json"
                    if state_file.is_file():
                        try:
                            sdata = json.loads(state_file.read_text())
                            sdata['display_name'] = title(value)
                            if row['agent'] == 'codex':
                                sdata['codex_display_name'] = title(value)
                            temp = state_file.with_name('.' + state_file.name + '.tmp')
                            temp.write_text(json.dumps(sdata, indent=2) + '\n', encoding='utf-8')
                            temp.chmod(0o600)
                            os.replace(temp, state_file)
                        except OSError:
                            pass
        elif operation in {'archive', 'restore'}:
            name = scx_name_for_task(task) if task.get('source') == 'terminal' else None
            with lifecycle_guard(name, task.get('agent', 'codex')):
                current = get(task_id)
                if operation == 'archive' and current.get('source') == 'terminal':
                    pause = pause_scx if current.get('agent') == 'codex' else pause_terminal
                    without_global_lock(lambda: pause(current))
                archived_at = harness.now() if operation == 'archive' else None
                with harness.db() as db:
                    db.execute('INSERT OR IGNORE INTO conversation_meta(task_id) VALUES (?)', (task_id,))
                    if operation == 'archive':
                        db.execute('UPDATE conversation_meta SET archived_at=?,last_activity_at=? WHERE task_id=?', (archived_at, archived_at, task_id))
                        db.execute("UPDATE conversation_queue SET status='failed',delivered_at=?,error='Conversation archived' WHERE task_id=? AND status IN ('queued','dispatching')", (archived_at, task_id))
                    else:
                        db.execute('UPDATE conversation_meta SET archived_at=NULL WHERE task_id=?', (task_id,))
                        db.execute("UPDATE tasks SET archived_at=NULL,status=CASE WHEN status='archived' THEN 'finished' ELSE status END WHERE id=?", (task_id,))
        else:
            raise ValueError('Unsupported conversation operation')
        return get(task_id)
def cleanup_archived():
    try:
        harness.prune_expired_claims()
    except Exception:
        pass
    with harness.db() as db:
        rows = db.execute('SELECT task_id,archived_at,last_activity_at FROM conversation_meta WHERE archived_at IS NOT NULL AND scx_name IS NOT NULL').fetchall()
    now = parse_timestamp(harness.now())
    if not now:
        return 0
    removed = 0
    for row in rows:
        deadline = scx_retention_deadline({'archived_at': row['archived_at'], 'last_activity_at': row['last_activity_at']})
        if not deadline or parse_timestamp(deadline) > now:
            continue
        try:
            current = get(row['task_id'])
        except Exception:
            # ponytail: retention is best-effort; retry on the next 60-second sweep.
            continue
        if not current.get('archived_at') or current.get('activity_status') in {'working', 'pending'}:
            continue
        current_deadline = scx_retention_deadline(current)
        if not current_deadline or parse_timestamp(current_deadline) > now:
            continue
        try:
            result = mutate(current['id'], (current.get('terminal_runner') or 'scx') + '-delete', {})
        except Exception:
            # ponytail: retention is best-effort; retry on the next 60-second sweep.
            continue
        removed += int(bool(result.get('deleted')))
    return removed
