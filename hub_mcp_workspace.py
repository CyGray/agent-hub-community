"""Direct-coding workspaces for the Agent Hub MCP gateway.

A coding workspace is a user-owned Git worktree under the Hub's existing
worktree storage (``~/agent-worktrees`` by default). It lets ChatGPT or Claude
inspect, edit, test and commit inside a disposable checkout instead of
dispatching another LLM for a small task.

Every tool here requires an explicit ``workspace_id``. Paths are relative to
that workspace and confined to it after symlink resolution, so a request can
never fall back to the production checkout by omitting an argument. Workspaces
are never deleted automatically.

The module is deliberately independent of ``hub_mcp_tools`` so it can be
merged while other agents own the gateway registry: it exposes the same
``TOOL_DEFINITIONS`` / ``TOOL_NAMES`` / ``call_tool`` / ``build_service``
surface as :mod:`hub_mcp_workflow`.

Security boundary: the workspace shell is *not* a sandbox. Commands run as the
gateway user with full host access, exactly like ``run_command``. The
workspace only removes ambiguity about which checkout is being edited.
"""

from __future__ import annotations

import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import signal
import sqlite3
import subprocess
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

import hub_mcp_repo
import hub_mcp_devloop

WORKSPACE_ID_RE = re.compile(r"^ws-[0-9a-f]{16}$")
REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,100}$")
BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")

DEFAULT_MAX_PER_PRINCIPAL = 8
DEFAULT_MAX_TOTAL = 40
DEFAULT_FETCH_TIMEOUT = 120
DEFAULT_MAX_GIT_OUTPUT = 60_000
DEFAULT_MAX_EDIT = 2_000_000
DEFAULT_MAX_FILE_READ = 100_000
DEFAULT_MAX_PAGE = 200
DEFAULT_AUDIT_RETENTION = 5_000

SECRET_NAMES = {
    ".env", ".netrc", ".pgpass", ".htpasswd",
    "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519",
    "credentials", "credentials.json", "secrets.json", "service-account.json",
}
SECRET_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".jks", ".keystore", ".kdbx")
SECRET_ALLOWED = {".env.example", ".env.sample", ".env.template", ".env.dist"}
_SECRET_KEY = (
    r"(?:api[_-]?key|token|secret|password|passwd|authorization|cookie"
    r"|private[_-]?key|access[_-]?key|client[_-]?secret)"
)
SECRET_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{8,}"),
    re.compile(r"\b(?:ghp|gho|ghs|ghu)_[A-Za-z0-9]{20,}"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(rf'(?i)(["\']?{_SECRET_KEY}["\']?\s*[:=]\s*["\']?)[^\s,;"\']+'),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
)


class WorkspaceError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.message = message
        self.status = status


# -- small helpers ---------------------------------------------------------


def _utc() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def redact_text(value, limit: int = 4_000) -> str:
    if not isinstance(value, str):
        return ""
    text = value
    for pattern in SECRET_PATTERNS:
        text = pattern.sub(lambda match: match.group(1) + "[REDACTED]" if match.groups() else "[REDACTED]", text)
    return text if len(text) <= limit else text[:limit] + "\n[truncated]"


def _clamp(value, default, minimum, maximum):
    if value is None or value == "":
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise WorkspaceError("Expected a number")
    return max(minimum, min(int(value), maximum))


def _required(value, name, limit=200):
    if not isinstance(value, str) or not value.strip():
        raise WorkspaceError(f"{name} is required")
    value = value.strip()
    if len(value) > limit:
        raise WorkspaceError(f"{name} is too long")
    return value


def _optional(value, name, limit=400):
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise WorkspaceError(f"{name} must be text")
    value = value.strip()
    if not value:
        return None
    if len(value) > limit:
        raise WorkspaceError(f"{name} is too long")
    return value


def _slug(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", str(value).lower()).strip("-")
    return (slug or "project")[:60]


def _is_secret_path(path: Path) -> bool:
    name = path.name.lower()
    if name in SECRET_ALLOWED:
        return False
    if name in SECRET_NAMES:
        return True
    if any(part.lower() in {".ssh", ".aws", ".gnupg"} for part in path.parts):
        return True
    return name.endswith(SECRET_SUFFIXES)


def _tail(path, limit: int) -> tuple[str, bool]:
    path.flush()
    size = path.seek(0, os.SEEK_END)
    path.seek(max(0, size - limit))
    data = path.read()
    return data.decode("utf-8", "replace"), size > limit


def _head(path, limit: int) -> tuple[str, bool]:
    path.flush()
    size = path.seek(0, os.SEEK_END)
    path.seek(0)
    data = path.read(min(size, limit))
    return data.decode("utf-8", "replace"), size > limit


@contextmanager
def _file_lock(path: Path, timeout: float = 30.0):
    """Cross-process flock used to serialize workspace creation and commits."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise WorkspaceError("Another workspace operation holds the lock; retry shortly", 429)
                time.sleep(0.05)
        yield
    finally:
        os.close(descriptor)


class Projects:
    """Hub project registry with a short read-through cache."""

    def __init__(self, hub, ttl: float = 30.0):
        self.hub = hub
        self.ttl = max(1.0, float(ttl))
        self._lock = threading.Lock()
        self._cache = None
        self._at = 0.0

    def _fetch(self) -> list[dict]:
        if self.hub is None:
            raise WorkspaceError("Agent Hub is unavailable", 502)
        payload = self.hub.request("GET", "/api/projects")
        items = payload if isinstance(payload, list) else (payload or {}).get("projects")
        if not isinstance(items, list):
            raise WorkspaceError("Agent Hub returned no project list", 502)
        output = []
        for item in items:
            if not isinstance(item, dict):
                continue
            project_id, path = item.get("id"), item.get("path")
            if isinstance(project_id, str) and isinstance(path, str) and path.strip():
                output.append({
                    "id": project_id,
                    "path": path.strip(),
                    "name": item.get("name") or Path(path.strip()).name,
                    "default_branch": item.get("default_branch") or None,
                })
        return output

    def list(self) -> list[dict]:
        now = time.monotonic()
        with self._lock:
            if self._cache is not None and now - self._at < self.ttl:
                return self._cache
        projects = self._fetch()
        with self._lock:
            self._cache, self._at = projects, time.monotonic()
        return projects

    def get(self, project_id: str) -> dict:
        project = next((item for item in self.list() if item["id"] == project_id), None)
        if project is None:
            raise WorkspaceError(f"Unknown project: {project_id}", 404)
        return project


class WorkspaceStore:
    """Durable workspace metadata and command audit in one SQLite file."""

    def __init__(self, db_path=None, root: Path | None = None):
        configured = db_path or os.environ.get("AGENT_HUB_WORKSPACE_DB")
        self.path = Path(configured).expanduser() if configured else (
            Path.home() / ".local" / "state" / "agent-hub" / "coding-workspaces.sqlite3")
        self.root = Path(root) if root is not None else None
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
                    """
                    CREATE TABLE IF NOT EXISTS coding_workspaces (
                        workspace_id TEXT PRIMARY KEY,
                        owner_uid TEXT NOT NULL,
                        owner_email TEXT NOT NULL DEFAULT '',
                        project_id TEXT NOT NULL,
                        project_name TEXT,
                        repo_path TEXT NOT NULL,
                        path TEXT NOT NULL UNIQUE,
                        branch TEXT NOT NULL,
                        base_ref TEXT NOT NULL,
                        base_commit TEXT NOT NULL,
                        remote TEXT,
                        request_id TEXT NOT NULL,
                        fingerprint TEXT NOT NULL,
                        status TEXT NOT NULL DEFAULT 'active',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        UNIQUE(owner_uid, request_id)
                    );
                    CREATE INDEX IF NOT EXISTS coding_workspaces_owner
                        ON coding_workspaces(owner_uid, status, created_at);
                    CREATE INDEX IF NOT EXISTS coding_workspaces_path
                        ON coding_workspaces(path);
                    CREATE TABLE IF NOT EXISTS coding_workspace_audit (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        workspace_id TEXT NOT NULL,
                        owner_uid TEXT NOT NULL,
                        operation TEXT NOT NULL,
                        detail TEXT NOT NULL DEFAULT '',
                        exit_code INTEGER,
                        created_at TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS coding_workspace_audit_workspace
                        ON coding_workspace_audit(workspace_id, id);
                    """
                )
            self._ready = True

    @contextmanager
    def _connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=30)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA busy_timeout=5000")
            connection.execute("PRAGMA journal_mode=WAL")
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    @staticmethod
    def _row(row) -> dict | None:
        return dict(row) if row is not None else None

    # -- lookups -------------------------------------------------------

    def get(self, workspace_id: str) -> dict | None:
        self.initialize()
        with self._connect() as connection:
            return self._row(connection.execute(
                "SELECT * FROM coding_workspaces WHERE workspace_id=?", (workspace_id,)).fetchone())

    def by_request(self, owner_uid: str, request_id: str) -> dict | None:
        self.initialize()
        with self._connect() as connection:
            return self._row(connection.execute(
                "SELECT * FROM coding_workspaces WHERE owner_uid=? AND request_id=?",
                (owner_uid, request_id)).fetchone())

    def count_owner(self, owner_uid: str) -> int:
        self.initialize()
        with self._connect() as connection:
            return int(connection.execute(
                "SELECT COUNT(*) FROM coding_workspaces WHERE owner_uid=? AND status='active'",
                (owner_uid,)).fetchone()[0])

    def count_total(self) -> int:
        self.initialize()
        with self._connect() as connection:
            return int(connection.execute(
                "SELECT COUNT(*) FROM coding_workspaces WHERE status='active'").fetchone()[0])

    def list_owner(self, owner_uid: str, project_id: str | None,
                   limit: int, include_missing: bool = False) -> list[dict]:
        self.initialize()
        query = "SELECT * FROM coding_workspaces WHERE owner_uid=?"
        params: list = [owner_uid]
        if project_id:
            query += " AND project_id=?"
            params.append(project_id)
        if not include_missing:
            query += " AND status!='missing'"
        query += " ORDER BY created_at DESC, workspace_id DESC LIMIT ?"
        params.append(limit)
        with self._connect() as connection:
            return [dict(row) for row in connection.execute(query, params)]

    # -- mutation ------------------------------------------------------

    def create(self, record: dict, max_per_principal: int, max_total: int) -> tuple[dict, bool]:
        """Insert after validating uniqueness and quotas under one transaction."""
        self.initialize()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT * FROM coding_workspaces WHERE owner_uid=? AND request_id=?",
                (record["owner_uid"], record["request_id"])).fetchone()
            if existing is not None:
                return dict(existing), False
            clash = connection.execute(
                "SELECT workspace_id FROM coding_workspaces WHERE path=?",
                (record["path"],)).fetchone()
            if clash is not None:
                raise WorkspaceError("A workspace already uses this path", 409)
            owner_count = connection.execute(
                "SELECT COUNT(*) FROM coding_workspaces WHERE owner_uid=? AND status='active'",
                (record["owner_uid"],)).fetchone()[0]
            if owner_count >= max_per_principal:
                raise WorkspaceError(
                    f"You already have {owner_count} active coding workspaces; "
                    "the per-principal limit is reached", 429)
            total = connection.execute(
                "SELECT COUNT(*) FROM coding_workspaces WHERE status='active'").fetchone()[0]
            if total >= max_total:
                raise WorkspaceError("The host-wide coding workspace limit is reached", 429)
            columns = ", ".join(record)
            placeholders = ", ".join("?" for _ in record)
            connection.execute(
                f"INSERT INTO coding_workspaces ({columns}) VALUES ({placeholders})",
                tuple(record.values()))
            return dict(record), True

    def mark_missing(self, workspace_id: str) -> None:
        self.initialize()
        with self._connect() as connection:
            connection.execute(
                "UPDATE coding_workspaces SET status='missing', updated_at=? WHERE workspace_id=?",
                (_utc(), workspace_id))

    def reconcile(self) -> int:
        """Flag records whose directory vanished; never delete anything."""
        self.initialize()
        changed = 0
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT workspace_id, path FROM coding_workspaces WHERE status='active'").fetchall()
        for row in rows:
            if not Path(row["path"]).is_dir():
                self.mark_missing(row["workspace_id"])
                changed += 1
        return changed

    def audit(self, workspace_id: str, owner_uid: str, operation: str,
              detail: str = "", exit_code=None) -> None:
        self.initialize()
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO coding_workspace_audit(workspace_id,owner_uid,operation,detail,exit_code,created_at)"
                " VALUES (?,?,?,?,?,?)",
                (workspace_id, owner_uid, operation,
                 redact_text(detail, 2_000), exit_code, _utc()))
            connection.execute(
                "DELETE FROM coding_workspace_audit WHERE id <= (SELECT MAX(id) FROM "
                "coding_workspace_audit) - ?", (DEFAULT_AUDIT_RETENTION,))

    def audit_tail(self, workspace_id: str, limit: int = 20) -> list[dict]:
        self.initialize()
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT operation, detail, exit_code, created_at FROM coding_workspace_audit"
                " WHERE workspace_id=? ORDER BY id DESC LIMIT ?",
                (workspace_id, limit)).fetchall()
        return [dict(row) for row in rows]


class WorkspaceService:
    """MCP handlers for direct coding workspaces."""

    def __init__(self, hub, files=None, store=None, config: dict | None = None):
        config = config or {}
        self.hub = hub
        self.files = files
        self.config = config
        self.root = Path(
            config.get("workspace_root")
            or os.environ.get("AGENT_HUB_WORKTREE_ROOT")
            or Path.home() / "agent-worktrees"
        ).expanduser().resolve()
        self.store = store or WorkspaceStore(config.get("db_path"), self.root)
        self.store.initialize()
        self.projects = Projects(hub, float(config.get("project_cache_seconds") or 30))
        self.codegraph = hub_mcp_repo.Repository(hub, files, config=config.get("codegraph") or {})
        self.devloop = hub_mcp_devloop.DevLoop(self, config=config.get("devloop") or {})
        self.remote = str(config.get("remote") or "origin")
        self.fetch_on_create = config.get("fetch_on_create", True) is not False
        self.fetch_timeout = int(config.get("fetch_timeout_seconds") or DEFAULT_FETCH_TIMEOUT)
        self.max_git_output = int(config.get("max_git_output_bytes") or DEFAULT_MAX_GIT_OUTPUT)
        self.max_edit = int(config.get("max_edit_bytes") or DEFAULT_MAX_EDIT)
        self.max_file_read = int(config.get("max_read_bytes") or DEFAULT_MAX_FILE_READ)
        self.max_per_principal = int(config.get("max_workspaces_per_principal") or DEFAULT_MAX_PER_PRINCIPAL)
        self.max_total = int(config.get("max_workspaces_total") or DEFAULT_MAX_TOTAL)
        self._process_lock = threading.Lock()
        self._reconciled = False

    # -- shared validation --------------------------------------------

    def _identity(self, identity) -> dict:
        if not isinstance(identity, dict) or not isinstance(identity.get("uid"), str) or not identity["uid"]:
            raise WorkspaceError("An authenticated account is required", 401)
        return identity

    def _record(self, identity, workspace_id, *, require_path=True) -> tuple[dict, Path]:
        identity = self._identity(identity)
        workspace_id = _required(workspace_id, "workspace_id", 40)
        if not WORKSPACE_ID_RE.match(workspace_id):
            raise WorkspaceError("workspace_id is malformed", 404)
        record = self.store.get(workspace_id)
        if record is None or record["owner_uid"] != identity["uid"]:
            raise WorkspaceError("Unknown workspace", 404)
        stored = Path(record["path"]).resolve()
        if not (stored == self.root or stored.is_relative_to(self.root)):
            raise WorkspaceError("Workspace path is outside the managed root", 409)
        if require_path and not stored.is_dir():
            raise WorkspaceError("Workspace path is unavailable; it may have been removed", 409)
        if require_path and not (stored / ".git").exists():
            raise WorkspaceError("Workspace is not a Git worktree", 409)
        return record, stored

    def _resolve(self, root: Path, raw, *, must_exist=False, allow_root=False) -> Path:
        if raw is None:
            raw = ""
        if not isinstance(raw, str):
            raise WorkspaceError("path must be text")
        raw = raw.strip()
        if raw.startswith(("/", "~")) or re.match(r"^[A-Za-z]:[\\/]", raw):
            raise WorkspaceError("path must be relative to the workspace")
        if not raw and not allow_root:
            raise WorkspaceError("path is required")
        try:
            resolved = (root / raw).resolve(strict=must_exist) if raw else root
        except FileNotFoundError:
            raise WorkspaceError(f"Path not found: {raw or '.'}", 404)
        except OSError:
            raise WorkspaceError("Path could not be resolved")
        if resolved != root and not resolved.is_relative_to(root):
            raise WorkspaceError("Path escapes the workspace", 403)
        if must_exist and not resolved.exists():
            raise WorkspaceError(f"Path not found: {raw or '.'}", 404)
        return resolved

    @staticmethod
    def _relative(root: Path, path: Path) -> str:
        return path.relative_to(root).as_posix() if path != root else ""

    def _guard_secret(self, root: Path, path: Path) -> None:
        if _is_secret_path(Path(self._relative(root, path))):
            raise WorkspaceError("Credential-shaped files are not exposed by workspace tools", 403)

    # -- git -----------------------------------------------------------

    def _git(self, cwd: Path, args, timeout: float = 60, max_bytes: int | None = None) -> dict:
        limit = max_bytes or self.max_git_output
        environment = os.environ.copy()
        environment.update({
            "GIT_TERMINAL_PROMPT": "0", "GIT_PAGER": "cat", "PAGER": "cat",
            "GIT_OPTIONAL_LOCKS": "0", "LC_ALL": "C", "LANG": "C",
        })
        started = time.monotonic()
        try:
            with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
                process = subprocess.Popen(
                    ["git", "-C", str(cwd), *args],
                    stdin=subprocess.DEVNULL, stdout=out, stderr=err,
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
                stdout, stdout_cut = _head(out, limit)
                stderr, stderr_cut = _tail(err, 8_000)
        except FileNotFoundError:
            raise WorkspaceError("git is not installed on this host", 500)
        return {
            "argv": ["git", *args],
            "exit_code": process.returncode,
            "timed_out": timed_out,
            "duration_ms": int((time.monotonic() - started) * 1000),
            "stdout": redact_text(stdout, limit),
            "stderr": redact_text(stderr, 8_000),
            "truncated": stdout_cut or stderr_cut,
        }

    def _git_ok(self, cwd: Path, args, timeout: float = 60, max_bytes: int | None = None) -> str:
        result = self._git(cwd, args, timeout=timeout, max_bytes=max_bytes)
        if result["exit_code"] != 0 or result["timed_out"]:
            detail = (result["stderr"] or result["stdout"]).strip()[:400]
            raise WorkspaceError(f"git {' '.join(args[:2])} failed: {detail}", 409)
        return result["stdout"]

    def _rev(self, cwd: Path, ref: str) -> str | None:
        if not isinstance(ref, str) or not ref.strip() or ref.startswith("-"):
            return None
        result = self._git(cwd, ["rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}"],
                           timeout=20, max_bytes=4_000)
        if result["exit_code"] != 0:
            return None
        value = result["stdout"].strip()
        return value if re.fullmatch(r"[0-9a-f]{40,64}", value) else None

    def _has_ref(self, cwd: Path, ref: str) -> bool:
        return self._git(cwd, ["show-ref", "--verify", "--quiet", ref], timeout=20).get("exit_code") == 0

    def _is_main_worktree(self, path: Path) -> bool:
        dot_git = path / ".git"
        if not dot_git.is_dir():
            return False
        top = self._git(path, ["rev-parse", "--show-toplevel"], timeout=20, max_bytes=8_000)
        if top["exit_code"] != 0:
            return False
        return Path(top["stdout"].strip()).resolve() == path

    def _remote_default_branch(self, repo: Path, project: dict) -> tuple[str | None, str]:
        remote = self.remote
        result = self._git(repo, ["ls-remote", "--symref", remote, "HEAD"], timeout=self.fetch_timeout, max_bytes=8_000)
        if result["exit_code"] == 0:
            for line in result["stdout"].splitlines():
                match = re.match(r"^ref:\s+refs/heads/(\S+)\s+HEAD$", line.strip())
                if match and BRANCH_RE.match(match.group(1)):
                    return match.group(1), "remote_head"
        symbolic = self._git(repo, ["symbolic-ref", "--short", f"refs/remotes/{remote}/HEAD"],
                             timeout=20, max_bytes=4_000)
        if symbolic["exit_code"] == 0:
            value = symbolic["stdout"].strip()
            if value.startswith(f"{remote}/"):
                value = value[len(remote) + 1:]
            if BRANCH_RE.match(value):
                return value, "remote_tracking"
        if project.get("default_branch") and BRANCH_RE.match(project["default_branch"]):
            return project["default_branch"], "project_default_branch"
        return None, "local_head"

    def _resolve_base(self, repo: Path, project: dict, base_ref: str | None) -> dict:
        if base_ref:
            if base_ref.startswith("-"):
                raise WorkspaceError("base_ref must not start with a dash")
            commit = self._rev(repo, base_ref)
            if commit is None:
                raise WorkspaceError(f"base_ref does not resolve to a commit: {base_ref}", 409)
            return {"ref": base_ref, "commit": commit, "source": "requested",
                    "branch": None, "stale_possible": False}
        branch, source = self._remote_default_branch(repo, project)
        fetched = False
        stale = False
        if branch:
            remote_ref = f"refs/remotes/{self.remote}/{branch}"
            if self.fetch_on_create and self._has_remote(repo):
                fetch = self._git(
                    repo,
                    ["fetch", "--no-tags", "--no-prune", self.remote,
                     f"refs/heads/{branch}:{remote_ref}"],
                    timeout=self.fetch_timeout, max_bytes=8_000)
                fetched = fetch["exit_code"] == 0 and not fetch["timed_out"]
                stale = not fetched
            commit = self._rev(repo, remote_ref)
            if commit:
                return {"ref": f"{self.remote}/{branch}", "commit": commit, "source": source,
                        "branch": branch, "stale_possible": stale, "fetched": fetched}
        commit = self._rev(repo, "HEAD")
        if commit is None:
            raise WorkspaceError("Could not resolve a base commit for this project", 409)
        current = self._git(repo, ["rev-parse", "--abbrev-ref", "HEAD"], timeout=20, max_bytes=1_000)
        return {"ref": "HEAD", "commit": commit, "source": "local_head",
                "branch": current["stdout"].strip() if current["exit_code"] == 0 else None,
                "stale_possible": False}

    def _has_remote(self, repo: Path) -> bool:
        result = self._git(repo, ["remote"], timeout=20, max_bytes=8_000)
        return result["exit_code"] == 0 and self.remote in result["stdout"].split()

    def _snapshot(self, root: Path, base_commit: str | None = None) -> dict:
        head = self._rev(root, "HEAD")
        branch_result = self._git(root, ["rev-parse", "--abbrev-ref", "HEAD"], timeout=20, max_bytes=1_000)
        branch = branch_result["stdout"].strip() if branch_result["exit_code"] == 0 else None
        status = self._git(root, ["status", "--porcelain=v2", "--branch", "--untracked-files=normal", "-z"],
                           timeout=30, max_bytes=200_000)
        snapshot = {
            "head_commit": head,
            "branch": branch,
            "detached": branch == "HEAD" if branch else None,
            "clean": None,
            "changed_files": 0,
            "staged": 0,
            "modified": 0,
            "untracked": 0,
            "deleted": 0,
            "ahead": None,
            "behind": None,
            "upstream": None,
        }
        counts = {"staged": 0, "modified": 0, "untracked": 0, "deleted": 0}
        if status["exit_code"] == 0:
            for line in status["stdout"].split("\x00"):
                if not line:
                    continue
                if line.startswith("# branch.upstream "):
                    snapshot["upstream"] = line[len("# branch.upstream "):]
                elif line.startswith("# branch.ab "):
                    match = re.match(r"# branch\.ab \+(\d+) -(\d+)", line)
                    if match:
                        snapshot["ahead"], snapshot["behind"] = int(match.group(1)), int(match.group(2))
                elif line.startswith("1 ") or line.startswith("2 "):
                    fields = line.split(" ")
                    xy = fields[1] if len(fields) > 1 else ".."
                    counts["staged"] += int(xy[0] not in ".?")
                    if xy[1] in {"D", "d"}:
                        counts["deleted"] += 1
                    elif xy[1] not in ".?":
                        counts["modified"] += 1
                elif line.startswith("u "):
                    counts["modified"] += 1
                elif line.startswith("? "):
                    counts["untracked"] += 1
            snapshot.update(counts)
            snapshot["changed_files"] = sum(counts.values())
            snapshot["clean"] = snapshot["changed_files"] == 0
        if base_commit:
            counts_result = self._git(root, ["rev-list", "--left-right", "--count",
                                             f"{base_commit}...HEAD"], timeout=30, max_bytes=1_000)
            if counts_result["exit_code"] == 0 and counts_result["stdout"].split():
                try:
                    left, right = counts_result["stdout"].split()[:2]
                    snapshot["commits_behind_base"], snapshot["commits_ahead_of_base"] = int(left), int(right)
                except (TypeError, ValueError):
                    pass
        return snapshot

    def _describe(self, record: dict, check_git: bool = True) -> dict:
        root = Path(record["path"])
        exists = root.is_dir() and (root / ".git").exists()
        output = {
            "workspace_id": record["workspace_id"],
            "owner_uid": record["owner_uid"],
            "project_id": record["project_id"],
            "project_name": record.get("project_name"),
            "path": record["path"],
            "branch": record["branch"],
            "base_ref": record["base_ref"],
            "base_commit": record["base_commit"],
            "remote": record.get("remote"),
            "status": record["status"],
            "exists": exists,
            "created_at": record["created_at"],
            "updated_at": record["updated_at"],
        }
        if check_git and exists:
            snapshot = self._snapshot(root, record["base_commit"])
            output.update(snapshot)
        elif not exists:
            output["clean"] = None
        return output

    # -- creation ------------------------------------------------------

    def create_coding_workspace(self, args, identity):
        identity = self._identity(identity)
        project_id = _required(args.get("project_id"), "project_id", 200)
        base_ref = _optional(args.get("base_ref"), "base_ref", 400)
        branch = _optional(args.get("branch"), "branch", 200)
        request_id = _optional(args.get("request_id"), "request_id", 100) or uuid.uuid4().hex
        if not REQUEST_ID_RE.match(request_id):
            raise WorkspaceError("request_id must be 8-100 letters, digits, underscore or dash")
        fingerprint = hashlib.sha256(json.dumps(
            {"project_id": project_id, "base_ref": base_ref, "branch": branch},
            sort_keys=True).encode("utf-8")).hexdigest()

        with self._process_lock, _file_lock(self.store.path.parent / "workspace-create.lock"):
            existing = self.store.by_request(identity["uid"], request_id)
            if existing is not None:
                if existing["fingerprint"] != fingerprint:
                    raise WorkspaceError(
                        "request_id was already used with different workspace parameters", 409)
                described = self._describe(existing)
                described["idempotent"] = True
                return described

            project = self.projects.get(project_id)
            repo = Path(project["path"]).expanduser()
            if not repo.is_absolute():
                raise WorkspaceError("Project checkout path is not absolute", 500)
            repo = repo.resolve()
            if not repo.is_dir():
                raise WorkspaceError(f"Project checkout is not available: {project_id}", 409)
            if not self._is_main_worktree(repo):
                raise WorkspaceError(
                    "Project checkout is not the main Git worktree; register the parent repository", 409)

            resolved_base = self._resolve_base(repo, project, base_ref)
            branch_name = branch or (
                f"hub-ws/{_slug(project.get('name') or repo.name)}-{uuid.uuid4().hex[:10]}")
            if not BRANCH_RE.match(branch_name) or ".." in branch_name or branch_name.endswith("/"):
                raise WorkspaceError("branch is not a valid Git branch name")
            if self._has_ref(repo, f"refs/heads/{branch_name}"):
                raise WorkspaceError(f"Local branch already exists: {branch_name}", 409)
            if self._has_ref(repo, f"refs/remotes/{self.remote}/{branch_name}"):
                raise WorkspaceError(f"Remote branch already exists: {branch_name}", 409)

            workspace_id = "ws-" + uuid.uuid4().hex[:16]
            slug = _slug(project.get("name") or repo.name)
            target = (self.root / slug / f"coding-{workspace_id[3:]}").resolve()
            if not target.is_relative_to(self.root):
                raise WorkspaceError("Workspace path escapes the managed root", 500)
            if os.path.lexists(target):
                raise WorkspaceError("Workspace path already exists", 409)
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(target.parent, 0o700)
            except OSError:
                pass

            created = self._git(
                repo,
                ["worktree", "add", "--no-track", "-b", branch_name, str(target),
                 resolved_base["commit"]],
                timeout=180, max_bytes=8_000)
            if created["exit_code"] != 0 or created["timed_out"]:
                detail = (created["stderr"] or created["stdout"]).strip()[:500]
                raise WorkspaceError(f"git worktree add failed: {detail}", 409)

            now = _utc()
            record = {
                "workspace_id": workspace_id,
                "owner_uid": identity["uid"],
                "owner_email": identity.get("email") or "",
                "project_id": project_id,
                "project_name": project.get("name"),
                "repo_path": str(repo),
                "path": str(target),
                "branch": branch_name,
                "base_ref": resolved_base["ref"],
                "base_commit": resolved_base["commit"],
                "remote": self.remote,
                "request_id": request_id,
                "fingerprint": fingerprint,
                "status": "active",
                "created_at": now,
                "updated_at": now,
            }
            record, _created = self.store.create(record, self.max_per_principal, self.max_total)
            self._register_lifecycle(record)
            self.store.audit(workspace_id, identity["uid"], "create",
                             f"project={project_id} base={resolved_base['ref']} branch={branch_name}")
            described = self._describe(record)
            described["idempotent"] = False
            described["base_source"] = resolved_base["source"]
            described["base_fetched"] = resolved_base.get("fetched", False)
            described["stale_possible"] = resolved_base.get("stale_possible", False)
            return described

    def _register_lifecycle(self, record: dict) -> None:
        """Record ownership in the worktree lifecycle ledger when available."""
        try:
            import worktree_lifecycle as lifecycle

            lifecycle.register_worktree(
                record["workspace_id"], record["project_id"], record["path"],
                base_commit=record["base_commit"])
        except Exception:
            # The lifecycle service is owned by another component and is
            # optional here; a missing ledger must not fail workspace creation.
            pass

    # -- listing -------------------------------------------------------

    def list_coding_workspaces(self, args, identity):
        identity = self._identity(identity)
        if not self._reconciled:
            self.store.reconcile()
            self._reconciled = True
        project_id = _optional(args.get("project_id"), "project_id", 200)
        limit = _clamp(args.get("limit"), 20, 1, 50)
        check_dirty = args.get("check_dirty") is not False
        include_missing = args.get("include_missing") is True
        records = self.store.list_owner(identity["uid"], project_id, limit, include_missing)
        return {
            "workspaces": [self._describe(record, check_git=check_dirty) for record in records],
            "returned": len(records),
            "limit": limit,
            "note": "Workspaces are never deleted automatically; removal is a deliberate human action.",
        }

    def get_coding_workspace(self, args, identity):
        record, _root = self._record(identity, args.get("workspace_id"), require_path=False)
        described = self._describe(record)
        described["recent_operations"] = self.store.audit_tail(record["workspace_id"], 10)
        return described

    # -- shell ---------------------------------------------------------

    def run_workspace_command(self, args, identity):
        identity = self._identity(identity)
        record, root = self._record(identity, args.get("workspace_id"))
        if self.files is None:
            raise WorkspaceError("Shell access is disabled for this gateway", 403)
        command = _required(args.get("command"), "command", 20_000)
        if not command.strip():
            raise WorkspaceError("command is required")
        result = self.files.run({
            "command": command,
            "cwd": str(root),
            "timeout_seconds": args.get("timeout_seconds"),
        })
        self.store.audit(record["workspace_id"], identity["uid"], "command",
                         command, result.get("exit_code"))
        result.update({
            "workspace_id": record["workspace_id"],
            "workspace_path": str(root),
            "sandbox": "none",
        })
        return result

    # -- worktree-scoped CodeGraph --------------------------------------

    def _check_codegraph_path(self, root: Path, *, initialize=False):
        # Never follow a user-created symlink for the CodeGraph database.
        index = root / ".codegraph"
        if index.is_symlink():
            raise WorkspaceError("Workspace CodeGraph index must not be a symlink", 403)
        if initialize:
            # Slash suffix matches directory-only .gitignore patterns even
            # before the index directory exists (no writes to check this).
            try:
                ignored = subprocess.run(
                    ["git", "-C", str(root), "check-ignore", "-q", "--", ".codegraph/"],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, timeout=10).returncode == 0
            except (OSError, subprocess.TimeoutExpired):
                ignored = False
            if not ignored:
                raise WorkspaceError(
                    "Before initializing CodeGraph, add .codegraph/ to the worktree .gitignore", 409)

    def workspace_codegraph_status(self, args, identity):
        record, root = self._record(identity, args.get("workspace_id"))
        self._check_codegraph_path(root)
        payload = self.codegraph.get_codegraph_status(
            {"project_id": record["project_id"]}, workspace_root=root)
        payload["workspace_id"] = record["workspace_id"]
        payload["head_commit"] = self._git_ok(root, ["rev-parse", "HEAD"]).strip()
        payload["source"] = "coding_worktree"
        return payload

    def workspace_codegraph(self, args, identity):
        identity = self._identity(identity)
        record, root = self._record(identity, args.get("workspace_id"))
        initialize = args.get("initialize_if_missing") is True
        if initialize and "hub:write" not in identity.get("scopes", []):
            raise WorkspaceError("CodeGraph initialization requires hub:write", 403)
        self._check_codegraph_path(root, initialize=initialize)
        query = {key: value for key, value in args.items() if key != "workspace_id"}
        query["project_id"] = record["project_id"]
        payload = self.codegraph.get_codegraph(query, workspace_root=root)
        payload["workspace_id"] = record["workspace_id"]
        payload["head_commit"] = self._git_ok(root, ["rev-parse", "HEAD"]).strip()
        payload["source"] = "coding_worktree"
        return payload

    # -- bounded solo-development tools -------------------------------

    def workspace_run_check(self, args, identity):
        return self.devloop.workspace_run_check(args, identity)

    def workspace_check_result(self, args, identity):
        return self.devloop.workspace_check_result(args, identity)

    def workspace_browser_smoke(self, args, identity):
        return self.devloop.workspace_browser_smoke(args, identity)

    def workspace_release_snapshot(self, args, identity):
        return self.devloop.workspace_release_snapshot(args, identity)

    # -- git tools -----------------------------------------------------

    def workspace_git_status(self, args, identity):
        record, root = self._record(identity, args.get("workspace_id"))
        files_limit = _clamp(args.get("files_limit"), 50, 0, 200)
        snapshot = self._snapshot(root, record["base_commit"])
        files = []
        if files_limit:
            status = self._git(root, ["status", "--porcelain=v2", "--untracked-files=normal", "-z"],
                               timeout=30, max_bytes=200_000)
            if status["exit_code"] == 0:
                for line in status["stdout"].split("\x00"):
                    if not line:
                        continue
                    if line.startswith("1 "):
                        fields = line.split(" ", 8)
                        files.append({"status": fields[1], "path": fields[-1]})
                    elif line.startswith("2 "):
                        fields = line.split(" ", 9)
                        files.append({"status": fields[1], "path": fields[-1]})
                    elif line.startswith("u "):
                        files.append({"status": "unmerged", "path": line.split(" ", 10)[-1]})
                    elif line.startswith("? "):
                        files.append({"status": "untracked", "path": line[2:]})
                    if len(files) >= files_limit:
                        break
        snapshot.update({
            "workspace_id": record["workspace_id"],
            "base_commit": record["base_commit"],
            "files": files,
            "files_truncated": len(files) >= files_limit and files_limit > 0,
        })
        return snapshot

    def workspace_git_diff(self, args, identity):
        record, root = self._record(identity, args.get("workspace_id"))
        path = _optional(args.get("path"), "path", 4_000)
        staged = args.get("staged") is True
        unified = _clamp(args.get("unified"), 3, 0, 20)
        base = _optional(args.get("base"), "base", 200)
        argv = ["diff", "--no-color", "--no-ext-diff", f"--unified={unified}"]
        if staged:
            argv.append("--staged")
        if base:
            commit = self._rev(root, record["base_commit"] if base == "@base" else base)
            if commit is None:
                raise WorkspaceError(f"base does not resolve to a commit: {base}", 409)
            argv.append(commit)
        if path:
            target = self._resolve(root, path)
            self._guard_secret(root, target)
            argv.extend(["--", self._relative(root, target)])
        result = self._git(root, argv, timeout=60, max_bytes=self.max_git_output)
        if result["exit_code"] not in (0, 1) or result["timed_out"]:
            raise WorkspaceError(f"git diff failed: {result['stderr'][:400]}", 409)
        return {
            "workspace_id": record["workspace_id"],
            "path": path,
            "staged": staged,
            "base_commit": record["base_commit"],
            "diff": result["stdout"],
            "truncated": result["truncated"],
            "empty": result["stdout"].strip() == "",
        }

    def workspace_git_log(self, args, identity):
        record, root = self._record(identity, args.get("workspace_id"))
        limit = _clamp(args.get("limit"), 20, 1, 100)
        path = _optional(args.get("path"), "path", 4_000)
        argv = ["log", f"-n{limit}", "--no-color", "--format=%H%x00%h%x00%an%x00%ae%x00%aI%x00%s%x00"]
        if path:
            target = self._resolve(root, path)
            self._guard_secret(root, target)
            argv.extend(["--", self._relative(root, target)])
        result = self._git(root, argv, timeout=45, max_bytes=self.max_git_output)
        if result["exit_code"] != 0:
            raise WorkspaceError(f"git log failed: {result['stderr'][:400]}", 409)
        commits = []
        fields = result["stdout"].split("\x00")
        for index in range(0, len(fields) - 6, 7):
            sha, short, author, email, date, subject = fields[index:index + 6]
            if not sha.strip():
                continue
            commits.append({
                "commit": sha.strip(), "short": short.strip(), "author": author,
                "email": email, "date": date, "subject": subject,
            })
        return {
            "workspace_id": record["workspace_id"],
            "branch": record["branch"],
            "commits": commits,
            "returned": len(commits),
            "truncated": result["truncated"] or len(commits) >= limit,
        }

    def workspace_git_branch(self, args, identity):
        record, root = self._record(identity, args.get("workspace_id"))
        local = self._git(
            root, ["branch", "--list", "--format=%(refname:short)%00%(objectname)%00%(HEAD)"],
            timeout=20, max_bytes=40_000)
        if local["exit_code"] != 0:
            raise WorkspaceError(f"git branch failed: {local['stderr'][:400]}", 409)
        branches = []
        for line in local["stdout"].splitlines():
            parts = line.split("\x00")
            if len(parts) < 3 or not parts[0].strip():
                continue
            branches.append({"name": parts[0], "commit": parts[1], "current": parts[2] == "*"})
        return {
            "workspace_id": record["workspace_id"],
            "branch": record["branch"],
            "branches": branches[:200],
            "truncated": len(branches) > 200,
        }

    def workspace_git_commit(self, args, identity):
        identity = self._identity(identity)
        record, root = self._record(identity, args.get("workspace_id"))
        message = _required(args.get("message"), "message", 20_000)
        files = args.get("files")
        if not isinstance(files, list) or not files:
            raise WorkspaceError("files must be a non-empty array of workspace-relative paths")
        if len(files) > 200:
            raise WorkspaceError("At most 200 files may be committed at once")
        expected_head = _optional(args.get("expected_head"), "expected_head", 100)
        current_head = self._rev(root, "HEAD")
        if expected_head and current_head != expected_head:
            raise WorkspaceError(
                f"HEAD changed since it was read (expected {expected_head}, found {current_head})", 409)
        relative_paths = []
        for raw in files:
            target = self._resolve(root, raw)
            relative = self._relative(root, target)
            if not relative or relative == ".git" or relative.startswith(".git/"):
                raise WorkspaceError("Cannot commit Git metadata")
            self._guard_secret(root, target)
            if target.is_dir():
                raise WorkspaceError(f"files must be regular files, not directories: {relative}")
            if not target.exists():
                tracked = self._git(root, ["ls-files", "--error-unmatch", "--", relative], timeout=20)
                if tracked["exit_code"] != 0:
                    raise WorkspaceError(f"Path not found: {relative}", 404)
            if relative not in relative_paths:
                relative_paths.append(relative)

        lock_path = self.store.path.parent / "workspace-commit.lock"
        with _file_lock(lock_path):
            if expected_head:
                fresh = self._rev(root, "HEAD")
                if fresh != expected_head:
                    raise WorkspaceError("HEAD changed while committing; retry", 409)
            staged = self._git(root, ["add", "-A", "--", *relative_paths], timeout=60)
            if staged["exit_code"] != 0:
                raise WorkspaceError(f"git add failed: {staged['stderr'][:400]}", 409)
            pending = self._git(root, ["diff", "--cached", "--name-only", "-z", "--", *relative_paths],
                                timeout=30, max_bytes=100_000)
            if pending["exit_code"] != 0 or not pending["stdout"].strip("\x00 \n"):
                raise WorkspaceError("Nothing staged for the requested paths", 409)
            committed = self._git(root, ["commit", "-m", message, "--", *relative_paths], timeout=120)
            if committed["exit_code"] != 0 or committed["timed_out"]:
                detail = (committed["stdout"] + committed["stderr"]).strip()[:500]
                raise WorkspaceError(f"git commit failed: {detail}", 409)
            new_head = self._rev(root, "HEAD")
        self.store.audit(record["workspace_id"], identity["uid"], "commit",
                         f"{new_head} {', '.join(relative_paths)}", 0)
        return {
            "workspace_id": record["workspace_id"],
            "commit": new_head,
            "previous_commit": current_head,
            "branch": record["branch"],
            "files": relative_paths,
            "message": message,
            "output": redact_text(committed["stdout"], 4_000),
        }

    def workspace_git_fetch(self, args, identity):
        identity = self._identity(identity)
        record, root = self._record(identity, args.get("workspace_id"))
        remote = _optional(args.get("remote"), "remote", 100) or self.remote
        if remote.startswith("-"):
            raise WorkspaceError("remote must not start with a dash")
        branch = _optional(args.get("branch"), "branch", 200)
        if branch and not BRANCH_RE.match(branch):
            raise WorkspaceError("branch is not a valid Git branch name")
        if not self._has_remote_named(root, remote):
            raise WorkspaceError(f"Unknown remote: {remote}", 409)
        remote_ref = f"refs/remotes/{remote}/{branch}" if branch else None
        before = self._rev(root, remote_ref) if remote_ref else None
        argv = ["fetch", "--no-tags", "--no-prune", remote]
        if branch:
            argv.append(f"refs/heads/{branch}:{remote_ref}")
        result = self._git(root, argv, timeout=self.fetch_timeout, max_bytes=8_000)
        if result["exit_code"] != 0 or result["timed_out"]:
            raise WorkspaceError(f"git fetch failed: {(result['stderr'] or result['stdout'])[:400]}", 409)
        after = self._rev(root, remote_ref) if remote_ref else None
        self.store.audit(record["workspace_id"], identity["uid"], "fetch",
                         f"{remote} {branch or 'default'}", 0)
        return {
            "workspace_id": record["workspace_id"],
            "remote": remote,
            "branch": branch,
            "before": before,
            "after": after,
            "updated": bool(before and after and before != after),
        }

    def _has_remote_named(self, root: Path, name: str) -> bool:
        result = self._git(root, ["remote"], timeout=20, max_bytes=8_000)
        return result["exit_code"] == 0 and name in result["stdout"].split()

    # -- file tools ----------------------------------------------------

    def workspace_list_files(self, args, identity):
        record, root = self._record(identity, args.get("workspace_id"))
        base = self._resolve(root, args.get("path") or "", must_exist=True, allow_root=True)
        if not base.is_dir():
            raise WorkspaceError("path must be a directory")
        depth = _clamp(args.get("depth"), 1, 1, 10)
        limit = _clamp(args.get("limit"), 200, 1, 500)
        offset = _clamp(args.get("offset"), 0, 0, 100_000)
        pattern = _optional(args.get("glob"), "glob", 500)
        kind = args.get("kind") or "all"
        if kind not in {"all", "file", "directory"}:
            raise WorkspaceError("kind must be all, file or directory")
        include_hidden = args.get("include_hidden") is True
        include_symlinks = args.get("include_symlinks") is not False

        entries, scanned, truncated = [], 0, False
        stack = [(base, 1, "")]
        while stack and not truncated:
            directory, level, prefix = stack.pop()
            try:
                with os.scandir(directory) as scan:
                    children = sorted(scan, key=lambda entry: entry.name)
            except OSError:
                continue
            subdirectories = []
            for entry in children:
                scanned += 1
                if scanned > 20_000:
                    truncated = True
                    break
                name = entry.name
                if (not include_hidden and name.startswith(".")) or name == ".git":
                    continue
                relative = f"{prefix}{name}"
                is_link = entry.is_symlink()
                if is_link and not include_symlinks:
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                is_directory = entry.is_dir(follow_symlinks=False)
                item_kind = "directory" if is_directory else "file"
                if kind != "all" and item_kind != kind:
                    matched = False
                elif pattern:
                    import fnmatch
                    matched = fnmatch.fnmatchcase(relative, pattern) or fnmatch.fnmatchcase(name, pattern)
                else:
                    matched = True
                if matched:
                    inside = None
                    if is_link:
                        try:
                            inside = Path(entry.path).resolve().is_relative_to(root)
                        except (OSError, RuntimeError):
                            inside = False
                    entries.append({
                        "path": relative,
                        "name": name,
                        "type": item_kind,
                        "size": None if is_directory else info.st_size,
                        "symlink": is_link,
                        "symlink_target_inside_workspace": inside,
                        "sensitive": _is_secret_path(Path(relative)),
                    })
                if is_directory and not is_link and level < depth:
                    subdirectories.append((Path(entry.path), level + 1, f"{relative}/"))
            stack.extend(reversed(subdirectories))
        page = entries[offset:offset + limit]
        return {
            "workspace_id": record["workspace_id"],
            "path": self._relative(root, base),
            "depth": depth,
            "kind": kind,
            "entries": page,
            "returned": len(page),
            "offset": offset,
            "limit": limit,
            "truncated": truncated or offset + len(page) < len(entries),
        }

    def workspace_read_file(self, args, identity):
        record, root = self._record(identity, args.get("workspace_id"))
        path = self._resolve(root, args.get("path"), must_exist=True)
        self._guard_secret(root, path)
        if not path.is_file():
            raise WorkspaceError("path is not a regular file")
        if self.files is None:
            raise WorkspaceError("File access is disabled for this gateway", 403)
        result = self.files.read({
            "path": str(path),
            "offset": args.get("offset"),
            "limit": args.get("limit"),
        })
        raw = path.read_bytes()
        result.update({
            "workspace_id": record["workspace_id"],
            "path": self._relative(root, path),
            "sha256": _sha256(raw),
            "sensitive": False,
        })
        return result

    def workspace_edit_file(self, args, identity):
        identity = self._identity(identity)
        record, root = self._record(identity, args.get("workspace_id"))
        path = self._resolve(root, args.get("path"), must_exist=True)
        self._guard_secret(root, path)
        if not path.is_file():
            raise WorkspaceError("path is not a regular file")
        if not os.access(path, os.W_OK):
            raise WorkspaceError("file is not writable by the gateway user", 403)
        raw = path.read_bytes()
        if len(raw) > self.max_edit:
            raise WorkspaceError(f"file exceeds the {self.max_edit} byte edit limit", 413)
        try:
            before_text = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise WorkspaceError("Binary or non-UTF-8 files cannot be edited", 415)
        before_hash = _sha256(raw)
        expected = args.get("expected_sha256")
        if expected is not None:
            if not isinstance(expected, str) or not re.fullmatch(r"[A-Fa-f0-9]{64}", expected.strip()):
                raise WorkspaceError("expected_sha256 must be a 64-character hex digest")
            if expected.strip().lower() != before_hash:
                raise WorkspaceError("File changed since it was read; re-read and retry", 409)

        edits = args.get("edits")
        if not isinstance(edits, list) or not edits:
            raise WorkspaceError("edits must be a non-empty array")
        if len(edits) > 50:
            raise WorkspaceError("At most 50 edits are allowed")
        after_text = before_text
        applied = []
        for index, edit in enumerate(edits):
            if not isinstance(edit, dict):
                raise WorkspaceError(f"edits[{index}] must be an object")
            old, new = edit.get("old_string"), edit.get("new_string")
            if not isinstance(old, str) or not old:
                raise WorkspaceError(f"edits[{index}].old_string is required")
            if not isinstance(new, str):
                raise WorkspaceError(f"edits[{index}].new_string must be text")
            if old == new:
                raise WorkspaceError(f"edits[{index}] does not change anything")
            if len(old) > self.max_edit or len(new) > self.max_edit:
                raise WorkspaceError(f"edits[{index}] is too large", 413)
            replace_all = edit.get("replace_all") is True
            occurrences = after_text.count(old)
            if occurrences == 0:
                raise WorkspaceError(f"edits[{index}].old_string was not found", 409)
            if occurrences > 1 and not replace_all:
                raise WorkspaceError(
                    f"edits[{index}].old_string is ambiguous ({occurrences} matches); "
                    "add context or set replace_all", 409)
            replaced = occurrences if replace_all else 1
            after_text = after_text.replace(old, new) if replace_all else after_text.replace(old, new, 1)
            applied.append({"index": index, "replacements": replaced})

        after_raw = after_text.encode("utf-8")
        if len(after_raw) > self.max_edit:
            raise WorkspaceError(f"edited file would exceed the {self.max_edit} byte limit", 413)
        after_hash = _sha256(after_raw)
        relative = self._relative(root, path)
        import difflib
        diff = redact_text("".join(difflib.unified_diff(
            before_text.splitlines(keepends=True),
            after_text.splitlines(keepends=True),
            fromfile=f"a/{relative}", tofile=f"b/{relative}", n=3)), 20_000)
        changed = before_text != after_text
        dry_run = args.get("dry_run") is True
        result = {
            "workspace_id": record["workspace_id"],
            "path": relative,
            "changed": changed,
            "dry_run": dry_run,
            "applied": applied,
            "sha256_before": before_hash,
            "sha256_after": after_hash,
            "bytes_before": len(raw),
            "bytes_after": len(after_raw),
            "diff": diff,
        }
        if not changed or dry_run:
            result["written"] = False
            return result
        if self.files is not None and hasattr(self.files, "atomic_write"):
            info = path.stat()
            self.files.atomic_write(path, after_raw, info.st_mode & 0o777, (info.st_uid, info.st_gid))
        else:
            handle, temporary = tempfile.mkstemp(dir=str(path.parent), prefix=".mcp-workspace-")
            try:
                with os.fdopen(handle, "wb") as stream:
                    stream.write(after_raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.chmod(temporary, path.stat().st_mode & 0o777)
                os.replace(temporary, path)
            except BaseException:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass
                raise
        self.store.audit(record["workspace_id"], identity["uid"], "edit", relative, 0)
        result["written"] = True
        return result

    def workspace_create_file(self, args, identity):
        """Create a new UTF-8 file without clobbering an existing path.

        Atomic hard-link publication avoids the overwrite race of os.replace.
        Parents are confined by _resolve and are created only after dry-run.
        """
        identity = self._identity(identity)
        record, root = self._record(identity, args.get("workspace_id"))
        path = self._resolve(root, _required(args.get("path"), "path", 4000))
        self._guard_secret(root, path)
        relative = self._relative(root, path)
        if ".git" in Path(relative).parts:
            raise WorkspaceError("Git metadata cannot be created through workspace tools", 403)
        if path.exists() or path.is_symlink():
            raise WorkspaceError("File already exists; use workspace_edit_file", 409)
        content = args.get("content")
        if not isinstance(content, str):
            raise WorkspaceError("content must be UTF-8 text")
        if "\x00" in content:
            raise WorkspaceError("Binary files cannot be created", 415)
        raw = content.encode("utf-8")
        if len(raw) > self.max_edit:
            raise WorkspaceError(f"file exceeds the {self.max_edit} byte limit", 413)
        dry_run = args.get("dry_run") is True
        result = {
            "workspace_id": record["workspace_id"],
            "path": relative,
            "bytes": len(raw),
            "sha256": _sha256(raw),
            "dry_run": dry_run,
            "written": False,
        }
        if dry_run:
            return result
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            handle, temporary = tempfile.mkstemp(dir=str(path.parent), prefix=".mcp-create-")
            try:
                with os.fdopen(handle, "wb") as stream:
                    os.fchmod(stream.fileno(), 0o644)
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                # Never overwrite a concurrent file creation.
                os.link(temporary, path, follow_symlinks=False)
            finally:
                os.unlink(temporary)
        except FileExistsError:
            raise WorkspaceError("File was created concurrently; re-read and retry", 409)
        except OSError as error:
            raise WorkspaceError(f"Could not create file: {error.strerror or 'I/O error'}", 500)
        self.store.audit(record["workspace_id"], identity["uid"], "create_file", relative, 0)
        result["written"] = True
        return result

    def workspace_search_files(self, args, identity):
        record, root = self._record(identity, args.get("workspace_id"))
        import shutil
        rg = shutil.which("rg")
        if not rg:
            raise WorkspaceError("ripgrep is not installed on this host", 500)
        query = _optional(args.get("query"), "query", 1_000)
        pattern = _optional(args.get("glob"), "glob", 500)
        limit = _clamp(args.get("max_results"), 50, 1, 200)
        base = self._resolve(root, args.get("path") or "", must_exist=True, allow_root=True)
        if not base.is_dir():
            raise WorkspaceError("path must be a directory")
        command = [rg, "--no-config", "--max-filesize", "2M", "--max-count", "20",
                   "--max-columns", "400", "--max-columns-preview"]
        if query:
            command += ["--json", "-e", query]
            if not args.get("case_sensitive"):
                command.append("--ignore-case")
        else:
            command.append("--files")
        if pattern:
            command += ["--glob", pattern]
        command += ["--", str(base)] if query else [str(base)]
        try:
            completed = subprocess.run(command, capture_output=True, timeout=30, cwd=str(root),
                                       env={**os.environ, "LC_ALL": "C"})
        except subprocess.TimeoutExpired:
            raise WorkspaceError("Search timed out; narrow the path or glob", 408)
        if completed.returncode not in (0, 1):
            raise WorkspaceError(completed.stderr.decode("utf-8", "replace")[:400] or "Search failed", 500)
        text = completed.stdout.decode("utf-8", "replace")
        matches, files = [], []
        if query:
            for line in text.splitlines():
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if event.get("type") != "match":
                    continue
                data = event.get("data") or {}
                absolute = (data.get("path") or {}).get("text") or ""
                relative = self._relative(root, Path(absolute)) if absolute else ""
                snippet = ((data.get("lines") or {}).get("text") or "").rstrip("\n")[:500]
                matches.append({"path": relative, "line": data.get("line_number"),
                                "text": redact_text(snippet, 500)})
                if len(matches) >= limit:
                    break
        else:
            for line in text.splitlines():
                if not line.strip():
                    continue
                absolute = Path(line.strip())
                files.append(self._relative(root, absolute) if absolute.is_relative_to(root) else line.strip())
                if len(files) >= limit:
                    break
        return {
            "workspace_id": record["workspace_id"],
            "query": query,
            "path": self._relative(root, base),
            "matches": matches,
            "files": files,
            "truncated": len(matches) >= limit or len(files) >= limit,
        }


# -- MCP schemas -----------------------------------------------------------


def _schema(properties: dict, required=()) -> dict:
    return {"type": "object", "properties": properties, "required": list(required),
            "additionalProperties": False}


def _text(description: str) -> dict:
    return {"type": "string", "description": description}


def _boolean(description: str) -> dict:
    return {"type": "boolean", "description": description}


def _integer(description: str, minimum: int = 0, maximum: int = 100000) -> dict:
    return {"type": "integer", "description": description, "minimum": minimum, "maximum": maximum}


WORKSPACE_ID = _text("Workspace id returned by create_coding_workspace or list_coding_workspaces.")

TOOL_DEFINITIONS = [
    {
        "name": "create_coding_workspace",
        "description": "Use this to start coding directly on the host: create a user-owned Git worktree under the Hub's managed worktree storage for a registered project. The base defaults to the current remote default branch (fetched, not stale local HEAD); pass base_ref to pin a commit. Rejects existing branches or paths and never deletes anything. Reuse request_id to make a retry safe.",
        "inputSchema": _schema({
            "project_id": _text("Registered project id from list_projects."),
            "base_ref": _text("Optional branch, tag or commit to start from. Defaults to the fetched remote default branch."),
            "branch": _text("Optional new branch name. Defaults to hub-ws/<project>-<suffix>."),
            "request_id": _text("Reuse the same id to make a retry return the same workspace."),
        }, ["project_id"]),
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
        "scopes": ["hub:read", "hub:write"],
    },
    {
        "name": "list_coding_workspaces",
        "description": "Use this to list the coding workspaces owned by the connected account, newest first: project, branch, base and head commits, dirty state and whether the directory still exists. Never includes another account's workspaces.",
        "inputSchema": _schema({
            "project_id": _text("Only this registered project."),
            "check_dirty": _boolean("Read git status per workspace (default true)."),
            "include_missing": _boolean("Include workspaces whose directory is gone."),
            "limit": _integer("Maximum workspaces returned.", 1, 50),
        }),
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
        "scopes": ["hub:read"],
    },
    {
        "name": "get_coding_workspace",
        "description": "Use this to inspect one workspace you own: branch, base and head commits, ahead/behind counts, dirty state, existence and recent audited operations.",
        "inputSchema": _schema({"workspace_id": WORKSPACE_ID}, ["workspace_id"]),
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
        "scopes": ["hub:read"],
    },
    {
        "name": "run_workspace_command",
        "description": "Use this to run a shell command with its working directory bound to workspace_id. Returns exit_code, stdout, stderr, duration and timeout state. Output is bounded and the command is audited and redacted. This is NOT a sandbox: it runs as the gateway user with the same host access as run_command.",
        "inputSchema": _schema({
            "workspace_id": WORKSPACE_ID,
            "command": _text("Shell command to run, executed via /bin/bash -lc."),
            "timeout_seconds": _integer("Kill the command after this many seconds.", 1, 900),
        }, ["workspace_id", "command"]),
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": True},
        "scopes": ["hub:read", "hub:write"],
    },
    {
        "name": "workspace_git_status",
        "description": "Use this for a bounded, structured git status of one workspace: branch, head commit, upstream and ahead/behind, staged/modified/untracked/deleted counts, clean flag and a limited file list.",
        "inputSchema": _schema({
            "workspace_id": WORKSPACE_ID,
            "files_limit": _integer("Maximum changed files in the listing; 0 omits them.", 0, 200),
        }, ["workspace_id"]),
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
        "scopes": ["hub:read"],
    },
    {
        "name": "workspace_git_diff",
        "description": "Use this to read a bounded, redacted unified diff in a workspace: unstaged by default, set staged for the index, or base (a ref, or @base for the workspace base commit) to compare against it. Optionally limit to one workspace-relative path.",
        "inputSchema": _schema({
            "workspace_id": WORKSPACE_ID,
            "path": _text("Workspace-relative file path."),
            "staged": _boolean("Diff the index instead of the working tree."),
            "base": _text("Compare against this ref, or @base for the workspace base commit."),
            "unified": _integer("Context lines.", 0, 20),
        }, ["workspace_id"]),
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
        "scopes": ["hub:read"],
    },
    {
        "name": "workspace_git_log",
        "description": "Use this for recent commits in a workspace: full and short SHA, author, email, ISO date and subject. Optionally limit to one path.",
        "inputSchema": _schema({
            "workspace_id": WORKSPACE_ID,
            "limit": _integer("Maximum commits.", 1, 100),
            "path": _text("Workspace-relative path filter."),
        }, ["workspace_id"]),
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
        "scopes": ["hub:read"],
    },
    {
        "name": "workspace_git_branch",
        "description": "Use this to list the local branches of a workspace with their commit ids and which one is current.",
        "inputSchema": _schema({"workspace_id": WORKSPACE_ID}, ["workspace_id"]),
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
        "scopes": ["hub:read"],
    },
    {
        "name": "workspace_git_commit",
        "description": "Use this to commit explicitly named workspace-relative files. Only the listed paths are staged and committed; other staged changes are left alone. Pass expected_head from a prior status read for optimistic concurrency. Rejects credentials-shaped files and Git metadata. Never pushes.",
        "inputSchema": _schema({
            "workspace_id": WORKSPACE_ID,
            "message": _text("Commit message."),
            "files": {"type": "array", "items": {"type": "string"},
                      "description": "Workspace-relative file paths to stage and commit."},
            "expected_head": _text("Fail if HEAD is not this commit id."),
        }, ["workspace_id", "message", "files"]),
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
        "scopes": ["hub:read", "hub:write"],
    },
    {
        "name": "workspace_git_fetch",
        "description": "Use this to fetch one remote (origin by default) without prune, tags or force, optionally only one branch. Never pushes, resets or cleans.",
        "inputSchema": _schema({
            "workspace_id": WORKSPACE_ID,
            "remote": _text("Remote name; defaults to origin."),
            "branch": _text("Only fetch this branch."),
        }, ["workspace_id"]),
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True},
        "scopes": ["hub:read", "hub:write"],
    },
    {
        "name": "workspace_list_files",
        "description": "Use this to list a workspace directory with bounded depth, glob and kind filters and paging. Paths are workspace-relative, symlinks are reported and never followed outside the workspace, and sensitive names are flagged.",
        "inputSchema": _schema({
            "workspace_id": WORKSPACE_ID,
            "path": _text("Workspace-relative directory; empty for the root."),
            "depth": _integer("Directory levels to descend.", 1, 10),
            "glob": _text("Shell-style glob matched against the relative path or name."),
            "kind": {"type": "string", "enum": ["all", "file", "directory"],
                     "description": "Entry type filter."},
            "offset": _integer("Skip this many matching entries.", 0, 100000),
            "limit": _integer("Maximum entries returned.", 1, 500),
            "include_hidden": _boolean("Include dotfiles (.git is always skipped)."),
            "include_symlinks": _boolean("Include symlink entries (default true)."),
        }, ["workspace_id"]),
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
        "scopes": ["hub:read"],
    },
    {
        "name": "workspace_read_file",
        "description": "Use this to read a workspace-relative text file with a bounded line window and the sha256 of the whole file. Refuses binary and credential-shaped files. Never follows a path outside the workspace.",
        "inputSchema": _schema({
            "workspace_id": WORKSPACE_ID,
            "path": _text("Workspace-relative file path."),
            "offset": _integer("First line to return, 1-based.", 1, 10000000),
            "limit": _integer("Maximum lines to return.", 1, 5000),
        }, ["workspace_id", "path"]),
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
        "scopes": ["hub:read"],
    },
    {
        "name": "workspace_edit_file",
        "description": "Use this to make precise search/replace edits to an existing workspace file without rewriting it. Each old_string must match exactly once unless replace_all is set. Rejects ambiguous or missing matches, stale expected_sha256, escaping paths and credential-shaped files; writes atomically and returns a redacted diff and new sha256. Set dry_run to preview.",
        "inputSchema": _schema({
            "workspace_id": WORKSPACE_ID,
            "path": _text("Workspace-relative file path."),
            "edits": {
                "type": "array",
                "description": "Applied in order; each old_string must match exactly once unless replace_all is true.",
                "items": {
                    "type": "object",
                    "properties": {
                        "old_string": _text("Exact text to replace."),
                        "new_string": _text("Replacement text."),
                        "replace_all": _boolean("Replace every match."),
                    },
                    "required": ["old_string", "new_string"],
                    "additionalProperties": False,
                },
            },
            "expected_sha256": _text("Fail unless the file currently has this sha256."),
            "dry_run": _boolean("Preview without writing."),
        }, ["workspace_id", "path", "edits"]),
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
        "scopes": ["hub:read", "hub:write"],
    },
    {
        "name": "workspace_search_files",
        "description": "Use this to search workspace file contents or names with ripgrep, confined to the workspace. Set query to search text; omit it to list files. Returns workspace-relative paths and redacted snippets.",
        "inputSchema": _schema({
            "workspace_id": WORKSPACE_ID,
            "query": _text("Text or regular expression to find."),
            "glob": _text("File glob such as *.py or src/**/*.ts."),
            "path": _text("Workspace-relative directory; defaults to the root."),
            "case_sensitive": _boolean("Match case exactly."),
            "max_results": _integer("Maximum matches or files.", 1, 200),
        }, ["workspace_id"]),
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
        "scopes": ["hub:read"],
    },
]

TOOL_DEFINITIONS.extend([
    {
        "name": "workspace_codegraph_status",
        "description": "Inspect CodeGraph for the exact owned coding workspace checkout, not the canonical project. Read-only. Reports index state, pending changes and the worktree HEAD.",
        "inputSchema": _schema({"workspace_id": WORKSPACE_ID}, ["workspace_id"]),
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
        "scopes": ["hub:read"],
    },
    {
        "name": "workspace_codegraph",
        "description": "Explore/query symbols, callers, callees, impact and context against an owned coding workspace's CodeGraph index. An absent index requires initialize_if_missing=true (hub:write) and disk checks. Returns worktree HEAD for provenance.",
        "inputSchema": _schema({
            "workspace_id": WORKSPACE_ID,
            "mode": {"type": "string", "enum": ["explore", "query", "files", "node", "callers", "callees", "impact", "context"]},
            "query": _text("Exploration, query or context text."),
            "symbol": _text("Symbol name for callers, callees, impact or node."),
            "file": _text("Workspace-relative file path for node mode."),
            "glob": _text("Optional glob for files mode."),
            "limit": _integer("Result limit.", 1, 100),
            "depth": _integer("Graph depth.", 1, 6),
            "max_files": _integer("Maximum context files.", 1, 30),
            "offset": _integer("Node file output offset.", 1, 10000000),
            "initialize_if_missing": _boolean("Opt in to building .codegraph/ for this worktree; requires hub:write."),
        }, ["workspace_id"]),
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
        "scopes": ["hub:read"],
    },
])

TOOL_DEFINITIONS.append({
    "name": "workspace_create_file",
    "description": "Safely create a new UTF-8 source file within an owned coding workspace without ever overwriting an existing file. Accepts nested relative paths, refuses Git metadata and secrets, supports dry-run, returns sha256 and audits the creation. No host-wide write access.",
    "inputSchema": _schema({
        "workspace_id": WORKSPACE_ID,
        "path": _text("New workspace-relative path; must not already exist."),
        "content": _text("Complete UTF-8 file content; empty string allowed."),
        "dry_run": _boolean("Preview result without creating directories or a file."),
    }, ["workspace_id", "path", "content"]),
    "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
    "scopes": ["hub:read", "hub:write"],
})

TOOL_DEFINITIONS.extend([
    {
        "name": "workspace_run_check",
        "description": "Run a bounded, argv-only test/build/lint check in an owned coding worktree and persist a structured, redacted result. Supports unittest, pytest, go_test, cargo_test and selected npm scripts. Unlike the generic shell this rejects arbitrary shell commands, but still executes project code as the gateway user: NOT a sandbox.",
        "inputSchema": _schema({
            "workspace_id": WORKSPACE_ID,
            "kind": {"type": "string", "enum": ["unittest", "pytest", "go_test", "cargo_test", "npm_script"]},
            "target": _text("Optional unittest module, pytest path, Go package, or npm script name (test/lint/typecheck/build/check)."),
            "timeout_seconds": _integer("Kill the command process group after this many seconds.", 5, 300),
        }, ["workspace_id", "kind"]),
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True},
        "scopes": ["hub:read", "hub:write"],
    },
    {
        "name": "workspace_check_result",
        "description": "Read an owner-scoped, persistent test/check receipt with exit code, timing, best-effort test counts, bounded redacted output and stale HEAD detection. Check receipts are capped per workspace.",
        "inputSchema": _schema({
            "workspace_id": WORKSPACE_ID,
            "check_id": _text("Receipt id from workspace_run_check."),
        }, ["workspace_id", "check_id"]),
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
        "scopes": ["hub:read"],
    },
    {
        "name": "workspace_browser_smoke",
        "description": "Run an ephemeral headless Chromium Playwright smoke check against a specific localhost preview port and path. Rejects external requests, captures title/status/console/network failures and optionally saves a private screenshot. Requires an already-installed Playwright dependency and browser, and never starts the application.",
        "inputSchema": _schema({
            "workspace_id": WORKSPACE_ID,
            "port": _integer("Loopback preview port (1024-65535); Hub internal ports forbidden.", 1024, 65535),
            "path": _text("Preview URL path, starting with / (default /)."),
            "timeout_seconds": _integer("Hard execution timeout (5-40 seconds).", 5, 40),
            "screenshot": _boolean("Save a private PNG in bounded check storage (false by default)."),
        }, ["workspace_id", "port"]),
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True},
        "scopes": ["hub:read", "hub:write"],
    },
    {
        "name": "workspace_release_snapshot",
        "description": "Read-only deployment diagnosis for an owned coding workspace: compare workspace HEAD, canonical checkout HEAD and release-manifest commit; query Agent Hub/MCP localhost readiness and service states. Never deploys, restarts or rolls back.",
        "inputSchema": _schema({"workspace_id": WORKSPACE_ID}, ["workspace_id"]),
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
        "scopes": ["hub:read"],
    },
])

TOOL_NAMES = tuple(tool["name"] for tool in TOOL_DEFINITIONS)

for _tool in TOOL_DEFINITIONS:
    _tool["category"] = "workspace"


def call_tool(service: WorkspaceService, name: str, args: dict, identity: dict) -> dict:
    if name not in TOOL_NAMES:
        raise WorkspaceError(f"Unknown workspace tool: {name}", 404)
    if not isinstance(args, dict):
        raise WorkspaceError("Tool arguments must be an object")
    handler = getattr(service, name)
    return handler(args, identity)


def build_service(hub, files=None, config: dict | None = None) -> WorkspaceService:
    """Integration entry point for the gateway: one service per process.

    Merge contract (gateway owner):

        import hub_mcp_workspace
        ...
        self.workspaces = hub_mcp_workspace.build_service(
            self.hub, files, config.get('workspaces') or {})
        self.tools = Tools(..., workspaces=self.workspaces)
        # in Tools.call_tool dispatch, before the final ValueError:
        if name in hub_mcp_workspace.TOOL_NAMES:
            return hub_mcp_workspace.call_tool(self.workspaces, name, args, identity)

    and merge ``hub_mcp_workspace.TOOL_DEFINITIONS`` into the registry exactly
    like ``hub_mcp_workflow.TOOL_DEFINITIONS``.
    """
    return WorkspaceService(hub, files, config=config or {})
