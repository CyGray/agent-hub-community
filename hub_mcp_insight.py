"""Structured, read-only insight tools for the MCP connector.

Every function composes existing Hub HTTP endpoints (and a few bounded host
probes) into shapes that are cheap for a model to read. Nothing here mutates
Hub or host state: worktree listing and diffs are read-only, and host health
never takes a shell from the caller.
"""

from __future__ import annotations

import datetime
import json
import os
import shutil
import subprocess
import urllib.parse
from pathlib import Path

from hub_mcp_tools import HubError, _required

MAX_TEXT = 4_000
MAX_ACTIVE = 50
MAX_TREE_NODES = 200
GIT_TIMEOUT = 6
SERVICE_UNITS = ('agent-hub.service', 'agent-hub-mcp.service', 'agent-hub-mcp-tunnel.service')
STALE_DAYS = 7

CONVERSATION_KEYS = (
    'id', 'title', 'project_id', 'project_name', 'agent', 'model', 'reasoning_effort',
    'service_tier', 'status', 'activity_status', 'archived_at', 'created_at', 'updated_at',
    'last_activity_at', 'session_name', 'branch', 'worktree', 'commit_sha', 'pr_url',
    'queued_count', 'terminal_live', 'read_only', 'review_required', 'parent_task_id',
    'spawn_role', 'spawn_kind', 'spawn_depth', 'error', 'attention_reason', 'summary',
    'agent_done_at', 'agent_done_summary', 'completion_stamp', 'pending_prompt',
)

ACTIVE_STATUSES = {'running', 'queued', 'waiting', 'dispatching'}
FINISHED_STATUSES = {'finished', 'archived', 'stopped', 'failed'}


def _utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat().replace('+00:00', 'Z')


def _bound(text, limit: int = MAX_TEXT) -> str:
    if not isinstance(text, str):
        return ''
    return text if len(text) <= limit else text[:limit] + '\n[truncated]'


def _compact(conversation: dict) -> dict:
    return {key: conversation.get(key) for key in CONVERSATION_KEYS if key in conversation}


def _age_days(value) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        stamp = datetime.datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        return None
    return (datetime.datetime.now(datetime.timezone.utc) - stamp).total_seconds() / 86400


def _clamp(value, default: int, minimum: int, maximum: int) -> int:
    if value is None or value == '':
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError('Expected a number')
    return max(minimum, min(int(value), maximum))


def _clean_prompt(value, limit: int = 200) -> str:
    """First line of a prompt, bounded: prompts carry long mission text."""
    if not isinstance(value, str):
        return ''
    text = ' '.join(value.split())
    return text[:limit] + ('…' if len(text) > limit else '')


def _task_title(task: dict, limit: int = 160) -> str:
    title = task.get('title')
    if isinstance(title, str) and title.strip():
        return title.strip()[:limit]
    return _clean_prompt(task.get('prompt'), limit)


def _task_time(task: dict) -> str:
    for key in ('finished_at', 'started_at', 'created_at'):
        value = task.get(key)
        if isinstance(value, str) and value:
            return value
    return ''


class Insight:
    def __init__(self, hub, config: dict | None = None, proc_root: str = '/proc'):
        self.hub = hub
        self.config = config or {}
        self.proc_root = Path(proc_root)

    # -- Hub primitives ------------------------------------------------

    def _conversations(self) -> list[dict]:
        payload = self.hub.request('GET', '/api/conversations')
        if not isinstance(payload, dict):
            raise HubError('Agent Hub returned no conversation listing')
        items = payload.get('conversations')
        return items if isinstance(items, list) else []

    def _project_map(self) -> dict:
        payload = self.hub.request('GET', '/api/projects')
        items = payload if isinstance(payload, list) else payload.get('projects')
        if not isinstance(items, list):
            raise HubError('Agent Hub returned no project list')
        return {project.get('id'): project for project in items if isinstance(project, dict)}

    def _tasks(self) -> list[dict]:
        """Raw task rows: fast, and enough for trees, projects and worktrees."""
        payload = self.hub.request('GET', '/api/tasks')
        if not isinstance(payload, list):
            raise HubError('Agent Hub returned no task list')
        return [task for task in payload if isinstance(task, dict)]

    def _spawned(self) -> list[dict]:
        payload = self.hub.request('GET', '/api/agent-spawn')
        items = payload.get('agents') if isinstance(payload, dict) else None
        return items if isinstance(items, list) else []

    # -- hub overview --------------------------------------------------

    def get_hub_overview(self, args, identity):
        include_attention = args.get('include_attention') is True
        overview = self.hub.request('GET', '/api/overview')
        try:
            tasks = self._tasks()
        except HubError:
            tasks = (overview.get('tasks') or []) if isinstance(overview, dict) else []
        projects = {}
        try:
            projects = {pid: project.get('name') for pid, project in self._project_map().items()}
        except HubError:
            pass
        active = []
        errors = 0
        runtimes = {}
        project_activity = {}
        for task in tasks:
            if task.get('archived_at'):
                continue
            agent = task.get('agent') or 'unknown'
            runtimes[agent] = runtimes.get(agent, 0) + 1
            project = projects.get(task.get('project_id')) or task.get('project_name') or task.get('project_id') or 'unknown'
            project_activity[project] = project_activity.get(project, 0) + 1
            if task.get('error'):
                errors += 1
            if task.get('status') in ACTIVE_STATUSES:
                active.append({
                    'id': task.get('id'),
                    'title': _task_title(task, 120),
                    'project_name': projects.get(task.get('project_id')) or task.get('project_id'),
                    'agent': agent,
                    'model': task.get('model'),
                    'status': task.get('status'),
                    'activity_status': None,
                    'session_name': None,
                    'updated_at': _task_time(task),
                    'read_only': bool(task.get('read_only')),
                })
        detail_note = None
        if include_attention:
            # The full listing recomputes per-conversation state (about 20 s
            # under load), so it stays opt-in.
            try:
                conversations = self._conversations()
            except HubError as error:
                conversations = []
                detail_note = f'attention detail unavailable: {_bound(getattr(error, "message", str(error)), 200)}'
            active = []
            for item in conversations:
                if item.get('archived_at'):
                    continue
                if (item.get('status') in ACTIVE_STATUSES or item.get('terminal_live')
                        or item.get('activity_status') in {'working', 'waiting'}):
                    active.append({
                        'id': item.get('id'),
                        'title': item.get('title'),
                        'project_name': item.get('project_name'),
                        'agent': item.get('agent') or 'unknown',
                        'model': item.get('model'),
                        'status': item.get('status'),
                        'activity_status': item.get('activity_status'),
                        'session_name': item.get('session_name'),
                        'updated_at': item.get('last_activity_at') or item.get('updated_at'),
                        'read_only': bool(item.get('read_only')),
                    })
            active_total = len(active)
            attention = {
                'question_waiting': sum(1 for item in conversations if item.get('pending_prompt')),
                'review_required': sum(1 for item in conversations if item.get('review_required')),
                'with_errors': (overview.get('counts') or {}).get('failed', 0),
            }
        else:
            active_total = len(active)
            attention = {
                'question_waiting': None,
                'review_required': None,
                'with_errors': (overview.get('counts') or {}).get('failed', errors),
                'hint': 'pass include_attention=true for waiting questions and review counts (slower)',
            }
        active.sort(key=lambda item: item.get('updated_at') or '', reverse=True)
        counts = overview.get('counts') if isinstance(overview, dict) else None
        recent = (overview.get('tasks') or []) if isinstance(overview, dict) else []
        payload = {
            'counts': counts if isinstance(counts, dict) else {},
            'attention': attention,
            'active_agents': active[:MAX_ACTIVE],
            'active_total': active_total,
            'truncated': active_total > MAX_ACTIVE,
            'runtimes': dict(sorted(runtimes.items())),
            'recent_tasks': [
                {key: task.get(key) for key in ('id', 'title', 'agent', 'status', 'project_id', 'updated_at')}
                for task in recent[:10]
            ],
            'projects': sorted(project_activity.items(), key=lambda item: item[1], reverse=True)[:20],
            'collected_at': _utc_now(),
        }
        if detail_note:
            payload['degraded'] = True
            payload['note'] = detail_note
        return payload

    # -- project -------------------------------------------------------

    def get_project_overview(self, args, identity):
        projects = self._project_map()
        tasks = self._tasks()
        project_id = str(args.get('project_id') or '').strip()
        limit = _clamp(args.get('limit'), 20, 1, 50)
        if project_id:
            project = projects.get(project_id)
            if project is None:
                raise ValueError(f'Unknown project: {project_id}')
        else:
            project = None
        selected = [project] if project else list(projects.values())
        output = []
        for item in selected:
            pid = item.get('id')
            related = [task for task in tasks if task.get('project_id') == pid and not task.get('archived_at')]
            entry = {
                'id': pid,
                'name': item.get('name'),
                'path': item.get('path'),
                'default_branch': item.get('default_branch'),
                'active_conversations': len(related),
                'working': sum(1 for task in related if task.get('status') in ACTIVE_STATUSES),
                'recent': [
                    {
                        'id': task.get('id'), 'title': _task_title(task), 'agent': task.get('agent'),
                        'status': task.get('status'), 'activity_status': None,
                        'branch': task.get('branch'),
                        'updated_at': _task_time(task),
                    }
                    for task in sorted(related, key=_task_time, reverse=True)[:5]
                ],
            }
            if project is not None:
                about = _clean_prompt(item.get('description'), 400)
                if about:
                    entry['description'] = about
                try:
                    radar = self.hub.request('GET', f'/api/projects/{urllib.parse.quote(pid)}/radar')
                except HubError:
                    radar = {}
                if isinstance(radar, dict):
                    claims = radar.get('claims') or []
                    memories = radar.get('memories') or []
                    recent = radar.get('recent_completions') or []
                    entry['active_siblings'] = [
                        {
                            'id': sibling.get('id'), 'agent': sibling.get('agent'),
                            'status': sibling.get('status'), 'branch': sibling.get('branch'),
                            'worktree': sibling.get('worktree'), 'intent': _clean_prompt(sibling.get('intent')),
                        }
                        for sibling in (radar.get('active_siblings') or [])[:10]
                    ]
                    entry['claims'] = [
                        {
                            'file_path': claim.get('file_path'), 'claim_type': claim.get('claim_type'),
                            'task_id': claim.get('task_id'), 'expires_at': claim.get('expires_at'),
                        }
                        for claim in claims[:20]
                    ]
                    entry['memories'] = [
                        {
                            'key': memory.get('key'), 'category': memory.get('category'),
                            'content': _bound(memory.get('content'), 600),
                            'source_task_id': memory.get('source_task_id'),
                            'updated_at': memory.get('updated_at'),
                        }
                        for memory in memories[:10]
                    ]
                    entry['recent_completions'] = [
                        {
                            'id': completion.get('id'), 'agent': completion.get('agent'),
                            'finished_at': completion.get('finished_at'), 'commit_sha': completion.get('commit_sha'),
                            'intent': _clean_prompt(completion.get('prompt')),
                        }
                        for completion in recent[:10]
                    ]
            output.append(entry)
        return {
            'projects': output[:limit],
            'total': len(selected),
            'truncated': len(selected) > limit,
            'collected_at': _utc_now(),
        }

    def _git(self, path: str, arguments: list[str]) -> str:
        environment = {
            'PATH': os.environ.get('PATH', '/usr/bin:/bin'),
            'HOME': os.path.expanduser('~'),
            'GIT_TERMINAL_PROMPT': '0',
            'GIT_PAGER': 'cat',
            'GIT_OPTIONAL_LOCKS': '0',
            'LC_ALL': 'C',
        }
        try:
            completed = subprocess.run(
                ['git', '-C', path, '-c', 'core.quotepath=false'] + arguments,
                capture_output=True, timeout=GIT_TIMEOUT, env=environment,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise ValueError(f'git could not inspect {path}: {error}') from None
        if completed.returncode != 0:
            detail = completed.stderr.decode('utf-8', 'replace').strip()[:300]
            raise ValueError(f'git failed in {path}: {detail or completed.returncode}')
        return completed.stdout.decode('utf-8', 'replace')

    def get_project_git_status(self, args, identity):
        project_id = _required(args.get('project_id'), 'project_id', 160)
        projects = self._project_map()
        project = projects.get(project_id)
        if project is None:
            raise ValueError(f'Unknown project: {project_id}')
        path = project.get('path')
        if not isinstance(path, str) or not path or not Path(path).is_dir():
            raise ValueError(f'Project {project_id} has no readable checkout path')
        if not shutil.which('git'):
            raise ValueError('git is not installed on this host')
        log = self._git(path, ['log', '-1', '--format=%H%x00%h%x00%cs%x00%s']).rstrip('\n').split('\x00')
        status = self._git(path, ['status', '--porcelain=v2', '--branch', '-unormal', '--no-renames']).splitlines()
        branch = upstream = ''
        ahead = behind = 0
        staged = modified = untracked = deleted = 0
        for line in status:
            if line.startswith('# branch.head '):
                branch = line[len('# branch.head '):]
            elif line.startswith('# branch.upstream '):
                upstream = line[len('# branch.upstream '):]
            elif line.startswith('# branch.ab '):
                parts = line[len('# branch.ab '):].split()
                for part in parts:
                    if part.startswith('+'):
                        ahead = int(part[1:])
                    elif part.startswith('-'):
                        behind = int(part[1:])
            elif line.startswith('? '):
                untracked += 1
            elif line.startswith('u '):
                modified += 1
            elif line.startswith('1 ') or line.startswith('2 '):
                fields = line.split()
                code = fields[1] if len(fields) > 1 else '..'
                if len(code) >= 2:
                    if code[0] not in {'.', '?'}:
                        staged += 1
                    if code[1] not in {'.', '?'}:
                        modified += 1
                    if 'D' in code:
                        deleted += 1
        changed = staged + modified + untracked
        return {
            'project_id': project_id,
            'name': project.get('name'),
            'path': path,
            'default_branch': project.get('default_branch'),
            'branch': branch,
            'detached': branch in {'(detached)', ''},
            'head': log[0] if len(log) > 0 else '',
            'short_head': log[1] if len(log) > 1 else '',
            'head_date': log[2] if len(log) > 2 else '',
            'head_subject': _bound(log[3] if len(log) > 3 else '', 200),
            'upstream': upstream,
            'ahead': ahead,
            'behind': behind,
            'divergence': {
                'state': 'unpublished' if not upstream else ('diverged' if ahead and behind else
                                                             'ahead' if ahead else 'behind' if behind else 'synced'),
                'upstream': upstream,
            },
            'changed_files': changed,
            'staged_files': staged,
            'modified_files': modified,
            'untracked_files': untracked,
            'deleted_files': deleted,
            'clean': changed == 0,
            'truncated': len(status) > 5000,
            'collected_at': _utc_now(),
        }

    # -- agents --------------------------------------------------------

    def get_agent_tree(self, args, identity):
        try:
            tasks = {task.get('id'): task for task in self._tasks()}
        except HubError:
            tasks = {}
        spawned = self._spawned()
        include_finished = args.get('include_finished') is True
        max_depth = _clamp(args.get('max_depth'), 6, 1, 10)
        limit = _clamp(args.get('limit'), 100, 1, MAX_TREE_NODES)
        root_id = str(args.get('root_task_id') or '').strip()

        def task_node(task_id, parent=None):
            task = tasks.get(task_id) or {}
            return {
                'id': task_id,
                'parent': parent,
                'title': _task_title(task),
                'agent': task.get('agent'),
                'model': task.get('model'),
                'status': task.get('status'),
                'activity_status': None,
                'role': None,
                'kind': None,
                'done': task.get('status') in FINISHED_STATUSES,
                'summary': '',
                'updated_at': _task_time(task),
                'session_name': None,
                'archived': bool(task.get('archived_at')),
                'error': _bound(task.get('error'), 300) if task.get('error') else None,
            }

        nodes = {}
        for item in spawned:
            task_id = item.get('taskId')
            if not isinstance(task_id, str) or not task_id:
                continue
            task = tasks.get(task_id) or {}
            nodes[task_id] = {
                'id': task_id,
                'parent': item.get('parentTaskId'),
                'title': item.get('title') or _task_title(task),
                'agent': item.get('agent') or task.get('agent'),
                'model': item.get('model') or task.get('model'),
                'status': item.get('status') or task.get('status'),
                'activity_status': item.get('activityStatus'),
                'role': item.get('role'),
                'kind': item.get('kind'),
                'done': bool(item.get('done')),
                'summary': _bound(item.get('result') or item.get('summary'), 300),
                'updated_at': item.get('finishedAt') or item.get('createdAt'),
                'session_name': None,
                'archived': bool(item.get('archived')),
                'error': _bound(item.get('error'), 300) if item.get('error') else None,
            }

        children = {}
        for node in nodes.values():
            if node['parent']:
                children.setdefault(node['parent'], []).append(node)
        for items in children.values():
            items.sort(key=lambda item: item.get('updated_at') or '')

        def hidden(node) -> bool:
            return not include_finished and bool(node.get('archived') or node.get('done'))

        def active_below(node_id, depth=0, seen=None) -> bool:
            seen = seen or set()
            if node_id in seen or depth > max_depth:
                return False
            seen.add(node_id)
            for child in children.get(node_id, []):
                if not hidden(child) or active_below(child['id'], depth + 1, seen):
                    return True
            return False

        state = {'nodes': 0, 'truncated': False}

        def build(node, depth):
            state['nodes'] += 1
            keys = ('id', 'title', 'agent', 'model', 'status', 'activity_status',
                    'role', 'kind', 'done', 'summary', 'updated_at', 'session_name')
            entry = {key: node.get(key) for key in keys}
            entry['depth'] = depth
            if node.get('error'):
                entry['error'] = node['error']
            kids = [child for child in children.get(node['id'], [])
                    if include_finished or not hidden(child) or active_below(child['id'])]
            if kids and depth < max_depth:
                if state['nodes'] >= limit:
                    state['truncated'] = True
                else:
                    entry['children'] = []
                    for child in kids:
                        if state['nodes'] >= limit:
                            state['truncated'] = True
                            break
                        entry['children'].append(build(child, depth + 1))
            return entry

        if root_id:
            root = nodes.get(root_id) or task_node(root_id)
            if root_id not in tasks and root_id not in nodes:
                raise ValueError(f'Unknown conversation: {root_id}')
            roots = [root]
        else:
            parents = {node['parent'] for node in nodes.values() if node.get('parent')}
            root_ids = [parent for parent in parents if parent not in nodes]
            root_ids.sort(key=lambda item: _task_time(tasks.get(item) or {}), reverse=True)
            roots = [task_node(parent) for parent in root_ids]
        trees = []
        for root in roots:
            if state['nodes'] >= limit:
                state['truncated'] = True
                break
            trees.append(build(root, 0))
        return {
            'trees': trees,
            'roots': len(trees),
            'nodes': state['nodes'],
            'truncated': state['truncated'],
            'include_finished': include_finished,
            'visibility': ('finished and archived subagents included (explicit audit)'
                           if include_finished else
                           'finished subagents without active descendants are hidden; '
                           'set include_finished=true for an audit'),
            'collected_at': _utc_now(),
        }

    def get_agent_output(self, args, identity):
        task_id = _required(args.get('conversation_id'), 'conversation_id', 200)
        messages = _clamp(args.get('messages'), 0, 0, 10)
        detail = self.hub.request('GET', f'/api/conversations/{urllib.parse.quote(task_id)}')
        if not isinstance(detail, dict):
            raise HubError('Agent Hub returned an unexpected conversation')
        done = bool(detail.get('agent_done_at')) or detail.get('status') in FINISHED_STATUSES
        output = {
            'id': detail.get('id'),
            'title': detail.get('title'),
            'project_id': detail.get('project_id'),
            'project_name': detail.get('project_name'),
            'agent': detail.get('agent'),
            'model': detail.get('model'),
            'status': detail.get('status'),
            'activity_status': detail.get('activity_status'),
            'done': done,
            'agent_done_at': detail.get('agent_done_at'),
            'agent_done_summary': _bound(detail.get('agent_done_summary'), MAX_TEXT),
            'summary': _bound(detail.get('summary'), MAX_TEXT),
            'error': _bound(detail.get('error'), MAX_TEXT),
            'exit_code': detail.get('exit_code'),
            'branch': detail.get('branch'),
            'commit_sha': detail.get('commit_sha'),
            'pr_url': detail.get('pr_url'),
            'review_required': bool(detail.get('review_required')),
            'completion_stamp': detail.get('completion_stamp'),
            'checkpoint': None,
            'messages': [],
            'collected_at': _utc_now(),
        }
        checkpoint = detail.get('checkpoint_text')
        if isinstance(checkpoint, str) and checkpoint.strip():
            output['checkpoint'] = {
                'text': _bound(checkpoint, MAX_TEXT),
                'at': detail.get('checkpoint_at'),
                'source': detail.get('checkpoint_source'),
                'truncated': len(checkpoint) > MAX_TEXT,
            }
        if messages:
            payload = self.hub.request(
                'GET', f'/api/conversations/{urllib.parse.quote(task_id)}/messages?limit={messages}')
            for message in (payload.get('messages') or [])[-messages:]:
                output['messages'].append({
                    'id': message.get('id'),
                    'role': message.get('role'),
                    'kind': message.get('kind'),
                    'created_at': message.get('created_at'),
                    'text': _bound(message.get('text'), MAX_TEXT),
                })
        return output

    def get_agent_usage(self, args, identity):
        only = str(args.get('agent') or '').strip().lower()
        payload = self.hub.request('GET', '/api/usage')
        agents = payload.get('agents') if isinstance(payload, dict) else None
        if not isinstance(agents, list):
            raise HubError('Agent Hub returned no usage data')
        output = []
        for item in agents:
            if only and str(item.get('agent') or '').lower() != only:
                continue
            windows = []
            for group in (item.get('groups') or [])[:4]:
                for window in (group.get('windows') or [])[:4]:
                    windows.append({
                        'group': group.get('name'),
                        'key': window.get('key'),
                        'label': window.get('label'),
                        'used_percent': window.get('usedPercent'),
                        'remaining_percent': window.get('remainingPercent'),
                        'resets_at': window.get('resetsAt'),
                        'exceeded': bool(window.get('exceeded')),
                    })
            output.append({
                'agent': item.get('agent'),
                'label': item.get('label'),
                'ok': item.get('ok'),
                'plan': item.get('plan'),
                'note': _bound(item.get('note'), 200),
                'error': _bound(item.get('error'), 300),
                'fetched_at': item.get('fetchedAt'),
                'windows': windows[:12],
            })
        if only and not output:
            raise ValueError(f'No usage data for agent: {only}')
        return {'agents': output, 'fetched_at': payload.get('fetchedAt'), 'collected_at': _utc_now()}

    def _bound_perf_turns(self, turns):
        if not isinstance(turns, list):
            return []
        bounded = []
        for turn in turns[:40]:
            if not isinstance(turn, dict):
                continue
            bounded.append({
                **turn,
                'prompt_text': _bound(turn.get('prompt_text'), 400) if turn.get('prompt_text') else None,
                'assistant_summary': _bound(turn.get('assistant_summary'), 300) if turn.get('assistant_summary') else None,
                'error_text': _bound(turn.get('error_text'), 200) if turn.get('error_text') else None,
            })
        return bounded

    def _bound_perf_task(self, task):
        item = {
            **task,
            'title': _bound(task.get('title'), 160),
            'initial_prompt': _bound(task.get('initial_prompt'), 600) if task.get('initial_prompt') else None,
            'error': _bound(task.get('error'), 240) if task.get('error') else None,
        }
        if 'turns' in task:
            item['turns'] = self._bound_perf_turns(task.get('turns'))
        return item

    def get_agent_performance(self, args, identity):
        task_id = str(args.get('task_id') or '').strip()
        if task_id:
            params: dict[str, str] = {}
            if args.get('refresh') is True:
                params['refresh'] = '1'
            query = urllib.parse.urlencode(params)
            path = f'/api/performance/tasks/{urllib.parse.quote(task_id, safe="")}'
            if query:
                path = f'{path}?{query}'
            payload = self.hub.request('GET', path)
            if not isinstance(payload, dict) or not payload.get('task_id'):
                raise HubError(f'Task performance not found: {task_id}')
            bounded_task = {
                **payload,
                'title': _bound(payload.get('title'), 160),
                'initial_prompt': _bound(payload.get('initial_prompt'), 1000) if payload.get('initial_prompt') else None,
                'error': _bound(payload.get('error'), 240) if payload.get('error') else None,
                'turns': self._bound_perf_turns(payload.get('turns')),
            }
            return {'task': bounded_task, 'collected_at': _utc_now()}

        params: dict[str, str] = {}
        raw_days = args.get('days')
        if raw_days is not None and raw_days != '':
            days = _clamp(raw_days, 7, 0, 365)
            params['days'] = 'all' if days == 0 else str(days)
        agent = str(args.get('agent') or '').strip().lower()
        if agent:
            params['agent'] = agent
        model = str(args.get('model') or '').strip()
        if model:
            params['model'] = model[:120]
        project_id = str(args.get('project_id') or '').strip()
        if project_id:
            params['project_id'] = project_id[:120]
        source = str(args.get('source') or '').strip().lower()
        if source:
            params['source'] = source[:24]
        status = str(args.get('status') or '').strip().lower()
        if status:
            params['status'] = status[:24]
        sort = str(args.get('sort') or '').strip().lower()
        if sort:
            params['sort'] = sort[:24]
        if args.get('include_turns') is True:
            params['include_turns'] = '1'
        if args.get('refresh') is True:
            params['refresh'] = '1'
        limit = _clamp(args.get('limit'), 10, 1, 25)
        params['limit'] = str(limit)
        query = urllib.parse.urlencode(params)
        payload = self.hub.request('GET', f'/api/performance?{query}' if query else '/api/performance')
        if not isinstance(payload, dict):
            raise HubError('Agent Hub returned no performance data')
        output = {
            'window_days': payload.get('window_days'),
            'filters': payload.get('filters') or {},
            'generated_at': payload.get('generated_at'),
            'last_sync_at': payload.get('last_sync_at'),
            'log_path': payload.get('log_path'),
            'summary': payload.get('summary') or {},
            'queue_health': payload.get('queue_health') or {},
            'underperformers': (payload.get('underperformers') or [])[:15],
            'agents': (payload.get('agents') or [])[:10],
            'models': (payload.get('models') or [])[:20],
            'worst_tasks': [
                self._bound_perf_task(task)
                for task in (payload.get('worst_tasks') or [])[:limit]
                if isinstance(task, dict)
            ],
            'recent_tasks': [
                self._bound_perf_task(task)
                for task in (payload.get('recent_tasks') or [])[:limit]
                if isinstance(task, dict)
            ],
            'collected_at': _utc_now(),
        }
        if isinstance(payload.get('http'), dict):
            http_stats = payload['http']
            output['http'] = {
                'uptime_seconds': http_stats.get('uptime_seconds'),
                'total_requests': http_stats.get('total_requests'),
                'errors_4xx': http_stats.get('errors_4xx'),
                'errors_5xx': http_stats.get('errors_5xx'),
                'live_streams': http_stats.get('live_streams'),
                'streams_opened': http_stats.get('streams_opened'),
                'routes': (http_stats.get('routes') or [])[:15],
            }
        return output

    # -- worktrees -----------------------------------------------------

    def list_worktrees(self, args, identity):
        include_finished = args.get('include_finished') is True
        check_dirty = args.get('check_dirty') is not False
        limit = _clamp(args.get('limit'), 10, 1, 25)
        tasks = self._tasks()
        try:
            projects = self._project_map()
        except HubError:
            projects = {}
        seen = set()
        candidates = []
        for task in tasks:
            path = task.get('worktree')
            if not isinstance(path, str) or not path or path in seen:
                continue
            if not include_finished and (task.get('status') in FINISHED_STATUSES or task.get('archived_at')):
                continue
            seen.add(path)
            candidates.append(task)
        candidates.sort(key=_task_time, reverse=True)
        output = []
        for task in candidates[:limit]:
            stamp = _task_time(task)
            age = _age_days(stamp)
            project_id = task.get('project_id')
            project = projects.get(project_id) or {}
            entry = {
                'path': task.get('worktree'),
                'task_id': task.get('id'),
                'title': _task_title(task),
                'project_name': project.get('name') or project_id,
                'branch': task.get('branch'),
                'agent': task.get('agent'),
                'status': task.get('status'),
                'activity_status': None,
                'archived': bool(task.get('archived_at')),
                'last_activity_at': stamp or None,
                'age_days': round(age, 1) if age is not None else None,
                'stale_candidate': bool(age is not None and age > STALE_DAYS
                                        and task.get('status') in FINISHED_STATUSES),
                'exists': Path(task.get('worktree')).is_dir(),
                'dirty': None,
                'changed_files': None,
            }
            if check_dirty and entry['exists']:
                try:
                    status = self.hub.request(
                        'GET', f'/api/conversations/{urllib.parse.quote(str(task.get("id")))}/git')
                except HubError as error:
                    entry['dirty_error'] = _bound(getattr(error, 'message', str(error)), 200)
                else:
                    if isinstance(status, dict):
                        files = status.get('files') or []
                        entry['dirty'] = bool(files)
                        entry['changed_files'] = len(files)
            output.append(entry)
        return {
            'worktrees': output,
            'total': len(candidates),
            'returned': len(output),
            'truncated': len(candidates) > len(output),
            'checked_dirty': check_dirty,
            'read_only': True,
            'note': 'Listing never deletes or mutates a worktree; cleanup is a human decision.',
            'collected_at': _utc_now(),
        }

    def get_worktree_diff(self, args, identity):
        task_id = _required(args.get('conversation_id'), 'conversation_id', 200)
        path = str(args.get('path') or '').strip()
        staged = args.get('staged') is True
        limit = _clamp(args.get('limit'), 20, 1, 200)
        base = f'/api/conversations/{urllib.parse.quote(task_id)}/git'
        if not path:
            payload = self.hub.request('GET', base)
            files = payload.get('files') if isinstance(payload, dict) else None
            if not isinstance(files, list):
                raise HubError('Agent Hub returned no worktree status')
            return {
                'conversation_id': task_id,
                'branch': payload.get('branch'),
                'files': files[:limit],
                'total_files': len(files),
                'truncated': len(files) > limit,
                'hint': 'Pass path with a repository-relative file name to read its diff.',
                'collected_at': _utc_now(),
            }
        query = urllib.parse.urlencode({'path': path, 'staged': '1' if staged else '0'})
        payload = self.hub.request('GET', f'{base}/diff?{query}')
        if not isinstance(payload, dict):
            raise HubError('Agent Hub returned an unexpected diff')
        diff_text = payload.get('diff') if isinstance(payload.get('diff'), str) else ''
        return {
            'conversation_id': task_id,
            'path': payload.get('path') or path,
            'staged': bool(payload.get('staged')),
            'diff': _bound(diff_text, 60_000),
            'truncated': bool(payload.get('truncated')) or len(diff_text) > 60_000,
            'collected_at': _utc_now(),
        }

    # -- host ----------------------------------------------------------

    def _read(self, name: str) -> str:
        try:
            return (self.proc_root / name).read_text(encoding='utf-8', errors='replace')
        except OSError:
            return ''

    def _memory(self) -> dict:
        values = {}
        for line in self._read('meminfo').splitlines():
            key, _, value = line.partition(':')
            fields = value.split()
            if fields and fields[0].isdigit():
                values[key.strip()] = int(fields[0]) * 1024
        total = values.get('MemTotal', 0)
        available = values.get('MemAvailable', values.get('MemFree', 0))
        used = max(0, total - available)
        return {
            'total_bytes': total,
            'available_bytes': available,
            'used_bytes': used,
            'used_percent': round(used / total * 100, 1) if total else None,
            'swap_total_bytes': values.get('SwapTotal', 0),
            'swap_free_bytes': values.get('SwapFree', 0),
        }

    def _disk(self, path: str) -> dict:
        try:
            stats = os.statvfs(path)
        except OSError as error:
            return {'path': path, 'error': str(error)[:120]}
        block = stats.f_frsize or stats.f_bsize
        total = stats.f_blocks * block
        free = stats.f_bavail * block
        used = total - stats.f_bfree * block
        files = stats.f_files
        files_free = stats.f_ffree
        return {
            'path': path,
            'total_bytes': total,
            'used_bytes': used,
            'free_bytes': free,
            'used_percent': round(used / total * 100, 1) if total else None,
            'inodes_total': files,
            'inodes_free': files_free,
            'inodes_used_percent': round((files - files_free) / files * 100, 1) if files else None,
        }

    def _services(self) -> dict:
        if not shutil.which('systemctl'):
            return {'available': False, 'units': {}}
        try:
            completed = subprocess.run(
                ['systemctl', '--user', 'is-active', *SERVICE_UNITS],
                capture_output=True, timeout=3,
            )
        except (OSError, subprocess.TimeoutExpired):
            return {'available': False, 'units': {}}
        states = completed.stdout.decode('utf-8', 'replace').split()
        units = {}
        for index, unit in enumerate(SERVICE_UNITS):
            units[unit] = states[index] if index < len(states) else 'unknown'
        return {'available': True, 'units': units}

    def get_host_health(self, args, identity):
        load = self._read('loadavg').split()
        cpu_count = os.cpu_count() or 0
        uptime = self._read('uptime').split()
        hub_health = {}
        for path in ('/api/health', '/api/health/ready'):
            try:
                payload = {k: v for k, v in self.hub.request('GET', path).items()
                           if k in {'ok', 'ready', 'status', 'queue_depth', 'queue_failed',
                                    'queue_dispatcher_alive', 'db_bytes', 'release', 'runtime'}}
            except HubError as error:
                payload = {'error': _bound(getattr(error, 'message', str(error)), 200)}
            hub_health[path.rsplit('/', 1)[-1]] = payload
        home = str(Path.home())
        return {
            'cpu': {
                'count': cpu_count,
                'load_1m': float(load[0]) if len(load) > 0 else None,
                'load_5m': float(load[1]) if len(load) > 1 else None,
                'load_15m': float(load[2]) if len(load) > 2 else None,
                'load_per_core': round(float(load[0]) / cpu_count, 2) if cpu_count and load else None,
            },
            'memory': self._memory(),
            'uptime_seconds': round(float(uptime[0])) if uptime else None,
            'disks': [self._disk('/'), self._disk(home)],
            'services': self._services(),
            'hub': hub_health,
            'collected_at': _utc_now(),
        }
