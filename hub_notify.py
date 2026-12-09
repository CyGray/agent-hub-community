#!/usr/bin/env python3
"""In-process change broker so conversation streams wait instead of polling.

Every writer inside the Hub process bumps a version for the conversation it touched, and
each event stream blocks on that version with a timeout rather than re-reading state on a
fixed quarter-second tick. A change made by an HTTP request or by the queue dispatcher
wakes the affected stream immediately.

The agent workers are separate processes and cannot notify this one, so the stream loop
still polls: briefly while a turn is in flight or a terminal is attached, and slowly while
the conversation is idle. That keeps a phone watching a dozen idle conversations from
making this process re-read SQLite four times a second, without adding latency to output
that is actually being produced.

Ordering: a stream records the version *before* it reads, reads, emits, then waits. Because
notify() bumps the version under the same lock that wait() holds, a change landing between
the read and the wait is never lost - wait() sees the higher version and returns at once.
"""

from __future__ import annotations

import threading
import time

GLOBAL = 'global'


def task_key(task_id: str) -> str:
    return f'task:{task_id}'


class Broker:
    """A monotonic version per key plus one condition to wait on."""

    def __init__(self) -> None:
        self._cv = threading.Condition()
        # Task versions and the global version are separate counters: a change to one
        # conversation must not wake the streams watching every other one, and a genuinely
        # global change must wake them all.
        self._versions: dict[str, int] = {}
        self._global = 0

    def notify(self, key: str = GLOBAL) -> None:
        with self._cv:
            if key == GLOBAL:
                self._global += 1
            else:
                self._versions[key] = self._versions.get(key, 0) + 1
            self._cv.notify_all()

    def version(self, key: str = GLOBAL) -> int:
        with self._cv:
            return self._global if key == GLOBAL else self._versions.get(key, 0)

    def snapshot(self, key: str) -> tuple[int, int]:
        """Both the key's version and the global one, read together under the lock."""
        with self._cv:
            return self._versions.get(key, 0), self._global

    def wait_for(self, key: str, snapshot: tuple[int, int], timeout: float) -> None:
        """Block until `key` or the global version advances past the snapshot, or time out."""
        key_seen, global_seen = snapshot
        deadline = time.monotonic() + max(0.0, timeout)
        with self._cv:
            while (self._versions.get(key, 0) <= key_seen
                   and self._global <= global_seen):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return
                self._cv.wait(remaining)


broker = Broker()


def notify(task_id: str | None = None) -> None:
    """Announce that a conversation (or global state) changed."""
    broker.notify(task_key(task_id) if task_id else GLOBAL)


def notify_many(task_ids) -> None:
    seen = set()
    for task_id in task_ids:
        if task_id and task_id not in seen:
            seen.add(task_id)
            broker.notify(task_key(task_id))


def snapshot(task_id: str) -> tuple[int, int]:
    """What a stream records before reading, so a change during the read is not lost."""
    return broker.snapshot(task_key(task_id))


def wait(task_id: str, snapshot_value: tuple[int, int], timeout: float) -> None:
    """Wait for this conversation (or anything global) to change, or for the timeout."""
    return broker.wait_for(task_key(task_id), snapshot_value, timeout)


def version(task_id: str) -> int:
    return broker.version(task_key(task_id))
