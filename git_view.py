"""Read-only, bounded Git views for Agent Hub sessions."""

from __future__ import annotations

import ntpath
import os
import signal
import selectors
import subprocess
import time
from pathlib import Path
from typing import Any, Mapping, NamedTuple

import hub_logger

logger = hub_logger.get_logger("git")


COMMAND_TIMEOUT = 5.0
MAX_STATUS_OUTPUT = 512 * 1024
MAX_DIFF_OUTPUT = 512 * 1024
MAX_FILES = 2000
MAX_COMMITS = 20
MAX_UNTRACKED_BYTES = 1024 * 1024
MAX_ERROR_OUTPUT = 16 * 1024
MAX_UNTRACKED_TOTAL_BYTES = 8 * 1024 * 1024


class GitViewError(ValueError):
    """A task cannot be represented as a safe Git view."""


class _CommandResult(NamedTuple):
    stdout: bytes
    stderr: bytes
    returncode: int
    timed_out: bool
    output_truncated: bool


class _StatusEntry(NamedTuple):
    path: str
    code: str
    staged: bool
    unstaged: bool
    old_path: str | None = None


def _decode(value: bytes) -> str:
    return value.decode("utf-8", "surrogateescape")


def _run_git(cwd: Path, args: list[str], limit: int) -> _CommandResult:
    command = [
        "git",
        "--no-optional-locks",
        "--literal-pathspecs",
        "-C",
        str(cwd),
        *args,
    ]
    try:
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as error:
        logger.warning("Git executable unavailable in %s: %s", cwd, error)
        raise GitViewError(f"Git is unavailable: {error}") from error

    selector = selectors.DefaultSelector()
    assert process.stdout is not None
    assert process.stderr is not None
    selector.register(process.stdout, selectors.EVENT_READ, "stdout")
    selector.register(process.stderr, selectors.EVENT_READ, "stderr")
    stdout = bytearray()
    stderr = bytearray()
    timed_out = False
    output_truncated = False
    killed = False
    drain_deadline: float | None = None
    deadline = time.monotonic() + COMMAND_TIMEOUT

    def close_streams() -> None:
        for key in list(selector.get_map().values()):
            stream = key.fileobj
            selector.unregister(stream)
            stream.close()

    def stop_process() -> None:
        nonlocal killed, drain_deadline
        if killed:
            return
        if not killed and process.poll() is None:
            try:
                if os.name == "posix":
                    os.killpg(process.pid, signal.SIGKILL)
                else:
                    process.kill()
            except ProcessLookupError:
                pass
        killed = True
        drain_deadline = time.monotonic() + 0.5

    try:
        while selector.get_map():
            now = time.monotonic()
            if killed and drain_deadline is not None and now >= drain_deadline:
                close_streams()
                break
            remaining = deadline - now
            if remaining <= 0 and not killed:
                timed_out = process.poll() is None
                stop_process()
            events = selector.select(0.1 if killed else max(0.0, remaining))
            if not events:
                continue
            for key, _ in events:
                stream = key.fileobj
                chunk = os.read(stream.fileno(), 64 * 1024)
                if not chunk:
                    selector.unregister(stream)
                    stream.close()
                    continue
                if key.data == "stdout":
                    if len(stdout) < limit:
                        kept = chunk[: limit - len(stdout)]
                        stdout.extend(kept)
                        if len(kept) != len(chunk):
                            output_truncated = True
                            stop_process()
                    else:
                        output_truncated = True
                        stop_process()
                elif len(stderr) < MAX_ERROR_OUTPUT:
                    stderr.extend(chunk[: MAX_ERROR_OUTPUT - len(stderr)])
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            stop_process()
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass
    finally:
        selector.close()

    if timed_out:
        logger.warning("Git command timed out in %s: %s", cwd, args)

    return _CommandResult(bytes(stdout), bytes(stderr), process.returncode or 0, timed_out, output_truncated)


def _task_cwd(task: Mapping[str, Any]) -> Path:
    if not isinstance(task, Mapping):
        raise GitViewError("Invalid task: expected a mapping")
    for key in ("cwd", "worktree", "project_path"):
        value = task.get(key)
        if value is None or value == "":
            continue
        if not isinstance(value, (str, os.PathLike)):
            raise GitViewError(f"Invalid Git cwd in task field {key!r}")
        cwd = Path(value).expanduser().resolve(strict=False)
        if not cwd.is_dir():
            raise GitViewError(f"Invalid Git cwd: {cwd}")
        return cwd
    raise GitViewError("Task has no cwd, worktree, or project_path")


def _repo_root(task: Mapping[str, Any]) -> Path:
    cwd = _task_cwd(task)
    result = _run_git(cwd, ["rev-parse", "--show-toplevel", "--is-inside-work-tree"], 8 * 1024)
    if result.timed_out:
        raise GitViewError(f"Git validation timed out for cwd: {cwd}")
    if result.returncode != 0:
        detail = _decode(result.stderr).strip()
        suffix = f": {detail}" if detail else ""
        raise GitViewError(f"Not a Git worktree: {cwd}{suffix}")
    lines = _decode(result.stdout).splitlines()
    if len(lines) < 2 or lines[-1].strip().lower() != "true":
        raise GitViewError(f"Not a Git worktree: {cwd}")
    root = Path(lines[0]).expanduser().resolve(strict=False)
    if not root.is_dir():
        raise GitViewError(f"Git worktree does not exist: {root}")
    return root


def _check_result(result: _CommandResult, action: str, allowed: set[int] | None = None) -> None:
    if result.timed_out:
        raise GitViewError(f"Git {action} timed out")
    if result.output_truncated:
        return
    if result.returncode not in (allowed or {0}):
        detail = _decode(result.stderr).strip()
        suffix = f": {detail}" if detail else f" (exit {result.returncode})"
        raise GitViewError(f"Git {action} failed{suffix}")


def _parse_status(data: bytes) -> tuple[list[_StatusEntry], bool]:
    records = data.split(b"\0")
    entries: list[_StatusEntry] = []
    truncated = False
    index = 0
    while index < len(records) - 1:
        record = records[index]
        index += 1
        if not record:
            continue
        if len(record) < 3:
            truncated = True
            continue
        code = _decode(record[:2])
        path = _decode(record[3:])
        old_path = None
        if "R" in code or "C" in code:
            if index >= len(records) - 1:
                truncated = True
                break
            old_path = _decode(records[index])
            index += 1
        entries.append(
            _StatusEntry(
                path=path,
                code=code,
                staged=code[0] not in " ?!",
                unstaged=code[1] not in " !",
                old_path=old_path,
            )
        )
        if len(entries) >= MAX_FILES:
            truncated = any(records[index:-1])
            break
    return entries, truncated


def _parse_numstat(data: bytes) -> dict[str, tuple[int, int, bool]]:
    stats: dict[str, tuple[int, int, bool]] = {}
    records = data.split(b"\0")
    for record in records:
        if not record:
            continue
        fields = record.split(b"\t", 2)
        if len(fields) != 3:
            continue
        additions, deletions, raw_path = fields
        binary = additions == b"-" or deletions == b"-"
        stats[_decode(raw_path)] = (
            0 if binary else int(additions or 0),
            0 if binary else int(deletions or 0),
            binary,
        )
    return stats


def _numstats(root: Path, staged: bool) -> tuple[dict[str, tuple[int, int, bool]], bool]:
    args = ["diff"]
    if staged:
        args.append("--cached")
    args += ["--no-ext-diff", "--no-textconv", "--no-color", "--numstat", "--no-renames", "-z", "--"]
    result = _run_git(root, args, MAX_STATUS_OUTPUT)
    if result.timed_out or result.returncode != 0:
        return {}, True
    return _parse_numstat(result.stdout), result.output_truncated


def _untracked_stats(root: Path, path: str, budget: list[int]) -> tuple[int, int, bool, bool]:
    candidate = root / path
    read_limit = min(MAX_UNTRACKED_BYTES, budget[0])
    if read_limit <= 0:
        return 0, 0, False, True
    try:
        resolved = candidate.resolve(strict=False)
        resolved.relative_to(root)
        if not candidate.is_file():
            return 0, 0, False, False
        with candidate.open("rb") as handle:
            data = handle.read(read_limit + 1)
        budget[0] -= min(len(data), read_limit)
    except (OSError, ValueError):
        return 0, 0, False, True
    truncated = len(data) > read_limit
    data = data[:read_limit]
    if b"\0" in data[:8192]:
        return 0, 0, True, truncated
    additions = data.count(b"\n") + (1 if data and not data.endswith(b"\n") else 0)
    return additions, 0, False, truncated


def _kind(code: str) -> str:
    if code == "??":
        return "untracked"
    if "U" in code:
        return "unmerged"
    if "R" in code:
        return "renamed"
    if "C" in code:
        return "copied"
    for value, name in (("A", "added"), ("D", "deleted"), ("T", "type_changed"), ("M", "modified")):
        if value in code:
            return name
    return "changed"


def _status_entries(root: Path, path: str | None = None) -> tuple[list[_StatusEntry], bool]:
    args = ["status", "--porcelain=v1", "-z", "--untracked-files=all"]
    if path is not None:
        args += ["--", path]
    result = _run_git(root, args, MAX_STATUS_OUTPUT)
    _check_result(result, "status")
    entries, parse_truncated = _parse_status(result.stdout)
    return entries, result.output_truncated or parse_truncated


def _branch(root: Path) -> str | None:
    result = _run_git(root, ["symbolic-ref", "--quiet", "--short", "HEAD"], 1024)
    if result.timed_out:
        raise GitViewError("Git branch lookup timed out")
    if result.returncode == 0:
        value = _decode(result.stdout).strip()
        return value or None
    if result.returncode == 1:
        return None
    _check_result(result, "branch lookup")
    return None


def _head(root: Path) -> str | None:
    result = _run_git(root, ["rev-parse", "--verify", "HEAD"], 1024)
    if result.timed_out:
        raise GitViewError("Git HEAD lookup timed out")
    if result.returncode == 0:
        value = _decode(result.stdout).strip()
        return value or None
    if result.returncode == 128:
        return None
    _check_result(result, "HEAD lookup")
    return None


def _commits(root: Path) -> tuple[list[dict[str, str]], bool]:
    result = _run_git(
        root,
        [
            "log",
            f"--max-count={MAX_COMMITS + 1}",
            "--no-decorate",
            "--no-color",
            "--format=%H%x00%h%x00%s%x00",
        ],
        MAX_STATUS_OUTPUT,
    )
    if result.timed_out or result.returncode != 0:
        return [], True if result.timed_out else False
    fields = result.stdout.rstrip(b"\0").split(b"\0")
    commits: list[dict[str, str]] = []
    for index in range(0, len(fields) - 2, 3):
        sha, short_sha, subject = fields[index : index + 3]
        commits.append({"sha": _decode(sha).strip(), "short_sha": _decode(short_sha), "subject": _decode(subject)})
    truncated = result.output_truncated or len(commits) > MAX_COMMITS
    return commits[:MAX_COMMITS], truncated


def status(task: Mapping[str, Any]) -> dict[str, Any]:
    """Return bounded read-only Git state for a task's actual worktree."""
    root = _repo_root(task)
    branch = _branch(root)
    head = _head(root)
    entries, truncated = _status_entries(root)
    staged_stats, staged_truncated = _numstats(root, staged=True)
    unstaged_stats, unstaged_truncated = _numstats(root, staged=False)
    truncated = truncated or staged_truncated or unstaged_truncated

    files = []
    untracked_budget = [MAX_UNTRACKED_TOTAL_BYTES]
    for entry in entries:
        additions = deletions = 0
        binary = False
        for stats in (staged_stats.get(entry.path), unstaged_stats.get(entry.path)):
            if stats:
                additions += stats[0]
                deletions += stats[1]
                binary = binary or stats[2]
        if entry.old_path:
            for stats_map in (staged_stats, unstaged_stats):
                stats = stats_map.get(entry.old_path)
                if stats:
                    additions += stats[0]
                    deletions += stats[1]
                    binary = binary or stats[2]
        if entry.code == "??":
            additions, deletions, binary, file_truncated = _untracked_stats(root, entry.path, untracked_budget)
            truncated = truncated or file_truncated
        files.append(
            {
                "path": entry.path,
                "status": entry.code,
                "kind": _kind(entry.code),
                "staged": entry.staged,
                "unstaged": entry.unstaged,
                "additions": additions,
                "deletions": deletions,
                "binary": binary,
                "old_path": entry.old_path,
            }
        )

    commits, commit_truncated = _commits(root)
    return {
        "branch": branch,
        "head": head,
        "files": files,
        "commits": commits,
        "truncated": truncated or commit_truncated,
    }


def _safe_path(path: str) -> str:
    if not isinstance(path, str) or not path:
        raise GitViewError("Git diff path must be a non-empty relative path")
    if "\0" in path or Path(path).is_absolute() or Path(path).drive:
        raise GitViewError("Git diff path must be a relative path")
    if any(part in {"", ".", ".."} for part in path.split("/")):
        raise GitViewError("Git diff path cannot contain traversal components")
    return path


def diff(task: Mapping[str, Any], path: str, staged: bool = False) -> dict[str, Any]:
    """Return a bounded diff for one literal, repository-relative path."""
    root = _repo_root(task)
    path = _safe_path(path)
    entries, _ = _status_entries(root, path)
    untracked = any(entry.path == path and entry.code == "??" for entry in entries)

    args = ["diff"]
    if staged:
        args.append("--cached")
    args += ["--no-ext-diff", "--no-textconv", "--no-color", "--binary", "--", path]
    result = _run_git(root, args, MAX_DIFF_OUTPUT)
    _check_result(result, "diff")

    if not result.stdout and untracked and not staged:
        result = _run_git(
            root,
            ["diff", "--no-index", "--no-ext-diff", "--no-textconv", "--no-color", "--binary", "--", "/dev/null", path],
            MAX_DIFF_OUTPUT,
        )
        _check_result(result, "untracked diff", {0, 1})

    return {
        "path": path,
        "staged": bool(staged),
        "diff": _decode(result.stdout),
        "truncated": result.output_truncated or result.timed_out,
    }
