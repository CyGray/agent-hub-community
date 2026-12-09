#!/usr/bin/env python3
"""Small, durable adapter for the locally installed coding agents."""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import selectors
import signal
import shutil
import shlex
import sqlite3
import socket
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import uuid
from pathlib import Path
from contextlib import contextmanager, nullcontext
from worktree_lifecycle_gate import LifecycleLockBusy, worktree_lifecycle_lock
from typing import Any, Iterator

try:
    import worktree_lifecycle
except ImportError:  # The reaper module is optional until it is installed.
    worktree_lifecycle = None


ROOT = Path(__file__).resolve().parent
STATE_DIR = Path(os.environ.get("AGENT_HARNESS_STATE_DIR", ROOT / "state")).expanduser()
LOG_DIR = Path(os.environ.get("AGENT_HARNESS_LOG_DIR", ROOT / "logs")).expanduser()
DB_PATH = Path(os.environ.get("AGENT_HARNESS_DB", STATE_DIR / "tasks.sqlite3"))
WORKTREE_ROOT = Path(os.environ.get("AGENT_HUB_WORKTREE_ROOT", ROOT / "worktrees")).expanduser()
PROJECTS_CONFIG_PATH = Path(
    os.environ.get("AGENT_HUB_PROJECTS_CONFIG", Path.home() / ".config" / "agent-hub" / "projects.json")
)


def _load_projects_config() -> list[dict[str, Any]]:
    """Load optional project registration and dev preview rules from JSON."""
    config_path = Path(
        os.environ.get("AGENT_HUB_PROJECTS_CONFIG", PROJECTS_CONFIG_PATH)
    ).expanduser()
    if not config_path.is_file():
        return []
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    entries = raw.get("projects") if isinstance(raw, dict) else raw
    return [entry for entry in entries if isinstance(entry, dict)] if isinstance(entries, list) else []
V24_BIN = Path.home() / ".nvm" / "versions" / "node" / "v24.20.0" / "bin"
SESSION_LOCK_DIR = Path.home() / ".local" / "state" / "scx" / "owners"
CODEX_YOLO_PERMISSION = "yolo"
CODEX_YOLO_FLAG = "--dangerously-bypass-approvals-and-sandbox"
AGY_YOLO_FLAG = "--dangerously-skip-permissions"
CLAUDE_YOLO_FLAG = "--dangerously-skip-permissions"
CODEX_REASONING_EFFORTS = {"none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"}
CODEX_SERVICE_TIERS = {"auto", "default", "fast"}
CODEX_SERVICE_TIER_ALIASES = {"priority"}
# The Hub's own MCP server. Codex has no mod system and no global Hub registration,
# so each Hub-run Codex invocation gets it as a per-run -c override instead.
HUB_MCP_SERVER = Path(os.environ.get("AGENT_HUB_MCP_SERVER",
                                     ROOT.parent / "hub_ask_mcp.py"))
HUB_MCP_TOOLS = ("hub_ask_user_question", "hub_mark_done", "hub_spawn_agent",
                 "hub_agent_status", "hub_wait_agent", "hub_list_agents")
CMD_MAX_TURNS_DEFAULT = 1000000
CMD_TURN_CAP_EXIT = 8
CMD_TURN_CAP_PROMPT = "The previous turn was cut off by the turn budget. Continue the same task from where it stopped; do not repeat work that is already done."
DEV_PREVIEW_HOST = os.environ.get("AGENT_HUB_PREVIEW_HOST", "localhost")
DEV_PREVIEW_BASE_PORT = int(os.environ.get("AGENT_HUB_PREVIEW_PORT", "8443"))
DEV_HISTORY_LIMIT = 2000
DEV_ACTIVE_STATUSES = {"configuring", "starting", "launching", "running", "stopping"}
DEV_OWNED = "harness"
DEV_ADOPTED = "tmux"


def configured_dev_projects() -> dict[str, dict[str, Any]]:
    """Build dev preview configuration mapping from external projects.json."""
    configured: dict[str, dict[str, Any]] = {}
    for entry in _load_projects_config():
        project_id = str(entry.get("id") or "").strip()
        dev = entry.get("dev")
        if not project_id or not isinstance(dev, dict):
            continue
        raw_path = entry.get("path")
        resolved_path = Path(raw_path).expanduser() if isinstance(raw_path, str) and raw_path.strip() else None
        item = dict(dev)
        command = item.get("command")
        if isinstance(command, str) and resolved_path is not None:
            item["command"] = command.replace("{project_path}", str(resolved_path))
        if item.get("preview_port") is None:
            item["preview_port"] = DEV_PREVIEW_BASE_PORT
        if resolved_path is not None and "allowed_path" not in item:
            item["allowed_path"] = str(resolved_path)
        configured[project_id] = item
    return configured


DEV_PROJECTS = configured_dev_projects()
CODEX_CONFIG_PATH = Path.home() / ".codex" / "config.toml"


@contextmanager
def session_lock(key: str, timeout: float = 0):
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,160}", key):
        raise ValueError("Invalid session identity")
    SESSION_LOCK_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(SESSION_LOCK_DIR / (key + ".lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        deadline = time.monotonic() + max(0, timeout)
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if not timeout or time.monotonic() >= deadline:
                    raise ValueError("This conversation is already in use. Wait for its current turn to finish.") from None
                time.sleep(min(0.1, deadline - time.monotonic()))
        yield descriptor
    finally:
        # The native agent inherits this descriptor for the duration of its turn.
        os.close(descriptor)


@contextmanager
def worktree_lock(cwd: Path, timeout: float = 30.0):
    """Acquire a shared lock on a working directory during turn execution.

    Multiple agents may run concurrently in the same working directory or worktree.
    Holding a shared flock still blocks exclusive worktree lifecycle maintenance
    (quarantine/purge) from touching an active directory.
    """
    key = "wt-" + hashlib.sha256(str(cwd.resolve()).encode("utf-8")).hexdigest()[:24]
    SESSION_LOCK_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(SESSION_LOCK_DIR / (key + ".lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        deadline = time.monotonic() + max(0, timeout)
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if not timeout or time.monotonic() >= deadline:
                    raise ValueError(f"Working directory {cwd} is locked by worktree maintenance. Please retry shortly.") from None
                time.sleep(min(0.2, deadline - time.monotonic()))
        yield descriptor
    finally:
        os.close(descriptor)


def commandcode_project_slug(project: str) -> str:
    """Command Code's directory name for a cwd (kebab-cased, lowercased)."""
    slug = re.sub(r'([a-z0-9])([A-Z])', r'\1-\2', str(project))
    slug = re.sub(r'([A-Z]+)([A-Z][a-z])', r'\1-\2', slug)
    return re.sub(r'[^a-z0-9]+', '-', slug.lower()).strip('-')


def claude_project_slugs(project: str) -> list[str]:
    """Claude Code's directory names for a cwd; slashes become dashes."""
    raw = str(project)
    return [name for name in dict.fromkeys((raw.replace('/', '-'), re.sub(r'[/.]', '-', raw))) if name]


def native_processes(native_id: str, agent: str | None = None) -> list[int]:
    """Find native runners before allowing a second writer."""
    found = []
    for path in Path('/proc').glob('[0-9]*/cmdline'):
        try:
            args = path.read_bytes().decode(errors='replace').split('\0')
            executable = os.readlink(path.parent / 'exe')
            executable_name = Path(executable).name
            if agent in {None, 'codex'} and executable_name != 'codex':
                continue
            if agent == 'agy' and not executable_name.startswith('agy'):
                continue
            if agent == 'cmd' and executable_name not in {'cmd', 'cmdc', 'node'}:
                continue
            if agent == 'cmd' and executable_name == 'node' and not any('command-code' in value for value in args):
                continue
            if agent == 'claude' and executable_name not in {'claude', 'node'} and '/claude/' not in executable:
                continue
            if agent == 'claude' and executable_name == 'node' and not any(
                    '/claude/' in value or value.endswith('/claude') for value in args):
                # A node process only counts when its arguments are the CLI itself; the
                # plain cwd match below would otherwise let any node process running in
                # the project own every Claude session recorded for that project.
                continue
            owns_history = False
            for descriptor in (path.parent / 'fd').iterdir():
                try:
                    target = os.readlink(descriptor)
                    history_suffixes = ('.jsonl', '.lock') if agent in {None, 'codex', 'cmd', 'claude'} else ('.db', '.lock')
                    if native_id in Path(target).name and target.endswith(history_suffixes):
                        owns_history = True
                        break
                except OSError:
                    continue
            cmd_match = False
            if agent == 'cmd':
                try:
                    proc_cwd = os.readlink(path.parent / 'cwd')
                    cmd_root = Path.home() / '.commandcode/projects'
                    # Command Code slugs project dirs by kebab-casing and
                    # lowercasing, so a case-preserving '/'-to-'-' rewrite misses
                    # any project path with an uppercase letter (e.g. sample-trader).
                    for name in {commandcode_project_slug(proc_cwd), proc_cwd.strip('/').replace('/', '-')}:
                        if (cmd_root / name / f'{native_id}.jsonl').exists():
                            cmd_match = True
                            break
                except OSError:
                    pass
            resume_tokens = {'resume', '--resume', '--conversation', '--session'}
            if agent == 'claude':
                claude_match = False
                try:
                    proc_cwd = os.readlink(path.parent / 'cwd')
                    for name in claude_project_slugs(proc_cwd):
                        if (Path.home() / '.claude/projects' / name / f'{native_id}.jsonl').exists():
                            claude_match = True
                            break
                except OSError:
                    pass
                if claude_match:
                    found.append(int(path.parent.name))
                    continue
                resume_tokens = {'--resume', '-r', '--session-id'}
            if owns_history or cmd_match or (native_id in args and any(token in args for token in resume_tokens)):
                found.append(int(path.parent.name))
        except (OSError, ValueError):
            continue
    return found

def now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


SECRET_KEY_PATTERN = (
    r"access[_-]?token|refresh[_-]?token|api[_-]?key|client[_-]?secret|secret[_-]?key"
    r"|private[_-]?key|aws[_-]?secret[_-]?access[_-]?key|password|passwd|credential|token|secret"
)


def redact(value: str) -> str:
    """Keep task history useful without persisting common credential shapes."""
    value = re.sub(r"(?i)(authorization\s*[:=]\s*bearer\s+)[^\s,;\"']+", r"\1[REDACTED]", value)
    # Key/value pairs must survive JSON quoting ("api_key": "…"), env assignments and log
    # prefixes, so the separator may be preceded and followed by a quote.
    value = re.sub(
        rf"(?i)([\"']?(?:{SECRET_KEY_PATTERN})[\"']?\s*[:=]\s*[\"']?)[^\s,;\"']+",
        r"\1[REDACTED]",
        value,
    )
    value = re.sub(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}", "Bearer [REDACTED]", value)
    value = re.sub(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----",
        "[REDACTED PRIVATE KEY]",
        value,
    )
    value = re.sub(r"\b(?:gh[opurs]_[A-Za-z0-9_]+|xox[baprs]-[A-Za-z0-9-]+|sk-[A-Za-z0-9_-]+)\b", "[REDACTED]", value)
    value = re.sub(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b", "[REDACTED_JWT]", value)
    return value


_wal_ready: set[str] = set()
_db_ready: set[str] = set()
_db_ready_lock = threading.Lock()
_db_local = threading.local()


class _PooledConnection:
    """Block-scoped proxy over a thread-local sqlite3.Connection."""

    __slots__ = ("_conn", "_closed")

    def __init__(self, conn: sqlite3.Connection) -> None:
        object.__setattr__(self, "_conn", conn)
        object.__setattr__(self, "_closed", False)

    def _require_open(self) -> sqlite3.Connection:
        if object.__getattribute__(self, "_closed"):
            raise sqlite3.ProgrammingError("Cannot operate on a closed database.")
        return object.__getattribute__(self, "_conn")

    def close(self) -> None:
        object.__setattr__(self, "_closed", True)

    def __enter__(self) -> sqlite3.Connection:
        return self._require_open().__enter__()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> Any:
        return self._require_open().__exit__(exc_type, exc, tb)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._require_open(), name)

    def __setattr__(self, name: str, value: Any) -> None:
        if name in ("_conn", "_closed"):
            object.__setattr__(self, name, value)
            return
        setattr(self._require_open(), name, value)


def close_db_pool() -> None:
    """Close the calling thread's pooled SQLite connection, if any."""
    slot = getattr(_db_local, "slot", None)
    if slot is not None:
        try:
            slot["conn"].close()
        except Exception:
            pass
        _db_local.slot = None


def _stat_inode(path: Path) -> tuple[int, int] | None:
    try:
        st = os.stat(path)
        return (st.st_dev, st.st_ino)
    except OSError:
        return None


def _open_db_connection(db_path: Path, key: str) -> tuple[sqlite3.Connection, tuple[int, int] | None]:
    with _db_ready_lock:
        needs_dir = key not in _db_ready
    if needs_dir or not db_path.parent.exists():
        STATE_DIR.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(db_path, timeout=30)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA busy_timeout=30000")
    connection.execute("PRAGMA foreign_keys=ON")
    connection.execute("PRAGMA synchronous=NORMAL")
    connection.execute("PRAGMA cache_size=-32000")
    connection.execute("PRAGMA temp_store=MEMORY")
    with _db_ready_lock:
        if key not in _wal_ready:
            connection.execute("PRAGMA journal_mode=WAL")
            _wal_ready.add(key)
        if key not in _db_ready:
            try:
                os.chmod(db_path, 0o600)
            except OSError:
                pass
            _db_ready.add(key)
    return connection, _stat_inode(db_path)


@contextmanager
def db() -> Iterator[sqlite3.Connection]:
    """Yield a thread-local pooled connection wrapped in a block-scoped transaction.

    The yielded proxy enforces block-scoped closure semantics on exit (raising
    sqlite3.ProgrammingError if used after the `with` block) while reusing the
    underlying thread-local SQLite connection and page cache across queries.
    Nested blocks on the same thread open an independent short-lived connection.
    """
    db_path = Path(DB_PATH)
    key = str(db_path)
    slot = getattr(_db_local, "slot", None)
    if slot is not None and slot["in_use"]:
        nested, _ = _open_db_connection(db_path, key)
        try:
            yield nested
            nested.commit()
        except BaseException:
            nested.rollback()
            raise
        finally:
            nested.close()
        return

    cur_inode = _stat_inode(db_path)
    if slot is not None and (slot["key"] != key or cur_inode is None or slot["inode"] != cur_inode):
        if slot["key"] == key and slot["inode"] != cur_inode:
            with _db_ready_lock:
                _db_ready.discard(key)
                _wal_ready.discard(key)
        try:
            slot["conn"].close()
        except Exception:
            pass
        slot = None
        _db_local.slot = None

    if slot is None:
        conn, inode = _open_db_connection(db_path, key)
        slot = {"key": key, "inode": inode, "conn": conn, "in_use": False}
        _db_local.slot = slot

    slot["in_use"] = True
    proxy = _PooledConnection(slot["conn"])
    broken = False
    try:
        yield proxy  # type: ignore[misc]
        slot["conn"].commit()
    except BaseException:
        try:
            slot["conn"].rollback()
        except sqlite3.Error:
            broken = True
        raise
    finally:
        proxy.close()
        slot["in_use"] = False
        if broken:
            try:
                slot["conn"].close()
            except Exception:
                pass
            _db_local.slot = None


_schema_ready: dict[str, bool] = {}
_schema_lock = threading.Lock()


def _ensure_state_dirs() -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    WORKTREE_ROOT.mkdir(parents=True, exist_ok=True)
    prompt_dir = STATE_DIR / "prompts"
    prompt_dir.mkdir(parents=True, exist_ok=True)
    for directory in (STATE_DIR, LOG_DIR, WORKTREE_ROOT, prompt_dir):
        try:
            os.chmod(directory, 0o700)
        except OSError:
            pass


def init_db() -> None:
    """Create the schema once per database file.

    init_db() sits on the read path (get_task/list_tasks/reconcile), so re-running
    the DDL, the ALTER probes and a `git branch` subprocess for every read cost far
    more than the reads it guards. Migrations still run for every fresh process.
    """
    _ensure_state_dirs()
    key = str(DB_PATH)
    if _schema_ready.get(key) and Path(key).exists():
        return
    with _schema_lock:
        if _schema_ready.get(key) and Path(key).exists():
            return
        _init_schema()
        _schema_ready[key] = True


def _init_schema() -> None:
    with db() as connection:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS projects (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                path TEXT NOT NULL UNIQUE,
                default_branch TEXT,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS tasks (
                id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL REFERENCES projects(id),
                project_path TEXT NOT NULL,
                agent TEXT NOT NULL,
                native_session_id TEXT,
                prompt TEXT NOT NULL,
                created_at TEXT NOT NULL,
                started_at TEXT,
                finished_at TEXT,
                status TEXT NOT NULL,
                pid INTEGER,
                worker_pid INTEGER,
                worker_unit TEXT,
                exit_code INTEGER,
                branch TEXT,
                worktree TEXT,
                log_path TEXT NOT NULL,
                base_commit_sha TEXT,
                commit_sha TEXT,
                pr_url TEXT,
                read_only INTEGER NOT NULL DEFAULT 1,
                model TEXT,
                reasoning_effort TEXT,
                service_tier TEXT,
                permission_mode TEXT NOT NULL,
                error TEXT,
                archived_at TEXT,
                log_offset INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                created_at TEXT NOT NULL,
                stream TEXT NOT NULL,
                text TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS events_task_id_created_at ON events(task_id, created_at);
            CREATE INDEX IF NOT EXISTS events_task_id_id ON events(task_id, id);
            CREATE TABLE IF NOT EXISTS dev_sessions (
                id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL REFERENCES projects(id),
                project_path TEXT NOT NULL,
                worktree TEXT,
                cwd TEXT NOT NULL UNIQUE,
                command TEXT NOT NULL,
                runtime TEXT NOT NULL,
                port INTEGER NOT NULL,
                preview_port INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                started_at TEXT,
                finished_at TEXT,
                status TEXT NOT NULL,
                pid INTEGER,
                worker_pid INTEGER,
                worker_unit TEXT,
                exit_code INTEGER,
                log_path TEXT NOT NULL,
                error TEXT,
                owner TEXT NOT NULL DEFAULT 'harness',
                tmux_target TEXT,
                tmux_log_hash TEXT
            );
            CREATE TABLE IF NOT EXISTS dev_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                dev_id TEXT NOT NULL REFERENCES dev_sessions(id) ON DELETE CASCADE,
                created_at TEXT NOT NULL,
                stream TEXT NOT NULL,
                text TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS dev_events_dev_id ON dev_events(dev_id, id);
            CREATE INDEX IF NOT EXISTS tasks_status_created_at ON tasks(status, created_at);
            CREATE TABLE IF NOT EXISTS file_claims (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                task_id TEXT NOT NULL,
                file_path TEXT NOT NULL,
                claim_type TEXT NOT NULL DEFAULT 'exclusive',
                intent TEXT,
                updated_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                UNIQUE(project_id, file_path, task_id)
            );
            CREATE INDEX IF NOT EXISTS idx_file_claims_project_exp ON file_claims(project_id, expires_at);
            CREATE INDEX IF NOT EXISTS idx_file_claims_task ON file_claims(task_id);
            CREATE TABLE IF NOT EXISTS project_memories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                category TEXT NOT NULL,
                key TEXT,
                content TEXT NOT NULL,
                source_task_id TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_project_memories_proj_cat ON project_memories(project_id, category);
            """
        )
        try:
            connection.execute("ALTER TABLE tasks ADD COLUMN log_offset INTEGER NOT NULL DEFAULT 0")
        except sqlite3.OperationalError as error:
            if "duplicate column name" not in str(error).lower():
                raise
        try:
            connection.execute("ALTER TABLE tasks ADD COLUMN worker_pid INTEGER")
        except sqlite3.OperationalError as error:
            if "duplicate column name" not in str(error).lower():
                raise
        try:
            connection.execute("ALTER TABLE tasks ADD COLUMN worker_unit TEXT")
        except sqlite3.OperationalError as error:
            if "duplicate column name" not in str(error).lower():
                raise
        try:
            connection.execute("ALTER TABLE tasks ADD COLUMN base_commit_sha TEXT")
        except sqlite3.OperationalError as error:
            if "duplicate column name" not in str(error).lower():
                raise
        for column in ("reasoning_effort", "service_tier"):
            try:
                connection.execute(f"ALTER TABLE tasks ADD COLUMN {column} TEXT")
            except sqlite3.OperationalError as error:
                if "duplicate column name" not in str(error).lower():
                    raise
        for column, definition in (
            ("owner", "TEXT NOT NULL DEFAULT 'harness'"),
            ("tmux_target", "TEXT"),
            ("tmux_log_hash", "TEXT"),
        ):
            try:
                connection.execute(f"ALTER TABLE dev_sessions ADD COLUMN {column} {definition}")
            except sqlite3.OperationalError as error:
                if "duplicate column name" not in str(error).lower():
                    raise
        for entry in _load_projects_config():
            if entry.get("auto_register") is False:
                continue
            project_id = str(entry.get("id") or "").strip()
            project_name = str(entry.get("name") or project_id).strip()
            raw_path = str(entry.get("path") or "").strip()
            if not project_id or not raw_path:
                continue
            project_path = Path(raw_path).expanduser()
            if not (project_path.is_dir() and (project_path / ".git").exists()):
                continue
            branch = git_output(["git", "-C", str(project_path), "branch", "--show-current"]) or None
            # git_output swallows failures and returns "", so never let a transient
            # git error overwrite the stored branch; skip the write when nothing changed.
            connection.execute(
                """
                INSERT INTO projects(id, name, path, default_branch, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    name=excluded.name,
                    path=excluded.path,
                    default_branch=COALESCE(excluded.default_branch, projects.default_branch)
                WHERE projects.name IS NOT excluded.name
                   OR projects.path IS NOT excluded.path
                   OR (excluded.default_branch IS NOT NULL AND projects.default_branch IS NOT excluded.default_branch)
                """,
                (project_id, project_name, str(project_path), branch, now()),
            )


def git_output(args: list[str], cwd: Path | None = None) -> str:
    try:
        result = subprocess.run(args, cwd=cwd, check=False, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return result.stdout.strip()


def row_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row else None


def dev_config(task: dict[str, Any]) -> dict[str, Any]:
    project_id = task.get("project_id")
    config = configured_dev_projects().get(project_id) or DEV_PROJECTS.get(project_id)
    if not config:
        raise ValueError("Dev preview is not configured for this project")
    allowed_path = config.get("allowed_path")
    if allowed_path:
        if Path(task["project_path"]).resolve() != Path(allowed_path).expanduser().resolve():
            raise ValueError(f"{project_id} dev preview is restricted to its registered project path")
    return config


def dev_workspace(task: dict[str, Any]) -> tuple[Path, Path]:
    config = dev_config(task)
    project_path = Path(task["project_path"]).expanduser().resolve()
    if config.get("workspace") == "project":
        cwd = project_path
    else:
        cwd = Path(task.get("worktree") or project_path).expanduser().resolve()
    if not cwd.is_dir():
        raise ValueError(f"Dev workspace does not exist: {cwd}")
    return project_path, cwd


def dev_id_for(cwd: Path) -> str:
    return "dev-" + hashlib.sha256(str(cwd).encode("utf-8")).hexdigest()[:20]


def dev_unit_name(dev_id: str) -> str:
    return f"agent-hub-dev-{dev_id[4:]}.service"


def dev_log_path(dev_id: str) -> Path:
    return LOG_DIR / f"{dev_id}.log"


def dev_row(dev_id: str) -> dict[str, Any] | None:
    with db() as connection:
        row = connection.execute("SELECT * FROM dev_sessions WHERE id=?", (dev_id,)).fetchone()
    return row_dict(row)


def dev_row_for_cwd(cwd: Path) -> dict[str, Any] | None:
    with db() as connection:
        row = connection.execute("SELECT * FROM dev_sessions WHERE cwd=?", (str(cwd),)).fetchone()
    return row_dict(row)


def tmux_panes() -> list[dict[str, Any]]:
    executable = shutil.which("tmux") or "/usr/bin/tmux"
    try:
        result = subprocess.run(
            [executable, "list-panes", "-a", "-F", "#{session_name}\t#{pane_id}\t#{pane_pid}\t#{pane_current_path}\t#{pane_current_command}"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if result.returncode != 0:
        return []
    panes = []
    for line in result.stdout.splitlines():
        session, target, pane_pid, pane_path, pane_command = (line.split("\t", 4) + [""] * 5)[:5]
        try:
            pane_path = str(Path(pane_path).expanduser().resolve())
            pid = int(pane_pid)
        except (OSError, ValueError):
            continue
        command = Path(pane_command.split(" ", 1)[0]).name.lower()
        panes.append({"session": session, "target": target, "pid": pid, "cwd": pane_path, "command": command})
    return panes


def tmux_dev_process(cwd: Path, port: int) -> dict[str, Any] | None:
    """Find an already-running dev command in this exact checkout without touching it."""
    if port_available(port):
        return None
    try:
        listeners = subprocess.run(
            ['ss', '-H', '-ltnp', f'sport = :{int(port)}'],
            capture_output=True, text=True, timeout=3, check=False,
        )
        if listeners.returncode != 0:
            return None
        ancestors = set()
        for value in re.findall(r'pid=(\d+)', listeners.stdout):
            pid = int(value)
            for _ in range(64):
                if pid <= 1 or pid in ancestors:
                    break
                ancestors.add(pid)
                stat = Path(f'/proc/{pid}/stat').read_text()
                pid = int(stat.rsplit(')', 1)[1].split()[1])
    except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
        return None
    for pane in tmux_panes():
        if pane["cwd"] != str(cwd) or pane['pid'] not in ancestors or pane["command"] not in {"npm", "node", "next", "next-server", "vite", "bash", "sh"}:
            continue
        return pane | {"port": int(port)}
    return None


def tmux_pane(target: str, cwd: Path) -> dict[str, Any] | None:
    if not re.fullmatch(r"%[0-9]+", str(target)):
        return None
    for pane in tmux_panes():
        if pane["target"] == target and pane["cwd"] == str(cwd):
            return pane
    return None


def tmux_send_keys(target: str, *keys: str) -> bool:
    if not re.fullmatch(r"%[0-9]+", str(target)) or not keys:
        return False
    executable = shutil.which("tmux") or "/usr/bin/tmux"
    try:
        result = subprocess.run(
            [executable, "send-keys", "-t", target, *keys],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def update_dev(dev_id: str, **values: Any) -> None:
    if not values:
        return
    assignments = ", ".join(f"{key}=?" for key in values)
    with db() as connection:
        connection.execute(f"UPDATE dev_sessions SET {assignments} WHERE id=?", (*values.values(), dev_id))


def append_dev_event(dev_id: str, stream: str, text: str) -> None:
    row = dev_row(dev_id)
    if not row:
        return
    safe = redact(str(text))
    with open(row["log_path"], "a", encoding="utf-8", buffering=1) as log:
        try:
            os.chmod(row["log_path"], 0o600)
        except OSError:
            pass
        log.write(f"[{now()}] [{stream}] {safe}\n")
    with db() as connection:
        connection.execute(
            "INSERT INTO dev_events(dev_id,created_at,stream,text) VALUES (?,?,?,?)",
            (dev_id, now(), stream, safe),
        )
        # ponytail: 2000-event recent-history cap; add rotated archival logs only if longer retention matters.
        connection.execute(
            "DELETE FROM dev_events WHERE dev_id=? AND id NOT IN (SELECT id FROM dev_events WHERE dev_id=? ORDER BY id DESC LIMIT ?)",
            (dev_id, dev_id, DEV_HISTORY_LIMIT),
        )


def dev_events_since(dev_id: str, after_id: int = 0, limit: int = 100) -> list[dict[str, Any]]:
    sync_adopted_dev_logs(dev_id)
    with db() as connection:
        rows = connection.execute(
            "SELECT id,created_at,stream,text FROM dev_events WHERE dev_id=? AND id>? ORDER BY id LIMIT ?",
            (dev_id, max(0, after_id), max(1, min(limit, 100))),
        ).fetchall()
    return [dict(row) for row in rows]


def sync_adopted_dev_logs(dev_id: str) -> None:
    row = dev_row(dev_id)
    if not row or row.get("owner") != DEV_ADOPTED or not row.get("tmux_target") or not row.get("log_path"):
        return
    executable = shutil.which("tmux") or "/usr/bin/tmux"
    try:
        result = subprocess.run(
            [executable, "capture-pane", "-p", "-J", "-t", row["tmux_target"], "-S", "-200"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return
    if result.returncode != 0:
        return
    lines = [line.rstrip("\r") for line in result.stdout.splitlines() if line.strip()]
    if not lines:
        return
    capture_hash = hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()
    if capture_hash == row.get("tmux_log_hash"):
        return
    with db() as connection:
        existing = connection.execute(
            "SELECT text FROM dev_events WHERE dev_id=? AND stream IN ('tmux', 'tmux-snapshot') ORDER BY id DESC LIMIT 200",
            (dev_id,),
        ).fetchall()
    previous = [item[0] for item in reversed(existing)]
    # ponytail: bounded pane-tail overlap; use tmux pipe-pane only if this loses log fidelity.
    overlap = 0
    for size in range(min(len(previous), len(lines)), 0, -1):
        if previous[-size:] == lines[:size]:
            overlap = size
            break
    for line in lines[overlap:]:
        append_dev_event(dev_id, "tmux-snapshot", line)
    update_dev(dev_id, tmux_log_hash=capture_hash)


def _dev_cursor(dev_id: str) -> int:
    with db() as connection:
        return int(connection.execute("SELECT COALESCE(MAX(id),0) FROM dev_events WHERE dev_id=?", (dev_id,)).fetchone()[0])


def dev_for_task(task: dict[str, Any]) -> dict[str, Any]:
    try:
        config = dev_config(task)
        project_path, cwd = dev_workspace(task)
    except (KeyError, ValueError) as error:
        return {"supported": False, "status": "unavailable", "error": str(error)}
    dev_id = dev_id_for(cwd)
    row = dev_row_for_cwd(cwd)
    if row and row["project_id"] != task["project_id"]:
        return {"supported": False, "status": "unavailable", "error": "Dev workspace is already owned by another project"}
    record = row or {
        "id": dev_id,
        "project_id": task["project_id"],
        "project_path": str(project_path),
        "worktree": str(cwd) if cwd != project_path else None,
        "cwd": str(cwd),
        "command": config["command"],
        "runtime": config["runtime"],
        "port": config["port"],
        "preview_port": config["preview_port"],
        "status": "stopped",
        "started_at": None,
        "finished_at": None,
        "exit_code": None,
        "log_path": None,
        "error": None,
        "owner": DEV_OWNED,
        "tmux_target": None,
    }
    preview_port = int(record["preview_port"])
    host = DEV_PREVIEW_HOST.strip()
    if not re.fullmatch(r"[A-Za-z0-9.-]{1,253}", host):
        host = "127.0.0.1"
    return {
        "supported": True,
        "id": record["id"],
        "status": record["status"],
        "running": record["status"] in {"configuring", "starting", "launching", "running"},
        "project_id": record["project_id"],
        "cwd": record["cwd"],
        "worktree": record["worktree"],
        "command": record["command"],
        "runtime": record["runtime"],
        "port": int(record["port"]),
        "preview_port": preview_port,
        "preview_url": f"https://{host}:{preview_port}" if row else None,
        "started_at": record["started_at"],
        "finished_at": record["finished_at"],
        "exit_code": record["exit_code"],
        "error": record["error"],
        "owner": record.get("owner", DEV_OWNED),
        "tmux_target": record.get("tmux_target"),
        "cursor": _dev_cursor(record["id"]) if row else 0,
    }


def dev_logs(task_id: str, after: int = 0, limit: int = 500) -> dict[str, Any]:
    task = get_task(task_id)
    dev = dev_for_task(task)
    if not dev["supported"] or not dev.get("id") or not dev.get("preview_url"):
        return {"dev": dev, "logs": [], "cursor": 0}
    sync_adopted_dev_logs(dev["id"])
    dev["cursor"] = _dev_cursor(dev["id"])
    if after:
        logs = dev_events_since(dev["id"], after, min(limit, 100))
    else:
        with db() as connection:
            rows = connection.execute(
                "SELECT id,created_at,stream,text FROM dev_events WHERE dev_id=? ORDER BY id DESC LIMIT ?",
                (dev["id"], max(1, min(limit, DEV_HISTORY_LIMIT))),
            ).fetchall()
        logs = [dict(row) for row in reversed(rows)]
    return {"dev": dev, "logs": logs, "cursor": dev["cursor"]}



def get_task(task_id: str) -> dict[str, Any]:
    reconcile_if_stale()
    with db() as connection:
        row = connection.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if not row:
        raise ValueError(f"Unknown task: {task_id}")
    return dict(row)


def get_project(project_id: str) -> dict[str, Any]:
    with db() as connection:
        row = connection.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
    if not row:
        raise ValueError(f"Unknown project: {project_id}")
    return dict(row)


def list_projects() -> list[dict[str, Any]]:
    init_db()
    with db() as connection:
        rows = connection.execute("SELECT * FROM projects ORDER BY name").fetchall()
    return [dict(row) for row in rows]


def register_project(project_id: str, path: str, name: str | None = None) -> dict[str, Any]:
    init_db()
    project_path = Path(path).expanduser().resolve()
    if not project_path.is_dir() or not (project_path / ".git").exists():
        raise ValueError("Project path must be an existing Git working tree")
    top = git_output(["git", "-C", str(project_path), "rev-parse", "--show-toplevel"])
    if Path(top).resolve() != project_path:
        raise ValueError("Project path is not the Git worktree root")
    branch = git_output(["git", "-C", str(project_path), "branch", "--show-current"]) or None
    with db() as connection:
        connection.execute(
            """
            INSERT INTO projects(id, name, path, default_branch, created_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET name=excluded.name, path=excluded.path, default_branch=excluded.default_branch
            """,
            (project_id, name or project_id, str(project_path), branch, now()),
        )
    return get_project(project_id)


def slug(value: str) -> str:
    value = re.sub(r"[^a-zA-Z0-9]+", "-", value.lower()).strip("-")
    return (value or "task")[:40]


def agent_executable(agent: str) -> str | None:
    candidates: dict[str, list[Path]] = {
        "codex": [Path(shutil.which("codex") or ""), Path.home() / ".local" / "bin" / "codex"],
        "agy": [Path(shutil.which("agy") or ""), Path.home() / ".local" / "bin" / "agy"],
        "cmd": [Path(shutil.which("cmd") or ""), V24_BIN / "cmd", V24_BIN / "cmdc"],
        "claude": [Path(shutil.which("claude") or ""), Path.home() / ".local" / "bin" / "claude"],
    }
    for candidate in candidates.get(agent, []):
        if str(candidate) and candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def agent_environment(agent: str) -> dict[str, str]:
    environment = os.environ.copy()
    if agent == "cmd" and V24_BIN.is_dir():
        environment["PATH"] = f"{V24_BIN}:{environment.get('PATH', '')}"
    return environment


def validate_agent(agent: str) -> None:
    if agent not in {"codex", "agy", "cmd", "claude"}:
        raise ValueError("Agent must be one of: codex, agy, cmd, claude")
    if not agent_executable(agent):
        raise ValueError(f"Agent executable unavailable: {agent}")


def codex_config_value(key: str) -> str | None:
    try:
        value = tomllib.loads(CODEX_CONFIG_PATH.read_text(encoding="utf-8")).get(key)
    except (OSError, tomllib.TOMLDecodeError):
        return None
    return value if isinstance(value, str) else None


def normalize_reasoning_effort(value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("Reasoning effort must be text")
    value = value.strip().lower()
    if value not in CODEX_REASONING_EFFORTS:
        raise ValueError("Reasoning effort must be one of: none, minimal, low, medium, high, xhigh, max, ultra")
    return value


def normalize_agent_effort(agent: str, value: str | None) -> str | None:
    if value is None:
        return None
    if agent == "codex":
        return normalize_reasoning_effort(value)
    levels = {"low", "medium", "high", "xhigh", "max"}
    if agent == "cmd":
        levels.add("off")
    if agent not in {"claude", "cmd"} or not isinstance(value, str) or value not in levels:
        raise ValueError("This agent does not support that reasoning effort")
    return value


def normalize_service_tier(value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("Service tier must be text")
    value = value.strip().lower()
    if value == "priority":
        value = "fast"
    if value not in CODEX_SERVICE_TIERS:
        raise ValueError("Service tier must be auto, default, or fast")
    return value


def _git_at(project_path: Path, *args: str, timeout: int = 30) -> str:
    """Run a git command, returning stdout when it succeeds and "" otherwise."""
    try:
        result = subprocess.run(
            ["git", "-C", str(project_path), *args],
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"},
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def validate_branch_name(branch: str) -> str:
    if not isinstance(branch, str):
        raise ValueError("Branch must be text")
    cleaned = branch.strip()
    if (
        not cleaned
        or len(cleaned) > 200
        or cleaned.startswith("-")
        or cleaned.startswith("refs/")
        or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in cleaned)
    ):
        raise ValueError("Invalid branch name")
    try:
        result = subprocess.run(
            ["git", "check-ref-format", "--branch", cleaned],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ValueError("Could not validate branch name") from error
    if result.returncode != 0:
        raise ValueError("Invalid branch name")
    return cleaned


def is_git_repo(project_path: Path) -> bool:
    return project_path.is_dir() and (project_path / ".git").exists()


def fast_default_branch(project_path: Path, project: dict[str, Any]) -> str:
    """Resolve the repository's default branch using only local Git state."""
    candidates: list[str] = []
    remote_head = _git_at(project_path, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD")
    if remote_head.startswith("origin/"):
        candidates.append(remote_head[len("origin/"):])
    candidates.extend(["main", "master", (project.get("default_branch") or "").strip()])
    for candidate in candidates:
        if candidate and any(
            _git_at(project_path, "rev-parse", "--verify", "--quiet", ref)
            for ref in (f"refs/heads/{candidate}", f"refs/remotes/origin/{candidate}")
        ):
            return candidate
    return _git_at(project_path, "branch", "--show-current")


def git_worktrees_by_branch(project_path: Path) -> tuple[str, dict[str, Path]]:
    """Return (main_checkout_branch, {branch_name: resolved_worktree_path})."""
    main_path = project_path.expanduser().resolve()
    raw = _git_at(project_path, "worktree", "list", "--porcelain", timeout=15)
    wt_map: dict[str, Path] = {}
    main_branch = ""
    current_wt: Path | None = None
    for line in raw.splitlines():
        if line.startswith("worktree "):
            try:
                current_wt = Path(line[len("worktree "):]).expanduser().resolve()
            except OSError:
                current_wt = None
        elif line.startswith("branch refs/heads/") and current_wt is not None:
            branch_name = line[len("branch refs/heads/"):]
            if branch_name:
                wt_map.setdefault(branch_name, current_wt)
                if current_wt == main_path:
                    main_branch = branch_name
        elif not line.strip():
            current_wt = None
    if not main_branch:
        main_branch = _git_at(project_path, "branch", "--show-current")
    return main_branch, wt_map


def list_project_branches(project: dict[str, Any]) -> dict[str, Any]:
    """Return local-only branch metadata for a project's New Conversation selector."""
    project_path = Path(project["path"]).expanduser().resolve()
    if not is_git_repo(project_path):
        return {
            "project_id": project["id"],
            "is_git": False,
            "default_branch": None,
            "current_branch": None,
            "branches": [],
        }

    def_branch = fast_default_branch(project_path, project) or None
    current_branch, wt_map = git_worktrees_by_branch(project_path)
    current_branch = current_branch or None

    local_refs = _git_at(
        project_path,
        "for-each-ref",
        "--sort=-committerdate",
        "--format=%(refname)",
        "refs/heads",
        timeout=15,
    )
    remote_refs = _git_at(
        project_path,
        "for-each-ref",
        "--sort=-committerdate",
        "--format=%(refname)",
        "refs/remotes/origin",
        timeout=15,
    )

    merged: dict[str, dict[str, Any]] = {}
    for line in local_refs.splitlines():
        if not line.startswith("refs/heads/"):
            continue
        name = line[len("refs/heads/"):]
        if not name:
            continue
        merged[name] = {
            "name": name,
            "local": True,
            "remote": False,
        }

    for line in remote_refs.splitlines():
        if not line.startswith("refs/remotes/origin/"):
            continue
        name = line[len("refs/remotes/origin/"):]
        if not name or name == "HEAD":
            continue
        if name in merged:
            merged[name]["remote"] = True
        else:
            merged[name] = {
                "name": name,
                "local": False,
                "remote": True,
            }

    for fallback in (current_branch, def_branch):
        if fallback and fallback not in merged:
            merged[fallback] = {
                "name": fallback,
                "local": True,
                "remote": False,
            }

    common_dev_names = {"dev", "develop", "staging", "next"}
    entries: list[dict[str, Any]] = []
    for name, info in merged.items():
        generated = name.startswith(("agent/", "hub-ws/", "worktree-"))
        is_def = name == def_branch
        is_cur = name == current_branch
        wt_path = wt_map.get(name)
        entries.append(
            {
                "name": name,
                "local": info["local"],
                "remote": info["remote"],
                "is_default": is_def,
                "is_current": is_cur,
                "checked_out_at": str(wt_path) if wt_path else None,
                "generated": generated,
            }
        )

    bucket0: list[dict[str, Any]] = []
    bucket1: list[dict[str, Any]] = []
    bucket2: list[dict[str, Any]] = []
    bucket3: list[dict[str, Any]] = []
    for entry in entries:
        if entry["generated"]:
            bucket3.append(entry)
        elif entry["is_default"]:
            bucket2.append(entry)
        elif entry["is_current"] or entry["name"].lower() in common_dev_names:
            bucket0.append(entry)
        else:
            bucket1.append(entry)

    # Keep the currently checked-out non-default branch at the very top of bucket0.
    bucket0.sort(key=lambda item: (0 if item["is_current"] else 1))
    human = (bucket0 + bucket1 + bucket2)[:200]
    ordered = human + bucket3[:50]
    return {
        "project_id": project["id"],
        "is_git": True,
        "default_branch": def_branch,
        "current_branch": current_branch,
        "branches": ordered,
    }


def prepare_direct_branch_workspace(
    project: dict[str, Any],
    branch_mode: str,
    branch: str | None,
) -> tuple[str | None, str, str | None]:
    """Ensure the selected named branch is ready for a direct conversation."""
    project_path = Path(project["path"]).expanduser().resolve()
    if not is_git_repo(project_path):
        raise ValueError("Branch selection requires a Git repository")

    if branch_mode == "default":
        if isinstance(branch, str) and branch.strip():
            target_branch = validate_branch_name(branch)
        else:
            target_branch = fast_default_branch(project_path, project) or default_branch(project_path, project)
        if not target_branch:
            raise ValueError("Could not determine the repository's default branch")
    elif branch_mode == "custom":
        if not isinstance(branch, str) or not branch.strip():
            raise ValueError("Choose a branch before starting the conversation")
        target_branch = validate_branch_name(branch)
    else:
        raise ValueError("branch_mode must be 'worktree', 'default', or 'custom'")

    with worktree_lock(project_path, timeout=2.0):
        has_local = bool(_git_at(project_path, "rev-parse", "--verify", "--quiet", f"refs/heads/{target_branch}"))
        has_remote = bool(_git_at(project_path, "rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{target_branch}"))
        if not has_local and not has_remote:
            raise ValueError(f"Branch '{target_branch}' does not exist in {project['name']}")

        current_branch, wt_map = git_worktrees_by_branch(project_path)
        if current_branch == target_branch:
            base_sha = git_output(["git", "-C", str(project_path), "rev-parse", "HEAD"]) or None
            return None, target_branch, base_sha

        existing_wt = wt_map.get(target_branch)
        if existing_wt is not None:
            wt_resolved = existing_wt.resolve()
            if wt_resolved != project_path and wt_resolved.is_dir():
                if worktree_lifecycle:
                    reason = worktree_lifecycle.admission_block(str(wt_resolved), resume=False)
                    if reason:
                        raise ValueError(
                            f"Branch '{target_branch}' is checked out in a worktree that is unavailable ({reason}). Choose New worktree instead."
                        )
                base_sha = git_output(["git", "-C", str(wt_resolved), "rev-parse", "HEAD"]) or None
                return str(wt_resolved), target_branch, base_sha

        with db() as connection:
            active = connection.execute(
                "SELECT id, branch FROM tasks "
                "WHERE project_id = ? AND worktree IS NULL AND status IN ('queued', 'running', 'waiting') "
                "LIMIT 1",
                (project["id"],),
            ).fetchone()
        if active:
            raise ValueError(
                f"Cannot switch {project['name']} to '{target_branch}' while another conversation is active in the main workspace. Choose New worktree or wait for it to finish."
            )

        dirty = _git_at(project_path, "status", "--porcelain", "--untracked-files=no")
        if dirty:
            raise ValueError(
                f"Cannot switch {project['name']} to '{target_branch}' because the main workspace has uncommitted changes. Commit or stash them, or choose New worktree."
            )

        checkout_args = (
            ["git", "-C", str(project_path), "checkout", target_branch]
            if has_local
            else ["git", "-C", str(project_path), "checkout", "-b", target_branch, "--track", f"origin/{target_branch}"]
        )
        result = subprocess.run(
            checkout_args,
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"},
        )
        if result.returncode != 0:
            detail = redact(result.stderr.strip() or result.stdout.strip() or "git checkout failed")
            raise ValueError(f"Could not switch to branch '{target_branch}': {detail}")

        base_sha = git_output(["git", "-C", str(project_path), "rev-parse", "HEAD"]) or None
        return None, target_branch, base_sha


def default_branch(project_path: Path, project: dict[str, Any]) -> str:
    """Name of the repository's default branch, preferring the remote's HEAD."""
    candidates: list[str] = []
    remote_head = _git_at(project_path, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD")
    if remote_head.startswith("origin/"):
        candidates.append(remote_head[len("origin/"):])
    elif _git_at(project_path, "remote", "get-url", "origin"):
        symref = _git_at(project_path, "ls-remote", "--symref", "origin", "HEAD", timeout=60)
        for line in symref.splitlines():
            if line.startswith("ref: "):
                ref = line[len("ref: "):].split("\t")[0]
                if ref.startswith("refs/heads/"):
                    candidates.append(ref[len("refs/heads/"):])
                break
    candidates.extend([(project.get("default_branch") or "").strip(), "main", "master"])
    for candidate in candidates:
        if candidate and any(
            _git_at(project_path, "rev-parse", "--verify", "--quiet", ref)
            for ref in (f"refs/heads/{candidate}", f"refs/remotes/origin/{candidate}")
        ):
            return candidate
    return ""


def base_ref(project_path: Path, project: dict[str, Any]) -> str:
    """Newest of the local default branch and its remote-tracking ref, else HEAD."""
    _git_at(project_path, "fetch", "--prune", "--quiet", "origin", timeout=60)
    branch = default_branch(project_path, project)
    if branch:
        refs = [
            ref
            for ref in (f"refs/remotes/origin/{branch}", f"refs/heads/{branch}")
            if _git_at(project_path, "rev-parse", "--verify", "--quiet", ref)
        ]
        if refs:
            def committed_at(ref: str) -> int:
                value = _git_at(project_path, "log", "-1", "--format=%ct", ref)
                return int(value) if value.isdigit() else 0

            return max(refs, key=committed_at)
    return "HEAD"


def make_worktree(task_id: str, project: dict[str, Any], agent: str, prompt: str) -> tuple[str, str]:
    project_path = Path(project["path"])
    branch = f"agent/{agent}/task-{task_id[-8:]}"
    worktree = WORKTREE_ROOT / project["id"] / task_id
    worktree.parent.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        ["git", "-C", str(project_path), "worktree", "add", "-b", branch, str(worktree), base_ref(project_path, project)],
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if result.returncode != 0:
        raise RuntimeError(redact(result.stderr.strip() or result.stdout.strip() or "git worktree add failed"))

    for link_name in ["node_modules", ".env.local", ".env", ".codegraph", ".hub"]:
        target = project_path / link_name
        dest = worktree / link_name
        if target.exists() and not dest.exists():
            try:
                dest.symlink_to(target)
            except OSError:
                pass

    return branch, str(worktree)


def create_task(
    project_id: str,
    agent: str,
    prompt: str,
    read_only: bool = True,
    model: str | None = None,
    permission_mode: str | None = None,
    reasoning_effort: str | None = None,
    service_tier: str | None = None,
    create_worktree: bool = False,
    branch_mode: str | None = None,
    branch: str | None = None,
) -> dict[str, Any]:
    init_db()
    project = get_project(project_id)
    validate_agent(agent)
    if branch_mode is not None and branch_mode not in {"worktree", "default", "custom"}:
        raise ValueError("branch_mode must be 'worktree', 'default', or 'custom'")
    if agent == "codex":
        reasoning_effort = normalize_reasoning_effort(reasoning_effort or codex_config_value("model_reasoning_effort"))
        if service_tier is None:
            configured_tier = codex_config_value("service_tier")
            try:
                if configured_tier and configured_tier.strip().lower() in CODEX_SERVICE_TIER_ALIASES:
                    service_tier = None
                else:
                    service_tier = normalize_service_tier(configured_tier)
            except ValueError:
                # Native Codex may add tiers before the Hub understands them;
                # leave the native config in charge rather than rejecting a task.
                service_tier = None
        else:
            service_tier = normalize_service_tier(service_tier)
    else:
        reasoning_effort = normalize_agent_effort(agent, reasoning_effort)
        service_tier = None
    prompt = prompt.strip()
    if not prompt:
        raise ValueError("Prompt cannot be empty")
    if len(prompt) > 32_000:
        raise ValueError("Prompt is too long")
    requested_permission = permission_mode or "default"
    allowed_permissions = {"default", "read-only", "workspace-write", "plan", "accept-edits", "auto-accept", CODEX_YOLO_PERMISSION}
    if requested_permission not in allowed_permissions:
        raise ValueError(f"Unsupported permission mode: {requested_permission}")
    if requested_permission == CODEX_YOLO_PERMISSION and read_only:
        raise ValueError("YOLO mode requires writing access")
    if read_only or requested_permission in {"read-only", "plan"}:
        permission = "read-only" if agent == "codex" else "plan"
        read_only = True
    else:
        if requested_permission == CODEX_YOLO_PERMISSION:
            if agent not in {"codex", "agy", "cmd", "claude"}:
                raise ValueError(f"Permission mode {requested_permission} does not match agent {agent}")
            permission = CODEX_YOLO_PERMISSION
        else:
            permission = (CODEX_YOLO_PERMISSION if agent in {"codex", "cmd"} and requested_permission == "default"
                          else {"codex": "workspace-write", "agy": "accept-edits", "cmd": "auto-accept", "claude": "accept-edits"}[agent])
        if requested_permission not in {"default", permission}:
            raise ValueError(f"Permission mode {requested_permission} does not match agent {agent}")

    initial_worktree: str | None = None
    initial_branch: str | None = None
    initial_base_sha: str | None = None
    should_make_worktree = bool(create_worktree and not read_only) if branch_mode is None else False
    if branch_mode == "worktree":
        if not is_git_repo(Path(project["path"]).expanduser().resolve()):
            raise ValueError("Branch selection requires a Git repository")
        should_make_worktree = True
    elif branch_mode in {"default", "custom"}:
        initial_worktree, initial_branch, initial_base_sha = prepare_direct_branch_workspace(
            project, branch_mode, branch
        )

    task_id = f"task-{dt.datetime.now(dt.timezone.utc):%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:8]}"
    log_path = LOG_DIR / f"{task_id}.log"
    task = {
        "id": task_id,
        "project_id": project_id,
        "project_path": project["path"],
        "agent": agent,
        "native_session_id": None,
        "prompt": redact(prompt),
        "created_at": now(),
        "started_at": None,
        "finished_at": None,
        "status": "queued",
        "pid": None,
        "worker_pid": None,
        "worker_unit": None,
        "exit_code": None,
        "branch": initial_branch,
        "worktree": initial_worktree,
        "log_path": str(log_path),
        "base_commit_sha": initial_base_sha,
        "commit_sha": None,
        "pr_url": None,
        "read_only": int(read_only),
        "model": model,
        "reasoning_effort": reasoning_effort,
        "service_tier": service_tier,
        "permission_mode": permission,
        "error": None,
        "archived_at": None,
    }
    with db() as connection:
        connection.execute(
            """
            INSERT INTO tasks(id, project_id, project_path, agent, native_session_id, prompt, created_at, started_at, finished_at, status, pid, worker_pid, worker_unit, exit_code, branch, worktree, log_path, base_commit_sha, commit_sha, pr_url, read_only, model, reasoning_effort, service_tier, permission_mode, error, archived_at)
            VALUES (:id, :project_id, :project_path, :agent, :native_session_id, :prompt, :created_at, :started_at, :finished_at, :status, :pid, :worker_pid, :worker_unit, :exit_code, :branch, :worktree, :log_path, :base_commit_sha, :commit_sha, :pr_url, :read_only, :model, :reasoning_effort, :service_tier, :permission_mode, :error, :archived_at)
            """,
            task,
        )
        connection.execute("INSERT INTO events(task_id, created_at, stream, text) VALUES (?, ?, ?, ?)", (task_id, now(), "input", redact(prompt)))
    try:
        if should_make_worktree:
            target_worktree = WORKTREE_ROOT / project["id"] / task_id
            with worktree_lifecycle_lock(target_worktree, lock_dir=SESSION_LOCK_DIR, timeout=30.0):
                branch, worktree = make_worktree(task_id, project, agent, prompt)
                base_commit_sha = git_output(["git", "-C", worktree, "rev-parse", "HEAD"])
                with db() as connection:
                    connection.execute("UPDATE tasks SET branch = ?, worktree = ?, base_commit_sha = ? WHERE id = ?", (branch, worktree, base_commit_sha or None, task_id))
                if worktree_lifecycle:
                    worktree_lifecycle.register_worktree(task_id, project["id"], worktree, base_commit=base_commit_sha or None)
        start_process(task_id, resume=False, prompt=prompt)
    except Exception as error:
        message = redact(str(error))
        update_task(task_id, status="failed", finished_at=now(), error=message)
        append_event(task_id, "system", f"Task failed to launch: {message}")
    return get_task(task_id)


# --- Concurrency, Claims & Memory Layer ---

def claim_files(
    project_id: str,
    task_id: str,
    files: list[str],
    claim_type: str = "exclusive",
    intent: str | None = None,
    ttl_seconds: int = 1800,
) -> list[str]:
    """Register or refresh file claims for a task within a project."""
    init_db()
    if not files:
        return []
    valid_type = "exclusive" if claim_type not in {"exclusive", "shared"} else claim_type
    current_time = dt.datetime.now(dt.timezone.utc)
    expires_time = current_time + dt.timedelta(seconds=max(60, ttl_seconds))
    updated_str = current_time.strftime("%Y-%m-%dT%H:%M:%SZ")
    expires_str = expires_time.strftime("%Y-%m-%dT%H:%M:%SZ")
    claimed = []
    with db() as connection:
        for file_path in files:
            clean_path = str(Path(file_path).as_posix()).strip("/ ")
            if not clean_path or ".." in clean_path.split("/"):
                continue
            connection.execute(
                """
                INSERT INTO file_claims(project_id, task_id, file_path, claim_type, intent, updated_at, expires_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(project_id, file_path, task_id) DO UPDATE SET
                    claim_type=excluded.claim_type,
                    intent=COALESCE(excluded.intent, file_claims.intent),
                    updated_at=excluded.updated_at,
                    expires_at=excluded.expires_at
                """,
                (project_id, task_id, clean_path, valid_type, intent, updated_str, expires_str),
            )
            claimed.append(clean_path)
    return claimed


def release_claims(task_id: str, files: list[str] | None = None) -> int:
    """Release active file claims held by a task."""
    init_db()
    with db() as connection:
        if files:
            clean_files = [str(Path(f).as_posix()).strip("/ ") for f in files]
            if not clean_files:
                return 0
            placeholders = ",".join("?" for _ in clean_files)
            return connection.execute(
                f"DELETE FROM file_claims WHERE task_id = ? AND file_path IN ({placeholders})",
                (task_id, *clean_files),
            ).rowcount
        return connection.execute("DELETE FROM file_claims WHERE task_id = ?", (task_id,)).rowcount


def prune_expired_claims() -> int:
    """Remove expired file claims across all projects."""
    init_db()
    now_str = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with db() as connection:
        return connection.execute("DELETE FROM file_claims WHERE expires_at < ?", (now_str,)).rowcount


def get_active_claims(project_id: str, exclude_task_id: str | None = None) -> list[dict[str, Any]]:
    """Return all unexpired file claims in a project, optionally excluding a specific task."""
    init_db()
    prune_expired_claims()
    now_str = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    query = """
        SELECT fc.*, t.agent, t.prompt, t.status, t.worktree
        FROM file_claims fc
        LEFT JOIN tasks t ON fc.task_id = t.id
        WHERE fc.project_id = ? AND fc.expires_at >= ?
    """
    params = [project_id, now_str]
    if exclude_task_id:
        query += " AND fc.task_id != ?"
        params.append(exclude_task_id)
    query += " ORDER BY fc.updated_at DESC"
    with db() as connection:
        rows = connection.execute(query, params).fetchall()
    return [dict(row) for row in rows]


def get_task_claims(task_id: str) -> list[dict[str, Any]]:
    """Return all unexpired file claims held by a specific task."""
    init_db()
    now_str = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with db() as connection:
        rows = connection.execute(
            "SELECT * FROM file_claims WHERE task_id = ? AND expires_at >= ? ORDER BY updated_at DESC",
            (task_id, now_str),
        ).fetchall()
    return [dict(row) for row in rows]


def check_claim_conflicts(project_id: str, task_id: str, files: list[str]) -> list[dict[str, Any]]:
    """Check if any of the given files are claimed by an active sibling task."""
    if not files:
        return []
    active = get_active_claims(project_id, exclude_task_id=task_id)
    file_set = {str(Path(f).as_posix()).strip("/ ") for f in files}
    conflicts = []
    for claim in active:
        if claim["file_path"] in file_set:
            conflicts.append(claim)
    return conflicts


def sync_task_file_claims(task_id: str) -> list[str]:
    """Scan the task's worktree for modified/untracked files and auto-register claims."""
    try:
        task = get_task(task_id)
    except Exception:
        return []
    cwd = task_cwd(task)
    if not (cwd / ".git").exists() and not (cwd / ".git").is_file():
        return []
    try:
        res = subprocess.run(
            ["git", "-C", str(cwd), "status", "--porcelain"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if res.returncode != 0 or not res.stdout:
        return []
    modified_files = []
    for line in res.stdout.splitlines():
        line = line.strip()
        if len(line) < 3:
            continue
        path_part = line[2:].strip()
        if " -> " in path_part:
            path_part = path_part.split(" -> ")[1].strip()
        clean_path = str(Path(path_part).as_posix()).strip("/ ")
        if clean_path:
            modified_files.append(clean_path)
    if modified_files and task.get("project_id"):
        intent = (task.get("prompt") or "").splitlines()[0][:100]
        return claim_files(task["project_id"], task_id, modified_files, claim_type="exclusive", intent=intent)
    return []


def add_project_memory(
    project_id: str,
    category: str,
    content: str,
    key: str | None = None,
    source_task_id: str | None = None,
) -> dict[str, Any]:
    """Record a persistent project memory (convention, architecture, gotcha, checkpoint, decision)."""
    init_db()
    valid_categories = {"convention", "architecture", "gotcha", "checkpoint", "decision"}
    cat = category.strip().lower()
    if cat not in valid_categories:
        cat = "convention"
    current_time = now()
    content_clean = redact(content.strip())
    key_clean = key.strip() if key else None
    with db() as connection:
        cursor = connection.execute(
            """
            INSERT INTO project_memories(project_id, category, key, content, source_task_id, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (project_id, cat, key_clean, content_clean, source_task_id, current_time, current_time),
        )
        memory_id = cursor.lastrowid
        row = connection.execute("SELECT * FROM project_memories WHERE id = ?", (memory_id,)).fetchone()
    return dict(row)


def list_project_memories(project_id: str, category: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
    """List stored project memories."""
    init_db()
    query = "SELECT * FROM project_memories WHERE project_id = ?"
    params = [project_id]
    if category:
        query += " AND category = ?"
        params.append(category.strip().lower())
    query += " ORDER BY updated_at DESC LIMIT ?"
    params.append(max(1, limit))
    with db() as connection:
        rows = connection.execute(query, params).fetchall()
    return [dict(row) for row in rows]


def search_project_memories(project_id: str, query: str, limit: int = 10) -> list[dict[str, Any]]:
    """Search project memories by keyword matching."""
    init_db()
    clean_q = query.strip()
    if not clean_q:
        return list_project_memories(project_id, limit=limit)
    pattern = f"%{clean_q}%"
    with db() as connection:
        rows = connection.execute(
            """
            SELECT * FROM project_memories
            WHERE project_id = ? AND (key LIKE ? OR content LIKE ?)
            ORDER BY updated_at DESC LIMIT ?
            """,
            (project_id, pattern, pattern, max(1, limit)),
        ).fetchall()
    return [dict(row) for row in rows]


def project_for_cwd(cwd: Path) -> dict[str, Any] | None:
    """Discover which project corresponds to the given working directory."""
    init_db()
    target = cwd.expanduser().resolve()
    # 1. Check if inside worktree root: WORKTREE_ROOT / <project_id> / <task_id>
    try:
        rel = target.relative_to(WORKTREE_ROOT.resolve())
        project_id = rel.parts[0]
        try:
            return get_project(project_id)
        except ValueError:
            pass
    except ValueError:
        pass

    # 2. Check if inside any registered project path
    with db() as connection:
        projects = [dict(r) for r in connection.execute("SELECT * FROM projects").fetchall()]
    for p in projects:
        p_path = Path(p["path"]).resolve()
        try:
            target.relative_to(p_path)
            return p
        except ValueError:
            continue

    # 3. Check git top-level
    try:
        top = git_output(["git", "-C", str(target), "rev-parse", "--show-toplevel"])
        if top:
            top_path = Path(top).resolve()
            for p in projects:
                if Path(p["path"]).resolve() == top_path:
                    return p
    except Exception:
        pass
    return None


def project_radar_data(project_id: str, current_task_id: str | None = None) -> dict[str, Any]:
    """Collate real-time sibling status, file claims, recent completions, and memories."""
    init_db()
    prune_expired_claims()
    try:
        project = get_project(project_id)
    except ValueError:
        project = {"id": project_id, "name": project_id}

    with db() as connection:
        query = """
            SELECT id, agent, prompt, status, branch, worktree, created_at, started_at
            FROM tasks
            WHERE project_id = ? AND status IN ('running', 'waiting', 'queued') AND archived_at IS NULL
        """
        params = [project_id]
        if current_task_id:
            query += " AND id != ?"
            params.append(current_task_id)
        query += " ORDER BY created_at DESC LIMIT 5"
        sibling_rows = [dict(r) for r in connection.execute(query, params).fetchall()]

        cutoff = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")
        recent_query = """
            SELECT id, agent, prompt, finished_at, commit_sha
            FROM tasks
            WHERE project_id = ? AND status = 'finished' AND finished_at >= ?
        """
        recent_params = [project_id, cutoff]
        if current_task_id:
            recent_query += " AND id != ?"
            recent_params.append(current_task_id)
        recent_query += " ORDER BY finished_at DESC LIMIT 3"
        recent_rows = [dict(r) for r in connection.execute(recent_query, recent_params).fetchall()]

    claims = get_active_claims(project_id, exclude_task_id=current_task_id)

    claims_by_task: dict[str, list[str]] = {}
    for c in claims:
        claims_by_task.setdefault(c["task_id"], []).append(c["file_path"])

    for s in sibling_rows:
        s["claims"] = claims_by_task.get(s["id"], [])
        s["intent"] = (s.get("prompt") or "").splitlines()[0][:120]

    memories = list_project_memories(project_id, limit=5)

    return {
        "project": project,
        "active_siblings": sibling_rows,
        "claims": claims,
        "recent_completions": recent_rows,
        "memories": memories,
    }


def project_radar(project_id: str, current_task_id: str | None = None) -> str:
    """Format an ambient markdown radar block for injection into agent prompt."""
    data = project_radar_data(project_id, current_task_id=current_task_id)
    siblings = data["active_siblings"]
    claims = data["claims"]
    recent = data["recent_completions"]
    memories = data["memories"]

    if not siblings and not claims and not recent and not memories:
        return ""

    lines = [
        "<PROJECT_RADAR>",
        f"Project: {data['project'].get('name', project_id)} ({project_id})",
    ]

    if siblings:
        lines.append("\n[Active Sibling Agents in this Project]")
        for s in siblings:
            wt_label = s.get("worktree") or "main workspace"
            claims_str = f" · Claimed: {', '.join(s['claims'])}" if s.get("claims") else ""
            lines.append(f"- Task: {s['id']} [{s['agent']}] ({s['status']}) at {wt_label}")
            lines.append(f"  Goal: {s['intent']}{claims_str}")

    if claims and not siblings:
        lines.append("\n[Active File Claims in this Project]")
        for c in claims[:10]:
            lines.append(f"- {c['file_path']} ({c['claim_type']}) by {c['task_id']}")

    if recent:
        lines.append("\n[Recent Completed Work (Last 24h)]")
        for r in recent:
            goal = (r.get("prompt") or "").splitlines()[0][:100]
            lines.append(f"- {r['id']} [{r['agent']}]: {goal}")

    if memories:
        lines.append("\n[Shared Project Memories & Gotchas]")
        for m in memories:
            key_part = f" ({m['key']})" if m.get("key") else ""
            lines.append(f"- [{m['category']}]{key_part}: {m['content'][:200]}")

    lines.append("</PROJECT_RADAR>")
    return "\n".join(lines)


def task_cwd(task: dict[str, Any]) -> Path:
    return Path(task["worktree"] or task["project_path"])


def command_for(task: dict[str, Any], prompt: str, resume: bool) -> list[str]:
    agent = task["agent"]
    executable = agent_executable(agent)
    if not executable:
        raise RuntimeError(f"Agent executable unavailable: {agent}")
    radar = project_radar(task["project_id"], current_task_id=task.get("id")) if task.get("project_id") else ""
    agent_prompt = f"{radar}\n\n{prompt}" if radar else prompt
    permission = task["permission_mode"]
    if agent == "codex":
        # The MCP server is gated on Hub env, so a raw Codex session would get an
        # empty tool list even if it inherited these flags. It is registered per run
        # rather than globally so no raw session pays its startup cost.
        agent_prompt = (
            "Agent Hub tools: ask with hub_ask_user_question instead of a native question tool, "
            "call hub_mark_done once when the work is genuinely finished, and use hub_spawn_agent, "
            "hub_agent_status, hub_wait_agent, and hub_list_agents to coordinate child agents.\n\n"
        ) + agent_prompt
        if permission == CODEX_YOLO_PERMISSION:
            if resume:
                command = [executable, "exec", "resume", task["native_session_id"], "--json", CODEX_YOLO_FLAG, agent_prompt]
            else:
                command = [executable, "exec", "--json", CODEX_YOLO_FLAG, "-C", str(task_cwd(task)), "--skip-git-repo-check", agent_prompt]
        elif resume:
            sandbox = "read-only" if task["read_only"] else "workspace-write"
            command = [executable, "exec", "resume", task["native_session_id"], "--json", "-c", f"sandbox_mode=\"{sandbox}\"", agent_prompt]
        else:
            sandbox = "read-only" if task["read_only"] else "workspace-write"
            command = [executable, "exec", "--json", "--sandbox", sandbox, "-C", str(task_cwd(task)), "--skip-git-repo-check", agent_prompt]
        overrides = [
            "-c", f"mcp_servers.hub.command={json.dumps(sys.executable)}",
            "-c", f"mcp_servers.hub.args={json.dumps([str(HUB_MCP_SERVER)])}",
            "-c", f"mcp_servers.hub.env_vars={json.dumps(['AGENT_HUB_URL', 'AGENT_HUB_TASK', 'AGENT_HUB_SESSION'])}",
            "-c", "mcp_servers.hub.tool_timeout_sec=3700",
            "-c", 'mcp_servers.hub.default_tools_approval_mode="approve"',
            "-c", f"mcp_servers.hub.enabled_tools={json.dumps(list(HUB_MCP_TOOLS))}",
        ]
        if task.get("reasoning_effort"):
            overrides += ["-c", f'model_reasoning_effort="{normalize_reasoning_effort(task["reasoning_effort"])}"']
        if task.get("service_tier"):
            overrides += ["-c", f'service_tier="{normalize_service_tier(task["service_tier"])}"']
        if task.get("model"):
            overrides += ["-m", task["model"]]
        if overrides:
            command[1:1] = overrides
        return command
    if agent == "claude":
        command = [executable, "-p", agent_prompt, "--output-format", "stream-json", "--verbose"]
        if task.get("reasoning_effort"):
            command += ["--effort", normalize_agent_effort(agent, task["reasoning_effort"])]
        # The Hub question channel reaches Claude through an MCP server; name the two
        # tools so print mode never parks a permission prompt nobody can answer. The
        # PreToolUse hook blocks the native AskUserQuestion in Hub sessions so the model
        # can only ask through the Hub.
        command += ["--allowedTools", "mcp__hub-ask__hub_ask_user_question", "mcp__hub-ask__hub_mark_done",
                    "mcp__hub-ask__hub_spawn_agent", "mcp__hub-ask__hub_agent_status",
                    "mcp__hub-ask__hub_wait_agent", "mcp__hub-ask__hub_list_agents"]
        if permission == CODEX_YOLO_PERMISSION:
            command.append(CLAUDE_YOLO_FLAG)
        else:
            command += ["--permission-mode", "acceptEdits" if permission == "accept-edits" else "plan"]
        if resume:
            command += ["--resume", task["native_session_id"]]
        if task.get("model"):
            command += ["--model", task["model"]]
        return command
    if agent == "agy":
        command = [executable]
        if resume:
            command += ["--conversation", task["native_session_id"]]
        command += [f"--print={agent_prompt}", "--output-format", "stream-json", "--print-timeout", "30m", "--disable-slash-commands"]
        if permission == CODEX_YOLO_PERMISSION:
            command += [AGY_YOLO_FLAG]
        command += ["--mode", "plan" if task["read_only"] else ("accept-edits" if permission == "accept-edits" else "accept-edits")]
        if task.get("model"):
            command += ["--model", task["model"]]
        return command
    max_turns = str(task.get("max_turns") or os.environ.get("CMD_MAX_TURNS") or CMD_MAX_TURNS_DEFAULT)
    command = [executable, f"--print={agent_prompt}", "--output-format", "json", "--skip-onboarding", "--max-turns", max_turns]
    if task.get("reasoning_effort"):
        command += ["--effort", normalize_agent_effort(agent, task["reasoning_effort"])]
    # Print mode withholds the question tool unless it is named. A Hub task that can ask must
    # be able to put the question in its conversation, where the Hub hosts it.
    command += ["--tools-enable", "ask_user_question"]
    if permission == CODEX_YOLO_PERMISSION:
        command += ["--yolo"]
    else:
        command += ["--permission-mode", "plan" if task["read_only"] else ("auto-accept" if permission in {"workspace-write", "auto-accept"} else permission)]
    if resume:
        command += ["--session", task["native_session_id"]]
    if task.get("model"):
        command += ["--model", task["model"]]
    return command


def extract_native_id(text: str) -> str | None:
    def find(payload: Any, key: str) -> str | None:
        if isinstance(payload, dict):
            value = payload.get(key)
            if isinstance(value, str) and 0 < len(value) <= 256 and not any(char in value for char in "\r\n\x00"):
                return value
            for child in payload.values():
                found = find(child, key)
                if found:
                    return found
        elif isinstance(payload, list):
            for child in payload:
                found = find(child, key)
                if found:
                    return found
        return None

    try:
        payload = json.loads(text)
    except (TypeError, json.JSONDecodeError):
        payload = None
    for key in ("thread_id", "conversation_id", "session_id", "sessionId", "session-id"):
        found = find(payload, key)
        if found:
            return found
        match = re.search(rf'["\']{re.escape(key)}["\']\s*:\s*["\']([^"\']+)', text)
        if match:
            value = match.group(1)
            if 0 < len(value) <= 256 and not any(char in value for char in "\r\n\x00"):
                return value
    return None


STREAM_PROGRESS_TYPES = {"thinking_delta", "text_delta", "tool_update", "tool_running", "message_update", "model_trace"}
STREAM_PROGRESS_MARKERS = tuple('"' + name + '"' for name in STREAM_PROGRESS_TYPES)


def streaming_progress(text: str) -> bool:
    """Token-level progress stays in the task log but is not mirrored as a hub event.

    Mirroring deltas starves the hub's row-based paging and checkpoints: a single
    chat can emit tens of thousands of chunks around a handful of actions.
    """
    if not text.startswith("{") or not any(marker in text for marker in STREAM_PROGRESS_MARKERS):
        return False
    try:
        payload = json.loads(text)
    except ValueError:
        return False
    if not isinstance(payload, dict):
        return False
    if payload.get("type") == "event":
        inner = payload.get("event")
        return isinstance(inner, dict) and inner.get("type") in STREAM_PROGRESS_TYPES
    step = payload.get("step_update")
    if isinstance(step, dict):
        return step.get("step_type") == "agent_response" and "text_delta" in step
    return False


# Claude Code stream-json interleaves bookkeeping frames with the conversation: a system
# frame reports a background command or sub-agent that failed (task_notification) or a
# request that was retried (api_retry), and rate_limit_event reports quota state. The run
# carries on after each of them, and only its closing result frame says whether it failed,
# so none of them may mark the whole task failed.
NON_TERMINAL_FRAME_TYPES = {"system", "rate_limit_event"}


def extract_agent_failure(text: str) -> str | None:
    try:
        payload = json.loads(text)
    except (TypeError, json.JSONDecodeError):
        payload = None
    if isinstance(payload, dict):
        if payload.get("type") in NON_TERMINAL_FRAME_TYPES:
            return None
        error = payload.get("error")
        if error:
            return redact(str(error))[:2000]
        subtype = str(payload.get("subtype") or "").lower()
        status = str(payload.get("status") or "").lower()
        if payload.get("is_error") or subtype.startswith("error") or status in {"failed", "failure", "error", "blocked", "canceled", "cancelled"}:
            return redact(str(payload.get("message") or payload.get("result") or f"Agent reported status {status or subtype}"))[:2000]
    if re.match(r"(?i)^error\s*:", text.strip()):
        return redact(text.strip())[:2000]
    return None


def extract_pr_url(text: str) -> str | None:
    match = re.search(r"https://github\.com/[^\s)]+/pull/\d+", text)
    return match.group(0) if match else None


def update_task(task_id: str, **values: Any) -> None:
    if not values:
        return
    assignments = ", ".join(f"{key} = ?" for key in values)
    with db() as connection:
        connection.execute(f"UPDATE tasks SET {assignments} WHERE id = ?", (*values.values(), task_id))


def append_event(task_id: str, stream: str, text: str) -> None:
    safe = redact(text)
    with db() as connection:
        connection.execute("INSERT INTO events(task_id, created_at, stream, text) VALUES (?, ?, ?, ?)", (task_id, now(), stream, safe))


def worker_unit_name(task_id: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "-", task_id).strip("-")[:80] or "task"
    digest = hashlib.sha256(task_id.encode("utf-8")).hexdigest()[:12]
    return f"agent-hub-task-{safe}-{digest}.service"


def worker_prompt_path(task_id: str) -> Path:
    return STATE_DIR / "prompts" / (worker_unit_name(task_id)[:-8] + ".prompt")


def systemctl_user(arguments: list[str], timeout: float = 10):
    executable = shutil.which("systemctl") or "/usr/bin/systemctl"
    try:
        return subprocess.run(
            [executable, "--user", *arguments],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def worker_unit_status(unit: str) -> dict[str, Any] | None:
    result = systemctl_user(
        ["show", unit, "--no-pager", "-p", "ActiveState", "-p", "SubState", "-p", "MainPID", "-p", "Result"],
        timeout=3,
    )
    if result is None:
        return {"query_error": "Unable to query the user systemd manager"}
    if result.returncode != 0:
        # `systemctl show` on a missing unit still exits 0 with ActiveState=inactive, so a
        # non-zero exit is always the query failing. Returning None was read by reconcile()
        # as "unit disappeared" and failed every queued/running task on a transient hiccup.
        detail = redact((result.stderr or result.stdout or "").strip())[:200] or f"exit {result.returncode}"
        return {"query_error": f"Unable to query the user systemd manager: {detail}"}
    values = {}
    for line in result.stdout.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            values[key] = value
    if not values.get("ActiveState"):
        return {"query_error": "User systemd returned an incomplete unit status"}
    try:
        main_pid = int(values.get("MainPID", "0"))
    except ValueError:
        main_pid = 0
    return {
        "active_state": values["ActiveState"],
        "sub_state": values.get("SubState", ""),
        "main_pid": main_pid,
        "result": values.get("Result", ""),
    }


def worker_unit_active(status: dict[str, Any] | None) -> bool:
    return bool(status and status.get("active_state") in {"activating", "active", "deactivating"})


def write_worker_prompt(task_id: str, prompt: str) -> Path:
    directory = STATE_DIR / "prompts"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = worker_prompt_path(task_id)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=directory, prefix=".worker-", suffix=".tmp", delete=False
        ) as handle:
            temporary = Path(handle.name)
            os.fchmod(handle.fileno(), 0o600)
            handle.write(prompt)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
        return target
    except Exception:
        if temporary is not None:
            try:
                temporary.unlink()
            except OSError:
                pass
        raise


def remove_worker_prompt(task_id: str) -> None:
    try:
        worker_prompt_path(task_id).unlink()
    except OSError:
        pass


def read_worker_prompt(task_id: str, path: str) -> str:
    candidate = Path(path).resolve()
    if candidate != worker_prompt_path(task_id).resolve():
        raise ValueError("Invalid worker prompt path")
    try:
        return candidate.read_text(encoding="utf-8")
    finally:
        try:
            candidate.unlink()
        except OSError:
            pass


def launch_worker_unit(task_id: str, resume: bool, prompt: str) -> str:
    unit = worker_unit_name(task_id)
    status = worker_unit_status(unit)
    if status and status.get("query_error"):
        raise RuntimeError(status["query_error"])
    if worker_unit_active(status):
        raise ValueError("Task already has an active worker unit")
    if status and status.get("active_state") == "failed":
        reset = systemctl_user(["reset-failed", unit], timeout=3)
        if reset is None or reset.returncode != 0:
            raise RuntimeError("Unable to reset the previous worker unit")
    prompt_path = write_worker_prompt(task_id, prompt)
    command = [
        shutil.which("systemd-run") or "/usr/bin/systemd-run",
        "--user",
        "--unit",
        unit,
        "--collect",
        "--service-type=exec",
        "--working-directory",
        str(ROOT),
        "--property=KillMode=control-group",
        "--property=NoNewPrivileges=yes",
        "--property=StandardOutput=null",
        "--property=StandardError=null",
        "--property=TimeoutStopSec=30s",
    ]
    command.append(f"--setenv=AGENT_HARNESS_DB={DB_PATH.resolve()}")
    command += [
        "--",
        sys.executable,
        str(Path(__file__).resolve()),
        "_run",
        task_id,
        "1" if resume else "0",
        "--prompt-file",
        str(prompt_path),
    ]
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        status = worker_unit_status(unit)
        if worker_unit_active(status):
            return unit
        if status and status.get("query_error"):
            raise RuntimeError("Worker unit launch status is unavailable") from error
        remove_worker_prompt(task_id)
        raise RuntimeError(redact(str(error))) from error
    if result.returncode != 0:
        status = worker_unit_status(unit)
        if worker_unit_active(status):
            return unit
        remove_worker_prompt(task_id)
        detail = result.stderr.strip() or result.stdout.strip() or "systemd-run --user failed"
        raise RuntimeError(redact(detail))
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        status = worker_unit_status(unit)
        if worker_unit_active(status) or (status and status.get("active_state") == "failed"):
            break
        time.sleep(0.02)
    return unit


def record_worker_pid(task_id: str, unit: str) -> None:
    for _ in range(50):
        status = worker_unit_status(unit)
        if not status or status.get("query_error"):
            return
        if status.get("main_pid"):
            with db() as connection:
                connection.execute(
                    "UPDATE tasks SET pid = ?, worker_pid = ? WHERE id = ? AND worker_unit = ? AND status IN ('queued', 'running', 'stopped') AND worker_pid IS NULL",
                    (status["main_pid"], status["main_pid"], task_id, unit),
                )
            return
        if not worker_unit_active(status):
            return
        time.sleep(0.02)


def dev_command(row: dict[str, Any]) -> list[str]:
    if row["runtime"] == "script":
        # A project-provided executable (e.g. the sample-trader MT5 GUI wrapper).
        return ["/bin/bash", "-lc", str(row["command"])]
    if row["runtime"] != "nvm":
        raise RuntimeError(f"Unsupported dev runtime: {row['runtime']}")
    command = shlex.split(str(row["command"]))
    if command != ["npm", "run", "dev"]:
        raise RuntimeError(f"Unsupported dev command: {row['command']}")
    extra = ""
    cwd_path = Path(row["cwd"]) if row.get("cwd") else None
    if cwd_path and cwd_path.is_dir() and (cwd_path / "node_modules").is_symlink():
        pkg_json = cwd_path / "package.json"
        if pkg_json.is_file():
            try:
                pkg_data = json.loads(pkg_json.read_text("utf-8"))
                deps = pkg_data.get("dependencies", {}) | pkg_data.get("devDependencies", {})
                if "next" in deps:
                    extra = " --webpack"
            except Exception:
                pass
    nvm_dir = shlex.quote(str(Path.home() / ".nvm"))
    script = (
        "set -e\n"
        f"export NVM_DIR={nvm_dir}\n"
        'if [ ! -s "$NVM_DIR/nvm.sh" ]; then echo "NVM is not installed" >&2; exit 127; fi\n'
        '. "$NVM_DIR/nvm.sh"\n'
        "if [ -s .nvmrc ]; then nvm use --silent; else nvm use --silent default; fi\n"
        f'exec npm run dev -- --hostname 127.0.0.1 --port "$AGENT_DEV_PORT"{extra}\n'
    )
    return ["/bin/bash", "-lc", script]


def dev_environment(row: dict[str, Any]) -> dict[str, str]:
    environment = os.environ.copy()
    environment["AGENT_DEV_PORT"] = str(row["port"])
    return environment


def port_available(port: int) -> bool:
    try:
        if not 1 <= int(port) <= 65535:
            return False
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind(("127.0.0.1", int(port)))
        return True
    except (OSError, ValueError):
        return False


def allocate_dev_port(preferred: int, used: set[int], check_local: bool = True) -> int:
    for candidate in range(int(preferred), min(65535, int(preferred) + 100) + 1):
        if candidate in used or (check_local and not port_available(candidate)):
            continue
        return candidate
    raise RuntimeError(f"No available localhost port near {preferred}")


def dev_ports(dev_id: str) -> tuple[set[int], set[int]]:
    with db() as connection:
        rows = connection.execute(
            "SELECT id, port, preview_port, status FROM dev_sessions WHERE id != ?",
            (dev_id,),
        ).fetchall()
    dev_used: set[int] = set()
    preview_used: set[int] = set()
    for row in rows:
        if row["status"] in {"configuring", "starting", "launching", "running", "stopping"}:
            dev_used.add(int(row["port"]))
        if row["status"] != "stopped":
            preview_used.add(int(row["preview_port"]))
    return dev_used, preview_used


def configure_dev_preview(row: dict[str, Any]) -> None:
    executable = shutil.which("tailscale") or "/usr/bin/tailscale"
    command = [
        executable,
        "serve",
        "--bg",
        f"--https={int(row['preview_port'])}",
        f"http://127.0.0.1:{int(row['port'])}",
    ]
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise RuntimeError(f"Unable to configure private Tailscale Serve: {redact(str(error))}") from error
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or "Tailscale Serve configuration failed"
        raise RuntimeError(redact(detail))


def launch_dev_unit(dev_id: str) -> str:
    unit = dev_unit_name(dev_id)
    row = dev_row(dev_id) or {}
    # Script services (the Wine/MT5 GUI) can leave a Wine service process that
    # does not die promptly; bound the stop so the hub stays responsive.
    stop_secs = "8s" if row.get("runtime") == "script" else "30s"
    status = worker_unit_status(unit)
    if status and status.get("query_error"):
        raise RuntimeError(status["query_error"])
    if worker_unit_active(status):
        raise ValueError("Dev server already has an active worker unit")
    if status and status.get("active_state") == "failed":
        reset = systemctl_user(["reset-failed", unit], timeout=3)
        if reset is None or reset.returncode != 0:
            raise RuntimeError("Unable to reset the previous dev worker unit")
    command = [
        shutil.which("systemd-run") or "/usr/bin/systemd-run",
        "--user",
        "--unit",
        unit,
        "--collect",
        "--service-type=exec",
        "--working-directory",
        str(ROOT),
        "--property=KillMode=control-group",
        "--property=NoNewPrivileges=yes",
        "--property=StandardOutput=null",
        "--property=StandardError=null",
        f"--property=TimeoutStopSec={stop_secs}",
    ]
    command.append(f"--setenv=AGENT_HARNESS_DB={DB_PATH.resolve()}")
    command += ["--", sys.executable, str(Path(__file__).resolve()), "_dev_run", dev_id]
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        status = worker_unit_status(unit)
        if worker_unit_active(status):
            return unit
        if status and status.get("query_error"):
            raise RuntimeError("Dev worker launch status is unavailable") from error
        raise RuntimeError(redact(str(error))) from error
    if result.returncode != 0:
        status = worker_unit_status(unit)
        if worker_unit_active(status):
            return unit
        detail = result.stderr.strip() or result.stdout.strip() or "systemd-run --user failed"
        raise RuntimeError(redact(detail))
    return unit


def record_dev_worker_pid(dev_id: str, unit: str) -> None:
    status = worker_unit_status(unit)
    if not status or status.get("query_error") or not status.get("main_pid"):
        return
    update_dev(dev_id, worker_pid=status["main_pid"])


def adopt_dev(task: dict[str, Any], project_path: Path, cwd: Path, config: dict[str, Any], server: dict[str, Any], row: dict[str, Any] | None) -> dict[str, Any]:
    dev_id = dev_id_for(cwd)
    log_path = str(Path(row["log_path"]) if row and row.get("log_path") else dev_log_path(dev_id))
    same_target = bool(row and row.get("tmux_target") == server["target"])
    values = {
        "project_id": task["project_id"],
        "project_path": str(project_path),
        "worktree": str(cwd) if cwd != project_path else None,
        "cwd": str(cwd),
        "command": config["command"],
        "runtime": config["runtime"],
        "port": int(server.get("port", config["port"])),
        "preview_port": int(row["preview_port"]) if row else int(config["preview_port"]),
        "status": "running",
        "started_at": (row.get("started_at") if row else None) or now(),
        "finished_at": None,
        "pid": server["pid"],
        "worker_pid": None,
        "worker_unit": None,
        "exit_code": None,
        "log_path": log_path,
        "error": None,
        "owner": DEV_ADOPTED,
        "tmux_target": server["target"],
        "tmux_log_hash": row.get("tmux_log_hash") if same_target else None,
    }
    if row:
        update_dev(dev_id, **values)
        changed = row.get("owner") != DEV_ADOPTED or row.get("tmux_target") != server["target"]
    else:
        with db() as connection:
            connection.execute(
                """
                INSERT INTO dev_sessions
                (id, project_id, project_path, worktree, cwd, command, runtime, port, preview_port,
                 created_at, started_at, finished_at, status, pid, worker_pid, worker_unit, exit_code,
                 log_path, error, owner, tmux_target, tmux_log_hash)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (dev_id, values["project_id"], values["project_path"], values["worktree"], values["cwd"],
                 values["command"], values["runtime"], values["port"], values["preview_port"], now(),
                 values["started_at"], values["finished_at"], values["status"], values["pid"], values["worker_pid"],
                 values["worker_unit"], values["exit_code"], values["log_path"], values["error"], values["owner"],
                 values["tmux_target"], values["tmux_log_hash"]),
            )
        changed = True
    if changed:
        append_dev_event(dev_id, "system", f"Adopted existing tmux dev server: {server['session']} cwd={cwd} port={values['port']}")
    return dev_row(dev_id) or values


def tmux_dev_start_command(row: dict[str, Any]) -> str:
    # Run a child shell, not exec in the pane shell: stopping must leave it reusable.
    return shlex.join(['env', f"AGENT_DEV_PORT={int(row['port'])}", *dev_command(row)])


def start_adopted_dev(row: dict[str, Any], cwd: Path) -> dict[str, Any]:
    target = row.get("tmux_target")
    pane = tmux_pane(str(target), cwd) if target else None
    if not pane or pane.get("command") not in {"bash", "dash", "fish", "sh", "zsh"}:
        raise RuntimeError("The existing tmux preview pane is unavailable")
    if not port_available(int(row["port"])):
        raise RuntimeError("The adopted preview port is occupied by an unverified process")
    if not tmux_send_keys(str(target), tmux_dev_start_command(row), "Enter"):
        raise RuntimeError("Unable to start the adopted preview in its tmux pane")
    update_dev(dev_id_for(cwd), status="starting", started_at=now(), finished_at=None, pid=pane["pid"], worker_pid=None, worker_unit=None, error=None)
    append_dev_event(dev_id_for(cwd), "system", f"Restarted adopted dev server in tmux target {target}")
    return dev_row(dev_id_for(cwd)) or row


def stop_adopted_dev(row: dict[str, Any], cwd: Path) -> None:
    target = row.get("tmux_target")
    current = tmux_dev_process(cwd, int(row["port"]))
    if not target or not current or current["target"] != target or (row.get("pid") and current["pid"] != row["pid"]):
        raise RuntimeError("Refusing to stop an unverified adopted tmux preview")
    update_dev(row["id"], status="stopping", finished_at=now(), error="Stopped by operator")
    append_dev_event(row["id"], "system", "Dev stop requested by operator in its tmux pane")
    if not tmux_send_keys(str(target), "C-c"):
        update_dev(row["id"], error="Unable to signal the adopted tmux preview")
        raise RuntimeError("Unable to signal the adopted tmux preview")
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        current = tmux_dev_process(cwd, int(row["port"]))
        if not current:
            update_dev(row["id"], status="stopped", pid=None, worker_pid=None, worker_unit=None, finished_at=now(), error=None)
            append_dev_event(row["id"], "system", "Adopted tmux dev server stopped")
            return
        if current["target"] != target or (row.get("pid") and current["pid"] != row["pid"]):
            update_dev(row["id"], error="Adopted tmux preview identity changed while stopping")
            raise RuntimeError("Adopted tmux preview identity changed while stopping")
        time.sleep(0.1)
    update_dev(row["id"], error="Adopted tmux preview did not stop")
    append_dev_event(row["id"], "system", "Adopted tmux preview did not stop")
    raise RuntimeError("Adopted tmux preview did not stop")


def start_dev(task_id: str) -> dict[str, Any]:
    task = get_task(task_id)
    config = dev_config(task)
    project_path, cwd = dev_workspace(task)
    dev_id = dev_id_for(cwd)
    with session_lock(dev_id):
        task = get_task(task_id)
        config = dev_config(task)
        project_path, cwd = dev_workspace(task)
        dev_id = dev_id_for(cwd)
        row = dev_row_for_cwd(cwd)
        if row and row.get("worker_unit"):
            status = worker_unit_status(row["worker_unit"])
            if status and status.get("query_error"):
                raise RuntimeError(status["query_error"])
            if worker_unit_active(status):
                return dev_for_task(task)
        with session_lock("dev-ports"):
            row = dev_row_for_cwd(cwd)
            existing_port = int(row["port"]) if row and row.get("owner") == DEV_ADOPTED else int(config["port"])
            existing = tmux_dev_process(cwd, existing_port)
            if existing:
                row = adopt_dev(task, project_path, cwd, config, existing, row)
                adopted = True
            elif row and row.get("owner") == DEV_ADOPTED and row.get("tmux_target"):
                row = start_adopted_dev(row, cwd)
                adopted = True
            else:
                adopted = False
            if not adopted:
                dev_used, preview_used = dev_ports(dev_id)
                preferred_port = int(row["port"]) if row else int(config["port"])
                preferred_preview = int(row["preview_port"]) if row else int(config["preview_port"])
                port = allocate_dev_port(preferred_port, dev_used)
                preview_port = allocate_dev_port(preferred_preview, preview_used, check_local=True)
                log_path = str(Path(row["log_path"]) if row and row.get("log_path") else dev_log_path(dev_id))
                values = {
                    "project_id": task["project_id"],
                    "project_path": str(project_path),
                    "worktree": str(cwd) if cwd != project_path else None,
                    "cwd": str(cwd),
                    "command": config["command"],
                    "runtime": config["runtime"],
                    "port": port,
                    "preview_port": preview_port,
                    "status": "configuring",
                    "started_at": None,
                    "finished_at": None,
                    "pid": None,
                    "worker_pid": None,
                    "worker_unit": None,
                    "exit_code": None,
                    "log_path": log_path,
                    "error": None,
                    "owner": DEV_OWNED,
                    "tmux_target": None,
                    "tmux_log_hash": None,
                }
                if row:
                    update_dev(dev_id, **values)
                else:
                    with db() as connection:
                        connection.execute(
                            """
                            INSERT INTO dev_sessions
                            (id, project_id, project_path, worktree, cwd, command, runtime, port, preview_port,
                             created_at, started_at, finished_at, status, pid, worker_pid, worker_unit, exit_code,
                             log_path, error, owner, tmux_target, tmux_log_hash)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (dev_id, values["project_id"], values["project_path"], values["worktree"], values["cwd"],
                             values["command"], values["runtime"], values["port"], values["preview_port"], now(),
                             values["started_at"], values["finished_at"], values["status"], values["pid"], values["worker_pid"],
                             values["worker_unit"], values["exit_code"], values["log_path"], values["error"], values["owner"],
                             values["tmux_target"], values["tmux_log_hash"]),
                        )
        if adopted:
            try:
                configure_dev_preview(row)
            except Exception as error:
                message = redact(str(error))
                update_dev(dev_id, error=message)
                append_dev_event(dev_id, "system", f"Private preview configuration failed: {message}")
                raise
            return dev_for_task(task)
        row = dev_row(dev_id)
        append_dev_event(dev_id, "system", f"Dev start requested: {row['command']} cwd={row['cwd']} port={row['port']}")
        try:
            configure_dev_preview(row)
            unit = dev_unit_name(dev_id)
            update_dev(dev_id, status="launching", worker_unit=unit)
            launch_dev_unit(dev_id)
            record_dev_worker_pid(dev_id, unit)
        except Exception as error:
            message = redact(str(error))
            update_dev(dev_id, status="failed", pid=None, worker_pid=None, worker_unit=None, finished_at=now(), error=message)
            append_dev_event(dev_id, "system", f"Dev launch failed: {message}")
            raise
    return dev_for_task(task)


def dev_process_group(row: dict[str, Any]) -> int | None:
    pid = row.get("worker_pid") or row.get("pid")
    if not pid:
        return None
    try:
        group = os.getpgid(int(pid))
    except OSError:
        return None
    return group if group == int(pid) else None


def dev_process_owned(row: dict[str, Any]) -> bool:
    """Verify a legacy no-unit process before allowing a signal to reach it."""
    pid = row.get("worker_pid") or row.get("pid")
    cwd = row.get("cwd")
    dev_id = row.get("id")
    if not pid or not cwd or not dev_id or row.get("owner", DEV_OWNED) != DEV_OWNED:
        return False
    try:
        process_cwd = str(Path(os.readlink(f"/proc/{int(pid)}/cwd")).resolve())
        raw_cmdline = Path(f"/proc/{int(pid)}/cmdline").read_bytes()
    except (OSError, ValueError):
        return False
    if process_cwd != str(Path(cwd).resolve()):
        return False
    command = raw_cmdline.replace(b"\x00", b" ").decode("utf-8", errors="replace").lower()
    harness_worker = Path(__file__).name.lower() in command and "_dev_run" in command and str(dev_id).lower() in command
    dev_command = (
        ("npm" in command and "run" in command and "dev" in command)
        or ("next-server" in command)
        or ("next" in command and "dev" in command)
        or ("vite" in command and "dev" in command)
    )
    return harness_worker or dev_command


def signal_dev(row: dict[str, Any], value: signal.Signals) -> None:
    pid = row.get("worker_pid") or row.get("pid")
    group = dev_process_group(row)
    try:
        if group is not None:
            os.killpg(group, value)
        elif pid:
            os.kill(int(pid), value)
    except OSError:
        pass


def stop_dev(task_id: str) -> dict[str, Any]:
    task = get_task(task_id)
    dev_config(task)
    project_path = Path(task["project_path"]).expanduser().resolve()
    cwd = Path(task.get("worktree") or project_path).expanduser().resolve()
    dev_id = dev_id_for(cwd)
    with session_lock(dev_id):
        row = dev_row(dev_id)
        if not row:
            return dev_for_task(task)
        if row.get("owner") == DEV_ADOPTED:
            if row.get("status") in DEV_ACTIVE_STATUSES:
                stop_adopted_dev(row, cwd)
            return dev_for_task(task)
        unit = row.get("worker_unit")
        status = worker_unit_status(unit) if unit else None
        if status and status.get("query_error"):
            raise RuntimeError(status["query_error"])
        worker_pid = row.get("worker_pid") or row.get("pid")
        active = worker_unit_active(status) if unit else process_alive(worker_pid)
        if not active:
            if row.get("status") in DEV_ACTIVE_STATUSES:
                update_dev(dev_id, status="stopped", pid=None, worker_pid=None, worker_unit=None, finished_at=now(), error=None)
            return dev_for_task(task)
        if not unit and not dev_process_owned(row):
            raise RuntimeError("Refusing to stop an unverified dev process")
        update_dev(dev_id, status="stopping", finished_at=now(), error="Stopped by operator")
        append_dev_event(dev_id, "system", "Dev stop requested by operator")
        # Script services (e.g. the Wine/MT5 GUI) need longer to unwind than an
        # npm dev server: Wine ignores SIGTERM until the wrapper force-kills it.
        stop_grace = 20 if row.get("runtime") == "script" else 5
        if unit:
            result = systemctl_user(["stop", unit], timeout=stop_grace + 5)
            if result is None or result.returncode != 0:
                append_dev_event(dev_id, "system", "Dev supervisor stop failed; sent a fallback signal")
                signal_dev(row, signal.SIGTERM)
        else:
            signal_dev(row, signal.SIGTERM)
        deadline = time.monotonic() + stop_grace
        while time.monotonic() < deadline:
            status = worker_unit_status(unit) if unit else None
            if unit:
                if status and status.get("query_error"):
                    active = process_alive(worker_pid)
                else:
                    active = worker_unit_active(status)
            else:
                active = process_alive(worker_pid)
            if not active:
                break
            time.sleep(0.1)
        if active:
            signal_dev(row, signal.SIGKILL)
            time.sleep(0.2)
            status = worker_unit_status(unit) if unit else None
            active = worker_unit_active(status) if unit and not (status and status.get("query_error")) else process_alive(worker_pid)
        if active:
            update_dev(dev_id, error="Dev server did not stop")
            append_dev_event(dev_id, "system", "Dev server did not stop")
            raise RuntimeError("Dev server did not stop")
        update_dev(dev_id, status="stopped", pid=None, worker_pid=None, worker_unit=None, finished_at=now(), error=None)
        append_dev_event(dev_id, "system", "Dev server stopped")
    return dev_for_task(task)


def restart_dev(task_id: str) -> dict[str, Any]:
    task = get_task(task_id)
    dev = dev_for_task(task)
    if dev.get("status") in {"configuring", "starting", "launching", "running", "stopping"}:
        stop_dev(task_id)
    return start_dev(task_id)


def run_dev(dev_id: str) -> int:
    init_db()
    row = dev_row(dev_id)
    if not row or row["status"] not in {"starting", "launching", "running"}:
        return 0
    process: subprocess.Popen[bytes] | None = None
    selector: selectors.BaseSelector | None = None
    try:
        cwd = Path(row["cwd"])
        if not cwd.is_dir():
            raise ValueError(f"Dev workspace does not exist: {cwd}")
        update_dev(dev_id, status="starting", worker_pid=os.getpid(), started_at=now(), finished_at=None, error=None)
        append_dev_event(dev_id, "system", f"Dev server starting: {row['command']} cwd={cwd}")
        process = subprocess.Popen(
            dev_command(row),
            cwd=cwd,
            env=dev_environment(row),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=False,
            start_new_session=False,
        )
        update_dev(dev_id, pid=process.pid)
        ready = False
        target_port = int(row["port"])
        selector = selectors.DefaultSelector()
        buffers: dict[int, bytes] = {}
        streams = ((process.stdout, "stdout"), (process.stderr, "stderr"))
        for pipe, stream in streams:
            if pipe is not None:
                os.set_blocking(pipe.fileno(), False)
                selector.register(pipe, selectors.EVENT_READ, stream)
        while process.poll() is None or selector.get_map():
            if not ready:
                try:
                    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                        probe.settimeout(0.05)
                        if probe.connect_ex(("127.0.0.1", target_port)) == 0:
                            ready = True
                            update_dev(dev_id, status="running")
                except (OSError, ValueError):
                    pass
            for key, _ in selector.select(timeout=0.1):
                file_descriptor = key.fileobj.fileno()
                try:
                    data = os.read(file_descriptor, 65536)
                except BlockingIOError:
                    continue
                if data:
                    pending = buffers.get(file_descriptor, b"") + data
                    lines = pending.split(b"\n")
                    buffers[file_descriptor] = lines.pop()
                    for line in lines:
                        append_dev_event(dev_id, key.data, line.decode("utf-8", errors="replace").rstrip("\r"))
                else:
                    pending = buffers.pop(file_descriptor, b"")
                    if pending:
                        append_dev_event(dev_id, key.data, pending.decode("utf-8", errors="replace").rstrip("\r"))
                    selector.unregister(key.fileobj)
        exit_code = process.wait()
    except Exception as error:
        if process is not None and process.poll() is None:
            try:
                process.terminate()
                process.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    process.kill()
                except OSError:
                    pass
        message = redact(str(error))
        current = dev_row(dev_id)
        final_status = "stopped" if current and current["status"] == "stopping" else "failed"
        update_dev(dev_id, status=final_status, pid=None, worker_pid=None, worker_unit=None, finished_at=now(), exit_code=1, error=None if final_status == "stopped" else message)
        append_dev_event(dev_id, "system", f"Dev worker error: {message}")
        if selector is not None:
            selector.close()
        return 0 if final_status == "stopped" else 1
    finally:
        if selector is not None:
            try:
                selector.close()
            except OSError:
                pass
        if process is not None:
            for pipe in (process.stdout, process.stderr):
                if pipe is not None:
                    pipe.close()
    current = dev_row(dev_id)
    final_status = "stopped" if current and current["status"] in {"stopping", "stopped"} else ("finished" if exit_code == 0 else "failed")
    error = None if final_status in {"stopped", "finished"} else f"Dev process exited with code {exit_code}"
    update_dev(dev_id, status=final_status, pid=None, worker_pid=None, worker_unit=None, finished_at=now(), exit_code=exit_code, error=error)
    append_dev_event(dev_id, "system", f"Dev process exited with code {exit_code}; status={final_status}")
    return 0 if final_status in {"stopped", "finished"} else max(1, exit_code)

def start_process(task_id: str, resume: bool, prompt: str) -> None:
    with session_lock("task-" + task_id):
        task = get_task(task_id)
        if resume:
            if task["status"] in {"queued", "running", "archived"}:
                raise ValueError("Conversation is busy or archived")
            native_id = task.get("native_session_id")
            if not native_id:
                raise ValueError("Cannot resume task without a native session ID")
            with session_lock(native_id):
                if task["agent"] == "codex" and native_processes(native_id):
                    raise ValueError("Conversation is open in a terminal. Use Continue here first.")
                try:
                    _start_process(task_id, resume, prompt)
                except Exception as error:
                    current = get_task(task_id)
                    if current["status"] == "queued" and not current.get("worker_pid"):
                        update_task(task_id, status="failed", finished_at=now(), error=redact(str(error)))
                        append_event(task_id, "system", "Resume launch failed: " + redact(str(error)))
                    raise
        else:
            _start_process(task_id, resume, prompt)


def _start_process(task_id: str, resume: bool, prompt: str) -> None:
    initial = get_task(task_id)
    locked_cwd = task_cwd(initial).resolve()
    with worktree_lifecycle_lock(locked_cwd, lock_dir=SESSION_LOCK_DIR, timeout=30.0, shared=True):
        task = get_task(task_id)
        cwd = task_cwd(task)
        if cwd.resolve() != locked_cwd:
            raise ValueError("Task workspace changed while acquiring lifecycle lock")
        if worktree_lifecycle:
            worktree_lifecycle.assert_admission(task, resume=resume)
        if resume and not task.get("native_session_id"):
            raise ValueError("Cannot resume task without a native session ID")
        if not resume and task["status"] not in {"queued", "failed"}:
            raise ValueError(f"Task is not launchable from status {task['status']}")
        command_for(task, prompt, resume)
        if not cwd.is_dir():
            raise ValueError(f"Task workspace does not exist: {cwd}")
        Path(task["log_path"]).parent.mkdir(parents=True, exist_ok=True)
        unit = worker_unit_name(task_id)
        status = worker_unit_status(unit)
        if status and status.get("query_error"):
            raise RuntimeError(status["query_error"])
        if worker_unit_active(status):
            raise ValueError("Task already has an active worker unit")
        if resume:
            append_event(task_id, "input", prompt)
        update_task(task_id, status="queued", pid=None, worker_pid=None, worker_unit=unit, finished_at=None, exit_code=None, error=None)
        try:
            launch_worker_unit(task_id, resume, prompt)
        except Exception:
            update_task(task_id, pid=None, worker_pid=None, worker_unit=None)
            remove_worker_prompt(task_id)
            raise
        record_worker_pid(task_id, unit)
        if worktree_lifecycle:
            recorded = get_task(task_id)
            worktree_lifecycle.record_worker_identity(
                recorded.get("worktree"), unit, recorded.get("worker_pid") or recorded.get("pid")
            )


def sync_output(task_id: str) -> None:
    task = get_task(task_id)
    log_path = Path(task["log_path"])
    if not log_path.exists():
        return
    offset = int(task.get("log_offset") or 0)
    changes: dict[str, Any] = {}
    with open(log_path, "rb") as log:
        log.seek(offset)
        data = log.read()
        new_offset = log.tell()
    if not data:
        return
    for line in data.decode("utf-8", errors="replace").splitlines():
        match = re.match(r"^\[[^\]]+\] \[([^\]]+)\] (.*)$", line)
        stream, content = (match.group(1), match.group(2)) if match else ("agent", line)
        safe = redact(content)
        if not streaming_progress(safe):
            append_event(task_id, stream, safe)
        native_id = extract_native_id(safe)
        if native_id and not task.get("native_session_id") and "native_session_id" not in changes:
            changes["native_session_id"] = native_id
        failure = extract_agent_failure(safe)
        if failure and "error" not in changes:
            changes["error"] = failure
        pr_url = extract_pr_url(safe)
        if pr_url:
            changes["pr_url"] = pr_url
    changes["log_offset"] = new_offset
    update_task(task_id, **changes)


def supervise_agent(task: dict[str, Any], command: list[str], cwd: Path, log: Any, session_fd: int | None) -> tuple[int, bool]:
    """Run one agent invocation to completion, mirroring its output into the log; returns its exit code and whether it produced output."""
    task_id = task["id"]
    environment = agent_environment(task["agent"])
    if task["agent"] in {"cmd", "agy", "claude", "codex"}:
        # A headless run has no terminal for the Hub to scrape and no user channel at
        # all, so its native question tool auto-answers the first option. Hand the agent's
        # Hub question channel (a cmd mod, an agy/claude MCP server + hook, Codex's per-run
        # -c MCP overrides) the Hub coordinates instead: it hosts the question in the
        # conversation and waits for a real answer, and blocks the native tool where the
        # runtime has one.
        environment.setdefault("AGENT_HUB_URL", f"http://127.0.0.1:{os.environ.get('AGENT_HUB_PORT', '8787')}")
        environment["AGENT_HUB_TASK"] = task_id
        if task["agent"] == "codex":
            # A stale session name would route the agent's first call to the wrong
            # conversation, since a task id wins over a session name in the server.
            environment.pop("AGENT_HUB_SESSION", None)
        if task["agent"] == "claude":
            # The Hub's question tool blocks inside the MCP call until the drawer answers;
            # Claude Code's default per-call cap would time it out long before that.
            environment.setdefault("MCP_TOOL_TIMEOUT", "3600000")
    process = subprocess.Popen(
        command,
        cwd=cwd,
        env=environment,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=False,
        start_new_session=False,
        pass_fds=() if session_fd is None else (session_fd,),
    )
    produced = False
    try:
        update_task(task_id, status="running", pid=os.getpid(), worker_pid=os.getpid(), started_at=now(), finished_at=None, exit_code=None, error=None)
        append_event(task_id, "system", f"Task running: {task['agent']}")
        selector = selectors.DefaultSelector()
        buffers: dict[int, bytes] = {}
        if process.stdout is not None:
            os.set_blocking(process.stdout.fileno(), False)
            selector.register(process.stdout, selectors.EVENT_READ)
        while process.poll() is None or selector.get_map():
            for key, _ in selector.select(timeout=0.1):
                file_descriptor = key.fileobj.fileno()
                try:
                    data = os.read(file_descriptor, 65536)
                except BlockingIOError:
                    continue
                if data:
                    produced = True
                    pending = buffers.get(file_descriptor, b"") + data
                    lines = pending.split(b"\n")
                    buffers[file_descriptor] = lines.pop()
                    for line in lines:
                        text = line.decode("utf-8", errors="replace").rstrip("\r")
                        log.write(f"[{now()}] [agent] {redact(text)}\n")
                else:
                    pending = buffers.pop(file_descriptor, b"")
                    if pending:
                        text = pending.decode("utf-8", errors="replace").rstrip("\r")
                        log.write(f"[{now()}] [agent] {redact(text)}\n")
                    selector.unregister(key.fileobj)
            log.flush()
            sync_output(task_id)
        selector.close()
        exit_code = process.wait()
        if process.stdout is not None:
            process.stdout.close()
        sync_output(task_id)
    except BaseException:
        if process.poll() is None:
            try:
                process.terminate()
                process.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    process.kill()
                except OSError:
                    pass
        raise
    return exit_code, produced


def run_worker(task_id: str, resume: bool, prompt: str) -> int:
    task = get_task(task_id)
    if task["status"] != "queued":
        return 0
    inherited_fd = None
    if os.environ.get("AGENT_SESSION_LOCK_FD"):
        inherited_fd = int(os.environ["AGENT_SESSION_LOCK_FD"])
    lock_context = nullcontext(inherited_fd)
    if inherited_fd is None and resume and task.get("native_session_id"):
        lock_context = session_lock(task["native_session_id"], timeout=30)
    try:
        with lock_context as session_fd:
            task = get_task(task_id)
            if task["status"] != "queued":
                return 0
            if resume and task["agent"] == "codex" and native_processes(task["native_session_id"]):
                raise ValueError("Conversation is open in a terminal. Use Continue here first.")
            cwd = task_cwd(task)
            with worktree_lock(cwd, timeout=30.0):
                if worktree_lifecycle:
                    worktree_lifecycle.assert_admission(task, resume=resume)
                sync_task_file_claims(task_id)
                with open(task["log_path"], "a", encoding="utf-8", buffering=1) as log:
                    try:
                        os.chmod(task["log_path"], 0o600)
                    except OSError:
                        pass
                    log.write(f"[{now()}] [system] launch agent={task['agent']} resume={resume} cwd={cwd}\n")
                    exit_code, produced = supervise_agent(task, command_for(task, prompt, resume), cwd, log, session_fd)
                    continuations = 0
                    while exit_code == CMD_TURN_CAP_EXIT and produced and task["agent"] == "cmd":
                        current = get_task(task_id)
                        if current["status"] == "stopped" or not current.get("native_session_id"):
                            break
                        continuations += 1
                        task = current
                        append_event(task_id, "system", f"Turn cap reached; restarting the same session (continuation {continuations})")
                        log.write(f"[{now()}] [system] turn cap reached; restarting session continuation={continuations}\n")
                        exit_code, produced = supervise_agent(task, command_for(task, CMD_TURN_CAP_PROMPT, True), cwd, log, session_fd)
                sync_task_file_claims(task_id)
    except Exception as error:
        exit_code = 1
        current = get_task(task_id)
        if current["status"] == "stopped":
            update_task(task_id, pid=None, worker_pid=None, worker_unit=None)
            append_event(task_id, "system", "Worker stopped before the agent completed its turn")
            return 0
        update_task(task_id, status="failed", pid=None, worker_pid=None, worker_unit=None, finished_at=now(), error=redact(str(error)))
        append_event(task_id, "system", f"Worker error: {redact(str(error))}")
        return exit_code
    task = get_task(task_id)
    if exit_code != 0 and task.get("native_session_id") and native_processes(task["native_session_id"], task.get("agent")):
        update_task(task_id, status="finished", pid=None, worker_pid=None, worker_unit=None, exit_code=0, finished_at=now(), error=None)
        append_event(task_id, "system", "Worker supervisor exited; the agent continued in its native session")
        return 0
    if exit_code != 0 and not task.get("error"):
        if task.get("agent") == "cmd" and exit_code == CMD_TURN_CAP_EXIT:
            update_task(task_id, error="Agent reached maximum turn limit (hit turn cap)")
        else:
            update_task(task_id, error=f"Agent exited with code {exit_code}")
        task = get_task(task_id)
    final_status = "stopped" if task["status"] == "stopped" else ("finished" if exit_code == 0 and not task.get("error") else "failed")
    worktree = task.get("worktree")
    commit_sha = git_output(["git", "-C", worktree, "log", "-1", "--format=%H"]) if worktree else None
    if commit_sha and commit_sha == task.get("base_commit_sha"):
        commit_sha = None
    # Finalize only if the operator has not stopped/archived the task in the meantime;
    # an unconditional write here used to resurrect a just-stopped task as finished.
    with db() as connection:
        finalized = connection.execute(
            "UPDATE tasks SET status=?, pid=NULL, worker_pid=NULL, worker_unit=NULL, exit_code=?, "
            "finished_at=?, commit_sha=? WHERE id=? AND status NOT IN ('stopped', 'archived')",
            (final_status, exit_code, now(), commit_sha or None, task_id),
        ).rowcount
        if not finalized:
            connection.execute(
                "UPDATE tasks SET pid=NULL, worker_pid=NULL, worker_unit=NULL WHERE id=?", (task_id,)
            )
    append_event(task_id, "system", f"Process exited with code {exit_code}; status={final_status}")
    return exit_code


def process_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
        return True
    except PermissionError:
        return True
    except (ProcessLookupError, OSError, ValueError):
        return False


def reconcile_dev_sessions() -> None:
    with db() as connection:
        rows = connection.execute(
            "SELECT id, status, started_at, worker_pid, pid, worker_unit, owner, cwd, port, tmux_target FROM dev_sessions WHERE status IN ('configuring', 'starting', 'launching', 'running', 'stopping')"
        ).fetchall()
    for row in rows:
        if row["owner"] == DEV_ADOPTED:
            existing = tmux_dev_process(Path(row["cwd"]), int(row["port"]))
            if existing:
                update_dev(row["id"], status="running", pid=existing["pid"], worker_pid=None, worker_unit=None, finished_at=None, error=None, tmux_target=existing["target"])
            else:
                if row['status'] == 'starting' and row['started_at']:
                    try:
                        started = dt.datetime.fromisoformat(row['started_at'].replace('Z', '+00:00'))
                        if 0 <= (dt.datetime.now(dt.timezone.utc) - started).total_seconds() < 30:
                            continue
                    except (ValueError, TypeError):
                        pass
                update_dev(row["id"], status="stopped", pid=None, worker_pid=None, worker_unit=None, finished_at=now(), error=None)
                append_dev_event(row["id"], "system", "Adopted tmux dev server is no longer running")
            continue
        unit = row["worker_unit"]
        if not unit:
            if row["status"] in {"configuring", "starting", "launching"}:
                continue
            if row["status"] == "stopping":
                update_dev(row["id"], status="stopped", pid=None, worker_pid=None, finished_at=now(), error=None)
                append_dev_event(row["id"], "system", "Dev worker stopped before harness could collect its exit code")
            continue
        status = worker_unit_status(unit)
        if status and status.get("query_error"):
            continue
        if worker_unit_active(status):
            if status.get("main_pid"):
                update_dev(row["id"], worker_pid=status["main_pid"])
            continue
        if row["status"] in {"configuring", "starting", "launching"}:
            continue
        if row["status"] == "stopping":
            update_dev(row["id"], status="stopped", pid=None, worker_pid=None, worker_unit=None, finished_at=now(), error=None)
            append_dev_event(row["id"], "system", "Dev worker stopped before harness could collect its exit code")
            continue
        message = "Dev worker unit failed before harness could collect its exit code" if status and status.get("active_state") == "failed" else "Dev worker unit disappeared before harness could collect its exit code"
        update_dev(row["id"], status="failed", pid=None, worker_pid=None, worker_unit=None, finished_at=now(), error=message)
        append_dev_event(row["id"], "system", message)

def reconcile() -> None:
    init_db()
    reconcile_dev_sessions()
    with db() as connection:
        rows = connection.execute(
            "SELECT id, pid, worker_pid, worker_unit, status, agent, native_session_id FROM tasks WHERE status IN ('queued', 'running', 'stopped') AND (worker_unit IS NOT NULL OR worker_pid IS NOT NULL OR pid IS NOT NULL)"
        ).fetchall()
    for row in rows:
        task_id = row["id"]
        unit = row["worker_unit"]
        if unit:
            status = worker_unit_status(unit)
            if status and status.get("query_error"):
                continue
            if worker_unit_active(status):
                if status.get("main_pid"):
                    update_task(task_id, pid=status["main_pid"], worker_pid=status["main_pid"])
                continue
            if row["status"] == "running" and row["native_session_id"] and native_processes(row["native_session_id"], row["agent"]):
                # The supervisor unit ended but its native agent still owns the session
                # (for example under Codex's shared app server). The turn is alive, so
                # failing the task here would strand a conversation that is still working.
                update_task(task_id, status="finished", pid=None, worker_pid=None, worker_unit=None,
                            finished_at=now(), error=None)
                append_event(task_id, "system", "Worker supervisor exited; the agent continued in its native session")
                continue
            if row["status"] == "stopped":
                update_task(task_id, pid=None, worker_pid=None, worker_unit=None)
            elif row["status"] == "queued" and not (status and status.get("active_state") == "failed"):
                with db() as connection:
                    last_event = connection.execute(
                        "SELECT created_at FROM events WHERE task_id = ? ORDER BY id DESC LIMIT 1",
                        (task_id,),
                    ).fetchone()
                if last_event and last_event[0]:
                    try:
                        stamp = dt.datetime.fromisoformat(last_event[0].replace('Z', '+00:00'))
                        if 0 <= (dt.datetime.now(dt.timezone.utc) - stamp).total_seconds() < 15:
                            continue
                    except (ValueError, TypeError):
                        pass
                message = "Worker unit disappeared before harness could collect its exit code"
                update_task(task_id, status="failed", pid=None, worker_pid=None, worker_unit=None, finished_at=now(), error=message)
                append_event(task_id, "system", message)
            else:
                message = "Worker unit failed before harness could collect its exit code" if status and status.get("active_state") == "failed" else "Worker unit disappeared before harness could collect its exit code"
                update_task(task_id, status="failed", pid=None, worker_pid=None, worker_unit=None, finished_at=now(), error=message)
                append_event(task_id, "system", message)
            continue
        if process_alive(row["worker_pid"] or row["pid"]):
            continue
        if row["status"] == "stopped":
            update_task(task_id, pid=None, worker_pid=None)
        elif row["status"] == "queued":
            continue
        else:
            update_task(task_id, status="failed", pid=None, worker_pid=None, finished_at=now(), error="Worker process disappeared before harness could collect its exit code")
            append_event(task_id, "system", "Worker process disappeared before harness could collect its exit code")


RECONCILE_INTERVAL = 2.0
_reconcile_at: dict[str, float] = {}
_reconcile_lock = threading.Lock()


def reconcile_if_stale(interval: float = RECONCILE_INTERVAL) -> None:
    """Reconcile at most once per interval, so read paths cannot stampede systemd.

    reconcile() probes the user systemd manager for every active worker (and the dev
    state), while get_task()/list_tasks() are called on every hub poll. Mutating entry
    points call reconcile() directly, which always runs.
    """
    key = str(DB_PATH)
    with _reconcile_lock:
        now = time.monotonic()
        if now - _reconcile_at.get(key, 0.0) < interval:
            return
        _reconcile_at[key] = now
    reconcile()


def list_tasks(status: str | None = None) -> list[dict[str, Any]]:
    reconcile_if_stale()
    query = "SELECT * FROM tasks"
    parameters: tuple[Any, ...] = ()
    if status:
        query += " WHERE status = ?"
        parameters = (status,)
    query += " ORDER BY created_at DESC"
    with db() as connection:
        rows = connection.execute(query, parameters).fetchall()
    return [dict(row) for row in rows]


def history(task_id: str, limit: int = 500) -> list[dict[str, Any]]:
    get_task(task_id)
    with db() as connection:
        rows = connection.execute(
            "SELECT id, created_at, stream, text FROM events WHERE task_id = ? ORDER BY id DESC LIMIT ?",
            (task_id, limit),
        ).fetchall()
    return [dict(row) for row in reversed(rows)]


def events_since(task_id: str, after_id: int = 0, limit: int = 100) -> list[dict[str, Any]]:
    with db() as connection:
        rows = connection.execute(
            "SELECT id, created_at, stream, text FROM events WHERE task_id = ? AND id > ? ORDER BY id LIMIT ?",
            (task_id, max(0, after_id), max(1, min(limit, 100))),
        ).fetchall()
    return [dict(row) for row in rows]


def events_since_all(after_id: int = 0, limit: int = 100) -> list[dict[str, Any]]:
    with db() as connection:
        rows = connection.execute(
            "SELECT id, task_id, created_at, stream, text FROM events WHERE id > ? AND stream IN ('input', 'system') ORDER BY id LIMIT ?",
            (max(0, after_id), max(1, min(limit, 100))),
        ).fetchall()
    return [dict(row) for row in rows]


def process_group(task_id: str) -> int | None:
    task = get_task(task_id)
    pid = task.get("worker_pid") or task.get("pid")
    if not pid:
        return None
    try:
        group = os.getpgid(int(pid))
    except OSError:
        return None
    if group != int(pid):
        return None
    return group


def stop_task(task_id: str) -> dict[str, Any]:
    task = get_task(task_id)
    if task["status"] not in {"queued", "running"}:
        return task
    with session_lock("task-" + task_id):
        task = get_task(task_id)
        if task["status"] not in {"queued", "running"}:
            return task
        unit = task.get("worker_unit")
        worker_pid = task.get("worker_pid") or task.get("pid")
        update_task(task_id, status="stopped", finished_at=now(), error="Stopped by operator")
        append_event(task_id, "system", "Stop requested by operator")
        stop_result = None
        if unit:
            stop_result = systemctl_user(["stop", unit], timeout=10)
            if stop_result is None or stop_result.returncode != 0:
                status = worker_unit_status(unit)
                if status and status.get("query_error"):
                    append_event(task_id, "system", "Worker supervisor stop status is unavailable")
                elif worker_unit_active(status):
                    append_event(task_id, "system", "Worker supervisor stop failed; sent a fallback signal")
                if worker_pid:
                    try:
                        group = os.getpgid(int(worker_pid))
                        if group == int(worker_pid):
                            os.killpg(group, signal.SIGTERM)
                        else:
                            os.kill(int(worker_pid), signal.SIGTERM)
                    except OSError:
                        pass
        else:
            group = process_group(task_id)
            if group is not None:
                try:
                    os.killpg(group, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            elif worker_pid:
                try:
                    os.kill(int(worker_pid), signal.SIGTERM)
                except ProcessLookupError:
                    pass
        remove_worker_prompt(task_id)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if unit:
                status = worker_unit_status(unit)
                if status and status.get("query_error"):
                    if not process_alive(worker_pid):
                        update_task(task_id, pid=None, worker_pid=None, worker_unit=None)
                        break
                elif not worker_unit_active(status):
                    update_task(task_id, pid=None, worker_pid=None, worker_unit=None)
                    break
            elif not process_alive(worker_pid):
                update_task(task_id, pid=None, worker_pid=None)
                break
            time.sleep(0.1)
    try:
        release_claims(task_id)
    except Exception:
        pass
    return get_task(task_id)

def resume_task(task_id: str, prompt: str | None = None) -> dict[str, Any]:
    task = get_task(task_id)
    if task["status"] in {"running", "queued"}:
        raise ValueError("Task is already running")
    if task["status"] == "archived":
        raise ValueError("Archived task cannot resume")
    followup = prompt.strip() if prompt else "Resume this task from its saved session. Inspect current state and continue safely."
    if not followup or len(followup) > 32_000:
        raise ValueError('Message must contain 1–32000 characters')
    start_process(task_id, resume=True, prompt=followup)
    return get_task(task_id)


def send_followup(task_id: str, prompt: str) -> dict[str, Any]:
    return resume_task(task_id, prompt)


def archive_task(task_id: str, cleanup: bool = False) -> dict[str, Any]:
    task = get_task(task_id)
    if task["status"] in {"queued", "running"}:
        raise ValueError("Stop task before archiving")
    if cleanup:
        raise ValueError("Worktree removal is owned by the worktree lifecycle reaper; archive without cleanup")
    update_task(task_id, status="archived", archived_at=now())
    append_event(task_id, "system", "Task archived")
    try:
        release_claims(task_id)
    except Exception:
        pass
    return get_task(task_id)


def json_print(value: Any) -> None:
    print(json.dumps(value, indent=2, sort_keys=True))


def parser() -> argparse.ArgumentParser:
    command = argparse.ArgumentParser(description="Durable local agent task harness")
    sub = command.add_subparsers(dest="command", required=True)
    sub.add_parser("list-projects")
    register = sub.add_parser("register-project")
    register.add_argument("--id", required=True)
    register.add_argument("--path", required=True)
    register.add_argument("--name")
    new = sub.add_parser("new-task")
    new.add_argument("--project", required=True)
    new.add_argument("--agent", required=True, choices=("codex", "agy", "cmd", "claude"))
    new.add_argument("--prompt", required=True)
    new.add_argument("--read-only", action="store_true")
    new.add_argument("--writing", action="store_true")
    new.add_argument("--model")
    new.add_argument("--permission-mode")
    listed = sub.add_parser("list-tasks")
    listed.add_argument("--status")
    worker = sub.add_parser("_run")
    worker.add_argument("task_id")
    worker.add_argument("resume", choices=("0", "1"))
    worker.add_argument("--prompt-file")
    dev_worker = sub.add_parser("_dev_run")
    dev_worker.add_argument("dev_id")
    for name in ("start-dev", "stop-dev", "restart-dev", "task-status", "task-history", "stop-task", "resume-task", "send-followup", "archive-task"):
        item = sub.add_parser(name)
        item.add_argument("task_id")
        if name == "send-followup":
            item.add_argument("--prompt", required=True)
        if name == "resume-task":
            item.add_argument("--prompt")
        if name == "archive-task":
            item.add_argument("--cleanup", action="store_true")
    return command


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        if args.command == "list-projects":
            json_print(list_projects())
        elif args.command == "register-project":
            json_print(register_project(args.id, args.path, args.name))
        elif args.command == "new-task":
            if args.read_only and args.writing:
                raise ValueError("Choose one of --read-only or --writing")
            json_print(create_task(args.project, args.agent, args.prompt, not args.writing, args.model, args.permission_mode))
        elif args.command == "list-tasks":
            json_print(list_tasks(args.status))
        elif args.command == "_run":
            if args.prompt_file:
                prompt = read_worker_prompt(args.task_id, args.prompt_file)
            else:
                raw = sys.stdin.read()
                data = json.loads(raw or "{}")
                prompt = str(data.get("prompt", ""))
            return run_worker(args.task_id, args.resume == "1", prompt)
        elif args.command == "_dev_run":
            return run_dev(args.dev_id)
        elif args.command == "start-dev":
            json_print(start_dev(args.task_id))
        elif args.command == "stop-dev":
            json_print(stop_dev(args.task_id))
        elif args.command == "restart-dev":
            json_print(restart_dev(args.task_id))
        elif args.command == "task-status":
            json_print(get_task(args.task_id))
        elif args.command == "task-history":
            json_print(history(args.task_id))
        elif args.command == "stop-task":
            json_print(stop_task(args.task_id))
        elif args.command == "resume-task":
            json_print(resume_task(args.task_id, args.prompt))
        elif args.command == "send-followup":
            json_print(send_followup(args.task_id, args.prompt))
        elif args.command == "archive-task":
            json_print(archive_task(args.task_id, args.cleanup))
        return 0
    except Exception as error:
        print(json.dumps({"error": redact(str(error))}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    init_db()
    raise SystemExit(main())
