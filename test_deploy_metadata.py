"""Tests for tools/deploy_metadata.py — idempotency, gates, and audit trail."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import tools.deploy_metadata as metadata  # noqa: E402

COMMIT = '6c34335bd8a672820d4e0e68ba194663c5020b86'
BINARY = '2acd39e0797ae98d9627762284065ca4355b515c7f2c6f0a90b4cf06d98c1032'


def create_database(path: Path) -> None:
    connection = sqlite3.connect(path)
    connection.execute('''
        CREATE TABLE project_memories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id TEXT NOT NULL,
            category TEXT NOT NULL,
            key TEXT,
            content TEXT NOT NULL,
            source_task_id TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )''')
    connection.commit()
    connection.close()


def rows(path: Path) -> list[tuple]:
    connection = sqlite3.connect(path)
    try:
        return connection.execute(
            'SELECT id, project_id, category, key, content, source_task_id, updated_at '
            'FROM project_memories ORDER BY id').fetchall()
    finally:
        connection.close()


def health(ready=True, commit=COMMIT, binary=BINARY) -> dict:
    return {
        'status': 'ready' if ready else 'starting',
        'ready': ready,
        'database_ready': True,
        'queue_dispatcher_ready': True,
        'queue_depth': 0,
        'db_bytes': 637816832,
        'runtime': 'go',
        'domain_runtime': 'python',
        'release': {'commit': commit, 'binary_sha256': binary, 'dirty': False},
    }


class FakeDeployment:
    """A deploy root plus patched readers, so no live host state is touched."""

    def __init__(self, root: Path, state: dict | None = None):
        self.root = root
        self.state = state or {}

    def facts(self) -> dict:
        return {
            'commit': self.state.get('commit', COMMIT),
            'tree': '2ad4756a9531a5d380d1df4c00d4c468b0d78d12',
            'branch': 'main',
            'dirty': self.state.get('dirty', False),
        }

    def release(self) -> dict:
        commit = self.state.get('commit', COMMIT)
        return {
            'schema': 1,
            'built_at': '2026-10-23T17:19:05.331957+00:00',
            'source': {'commit': commit, 'tree': 'tree', 'branch': 'main',
                       'dirty': self.state.get('release_dirty', False)},
            'binary': {'sha256': BINARY, 'size': 11894951},
            'harness': {'sha256': 'f14173406ed982395e29100fd6f617d6e0c79a8d35dcae0663e0ff71da3b8f1f'},
            'toolchain': 'go version go1.27.3 linux/amd64',
        }

    def capabilities(self) -> dict:
        return {
            'available': True,
            'catalog': {'tools': 40, 'revision': '5bf462c38e336df7',
                        'categories': {'agent': 2, 'help': 5}},
            'features': {'help': True, 'guides': 8, 'examples': 7,
                         'conversations': True, 'orchestration': True,
                         'insights': True, 'file_access': True, 'shell_access': False},
            'scopes': ['hub:read', 'hub:write'],
            'documentation': {'valid': True, 'errors': [], 'updated': '2026-10-31',
                              'stale': [], 'coverage': '40/40 tools referenced'},
        }


class SyncTestCase(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        base = Path(self.temporary.name)
        self.root = base / 'deploy'
        self.root.mkdir()
        (self.root / 'docs/mcp/guides').mkdir(parents=True)
        (self.root / 'docs/mcp/examples').mkdir(parents=True)
        (self.root / 'docs/mcp/guides/overview.md').write_text('# overview\n')
        (self.root / 'docs/mcp/examples/discover-tools.md').write_text('# example\n')
        (self.root / 'AGENTS.md').write_text('# Agent Hub\n')
        (self.root / 'docs/mcp/README.md').write_text('# MCP guides\n')
        self.database = base / 'tasks.sqlite3'
        create_database(self.database)
        self.state = base / 'state'
        self.fake = FakeDeployment(self.root)
        patches = [
            mock.patch.object(metadata, 'git_facts', lambda root: self.fake.facts()),
            mock.patch.object(metadata, 'release_manifest', lambda root: self.fake.release()),
            mock.patch.object(metadata, 'unit_states',
                              lambda units: {'agent-hub.service': 'active',
                                             'agent-hub-mcp.service': 'active',
                                             'agent-hub-mcp-tunnel.service': 'active'}),
            mock.patch.object(metadata, 'probe_capabilities', lambda root: self.fake.capabilities()),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def config(self, apply: bool = True, ready: bool = True, commit: str = COMMIT,
               binary: str = BINARY) -> object:
        return metadata.build_parser().parse_args([
            '--deploy-root', str(self.root),
            '--database', str(self.database),
            '--state-dir', str(self.state),
            '--health-url', 'http://127.0.0.1:8787/api/health',
            '--source-task-id', 'task-test',
        ] + (['--apply'] if apply else []))

    def http(self, ready=True, commit=COMMIT, binary=BINARY):
        return lambda url, timeout=5.0: (200 if ready else 503, health(ready, commit, binary))

    def run_sync(self, *, apply=True, ready=True, commit=COMMIT, binary=BINARY,
                 http_json=None) -> dict:
        config = self.config(apply=apply)
        return metadata.sync(config, http_json or self.http(ready, commit, binary))

    def audit(self) -> list[dict]:
        path = self.state / 'deploy-metadata-audit.jsonl'
        if not path.is_file():
            return []
        return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


class CollectTests(SyncTestCase):
    def test_collect_reports_components_and_capabilities(self):
        facts = metadata.collect(self.root, 'http://health', (), http_json=self.http())
        self.assertEqual(facts['source']['commit'], COMMIT)
        self.assertEqual(facts['units']['agent-hub.service'], 'active')
        self.assertTrue(facts['capabilities']['available'])
        self.assertEqual(facts['health']['status'], 'ready')
        self.assertTrue(any(reference['path'] == 'AGENTS.md' and reference['present']
                            for reference in facts['documentation']))

    def test_collect_rejects_unready_health(self):
        with self.assertRaises(metadata.SyncError) as caught:
            metadata.collect(self.root, 'http://health', (), http_json=self.http(False))
        self.assertEqual(caught.exception.reason, 'health')


class HealthGateTests(SyncTestCase):
    def test_unready_health_aborts_without_writing(self):
        summary = self.run_sync(ready=False)
        self.assertEqual(summary['result'], 'aborted')
        self.assertEqual(summary['reason'], 'health')
        self.assertEqual(rows(self.database), [])

    def test_missing_release_binary_match_aborts(self):
        summary = self.run_sync(binary='0' * 64)
        self.assertEqual(summary['result'], 'aborted')
        self.assertEqual(summary['reason'], 'release-mismatch')
        self.assertEqual(rows(self.database), [])

    def test_aborted_apply_is_audited(self):
        self.run_sync(ready=False)
        entries = self.audit()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]['action'], 'aborted')
        self.assertEqual(entries[0]['reason'], 'health')
        self.assertEqual(entries[0]['source_task_id'], 'task-test')

    def test_missing_deploy_root_aborts(self):
        config = self.config()
        config.deploy_root = str(self.root / 'absent')
        summary = metadata.sync(config, self.http())
        self.assertEqual(summary['reason'], 'deploy-root')


class IdempotencyTests(SyncTestCase):
    def test_dry_run_does_not_write_or_audit(self):
        summary = self.run_sync(apply=False)
        self.assertEqual(summary['result'], 'created')
        self.assertEqual(rows(self.database), [])
        self.assertEqual(self.audit(), [])

    def test_first_apply_creates_then_repeat_is_unchanged(self):
        first = self.run_sync()
        self.assertEqual(first['result'], 'created')
        stored = rows(self.database)
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0][1], 'agent-hub')
        self.assertEqual(stored[0][2], 'checkpoint')
        self.assertEqual(stored[0][3], 'deployment-metadata')
        self.assertIn(COMMIT, stored[0][4])
        self.assertIn('40/40 tools referenced', stored[0][4])
        self.assertIn('docs/mcp/README.md: present', stored[0][4])

        second = self.run_sync()
        self.assertEqual(second['result'], 'unchanged')
        self.assertEqual(rows(self.database), stored)
        actions = [entry['action'] + ':' + entry['result'] for entry in self.audit()]
        self.assertEqual(actions, ['sync:created', 'sync:unchanged'])

    def test_changed_revision_updates_the_same_row(self):
        self.run_sync()
        original = rows(self.database)[0]
        new_commit = 'a' * 40
        self.fake.state['commit'] = new_commit
        summary = self.run_sync(commit=new_commit)
        self.assertEqual(summary['result'], 'updated')
        stored = rows(self.database)
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0][0], original[0])
        self.assertIn(new_commit, stored[0][4])
        self.assertNotIn(COMMIT, stored[0][4])

    def test_unrelated_memories_are_preserved(self):
        connection = sqlite3.connect(self.database)
        connection.execute(
            "INSERT INTO project_memories(project_id, category, key, content, source_task_id, "
            "created_at, updated_at) VALUES ('agent-hub', 'gotcha', 'other', 'keep me', NULL, "
            "'2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')")
        connection.execute(
            "INSERT INTO project_memories(project_id, category, key, content, source_task_id, "
            "created_at, updated_at) VALUES ('other-project', 'checkpoint', 'deployment-metadata', "
            "'foreign', NULL, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')")
        connection.commit()
        connection.close()

        self.run_sync()
        stored = rows(self.database)
        self.assertEqual(len(stored), 3)
        self.assertIn(('agent-hub', 'gotcha', 'other', 'keep me'),
                      [(row[1], row[2], row[3], row[4]) for row in stored])
        self.assertIn(('other-project', 'checkpoint', 'deployment-metadata', 'foreign'),
                      [(row[1], row[2], row[3], row[4]) for row in stored])

    def test_duplicate_key_rows_update_only_the_newest(self):
        connection = sqlite3.connect(self.database)
        for stamp in ('2026-01-01T00:00:00Z', '2026-02-01T00:00:00Z'):
            connection.execute(
                "INSERT INTO project_memories(project_id, category, key, content, source_task_id, "
                "created_at, updated_at) VALUES ('agent-hub', 'checkpoint', 'deployment-metadata', "
                "'old', NULL, ?, ?)", (stamp, stamp))
        connection.commit()
        connection.close()

        self.run_sync()
        stored = rows(self.database)
        self.assertEqual(len(stored), 2)
        self.assertEqual(stored[0][4], 'old')
        self.assertIn(COMMIT, stored[1][4])


class SafetyTests(SyncTestCase):
    def test_secret_is_refused_and_audited(self):
        self.fake.capabilities = lambda: {
            'available': False, 'reason': 'api_key=sk-live-abcdefghijklmnop'}
        summary = self.run_sync()
        self.assertEqual(summary['result'], 'aborted')
        self.assertEqual(summary['reason'], 'secret')
        self.assertEqual(rows(self.database), [])
        self.assertEqual(self.audit()[0]['reason'], 'secret')

    def test_rendered_content_is_deterministic(self):
        facts = {
            'source': self.fake.facts(),
            'release': self.fake.release(),
            'health': {'url': 'http://h', 'status': 'ready', 'database_ready': True,
                       'queue_dispatcher_ready': True, 'queue_depth': 0, 'db_bytes': 1,
                       'runtime': 'go', 'domain_runtime': 'python', 'release': {}},
            'units': {'agent-hub.service': 'active'},
            'capabilities': self.fake.capabilities(),
            'documentation': metadata.documentation_references(self.root),
        }
        self.assertEqual(metadata.render(facts), metadata.render(facts))
        self.assertNotIn('2026-10-31T', metadata.render(facts))

    def test_health_check_runs_before_database_access(self):
        with mock.patch.object(metadata, 'current_memory',
                               side_effect=AssertionError('database read before health')):
            summary = self.run_sync(ready=False)
        self.assertEqual(summary['reason'], 'health')

    def test_unreadable_release_manifest_aborts(self):
        with mock.patch.object(metadata, 'release_manifest',
                               side_effect=metadata.SyncError('bad', 'release')):
            summary = self.run_sync()
        self.assertEqual(summary['reason'], 'release')


if __name__ == '__main__':
    unittest.main()
