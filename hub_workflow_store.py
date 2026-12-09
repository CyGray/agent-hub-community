"""Durable workflow records for the Agent Hub MCP workflow engine.

The Hub's SQLite database remains authoritative for conversations and agents.
This module owns only workflow coordination state, in its own WAL database, so a
gateway restart can resume placement and polling without touching Hub tables.

Connections are short-lived and every mutation that can race runs inside
``BEGIN IMMEDIATE``. Rows are owner-scoped: a workflow id alone never grants
access to another connection's workflow.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

WORKFLOW_TERMINAL = frozenset({'completed', 'failed', 'cancelled'})
STEP_TERMINAL = frozenset({'completed', 'failed', 'cancelled', 'skipped'})
STEP_ACTIVE = frozenset({'launching', 'running'})
MAX_PROMPT = 32_000
MAX_RESULT = 4_000
MAX_ERROR = 1_000
MAX_NAME = 120
MAX_EVENTS = 50_000

DEFAULT_DB_PATH = Path.home() / '.local/state/agent-hub/workflows.sqlite3'

_SECRET_KEY = (
    r'access[_-]?token|refresh[_-]?token|api[_-]?key|client[_-]?secret|secret[_-]?key'
    r'|private[_-]?key|aws[_-]?secret[_-]?access[_-]?key|password|passwd|credential|token|secret'
)


def redact_text(value: object, limit: int = MAX_RESULT) -> str:
    """Bound and scrub common credential shapes before anything is persisted."""
    if not isinstance(value, str):
        return ''
    text = value
    text = re.sub(r'(?i)(authorization\s*[:=]\s*bearer\s+)[^\s,;"\']+', r'\1[REDACTED]', text)
    text = re.sub(
        rf'(?i)(["\']?(?:{_SECRET_KEY})["\']?\s*[:=]\s*["\']?)[^\s,;"\']+',
        r'\1[REDACTED]',
        text,
    )
    text = re.sub(r'(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}', 'Bearer [REDACTED]', text)
    text = re.sub(
        r'-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----',
        '[REDACTED PRIVATE KEY]',
        text,
    )
    text = re.sub(r'\b(?:gh[opurs]_[A-Za-z0-9_]+|xox[baprs]-[A-Za-z0-9-]+|sk-[A-Za-z0-9_-]+)\b', '[REDACTED]', text)
    text = re.sub(r'\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b', '[REDACTED_JWT]', text)
    return text if len(text) <= limit else text[:limit] + '\n[truncated]'


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def _parse(value: object) -> dt.datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        return None


def _age_seconds(value: object, now: dt.datetime | None = None) -> float | None:
    stamp = _parse(value)
    if stamp is None:
        return None
    return ((now or dt.datetime.now(dt.timezone.utc)) - stamp).total_seconds()


def _json(value: object, fallback):
    try:
        loaded = json.loads(value) if isinstance(value, str) else value
    except (TypeError, ValueError):
        return fallback
    return loaded if isinstance(loaded, type(fallback)) else fallback


def _bound(value: object, limit: int) -> str | None:
    if value is None:
        return None
    text = redact_text(str(value), limit)
    return text or None


def _sanitize(value: object) -> object:
    if isinstance(value, str):
        return redact_text(value, MAX_RESULT)
    if isinstance(value, dict):
        return {str(key)[:120]: _sanitize(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize(item) for item in value[:50]]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return redact_text(str(value), MAX_RESULT)


def _step_dict(row: sqlite3.Row) -> dict:
    step = dict(row)
    step['depends_on'] = _json(step.get('depends_on'), [])
    step['approval_required'] = bool(step.get('approval_required'))
    step['read_only'] = bool(step.get('read_only'))
    step['attempt'] = int(step.get('attempt') or 0)
    step['max_attempts'] = int(step.get('max_attempts') or 1)
    step['timeout_seconds'] = int(step.get('timeout_seconds') or 0)
    return step


def _workflow_dict(row: sqlite3.Row) -> dict:
    workflow = dict(row)
    workflow['policy'] = _json(workflow.get('policy'), {})
    workflow['cancel_requested'] = bool(workflow.get('cancel_requested'))
    workflow['max_concurrency'] = int(workflow.get('max_concurrency') or 1)
    return workflow


def _public_workflow(workflow: dict, steps: list[dict] | None = None) -> dict:
    """The shape handed to MCP callers: bounded, no owner identifiers."""
    keys = (
        'id', 'name', 'project_id', 'status', 'failure_mode', 'max_concurrency',
        'created_at', 'updated_at', 'started_at', 'finished_at', 'cancel_requested', 'error',
    )
    result = {key: workflow.get(key) for key in keys}
    result['policy'] = workflow.get('policy') or {}
    if steps is not None:
        result['steps'] = steps
    return result


def _public_step(step: dict) -> dict:
    keys = (
        'parent_key', 'agent', 'model', 'access', 'read_only', 'depends_on', 'status',
        'approval_required', 'approval_status', 'conversation_id', 'attempt', 'max_attempts',
        'result_summary', 'result_text', 'commit_sha', 'pr_url', 'error',
        'created_at', 'started_at', 'finished_at', 'updated_at',
    )
    result = {key: step.get(key) for key in keys}
    result['key'] = step.get('step_key')
    return result


class WorkflowStore:
    def __init__(self, db_path: str | Path | None = None):
        configured = db_path or os.environ.get('AGENT_HUB_WORKFLOW_DB') or DEFAULT_DB_PATH
        self.path = Path(configured).expanduser()
        self._init_lock = threading.Lock()
        self._ready = False

    # -- connection ----------------------------------------------------

    def initialize(self) -> None:
        if self._ready:
            return
        with self._init_lock:
            if self._ready:
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(self.path.parent, 0o700)
            except OSError:
                pass
            with self._connect() as connection:
                connection.executescript(
                    '''
                    CREATE TABLE IF NOT EXISTS workflows (
                        id TEXT PRIMARY KEY,
                        owner_uid TEXT NOT NULL,
                        owner_email TEXT NOT NULL DEFAULT '',
                        idempotency_key TEXT NOT NULL,
                        fingerprint TEXT NOT NULL,
                        name TEXT,
                        project_id TEXT NOT NULL,
                        status TEXT NOT NULL,
                        failure_mode TEXT NOT NULL DEFAULT 'fail_fast',
                        max_concurrency INTEGER NOT NULL DEFAULT 1,
                        policy TEXT NOT NULL DEFAULT '{}',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        started_at TEXT,
                        finished_at TEXT,
                        cancel_requested INTEGER NOT NULL DEFAULT 0,
                        error TEXT,
                        UNIQUE(owner_uid, idempotency_key)
                    );
                    CREATE INDEX IF NOT EXISTS workflows_owner_status
                        ON workflows(owner_uid, status, created_at);
                    CREATE INDEX IF NOT EXISTS workflows_status
                        ON workflows(status, updated_at);
                    CREATE TABLE IF NOT EXISTS workflow_steps (
                        id TEXT PRIMARY KEY,
                        workflow_id TEXT NOT NULL REFERENCES workflows(id) ON DELETE CASCADE,
                        step_key TEXT NOT NULL,
                        parent_key TEXT,
                        agent TEXT NOT NULL,
                        model TEXT,
                        prompt TEXT NOT NULL,
                        access TEXT NOT NULL,
                        read_only INTEGER NOT NULL DEFAULT 1,
                        permission_mode TEXT NOT NULL,
                        depends_on TEXT NOT NULL DEFAULT '[]',
                        status TEXT NOT NULL,
                        approval_required INTEGER NOT NULL DEFAULT 0,
                        approval_status TEXT NOT NULL DEFAULT 'not_required',
                        conversation_id TEXT,
                        attempt INTEGER NOT NULL DEFAULT 0,
                        max_attempts INTEGER NOT NULL DEFAULT 1,
                        timeout_seconds INTEGER NOT NULL DEFAULT 1800,
                        lease_until TEXT,
                        result_summary TEXT,
                        result_text TEXT,
                        commit_sha TEXT,
                        pr_url TEXT,
                        error TEXT,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        started_at TEXT,
                        finished_at TEXT,
                        UNIQUE(workflow_id, step_key)
                    );
                    CREATE INDEX IF NOT EXISTS workflow_steps_status
                        ON workflow_steps(workflow_id, status);
                    CREATE INDEX IF NOT EXISTS workflow_steps_conversation
                        ON workflow_steps(conversation_id);
                    CREATE TABLE IF NOT EXISTS workflow_events (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        workflow_id TEXT NOT NULL,
                        step_id TEXT,
                        event_type TEXT NOT NULL,
                        payload TEXT NOT NULL DEFAULT '{}',
                        created_at TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS workflow_events_workflow
                        ON workflow_events(workflow_id, id);
                    '''
                )
                try:
                    os.chmod(self.path, 0o600)
                except OSError:
                    pass
            self._ready = True

    @contextmanager
    def _connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=30)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute('PRAGMA busy_timeout=5000')
            connection.execute('PRAGMA journal_mode=WAL')
            connection.execute('PRAGMA foreign_keys=ON')
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    # -- creation ------------------------------------------------------

    def create_workflow(
        self,
        *,
        owner_uid: str,
        owner_email: str,
        idempotency_key: str,
        fingerprint: str,
        project_id: str,
        name: str | None,
        steps: list[dict],
        policy: dict,
        max_concurrency: int,
        failure_mode: str,
    ) -> dict:
        """Insert a workflow and its steps atomically; return the stored record.

        The same owner and idempotency key returns the original workflow, which
        makes a retried MCP call safe. The same key with different content is a
        caller error, never a silent second workflow.
        """
        self.initialize()
        created = utc_now()
        workflow_id = f'wf-{dt.datetime.now(dt.timezone.utc):%Y%m%d-%H%M%S}-{os.urandom(4).hex()}'
        with self._connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            existing = connection.execute(
                'SELECT * FROM workflows WHERE owner_uid=? AND idempotency_key=?',
                (owner_uid, idempotency_key),
            ).fetchone()
            if existing:
                if existing['fingerprint'] != fingerprint:
                    raise ValueError('idempotency_key was reused with a different workflow definition')
                return {'workflow': self._workflow_with_steps(connection, existing), 'created': False}
            connection.execute(
                '''INSERT INTO workflows
                   (id, owner_uid, owner_email, idempotency_key, fingerprint, name, project_id,
                    status, failure_mode, max_concurrency, policy, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                (
                    workflow_id, owner_uid, owner_email or '', idempotency_key, fingerprint,
                    _bound(name, MAX_NAME), project_id, 'pending', failure_mode,
                    max_concurrency, json.dumps(policy, sort_keys=True), created, created,
                ),
            )
            for position, step in enumerate(steps):
                step_id = f'{workflow_id}-{position:02d}-{step["key"]}'[:120]
                approval = bool(step.get('approval_required'))
                status = 'awaiting_approval' if approval else (
                    'waiting' if step.get('depends_on') else 'pending')
                connection.execute(
                    '''INSERT INTO workflow_steps
                       (id, workflow_id, step_key, parent_key, agent, model, prompt, access,
                        read_only, permission_mode, depends_on, status, approval_required,
                        approval_status, max_attempts, timeout_seconds, created_at, updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                    (
                        step_id, workflow_id, step['key'], step.get('parent_key'),
                        step['agent'], step.get('model'), step['prompt'], step['access'],
                        int(bool(step.get('read_only', True))), step['permission_mode'],
                        json.dumps(step.get('depends_on') or []),
                        status, int(approval),
                        'pending' if approval else 'not_required',
                        int(step.get('max_attempts') or 1),
                        int(step.get('timeout_seconds') or 1800),
                        created, created,
                    ),
                )
            self._event(connection, workflow_id, None, 'workflow.created', {
                'name': _bound(name, MAX_NAME), 'project_id': project_id,
                'step_count': len(steps), 'max_concurrency': max_concurrency,
            })
            row = connection.execute('SELECT * FROM workflows WHERE id=?', (workflow_id,)).fetchone()
            return {'workflow': self._workflow_with_steps(connection, row), 'created': True}

    def _workflow_with_steps(self, connection, row) -> dict:
        workflow = _public_workflow(_workflow_dict(row))
        workflow['steps'] = [
            _public_step(_step_dict(step))
            for step in connection.execute(
                'SELECT * FROM workflow_steps WHERE workflow_id=? ORDER BY created_at, id',
                (row['id'],),
            ).fetchall()
        ]
        return workflow

    # -- reads ---------------------------------------------------------

    def get_workflow(self, owner_uid: str, workflow_id: str) -> dict | None:
        self.initialize()
        if not isinstance(workflow_id, str) or not workflow_id:
            return None
        with self._connect() as connection:
            row = connection.execute(
                'SELECT * FROM workflows WHERE id=? AND owner_uid=?', (workflow_id, owner_uid),
            ).fetchone()
            return self._workflow_with_steps(connection, row) if row else None

    def get_workflow_by_id(self, workflow_id: str) -> dict | None:
        """Coordinator access. Never exposed to an MCP caller without an owner check."""
        self.initialize()
        with self._connect() as connection:
            row = connection.execute('SELECT * FROM workflows WHERE id=?', (workflow_id,)).fetchone()
            return self._workflow_with_steps(connection, row) if row else None

    def list_workflows(self, owner_uid: str, *, status: str | None = None, limit: int = 20,
                       offset: int = 0) -> list[dict]:
        self.initialize()
        limit = max(1, min(int(limit or 20), 50))
        offset = max(0, int(offset or 0))
        with self._connect() as connection:
            if status:
                rows = connection.execute(
                    'SELECT * FROM workflows WHERE owner_uid=? AND status=? '
                    'ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?',
                    (owner_uid, status, limit, offset),
                ).fetchall()
            else:
                rows = connection.execute(
                    'SELECT * FROM workflows WHERE owner_uid=? '
                    'ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?',
                    (owner_uid, limit, offset),
                ).fetchall()
            return [self._workflow_with_steps(connection, row) for row in rows]

    def steps_for(self, workflow_id: str) -> list[dict]:
        self.initialize()
        with self._connect() as connection:
            return [
                _step_dict(row) for row in connection.execute(
                    'SELECT * FROM workflow_steps WHERE workflow_id=? ORDER BY created_at, id',
                    (workflow_id,),
                ).fetchall()
            ]

    def get_step(self, workflow_id: str, step_key: str) -> dict | None:
        self.initialize()
        with self._connect() as connection:
            row = connection.execute(
                'SELECT * FROM workflow_steps WHERE workflow_id=? AND step_key=?',
                (workflow_id, step_key),
            ).fetchone()
            return _step_dict(row) if row else None

    def active_workflows(self, limit: int = 50) -> list[dict]:
        self.initialize()
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM workflows WHERE status NOT IN ('completed','failed','cancelled') "
                'ORDER BY updated_at, id LIMIT ?',
                (max(1, min(int(limit or 50), 200)),),
            ).fetchall()
            return [self._workflow_with_steps(connection, row) for row in rows]

    def owned_conversation_ids(self, owner_uid: str, conversation_ids: list[str]) -> set[str]:
        """Only conversations linked to this owner's workflows may be waited on."""
        self.initialize()
        ids = [item for item in conversation_ids if isinstance(item, str) and item]
        if not ids:
            return set()
        placeholders = ','.join('?' for _ in ids)
        with self._connect() as connection:
            rows = connection.execute(
                f'''SELECT s.conversation_id FROM workflow_steps s
                    JOIN workflows w ON w.id=s.workflow_id
                    WHERE w.owner_uid=? AND s.conversation_id IN ({placeholders})''',
                (owner_uid, *ids),
            ).fetchall()
            return {row['conversation_id'] for row in rows if row['conversation_id']}

    # -- claims and transitions ---------------------------------------

    def claim_ready_steps(self, workflow_id: str, limit: int) -> list[dict]:
        """Atomically move at most ``limit`` ready steps to launching.

        Readiness means every dependency is completed and the workflow's own
        concurrency ceiling still has room. Only one coordinator/process wins a
        step because the select and update share one immediate transaction.
        """
        self.initialize()
        limit = max(0, min(int(limit or 0), 16))
        if not limit:
            return []
        now = utc_now()
        with self._connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            workflow = connection.execute(
                'SELECT * FROM workflows WHERE id=?', (workflow_id,),
            ).fetchone()
            if workflow is None or workflow['status'] in WORKFLOW_TERMINAL or workflow['cancel_requested']:
                return []
            steps = connection.execute(
                'SELECT * FROM workflow_steps WHERE workflow_id=? ORDER BY created_at, id',
                (workflow_id,),
            ).fetchall()
            statuses = {row['step_key']: row['status'] for row in steps}
            active = sum(1 for row in steps if row['status'] in STEP_ACTIVE)
            slots = max(0, min(limit, int(workflow['max_concurrency']) - active))
            chosen = []
            for row in steps:
                if len(chosen) >= slots:
                    break
                if row['status'] not in {'pending', 'waiting'}:
                    continue
                dependencies = _json(row['depends_on'], [])
                if all(statuses.get(key) == 'completed' for key in dependencies):
                    chosen.append(row)
            for row in chosen:
                connection.execute(
                    "UPDATE workflow_steps SET status='launching',attempt=attempt+1,"
                    'started_at=COALESCE(started_at,?),updated_at=?,lease_until=? WHERE id=?',
                    (now, now, now, row['id']),
                )
            if chosen and workflow['status'] in {'pending', 'awaiting_approval'}:
                connection.execute(
                    'UPDATE workflows SET status=?,started_at=COALESCE(started_at,?),updated_at=? WHERE id=?',
                    ('running', now, now, workflow_id),
                )
            return [
                _step_dict(connection.execute(
                    'SELECT * FROM workflow_steps WHERE id=?', (row['id'],)).fetchone())
                for row in chosen
            ]

    def mark_step_launched(self, step_id: str, conversation_id: str) -> None:
        now = utc_now()
        with self._connect() as connection:
            connection.execute(
                "UPDATE workflow_steps SET status='running',conversation_id=?,lease_until=NULL,"
                'updated_at=? WHERE id=?',
                (conversation_id, now, step_id),
            )

    def fail_step_launch(self, step_id: str, error: object, allow_retry: bool) -> str:
        """Return the resulting step status: pending for a retry, else failed."""
        now = utc_now()
        with self._connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            row = connection.execute('SELECT * FROM workflow_steps WHERE id=?', (step_id,)).fetchone()
            if row is None:
                return 'missing'
            retry = allow_retry and int(row['attempt']) < int(row['max_attempts'])
            status = 'pending' if retry else 'failed'
            connection.execute(
                'UPDATE workflow_steps SET status=?,error=?,lease_until=NULL,updated_at=?,'
                'finished_at=? WHERE id=?',
                (status, _bound(error, MAX_ERROR), now, None if retry else now, step_id),
            )
            return status

    def mark_step_finished(self, step_id: str, status: str, **fields) -> dict | None:
        if status not in STEP_TERMINAL:
            raise ValueError('Unsupported step status')
        now = utc_now()
        with self._connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            row = connection.execute('SELECT * FROM workflow_steps WHERE id=?', (step_id,)).fetchone()
            if row is None:
                return None
            connection.execute(
                'UPDATE workflow_steps SET status=?,result_summary=?,result_text=?,commit_sha=?,'
                'pr_url=?,error=?,lease_until=NULL,updated_at=?,finished_at=? WHERE id=?',
                (
                    status,
                    _bound(fields.get('result_summary'), MAX_RESULT),
                    _bound(fields.get('result_text'), MAX_RESULT),
                    _bound(fields.get('commit_sha'), 120),
                    _bound(fields.get('pr_url'), 400),
                    _bound(fields.get('error'), MAX_ERROR),
                    now, now, step_id,
                ),
            )
            return _step_dict(connection.execute(
                'SELECT * FROM workflow_steps WHERE id=?', (step_id,)).fetchone())

    def reset_stale_launches(self, lease_seconds: int = 120) -> int:
        """A gateway that died between claim and placement leaves a launching step.

        The deterministic request id makes a relaunch safe, so the step returns
        to pending instead of being failed.
        """
        self.initialize()
        now = utc_now()
        reset = 0
        with self._connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            rows = connection.execute(
                "SELECT * FROM workflow_steps WHERE status='launching'"
            ).fetchall()
            for row in rows:
                age = _age_seconds(row['updated_at'])
                if age is not None and age < lease_seconds:
                    continue
                connection.execute(
                    "UPDATE workflow_steps SET status='pending',attempt=MAX(0,attempt-1),"
                    'lease_until=NULL,updated_at=? WHERE id=?',
                    (now, row['id']),
                )
                reset += 1
        return reset

    def resolve_blocked_steps(self, workflow_id: str, failure_mode: str) -> list[str]:
        """Terminalise steps whose dependencies can no longer succeed."""
        now = utc_now()
        skipped = []
        with self._connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            rows = connection.execute(
                'SELECT * FROM workflow_steps WHERE workflow_id=?', (workflow_id,),
            ).fetchall()
            statuses = {row['step_key']: row['status'] for row in rows}
            for row in rows:
                if row['status'] not in {'waiting', 'pending', 'awaiting_approval'}:
                    continue
                dependencies = _json(row['depends_on'], [])
                broken = [key for key in dependencies
                          if statuses.get(key) in {'failed', 'cancelled', 'skipped'}]
                if not broken:
                    continue
                connection.execute(
                    "UPDATE workflow_steps SET status='skipped',error=?,updated_at=?,finished_at=? WHERE id=?",
                    (f'Dependency {broken[0]} did not complete', now, now, row['id']),
                )
                skipped.append(row['step_key'])
                statuses[row['step_key']] = 'skipped'
        return skipped

    def approve_step(self, owner_uid: str, workflow_id: str, step_key: str,
                     decision: str, note: str | None = None) -> dict:
        self.initialize()
        if decision not in {'approve', 'reject'}:
            raise ValueError('decision must be approve or reject')
        now = utc_now()
        with self._connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            workflow = connection.execute(
                'SELECT * FROM workflows WHERE id=? AND owner_uid=?', (workflow_id, owner_uid),
            ).fetchone()
            if workflow is None:
                raise ValueError('Unknown workflow')
            if workflow['status'] in WORKFLOW_TERMINAL:
                raise ValueError('This workflow is already finished')
            row = connection.execute(
                'SELECT * FROM workflow_steps WHERE workflow_id=? AND step_key=?',
                (workflow_id, step_key),
            ).fetchone()
            if row is None:
                raise ValueError('Unknown workflow step')
            if row['status'] != 'awaiting_approval':
                raise ValueError('That step is not waiting for approval')
            status = 'pending' if decision == 'approve' else 'cancelled'
            connection.execute(
                'UPDATE workflow_steps SET status=?,approval_status=?,error=?,updated_at=?,finished_at=? WHERE id=?',
                (
                    status, 'approved' if decision == 'approve' else 'rejected',
                    None if decision == 'approve' else _bound(note or 'Rejected by the operator', MAX_ERROR),
                    now, None if decision == 'approve' else now, row['id'],
                ),
            )
            workflow = connection.execute(
                'SELECT * FROM workflows WHERE id=?', (workflow_id,)).fetchone()
            return self._workflow_with_steps(connection, workflow)

    def request_cancel(self, owner_uid: str, workflow_id: str) -> dict:
        self.initialize()
        now = utc_now()
        with self._connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            workflow = connection.execute(
                'SELECT * FROM workflows WHERE id=? AND owner_uid=?', (workflow_id, owner_uid),
            ).fetchone()
            if workflow is None:
                raise ValueError('Unknown workflow')
            running = [
                row['conversation_id'] for row in connection.execute(
                    "SELECT conversation_id FROM workflow_steps WHERE workflow_id=? "
                    "AND status IN ('launching','running') AND conversation_id IS NOT NULL",
                    (workflow_id,),
                ).fetchall()
            ]
            if workflow['status'] in WORKFLOW_TERMINAL:
                return {'workflow': self._workflow_with_steps(connection, workflow),
                        'running_conversations': []}
            connection.execute(
                'UPDATE workflows SET cancel_requested=1,updated_at=? WHERE id=?', (now, workflow_id),
            )
            connection.execute(
                "UPDATE workflow_steps SET status='cancelled',updated_at=?,finished_at=? "
                "WHERE workflow_id=? AND status IN ('pending','waiting','awaiting_approval')",
                (now, now, workflow_id),
            )
            workflow = connection.execute(
                'SELECT * FROM workflows WHERE id=?', (workflow_id,)).fetchone()
            return {'workflow': self._workflow_with_steps(connection, workflow),
                    'running_conversations': running}

    def cancel_active_steps(self, workflow_id: str) -> list[dict]:
        """Terminalise launching/running steps without finalising the workflow."""
        now = utc_now()
        with self._connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            rows = connection.execute(
                "SELECT * FROM workflow_steps WHERE workflow_id=? AND status IN ('launching','running')",
                (workflow_id,),
            ).fetchall()
            connection.execute(
                "UPDATE workflow_steps SET status='cancelled',updated_at=?,finished_at=? "
                "WHERE workflow_id=? AND status IN ('launching','running')",
                (now, now, workflow_id),
            )
            return [_step_dict(row) for row in rows]

    def cancel_running(self, workflow_id: str) -> dict | None:
        now = utc_now()
        with self._connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            connection.execute(
                "UPDATE workflow_steps SET status='cancelled',updated_at=?,finished_at=? "
                "WHERE workflow_id=? AND status IN ('launching','running','pending','waiting','awaiting_approval')",
                (now, now, workflow_id),
            )
            connection.execute(
                'UPDATE workflows SET status=?,cancel_requested=1,finished_at=?,updated_at=? WHERE id=?',
                ('cancelled', now, now, workflow_id),
            )
            self._event(connection, workflow_id, None, 'workflow.cancelled', {})
            row = connection.execute('SELECT * FROM workflows WHERE id=?', (workflow_id,)).fetchone()
            return self._workflow_with_steps(connection, row) if row else None

    def finalize_workflow(self, workflow_id: str, status: str, error: object = None) -> dict | None:
        """Set a terminal workflow state exactly once and emit its event."""
        if status not in WORKFLOW_TERMINAL:
            raise ValueError('Unsupported workflow status')
        now = utc_now()
        with self._connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            row = connection.execute('SELECT * FROM workflows WHERE id=?', (workflow_id,)).fetchone()
            if row is None:
                return None
            if row['status'] in WORKFLOW_TERMINAL:
                return self._workflow_with_steps(connection, row)
            connection.execute(
                'UPDATE workflows SET status=?,error=?,finished_at=?,updated_at=? WHERE id=?',
                (status, _bound(error, MAX_ERROR), now, now, workflow_id),
            )
            self._event(connection, workflow_id, None, f'workflow.{status}', {
                'error': _bound(error, MAX_ERROR),
            })
            row = connection.execute('SELECT * FROM workflows WHERE id=?', (workflow_id,)).fetchone()
            return self._workflow_with_steps(connection, row)

    def mark_running(self, workflow_id: str) -> None:
        now = utc_now()
        with self._connect() as connection:
            connection.execute(
                "UPDATE workflows SET status='running',started_at=COALESCE(started_at,?),updated_at=? "
                "WHERE id=? AND status IN ('pending','awaiting_approval')",
                (now, now, workflow_id),
            )

    def refresh_status(self, workflow_id: str) -> str:
        """Derive and persist a non-terminal workflow status from its steps."""
        self.initialize()
        now = utc_now()
        with self._connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            workflow = connection.execute('SELECT * FROM workflows WHERE id=?', (workflow_id,)).fetchone()
            if workflow is None:
                return 'missing'
            if workflow['status'] in WORKFLOW_TERMINAL:
                return workflow['status']
            steps = connection.execute(
                'SELECT * FROM workflow_steps WHERE workflow_id=?', (workflow_id,),
            ).fetchall()
            statuses = [row['status'] for row in steps]
            if workflow['cancel_requested']:
                status = 'cancelled'
            elif any(item == 'cancelled' for item in statuses):
                status = 'cancelled'
            elif statuses and all(item in STEP_TERMINAL for item in statuses):
                status = 'failed' if any(item == 'failed' for item in statuses) else 'completed'
            elif any(item in STEP_ACTIVE for item in statuses):
                status = 'running'
            elif any(item in {'pending', 'waiting'} for item in statuses):
                status = 'running'
            elif any(item == 'awaiting_approval' for item in statuses):
                status = 'awaiting_approval'
            else:
                status = 'running'
            if status in WORKFLOW_TERMINAL:
                connection.execute(
                    'UPDATE workflows SET status=?,finished_at=?,updated_at=? WHERE id=?',
                    (status, now, now, workflow_id),
                )
                self._event(connection, workflow_id, None, f'workflow.{status}', {})
            elif status != workflow['status']:
                connection.execute(
                    'UPDATE workflows SET status=?,updated_at=? WHERE id=?', (status, now, workflow_id),
                )
            return status

    # -- events --------------------------------------------------------

    def _event(self, connection, workflow_id: str, step_id: str | None,
               event_type: str, data: dict) -> None:
        connection.execute(
            'INSERT INTO workflow_events(workflow_id,step_id,event_type,payload,created_at) '
            'VALUES (?,?,?,?,?)',
            (workflow_id, step_id, event_type, json.dumps(_sanitize(data), sort_keys=True), utc_now()),
        )

    def record_event(self, workflow_id: str, step_id: str | None,
                     event_type: str, data: dict | None = None) -> dict:
        self.initialize()
        created = utc_now()
        with self._connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            cursor = connection.execute(
                'INSERT INTO workflow_events(workflow_id,step_id,event_type,payload,created_at) '
                'VALUES (?,?,?,?,?)',
                (workflow_id, step_id, event_type,
                 json.dumps(_sanitize(data or {}), sort_keys=True), created),
            )
            return {
                'id': cursor.lastrowid,
                'type': event_type,
                'workflow_id': workflow_id,
                'step_id': step_id,
                'created_at': created,
                'data': _sanitize(data or {}),
            }

    def max_event_id(self) -> int:
        self.initialize()
        with self._connect() as connection:
            return int(connection.execute('SELECT COALESCE(MAX(id),0) FROM workflow_events').fetchone()[0])

    def events_after(self, after_id: int = 0, limit: int = 100,
                     workflow_id: str | None = None) -> list[dict]:
        self.initialize()
        limit = max(1, min(int(limit or 100), 500))
        with self._connect() as connection:
            if workflow_id:
                rows = connection.execute(
                    'SELECT * FROM workflow_events WHERE id>? AND workflow_id=? ORDER BY id LIMIT ?',
                    (int(after_id or 0), workflow_id, limit),
                ).fetchall()
            else:
                rows = connection.execute(
                    'SELECT * FROM workflow_events WHERE id>? ORDER BY id LIMIT ?',
                    (int(after_id or 0), limit),
                ).fetchall()
            return [
                {
                    'id': row['id'],
                    'type': row['event_type'],
                    'workflow_id': row['workflow_id'],
                    'step_id': row['step_id'],
                    'created_at': row['created_at'],
                    'data': _json(row['payload'], {}),
                }
                for row in rows
            ]

    # -- housekeeping --------------------------------------------------

    def prune(self, workflow_days: int = 14, event_days: int = 7) -> dict:
        """Keep only our own coordination data small; Hub history is untouched."""
        self.initialize()
        now = dt.datetime.now(dt.timezone.utc)
        workflow_cutoff = (now - dt.timedelta(days=max(1, workflow_days))).isoformat().replace('+00:00', 'Z')
        event_cutoff = (now - dt.timedelta(days=max(1, event_days))).isoformat().replace('+00:00', 'Z')
        with self._connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            removed_workflows = connection.execute(
                "DELETE FROM workflows WHERE status IN ('completed','failed','cancelled') "
                'AND finished_at IS NOT NULL AND finished_at<?',
                (workflow_cutoff,),
            ).rowcount
            removed_events = connection.execute(
                'DELETE FROM workflow_events WHERE created_at<?', (event_cutoff,),
            ).rowcount
            overflow = connection.execute(
                'SELECT COUNT(*) FROM workflow_events'
            ).fetchone()[0]
            if overflow > MAX_EVENTS:
                connection.execute(
                    'DELETE FROM workflow_events WHERE id IN '
                    '(SELECT id FROM workflow_events ORDER BY id LIMIT ?)',
                    (overflow - MAX_EVENTS,),
                )
        return {'workflows': removed_workflows, 'events': removed_events}
