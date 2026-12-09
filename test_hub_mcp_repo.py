import hashlib
import json
import os
import shutil
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import hub_mcp_files as files
import hub_mcp_repo as repo
import hub_mcp_tools as tools

IDENTITY = {'uid': 'uid', 'email': 'k@example.com', 'scopes': ['hub:read', 'hub:write']}
READ_ONLY = {'uid': 'uid', 'email': 'k@example.com', 'scopes': ['hub:read']}


def config(**overrides):
    values = {
        'shell_access': True, 'command_timeout': 5, 'max_command_timeout': 10,
        'max_output_bytes': 4000, 'max_read_bytes': 4000, 'max_write_bytes': 100000,
        'max_commands': 2,
    }
    values.update(overrides)
    return values


class FakeHub:
    def __init__(self, root):
        self.root = root

    def request(self, method, path, payload=None):
        if path == '/api/projects':
            return [{'id': 'demo', 'name': 'Demo', 'path': self.root, 'default_branch': 'main'}]
        raise AssertionError(f'unexpected request {path}')


class Completed:
    def __init__(self, returncode=0, stdout=b'', stderr=b''):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class RepositoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        (self.root / 'src' / 'pkg').mkdir(parents=True)
        (self.root / 'src' / 'pkg' / 'a.py').write_text('def alpha():\n    return 1\n')
        (self.root / 'src' / 'pkg' / 'b.js').write_text('const beta = 1;\n')
        (self.root / 'src' / 'top.md').write_text('# top\n')
        (self.root / '.git').mkdir()
        (self.root / '.git' / 'config').write_text('secret\n')
        (self.root / '.hidden.txt').write_text('hidden\n')
        (self.root / '.env').write_text('TOKEN=abc\n')
        self.outside = Path(tempfile.mkdtemp())
        (self.outside / 'leak.txt').write_text('outside\n')
        os.symlink(self.outside, self.root / 'escape')
        self.fs = files.Files(config())
        self.repo = repo.Repository(FakeHub(str(self.root)), self.fs)

    def tearDown(self):
        shutil.rmtree(self.outside, ignore_errors=True)
        self.tmp.cleanup()

    # -- listing -------------------------------------------------------

    def test_list_root_bounded_and_sorted(self):
        result = self.repo.list_files({'project_id': 'demo', 'depth': 1, 'limit': 50})
        paths = [item['path'] for item in result['entries']]
        self.assertIn('src', paths)
        self.assertNotIn('.env', paths)
        self.assertNotIn('.hidden.txt', paths)
        self.assertFalse(any(path.startswith('.git') for path in paths))
        self.assertFalse(result['truncated'])
        hidden = self.repo.list_files({
            'project_id': 'demo', 'depth': 1, 'limit': 50, 'include_hidden': True,
        })
        sensitive = next(item for item in hidden['entries'] if item['path'] == '.env')
        self.assertTrue(sensitive['sensitive'])

    def test_list_glob_kind_depth_and_pagination(self):
        (self.root / 'src' / 'pkg' / 'c.py').write_text('def gamma():\n    return 3\n')
        result = self.repo.list_files({
            'project_id': 'demo', 'path': 'src', 'depth': 3,
            'glob': '*.py', 'kind': 'file', 'limit': 1,
        })
        self.assertEqual([item['path'] for item in result['entries']], ['src/pkg/a.py'])
        self.assertTrue(result['truncated'])
        second = self.repo.list_files({
            'project_id': 'demo', 'path': 'src', 'depth': 1, 'kind': 'directory',
        })
        self.assertEqual([item['path'] for item in second['entries']], ['src/pkg'])

    def test_list_does_not_follow_escaping_symlink_directory(self):
        result = self.repo.list_files({'project_id': 'demo', 'depth': 3, 'limit': 100})
        link = next(item for item in result['entries'] if item['path'] == 'escape')
        self.assertTrue(link['symlink'])
        self.assertFalse(link['symlink_target_inside_project'])
        self.assertFalse(any(item['path'].startswith('escape/') for item in result['entries']))

    def test_absolute_and_traversal_paths_are_rejected(self):
        for bad in ('/etc', '~', '../' + self.outside.name, 'src/../../etc'):
            with self.subTest(path=bad):
                with self.assertRaises(repo.RepoError) as caught:
                    self.repo.list_files({'project_id': 'demo', 'path': bad})
                self.assertIn(caught.exception.status, (400, 403))

    def test_unknown_project(self):
        with self.assertRaises(repo.RepoError) as caught:
            self.repo.list_files({'project_id': 'nope'})
        self.assertEqual(caught.exception.status, 404)

    # -- read ----------------------------------------------------------

    def test_read_window_hash_and_relative_path(self):
        result = self.repo.read_file({
            'project_id': 'demo', 'path': 'src/pkg/a.py', 'offset': 2, 'limit': 1,
        })
        self.assertEqual(result['content'], '    return 1')
        self.assertEqual(result['path'], 'src/pkg/a.py')
        expected = hashlib.sha256((self.root / 'src/pkg/a.py').read_bytes()).hexdigest()
        self.assertEqual(result['sha256'], expected)

    def test_read_refuses_secrets_and_symlink_escape(self):
        with self.assertRaises(repo.RepoError) as caught:
            self.repo.read_file({'project_id': 'demo', 'path': '.env'})
        self.assertEqual(caught.exception.status, 403)
        with self.assertRaises(repo.RepoError):
            self.repo.read_file({'project_id': 'demo', 'path': 'escape/leak.txt'})

    def test_read_without_project_stays_host_scoped(self):
        outside = self.outside / 'leak.txt'
        result = self.repo.read_file({'path': str(outside)})
        self.assertEqual(result['content'], 'outside')

    # -- edit ----------------------------------------------------------

    def test_edit_unique_replacement_and_atomic_result(self):
        target = self.root / 'src/pkg/a.py'
        os.chmod(target, 0o640)
        before = hashlib.sha256(target.read_bytes()).hexdigest()
        result = self.repo.edit_file({
            'project_id': 'demo', 'path': 'src/pkg/a.py',
            'expected_sha256': before,
            'edits': [{'old_string': 'return 1', 'new_string': 'return 2'}],
        })
        self.assertTrue(result['written'])
        self.assertTrue(result['changed'])
        self.assertEqual(result['hunks'], 1)
        self.assertEqual(target.read_text(), 'def alpha():\n    return 2\n')
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o640)
        self.assertEqual(result['sha256_after'], hashlib.sha256(target.read_bytes()).hexdigest())
        self.assertIn('+    return 2', result['diff'])

    def test_dry_run_does_not_write(self):
        target = self.root / 'src/top.md'
        original = target.read_text()
        result = self.repo.edit_file({
            'project_id': 'demo', 'path': 'src/top.md', 'dry_run': True,
            'edits': [{'old_string': '# top', 'new_string': '# renamed'}],
        })
        self.assertFalse(result['written'])
        self.assertTrue(result['changed'])
        self.assertEqual(target.read_text(), original)

    def test_ambiguous_and_missing_matches_leave_file_untouched(self):
        target = self.root / 'src/top.md'
        target.write_text('same\nsame\n')
        before = target.read_text()
        with self.assertRaises(repo.RepoError) as ambiguous:
            self.repo.edit_file({
                'project_id': 'demo', 'path': 'src/top.md',
                'edits': [{'old_string': 'same', 'new_string': 'different'}],
            })
        self.assertEqual(ambiguous.exception.status, 409)
        self.assertEqual(target.read_text(), before)
        with self.assertRaises(repo.RepoError):
            self.repo.edit_file({
                'project_id': 'demo', 'path': 'src/top.md',
                'edits': [{'old_string': 'absent', 'new_string': 'x'}],
            })
        self.assertEqual(target.read_text(), before)

    def test_replace_all_and_partial_failure_is_atomic(self):
        target = self.root / 'src/top.md'
        target.write_text('a\na\nb\n')
        result = self.repo.edit_file({
            'project_id': 'demo', 'path': 'src/top.md',
            'edits': [{'old_string': 'a', 'new_string': 'z', 'replace_all': True}],
        })
        self.assertEqual(result['applied'][0]['replacements'], 2)
        self.assertEqual(target.read_text(), 'z\nz\nb\n')
        with self.assertRaises(repo.RepoError):
            self.repo.edit_file({
                'project_id': 'demo', 'path': 'src/top.md',
                'edits': [
                    {'old_string': 'z', 'new_string': 'q'},
                    {'old_string': 'not-there', 'new_string': 'x'},
                ],
            })
        self.assertEqual(target.read_text(), 'z\nz\nb\n')

    def test_stale_hash_and_secret_paths_are_rejected(self):
        target = self.root / 'src/top.md'
        before = hashlib.sha256(target.read_bytes()).hexdigest()
        target.write_text('# changed elsewhere\n')
        with self.assertRaises(repo.RepoError) as stale:
            self.repo.edit_file({
                'project_id': 'demo', 'path': 'src/top.md', 'expected_sha256': before,
                'edits': [{'old_string': '# changed', 'new_string': '# x'}],
            })
        self.assertEqual(stale.exception.status, 409)
        with self.assertRaises(repo.RepoError) as secret:
            self.repo.edit_file({
                'project_id': 'demo', 'path': '.env',
                'edits': [{'old_string': 'abc', 'new_string': 'xyz'}],
            })
        self.assertEqual(secret.exception.status, 403)
        self.assertEqual((self.root / '.env').read_text(), 'TOKEN=abc\n')

    def test_edit_limit_and_invalid_shapes(self):
        with self.assertRaises(repo.RepoError):
            self.repo.edit_file({'project_id': 'demo', 'path': 'src/top.md', 'edits': []})
        with self.assertRaises(repo.RepoError):
            self.repo.edit_file({
                'project_id': 'demo', 'path': 'src/top.md',
                'edits': [{'old_string': 'x', 'new_string': None}],
            })
        small = repo.Repository(FakeHub(str(self.root)), self.fs, {'max_edit_bytes': 4})
        with self.assertRaises(repo.RepoError) as too_big:
            small.edit_file({
                'project_id': 'demo', 'path': 'src/top.md',
                'edits': [{'old_string': '# top', 'new_string': '# top!'}],
            })
        self.assertEqual(too_big.exception.status, 413)

    def test_diff_redacts_token_shapes(self):
        target = self.root / 'src/top.md'
        target.write_text('key: ghp_' + 'a' * 30 + '\n')
        result = self.repo.edit_file({
            'project_id': 'demo', 'path': 'src/top.md',
            'edits': [{'old_string': 'ghp_' + 'a' * 30, 'new_string': 'rotated'}],
        })
        self.assertNotIn('ghp_' + 'a' * 30, result['diff'])
        self.assertIn('[redacted]', result['diff'])


class CodeGraphTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        (self.root / 'src').mkdir()
        (self.root / 'src' / 'a.py').write_text('def alpha():\n    return 1\n')
        self.fs = files.Files(config())
        self.repo = repo.Repository(FakeHub(str(self.root)), self.fs, {
            'codegraph_min_free_bytes': 0,
        })
        self.initialized = {'value': False}
        self.calls = []

    def tearDown(self):
        self.tmp.cleanup()

    def fake_run(self, argv, **kwargs):
        self.calls.append({'argv': argv, 'cwd': kwargs.get('cwd')})
        text = kwargs.get('text') is True
        if argv[1:] == ['--version']:
            return Completed(0, '1.6.0\n' if text else b'1.6.0\n')
        if argv[1:] == ['--help']:
            body = 'Usage: codegraph\nCommands:\n  explore\n  query\n'
            return Completed(0, body if text else body.encode())
        if argv[1:] == ['status', '-j']:
            body = json.dumps({
                'initialized': self.initialized['value'], 'version': '1.6.0',
                'fileCount': 1 if self.initialized['value'] else 0,
                'nodeCount': 2, 'edgeCount': 1, 'lastIndexed': '2026-10-31T10:00:00Z',
            })
            return Completed(0, body if text else body.encode())
        if argv[1] == 'init':
            self.initialized['value'] = True
            return Completed(0, 'Indexed 1 file\n' if text else b'Indexed 1 file\n')
        if argv[1] == 'query':
            body = json.dumps([{'node': {'name': 'alpha'}, 'score': 1}])
            return Completed(0, body if text else body.encode())
        if argv[1] == 'explore':
            return Completed(0, 'Exploration\n' if text else b'Exploration\n')
        return Completed(1, '' if text else b'', 'unexpected' if text else b'unexpected')

    def patched(self):
        return (
            mock.patch.object(repo.shutil, 'which', return_value='/usr/bin/codegraph'),
            mock.patch.object(repo.subprocess, 'run', side_effect=self.fake_run),
        )

    def test_status_reports_uninitialized_without_writing(self):
        which, run = self.patched()
        with which, run:
            result = self.repo.get_codegraph_status({'project_id': 'demo'})
        self.assertFalse(result['initialized'])
        self.assertEqual(result['codegraph']['version'], '1.6.0')
        self.assertFalse(any(call['argv'][1] == 'init' for call in self.calls))
        self.assertIn('initialize_if_missing', result['hint'])

    def test_missing_index_requires_explicit_opt_in(self):
        which, run = self.patched()
        with which, run:
            with self.assertRaises(repo.RepoError) as caught:
                self.repo.get_codegraph({'project_id': 'demo', 'mode': 'query', 'query': 'alpha'})
        self.assertEqual(caught.exception.status, 409)
        self.assertFalse(any(call['argv'][1] == 'init' for call in self.calls))

    def test_initialize_then_query_uses_argv_and_project_cwd(self):
        which, run = self.patched()
        with which, run:
            first = self.repo.get_codegraph({
                'project_id': 'demo', 'mode': 'query', 'query': 'alpha',
                'initialize_if_missing': True,
            })
            second = self.repo.get_codegraph({'project_id': 'demo', 'mode': 'query', 'query': 'alpha'})
        self.assertTrue(first['initialized_now'])
        self.assertEqual([call['argv'][1] for call in self.calls].count('init'), 1)
        self.assertEqual(second['result'][0]['node']['name'], 'alpha')
        query = next(call for call in self.calls if call['argv'][1] == 'query')
        self.assertEqual(query['cwd'], str(self.root))
        self.assertIn('alpha', query['argv'])
        self.assertNotIn('shell', query['argv'])

    def test_explore_output_is_bounded_text(self):
        which, run = self.patched()
        self.initialized['value'] = True
        with which, run:
            result = self.repo.get_codegraph({'project_id': 'demo', 'mode': 'explore', 'query': 'alpha'})
        self.assertEqual(result['result'].strip(), 'Exploration')
        self.assertFalse(result['initialized_now'])

    def test_unknown_mode_and_option_injection(self):
        with self.assertRaises(repo.RepoError):
            self.repo.get_codegraph({'project_id': 'demo', 'mode': 'rm'})
        with self.assertRaises(repo.RepoError):
            self.repo.get_codegraph({'project_id': 'demo', 'mode': 'query', 'query': '--help'})

    def test_tool_surface_and_scope_gate(self):
        surface = tools.Tools(FakeHub(str(self.root)), self.fs)
        names = [item['name'] for item in surface.definitions()]
        for name in ('list_files', 'edit_file', 'get_codegraph', 'get_codegraph_status'):
            self.assertIn(name, names)
        with self.assertRaises(repo.RepoError) as caught:
            surface.get_codegraph(
                {'project_id': 'demo', 'mode': 'explore', 'query': 'x', 'initialize_if_missing': True},
                READ_ONLY)
        self.assertEqual(caught.exception.status, 403)

    def test_repository_tools_hidden_without_file_access(self):
        names = [item['name'] for item in tools.Tools(None).definitions()]
        self.assertNotIn('list_files', names)
        self.assertNotIn('get_codegraph', names)


class LiveCodeGraphSmokeTest(unittest.TestCase):
    """Optional: exercise the real CLI when it is installed."""

    @unittest.skipUnless(shutil.which('codegraph'), 'codegraph CLI not installed')
    def test_real_cli_status_and_tiny_init(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / 'm.py').write_text('def a():\n    return b()\n\ndef b():\n    return 1\n')
            instance = repo.Repository(FakeHub(str(root)), files.Files(config()), {
                'codegraph_min_free_bytes': 0,
                'codegraph_timeout_seconds': 180,
                'codegraph_init_timeout_seconds': 180,
            })
            status = instance.get_codegraph_status({'project_id': 'demo'})
            self.assertTrue(status['codegraph']['available'])
            self.assertFalse(status['initialized'])
            built = instance.get_codegraph({
                'project_id': 'demo', 'mode': 'query', 'query': 'a',
                'initialize_if_missing': True, 'limit': 3,
            })
            self.assertTrue(built['initialized_now'])
            self.assertEqual(built['exit_code'], 0)
            self.assertTrue(built['result'])


if __name__ == '__main__':
    unittest.main()
