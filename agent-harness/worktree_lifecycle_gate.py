"""Shared flock for harness task admission and worktree lifecycle transitions."""

from __future__ import annotations

import fcntl
import hashlib
import math
import os
import stat
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator


LOCK_DIR = Path.home() / ".local" / "state" / "scx" / "owners"


class LifecycleLockBusy(TimeoutError):
    """Another cooperating process owns this worktree lock."""


def worktree_lock_path(path: Path, lock_dir: Path = LOCK_DIR) -> Path:
    key = "wt-" + hashlib.sha256(str(Path(path).resolve()).encode("utf-8")).hexdigest()[:24]
    return Path(lock_dir) / (key + ".lock")


def _private_directory(directory: Path) -> None:
    if directory.is_symlink():
        raise OSError("worktree lock directory is a symlink")
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = directory.stat(follow_symlinks=False)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise OSError("worktree lock directory is not user-owned")
    if info.st_mode & 0o077:
        os.chmod(directory, 0o700)
        info = directory.stat(follow_symlinks=False)
    if info.st_mode & 0o077:
        raise OSError("worktree lock directory is not private")


@contextmanager
def worktree_lifecycle_lock(
    path: Path, *, lock_dir: Path = LOCK_DIR, timeout: float = 0, shared: bool = False,
) -> Iterator[int]:
    """Acquire the shared (agent) or exclusive (lifecycle) per-path worktree flock."""
    if not math.isfinite(timeout) or timeout < 0:
        raise ValueError("timeout must be a finite non-negative number")
    lock_dir = Path(lock_dir)
    _private_directory(lock_dir)
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    descriptor = os.open(worktree_lock_path(path, lock_dir), flags, 0o600)
    lock_mode = (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB
    try:
        lock_file = os.fstat(descriptor)
        if not stat.S_ISREG(lock_file.st_mode) or lock_file.st_uid != os.getuid():
            raise OSError("worktree lock file is not user-owned")
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(descriptor, lock_mode)
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if timeout == 0 or remaining <= 0:
                    raise LifecycleLockBusy(f"worktree lifecycle lock is busy: {path}") from None
                time.sleep(min(0.1, remaining))
        yield descriptor
    finally:
        os.close(descriptor)


def probe_worktree_lock(path: Path, *, lock_dir: Path = LOCK_DIR) -> bool:
    """Return True when a cooperating process currently holds the worktree lock."""
    try:
        with worktree_lifecycle_lock(path, lock_dir=lock_dir, timeout=0):
            return False
    except LifecycleLockBusy:
        return True
    except (OSError, ValueError):
        raise
