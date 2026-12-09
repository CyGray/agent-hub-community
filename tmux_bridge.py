"""tmux pane inspection, /proc process ownership, and terminal input bridge."""
from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

_send_phase = threading.local()


def tmux_panes_all_with_status(conv: Any) -> tuple[dict[str, list[int]], bool]:
    """Return bulk tmux panes map and validity flag using short-lived memoization."""
    now = time.monotonic()
    with conv._terminal_cache_lock:
        if now - conv._tmux_all_cache['at'] < conv.TERMINAL_CACHE_TTL:
            return dict(conv._tmux_all_cache['panes']), bool(conv._tmux_all_cache['ok'])
    snapshot = conv.tmux_panes()
    with conv._terminal_cache_lock:
        conv._tmux_all_cache['at'] = time.monotonic()
        if isinstance(snapshot, dict):
            conv._tmux_all_cache['panes'] = snapshot
            conv._tmux_all_cache['ok'] = True
        elif snapshot is None:
            conv._tmux_all_cache['ok'] = True
        else:
            conv._tmux_all_cache['panes'] = {}
            conv._tmux_all_cache['ok'] = False
        return dict(conv._tmux_all_cache['panes']), bool(conv._tmux_all_cache['ok'])


def tmux_panes_all(conv: Any) -> dict[str, list[int]]:
    """Every session's pane pids from one tmux call, memoized for one poll burst."""
    panes, _ = tmux_panes_all_with_status(conv)
    return panes


def tmux_panes_cached(conv: Any, name: str) -> list[int]:
    """Serve one session's panes from the shared bulk snapshot when valid."""
    snapshot, ok = tmux_panes_all_with_status(conv)
    if ok or name in snapshot or snapshot:
        return list(snapshot.get(name, []))
    return list(conv.tmux_panes(name) or [])


def terminal_tmux_name(record: dict[str, Any]) -> str:
    return record.get('tmux_session') or record['name']


def terminal_agent_label(agent: str | None) -> str | None:
    return {'codex': 'Codex', 'agy': 'Antigravity', 'cmd': 'Command Code', 'claude': 'Claude'}.get(agent, agent)


def live_agent_native_id(conv: Any, agent: str, pid: int) -> str | None:
    """Resolve the active native session ID from /proc open fds or cmdline."""
    try:
        pid = int(pid)
        fd_dir = Path(f'/proc/{pid}/fd')
        if fd_dir.is_dir():
            for fd_path in fd_dir.iterdir():
                try:
                    target = os.readlink(fd_path)
                    if agent == 'agy':
                        m = re.search(r'conversations/([a-fA-F0-9-]{36})\.db$', target)
                        if m:
                            return m.group(1)
                        m = re.search(r'presence/([a-fA-F0-9-]{36})\.lock$', target)
                        if m:
                            return m.group(1)
                    elif agent == 'cmd':
                        if target.endswith('.jsonl') and '.commandcode' in target and not target.endswith(('.checkpoints.jsonl', '.prompts.jsonl')):
                            m = re.match(r'([A-Za-z0-9][A-Za-z0-9._-]{0,159})\.jsonl$', Path(target).name)
                            if m:
                                return m.group(1)
                    elif agent == 'claude':
                        if target.endswith('.jsonl') and '/.claude/' in target:
                            m = re.match(r'([A-Za-z0-9][A-Za-z0-9._-]{0,159})\.jsonl$', Path(target).name)
                            if m:
                                return m.group(1)
                except OSError:
                    continue
        cmdline = Path(f'/proc/{pid}/cmdline').read_bytes().decode(errors='replace').split('\0')
        resume_tokens = {'--resume', '-r', '--session-id'} if agent == 'claude' else {'--conversation', '--session', '-c'}
        for i, arg in enumerate(cmdline):
            if arg in resume_tokens and i + 1 < len(cmdline):
                val = cmdline[i + 1]
                if re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,159}', val):
                    return val
        if agent == 'cmd':
            try:
                proc_cwd = os.readlink(f'/proc/{pid}/cwd')
                proj_dir = Path.home() / '.commandcode/projects' / conv.cmd_project_slug(proc_cwd)
                metas = list(proj_dir.glob('*.meta.json')) if proj_dir.is_dir() else []
                if len(metas) == 1:
                    return metas[0].name[:-len('.meta.json')]
            except OSError:
                pass
    except (OSError, ValueError):
        pass
    return None


def native_processes_cached(conv: Any, native_id: str, agent: str | None = None, fresh: bool = False) -> list[int]:
    """Memoize the /proc ownership scan for display reads; bypass when fresh=True."""
    key = (native_id, agent)
    if not fresh:
        now = time.monotonic()
        with conv._terminal_cache_lock:
            hit = conv._native_processes_cache.get(key)
            if hit and now - hit[0] < conv.NATIVE_PROCESS_TTL:
                return list(hit[1])
    procs = conv.harness.native_processes(native_id, agent) if agent else conv.harness.native_processes(native_id)
    with conv._terminal_cache_lock:
        conv._native_processes_cache[key] = (time.monotonic(), list(procs))
    return list(procs)


def terminal_native_processes(conv: Any, task: dict[str, Any], fresh: bool = False) -> list[int]:
    """Return PIDs owning this task's native agent session or unambiguous pane."""
    native_id = task.get('native_session_id')
    agent = task.get('agent')
    if not native_id:
        return []
    if agent == 'codex':
        return conv.native_processes_cached(native_id, None, fresh)
    procs = conv.native_processes_cached(native_id, agent, fresh)
    if procs:
        return procs
    record = conv.terminal_record(task)
    if record:
        panes = conv.tmux_panes(terminal_tmux_name(record))
        if len(panes) == 1:
            pane_pid = panes[0]
            live_id = conv.live_agent_native_id(agent, pane_pid)
            if live_id:
                if live_id != native_id:
                    project = conv.session_project_path(task) or record.get('project')
                    if not conv.native_transcript_elsewhere(agent, live_id, project):
                        resolved = conv.resolve_native_path(live_id, project, agent=agent)
                        try:
                            with conv.harness.db() as db:
                                other = db.execute('SELECT id FROM tasks WHERE agent=? AND native_session_id=?', (agent, live_id)).fetchone()
                                if not other or other['id'] == task.get('id'):
                                    db.execute('UPDATE tasks SET native_session_id=? WHERE id=?', (live_id, task.get('id')))
                                    db.execute(
                                        'UPDATE conversation_meta SET native_path=?,native_offset=0,import_error=NULL WHERE task_id=?',
                                        (resolved, task.get('id')),
                                    )
                                    task['native_session_id'] = live_id
                        except Exception:
                            pass
                return [pane_pid]
            try:
                proc_cwd = os.readlink(f'/proc/{pane_pid}/cwd')
                exe = os.readlink(f'/proc/{pane_pid}/exe')
                exe_name = Path(exe).name
                if proc_cwd == record['project']:
                    if agent == 'cmd' and (exe_name in {'cmd', 'cmdc', 'node'} or 'command-code' in Path(f'/proc/{pane_pid}/cmdline').read_bytes().decode(errors='replace')):
                        return [pane_pid]
                    if agent == 'agy' and exe_name.startswith('agy'):
                        return [pane_pid]
                    if agent == 'claude' and (exe_name == 'claude' or '/claude/' in exe or (exe_name == 'node' and '/claude/' in Path(f'/proc/{pane_pid}/cmdline').read_bytes().decode(errors='replace'))):
                        return [pane_pid]
            except OSError:
                pass
    return []


def tmux_panes(conv: Any, name: str | None = None) -> list[int] | dict[str, list[int]] | None:
    """Pane pids for one exact session, or {session: [pids]} for every session."""
    if name is None:
        args = ['tmux', 'list-panes', '-a', '-F', '#{session_name}\t#{pane_pid}']
    else:
        args = ['tmux', 'list-panes', '-s', '-t', '=' + name, '-F', '#{pane_pid}']
    try:
        result = conv.without_global_lock(lambda: conv.subprocess.run(args, capture_output=True, text=True, timeout=3))
    except (OSError, subprocess.TimeoutExpired):
        return None if name is None else []
    if result.returncode != 0:
        if name is None:
            detail = (result.stderr or '').lower()
            if any(marker in detail for marker in ('no server', 'no sessions', 'no current')):
                return {}
            return None
        return []
    if name is None:
        panes: dict[str, list[int]] = {}
        for line in result.stdout.splitlines():
            session, _, pid = line.rpartition('\t')
            if session and pid.strip().isdigit():
                panes.setdefault(session, []).append(int(pid))
        return panes
    return [int(pid) for pid in result.stdout.split() if pid.isdigit()]


def tmux_session_state(conv: Any, name: str) -> str:
    """Return live/absent/unknown; tmux failures must not look like absence."""
    try:
        result = conv.without_global_lock(
            lambda: conv.subprocess.run(['tmux', 'has-session', '-t', '=' + name], capture_output=True, text=True, timeout=3)
        )
    except (OSError, subprocess.TimeoutExpired):
        return 'unknown'
    if result.returncode == 0:
        return 'live'
    detail = (result.stderr or '').lower()
    if any(marker in detail for marker in ('session not found', "can't find session", 'no such session')):
        return 'absent'
    return 'unknown'


def tmux_snapshot(conv: Any, name: str) -> str:
    """Capture and redact the last 160 lines of a tmux session pane."""
    try:
        result = conv.without_global_lock(
            lambda: conv.subprocess.run(['tmux', 'capture-pane', '-p', '-t', '=' + name + ':', '-S', '-160'], capture_output=True, text=True, timeout=3)
        )
    except (OSError, subprocess.TimeoutExpired):
        return ''
    return conv.harness.redact(result.stdout[-12_000:]) if result.returncode == 0 else ''


def tui_ready(conv: Any, name: str, agent: str = 'codex') -> bool:
    """Return True when the target terminal TUI composer prompt is ready."""
    if agent != 'codex':
        return True
    try:
        result = conv.without_global_lock(
            lambda: conv.subprocess.run(['tmux', 'capture-pane', '-p', '-t', '=' + name + ':', '-S', '-12'], capture_output=True, text=True, timeout=3)
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0 and conv.SCX_TUI_READY_MARKER in result.stdout


def wait_for_tui_ready_after_change(conv: Any, name: str, before: str, timeout: float | None = None) -> bool:
    """Wait until a submitted local TUI command clears and the composer is ready again."""
    timeout = conv.SCX_DELIVERY_TIMEOUT if timeout is None else timeout
    before_tail = '\n'.join(str(before or '').splitlines()[-12:])
    deadline = time.monotonic() + timeout
    while True:
        snapshot = conv.tmux_snapshot(name)
        tail = '\n'.join(snapshot.splitlines()[-12:])
        if snapshot and tail != before_tail and conv.SCX_TUI_READY_MARKER in tail:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)


def caveman_unsupported_composer(conv: Any, snapshot: str) -> bool:
    """Match only the captured unsupported /caveman command and still-owned input line."""
    lines = str(snapshot or '').splitlines()
    return (
        any(conv.CAVEMAN_UNSUPPORTED_DIAGNOSTIC in line for line in lines)
        and any(conv.CAVEMAN_COMPOSER_RE.fullmatch(line) for line in lines)
    )


def wait_for_caveman_feedback(conv: Any, name: str, before: str, timeout: float | None = None) -> tuple[str, str]:
    """Return applied, unsupported, or timeout after sending /caveman."""
    timeout = conv.SCX_DELIVERY_TIMEOUT if timeout is None else timeout
    before_tail = '\n'.join(str(before or '').splitlines()[-12:])
    deadline = time.monotonic() + timeout
    while True:
        snapshot = conv.tmux_snapshot(name)
        if caveman_unsupported_composer(conv, snapshot):
            return 'unsupported', snapshot
        tail = '\n'.join(snapshot.splitlines()[-12:])
        if snapshot and tail != before_tail and conv.SCX_TUI_READY_MARKER in tail:
            return 'applied', snapshot
        if time.monotonic() >= deadline:
            return 'timeout', snapshot
        time.sleep(0.1)


def hub_agent_env(conv: Any, agent: str, name: str | None = None, task_id: str | None = None) -> dict[str, str] | None:
    """Environment telling a Hub-run agent to ask through the Hub's own question tool."""
    if agent not in conv.HUB_PROMPT_AGENTS or not (name or task_id):
        return None
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {'AGENT_HUB_URL', 'AGENT_HUB_SESSION', 'AGENT_HUB_TASK'}
    }
    env['AGENT_HUB_URL'] = f"http://127.0.0.1:{os.environ.get('AGENT_HUB_PORT', '8787')}"
    if name:
        env['AGENT_HUB_SESSION'] = name
    if task_id:
        env['AGENT_HUB_TASK'] = task_id
    return env


def run_terminal(conv: Any, agent: str, arguments: list[str], project: str | Path, env: dict[str, str] | None = None):
    """Invoke a terminal session CLI runner (scx/sag/scc/sclaude) with redacted errors."""
    try:
        result = conv.subprocess.run(
            [str(conv.terminal_binary(agent)), *arguments],
            cwd=str(project),
            capture_output=True,
            text=True,
            timeout=conv.SCX_START_TIMEOUT,
            check=False,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise RuntimeError(conv.harness.redact(str(error))) from error
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or f'{conv.TERMINAL_RUNNERS[agent]} command failed'
        raise RuntimeError(conv.harness.redact(detail))
    return result


def verified_terminal(conv: Any, task: dict[str, Any]) -> dict[str, Any]:
    """Verify a task's live tmux pane uniquely matches its native agent process."""
    record = conv.terminal_record(task)
    if not record:
        raise ValueError(f"{conv.terminal_agent_label(task.get('agent'))} metadata is unavailable. The saved session was not changed.")
    conv.terminal_directory(task, record)
    panes = conv.tmux_panes(terminal_tmux_name(record))
    matching = [p for p in panes if p in conv.terminal_native_processes(task, fresh=True)]
    if len(matching) != 1:
        raise ValueError(f"Cannot verify the live {conv.terminal_agent_label(task.get('agent'))} pane. Resume it and retry.")
    return record


def wait_for_terminal(conv: Any, task: dict[str, Any], timeout: float = 10) -> dict[str, Any]:
    """Poll until a task's live terminal pane and TUI prompt are ready."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            record = conv.verified_terminal(task)
            if conv.tui_ready(terminal_tmux_name(record), task.get('agent')):
                return record
        except ValueError:
            pass
        time.sleep(0.1)
    raise ValueError(f"{conv.terminal_agent_label(task.get('agent'))} pane is not ready for input yet. Refresh and retry.")


def normalize_terminal_text(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError('Message must contain 1–32000 characters')
    value = value.replace('\r\n', '\n').replace('\r', '\n')
    if not value.strip() or len(value) > 32_000:
        raise ValueError('Message must contain 1–32000 characters')
    if any((ord(char) < 32 and char not in '\n\t') or ord(char) == 127 for char in value):
        raise ValueError('Message contains unsupported terminal control characters')
    return value


def begin_terminal_send() -> None:
    _send_phase.typed = False


def mark_terminal_typed() -> None:
    _send_phase.typed = True


def terminal_send_typed() -> bool:
    return bool(getattr(_send_phase, 'typed', False))


def send_terminal_value(conv: Any, task: dict[str, Any], value: str) -> None:
    """Bracket-paste normalized text into a verified tmux pane and press Enter."""
    try:
        record = conv.verified_terminal(task)
    except ValueError:
        record = conv.wait_for_terminal(task)
    target = '=' + terminal_tmux_name(record) + ':'
    pasted = '\x1b[200~' + value + '\x1b[201~'
    conv.subprocess.run(['tmux', 'send-keys', '-t', target, '-l', pasted], check=True, timeout=3)
    mark_terminal_typed()
    conv.subprocess.run(['tmux', 'send-keys', '-t', target, 'Enter'], check=True, timeout=3)
    conv.invalidate_terminal_cache()


def write_terminal_settings(conv: Any, task: dict[str, Any], record: dict[str, Any]) -> None:
    state_file = Path(record['state_path'])
    state_data = json.loads(state_file.read_text())
    native_id = (
        state_data.get('codex_session_id')
        or state_data.get('native_session_id')
        or state_data.get('conversation_id')
        or state_data.get('session_id')
    )
    if native_id != task['native_session_id']:
        raise ValueError('Terminal identity changed. Refresh the conversation first.')
    conv.write_terminal_state(state_file, state_data | {key: task.get(key) for key in ('model', 'reasoning_effort', 'service_tier')})
    conv.invalidate_terminal_cache()


def resume_terminal(conv: Any, task: dict[str, Any]) -> dict[str, Any]:
    """Resume a paused terminal session inside tmux and wait for readiness."""
    record = conv.terminal_record(task)
    if not record:
        raise ValueError(f"{conv.terminal_agent_label(task.get('agent'))} metadata is unavailable. The saved session was not changed.")
    directory = conv.terminal_directory(task, record)
    if conv.tmux_panes(terminal_tmux_name(record)):
        return conv.verified_terminal(task)
    if task.get('status') in {'running', 'queued', 'waiting'}:
        raise ValueError('A Hub turn is currently running for this conversation. Wait for it to finish or stop it before starting the terminal.')
    conv.write_terminal_settings(task, record)
    conv.run_terminal(
        task.get('agent', 'codex'),
        ['resume', record['name']],
        directory,
        conv.hub_agent_env(task.get('agent', 'codex'), name=record['name'], task_id=task['id']),
    )
    result = conv.wait_for_terminal(task)
    conv.invalidate_terminal_cache()
    conv.touch_activity(task['id'])
    return result


def send_terminal_prompt(conv: Any, task: dict[str, Any], prompt: str) -> None:
    if not task['terminal_live']:
        conv.resume_terminal(task)
    conv.send_terminal_text(task, prompt)
    conv.touch_activity(task['id'])


def validate_terminal_command(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(r'/[A-Za-z][A-Za-z0-9_-]*(?:[ \t]+[^\r\n]{0,31900})?', value.strip()):
        raise ValueError('Codex command must be a slash command without newlines')
    return normalize_terminal_text(value.strip())


def send_terminal_command(conv: Any, task: dict[str, Any], value: str) -> None:
    command = conv.validate_terminal_command(value)
    record = conv.terminal_record(task)
    if not record or not conv.session_directory(task, record):
        raise ValueError('Terminal identity changed. Refresh the conversation first.')
    record = conv.wait_for_terminal(task)
    target = '=' + record['name'] + ':'
    conv.subprocess.run(['tmux', 'send-keys', '-t', target, '-l', command], check=True, timeout=3)
    conv.subprocess.run(['tmux', 'send-keys', '-t', target, 'Enter'], check=True, timeout=3)
    conv.invalidate_terminal_cache()


def terminal_view(conv: Any, task: dict[str, Any]) -> dict[str, Any]:
    """Return a redacted tmux pane snapshot if the conversation owns a live pane."""
    record = conv.terminal_record(task)
    if not record:
        return {'session': None, 'available': False, 'pids': [], 'snapshot': '', 'message': 'No managed tmux session is attached.'}
    conv.terminal_directory(task, record)
    name = terminal_tmux_name(record)
    panes = conv.tmux_panes(name)
    if len(panes) != 1 or panes[0] not in conv.terminal_native_processes(task, fresh=True):
        return {
            'session': name,
            'available': False,
            'pids': panes,
            'snapshot': '',
            'message': f"No verified live {conv.terminal_agent_label(task.get('agent'))} pane is available.",
        }
    return {'session': name, 'available': True, 'pids': panes, 'snapshot': conv.tmux_snapshot(name)}
