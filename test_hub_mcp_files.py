import json
import os
import stat
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import hub_mcp_files as files
import hub_mcp_tools as tools


def config(**overrides):
    values = {
        'shell_access': True,
        'command_timeout': 5,
        'max_command_timeout': 10,
        'max_output_bytes': 4000,
        'max_read_bytes': 4000,
        'max_write_bytes': 100000,
        'max_commands': 2,
    }
    values.update(overrides)
    return values


class FileToolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.fs = files.Files(config())

    def tearDown(self):
        self.tmp.cleanup()

    def path(self, name, content=None):
        target = os.path.join(self.root, name)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        if content is not None:
            with open(target, 'w') as handle:
                handle.write(content)
        return target

    def test_write_then_read_roundtrip(self):
        target = self.path('nested/deep/note.txt')
        result = self.fs.write({'path': target, 'content': 'héllo\nworld\n'})
        self.assertTrue(result['created'])
        read = self.fs.read({'path': target})
        self.assertEqual(read['content'], 'héllo\nworld')
        self.assertEqual(read['lines_returned'], 2)

    def test_write_preserves_mode_and_overwrites(self):
        target = self.path('script.sh', 'old')
        os.chmod(target, 0o755)
        result = self.fs.write({'path': target, 'content': 'new'})
        self.assertFalse(result['created'])
        self.assertEqual(stat.S_IMODE(os.stat(target).st_mode), 0o755)
        self.assertEqual(open(target).read(), 'new')

    def test_read_window_and_truncation(self):
        target = self.path('lines.txt', '\n'.join(f'line {i}' for i in range(300)))
        result = self.fs.read({'path': target, 'offset': 11, 'limit': 3})
        self.assertEqual(result['content'], 'line 10\nline 11\nline 12')
        self.assertTrue(result['truncated'])
        cut = self.fs.read({'path': target})
        self.assertLessEqual(len(cut['content']), 4000)

    def test_read_rejects_binary(self):
        target = os.path.join(self.root, 'blob.bin')
        with open(target, 'wb') as handle:
            handle.write(b'\x00\x01\x02')
        with self.assertRaises(files.FileError):
            self.fs.read({'path': target})

    def test_missing_paths_and_empty_arguments(self):
        with self.assertRaises(files.FileError):
            self.fs.read({'path': os.path.join(self.root, 'nope')})
        with self.assertRaises(files.FileError):
            self.fs.read({})
        with self.assertRaises(files.FileError):
            self.fs.write({'path': os.path.join(self.root, 'x'), 'content': None})

    def test_write_limit(self):
        small = files.Files(config(max_write_bytes=10))
        with self.assertRaises(files.FileError):
            small.write({'path': os.path.join(self.root, 'big.txt'), 'content': 'x' * 11})

    def test_search_text_and_filenames(self):
        self.path('pkg/a.py', 'def hello():\n    return "world"\n')
        self.path('pkg/b.js', 'const hello = "world";\n')
        hits = self.fs.search({'path': self.root, 'query': 'hello'})
        self.assertEqual({os.path.basename(item['path']) for item in hits['matches']}, {'a.py', 'b.js'})
        names = self.fs.search({'path': self.root, 'glob': '*.py'})
        self.assertEqual([os.path.basename(item) for item in names['files']], ['a.py'])
        none = self.fs.search({'path': self.root, 'query': 'not-present-anywhere'})
        self.assertEqual(none['matches'], [])

    def test_search_with_absolute_path(self):
        self.path('pkg/c.py', 'def hello():\n    pass\n')
        hits = self.fs.search({'path': self.root, 'query': 'def hello'})
        self.assertTrue(hits['matches'])


class ShellToolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.fs = files.Files(config())

    def tearDown(self):
        self.tmp.cleanup()

    def test_echo_cwd_and_exit_code(self):
        result = self.fs.run({'command': 'pwd; whoami', 'cwd': self.tmp.name})
        self.assertEqual(result['exit_code'], 0)
        self.assertFalse(result['timed_out'])
        self.assertIn(self.tmp.name, result['stdout'])
        self.assertTrue(result['stdout'].strip().splitlines()[-1])

    def test_stdout_stderr_and_failure(self):
        result = self.fs.run({'command': 'echo out; echo err >&2; exit 7'})
        self.assertEqual(result['exit_code'], 7)
        self.assertEqual(result['stdout'].strip(), 'out')
        self.assertEqual(result['stderr'].strip(), 'err')

    def test_shell_features_work(self):
        result = self.fs.run({'command': 'printf "%s\\n" a b c | tail -1'})
        self.assertEqual(result['stdout'].strip(), 'c')

    def test_timeout_kills_process_group(self):
        result = self.fs.run({'command': 'sleep 30', 'timeout_seconds': 1})
        self.assertTrue(result['timed_out'])
        self.assertEqual(result['exit_code'], -9)

    def test_output_is_truncated_to_tail(self):
        result = self.fs.run({'command': 'seq 1 20000'})
        self.assertTrue(result['stdout_truncated'])
        self.assertIn('20000', result['stdout'])
        self.assertNotIn('1\n2\n3', result['stdout'])

    def test_disabled_shell_rejects(self):
        disabled = files.Files(config(shell_access=False))
        with self.assertRaises(files.FileError):
            disabled.run({'command': 'true'})

    def test_missing_command_and_bad_cwd(self):
        with self.assertRaises(files.FileError):
            self.fs.run({})
        with self.assertRaises(files.FileError):
            self.fs.run({'command': 'true', 'cwd': os.path.join(self.tmp.name, 'missing')})

    def test_command_slots_limit_concurrency(self):
        self.fs.slots.acquire()
        self.fs.slots.acquire()
        with self.assertRaises(files.FileError):
            self.fs.run({'command': 'true'})


class ToolSurfaceTests(unittest.TestCase):
    def test_file_tools_hidden_when_disabled(self):
        disabled = tools.Tools(None)
        names = [item['name'] for item in disabled.definitions()]
        self.assertNotIn('run_command', names)
        self.assertNotIn('read_file', names)
        with self.assertRaises(ValueError):
            disabled.run_command({'command': 'true'}, {})

    def test_file_tools_exposed_with_shell(self):
        enabled = tools.Tools(None, files.Files(config()))
        names = [item['name'] for item in enabled.definitions()]
        for name in ('run_command', 'read_file', 'write_file', 'search_files'):
            self.assertIn(name, names)
        self.assertIn('run_command', tools.TOOLS_BY_NAME)

    def test_shell_hidden_when_only_files_enabled(self):
        enabled = tools.Tools(None, files.Files(config(shell_access=False)))
        names = [item['name'] for item in enabled.definitions()]
        self.assertNotIn('run_command', names)
        self.assertIn('read_file', names)

    def test_run_command_returns_json_safe_dict(self):
        enabled = tools.Tools(None, files.Files(config()))
        result = enabled.run_command({'command': 'echo ok'}, {})
        self.assertEqual(result['exit_code'], 0)
        json.dumps(result)


if __name__ == '__main__':
    unittest.main()
