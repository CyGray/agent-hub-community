"""Unit and HTTP tests for New Conversation per-project branch selector and workspace prep."""
import http.client
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

HARNESS_ROOT = (Path(__file__).resolve().parent / "agent-harness")
if str(HARNESS_ROOT) not in sys.path:
    sys.path.insert(0, str(HARNESS_ROOT))

import harness  # noqa: E402
import conversations  # noqa: E402
import server  # noqa: E402


def _git(cwd: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Hub Test",
        "GIT_AUTHOR_EMAIL": "hub-test@example.com",
        "GIT_COMMITTER_NAME": "Hub Test",
        "GIT_COMMITTER_EMAIL": "hub-test@example.com",
        "GIT_TERMINAL_PROMPT": "0",
    }
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )
    return proc.stdout.strip()


class BranchSelectorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="agent-hub-branch-tests-")
        root = Path(self.temp.name)
        self.root = root
        self.origin = root / "origin.git"
        self.repo = root / "project"
        self.non_git = root / "plain-dir"
        self.worktrees = root / "worktrees"
        self.linked_wt = root / "linked-wt"
        self.state = root / "state"
        self.logs = root / "logs"
        self.locks = root / "locks"
        self.non_git.mkdir()

        subprocess.run(["git", "init", "--bare", str(self.origin)], check=True, capture_output=True)
        subprocess.run(["git", "init", "-b", "main", str(self.repo)], check=True, capture_output=True)
        (self.repo / "README.md").write_text("base\n", encoding="utf-8")
        _git(self.repo, "add", "README.md")
        _git(self.repo, "commit", "-m", "initial")
        _git(self.repo, "remote", "add", "origin", str(self.origin))
        _git(self.repo, "push", "-u", "origin", "main")
        _git(self.origin, "symbolic-ref", "HEAD", "refs/heads/main")

        _git(self.repo, "checkout", "-b", "dev")
        (self.repo / "dev.txt").write_text("dev\n", encoding="utf-8")
        _git(self.repo, "add", "dev.txt")
        _git(self.repo, "commit", "-m", "dev commit")
        _git(self.repo, "push", "-u", "origin", "dev")

        _git(self.repo, "checkout", "-b", "feat/ui")
        (self.repo / "ui.txt").write_text("ui\n", encoding="utf-8")
        _git(self.repo, "add", "ui.txt")
        _git(self.repo, "commit", "-m", "ui commit")

        _git(self.repo, "checkout", "-b", "remote-only")
        (self.repo / "remote.txt").write_text("remote\n", encoding="utf-8")
        _git(self.repo, "add", "remote.txt")
        _git(self.repo, "commit", "-m", "remote commit")
        _git(self.repo, "push", "origin", "remote-only")

        _git(self.repo, "checkout", "main")
        _git(self.repo, "branch", "-D", "remote-only")
        _git(self.repo, "branch", "agent/codex/task-12345678")
        _git(self.repo, "worktree", "add", "-b", "wt-branch", str(self.linked_wt), "main")
        _git(self.repo, "remote", "set-head", "origin", "main")

        self.patchers = [
            mock.patch.object(harness, "DB_PATH", self.state / "tasks.sqlite3"),
            mock.patch.object(harness.worktree_lifecycle, "DB_PATH", self.state / "tasks.sqlite3"),
            mock.patch.object(harness.worktree_lifecycle, "WORKTREE_ROOT", self.worktrees),
            mock.patch.object(harness, "STATE_DIR", self.state),
            mock.patch.object(harness, "LOG_DIR", self.logs),
            mock.patch.object(harness, "WORKTREE_ROOT", self.worktrees),
            mock.patch.object(harness, "PROJECTS_CONFIG_PATH", root / "projects.json"),
            mock.patch.object(harness, "DEV_PROJECTS", {}),
            mock.patch.object(harness, "SESSION_LOCK_DIR", self.locks),
            mock.patch.object(harness, "CODEX_CONFIG_PATH", self.state / "codex-config.toml"),
            mock.patch.object(harness, "validate_agent"),
            mock.patch.object(conversations, "SCX_DIR", root / "scx"),
            mock.patch.object(conversations, "SAGY_DIR", root / "sagy"),
            mock.patch.object(conversations, "SAG_DIR", root / "sag"),
            mock.patch.object(conversations, "SCMD_DIR", root / "scmd"),
            mock.patch.object(conversations, "SCC_DIR", root / "scc"),
            mock.patch.object(conversations, "SCLAUDE_DIR", root / "sclaude"),
            mock.patch.object(conversations, "CLAUDE_PROJECTS_DIR", root / "claude-projects"),
            mock.patch.object(conversations, "NATIVE_DIR", root / "native"),
            mock.patch.object(conversations, "NATIVE_INDEX", root / "native" / "session_index.jsonl"),
            mock.patch.object(conversations.session_namer, "enabled", return_value=False),
        ]
        self.addCleanup(self.temp.cleanup)
        for patcher in self.patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

        harness.init_db()
        conversations.init()
        with harness.db() as db:
            db.execute(
                "INSERT INTO projects(id, name, path, default_branch, created_at) VALUES (?, ?, ?, ?, ?)",
                ("demo", "Demo", str(self.repo), "dev", harness.now()),
            )
            db.execute(
                "INSERT INTO projects(id, name, path, default_branch, created_at) VALUES (?, ?, ?, ?, ?)",
                ("plain", "Plain", str(self.non_git), None, harness.now()),
            )

    def test_list_project_branches_and_non_git(self):
        info = conversations.project_branches("demo")
        self.assertTrue(info["is_git"])
        self.assertEqual(info["default_branch"], "main")
        self.assertEqual(info["current_branch"], "main")
        self.assertEqual(info["preference"], {"mode": "worktree", "custom_branch": None})

        names = [entry["name"] for entry in info["branches"]]
        self.assertIn("dev", names)
        self.assertIn("feat/ui", names)
        self.assertIn("remote-only", names)
        self.assertIn("wt-branch", names)
        self.assertIn("main", names)
        self.assertIn("agent/codex/task-12345678", names)
        self.assertLess(names.index("dev"), names.index("main"))
        self.assertLess(names.index("main"), names.index("agent/codex/task-12345678"))

        by_name = {entry["name"]: entry for entry in info["branches"]}
        self.assertFalse(by_name["remote-only"]["local"])
        self.assertTrue(by_name["remote-only"]["remote"])
        self.assertEqual(by_name["wt-branch"]["checked_out_at"], str(self.linked_wt.resolve()))
        self.assertTrue(by_name["agent/codex/task-12345678"]["generated"])

        plain_info = conversations.project_branches("plain")
        self.assertEqual(
            plain_info,
            {
                "project_id": "plain",
                "is_git": False,
                "default_branch": None,
                "current_branch": None,
                "branches": [],
                "preference": {"mode": "worktree", "custom_branch": None},
            },
        )

    def test_branch_preference_persistence_and_validation(self):
        self.assertEqual(
            conversations.get_project_branch_preference("demo"),
            {"mode": "worktree", "custom_branch": None},
        )
        saved = conversations.set_project_branch_preference("demo", {"mode": "custom", "customBranch": "dev"})
        self.assertEqual(saved["mode"], "custom")
        self.assertEqual(saved["custom_branch"], "dev")

        # Switching active slot to worktree or default preserves custom_branch.
        wt_pref = conversations.set_project_branch_preference("demo", {"mode": "worktree"})
        self.assertEqual(wt_pref["mode"], "worktree")
        self.assertEqual(wt_pref["custom_branch"], "dev")

        def_pref = conversations.set_project_branch_preference("demo", {"mode": "default"})
        self.assertEqual(def_pref["mode"], "default")
        self.assertEqual(def_pref["custom_branch"], "dev")

        # Listing carries branch_preference from SQLite without touching git.
        listing_projects = {p["id"]: p for p in conversations.listing()["projects"]}
        self.assertEqual(
            listing_projects["demo"]["branch_preference"],
            {"mode": "default", "custom_branch": "dev"},
        )

        # Clearing custom_branch resets mode to worktree if active.
        conversations.set_project_branch_preference("demo", {"mode": "custom"})
        cleared = conversations.set_project_branch_preference("demo", {"mode": "worktree", "customBranch": None})
        self.assertEqual(cleared["mode"], "worktree")
        self.assertIsNone(cleared["custom_branch"])

        # Clearing custom_branch via empty string or None resets mode to worktree if active.
        conversations.set_project_branch_preference("demo", {"mode": "custom", "customBranch": "dev"})
        cleared_empty = conversations.set_project_branch_preference("demo", {"mode": "custom", "customBranch": ""})
        self.assertEqual(cleared_empty["mode"], "worktree")
        self.assertIsNone(cleared_empty["custom_branch"])

        for bad in ("../escape", "-leading-dash", "has space", "refs/heads/main", "a..b"):
            with self.assertRaises(ValueError):
                conversations.set_project_branch_preference("demo", {"mode": "custom", "customBranch": bad})
        with self.assertRaises(ValueError):
            conversations.set_project_branch_preference("demo", {"mode": "custom"})
        with self.assertRaises(ValueError):
            conversations.set_project_branch_preference("external", {"mode": "worktree"})

    def test_create_task_branch_modes(self):
        with mock.patch.object(harness, "start_process"):
            # Legacy caller without branch_mode creates no worktree.
            legacy = harness.create_task("demo", "codex", "legacy", read_only=False)
            self.assertIsNone(legacy["worktree"])
            self.assertIsNone(legacy["branch"])
            harness.update_task(legacy["id"], status="finished")

            # Explicit worktree mode creates a new worktree even when read_only=True.
            wt_task = harness.create_task("demo", "codex", "isolated", read_only=True, branch_mode="worktree")
            self.assertIsNotNone(wt_task["worktree"])
            self.assertTrue(Path(wt_task["worktree"]).is_dir())
            self.assertTrue((wt_task["branch"] or "").startswith("agent/codex/task-"))

            # Default mode when already on main works directly even with dirty tracked file.
            (self.repo / "README.md").write_text("dirty\n", encoding="utf-8")
            def_task = harness.create_task("demo", "codex", "on default", read_only=False, branch_mode="default")
            self.assertIsNone(def_task["worktree"])
            self.assertEqual(def_task["branch"], "main")
            self.assertEqual(harness.task_cwd(def_task), self.repo.resolve())
            harness.update_task(def_task["id"], status="finished")

            # Dirty tree refuses switching to another branch without inserting a task row.
            count_before = len(harness.list_tasks())
            with self.assertRaisesRegex(ValueError, "uncommitted changes"):
                harness.create_task("demo", "codex", "switch dirty", read_only=False, branch_mode="custom", branch="dev")
            self.assertEqual(len(harness.list_tasks()), count_before)

            # Clean tree switches to dev cleanly.
            _git(self.repo, "checkout", "--", "README.md")
            dev_task = harness.create_task("demo", "codex", "on dev", read_only=False, branch_mode="custom", branch="dev")
            self.assertIsNone(dev_task["worktree"])
            self.assertEqual(dev_task["branch"], "dev")
            self.assertEqual(_git(self.repo, "branch", "--show-current"), "dev")

            # Active task running directly in main workspace blocks switching main checkout.
            harness.update_task(dev_task["id"], status="running")
            with self.assertRaisesRegex(ValueError, "another conversation is active"):
                harness.create_task("demo", "codex", "switch while running", read_only=False, branch_mode="default")
            harness.update_task(dev_task["id"], status="finished")

            # Linked worktree branch reuses existing worktree without creating or registering a new one.
            reg_patch = mock.patch.object(harness.worktree_lifecycle, "register_worktree") if harness.worktree_lifecycle else mock.MagicMock()
            with reg_patch as mock_reg:
                reused = harness.create_task("demo", "codex", "reuse wt", read_only=False, branch_mode="custom", branch="wt-branch")
            if harness.worktree_lifecycle:
                mock_reg.assert_not_called()
            self.assertEqual(reused["worktree"], str(self.linked_wt.resolve()))
            self.assertEqual(reused["branch"], "wt-branch")

            # Remote-only branch creates local tracking checkout.
            remote_task = harness.create_task("demo", "codex", "remote branch", read_only=False, branch_mode="custom", branch="remote-only")
            self.assertIsNone(remote_task["worktree"])
            self.assertEqual(remote_task["branch"], "remote-only")
            self.assertEqual(_git(self.repo, "branch", "--show-current"), "remote-only")

    def test_http_routes_and_dirty_create_cleanup(self):
        httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        httpd.daemon_threads = True
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (httpd.shutdown(), httpd.server_close(), thread.join(timeout=3)))

        def req(method, path, payload=None):
            conn = http.client.HTTPConnection(*httpd.server_address, timeout=5)
            try:
                headers = {"Content-Type": "application/json"} if payload is not None else {}
                body = json.dumps(payload).encode() if payload is not None else None
                conn.request(method, path, body=body, headers=headers)
                resp = conn.getresponse()
                return resp.status, json.loads(resp.read().decode("utf-8"))
            finally:
                conn.close()

        status, branches_payload = req("GET", "/api/projects/demo/branches")
        self.assertEqual(status, 200)
        self.assertEqual(branches_payload["default_branch"], "main")

        status, pref_payload = req("POST", "/api/projects/demo/branch-preference", {"mode": "custom", "customBranch": "dev"})
        self.assertEqual(status, 200)
        self.assertEqual(pref_payload["custom_branch"], "dev")

        status, projects_payload = req("GET", "/api/projects")
        self.assertEqual(status, 200)
        demo_project = next(p for p in projects_payload if p["id"] == "demo")
        self.assertEqual(demo_project["branch_preference"], {"mode": "custom", "custom_branch": "dev"})

        status, bad_pref = req("POST", "/api/projects/demo/branch-preference", {"mode": "custom", "customBranch": "../bad"})
        self.assertEqual(status, 400)
        self.assertIn("Invalid branch name", bad_pref["error"])

        # Dirty working tree rejects create cleanly with 400 and leaves no dangling request row.
        (self.repo / "README.md").write_text("dirty\n", encoding="utf-8")
        with mock.patch.object(harness, "start_process"):
            status, err_payload = req(
                "POST",
                "/api/conversations",
                {
                    "projectId": "demo",
                    "agent": "codex",
                    "prompt": "work on dev",
                    "readOnly": False,
                    "permissionMode": "yolo",
                    "branchMode": "custom",
                    "branch": "dev",
                    "requestId": "req-branch-dirty-1",
                },
            )
            self.assertEqual(status, 400)
            self.assertIn("uncommitted changes", err_payload["error"])
            self.assertIsNone(conversations.request_row("req-branch-dirty-1"))

            _git(self.repo, "checkout", "--", "README.md")
            status, created = req(
                "POST",
                "/api/conversations",
                {
                    "projectId": "demo",
                    "agent": "codex",
                    "prompt": "work on dev cleanly",
                    "readOnly": False,
                    "permissionMode": "yolo",
                    "branchMode": "custom",
                    "branch": "dev",
                    "requestId": "req-branch-dirty-1",
                },
            )
            self.assertEqual(status, 201)
            self.assertEqual(created["branch"], "dev")
            self.assertIsNone(created["worktree"])


if __name__ == "__main__":
    unittest.main()
