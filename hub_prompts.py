#!/usr/bin/env python3
"""Questions an agent asks through the Hub tool, answered over HTTP.

Command Code cannot take over its own ``ask_user_question`` - a mod tool may not
shadow a built-in, so the Hub ships a mod that registers its own question tool and
blocks the native one. That tool needs an answer channel neither a terminal run
nor a headless one has: it registers the question here, the conversation drawer
hosts it like any other prompt, and the answer resolves the waiting call.

The registry is in-process because the question and the answer must meet in the
same Hub process. The question id is the drawer's prompt id, so an answer that
arrives through the existing conversations route finds its waiting call here.
"""

from __future__ import annotations

import itertools
import secrets
import threading

_lock = threading.Lock()
_waiting: dict[str, dict] = {}
_ids = itertools.count(1)


def new_id() -> str:
    return f'hubq-{next(_ids)}-{secrets.token_hex(4)}'


def register(prompt_id: str, task_id: str, prompt: dict) -> None:
    """Hold a question open until ``answer`` resolves it."""
    with _lock:
        _waiting[prompt_id] = {
            'task_id': task_id,
            'prompt': prompt,
            'event': threading.Event(),
            'answers': None,
        }


def is_waiting(prompt_id: str, task_id: str | None = None) -> bool:
    """True when ``prompt_id`` is actively waiting in this process (for ``task_id`` if given)."""
    if not isinstance(prompt_id, str) or not prompt_id:
        return False
    with _lock:
        entry = _waiting.get(prompt_id)
        if entry is None or entry['answers'] is not None:
            return False
        if task_id and entry.get('task_id') and entry.get('task_id') != task_id:
            return False
        return True


def discard_for_task(task_id: str) -> None:
    """Remove any waiting questions registered for ``task_id`` and wake waiters."""
    if not isinstance(task_id, str) or not task_id:
        return
    with _lock:
        to_remove = [pid for pid, entry in _waiting.items() if entry.get('task_id') == task_id]
        for pid in to_remove:
            entry = _waiting.pop(pid, None)
            if entry is not None:
                entry['event'].set()


def wait(prompt_id: str, timeout: float):
    """Block until the question is answered.

    Returns the answers, or None on timeout so the caller can wait again. An
    already-resolved (or unknown) id returns the answers at once, never blocks.
    """
    with _lock:
        entry = _waiting.get(prompt_id)
    if entry is None:
        return []
    entry['event'].wait(timeout)
    with _lock:
        entry = _waiting.get(prompt_id)
        if entry is None:
            return []
        if entry['answers'] is not None:
            return entry['answers']
    return None


def answer(prompt_id: str, answers):
    """Resolve a waiting question; the entry, or None when nothing was waiting.

    A question is answered once: a retried request finds the first answer already
    recorded and gets None, so a duplicate cannot overwrite it.
    """
    with _lock:
        entry = _waiting.get(prompt_id)
        if entry is None or entry['answers'] is not None:
            return None
        entry['answers'] = answers
        entry['event'].set()
    return entry


def discard(prompt_id: str) -> None:
    with _lock:
        entry = _waiting.pop(prompt_id, None)
        if entry is not None:
            entry['event'].set()


def state(prompt_id: str) -> str:
    """'unknown' | 'waiting' | 'answered' - a non-blocking peek for the poll route."""
    with _lock:
        entry = _waiting.get(prompt_id)
        if entry is None:
            return 'unknown'
        return 'answered' if entry['answers'] is not None else 'waiting'


def answers(prompt_id: str):
    with _lock:
        entry = _waiting.get(prompt_id)
        return entry['answers'] if entry else None
