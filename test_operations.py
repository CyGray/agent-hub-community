from pathlib import Path
import json
import os
import sqlite3
import subprocess
import tempfile
import unittest

from tools import backup, release


class OperationsTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='hub-operations-')
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.database = self.root / 'source.sqlite3'
        self.connection = sqlite3.connect(self.database)
        self.addCleanup(self.connection.close)
        self.connection.execute('PRAGMA journal_mode=WAL')
        self.connection.execute('CREATE TABLE messages(text)')
        self.connection.execute("INSERT INTO messages VALUES ('keep this conversation')")
        self.connection.commit()
        self.state = self.root / 'state'
        self.state.mkdir()
        (self.state / 'push-key.pem').write_text('private fixture')
        (self.state / 'external-link').symlink_to(self.database)

    def create_backup(self):
        return backup.backup(self.database, [self.state], self.root / 'backups')

    def test_online_backup_preserves_wal_rows_and_private_state_and_rehearses(self):
        result = self.create_backup()
        metadata = backup.verify(result)
        self.assertNotIn('state-0/external-link', metadata['files'])
        self.assertEqual((result / 'state-0/push-key.pem').stat().st_mode & 0o777, 0o600)
        restored = backup.rehearse(result, self.root / 'restored')
        with sqlite3.connect(restored / 'tasks.sqlite3') as database:
            self.assertEqual(database.execute('SELECT text FROM messages').fetchall(), [('keep this conversation',)])
        self.assertEqual((restored / 'state-0/push-key.pem').read_text(), 'private fixture')
        self.assertEqual(self.connection.execute('SELECT COUNT(*) FROM messages').fetchone()[0], 1)

    def test_rehearsal_never_overwrites_an_existing_destination(self):
        result = self.create_backup()
        destination = self.root / 'existing'
        destination.mkdir()
        (destination / 'keep').write_text('untouched')
        with self.assertRaises(FileExistsError):
            backup.rehearse(result, destination)
        self.assertEqual((destination / 'keep').read_text(), 'untouched')

    def test_tampering_and_manifest_path_escape_are_rejected(self):
        result = self.create_backup()
        (result / 'state-0/push-key.pem').write_text('changed')
        with self.assertRaises(ValueError):
            backup.verify(result)
        metadata = json.loads((result / 'manifest.json').read_text())
        metadata['files'] = {'tasks.sqlite3': metadata['files']['tasks.sqlite3'], '../outside': 'untrusted'}
        (result / 'manifest.json').write_text(json.dumps(metadata))
        with self.assertRaisesRegex(ValueError, 'path'):
            backup.verify(result)

    def test_backup_cannot_recursively_copy_its_destination(self):
        with self.assertRaisesRegex(ValueError, 'outside'):
            backup.backup(self.database, [self.state], self.state / 'backups')

    def test_retention_only_removes_our_backups_of_the_same_database(self):
        first = self.create_backup()
        unrelated = first.parent / 'backup-user-notes'
        unrelated.mkdir()
        (unrelated / 'keep').write_text('keep')
        second = backup.backup(self.database, [self.state], first.parent, keep=1)
        self.assertFalse(first.exists())
        self.assertTrue(second.exists())
        self.assertTrue((unrelated / 'keep').exists())

    def test_release_records_binary_harness_and_clean_source(self):
        repo = self.root / 'repo'
        subprocess.run(['git', 'init', '-q', str(repo)], check=True)
        binary = repo / 'app'
        binary.write_bytes(b'fixture executable')
        environment = os.environ | {'GIT_AUTHOR_NAME': 'Test', 'GIT_AUTHOR_EMAIL': 'test@example.invalid', 'GIT_COMMITTER_NAME': 'Test', 'GIT_COMMITTER_EMAIL': 'test@example.invalid'}
        subprocess.run(['git', '-C', str(repo), 'add', 'app'], check=True)
        subprocess.run(['git', '-C', str(repo), 'commit', '-qm', 'fixture'], check=True, env=environment)
        toolchain = self.root / 'go'
        toolchain.write_text('#!/bin/sh\necho go version fixture\n')
        toolchain.chmod(0o700)
        result = release.manifest(repo, binary, self.state / 'push-key.pem', str(toolchain))
        self.assertFalse(result['source']['dirty'])
        self.assertEqual(result['binary']['sha256'], release.sha256(binary))
        self.assertEqual(result['toolchain'], 'go version fixture')
        binary.write_bytes(b'changed')
        self.assertTrue(release.manifest(repo, binary, self.state / 'push-key.pem', str(toolchain))['source']['dirty'])


if __name__ == '__main__':
    unittest.main()
