#!/usr/bin/env python3
"""Production worktree lifecycle for Agent Hub task worktrees.

Classification is read-only and is the default. Destructive work requires an
explicit execute flag, an operator enable variable, and a fresh per-worktree
reservation held under the same flock the harness uses for agent turns.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Iterator

try:
    from worktree_lifecycle_gate import (
        LifecycleLockBusy,
        probe_worktree_lock,
        worktree_lifecycle_lock,
    )
except ImportError:  # pragma: no cover - package import form
    from .worktree_lifecycle_gate import (
        LifecycleLockBusy,
        probe_worktree_lock,
        worktree_lifecycle_lock,
    )


HOME = Path.home()
WORKTREE_ROOT = Path(os.environ.get("AGENT_HUB_WORKTREE_ROOT", HOME / "agent-worktrees"))
STATE_DIR = Path(os.environ.get("AGENT_HUB_LIFECYCLE_STATE", HOME / ".local" / "state" / "agent-hub"))
RECOVERY_ROOT = Path(os.environ.get("AGENT_HUB_RECOVERY_ROOT", STATE_DIR / "worktree-recovery"))
QUARANTINE_ROOT = Path(os.environ.get("AGENT_HUB_QUARANTINE_ROOT", STATE_DIR / "worktree-quarantine"))
CGROUP_ROOT = Path(os.environ.get("AGENT_HUB_CGROUP_ROOT", "/sys/fs/cgroup"))
BOOT_ID_PATH = Path("/proc/sys/kernel/random/boot_id")
MAX_ATTESTATION_AGE = float(os.environ.get("AGENT_HUB_ATTESTATION_MAX_AGE", "15"))
AUDIT_PATH = STATE_DIR / "worktree-lifecycle.jsonl"
LOCK_DIR = Path(os.environ.get("AGENT_HUB_LOCK_DIR", HOME / ".local" / "state" / "scx" / "owners"))
DB_PATH = Path(
    os.environ.get(
        "AGENT_HARNESS_DB",
        HOME / "services" / "agent-harness" / "state" / "tasks.sqlite3",
    )
)
ENABLE_ENV = "AGENT_HUB_WORKTREE_LIFECYCLE_ENABLED"

ACTIVE = "active"
PROTECTED = "protected"
RECENT = "recent"
DORMANT = "dormant"
ELIGIBLE = "eligible"
UNKNOWN = "unknown"
BLOCKED = "blocked"
FAILED = "failed"

RESERVED = "reserved"
QUIESCED = "quiesced"
VERIFIED = "verified"
RETIRING = "retiring"
RETIRED = "retired"
RESTORED = "restored"
QUARANTINED = "quarantined"
PURGED = "purged"

BLOCKING_STATES = {RESERVED, QUIESCED, VERIFIED, RETIRING}
ADMISSION_BLOCKING = BLOCKING_STATES | {QUARANTINED, PURGED}

#: Reason codes carried in inventory output. They are stable identifiers so that callers and
#: operators can distinguish *proven* facts from missing evidence.
CODE_ACTIVE_UNIT = "active_worker_unit"
CODE_ACTIVE_CGROUP = "live_managed_cgroup"
CODE_ACTIVE_PROCESS = "writer_present"
CODE_EVIDENCE_INCOMPLETE = "evidence_incomplete"
CODE_DIRTY = "dirty_content"
CODE_UNMERGED = "unmerged_branch"
CODE_NOT_TERMINAL = "task_not_terminal"
CODE_RECENT = "inside_grace_period"
CODE_MERGED_CLEAN = "merged_and_clean"
CODE_ARCHIVED = "archived_disposition"
CODE_REVIEWED = "reviewed_disposition"
CODE_INVALID = "invalid_path"
CODE_UNKNOWN = "unknown"
TERMINAL_TASK_STATUSES = {"finished", "stopped", "failed", "archived"}
ACTIVE_DEV_STATUSES = {"configuring", "starting", "launching", "running", "stopping"}
DEFAULT_RETENTION_DAYS = 3
DEFAULT_LEASE_SECONDS = 1800
MAX_BUNDLE_BYTES = 1024 * 1024 * 1024
MAX_UNTRACKED_BYTES = 512 * 1024 * 1024
MAX_RECOVERY_ENTRIES = 32
AUDIT_MAX_BYTES = 5 * 1024 * 1024
CACHE_NAMES = {".next", ".turbo", "dist", "build", "target", "__pycache__", ".pytest_cache", ".mypy_cache"}


class LifecycleError(RuntimeError):
    pass


class Blocked(LifecycleError):
    def __init__(self, reason: str, *, bytes_reclaimable: int = 0, evidence: dict | None = None):
        super().__init__(reason)
        self.reason = reason
        self.bytes_reclaimable = bytes_reclaimable
        self.evidence = evidence or {}


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_time(value: Any) -> dt.datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        stamp = dt.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=dt.timezone.utc)
    return stamp


def _inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _sha256_stream(stream) -> str:
    digest = hashlib.sha256()
    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
        digest.update(chunk)
    return digest.hexdigest()


def _sha256_file(path: Path) -> str:
    with path.open("rb") as stream:
        return _sha256_stream(stream)


def _atomic_write(path: Path, data: bytes, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    descriptor = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), mode)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    except BaseException:
        try:
            os.close(descriptor)
        except OSError:
            pass
        temporary.unlink(missing_ok=True)
        raise


def _private_directory(path: Path) -> Path:
    path = Path(path)
    if path.is_symlink():
        raise LifecycleError(f"{path} is a symlink")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = path.stat(follow_symlinks=False)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise LifecycleError(f"{path} is not a user-owned directory")
    if info.st_mode & 0o077:
        os.chmod(path, 0o700)
    return path


@contextmanager
def connect(*, write: bool = False) -> Iterator[sqlite3.Connection]:
    if write:
        connection = sqlite3.connect(str(DB_PATH), timeout=30)
    else:
        if not DB_PATH.is_file():
            raise LifecycleError(f"Task database does not exist: {DB_PATH}")
        uri = f"file:{DB_PATH}?mode=ro"
        connection = sqlite3.connect(uri, uri=True, timeout=30)
    connection.row_factory = sqlite3.Row
    try:
        yield connection
        if write:
            connection.commit()
    except BaseException:
        if write:
            connection.rollback()
        raise
    finally:
        connection.close()


def init_schema() -> None:
    if not DB_PATH.is_file():
        raise LifecycleError(f"Task database does not exist: {DB_PATH}")
    with connect(write=True) as connection:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS worktree_lifecycle (
                path TEXT PRIMARY KEY,
                task_id TEXT,
                project_id TEXT,
                state TEXT NOT NULL,
                operation TEXT,
                owner TEXT,
                fence INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL,
                reason TEXT,
                bytes INTEGER,
                bundle TEXT,
                manifest TEXT,
                dependency_state TEXT NOT NULL DEFAULT 'present',
                attempts INTEGER NOT NULL DEFAULT 0,
                next_retry_at TEXT,
                last_error TEXT,
                trigger TEXT,
                target_ref TEXT,
                head_commit TEXT,
                base_commit TEXT
            );
            CREATE INDEX IF NOT EXISTS worktree_lifecycle_state ON worktree_lifecycle(state);
            CREATE TABLE IF NOT EXISTS worktree_lifecycle_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                at TEXT NOT NULL,
                task_id TEXT,
                path TEXT,
                operation TEXT,
                state TEXT NOT NULL,
                result TEXT NOT NULL,
                reason TEXT,
                bytes INTEGER,
                fence INTEGER,
                details TEXT
            );
            CREATE INDEX IF NOT EXISTS worktree_lifecycle_audit_task ON worktree_lifecycle_audit(task_id, id);
            """
        )
        columns = {row["name"] for row in connection.execute("PRAGMA table_info(worktree_lifecycle)")}
        for name, ddl in (
            ("quarantined_path", "ALTER TABLE worktree_lifecycle ADD COLUMN quarantined_path TEXT"),
            ("quarantined_at", "ALTER TABLE worktree_lifecycle ADD COLUMN quarantined_at TEXT"),
            ("evidence_complete", "ALTER TABLE worktree_lifecycle ADD COLUMN evidence_complete INTEGER"),
            ("owner_identities", "ALTER TABLE worktree_lifecycle ADD COLUMN owner_identities TEXT"),
        ):
            if name not in columns:
                connection.execute(ddl)


def _table_exists(connection: sqlite3.Connection, name: str) -> bool:
    return bool(
        connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone()
    )


def _require_schema(connection: sqlite3.Connection) -> bool:
    return _table_exists(connection, "worktree_lifecycle")


def record(path: str) -> dict[str, Any] | None:
    with connect() as connection:
        if not _require_schema(connection):
            return None
        row = connection.execute("SELECT * FROM worktree_lifecycle WHERE path=?", (str(path),)).fetchone()
    return dict(row) if row else None


def status_for(path: str | None) -> dict[str, Any] | None:
    if not path:
        return None
    try:
        row = record(str(path))
    except (LifecycleError, sqlite3.Error, OSError):
        return None
    if not row:
        return None
    state = row["state"]
    blocked = state not in {RETIRED, RESTORED, DORMANT, ELIGIBLE}
    return {
        "state": state,
        "reason": row.get("reason"),
        "bytes": row.get("bytes"),
        "operation": row.get("operation"),
        "trigger": row.get("trigger"),
        "reclaimable": state == ELIGIBLE,
        "blocked": blocked,
        "updated_at": row.get("updated_at"),
    }


def summary() -> dict[str, Any]:
    result = {"database": str(DB_PATH), "records": [], "counts": {}, "disk": disk_usage()}
    try:
        with connect() as connection:
            if not _require_schema(connection):
                result["error"] = "lifecycle schema is not initialized"
                return result
            rows = connection.execute("SELECT * FROM worktree_lifecycle ORDER BY updated_at DESC").fetchall()
    except (LifecycleError, sqlite3.Error, OSError) as error:
        result["error"] = str(error)
        return result
    counts: dict[str, int] = {}
    reclaimable = 0
    for row in rows:
        item = dict(row)
        counts[item["state"]] = counts.get(item["state"], 0) + 1
        if item["state"] == ELIGIBLE:
            reclaimable += int(item.get("bytes") or 0)
        result["records"].append(item)
    result["counts"] = counts
    result["reclaimable_bytes"] = reclaimable
    return result


def disk_usage(path: Path | None = None) -> dict[str, Any]:
    target = Path(path or WORKTREE_ROOT)
    try:
        info = os.statvfs(target)
    except OSError:
        return {"error": f"cannot stat {target}"}
    total = info.f_frsize * info.f_blocks
    free = info.f_frsize * info.f_bavail
    used = total - info.f_frsize * info.f_bfree
    percent = (used / total * 100) if total else 0.0
    return {
        "path": str(target),
        "total_bytes": total,
        "free_bytes": free,
        "used_bytes": used,
        "used_percent": round(percent, 2),
    }


def _audit(record_: dict[str, Any]) -> None:
    payload = {"at": now_iso(), **record_}
    line = (json.dumps(payload, sort_keys=True) + "\n").encode("utf-8")
    try:
        _private_directory(STATE_DIR)
        if AUDIT_PATH.is_file() and AUDIT_PATH.stat().st_size > AUDIT_MAX_BYTES:
            rotated = AUDIT_PATH.with_suffix(".jsonl.1")
            os.replace(AUDIT_PATH, rotated)
            os.chmod(rotated, 0o600)
        descriptor = os.open(
            AUDIT_PATH,
            os.O_CREAT | os.O_APPEND | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        try:
            os.write(descriptor, line)
        finally:
            os.close(descriptor)
    except OSError:
        pass
    try:
        with connect(write=True) as connection:
            if _require_schema(connection):
                connection.execute(
                    "INSERT INTO worktree_lifecycle_audit"
                    "(at,task_id,path,operation,state,result,reason,bytes,fence,details) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (
                        payload["at"],
                        record_.get("task_id"),
                        record_.get("path"),
                        record_.get("operation"),
                        record_.get("state", UNKNOWN),
                        record_.get("result", "observed"),
                        record_.get("reason"),
                        record_.get("bytes"),
                        record_.get("fence"),
                        json.dumps(record_.get("details") or {}, sort_keys=True),
                    ),
                )
    except (sqlite3.Error, LifecycleError, OSError):
        pass


def _update_observation(assessment: "Assessment") -> None:
    try:
        with connect(write=True) as connection:
            if not _require_schema(connection):
                return
            row = connection.execute(
                "SELECT state FROM worktree_lifecycle WHERE path=?", (assessment.path,)
            ).fetchone()
            blocking = row and row["state"] in BLOCKING_STATES
            if blocking:
                return
            connection.execute(
                """
                INSERT INTO worktree_lifecycle
                (path,task_id,project_id,state,updated_at,reason,bytes,trigger,target_ref,head_commit,base_commit)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(path) DO UPDATE SET
                    task_id=excluded.task_id,
                    project_id=excluded.project_id,
                    state=excluded.state,
                    updated_at=excluded.updated_at,
                    reason=excluded.reason,
                    bytes=excluded.bytes,
                    trigger=excluded.trigger,
                    target_ref=excluded.target_ref,
                    head_commit=excluded.head_commit,
                    base_commit=excluded.base_commit
                WHERE worktree_lifecycle.state NOT IN ('reserved','quiesced','verified','retiring')
                """,
                (
                    assessment.path,
                    assessment.task_id,
                    assessment.project_id,
                    assessment.state,
                    now_iso(),
                    assessment.reason,
                    assessment.bytes,
                    assessment.trigger,
                    assessment.git.get("target_ref"),
                    assessment.git.get("head"),
                    assessment.git.get("base"),
                ),
            )
    except (sqlite3.Error, LifecycleError, OSError):
        pass


# --- evidence -----------------------------------------------------------------


def _run_git(cwd: Path, *args: str, timeout: float = 30) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["git", "-C", str(cwd), *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return subprocess.CompletedProcess([], 127, "", str(error))


def _git_ok(cwd: Path, *args: str, timeout: float = 30) -> str:
    result = _run_git(cwd, *args, timeout=timeout)
    if result.returncode != 0:
        raise Blocked(f"git {args[0]} failed: {(result.stderr or result.stdout).strip()[:240]}")
    return result.stdout.strip()


def _measure_breakdown(root: Path) -> dict[str, int]:
    total = 0
    dependencies = 0
    caches = 0
    base = root.stat(follow_symlinks=False)
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            names = os.scandir(current)
        except OSError as error:
            raise Blocked(f"cannot read {current}: {error}") from error
        with names:
            for entry in names:
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError as error:
                    raise Blocked(f"cannot stat {entry.path}: {error}") from error
                if info.st_dev != base.st_dev:
                    raise Blocked(f"mount boundary at {entry.path}")
                if stat.S_ISLNK(info.st_mode):
                    continue
                size = getattr(info, "st_blocks", 0) * 512 or info.st_size
                relative = Path(entry.path).relative_to(root)
                parts = set(relative.parts)
                total += size
                if "node_modules" in parts:
                    dependencies += size
                elif parts & CACHE_NAMES:
                    caches += size
                if stat.S_ISDIR(info.st_mode):
                    stack.append(Path(entry.path))
    return {"bytes": total, "dependency_bytes": dependencies, "cache_bytes": caches}


def git_state(path: Path, project: dict[str, Any] | None) -> dict[str, Any]:
    if path.is_symlink():
        raise Blocked("worktree path is a symlink")
    top = Path(_git_ok(path, "rev-parse", "--show-toplevel")).resolve(strict=True)
    if top != path:
        raise Blocked("path is not the Git worktree root")
    common_text = _git_ok(path, "rev-parse", "--path-format=absolute", "--git-common-dir")
    common = Path(common_text).resolve(strict=True)
    repository = common.parent.resolve(strict=True)
    records = _git_ok(path, "worktree", "list", "--porcelain", "-z").split("\0")
    if not any(item == f"worktree {path}" for item in records):
        raise Blocked("worktree is absent from its Git registry")
    branch = _run_git(path, "symbolic-ref", "--quiet", "--short", "HEAD")
    if branch.returncode != 0:
        raise Blocked("worktree HEAD is detached")
    head = _git_ok(path, "rev-parse", "--verify", "HEAD^{commit}")
    status = _run_git(path, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignored=matching")
    if status.returncode != 0:
        raise Blocked("unable to read Git status")
    tracked: list[str] = []
    untracked: list[str] = []
    ignored: list[str] = []
    fields = status.stdout.split("\0")
    index = 0
    while index < len(fields):
        entry = fields[index]
        index += 1
        if len(entry) < 3:
            continue
        code, name = entry[:2], entry[3:]
        if code == "!!":
            ignored.append(name)
        elif code == "??":
            untracked.append(name)
        else:
            tracked.append(name)
            if code[0] in {"R", "C"} and index < len(fields):
                index += 1
    submodules = _git_ok(path, "submodule", "status")
    upstream_result = _run_git(path, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    upstream = upstream_result.stdout.strip() if upstream_result.returncode == 0 else None
    target = _target_ref(path, project, repository)
    merged = None
    unique = None
    behind = None
    if target:
        left = _run_git(path, "rev-list", "--left-right", "--count", f"HEAD...{target}")
        if left.returncode == 0:
            parts = left.stdout.split()
            if len(parts) == 2:
                unique, behind = int(parts[0]), int(parts[1])
                merged = unique == 0
    return {
        "repository": str(repository),
        "common_dir": str(common),
        "branch": branch.stdout.strip(),
        "head": head,
        "target_ref": target,
        "merged": merged,
        "unique_commits": unique,
        "behind_commits": behind,
        "upstream": upstream,
        "tracked_changes": tracked,
        "untracked": untracked,
        "ignored": ignored,
        "submodules": bool(submodules),
        "dirty": bool(tracked),
        "recovery_needed": bool(tracked or untracked or ignored or submodules),
    }


def _target_ref(path: Path, project: dict[str, Any] | None, repository: Path) -> str | None:
    candidates: list[str] = []
    if project and project.get("default_branch"):
        candidates.append(str(project["default_branch"]))
    head = _run_git(repository, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD")
    if head.returncode == 0 and head.stdout.strip():
        candidates.append(head.stdout.strip())
    candidates.extend(["main", "master"])
    seen: set[str] = set()
    for candidate in candidates:
        if not candidate or candidate in seen:
            continue
        seen.add(candidate)
        verify = _run_git(path, "rev-parse", "--verify", f"{candidate}^{{commit}}")
        if verify.returncode == 0:
            return candidate
    return None


def _uid_of(pid: str) -> int | None:
    try:
        with open(f"/proc/{pid}/status", "r", encoding="ascii") as stream:
            for line in stream:
                if line.startswith("Uid:"):
                    return int(line.split()[1])
    except (OSError, ValueError):
        return None
    return None


def _process_state(pid: str) -> str | None:
    text = _read_text(f"/proc/{pid}/status", 8192)
    if not text:
        return None
    for line in text.splitlines():
        if line.startswith("State:"):
            parts = line.split()
            return parts[1] if len(parts) > 1 else None
    return None


def _read_text(path: str, limit: int = 4096) -> str | None:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as stream:
            return stream.read(limit)
    except OSError:
        return None


def _cgroup_path(pid: str) -> str | None:
    text = _read_text(f"/proc/{pid}/cgroup")
    if not text:
        return None
    for line in text.splitlines():
        if line.startswith("0::"):
            return line[3:].strip() or "/"
    return None


def _cgroup_unit(pid: str) -> str | None:
    path = _cgroup_path(pid)
    if not path:
        return None
    return path.rstrip("/").rsplit("/", 1)[-1] or "init.scope"


def _cmdline(pid: str) -> str:
    text = _read_text(f"/proc/{pid}/cmdline")
    if not text:
        return ""
    return " ".join(part for part in text.split("\0") if part)[:240]


def _pid_start(pid: str) -> int | None:
    """Return the kernel start time for a pid (field 22), which defeats pid reuse."""
    text = _read_text(f"/proc/{pid}/stat", 16384)
    if not text:
        return None
    marker = text.rfind(")")
    if marker == -1:
        return None
    fields = text[marker + 1 :].split()
    try:
        return int(fields[19])  # field 22 overall; fields[0] is overall field 3
    except (IndexError, ValueError):
        return None


def pid_identity(pid: Any) -> dict[str, Any] | None:
    try:
        number = int(pid)
    except (TypeError, ValueError):
        return None
    start = _pid_start(str(number))
    if start is None:
        return None
    return {"pid": number, "start": start}


def process_identity_alive(identity: Any) -> bool:
    """True only when this exact process generation still exists."""
    if not isinstance(identity, dict):
        return False
    try:
        number = int(identity["pid"])
        start = int(identity["start"])
    except (KeyError, TypeError, ValueError):
        return False
    current = _pid_start(str(number))
    return current is not None and current == start


def _is_kernel_or_zombie(pid: str) -> bool:
    """Kernel threads and zombies own no address space, so they cannot hold cwd or fds."""
    if _process_state(pid) == "Z":
        return True
    try:
        os.readlink(f"/proc/{pid}/exe")
        return False
    except FileNotFoundError:
        pass
    except OSError:
        return False
    return not _read_text(f"/proc/{pid}/cmdline")


def _access_chain(path: Path) -> list[dict[str, Any]]:
    """Permission facts for every component from the filesystem root down to ``path``."""
    chain: list[dict[str, Any]] = []
    current = Path(os.path.abspath(path))
    candidates = [current, *current.parents]
    for entry in reversed(candidates):
        try:
            info = os.lstat(entry)
        except OSError:
            chain.append({"path": str(entry), "missing": True, "mode_bits": 0, "uid": -1, "gid": -1})
            continue
        chain.append(
            {
                "path": str(entry),
                "mode_bits": stat.S_IMODE(info.st_mode),
                "uid": info.st_uid,
                "gid": info.st_gid,
                "symlink": stat.S_ISLNK(info.st_mode),
            }
        )
    return chain


def reach_proof(chain: list[dict[str, Any]], uid: int) -> dict[str, Any]:
    """Prove whether a uid can traverse to the path, using only observable mode bits.

    Group membership of *other* uids is not observable, so any component that grants group
    execute makes the answer indeterminate instead of pretending it is safe to exclude.
    """
    if uid == 0:
        return {"can_reach": True, "proof": "root can traverse any directory"}
    # A single inaccessible component makes the whole path unreachable, so a deny anywhere is
    # conclusive and must win over an earlier indeterminate component.
    indeterminate: str | None = None
    for entry in chain:
        if entry.get("missing"):
            return {"can_reach": False, "proof": f"{entry['path']} is absent"}
        if entry.get("symlink") and entry["path"] != chain[-1]["path"]:
            return {"can_reach": False, "proof": f"{entry['path']} is a symlink"}
    for entry in chain:
        bits = entry["mode_bits"]
        if uid == entry["uid"]:
            if not bits & 0o100:
                return {"can_reach": False, "proof": f"owner execute bit absent on {entry['path']}"}
            continue
        if bits & 0o010:
            indeterminate = indeterminate or (
                f"indeterminate: {entry['path']} grants group execute and memberships are unobservable"
            )
            continue
        if not bits & 0o001:
            return {"can_reach": False, "proof": f"world execute bit absent on {entry['path']}"}
    if indeterminate:
        return {"can_reach": True, "proof": indeterminate}
    return {"can_reach": True, "proof": "path is world-traversable"}


def _verdict(uid: int, chain: list[dict[str, Any]], cache: dict[int, dict[str, Any]]) -> dict[str, Any]:
    verdict = cache.get(uid)
    if verdict is None:
        verdict = reach_proof(chain, uid)
        cache[uid] = verdict
    return verdict


def scan_processes(
    paths: Iterable[str],
    managed_units: set[str],
    *,
    attestation: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Enumerate every process that could hold the given worktrees.

    ``complete`` is True only when every process that *can traverse* to the managed root was
    actually inspected. Processes that cannot traverse the root (proved from mode bits) and
    processes without an address space are excluded with recorded evidence. Anything else is
    reported as uninspected and keeps the answer incomplete. ``--exempt-pid`` style allow
    lists deliberately do not exist: an uninspected pid is never evidence of quiescence.
    """
    roots = [str(Path(path).resolve()) for path in paths]
    matched: dict[str, list[dict[str, Any]]] = {root: [] for root in roots}
    uninspected: list[dict[str, Any]] = []
    structurally_excluded: list[dict[str, Any]] = []
    reach_cache: dict[int, dict[str, Any]] = {}
    chain = _access_chain(WORKTREE_ROOT)
    inspected = 0
    try:
        entries = sorted(os.listdir("/proc"))
    except OSError as error:
        raise Blocked(f"cannot enumerate /proc: {error}") from error
    for name in entries:
        if not name.isdigit():
            continue
        pid = name
        uid = _uid_of(pid)
        if uid is None:
            continue
        unit = _cgroup_unit(pid)
        identity = pid_identity(pid)
        if _is_kernel_or_zombie(pid):
            structurally_excluded.append(
                {"pid": int(pid), "uid": uid, "cgroup": unit, "reason": "no address space (kernel thread or zombie)"}
            )
            continue
        paths_for_pid: list[str] = []
        try:
            paths_for_pid.append(os.readlink(f"/proc/{pid}/cwd"))
            fd_dir = f"/proc/{pid}/fd"
            for descriptor in os.listdir(fd_dir):
                try:
                    target = os.readlink(f"{fd_dir}/{descriptor}")
                except OSError:
                    continue
                if target.startswith("/"):
                    paths_for_pid.append(target)
        except FileNotFoundError:
            continue
        except PermissionError:
            verdict = _verdict(uid, chain, reach_cache)
            detail = {
                "pid": int(pid),
                "uid": uid,
                "cgroup": unit,
                "comm": _comm(pid),
                "cmdline": _cmdline(pid),
                "identity": identity,
                "reason": "ptrace/dumpable restriction",
                "can_reach": verdict["can_reach"],
                "reach_proof": verdict["proof"],
            }
            if verdict["can_reach"]:
                uninspected.append(detail)
            else:
                structurally_excluded.append({**detail, "reason": f"cannot traverse the worktree root: {verdict['proof']}"})
            continue
        except OSError:
            verdict = _verdict(uid, chain, reach_cache)
            detail = {
                "pid": int(pid),
                "uid": uid,
                "cgroup": unit,
                "comm": _comm(pid),
                "identity": identity,
                "reason": "unreadable /proc entry",
                "can_reach": verdict["can_reach"],
                "reach_proof": verdict["proof"],
            }
            if verdict["can_reach"]:
                uninspected.append(detail)
            else:
                structurally_excluded.append(detail)
            continue
        inspected += 1
        matched_any = False
        for root in roots:
            prefix = root + os.sep
            if any(candidate == root or candidate.startswith(prefix) for candidate in paths_for_pid):
                matched[root].append(
                    {"pid": int(pid), "cgroup": unit, "comm": _comm(pid), "cmdline": _cmdline(pid), "identity": identity}
                )
                matched_any = True
        if unit in managed_units and not matched_any:
            matched.setdefault("__managed__", []).append(
                {"pid": int(pid), "cgroup": unit, "comm": _comm(pid), "cmdline": _cmdline(pid), "identity": identity}
            )
    blocking = [item for item in uninspected if item["can_reach"]]
    result = {
        "matched": {key: value for key, value in matched.items() if value},
        "uninspected": uninspected,
        "structurally_excluded": structurally_excluded,
        "blocking_pids": [item["pid"] for item in blocking],
        "complete": not blocking,
        "inspected": inspected,
        "uid": os.getuid(),
        "reachability": {str(item["path"]): item.get("mode_bits") for item in chain},
        "attestation": None,
    }
    if attestation and attestation.get("complete") is True:
        covered = attestation.get("paths") or {}
        unresolved = [root for root in roots if root not in covered]
        if not unresolved:
            for root, entry in covered.items():
                for writer in entry.get("writers") or []:
                    matched.setdefault(root, []).append({**writer, "source": "root_attestation"})
            result["matched"] = {key: value for key, value in matched.items() if value}
            result["attested_by"] = attestation.get("host")
            result["attestation"] = {
                "boot_id": attestation.get("boot_id"),
                "scanned_at": attestation.get("scanned_at"),
                "pids_inspected": attestation.get("pids_inspected"),
            }
            result["complete"] = True
            result["blocking_pids"] = []
    return result


def _comm(pid: str) -> str:
    text = _read_text(f"/proc/{pid}/comm", 64)
    return text.strip() if text else ""


# --- managed process scope (systemd user units) --------------------------------


def _user_unit_scope(unit: str) -> dict[str, Any]:
    executable = shutil.which("systemctl") or "/usr/bin/systemctl"
    try:
        result = subprocess.run(
            [executable, "--user", "show", unit, "--no-pager", "-p", "ActiveState", "-p", "ControlGroup", "-p", "MainPID"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return {"query_error": f"unable to query systemd: {error}"}
    if result.returncode != 0:
        return {"query_error": (result.stderr or result.stdout).strip()[:200] or f"exit {result.returncode}"}
    values: dict[str, str] = {}
    for line in result.stdout.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            values[key] = value
    if not values.get("ActiveState"):
        return {"query_error": "incomplete systemd status"}
    return {
        "active_state": values["ActiveState"],
        "cgroup": values.get("ControlGroup") or "",
        "main_pid": int(values.get("MainPID") or 0),
    }


def cgroup_pids(cgroup: str, *, depth: int = 4, cap: int = 8192) -> list[int]:
    """Every pid in a cgroup and its delegated descendants, bounded in depth and size."""
    if not cgroup or cgroup == "/":
        return []
    base = CGROUP_ROOT / cgroup.lstrip("/")
    found: list[int] = []

    def walk(directory: Path, remaining: int) -> None:
        if len(found) >= cap:
            return
        try:
            text = (directory / "cgroup.procs").read_text(encoding="ascii")
        except OSError:
            return
        for token in text.split():
            if token.isdigit() and len(found) < cap:
                found.append(int(token))
        if remaining <= 0:
            return
        try:
            children = list(directory.iterdir())
        except OSError:
            return
        for child in children:
            if len(found) >= cap:
                return
            try:
                if child.is_dir():
                    walk(child, remaining - 1)
            except OSError:
                continue

    walk(base, depth)
    return found


def managed_scope(task: dict[str, Any]) -> dict[str, Any]:
    """Positive OS scope for everything the harness launched for this task.

    A task launched through ``systemd-run --user --unit`` owns exactly one transient cgroup
    with ``KillMode=control-group``. Reading that cgroup is a *measurement*, not an
    inference: no members means no managed process of this task survives, and members mean
    the task is still live even when the task row says otherwise.
    """
    unit = str(task.get("worker_unit") or "")
    scope: dict[str, Any] = {
        "unit": unit or None,
        "active_state": None,
        "cgroup": None,
        "pids": [],
        "identities": [],
        "query_error": None,
    }
    if not unit:
        scope["active_state"] = "absent"
        return scope
    status = _user_unit_scope(unit)
    if status.get("query_error"):
        scope["query_error"] = status["query_error"]
        return scope
    scope["active_state"] = status["active_state"]
    cgroup = status.get("cgroup") or ""
    scope["cgroup"] = cgroup or None
    if cgroup:
        scope["pids"] = cgroup_pids(cgroup)
        scope["identities"] = [identity for identity in (pid_identity(pid) for pid in scope["pids"]) if identity]
    return scope


# --- root attestation ----------------------------------------------------------


def _boot_id() -> str | None:
    text = _read_text(str(BOOT_ID_PATH), 128)
    return text.strip() if text else None


def load_attestation(path: str | Path | None) -> dict[str, Any] | None:
    """Load and validate a root sweep attestation, or return None when it is unusable."""
    if not path:
        return None
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict) or payload.get("complete") is not True:
        return None
    if payload.get("boot_id") != _boot_id():
        return None
    scanned = parse_time(payload.get("scanned_at"))
    if scanned is None:
        return None
    age = (dt.datetime.now(dt.timezone.utc) - scanned).total_seconds()
    if age < 0 or age > MAX_ATTESTATION_AGE:
        return None
    paths = payload.get("paths")
    if not isinstance(paths, dict):
        return None
    return payload


def systemd_status(unit: str | None) -> dict[str, Any] | None:
    if not unit:
        return None
    executable = shutil.which("systemctl") or "/usr/bin/systemctl"
    try:
        result = subprocess.run(
            [executable, "--user", "show", unit, "--no-pager", "-p", "ActiveState", "-p", "SubState", "-p", "MainPID"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return {"query_error": f"unable to query systemd: {error}"}
    if result.returncode != 0:
        return {"query_error": (result.stderr or result.stdout).strip()[:200] or f"exit {result.returncode}"}
    values: dict[str, str] = {}
    for line in result.stdout.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            values[key] = value
    if not values.get("ActiveState"):
        return {"query_error": "incomplete systemd status"}
    return {
        "active_state": values["ActiveState"],
        "sub_state": values.get("SubState", ""),
        "main_pid": int(values.get("MainPID") or 0),
    }


def _pid_alive(pid: Any) -> bool:
    try:
        os.kill(int(pid), 0)
        return True
    except PermissionError:
        return True
    except (ProcessLookupError, OSError, TypeError, ValueError):
        return False


def tmux_panes() -> list[dict[str, Any]]:
    executable = shutil.which("tmux") or "/usr/bin/tmux"
    try:
        result = subprocess.run(
            [executable, "list-panes", "-a", "-F", "#{session_name}\t#{pane_id}\t#{pane_pid}\t#{pane_current_path}"],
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
        parts = line.split("\t")
        if len(parts) < 4:
            continue
        panes.append({"session": parts[0], "pane": parts[1], "pid": parts[2], "cwd": parts[3]})
    return panes


# --- tasks --------------------------------------------------------------------


@dataclass
class Candidate:
    path: str
    task_id: str
    project_id: str | None
    task: dict[str, Any]
    project: dict[str, Any] | None
    conversation: dict[str, Any] | None


def _task_rows() -> list[dict[str, Any]]:
    with connect() as connection:
        rows = connection.execute(
            "SELECT id,project_id,project_path,status,worktree,branch,base_commit_sha,commit_sha,"
            "worker_unit,worker_pid,pid,finished_at,archived_at,read_only,agent FROM tasks "
            "WHERE worktree IS NOT NULL"
        ).fetchall()
    return [dict(row) for row in rows]


def _project_rows() -> dict[str, dict[str, Any]]:
    with connect() as connection:
        try:
            rows = connection.execute("SELECT id,path,default_branch FROM projects").fetchall()
        except sqlite3.Error:
            return {}
    return {row["id"]: dict(row) for row in rows}


def _conversation_rows() -> dict[str, dict[str, Any]]:
    with connect() as connection:
        if not _table_exists(connection, "conversation_meta"):
            return {}
        try:
            rows = connection.execute(
                "SELECT task_id,archived_at,reviewed_completion_stamp,agent_done_at,last_activity_at FROM conversation_meta"
            ).fetchall()
        except sqlite3.Error:
            return {}
    return {row["task_id"]: dict(row) for row in rows}


def _dev_rows() -> list[dict[str, Any]]:
    with connect() as connection:
        if not _table_exists(connection, "dev_sessions"):
            return []
        try:
            rows = connection.execute(
                "SELECT id,status,cwd,worktree,worker_unit,worker_pid,pid FROM dev_sessions"
            ).fetchall()
        except sqlite3.Error:
            return []
    return [dict(row) for row in rows]


def candidates() -> list[Candidate]:
    projects = _project_rows()
    conversations = _conversation_rows()
    result: list[Candidate] = []
    for task in _task_rows():
        path = str(task.get("worktree") or "")
        result.append(
            Candidate(
                path=path,
                task_id=str(task["id"]),
                project_id=task.get("project_id"),
                task=task,
                project=projects.get(task.get("project_id")),
                conversation=conversations.get(str(task["id"])),
            )
        )
    return result


# --- assessment ---------------------------------------------------------------


@dataclass
class Assessment:
    path: str
    task_id: str | None
    project_id: str | None
    state: str
    reason: str
    bytes: int = 0
    dependency_bytes: int = 0
    cache_bytes: int = 0
    trigger: str | None = None
    policy: str = "retirement"
    archived: bool = False
    git: dict[str, Any] = field(default_factory=dict)
    evidence: dict[str, Any] = field(default_factory=dict)
    code: str = CODE_UNKNOWN


def _validate_candidate(candidate: Candidate) -> None:
    path = Path(candidate.path)
    root = WORKTREE_ROOT.resolve()
    if path.is_symlink():
        raise Blocked("worktree path is a symlink")
    lexical = Path(os.path.abspath(path))
    if not _inside(lexical, root):
        raise Blocked("worktree is outside the managed root")
    if not path.exists():
        raise Blocked("worktree path is missing")
    if not path.is_dir():
        raise Blocked("worktree path is not a directory")
    expected = (root / str(candidate.project_id) / candidate.task_id)
    if lexical != expected:
        raise Blocked("worktree path does not match its project/task identity")
    project_path = candidate.task.get("project_path")
    if not project_path:
        raise Blocked("task has no project path")
    project_resolved = Path(project_path).resolve()
    if project_resolved == lexical or _inside(project_resolved, lexical):
        raise Blocked("project checkout is inside the worktree")
    current = lexical
    while current != root:
        if current.is_symlink():
            raise Blocked("worktree path contains a symlink")
        current = current.parent


def _activity(
    candidate: Candidate,
    process_evidence: dict[str, Any],
    dev_rows: list[dict[str, Any]],
    panes: list[dict[str, Any]],
    scope: dict[str, Any] | None = None,
) -> tuple[str, str, str] | None:
    task = candidate.task
    if task.get("status") in {"queued", "running"}:
        return ACTIVE, f"task status is {task['status']}", CODE_ACTIVE_UNIT
    scope = scope or {}
    if scope.get("query_error"):
        return UNKNOWN, f"managed worker scope unknown: {scope['query_error']}", CODE_EVIDENCE_INCOMPLETE
    if scope.get("active_state") in {"activating", "active", "deactivating"}:
        return ACTIVE, f"worker unit is {scope['active_state']}", CODE_ACTIVE_UNIT
    if scope.get("pids"):
        pids = ", ".join(str(pid) for pid in scope["pids"][:8])
        return ACTIVE, f"managed cgroup still contains pid(s) {pids}", CODE_ACTIVE_CGROUP
    status = systemd_status(task.get("worker_unit"))
    if status and status.get("query_error"):
        return UNKNOWN, f"worker unit state unknown: {status['query_error']}", CODE_EVIDENCE_INCOMPLETE
    if status and status.get("active_state") in {"activating", "active", "deactivating"}:
        return ACTIVE, f"worker unit is {status['active_state']}", CODE_ACTIVE_UNIT
    identities = owner_identities(candidate.path)
    if identities:
        alive = [entry for entry in identities if process_identity_alive(entry.get("identity"))]
        if alive:
            pid = alive[0]["identity"]["pid"]
            return (
                ACTIVE,
                f"a recorded task process identity is still alive (pid {pid})",
                CODE_ACTIVE_PROCESS,
            )
        # Identities are authoritative: a recycled pid is a different process, so a recorded
        # numeric pid must not resurrect this worktree.
    else:
        for key in ("worker_pid", "pid"):
            if _pid_alive(task.get(key)):
                return ACTIVE, f"recorded {key} is alive", CODE_ACTIVE_PROCESS
    if process_evidence.get("matched", {}).get(candidate.path):
        return ACTIVE, "a process has a current directory or open file in the worktree", CODE_ACTIVE_PROCESS
    if not process_evidence.get("complete", False):
        blocking = process_evidence.get("blocking_pids") or [
            int(item["pid"]) for item in process_evidence.get("uninspected", [])
        ]
        pids = ", ".join(str(pid) for pid in blocking[:8])
        return (
            UNKNOWN,
            f"process evidence is incomplete for pid(s) {pids}; no positive proof of quiescence",
            CODE_EVIDENCE_INCOMPLETE,
        )
    for pane in panes:
        try:
            pane_path = str(Path(pane["cwd"]).resolve())
        except OSError:
            continue
        if pane_path == candidate.path or pane_path.startswith(candidate.path + os.sep):
            return ACTIVE, f"tmux pane {pane['pane']} is in the worktree", CODE_ACTIVE_PROCESS
    for dev in dev_rows:
        if dev.get("status") not in ACTIVE_DEV_STATUSES:
            continue
        cwd = dev.get("cwd") or dev.get("worktree")
        if cwd and (cwd == candidate.path or str(cwd).startswith(candidate.path + os.sep)):
            return ACTIVE, f"dev session {dev['id']} is {dev['status']}", CODE_ACTIVE_PROCESS
    return None


def _last_activity(candidate: Candidate) -> dt.datetime | None:
    task = candidate.task
    conversation = candidate.conversation or {}
    values = [
        task.get("finished_at"),
        task.get("archived_at"),
        conversation.get("archived_at"),
        conversation.get("last_activity_at"),
        conversation.get("reviewed_completion_stamp"),
    ]
    stamps = [parse_time(value) for value in values if value]
    stamps = [stamp for stamp in stamps if stamp is not None]
    return max(stamps) if stamps else None


def _triggers(candidate: Candidate) -> tuple[bool, bool, bool]:
    task = candidate.task
    conversation = candidate.conversation or {}
    archived = bool(task.get("archived_at") or conversation.get("archived_at"))
    reviewed = bool(conversation.get("reviewed_completion_stamp")) and task.get("status") == "finished"
    terminal = task.get("status") in TERMINAL_TASK_STATUSES
    return archived, reviewed, terminal


def assess(
    candidate: Candidate, *, context: dict[str, Any], retention_days: int,
    accept_recovery: bool = False, lock_held: bool = False,
) -> Assessment:
    result = Assessment(
        path=candidate.path,
        task_id=candidate.task_id,
        project_id=candidate.project_id,
        state=UNKNOWN,
        reason="not evaluated",
    )
    try:
        _validate_candidate(candidate)
        path = Path(candidate.path)
        info = path.lstat()
        result.evidence["st_dev"] = info.st_dev
        result.evidence["st_ino"] = info.st_ino
        breakdown = _measure_breakdown(path)
        result.bytes = breakdown["bytes"]
        result.dependency_bytes = breakdown["dependency_bytes"]
        result.cache_bytes = breakdown["cache_bytes"]
        git = git_state(path, candidate.project)
        result.git = git
        if git["submodules"]:
            raise Blocked("worktree has submodules")
        scope = (context.get("scopes") or {}).get(candidate.path)
        if scope is None:
            scope = managed_scope(candidate.task)
        result.evidence["scope"] = scope
        result.evidence["evidence_complete"] = bool(context["processes"].get("complete"))
        result.evidence["blocking_pids"] = list(context["processes"].get("blocking_pids") or [])
        result.evidence["attested_by"] = context["processes"].get("attested_by")
        active_reason = _activity(
            candidate,
            context["processes"],
            context["dev_rows"],
            context["panes"],
            scope,
        )
        if active_reason:
            result.state, result.reason, result.code = active_reason
            return result
        if not lock_held:
            try:
                if probe_worktree_lock(path, lock_dir=LOCK_DIR):
                    result.state = ACTIVE
                    result.reason = "cooperating worktree lock is held"
                    result.code = CODE_ACTIVE_PROCESS
                    return result
            except OSError as error:
                raise Blocked(f"cannot probe worktree lock: {error}") from error
        archived, reviewed, terminal = _triggers(candidate)
        result.archived = archived
        if not terminal:
            raise Blocked(f"task status {candidate.task.get('status')} is not terminal")
        merged = git.get("merged")
        if merged is None:
            raise Blocked("could not prove merge state against the configured target")
        unique = git.get("unique_commits")
        if not archived and not reviewed and not merged:
            raise Blocked("branch is not merged and has no explicit review/archive disposition")
        if unique and not (archived or reviewed):
            raise Blocked(f"branch has {unique} commit(s) not on the target")
        if git["recovery_needed"] and not (archived or reviewed):
            raise Blocked("uncommitted or untracked content must be preserved with an explicit recovery disposition")
        if (git["recovery_needed"] or not merged) and not (archived or reviewed or accept_recovery):
            result.state = BLOCKED
            result.reason = "unique changes require explicit recovery disposition"
            result.trigger = "recovery"
            result.code = CODE_DIRTY if git["recovery_needed"] else CODE_UNMERGED
            return result
        if not merged and not accept_recovery:
            result.state = BLOCKED
            result.reason = "branch is not merged; explicit recovery disposition required"
            result.trigger = "recovery"
            result.code = CODE_UNMERGED
            return result
        last = _last_activity(candidate)
        if last is None:
            raise Blocked("no trustworthy activity timestamp")
        age = (dt.datetime.now(dt.timezone.utc) - last).total_seconds()
        if age < retention_days * 86400:
            result.state = RECENT
            result.reason = f"activity {int(age // 3600)}h ago is inside the {retention_days}d grace period"
            result.code = CODE_RECENT
            return result
        result.state = ELIGIBLE
        result.trigger = "archive" if archived else ("reviewed" if reviewed else "merged")
        result.code = CODE_ARCHIVED if archived else (CODE_REVIEWED if reviewed else CODE_MERGED_CLEAN)
        result.reason = (
            "archived worktree is clean and quiescent"
            if archived
            else ("reviewed worktree is merged and quiescent" if reviewed else "branch is merged and quiescent")
        )
        if git["recovery_needed"]:
            result.reason += " (recovery bundle will be created)"
        return result
    except Blocked as error:
        result.state = BLOCKED
        result.reason = error.reason
        result.bytes = error.bytes_reclaimable or result.bytes
        result.code = _blocked_code(error.reason)
        return result
    except (OSError, sqlite3.Error, LifecycleError) as error:
        result.state = UNKNOWN
        result.reason = f"{type(error).__name__}: {error}"
        return result


def _blocked_code(reason: str) -> str:
    lowered = reason.lower()
    if "symlink" in lowered or "outside the managed root" in lowered or "does not match" in lowered or "missing" in lowered:
        return CODE_INVALID
    if "not terminal" in lowered:
        return CODE_NOT_TERMINAL
    if "merge" in lowered:
        return CODE_UNMERGED
    if "uncommitted" in lowered or "untracked" in lowered:
        return CODE_DIRTY
    return "blocked"


def build_context(
    items: list[Candidate], *, attestation: dict[str, Any] | None = None,
) -> dict[str, Any]:
    paths = [item.path for item in items if item.path]
    managed = {str(item.task.get("worker_unit")) for item in items if item.task.get("worker_unit")}
    scopes = {}
    for item in items:
        if item.path and item.path not in scopes:
            scopes[item.path] = managed_scope(item.task)
    return {
        "processes": scan_processes(paths, managed, attestation=attestation),
        "dev_rows": _dev_rows(),
        "panes": tmux_panes(),
        "scopes": scopes,
    }


def scan(
    *, retention_days: int = DEFAULT_RETENTION_DAYS, record_observations: bool = True,
    accept_recovery: bool = False, limit: int | None = None,
    attestation: dict[str, Any] | None = None,
) -> list[Assessment]:
    if record_observations:
        init_schema()
    items = candidates()
    if limit is not None:
        items = items[: max(0, limit)]
    contexts = build_context(items, attestation=attestation)
    assessments = [
        assess(item, context=contexts, retention_days=retention_days, accept_recovery=accept_recovery)
        for item in items
    ]
    counts: dict[str, int] = {}
    for item in items:
        counts[item.path] = counts.get(item.path, 0) + 1
    for assessment in assessments:
        if counts.get(assessment.path, 0) > 1:
            assessment.state = BLOCKED
            assessment.reason = "multiple task records claim the same worktree path"
    if record_observations:
        for item in assessments:
            _update_observation(item)
    return assessments


# --- reservation --------------------------------------------------------------


def _owner() -> str:
    return f"{os.getpid()}@{os.uname().nodename}"


def _claim(path: str, task_id: str | None, project_id: str | None, operation: str, expected: str) -> int:
    with connect(write=True) as connection:
        if not _require_schema(connection):
            raise LifecycleError("lifecycle schema is not initialized")
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute("SELECT state,fence FROM worktree_lifecycle WHERE path=?", (path,)).fetchone()
        if not row or row["state"] != expected:
            connection.rollback()
            raise Blocked(f"worktree state is {row['state'] if row else 'missing'}, not {expected}")
        fence = int(row["fence"]) + 1
        changed = connection.execute(
            "UPDATE worktree_lifecycle SET state=?,operation=?,owner=?,fence=?,updated_at=?,attempts=attempts+1 "
            "WHERE path=? AND state=? AND fence=?",
            (RESERVED, operation, _owner(), fence, now_iso(), path, expected, row["fence"]),
        ).rowcount
        if changed != 1:
            connection.rollback()
            raise Blocked("lifecycle reservation lost a fencing race")
        connection.commit()
        return fence


def _transition(path: str, fence: int, state: str, *, reason: str | None = None, **values: Any) -> None:
    assignments = ["state=?", "updated_at=?", "fence=fence"]
    params: list[Any] = [state, now_iso()]
    if reason is not None:
        assignments.append("reason=?")
        params.append(reason)
    for key, value in values.items():
        assignments.append(f"{key}=?")
        params.append(value)
    params.extend([path, fence])
    with connect(write=True) as connection:
        changed = connection.execute(
            f"UPDATE worktree_lifecycle SET {', '.join(assignments)} WHERE path=? AND fence=?",
            params,
        ).rowcount
    if changed != 1:
        raise Blocked("lifecycle record changed while a reservation was held")


def admission_block(path: str | None, *, resume: bool = False) -> str | None:
    """Return a human reason when admission must be refused; None when allowed."""
    if not path:
        return None
    try:
        row = record(str(path))
    except (LifecycleError, sqlite3.Error, OSError) as error:
        return f"lifecycle state is unavailable: {error}"
    if not row:
        return None
    if row["state"] in BLOCKING_STATES:
        return "the worktree is reserved for lifecycle cleanup"
    if row["state"] in {QUARANTINED}:
        return "the worktree is quarantined; restore it before resuming"
    if row["state"] in {RETIRED, PURGED}:
        return "the worktree was retired; restore it from its recovery bundle first"
    if resume and row.get("dependency_state") == "restore_required":
        return "task dependencies were cleaned and must be restored before resuming"
    return None


def assert_admission(task: dict[str, Any], *, resume: bool = False) -> None:
    reason = admission_block(task.get("worktree"), resume=resume)
    if reason:
        raise LifecycleError(reason)


def register_worktree(task_id: str, project_id: str | None, path: str, *, base_commit: str | None = None) -> None:
    if not path:
        return
    init_schema()
    with connect(write=True) as connection:
        if not _require_schema(connection):
            return
        connection.execute(
            """
            INSERT INTO worktree_lifecycle(path,task_id,project_id,state,updated_at,reason,base_commit)
            VALUES (?,?,?,?,?,?,?)
            ON CONFLICT(path) DO UPDATE SET task_id=excluded.task_id, project_id=excluded.project_id
            """,
            (str(path), task_id, project_id, DORMANT, now_iso(), "registered at task launch", base_commit),
        )


def record_worker_identity(path: str | None, unit: str | None, pid: Any) -> None:
    """Remember (pid, start-time) so a recycled pid can never look like this task."""
    if not path or not pid:
        return
    identity = pid_identity(pid)
    if identity is None:
        return
    try:
        init_schema()
        with connect(write=True) as connection:
            if not _require_schema(connection):
                return
            stored: list[dict[str, Any]] = []
            row = connection.execute(
                "SELECT owner_identities FROM worktree_lifecycle WHERE path=?", (str(path),)
            ).fetchone()
            if row and row["owner_identities"]:
                try:
                    stored = json.loads(row["owner_identities"])
                except ValueError:
                    stored = []
            stored = [entry for entry in stored if process_identity_alive(entry.get("identity"))]
            stored.append({"unit": unit, "identity": identity, "recorded_at": now_iso()})
            connection.execute(
                "UPDATE worktree_lifecycle SET owner_identities=? WHERE path=?",
                (json.dumps(stored[-20:]), str(path)),
            )
    except (sqlite3.Error, LifecycleError, OSError):
        return


def owner_identities(path: str | None) -> list[dict[str, Any]]:
    if not path:
        return []
    try:
        with connect() as connection:
            if not _require_schema(connection):
                return []
            row = connection.execute(
                "SELECT owner_identities FROM worktree_lifecycle WHERE path=?", (str(path),)
            ).fetchone()
    except (sqlite3.Error, LifecycleError, OSError):
        return []
    if not row or not row["owner_identities"]:
        return []
    try:
        stored = json.loads(row["owner_identities"])
    except ValueError:
        return []
    return [entry for entry in stored if isinstance(entry, dict)]


# --- recovery bundles ---------------------------------------------------------


def _recovery_store() -> Path:
    store = _private_directory(RECOVERY_ROOT)
    entries = list(store.iterdir())
    if any(item.is_symlink() for item in entries):
        raise Blocked("recovery store contains a symlink")
    if len(entries) > MAX_RECOVERY_ENTRIES * 3:
        raise Blocked("bounded recovery store is full")
    return store


def _valid_task_id(task_id: str | None) -> bool:
    return bool(task_id) and bool(re.fullmatch(r"[A-Za-z0-9._-]{1,120}", str(task_id)))


def _untracked_archive(path: Path, names: list[str], destination: Path) -> tuple[int, list[list[str]]]:
    external_links: list[list[str]] = []
    if not names:
        destination.write_bytes(b"")
        os.chmod(destination, 0o600)
        return 0, external_links
    total = 0
    with tarfile.open(destination, "w:gz", compresslevel=3) as archive:
        for name in names:
            candidate = (path / name).resolve()
            if not _inside(candidate, path):
                raise Blocked(f"untracked path escapes the worktree: {name}")
            if not candidate.exists() and not candidate.is_symlink():
                continue
            info = candidate.lstat()
            size = getattr(info, "st_blocks", 0) * 512 or info.st_size
            if total + size > MAX_UNTRACKED_BYTES:
                raise Blocked("untracked content exceeds the recovery bundle limit")
            if stat.S_ISLNK(info.st_mode):
                link_target = os.readlink(candidate)
                resolved = Path(link_target)
                if not resolved.is_absolute():
                    resolved = candidate.parent / resolved
                if not _inside(Path(os.path.normpath(str(resolved))), path):
                    external_links.append([name, link_target])
                    total += size
                    continue
            total += size
            archive.add(candidate, arcname=name, recursive=True)
    os.chmod(destination, 0o600)
    return destination.stat().st_size, external_links


def create_recovery_bundle(assessment: Assessment, git: dict[str, Any], *, label: str) -> dict[str, Any]:
    store = _recovery_store()
    task_id = assessment.task_id
    if not _valid_task_id(task_id):
        raise Blocked("invalid task identifier for recovery")
    stem = f"{task_id}-{label}"
    bundle = store / f"{stem}.bundle"
    patch = store / f"{stem}.patch"
    untracked = store / f"{stem}.untracked.tar.gz"
    manifest = store / f"{stem}.json"
    for existing in (bundle, patch, untracked, manifest):
        if existing.exists():
            raise Blocked(f"recovery record already exists: {existing.name}")
    path = Path(assessment.path)
    temporary = store / f".{stem}.{os.getpid()}.bundle.tmp"
    try:
        created = _run_git(path, "bundle", "create", str(temporary), git["branch"], timeout=180)
        if created.returncode != 0:
            raise Blocked(f"could not create recovery bundle: {(created.stderr or created.stdout).strip()[:200]}")
        os.chmod(temporary, 0o600)
        verified = _run_git(path, "bundle", "verify", str(temporary), timeout=180)
        heads = _run_git(path, "bundle", "list-heads", str(temporary), timeout=60)
        if verified.returncode != 0 or heads.returncode != 0:
            raise Blocked("recovery bundle verification failed")
        expected = f"{git['head']} refs/heads/{git['branch']}"
        if not any(line.strip() == expected for line in heads.stdout.splitlines()):
            raise Blocked("recovery bundle does not contain the recorded branch and commit")
        size = temporary.stat().st_size
        if size > MAX_BUNDLE_BYTES:
            raise Blocked("recovery bundle exceeds the size limit")
        os.replace(temporary, bundle)
    finally:
        temporary.unlink(missing_ok=True)

    diff = _run_git(path, "diff", "--binary", "HEAD", timeout=120)
    patch_bytes = diff.stdout.encode("utf-8") if diff.returncode == 0 else b""
    _atomic_write(patch, patch_bytes)
    preserved = list(git.get("untracked") or []) + list(git.get("ignored") or [])
    untracked_size, external_links = _untracked_archive(path, preserved, untracked)
    record_data = {
        "schema": 1,
        "task_id": task_id,
        "path": str(path),
        "repository": git["repository"],
        "branch": git["branch"],
        "head": git["head"],
        "target_ref": git.get("target_ref"),
        "merged": git.get("merged"),
        "unique_commits": git.get("unique_commits"),
        "dirty": git.get("dirty"),
        "untracked": git.get("untracked") or [],
        "ignored": git.get("ignored") or [],
        "created_at": now_iso(),
        "label": label,
        "bundle": bundle.name,
        "bundle_sha256": _sha256_file(bundle),
        "bundle_bytes": bundle.stat().st_size,
        "patch": patch.name,
        "patch_sha256": _sha256_file(patch),
        "patch_bytes": len(patch_bytes),
        "untracked_archive": untracked.name,
        "untracked_archive_sha256": _sha256_file(untracked),
        "untracked_archive_bytes": untracked_size,
        "external_links": external_links,
    }
    _atomic_write(manifest, (json.dumps(record_data, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    verify_recovery(manifest, repository=git["repository"])
    return {"manifest": str(manifest), "bundle": str(bundle), "data": record_data}


def verify_recovery(manifest_path: Path, *, repository: str | None = None) -> dict[str, Any]:
    manifest_path = Path(manifest_path)
    info = manifest_path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
        raise Blocked("recovery manifest must be a private user-owned file")
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    if data.get("schema") != 1:
        raise Blocked("unsupported recovery manifest schema")
    for key in ("bundle", "patch", "untracked_archive"):
        name = data.get(key)
        if not isinstance(name, str) or Path(name).name != name:
            raise Blocked(f"invalid recovery {key} name")
        target = manifest_path.parent / name
        if not target.is_file() or target.is_symlink():
            raise Blocked(f"recovery {key} is missing")
        if _sha256_file(target) != data.get(f"{key}_sha256"):
            raise Blocked(f"recovery {key} checksum mismatch")
    repository = repository or data.get("repository")
    if not repository or not Path(repository).is_dir():
        raise Blocked("recovery repository is missing")
    bundle = manifest_path.parent / data["bundle"]
    verified = _run_git(Path(repository), "bundle", "verify", str(bundle), timeout=180)
    heads = _run_git(Path(repository), "bundle", "list-heads", str(bundle), timeout=60)
    expected = f"{data['head']} refs/heads/{data['branch']}"
    if verified.returncode != 0 or heads.returncode != 0 or not any(
        line.strip() == expected for line in heads.stdout.splitlines()
    ):
        raise Blocked("recovery bundle verification failed")
    patch = manifest_path.parent / data["patch"]
    if patch.stat().st_size:
        with tempfile.TemporaryDirectory(prefix="agent-hub-recovery-check-") as temporary:
            restored = Path(temporary) / "check"
            added = _run_git(Path(repository), "worktree", "add", "--detach", str(restored), data["head"], timeout=120)
            if added.returncode != 0:
                raise Blocked("could not create a disposable worktree to prove recovery")
            try:
                applied = _run_git(restored, "apply", "--check", str(patch), timeout=120)
                if applied.returncode != 0:
                    raise Blocked("recovery patch does not apply to the recorded commit")
            finally:
                _run_git(Path(repository), "worktree", "remove", "--force", str(restored), timeout=120)
    return data


def _validate_restore_path(destination: Path) -> Path:
    root = WORKTREE_ROOT.resolve(strict=True)
    lexical = Path(os.path.abspath(destination))
    if lexical == root or not _inside(lexical, root):
        raise Blocked("restore destination is outside the managed worktree root")
    parent = lexical.parent
    try:
        if not parent.is_dir():
            raise Blocked("restore parent directory is missing")
        if parent.resolve(strict=True) != Path(os.path.abspath(parent)):
            raise Blocked("restore destination path contains a symlink")
    except OSError as error:
        raise Blocked(f"cannot verify restore destination: {error}") from error
    current = lexical
    while current != root:
        if current.is_symlink():
            raise Blocked("restore destination path contains a symlink")
        current = current.parent
    return lexical


def _safe_extract(archive: tarfile.TarFile, destination: Path) -> None:
    root = Path(os.path.abspath(destination))
    for member in archive.getmembers():
        parts = Path(member.name).parts
        if not member.name or member.name.startswith("/") or ".." in parts:
            raise Blocked("recovery archive contains an unsafe member path")
        if member.isdev() or member.isfifo():
            raise Blocked("recovery archive contains a device or FIFO")
        if member.issym() or member.islnk():
            target = Path(member.linkname)
            if not target.is_absolute():
                target = (root / Path(member.name).parent / target)
            normalized = Path(os.path.normpath(str(target)))
            if not _inside(normalized, root):
                raise Blocked(f"recovery archive link escapes the worktree: {member.name}")
    archive.extractall(root, filter="fully_trusted")


def _manifest_candidates(store: Path, target: str) -> list[Path]:
    results = []
    for item in store.glob("*.json"):
        try:
            data = json.loads(item.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if data.get("task_id") == target or data.get("path") == target:
            results.append(item)
    return results


def _authoritative_manifest(target: str) -> Path:
    try:
        with connect() as connection:
            if _require_schema(connection):
                rows = connection.execute(
                    "SELECT manifest FROM worktree_lifecycle WHERE path=? OR task_id=? ORDER BY updated_at DESC",
                    (target, target),
                ).fetchall()
                for row in rows:
                    if row["manifest"] and Path(row["manifest"]).is_file():
                        return Path(row["manifest"])
    except (sqlite3.Error, LifecycleError, OSError):
        pass
    candidates_ = _manifest_candidates(_recovery_store(), target)
    if len(candidates_) == 1:
        return candidates_[0]
    if not candidates_:
        raise Blocked("no recovery manifest matches the requested worktree")
    raise Blocked("multiple recovery manifests match; pass the lifecycle path or restore from one explicitly")


def _restore_owns(destination: Path, head: str, repository: Path) -> bool:
    try:
        top = _run_git(destination, "rev-parse", "--show-toplevel")
        if top.returncode != 0 or Path(top.stdout.strip()).resolve() != destination.resolve():
            return False
        current = _run_git(destination, "rev-parse", "HEAD")
        if current.returncode != 0 or current.stdout.strip() != head:
            return False
        records = _run_git(repository, "worktree", "list", "--porcelain", "-z")
        if records.returncode != 0:
            return False
        listed = set(records.stdout.split("\0"))
        return f"worktree {destination}" in listed or f"worktree {Path(os.path.abspath(destination))}" in listed
    except (OSError, Blocked):
        return False


def restore(path_or_task: str, *, target: Path | None = None) -> dict[str, Any]:
    row = _record_for(path_or_task)
    if row and row.get("state") == QUARANTINED:
        return restore_quarantine(path_or_task)
    manifest_path = _authoritative_manifest(path_or_task)
    wheel = verify_recovery(manifest_path)
    destination = Path(target or wheel["path"])
    lexical = _validate_restore_path(destination)
    if lexical != Path(os.path.abspath(wheel["path"])):
        raise Blocked("restore must reattach the recorded worktree path")
    if destination.exists() or destination.is_symlink():
        raise Blocked("restore destination already exists")
    repository = Path(wheel["repository"])
    if not repository.is_dir():
        raise Blocked("recovery repository is missing")
    branch_ref = f"refs/heads/{wheel['branch']}"
    present = _run_git(repository, "rev-parse", "--verify", branch_ref)
    if present.returncode != 0:
        fetched = _run_git(
            repository, "fetch", str(manifest_path.parent / wheel["bundle"]), f"{branch_ref}:{branch_ref}"
        )
        if fetched.returncode != 0:
            raise Blocked("could not import the recovery branch")
    current = _run_git(repository, "rev-parse", "--verify", f"{branch_ref}^{{commit}}")
    if current.stdout.strip() != wheel["head"]:
        raise Blocked("recovery branch does not resolve to the recorded commit")
    added = _run_git(repository, "worktree", "add", str(destination), wheel["branch"], timeout=120)
    if added.returncode != 0:
        raise Blocked("git refused to restore the worktree")
    try:
        if destination.resolve(strict=True) != lexical:
            raise Blocked("restored worktree resolved to a different path")
        patch = manifest_path.parent / wheel["patch"]
        if patch.stat().st_size:
            applied = _run_git(destination, "apply", str(patch), timeout=120)
            if applied.returncode != 0:
                raise Blocked("restored worktree exists but the saved patch did not apply")
        untracked = manifest_path.parent / wheel["untracked_archive"]
        if untracked.stat().st_size:
            with tarfile.open(untracked, "r:gz") as archive:
                _safe_extract(archive, destination)
        for relative, link_target in (wheel.get("external_links") or []):
            link_path = destination / relative
            if link_path.exists() or link_path.is_symlink():
                continue
            target_path = Path(link_target)
            allowed = False
            for allowed_root in (repository, WORKTREE_ROOT):
                try:
                    allowed = _inside(target_path.resolve(strict=False), allowed_root.resolve(strict=True))
                except OSError:
                    allowed = False
                if allowed:
                    break
            if not allowed:
                raise Blocked(f"recovery link target is outside trusted roots: {link_target}")
            link_path.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(link_target, link_path)
        actual = _run_git(destination, "rev-parse", "HEAD").stdout.strip()
        if actual != wheel["head"]:
            raise Blocked("restored worktree commit differs from the manifest")
    except Exception:
        if _restore_owns(destination, wheel["head"], repository):
            _run_git(repository, "worktree", "remove", "--force", str(destination), timeout=120)
        raise
    with connect(write=True) as connection:
        connection.execute(
            "UPDATE worktree_lifecycle SET state=?,updated_at=?,reason=?,dependency_state='restore_required',bundle=?,manifest=? "
            "WHERE path=?",
            (RESTORED, now_iso(), "restored from recovery bundle",
             str(manifest_path.parent / wheel["bundle"]), str(manifest_path), str(destination)),
        )
    _audit({"task_id": wheel["task_id"], "path": str(destination), "operation": "restore", "state": RESTORED, "result": "restored"})
    return {"result": "restored", "path": str(destination), "branch": wheel["branch"], "head": wheel["head"]}


# --- retirement ---------------------------------------------------------------


def _global_lock() -> Path:
    directory = _private_directory(LOCK_DIR / "reaper")
    return directory


@contextmanager
def _global_cleanup_lock() -> Iterator[None]:
    import fcntl

    directory = _global_lock()
    path = directory / "global-cleanup.lock"
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Blocked("another lifecycle operation is running") from None
        yield
    finally:
        os.close(descriptor)


def _fresh_assessment(
    path: str, *, retention_days: int, accept_recovery: bool = False, lock_held: bool = False,
    attestation: dict[str, Any] | None = None,
) -> Assessment:
    items = [item for item in candidates() if item.path == path]
    if len(items) != 1:
        raise Blocked("worktree does not have exactly one task record")
    context = build_context(items, attestation=attestation)
    return assess(
        items[0], context=context, retention_days=retention_days,
        accept_recovery=accept_recovery, lock_held=lock_held,
    )


def _file_digest(path: Path, limit: int = 4 * 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        remaining = limit
        while remaining > 0:
            chunk = stream.read(min(1024 * 1024, remaining))
            if not chunk:
                break
            digest.update(chunk)
            remaining -= len(chunk)
    return digest.hexdigest()


def _content_fingerprint(root: Path, git: dict[str, Any]) -> str:
    digest = hashlib.sha256()
    digest.update(str(git.get("head")).encode())
    digest.update(str(git.get("branch")).encode())
    diff = _run_git(root, "diff", "--binary", "HEAD", timeout=120)
    digest.update(hashlib.sha256(diff.stdout.encode("utf-8", errors="replace")).digest())
    names = sorted(set(git.get("tracked_changes") or []) | set(git.get("untracked") or []) | set(git.get("ignored") or []))
    for name in names:
        candidate = root / name
        digest.update(name.encode())
        try:
            info = candidate.lstat()
        except OSError:
            digest.update(b"missing")
            continue
        digest.update(str(info.st_mode).encode())
        if stat.S_ISLNK(info.st_mode):
            digest.update(os.readlink(candidate).encode())
        elif stat.S_ISREG(info.st_mode):
            digest.update(str(info.st_size).encode())
            if info.st_size <= 4 * 1024 * 1024:
                digest.update(_file_digest(candidate).encode())
            else:
                digest.update(str(info.st_mtime_ns).encode())
        elif stat.S_ISDIR(info.st_mode):
            digest.update(str(info.st_mtime_ns).encode())
            try:
                digest.update(str(len(os.listdir(candidate))).encode())
            except OSError:
                digest.update(b"unreadable")
    return digest.hexdigest()


def _ensure_recovery(assessment: Assessment, git: dict[str, Any], label: str) -> dict[str, Any]:
    unique = f"{label}-{uuid.uuid4().hex[:12]}"
    return create_recovery_bundle(assessment, git, label=unique)


def _changed_after_snapshot(
    path: str, project_id: str | None, fingerprint: str,
    snapshot: dict[str, Any], attestation: dict[str, Any] | None,
) -> str | None:
    project = _project_rows().get(str(project_id)) if project_id else None
    current = git_state(Path(path), project)
    if _content_fingerprint(Path(path), current) != fingerprint:
        return "worktree content changed after the recovery snapshot"
    evidence = scan_processes([path], set(), attestation=attestation)
    if evidence.get("matched", {}).get(path):
        return "a process entered the worktree after the recovery snapshot"
    if not evidence.get("complete"):
        return "process evidence became incomplete after the recovery snapshot"
    return None


def retire(
    assessment: Assessment, *, retention_days: int, accept_recovery: bool = False,
    attestation: dict[str, Any] | None = None,
) -> dict[str, Any]:
    path = assessment.path
    if assessment.state not in {ELIGIBLE, BLOCKED}:
        raise Blocked(f"worktree state {assessment.state} cannot be retired")
    fence = _claim(path, assessment.task_id, assessment.project_id, "retirement", assessment.state)
    bundle_info: dict[str, Any] | None = None
    destructive = False
    try:
        _transition(path, fence, QUIESCED, reason="reservation held; rechecking evidence")
        fresh = _fresh_assessment(
            path, retention_days=retention_days, accept_recovery=accept_recovery, lock_held=True,
            attestation=attestation,
        )
        if fresh.state == ELIGIBLE:
            pass
        elif fresh.state == BLOCKED and fresh.trigger == "recovery":
            if not accept_recovery:
                bundle_info = _ensure_recovery(fresh, fresh.git, "unmerged")
                _transition(path, fence, BLOCKED, reason="unique work saved; explicit recovery disposition required",
                            bundle=bundle_info["bundle"], manifest=bundle_info["manifest"])
                _audit({"task_id": assessment.task_id, "path": path, "operation": "preserve",
                        "state": BLOCKED, "result": "preserved", "fence": fence,
                        "details": {"manifest": bundle_info["manifest"]}})
                return {"result": "blocked", "reason": "unique work requires explicit disposition",
                        "manifest": bundle_info["manifest"]}
        else:
            _transition(path, fence, fresh.state if fresh.state in {ACTIVE, RECENT, PROTECTED, BLOCKED} else BLOCKED,
                        reason=f"final check: {fresh.reason}")
            _audit({"task_id": assessment.task_id, "path": path, "operation": "retirement",
                    "state": fresh.state, "result": "skipped", "reason": fresh.reason, "fence": fence})
            return {"result": "skipped", "reason": fresh.reason}
        git = fresh.git
        force_remove = bool(git.get("recovery_needed"))
        fingerprint = _content_fingerprint(Path(path), git)
        bundle_info = _ensure_recovery(fresh, git, "retirement")
        changed = _changed_after_snapshot(path, fresh.project_id, fingerprint, git, attestation)
        if changed:
            raise Blocked(changed)
        _transition(path, fence, VERIFIED, reason="evidence verified; recovery bundle validated",
                    bundle=(bundle_info or {}).get("bundle"),
                    manifest=(bundle_info or {}).get("manifest"),
                    bytes=fresh.bytes,
                    trigger=fresh.trigger,
                    target_ref=git.get("target_ref"),
                    head_commit=git.get("head"),
                    base_commit=(candidate_base(path) or None))
        _transition(path, fence, RETIRING, reason="native git worktree remove started")
        destructive = True
        current = Path(path).lstat()
        if (current.st_dev, current.st_ino) != (
            fresh.evidence.get("st_dev"), fresh.evidence.get("st_ino")
        ) or stat.S_ISLNK(current.st_mode):
            raise Blocked("worktree path identity changed before removal")
        remove_args = ["worktree", "remove", path]
        if force_remove:
            remove_args.insert(2, "--force")
        result = _run_git(Path(git["repository"]), *remove_args, timeout=120)
        if result.returncode != 0:
            raise Blocked(f"git worktree remove failed: {(result.stderr or result.stdout).strip()[:240]}")
        _run_git(Path(git["repository"]), "worktree", "prune", timeout=60)
        if Path(path).exists():
            raise Blocked("worktree path still exists after git worktree remove")
        _transition(path, fence, RETIRED, reason="worktree retired", operation=None, bytes=fresh.bytes,
                    bundle=(bundle_info or {}).get("bundle"), manifest=(bundle_info or {}).get("manifest"))
        _audit({"task_id": assessment.task_id, "path": path, "operation": "retirement", "state": RETIRED,
                "result": "retired", "bytes": fresh.bytes, "fence": fence,
                "details": {"trigger": fresh.trigger, "forced": bool(force_remove),
                            "manifest": (bundle_info or {}).get("manifest")}})
        return {"result": "retired", "bytes": fresh.bytes, "task_id": assessment.task_id,
                "manifest": (bundle_info or {}).get("manifest")}
    except Exception as error:
        state = FAILED if destructive else BLOCKED
        try:
            _transition(path, fence, state, reason=str(error)[:240], last_error=str(error)[:500])
        except Exception:
            pass
        _audit({"task_id": assessment.task_id, "path": path, "operation": "retirement",
                "state": state, "result": "failed", "reason": str(error)[:240], "fence": fence})
        raise


def quarantine(
    assessment: Assessment, *, retention_days: int, accept_recovery: bool = False,
    attestation: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Move a fully qualified worktree aside without deleting anything.

    Quarantine is the only transition that is both reversible and does not depend on the
    final byte-level deletion being safe. It still requires the complete evidence gate and a
    verified recovery bundle, because the directory is moved away from its recorded path.
    """
    path = assessment.path
    if assessment.state != ELIGIBLE:
        raise Blocked(f"worktree state {assessment.state} cannot be quarantined")
    fence = _claim(path, assessment.task_id, assessment.project_id, "quarantine", assessment.state)
    destination: Path | None = None
    try:
        _transition(path, fence, QUIESCED, reason="quarantine reservation held; rechecking evidence")
        fresh = _fresh_assessment(
            path, retention_days=retention_days, accept_recovery=accept_recovery,
            lock_held=True, attestation=attestation,
        )
        if fresh.state != ELIGIBLE:
            _transition(path, fence, BLOCKED, reason=f"final check: {fresh.reason}")
            return {"result": "skipped", "reason": fresh.reason, "task_id": assessment.task_id}
        git = fresh.git
        bundle_info = _ensure_recovery(fresh, git, "quarantine")
        fingerprint = _content_fingerprint(Path(path), git)
        changed = _changed_after_snapshot(path, fresh.project_id, fingerprint, git, attestation)
        if changed:
            raise Blocked(changed)
        store = _private_directory(QUARANTINE_ROOT)
        if store.is_symlink():
            raise Blocked("quarantine store is a symlink")
        name = f"{re.sub(r'[^A-Za-z0-9_.-]+', '-', f'{assessment.project_id}-{assessment.task_id}')}-{uuid.uuid4().hex[:10]}"
        destination = store / name
        if destination.exists() or destination.is_symlink():
            raise Blocked("quarantine destination already exists")
        source_info = Path(path).lstat()
        if source_info.st_dev != store.stat().st_dev:
            raise Blocked("quarantine store is on a different filesystem; refusing a copy-based move")
        _transition(
            path, fence, VERIFIED, reason="evidence verified; recovery bundle validated for quarantine",
            bundle=bundle_info["bundle"], manifest=bundle_info["manifest"], bytes=fresh.bytes,
            trigger=fresh.trigger, target_ref=git.get("target_ref"), head_commit=git.get("head"),
            evidence_complete=1 if fresh.evidence.get("evidence_complete") else 0,
        )
        os.rename(path, destination)
        moved = destination.lstat()
        if (moved.st_dev, moved.st_ino) != (source_info.st_dev, source_info.st_ino):
            os.rename(destination, path)
            raise Blocked("quarantine move changed path identity; rolled back")
        if Path(path).exists() or Path(path).is_symlink():
            raise Blocked("original worktree path still exists after quarantine move")
        _transition(
            path, fence, QUARANTINED, reason="worktree moved to quarantine; contents intact",
            quarantined_path=str(destination), quarantined_at=now_iso(), operation=None,
        )
        _audit({"task_id": assessment.task_id, "path": path, "operation": "quarantine",
                "state": QUARANTINED, "result": "quarantined",
                "details": {"quarantine": str(destination), "manifest": bundle_info["manifest"]}})
        return {
            "result": "quarantined", "task_id": assessment.task_id, "bytes": fresh.bytes,
            "quarantine": str(destination), "manifest": bundle_info["manifest"],
        }
    except Exception as error:
        if destination is not None and destination.exists() and not Path(path).exists():
            try:
                os.rename(destination, path)
            except OSError:
                pass
        try:
            _transition(path, fence, BLOCKED, reason=str(error)[:240], last_error=str(error)[:500])
        except Exception:
            pass
        _audit({"task_id": assessment.task_id, "path": path, "operation": "quarantine",
                "state": BLOCKED, "result": "failed", "reason": str(error)[:240], "fence": fence})
        raise


def purge(path: str, *, attestation: dict[str, Any] | None = None) -> dict[str, Any]:
    """Delete a quarantined directory once its bundle is re-verified and nothing references it.

    The quarantine store is private (0700) and freshly created, so the permission reachability
    proof excludes every uid except the owner and root; root still has to be covered by an
    attestation when the unprivileged sweep cannot inspect it.
    """
    row = record(path)
    if not row or row["state"] != QUARANTINED:
        raise Blocked("only a quarantined worktree can be purged")
    target = row.get("quarantined_path")
    if not target:
        raise Blocked("quarantine record has no directory")
    destination = Path(target)
    if destination.is_symlink():
        raise Blocked("quarantine directory is a symlink")
    try:
        destination.relative_to(QUARANTINE_ROOT.resolve())
    except ValueError:
        raise Blocked("quarantine directory is outside the managed store") from None
    manifest = row.get("manifest")
    if not manifest or not Path(manifest).is_file():
        raise Blocked("quarantine record has no recovery manifest")
    verify_recovery(Path(manifest))
    store = destination.parent
    while store != QUARANTINE_ROOT and store.parent != store:
        if store.is_symlink():
            raise Blocked("quarantine path contains a symlink")
        store = store.parent
    evidence = scan_processes([str(destination)], set(), attestation=attestation)
    if not evidence.get("complete"):
        raise Blocked("process evidence for the quarantine directory is incomplete")
    if evidence.get("matched", {}).get(str(destination)):
        raise Blocked("a process still references the quarantine directory")
    fence = int(row["fence"]) + 1
    with connect(write=True) as connection:
        changed = connection.execute(
            "UPDATE worktree_lifecycle SET state=?,fence=?,updated_at=?,reason=?,operation='purge' "
            "WHERE path=? AND state=? AND fence=?",
            (RETIRING, fence, now_iso(), "purge started", path, QUARANTINED, row["fence"]),
        ).rowcount
    if changed != 1:
        raise Blocked("lifecycle record changed before the purge reservation")
    try:
        shutil.rmtree(destination)
    except OSError as error:
        _transition(path, fence, QUARANTINED, reason=f"purge failed: {error}"[:240], operation=None)
        raise Blocked(f"purge failed: {error}") from error
    if destination.exists():
        _transition(path, fence, QUARANTINED, reason="purge left the directory present", operation=None)
        raise Blocked("quarantine directory still exists after purge")
    _transition(path, fence, PURGED, reason="quarantined contents purged after bundle verification")
    _audit({"task_id": row.get("task_id"), "path": path, "operation": "purge", "state": PURGED,
            "result": "purged", "bytes": row.get("bytes"), "fence": fence,
            "details": {"manifest": manifest}})
    return {"result": "purged", "path": path, "bytes": row.get("bytes"), "quarantine": str(destination)}


def restore_quarantine(path_or_task: str) -> dict[str, Any]:
    row = _record_for(path_or_task)
    if not row or row["state"] != QUARANTINED:
        raise Blocked("worktree is not quarantined")
    source = Path(row.get("quarantined_path") or "")
    destination = Path(row["path"])
    if not source.is_dir() or source.is_symlink():
        raise Blocked("quarantine directory is missing")
    if destination.exists() or destination.is_symlink():
        raise Blocked("restore destination already exists")
    destination.parent.mkdir(parents=True, exist_ok=True)
    info = source.lstat()
    os.rename(source, destination)
    moved = destination.lstat()
    if (moved.st_dev, moved.st_ino) != (info.st_dev, info.st_ino):
        os.rename(destination, source)
        raise Blocked("restore move changed path identity; rolled back")
    repository = _repository_for(row, destination)
    if repository is not None:
        _run_git(repository, "worktree", "repair", str(destination), timeout=60)
    with connect(write=True) as connection:
        connection.execute(
            "UPDATE worktree_lifecycle SET state=?,updated_at=?,reason=?,quarantined_path=NULL "
            "WHERE path=?",
            (RESTORED, now_iso(), "restored from quarantine", str(destination)),
        )
    _audit({"task_id": row.get("task_id"), "path": str(destination), "operation": "restore_quarantine",
            "state": RESTORED, "result": "restored"})
    return {"result": "restored", "path": str(destination)}


def _record_for(path_or_task: str) -> dict[str, Any] | None:
    row = record(path_or_task)
    if row:
        return row
    with connect() as connection:
        if not _require_schema(connection):
            return None
        found = connection.execute(
            "SELECT * FROM worktree_lifecycle WHERE task_id=? ORDER BY updated_at DESC LIMIT 1",
            (path_or_task,),
        ).fetchone()
    return dict(found) if found else None


def _repository_for(row: dict[str, Any], destination: Path) -> Path | None:
    project = _project_rows().get(str(row.get("project_id"))) if row.get("project_id") else None
    candidate = (project or {}).get("path")
    if not candidate:
        return None
    repository = Path(candidate)
    return repository if (repository / ".git").exists() else None


def candidate_base(path: str) -> str | None:
    try:
        with connect() as connection:
            row = connection.execute("SELECT base_commit FROM worktree_lifecycle WHERE path=?", (path,)).fetchone()
    except sqlite3.Error:
        return None
    return row["base_commit"] if row else None


def recover(*, lease_seconds: int = DEFAULT_LEASE_SECONDS) -> list[dict[str, Any]]:
    init_schema()
    results: list[dict[str, Any]] = []
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=lease_seconds)
    with connect() as connection:
        rows = connection.execute(
            "SELECT * FROM worktree_lifecycle WHERE state IN ('reserved','quiesced','verified','retiring','quarantined')"
        ).fetchall()
    for row in rows:
        item = dict(row)
        updated = parse_time(item.get("updated_at"))
        if updated and updated > cutoff:
            continue
        path = Path(item["path"])
        state = item["state"]
        try:
            with worktree_lifecycle_lock(path, lock_dir=LOCK_DIR, timeout=0):
                with connect() as check:
                    fresh = check.execute(
                        "SELECT state,fence,updated_at FROM worktree_lifecycle WHERE path=?",
                        (item["path"],),
                    ).fetchone()
                if not fresh or fresh["state"] != state or fresh["fence"] != item["fence"] or fresh["updated_at"] != item["updated_at"]:
                    results.append({"path": item["path"], "from": state, "to": "skipped", "reason": "state changed concurrently"})
                    continue
                if state == QUARANTINED:
                    source = Path(item.get("quarantined_path") or "")
                    if path.exists() and not source.exists():
                        final = RESTORED
                        reason = "recovered: quarantine move never completed, path is intact"
                    elif source.is_dir() and not path.exists():
                        results.append({"path": item["path"], "from": state, "to": state,
                                        "reason": "quarantine move completed; purge or restore applies"})
                        continue
                    else:
                        final = FAILED
                        reason = "quarantine record and filesystem disagree; manual review required"
                elif state == "retiring":
                    final = FAILED
                    reason = "interrupted retirement needs manual recovery"
                    manifest = item.get("manifest")
                    data = None
                    if manifest and Path(manifest).is_file():
                        try:
                            data = verify_recovery(Path(manifest))
                        except (Blocked, OSError, ValueError) as error:
                            reason = f"interrupted retirement has no verified recovery: {error}"
                    if data:
                        repository = Path(data["repository"])
                        records = _run_git(repository, "worktree", "list", "--porcelain", "-z")
                        if records.returncode != 0:
                            reason = "cannot query the Git worktree registry"
                        elif not path.exists() and f"worktree {path}" not in records.stdout.split("\0"):
                            final = RETIRED
                            reason = "recovered: worktree already removed"
                elif path.exists():
                    final = BLOCKED
                    reason = "recovered stale reservation; re-evaluate before retrying"
                else:
                    final = FAILED
                    reason = "recovered reservation for a missing path"
                with connect(write=True) as connection:
                    changed = connection.execute(
                        "UPDATE worktree_lifecycle SET state=?,updated_at=?,reason=?,operation=NULL "
                        "WHERE path=? AND state=? AND fence=? AND updated_at=?",
                        (final, now_iso(), reason, item["path"], state, item["fence"], item["updated_at"]),
                    ).rowcount
                if changed != 1:
                    results.append({"path": item["path"], "from": state, "to": "skipped", "reason": "fencing CAS lost"})
                    continue
        except LifecycleLockBusy:
            results.append({"path": item["path"], "from": state, "to": "skipped", "reason": "worktree lock is held"})
            continue
        except Exception as error:
            final = FAILED
            reason = f"recovery check failed: {error}"
            try:
                with connect(write=True) as connection:
                    connection.execute(
                        "UPDATE worktree_lifecycle SET state=?,updated_at=?,reason=?,operation=NULL "
                        "WHERE path=? AND state=? AND fence=? AND updated_at=?",
                        (final, now_iso(), reason, item["path"], state, item["fence"], item["updated_at"]),
                    )
            except (sqlite3.Error, LifecycleError, OSError):
                pass
            results.append({"path": item["path"], "from": state, "to": final, "reason": reason})
            continue
        results.append({"path": item["path"], "from": state, "to": final, "reason": reason})
        _audit({"task_id": item.get("task_id"), "path": item["path"], "operation": "recovery",
                "state": final, "result": "recovered", "reason": reason})
    return results


def run(
    *, execute: bool = False, operation: str = "retirement", limit: int | None = None,
    retention_days: int = DEFAULT_RETENTION_DAYS, canary: str | None = None,
    accept_recovery: bool = False, min_used_percent: float = 0.0,
    min_free_gb: float = 0.0, confirm: bool = False, persist: bool = True,
    attestation_path: str | Path | None = None, stage: str = "retire",
) -> dict[str, Any]:
    if stage not in {"retire", "quarantine", "purge"}:
        raise Blocked(f"unsupported stage {stage}")
    if stage == "purge":
        return _run_purge(
            attestation_path=attestation_path, limit=limit, retention_days=retention_days,
            execute=execute, confirm=confirm,
        )
    if execute:
        if os.environ.get(ENABLE_ENV) != "1":
            raise Blocked(f"destructive lifecycle is disabled; set {ENABLE_ENV}=1")
        if not confirm:
            raise Blocked("destructive lifecycle requires explicit --confirm")
        persist = True
    attestation = load_attestation(attestation_path)
    recovered = recover() if persist else []
    assessments = scan(
        retention_days=retention_days, record_observations=persist,
        accept_recovery=accept_recovery, limit=limit, attestation=attestation,
    )
    theoretical = _theoretical_reclaimable(assessments)
    usage = disk_usage()
    if execute and min_used_percent and usage.get("used_percent", 0) < min_used_percent:
        return {"executed": False, "reason": f"disk use {usage.get('used_percent')}% is below {min_used_percent}%",
                "assessments": [_serialize(item) for item in assessments], "recovered": recovered}
    if execute and min_free_gb and usage.get("free_bytes", 0) > min_free_gb * 1024**3:
        return {"executed": False, "reason": f"free space is above the {min_free_gb} GiB threshold",
                "assessments": [_serialize(item) for item in assessments], "recovered": recovered}
    selected = [item for item in assessments if item.state == ELIGIBLE]
    if execute:
        selected += [
            item for item in assessments
            if item.state == BLOCKED and item.trigger == "recovery" and item.archived
        ]
    if canary:
        known = any(item.task_id == canary for item in assessments)
        selected = [item for item in selected if item.task_id == canary]
        if not known:
            raise Blocked(f"canary task {canary} has no worktree record")
    if limit is not None:
        selected = selected[: max(0, limit)]
    executed: list[dict[str, Any]] = []
    if execute:
        with _global_cleanup_lock():
            for item in selected:
                try:
                    with worktree_lifecycle_lock(Path(item.path), lock_dir=LOCK_DIR, timeout=0):
                        action = quarantine if stage == "quarantine" else retire
                        executed.append(action(
                            item, retention_days=retention_days, accept_recovery=accept_recovery,
                            attestation=attestation,
                        ))
                except LifecycleLockBusy:
                    executed.append({"result": "skipped", "reason": "worktree lock is held", "task_id": item.task_id})
                except Exception as error:
                    executed.append({"result": "failed", "reason": str(error), "task_id": item.task_id})
    else:
        for item in selected:
            _audit({"task_id": item.task_id, "path": item.path, "operation": "retirement",
                    "state": item.state, "result": "dry_run", "reason": item.reason, "bytes": item.bytes})
    proven = sum(item.bytes for item in assessments if item.state == ELIGIBLE)
    by_state: dict[str, int] = {}
    by_code: dict[str, int] = {}
    for item in assessments:
        by_state[item.state] = by_state.get(item.state, 0) + 1
        by_code[item.code] = by_code.get(item.code, 0) + 1
    return {
        "executed": execute,
        "operation": operation,
        "disk": usage,
        "eligible": len([item for item in assessments if item.state == ELIGIBLE]),
        "reclaimable_bytes": proven,
        "proven_reclaimable_bytes": proven,
        "theoretical_reclaimable_bytes": theoretical,
        "evidence_attested": bool(attestation),
        "counts": {"states": by_state, "codes": by_code},
        "assessments": [_serialize(item) for item in assessments],
        "actions": executed,
        "recovered": recovered,
    }


def _run_purge(
    *, attestation_path: str | Path | None, limit: int | None, retention_days: int,
    execute: bool, confirm: bool,
) -> dict[str, Any]:
    """Delete quarantined directories whose bundle has been re-verified and grace expired."""
    if execute:
        if os.environ.get(ENABLE_ENV) != "1":
            raise Blocked(f"destructive lifecycle is disabled; set {ENABLE_ENV}=1")
        if not confirm:
            raise Blocked("destructive lifecycle requires explicit --confirm")
    attestation = load_attestation(attestation_path)
    if execute and not attestation:
        raise Blocked("purge requires a fresh, complete root sweep attestation")
    init_schema()
    with connect() as connection:
        rows = [
            dict(row)
            for row in connection.execute(
                "SELECT path,task_id,quarantined_path,quarantined_at,bytes,fence FROM worktree_lifecycle "
                "WHERE state=? ORDER BY quarantined_at",
                (QUARANTINED,),
            ).fetchall()
        ]
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=retention_days)
    selected: list[dict[str, Any]] = []
    for row in rows:
        stamp = parse_time(row.get("quarantined_at"))
        if stamp is None or stamp > cutoff:
            continue
        if not row.get("quarantined_path"):
            continue
        selected.append(row)
    if limit is not None:
        selected = selected[: max(0, limit)]
    actions: list[dict[str, Any]] = []
    for row in selected:
        try:
            with worktree_lifecycle_lock(Path(row["path"]), lock_dir=LOCK_DIR, timeout=0):
                actions.append(purge(row["path"], attestation=attestation))
        except LifecycleLockBusy:
            actions.append({"result": "skipped", "reason": "worktree lock is held", "path": row["path"]})
        except Exception as error:
            actions.append({"result": "failed", "reason": str(error)[:200], "path": row["path"]})
    return {
        "executed": execute,
        "operation": "purge",
        "disk": disk_usage(),
        "purgeable": len(rows),
        "selected": len(selected),
        "purged_bytes": sum(item.get("bytes") or 0 for item in actions if item.get("result") == "purged"),
        "evidence_attested": bool(attestation),
        "actions": actions,
    }


def candidate_paths(include_quarantine: bool = True) -> list[str]:
    """Every path the root sweep must cover before any destructive decision."""
    init_schema()
    paths: list[str] = []
    seen: set[str] = set()
    for item in candidates():
        if item.path and item.path not in seen:
            seen.add(item.path)
            paths.append(item.path)
    if include_quarantine:
        with connect() as connection:
            rows = connection.execute(
                "SELECT quarantined_path FROM worktree_lifecycle WHERE state=? AND quarantined_path IS NOT NULL",
                (QUARANTINED,),
            ).fetchall()
        for row in rows:
            value = row["quarantined_path"]
            if value and value not in seen:
                seen.add(value)
                paths.append(value)
    return paths[:512]


def _theoretical_reclaimable(assessments: list[Assessment]) -> int:
    """Bytes that would be eligible if the only blocker were missing process evidence.

    This is a *bound*, never an authorization. It is reported separately so that no one
    mistakes it for bytes the current privilege level can actually reclaim.
    """
    total = 0
    for item in assessments:
        if item.state == ELIGIBLE:
            total += item.bytes
        elif item.state == UNKNOWN and item.code in {CODE_EVIDENCE_INCOMPLETE} and item.git.get("merged"):
            total += item.bytes
        elif item.state == BLOCKED and item.code in {CODE_EVIDENCE_INCOMPLETE} and item.git.get("merged"):
            total += item.bytes
    return total


def _serialize(item: Assessment) -> dict[str, Any]:
    return {
        "path": item.path,
        "task_id": item.task_id,
        "project_id": item.project_id,
        "state": item.state,
        "code": item.code,
        "reason": item.reason,
        "bytes": item.bytes,
        "dependency_bytes": item.dependency_bytes,
        "cache_bytes": item.cache_bytes,
        "trigger": item.trigger,
        "evidence": {
            "complete": item.evidence.get("evidence_complete"),
            "blocking_pids": item.evidence.get("blocking_pids"),
            "attested_by": item.evidence.get("attested_by"),
            "scope": {
                key: (item.evidence.get("scope") or {}).get(key)
                for key in ("unit", "active_state", "cgroup", "pids")
            },
        },
        "git": {
            key: item.git.get(key)
            for key in ("branch", "head", "target_ref", "merged", "unique_commits", "dirty", "untracked", "ignored")
        },
    }


# --- CLI ----------------------------------------------------------------------


def _print(value: Any) -> None:
    print(json.dumps(value, indent=2, sort_keys=True))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Agent Hub worktree lifecycle")
    parser.add_argument("--db", help="harness task database")
    parser.add_argument("--root", help="worktree root")
    sub = parser.add_subparsers(dest="command", required=True)
    scan_parser = sub.add_parser("scan", help="read-only inventory with reason codes")
    scan_parser.add_argument("--retention-days", type=int, default=DEFAULT_RETENTION_DAYS)
    scan_parser.add_argument("--no-record", action="store_true")
    scan_parser.add_argument("--limit", type=int)
    scan_parser.add_argument("--attestation", help="root sweep attestation JSON")
    run_parser = sub.add_parser("run")
    run_parser.add_argument("--execute", action="store_true")
    run_parser.add_argument("--confirm", action="store_true")
    run_parser.add_argument("--operation", default="retirement", choices=("retirement",))
    run_parser.add_argument("--stage", default="retire", choices=("retire", "quarantine"))
    run_parser.add_argument("--limit", type=int)
    run_parser.add_argument("--retention-days", type=int, default=DEFAULT_RETENTION_DAYS)
    run_parser.add_argument("--canary")
    run_parser.add_argument("--accept-recovery", action="store_true")
    run_parser.add_argument("--min-used-percent", type=float, default=0.0)
    run_parser.add_argument("--min-free-gb", type=float, default=0.0)
    run_parser.add_argument("--attestation", help="root sweep attestation JSON")
    candidates_parser = sub.add_parser("candidates", help="paths the root sweep must cover")
    candidates_parser.add_argument("--output", help="write the list here instead of stdout")
    candidates_parser.add_argument("--no-quarantine", action="store_true")
    sub.add_parser("recover")
    sub.add_parser("status")
    restore_parser = sub.add_parser("restore")
    restore_parser.add_argument("task")
    purge_parser = sub.add_parser("purge")
    purge_parser.add_argument("task")
    purge_parser.add_argument("--attestation")
    release_parser = sub.add_parser("release")
    release_parser.add_argument("path")
    release_parser.add_argument("--state", default=BLOCKED)
    deps_parser = sub.add_parser("dependencies-restored")
    deps_parser.add_argument("path")
    admission_parser = sub.add_parser("admission")
    admission_parser.add_argument("path")
    admission_parser.add_argument("--resume", action="store_true")
    args = parser.parse_args(argv)
    global DB_PATH, WORKTREE_ROOT
    if args.db:
        DB_PATH = Path(args.db)
    if args.root:
        WORKTREE_ROOT = Path(args.root)
    try:
        if args.command == "scan":
            result = run(
                execute=False, retention_days=args.retention_days,
                persist=not args.no_record, limit=args.limit,
                attestation_path=args.attestation,
            )
            _print(result)
        elif args.command == "run":
            result = run(
                execute=args.execute, confirm=args.confirm, limit=args.limit,
                retention_days=args.retention_days, canary=args.canary,
                accept_recovery=args.accept_recovery, min_used_percent=args.min_used_percent,
                min_free_gb=args.min_free_gb, attestation_path=args.attestation,
                stage=args.stage,
            )
            _print(result)
        elif args.command == "purge":
            _print(purge(args.task, attestation=load_attestation(args.attestation)))
        elif args.command == "candidates":
            paths = candidate_paths(include_quarantine=not args.no_quarantine)
            listing = "\n".join(paths) + ("\n" if paths else "")
            if args.output:
                target = Path(args.output)
                target.parent.mkdir(parents=True, exist_ok=True)
                temporary = target.with_name(f".{target.name}.{os.getpid()}.tmp")
                temporary.write_text(listing)
                os.chmod(temporary, 0o600)
                os.replace(temporary, target)
                _print({"output": str(target), "candidates": len(paths)})
            else:
                sys.stdout.write(listing)
        elif args.command == "recover":
            _print(recover())
        elif args.command == "status":
            _print(summary())
        elif args.command == "restore":
            _print(restore(args.task))
        elif args.command == "release":
            with connect(write=True) as connection:
                changed = connection.execute(
                    "UPDATE worktree_lifecycle SET state=?,updated_at=?,reason='released by operator' WHERE path=?",
                    (args.state, now_iso(), args.path),
                ).rowcount
            _print({"released": bool(changed), "path": args.path, "state": args.state})
        elif args.command == "dependencies-restored":
            with connect(write=True) as connection:
                changed = connection.execute(
                    "UPDATE worktree_lifecycle SET dependency_state='present',updated_at=? WHERE path=?",
                    (now_iso(), args.path),
                ).rowcount
            _print({"restored": bool(changed), "path": args.path})
        elif args.command == "admission":
            reason = admission_block(args.path, resume=args.resume)
            _print({"allowed": reason is None, "reason": reason})
        return 0
    except Blocked as error:
        _print({"error": error.reason})
        return 2
    except LifecycleError as error:
        _print({"error": str(error)})
        return 1


if __name__ == "__main__":
    sys.exit(main())
