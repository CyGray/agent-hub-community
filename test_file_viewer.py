from __future__ import annotations

import http.client
import json
import os
import stat
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import file_viewer
import server


class FileViewerUnitTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='agent-hub-fv-')
        self.root = Path(self.temp.name).resolve()
        self.proj = self.root / 'project'
        self.proj.mkdir()
        (self.proj / 'app.py').write_text('print("hello")\nprint("world")\n', encoding='utf-8')
        nested = self.proj / 'src' / 'components'
        nested.mkdir(parents=True)
        (nested / 'Hero.tsx').write_text('export const Hero = () => null;\n', encoding='utf-8')
        (self.proj / 'crlf.txt').write_bytes(b'line1\r\nline2\r\n')
        (self.proj / 'binary.bin').write_bytes(b'\x00\x01\x02\xff')

    def tearDown(self):
        self.temp.cleanup()

    def test_parse_requested_path_extracts_lines_and_file_urls(self):
        path, s, e = file_viewer.parse_requested_path('file:///home/operator/foo%20bar/app.py#L42-L50')
        self.assertEqual((path, s, e), ('/home/operator/foo bar/app.py', 42, 50))

        path2, s2, e2 = file_viewer.parse_requested_path('src/Hero.tsx:17-21')
        self.assertEqual((path2, s2, e2), ('src/Hero.tsx', 17, 21))

        path3, s3, e3 = file_viewer.parse_requested_path('app.py:9:4')
        self.assertEqual((path3, s3, e3), ('app.py', 9, 9))

    def test_read_and_write_relative_and_basename_search(self):
        with mock.patch.object(file_viewer, 'resolve_task_roots', return_value=[self.proj]):
            data = file_viewer.read_file('Hero.tsx:1', task_id='t1')
            self.assertEqual(data['name'], 'Hero.tsx')
            self.assertEqual(data['display_path'], 'src/components/Hero.tsx')
            self.assertEqual(data['line_start'], 1)
            self.assertEqual(data['language'], 'tsx')
            self.assertTrue(data['editable'])

            # git diff prefix a/ fallback
            diff_ref = file_viewer.read_file('a/app.py', task_id='t1')
            self.assertEqual(diff_ref['name'], 'app.py')

            # Save edits with expectedSha256
            updated = file_viewer.write_file(
                data['path'],
                'export const Hero = () => "ok";\n',
                task_id='t1',
                expected_sha256=data['sha256'],
            )
            self.assertTrue(updated['ok'])
            self.assertIn('"ok"', (self.proj / 'src' / 'components' / 'Hero.tsx').read_text(encoding='utf-8'))

            # Stale sha256 triggers 409 conflict unless force=True
            with self.assertRaises(file_viewer.FileViewerError) as ctx:
                file_viewer.write_file(
                    data['path'],
                    'overwrite\n',
                    task_id='t1',
                    expected_sha256=data['sha256'],
                )
            self.assertEqual(ctx.exception.status, 409)
            self.assertTrue(ctx.exception.extra.get('conflict'))

            forced = file_viewer.write_file(
                data['path'],
                'forced\n',
                task_id='t1',
                expected_sha256=data['sha256'],
                force=True,
            )
            self.assertTrue(forced['ok'])

    def test_preserves_crlf_and_file_permissions(self):
        target = self.proj / 'script.sh'
        target.write_text('#!/bin/sh\necho hi\n', encoding='utf-8')
        os.chmod(target, 0o755)
        with mock.patch.object(file_viewer, 'resolve_task_roots', return_value=[self.proj]):
            crlf = file_viewer.read_file('crlf.txt', task_id='t1')
            self.assertEqual(crlf['eol'], 'crlf')
            file_viewer.write_file(crlf['path'], 'a\nb\n', task_id='t1', expected_sha256=crlf['sha256'])
            self.assertEqual((self.proj / 'crlf.txt').read_bytes(), b'a\r\nb\r\n')

            sh_info = file_viewer.read_file('script.sh', task_id='t1')
            file_viewer.write_file(sh_info['path'], '#!/bin/sh\necho bye\n', task_id='t1')
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o755)

    def test_rejects_traversal_binary_dir_and_truncated_write(self):
        with mock.patch.object(file_viewer, 'resolve_task_roots', return_value=[self.proj]):
            with self.assertRaises(file_viewer.FileViewerError) as trav:
                file_viewer.read_file('../../etc/passwd', task_id='t1')
            self.assertEqual(trav.exception.status, 403)

            with self.assertRaises(file_viewer.FileViewerError) as binary:
                file_viewer.read_file('binary.bin', task_id='t1')
            self.assertEqual(binary.exception.status, 415)

            with self.assertRaises(file_viewer.FileViewerError) as directory:
                file_viewer.read_file('src', task_id='t1')
            self.assertEqual(directory.exception.status, 400)

            big = self.proj / 'big.txt'
            big.write_text('x' * 100, encoding='utf-8')
            with mock.patch.object(file_viewer, 'MAX_READ_BYTES', 32):
                trunc = file_viewer.read_file('big.txt', task_id='t1')
                self.assertTrue(trunc['truncated'])
                self.assertFalse(trunc['editable'])

    def test_reaped_worktree_falls_back_to_project_root(self):
        with mock.patch.object(file_viewer, 'resolve_task_roots', return_value=[self.proj]):
            stale = 'file:///home/operator/agent-worktrees/project/task-old/src/components/Hero.tsx#L1'
            data = file_viewer.read_file(stale, task_id='t1')
            self.assertEqual(data['path'], str(self.proj / 'src' / 'components' / 'Hero.tsx'))


class FileViewerHttpTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='agent-hub-fv-http-')
        self.proj = Path(self.temp.name).resolve()
        (self.proj / 'notes.md').write_text('# Notes\nhello\n', encoding='utf-8')
        self.httpd = server.ThreadingHTTPServer(('127.0.0.1', 0), server.Handler)
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3)
        self.temp.cleanup()

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection(*self.httpd.server_address, timeout=3)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read().decode('utf-8'))
        finally:
            conn.close()

    def test_http_read_and_write_conversation_file_and_conflict(self):
        with mock.patch.object(file_viewer, 'resolve_task_roots', return_value=[self.proj]):
            status, body = self.request('GET', '/api/conversations/task-1/file?path=notes.md%23L2')
            self.assertEqual(status, 200)
            self.assertEqual(body['name'], 'notes.md')
            self.assertEqual(body['line_start'], 2)

            save_status, save_body = self.request(
                'POST',
                '/api/conversations/task-1/file',
                json.dumps({
                    'path': body['path'],
                    'content': '# Notes\nupdated\n',
                    'expectedSha256': body['sha256'],
                }).encode('utf-8'),
                {'Content-Type': 'application/json'},
            )
            self.assertEqual(save_status, 200)
            self.assertTrue(save_body['ok'])
            self.assertEqual((self.proj / 'notes.md').read_text(encoding='utf-8'), '# Notes\nupdated\n')

            conflict_status, conflict_body = self.request(
                'POST',
                '/api/files',
                json.dumps({
                    'path': body['path'],
                    'content': 'stale edit\n',
                    'expectedSha256': body['sha256'],
                    'taskId': 'task-1',
                }).encode('utf-8'),
                {'Content-Type': 'application/json'},
            )
            self.assertEqual(conflict_status, 409)
            self.assertTrue(conflict_body.get('conflict'))


if __name__ == '__main__':
    unittest.main()
