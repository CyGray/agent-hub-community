import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import hub_mcp_insight as insight_module
import hub_mcp_tools as tools

IDENTITY = {'uid': 'uid-one', 'email': 'fixture-1d11d3d8f5@example.test', 'scopes': ['hub:read', 'hub:write']}
NOW = '2026-10-31T12:00:00Z'


def conversation(**overrides):
    item = {
        'id': 'task-a', 'title': 'Fix auth', 'project_id': 'p1', 'project_name': 'One',
        'agent': 'cmd', 'model': 'deepseek/deepseek-v4.1-flash', 'reasoning_effort': None,
        'service_tier': None, 'status': 'running', 'activity_status': 'working',
        'archived_at': None, 'created_at': '2026-10-30T00:00:00Z', 'updated_at': NOW,
        'last_activity_at': NOW, 'session_name': 'sess', 'branch': 'b1', 'worktree': None,
        'commit_sha': None, 'pr_url': None, 'queued_count': 0, 'terminal_live': False,
        'read_only': False, 'review_required': False, 'parent_task_id': None,
        'spawn_role': None, 'spawn_kind': None, 'spawn_depth': 0, 'error': None,
        'attention_reason': None, 'summary': 'working', 'agent_done_at': None,
        'agent_done_summary': None, 'completion_stamp': None, 'pending_prompt': None,
        'project_path': '/secret/project', 'queued_messages': [{'text': 'secret'}],
    }
    item.update(overrides)
    return item


def task(**overrides):
    item = {
        'id': 'task-a', 'project_id': 'p1', 'agent': 'cmd', 'model': 'deepseek/deepseek-v4.1-flash',
        'status': 'running', 'archived_at': None, 'created_at': '2026-10-30T00:00:00Z',
        'started_at': NOW, 'finished_at': None, 'branch': 'b1', 'worktree': None,
        'commit_sha': None, 'pr_url': None, 'read_only': 0, 'error': None,
        'prompt': 'Fix auth in the gateway and report results',
    }
    item.update(overrides)
    return item


def tasks():
    return [
        task(),
        task(id='task-b', status='finished', finished_at='2026-10-31T11:00:00Z', prompt='Child B work'),
        task(id='task-c', status='finished', archived_at=NOW, finished_at='2026-10-31T09:00:00Z'),
        task(id='task-d', status='running', started_at='2026-10-31T11:30:00Z'),
        task(id='task-w', status='finished', worktree='/tmp/wt-one', branch='wt',
             started_at='2026-10-01T00:00:00Z', finished_at='2026-10-01T00:00:00Z'),
    ]


def spawned():
    return {'agents': [
        {'taskId': 'task-b', 'parentTaskId': 'task-a', 'title': 'Child B', 'agent': 'cmd', 'model': 'm',
         'status': 'finished', 'activityStatus': 'idle', 'role': 'subagent', 'kind': 'task',
         'done': True, 'archived': False, 'summary': 'x', 'result': 'child done', 'commitSha': None,
         'prUrl': None, 'error': None, 'createdAt': '2026-10-31T10:00:00Z',
         'finishedAt': '2026-10-31T11:00:00Z'},
        {'taskId': 'task-c', 'parentTaskId': 'task-a', 'title': 'Archived child', 'agent': 'cmd',
         'model': 'm', 'status': 'finished', 'activityStatus': 'idle', 'role': 'subagent',
         'kind': 'task', 'done': True, 'archived': True, 'summary': '', 'result': '', 'commitSha': None,
         'prUrl': None, 'error': None, 'createdAt': '2026-10-31T08:00:00Z',
         'finishedAt': '2026-10-31T09:00:00Z'},
        {'taskId': 'task-d', 'parentTaskId': 'task-b', 'title': 'Grandchild', 'agent': 'cmd',
         'model': 'm', 'status': 'running', 'activityStatus': 'working', 'role': 'subagent',
         'kind': 'task', 'done': False, 'archived': False, 'summary': '', 'result': '', 'commitSha': None,
         'prUrl': None, 'error': None, 'createdAt': '2026-10-31T11:30:00Z', 'finishedAt': None},
    ]}


class FakeHub:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def request(self, method, path, payload=None):
        self.calls.append((method, path))
        for prefix, value in self.routes.items():
            if path.startswith(prefix):
                return value(payload) if callable(value) else value
        raise tools.HubError(f'no route for {path}', 404)


def routes():
    return {
        '/api/overview': {
            'counts': {'running': 1, 'waiting': 0, 'finished': 3, 'stopped': 1, 'failed': 1},
            'projects': [], 'tasks': [{'id': 'task-a', 'title': 'Fix auth', 'agent': 'cmd',
                                       'status': 'running', 'project_id': 'p1', 'updated_at': NOW}],
        },
        '/api/conversations/task-a/git/diff': {'path': 'a.py', 'staged': False, 'diff': 'x' * 10, 'truncated': False},
        '/api/conversations/task-a/git': {
            'branch': 'b1',
            'files': [{'path': 'a.py', 'code': 'M'}, {'path': 'b.py', 'code': '??'}],
        },
        '/api/conversations/task-w/git': {
            'branch': 'wt',
            'files': [{'path': 'a.py', 'code': 'M'}, {'path': 'b.py', 'code': '??'}],
        },
        '/api/conversations/task-a/messages': {'messages': [
            {'id': 1, 'role': 'assistant', 'text': 'done ' * 2000, 'created_at': NOW, 'kind': 'text'},
        ]},
        '/api/conversations/task-a': {
            'id': 'task-a', 'title': 'Fix auth', 'project_id': 'p1', 'project_name': 'One',
            'agent': 'cmd', 'model': 'm', 'status': 'finished', 'activity_status': 'idle',
            'agent_done_at': NOW, 'agent_done_summary': 'All tests pass.',
            'summary': 'narrow summary', 'error': None, 'exit_code': 0,
            'branch': 'b1', 'commit_sha': 'abc', 'pr_url': None, 'review_required': True,
            'completion_stamp': 'stamp', 'checkpoint_text': 'checkpoint ' * 2000,
            'checkpoint_at': NOW, 'checkpoint_source': 'agent',
        },
        '/api/tasks': tasks(),
        '/api/agent-spawn': spawned(),
        '/api/conversations': {'conversations': [
            conversation(),
            conversation(id='task-b', parent_task_id='task-a', spawn_role='subagent',
                         spawn_kind='task', spawn_depth=1, status='finished', review_required=True,
                         agent_done_at=NOW, agent_done_summary='child done'),
            conversation(id='task-c', parent_task_id='task-a', spawn_depth=1,
                         archived_at=NOW, status='finished'),
            conversation(id='task-d', parent_task_id='task-b', spawn_depth=2, status='running',
                         pending_prompt={'id': 'q', 'kind': 'question'}),
            conversation(id='task-w', status='finished', worktree='/tmp/wt-one', branch='wt',
                         last_activity_at='2026-10-01T00:00:00Z'),
        ]},
        '/api/projects/p1/radar': {
            'project': {'id': 'p1', 'name': 'One'},
            'active_siblings': [{'id': 'sib', 'agent': 'codex', 'status': 'running', 'branch': 'b',
                                 'worktree': '/tmp/wt', 'intent': 'do a thing ' * 50}],
            'claims': [{'file_path': 'a.py', 'claim_type': 'exclusive', 'task_id': 'sib', 'expires_at': NOW}],
            'recent_completions': [{'id': 'done', 'agent': 'cmd', 'finished_at': NOW,
                                    'commit_sha': 'abc', 'prompt': 'finish ' * 100}],
            'memories': [{'key': 'k', 'category': 'checkpoint', 'content': 'm' * 900,
                          'source_task_id': 'done', 'updated_at': NOW}],
        },
        '/api/projects': [
            {'id': 'p1', 'name': 'One', 'path': '/repo/one', 'default_branch': 'main'},
            {'id': 'p2', 'name': 'Two', 'path': '/repo/two', 'default_branch': 'main'},
        ],
        '/api/usage': {'fetchedAt': NOW, 'agents': [
            {'agent': 'cmd', 'label': 'Command Code', 'ok': True, 'plan': '', 'note': '$48 credits',
             'error': '', 'fetchedAt': NOW, 'groups': [
                 {'name': 'Plan limits', 'windows': [
                     {'key': '5h', 'label': '5-hour', 'usedPercent': 45.9, 'remainingPercent': 54.1,
                      'resetsAt': NOW, 'exceeded': False},
                 ]},
             ]},
            {'agent': 'codex', 'label': 'Codex', 'ok': False, 'plan': 'plus', 'note': '',
             'error': 'probe failed', 'fetchedAt': NOW, 'groups': []},
        ]},
        '/api/health/ready': {'ok': True, 'ready': True, 'queue_depth': 0, 'release': {'commit': 'abc'}},
        '/api/health': {'ok': True, 'status': 'ready', 'queue_depth': 0, 'queue_failed': 0,
                        'queue_dispatcher_alive': True, 'db_bytes': 10},
    }


class OverviewTests(unittest.TestCase):
    def setUp(self):
        self.hub = FakeHub(routes())
        self.insight = insight_module.Insight(self.hub)

    def test_hub_overview_is_bounded_and_hides_raw_fields(self):
        overview = self.insight.get_hub_overview({}, IDENTITY)
        self.assertEqual(overview['counts']['running'], 1)
        self.assertEqual(overview['attention']['question_waiting'], None)
        self.assertEqual(overview['attention']['with_errors'], 1)

        self.assertEqual(sorted(agent['id'] for agent in overview['active_agents']), ['task-a', 'task-d'])
        self.assertNotIn('/api/conversations', [path for _, path in self.hub.calls])
        detailed = self.insight.get_hub_overview({'include_attention': True}, IDENTITY)
        self.assertEqual(detailed['attention'],
                         {'question_waiting': 1, 'review_required': 1, 'with_errors': 1})
        self.assertIn('/api/conversations', [path for _, path in self.hub.calls])
        self.assertNotIn('queued_messages', str(overview))
        self.assertNotIn('/secret/project', str(overview))
        self.assertEqual(overview['recent_tasks'][0]['id'], 'task-a')

    def test_project_overview_detail(self):
        result = self.insight.get_project_overview({'project_id': 'p1'}, IDENTITY)
        project = result['projects'][0]
        self.assertEqual(project['id'], 'p1')
        self.assertEqual(project['claims'][0]['file_path'], 'a.py')
        self.assertLessEqual(len(project['memories'][0]['content']), 700)
        self.assertLessEqual(len(project['active_siblings'][0]['intent']), 220)
        self.assertEqual(project['recent'][0]['id'], 'task-a')
        self.assertEqual(project['active_conversations'], 4)
        self.assertEqual(project['working'], 2)
        self.assertNotIn('queued_messages', str(result))

    def test_project_overview_listing_and_unknown(self):
        listing = self.insight.get_project_overview({}, IDENTITY)
        self.assertEqual([project['id'] for project in listing['projects']], ['p1', 'p2'])
        self.assertNotIn('claims', listing['projects'][0])
        with self.assertRaises(ValueError):
            self.insight.get_project_overview({'project_id': 'nope'}, IDENTITY)

    def test_agent_usage(self):
        usage = self.insight.get_agent_usage({}, IDENTITY)
        self.assertEqual([agent['agent'] for agent in usage['agents']], ['cmd', 'codex'])
        self.assertEqual(usage['agents'][0]['windows'][0]['remaining_percent'], 54.1)
        self.assertEqual(usage['agents'][1]['error'], 'probe failed')
        cmd_only = self.insight.get_agent_usage({'agent': 'cmd'}, IDENTITY)
        self.assertEqual(len(cmd_only['agents']), 1)
        with self.assertRaises(ValueError):
            self.insight.get_agent_usage({'agent': 'agy'}, IDENTITY)

    def test_agent_performance_passes_filters_and_bounds_output(self):
        seen = []

        class PerfHub(FakeHub):
            def request(self, method, path, payload=None):
                seen.append((method, path))
                return {
                    'window_days': 14,
                    'filters': {'agent': 'agy', 'model': None, 'project_id': None},
                    'generated_at': '2026-11-20T01:00:00Z',
                    'last_sync_at': '2026-11-20T01:00:00Z',
                    'summary': {'score': 72, 'tasks': {'total': 5}},
                    'queue_health': {'total': 5, 'failed': 1},
                    'underperformers': [{'scope': 'agent', 'agent': 'agy', 'score': 61, 'flags': ['high_failure_rate']}],
                    'agents': [{'agent': 'agy', 'score': 61}],
                    'models': [{'agent': 'agy', 'model': 'gemini-4', 'score': 61}],
                    'worst_tasks': [{'task_id': 't1', 'title': 'x' * 200, 'error': 'e' * 300}],
                    'http': {'uptime_seconds': 60, 'total_requests': 10, 'errors_4xx': 0, 'errors_5xx': 0, 'live_streams': 1, 'streams_opened': 2, 'routes': []},
                }

        insight = insight_module.Insight(PerfHub(routes()))
        result = insight.get_agent_performance({'days': 14, 'agent': 'agy', 'source': 'hub', 'sort': 'slowest', 'include_turns': True, 'refresh': True, 'limit': 5}, IDENTITY)
        self.assertEqual(seen[0][0], 'GET')
        self.assertIn('/api/performance?', seen[0][1])
        self.assertIn('days=14', seen[0][1])
        self.assertIn('agent=agy', seen[0][1])
        self.assertIn('source=hub', seen[0][1])
        self.assertIn('sort=slowest', seen[0][1])
        self.assertIn('include_turns=1', seen[0][1])
        self.assertIn('refresh=1', seen[0][1])
        self.assertIn('limit=5', seen[0][1])
        self.assertEqual(result['underperformers'][0]['agent'], 'agy')
        self.assertTrue(result['worst_tasks'][0]['title'].endswith('[truncated]'))
        self.assertEqual(result['http']['live_streams'], 1)

    def test_agent_performance_task_drilldown(self):
        seen = []

        class TaskPerfHub(FakeHub):
            def request(self, method, path, payload=None):
                seen.append((method, path))
                return {
                    'task_id': 't-drill',
                    'agent': 'claude',
                    'model': 'claude-opus-5-5',
                    'title': 'Drill task',
                    'initial_prompt': 'p' * 1200,
                    'duration_ms': 42000,
                    'turns': [
                        {'turn_index': 0, 'prompt_text': 'q' * 500, 'assistant_summary': 'a' * 400, 'duration_ms': 42000}
                    ],
                }

        insight = insight_module.Insight(TaskPerfHub(routes()))
        result = insight.get_agent_performance({'task_id': 't-drill', 'refresh': True}, IDENTITY)
        self.assertEqual(seen[0], ('GET', '/api/performance/tasks/t-drill?refresh=1'))
        self.assertEqual(result['task']['task_id'], 't-drill')
        self.assertTrue(result['task']['initial_prompt'].endswith('[truncated]'))
        self.assertTrue(result['task']['turns'][0]['prompt_text'].endswith('[truncated]'))
        self.assertTrue(result['task']['turns'][0]['assistant_summary'].endswith('[truncated]'))

    def test_agent_tree_default_hides_archived(self):
        tree = self.insight.get_agent_tree({}, IDENTITY)
        self.assertEqual(tree['roots'], 1)
        root = tree['trees'][0]
        self.assertEqual(root['id'], 'task-a')
        child_ids = [child['id'] for child in root['children']]
        self.assertEqual(child_ids, ['task-b'])
        self.assertEqual(root['children'][0]['children'][0]['id'], 'task-d')
        self.assertFalse(tree['include_finished'])
        self.assertIn('set include_finished=true', tree['visibility'])

    def test_agent_tree_audit_includes_archived(self):
        tree = self.insight.get_agent_tree({'include_finished': True}, IDENTITY)
        root = tree['trees'][0]
        self.assertEqual([child['id'] for child in root['children']], ['task-c', 'task-b'])
        self.assertTrue(tree['include_finished'])

    def test_agent_tree_subtree_and_depth(self):
        subtree = self.insight.get_agent_tree({'root_task_id': 'task-b'}, IDENTITY)
        self.assertEqual(subtree['trees'][0]['id'], 'task-b')
        self.assertEqual(subtree['trees'][0]['children'][0]['id'], 'task-d')
        shallow = self.insight.get_agent_tree({'root_task_id': 'task-a', 'max_depth': 1}, IDENTITY)
        self.assertNotIn('children', shallow['trees'][0]['children'][0])
        with self.assertRaises(ValueError):
            self.insight.get_agent_tree({'root_task_id': 'nope'}, IDENTITY)

    def test_agent_tree_node_budget(self):
        tree = self.insight.get_agent_tree({'limit': 2}, IDENTITY)
        self.assertEqual(tree['nodes'], 2)
        self.assertTrue(tree['truncated'])


class ResultTests(unittest.TestCase):
    def setUp(self):
        self.hub = FakeHub(routes())
        self.insight = insight_module.Insight(self.hub)

    def test_agent_output_uses_only_stored_fields(self):
        output = self.insight.get_agent_output({'conversation_id': 'task-a', 'messages': 1}, IDENTITY)
        self.assertEqual(output['agent_done_summary'], 'All tests pass.')
        self.assertTrue(output['done'])
        self.assertEqual(output['completion_stamp'], 'stamp')
        self.assertTrue(output['checkpoint']['truncated'])
        self.assertLessEqual(len(output['checkpoint']['text']), insight_module.MAX_TEXT + 20)
        self.assertEqual(output['messages'][0]['role'], 'assistant')
        self.assertLessEqual(len(output['messages'][0]['text']), insight_module.MAX_TEXT + 20)

    def test_agent_output_without_checkpoint_omits_it(self):
        routes_ = routes()
        detail = dict(routes_['/api/conversations/task-a'])
        detail.pop('checkpoint_text')
        routes_['/api/conversations/task-a'] = detail
        insight = insight_module.Insight(FakeHub(routes_))
        output = insight.get_agent_output({'conversation_id': 'task-a'}, IDENTITY)
        self.assertIsNone(output['checkpoint'])
        self.assertEqual(output['messages'], [])

    def test_worktree_listing_and_stale_flag(self):
        result = self.insight.list_worktrees({'include_finished': True, 'limit': 10}, IDENTITY)
        entry = result['worktrees'][0]
        self.assertEqual(entry['task_id'], 'task-w')
        self.assertTrue(entry['stale_candidate'])
        self.assertIsNone(entry['dirty'])  # /tmp/wt-one does not exist, so no git read
        self.assertFalse(entry['exists'])
        self.assertTrue(result['read_only'])

    def test_worktree_dirty_read(self):
        routes_ = routes()
        for item in routes_['/api/tasks']:
            if item['id'] == 'task-w':
                item['worktree'] = tempfile.gettempdir()
        insight = insight_module.Insight(FakeHub(routes_))
        result = insight.list_worktrees({'include_finished': True, 'limit': 5}, IDENTITY)
        entry = result['worktrees'][0]
        self.assertTrue(entry['dirty'])
        self.assertEqual(entry['changed_files'], 2)
        plain = insight.list_worktrees({'include_finished': True, 'check_dirty': False, 'limit': 5}, IDENTITY)
        self.assertIsNone(plain['worktrees'][0]['dirty'])

    def test_worktree_diff_listing_and_file(self):
        listing = self.insight.get_worktree_diff({'conversation_id': 'task-a', 'limit': 1}, IDENTITY)
        self.assertEqual(listing['total_files'], 2)
        self.assertEqual(len(listing['files']), 1)
        self.assertTrue(listing['truncated'])
        diff = self.insight.get_worktree_diff({'conversation_id': 'task-a', 'path': 'a.py'}, IDENTITY)
        self.assertEqual(diff['path'], 'a.py')
        self.assertFalse(diff['staged'])
        self.assertEqual(len(diff['diff']), 10)

    def test_required_arguments(self):
        with self.assertRaises(ValueError):
            self.insight.get_agent_output({}, IDENTITY)
        with self.assertRaises(ValueError):
            self.insight.get_worktree_diff({}, IDENTITY)


class HostHealthTests(unittest.TestCase):
    def test_host_health_shape(self):
        with tempfile.TemporaryDirectory() as directory:
            proc = Path(directory)
            (proc / 'meminfo').write_text(
                'MemTotal:       16000000 kB\nMemAvailable:    8000000 kB\n'
                'SwapTotal:       1000000 kB\nSwapFree:         500000 kB\n', encoding='utf-8')
            (proc / 'loadavg').write_text('1.00 2.00 3.00 1/100 1234\n', encoding='utf-8')
            (proc / 'uptime').write_text('1000.5 900.0\n', encoding='utf-8')
            insight = insight_module.Insight(FakeHub(routes()), proc_root=str(proc))
            insight._services = lambda: {'available': True, 'units': {'agent-hub.service': 'active'}}
            health = insight.get_host_health({}, IDENTITY)
            self.assertEqual(health['memory']['total_bytes'], 16000000 * 1024)
            self.assertEqual(health['memory']['available_bytes'], 8000000 * 1024)
            self.assertEqual(health['memory']['used_percent'], 50.0)
            self.assertEqual(health['uptime_seconds'], 1000)
            self.assertGreaterEqual(health['cpu']['load_1m'], 0)
            self.assertTrue(health['disks'])
            self.assertIn('used_percent', health['disks'][0])
            self.assertIn('inodes_used_percent', health['disks'][0])
            self.assertEqual(health['services']['units']['agent-hub.service'], 'active')
            self.assertTrue(health['hub']['health']['queue_dispatcher_alive'])
            self.assertNotIn('secret', str(health))

    def test_host_health_degrades_without_proc(self):
        insight = insight_module.Insight(FakeHub(routes()), proc_root='/nonexistent-proc')
        insight._services = lambda: {'available': False, 'units': {}}
        health = insight.get_host_health({}, IDENTITY)
        self.assertEqual(health['memory']['total_bytes'], 0)
        self.assertIsNone(health['memory']['used_percent'])


class GitStatusTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.repo = Path(self.directory.name)
        self.git('init', '-q', '-b', 'main')
        self.git('config', 'user.email', 'test@example.com')
        self.git('config', 'user.name', 'Test')
        (self.repo / 'a.txt').write_text('one\n', encoding='utf-8')
        self.git('add', 'a.txt')
        self.git('commit', '-q', '-m', 'initial commit')
        (self.repo / 'a.txt').write_text('two\n', encoding='utf-8')
        (self.repo / 'b.txt').write_text('new\n', encoding='utf-8')
        self.hub = FakeHub({
            '/api/projects': [{'id': 'repo', 'name': 'Repo', 'path': str(self.repo), 'default_branch': 'main'}],
        })
        self.insight = insight_module.Insight(self.hub)

    def tearDown(self):
        self.directory.cleanup()

    def git(self, *arguments):
        completed = subprocess.run(['git', '-C', str(self.repo), *arguments],
                                   capture_output=True, text=True, timeout=20)
        self.assertEqual(completed.returncode, 0, completed.stderr)

    def test_status_reports_branch_and_change_counts(self):
        status = self.insight.get_project_git_status({'project_id': 'repo'}, IDENTITY)
        self.assertEqual(status['branch'], 'main')
        self.assertEqual(status['head_subject'], 'initial commit')
        self.assertEqual(status['modified_files'], 1)
        self.assertEqual(status['untracked_files'], 1)
        self.assertEqual(status['changed_files'], 2)
        self.assertFalse(status['clean'])
        self.assertEqual(status['divergence']['state'], 'unpublished')
        self.assertEqual(status['default_branch'], 'main')
        self.assertFalse(status['truncated'])

    def test_status_unknown_project_and_missing_path(self):
        with self.assertRaises(ValueError):
            self.insight.get_project_git_status({'project_id': 'nope'}, IDENTITY)
        hub = FakeHub({'/api/projects': [{'id': 'gone', 'name': 'Gone', 'path': '/nonexistent-repo'}]})
        with self.assertRaises(ValueError):
            insight_module.Insight(hub).get_project_git_status({'project_id': 'gone'}, IDENTITY)


if __name__ == '__main__':
    unittest.main()
