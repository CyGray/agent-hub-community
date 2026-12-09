"""Unit tests for cross-agent coordination, file claims, shared memory, and project radar."""

import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

# Ensure harness and hub are in sys.path
HARNESS_PATH = (Path(__file__).resolve().parent / "agent-harness")
sys.path.insert(0, str(HARNESS_PATH))

import harness
import server
import conversations


class CoordinationTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory(prefix="agent-hub-coord-test-")
        self.root = Path(self.temp_dir.name)
        self.db_path = self.root / "tasks.sqlite3"
        self.lock_dir = self.root / "locks"
        self.lock_dir.mkdir(parents=True, exist_ok=True)
        self.project_dir = self.root / "demo-repo"
        self.project_dir.mkdir(parents=True, exist_ok=True)

        self.patches = [
            mock.patch.object(harness, "DB_PATH", self.db_path),
            mock.patch.object(harness, "STATE_DIR", self.root),
            mock.patch.object(harness, "SESSION_LOCK_DIR", self.lock_dir),
            mock.patch.dict(os.environ, {"AGENT_HARNESS_DB": str(self.db_path)}),
        ]
        for p in self.patches:
            p.start()
        harness.init_db()

        # Register demo project
        with harness.db() as db:
            db.execute(
                "INSERT INTO projects(id, name, path, created_at) VALUES (?, ?, ?, ?)",
                ("demo-project", "Demo Project", str(self.project_dir), harness.now()),
            )

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.temp_dir.cleanup()

    def test_file_claims_and_conflict_detection(self):
        # Task 1 claims server.py
        claimed = harness.claim_files("demo-project", "task-1", ["server.py", "lib/auth.py"], intent="Refactoring auth")
        self.assertEqual(claimed, ["server.py", "lib/auth.py"])

        # Check active claims
        active = harness.get_active_claims("demo-project")
        self.assertEqual(len(active), 2)
        paths = [c["file_path"] for c in active]
        self.assertIn("server.py", paths)
        self.assertIn("lib/auth.py", paths)

        # Task 2 checks for conflicts on server.py
        conflicts = harness.check_claim_conflicts("demo-project", "task-2", ["server.py"])
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0]["file_path"], "server.py")
        self.assertEqual(conflicts[0]["task_id"], "task-1")
        self.assertEqual(conflicts[0]["intent"], "Refactoring auth")

        # Task 2 checks non-conflicting file
        no_conflicts = harness.check_claim_conflicts("demo-project", "task-2", ["components/header.tsx"])
        self.assertEqual(len(no_conflicts), 0)

        # Task 1 releases server.py only
        harness.release_claims("task-1", files=["server.py"])
        active_after = harness.get_active_claims("demo-project")
        self.assertEqual(len(active_after), 1)
        self.assertEqual(active_after[0]["file_path"], "lib/auth.py")

        # Now Task 2 checking server.py sees no conflict
        self.assertEqual(len(harness.check_claim_conflicts("demo-project", "task-2", ["server.py"])), 0)

        # Release all remaining claims for Task 1
        harness.release_claims("task-1")
        self.assertEqual(len(harness.get_active_claims("demo-project")), 0)

    def test_project_memory_lifecycle(self):
        # Add memories across categories
        m1 = harness.add_project_memory("demo-project", "gotcha", "Token expires in 60s", key="token-ttl")
        m2 = harness.add_project_memory("demo-project", "convention", "Use pytest for tests", key="testing")
        m3 = harness.add_project_memory("demo-project", "architecture", "SQLite WAL mode required", key="db-mode")

        self.assertEqual(m1["category"], "gotcha")
        self.assertEqual(m1["key"], "token-ttl")

        # List all
        all_memories = harness.list_project_memories("demo-project")
        self.assertEqual(len(all_memories), 3)

        # Filter by category
        gotchas = harness.list_project_memories("demo-project", category="gotcha")
        self.assertEqual(len(gotchas), 1)
        self.assertEqual(gotchas[0]["key"], "token-ttl")

        # Search memories
        results = harness.search_project_memories("demo-project", "WAL")
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["key"], "db-mode")

    def test_project_radar_ambient_formatting(self):
        # Setup: add sibling task in running state
        task1 = {
            "id": "task-sibling-1",
            "project_id": "demo-project",
            "project_path": str(self.project_dir),
            "agent": "codex",
            "prompt": "Fix database migration lockup",
            "created_at": harness.now(),
            "status": "running",
            "log_path": str(self.root / "task1.log"),
            "read_only": 0,
            "permission_mode": "yolo",
        }
        with harness.db() as db:
            db.execute(
                """
                INSERT INTO tasks(id, project_id, project_path, agent, prompt, created_at, status, log_path, read_only, permission_mode)
                VALUES (:id, :project_id, :project_path, :agent, :prompt, :created_at, :status, :log_path, :read_only, :permission_mode)
                """,
                task1,
            )

        # Claim file for task 1
        harness.claim_files("demo-project", "task-sibling-1", ["migrations/001.sql"])

        # Add a gotcha memory
        harness.add_project_memory("demo-project", "gotcha", "Do not run DDL in parallel", key="ddl-lock")

        # Query radar from perspective of task-2
        radar_text = harness.project_radar("demo-project", current_task_id="task-sibling-2")
        self.assertIn("<PROJECT_RADAR>", radar_text)
        self.assertIn("task-sibling-1 [codex]", radar_text)
        self.assertIn("migrations/001.sql", radar_text)
        self.assertIn("Do not run DDL in parallel", radar_text)
        self.assertIn("</PROJECT_RADAR>", radar_text)

        # When command_for builds command, it should prepend the radar
        task2 = {
            "id": "task-sibling-2",
            "project_id": "demo-project",
            "project_path": str(self.project_dir),
            "agent": "agy",
            "prompt": "Create new endpoint",
            "read_only": 0,
            "permission_mode": "accept-edits",
        }
        with mock.patch.object(harness, "agent_executable", return_value="/usr/bin/agy"):
            cmd = harness.command_for(task2, "Create new endpoint", resume=False)

        # agy uses --print=<prompt>
        print_arg = [arg for arg in cmd if arg.startswith("--print=")][0]
        self.assertIn("<PROJECT_RADAR>", print_arg)
        self.assertIn("Create new endpoint", print_arg)

    def test_worktree_turn_lock_serialization(self):
        # Multiple acquires on different directories succeed independently
        dir_a = self.root / "dir_a"
        dir_b = self.root / "dir_b"
        dir_a.mkdir()
        dir_b.mkdir()

        with harness.worktree_lock(dir_a, timeout=1):
            # Concurrent acquire on same directory times out
            with self.assertRaises(ValueError) as ctx:
                with harness.worktree_lock(dir_a, timeout=0.1):
                    pass
            self.assertIn("actively running another agent turn", str(ctx.exception))

            # Acquire on different directory succeeds concurrently
            with harness.worktree_lock(dir_b, timeout=1):
                pass

    def test_prepare_direct_branch_fails_fast_when_worktree_lock_held(self):
        repo_dir = self.root / "direct-repo"
        repo_dir.mkdir()
        subprocess.run(["git", "-C", str(repo_dir), "init", "-q"], check=True)
        project = {"id": "direct-proj", "name": "Direct Proj", "path": str(repo_dir), "default_branch": "main"}

        with harness.worktree_lock(repo_dir, timeout=1):
            t0 = time.monotonic()
            with self.assertRaises(ValueError) as ctx:
                harness.prepare_direct_branch_workspace(project, "default", "main")
            elapsed = time.monotonic() - t0

        self.assertLess(elapsed, 5.0)
        self.assertIn("actively running another agent turn", str(ctx.exception))
        self.assertIn("New worktree", str(ctx.exception))


class CoordinationAPITests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory(prefix="agent-hub-api-coord-")
        self.root = Path(self.temp_dir.name)
        self.db_path = self.root / "tasks.sqlite3"
        self.lock_dir = self.root / "locks"
        self.lock_dir.mkdir(parents=True, exist_ok=True)
        self.project_dir = self.root / "demo-repo"
        self.project_dir.mkdir(parents=True, exist_ok=True)

        self.patches = [
            mock.patch.object(harness, "DB_PATH", self.db_path),
            mock.patch.object(harness, "STATE_DIR", self.root),
            mock.patch.object(harness, "SESSION_LOCK_DIR", self.lock_dir),
            mock.patch.dict(os.environ, {"AGENT_HARNESS_DB": str(self.db_path)}),
        ]
        for p in self.patches:
            p.start()
        harness.init_db()

        # Register demo project and task
        with harness.db() as db:
            db.execute(
                "INSERT INTO projects(id, name, path, created_at) VALUES (?, ?, ?, ?)",
                ("demo-project", "Demo Project", str(self.project_dir), harness.now()),
            )
            db.execute(
                """
                INSERT INTO tasks(id, project_id, project_path, agent, prompt, created_at, status, log_path, read_only, permission_mode)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                ("task-123", "demo-project", str(self.project_dir), "codex", "Test prompt", harness.now(), "running", str(self.root / "t.log"), 0, "yolo"),
            )

        import http.client
        import threading
        self.http_client = http.client
        self.httpd = server.ThreadingHTTPServer(('127.0.0.1', 0), server.Handler)
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3)
        for p in reversed(self.patches):
            p.stop()
        self.temp_dir.cleanup()

    def request(self, method, path, body=None):
        import json
        headers = {'Content-Type': 'application/json'}
        payload = json.dumps(body).encode('utf-8') if body is not None else None
        connection = self.http_client.HTTPConnection(*self.httpd.server_address, timeout=3)
        try:
            connection.request(method, path, body=payload, headers=headers)
            response = connection.getresponse()
            data = response.read()
            parsed = json.loads(data.decode('utf-8')) if data else None
            return response.status, parsed
        finally:
            connection.close()

    def test_memories_api(self):
        # Post new memory
        status, res = self.request('POST', '/api/projects/demo-project/memories', {
            'category': 'gotcha',
            'content': 'Test memory via API',
            'key': 'api-test',
        })
        self.assertEqual(status, 201)
        self.assertEqual(res['category'], 'gotcha')
        self.assertEqual(res['key'], 'api-test')

        # Get memories
        status, list_res = self.request('GET', '/api/projects/demo-project/memories')
        self.assertEqual(status, 200)
        self.assertEqual(len(list_res), 1)
        self.assertEqual(list_res[0]['key'], 'api-test')

    def test_claims_api(self):
        # Post claim for task-123
        status, res = self.request('POST', '/api/tasks/task-123/claims', {
            'files': ['server.py', 'routes.ts'],
            'intent': 'API claim test',
        })
        self.assertEqual(status, 200)
        self.assertEqual(res['claimed'], ['server.py', 'routes.ts'])

        # Get active claims for project
        status, claims_res = self.request('GET', '/api/projects/demo-project/claims')
        self.assertEqual(status, 200)
        self.assertEqual(len(claims_res), 2)

        # Release one file
        status, rel_res = self.request('POST', '/api/tasks/task-123/claims/release', {
            'files': ['server.py'],
        })
        self.assertEqual(status, 200)
        self.assertEqual(rel_res['released'], 1)

        # Radar endpoint includes remaining claim
        status, radar_res = self.request('GET', '/api/projects/demo-project/radar')
        self.assertEqual(status, 200)
        self.assertEqual(len(radar_res['claims']), 1)
        self.assertEqual(radar_res['claims'][0]['file_path'], 'routes.ts')


if __name__ == "__main__":
    unittest.main()
