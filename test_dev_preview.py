from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
import uuid
from contextlib import contextmanager
from pathlib import Path
from unittest import mock
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parent / "agent-harness"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import conversations
import harness
import server


class DevPreviewTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="agent-hub-dev-tests-")
        self.root = Path(self.temp.name)
        self.project = self.root / "project"
        self.project.mkdir()
        paths = {
            "state": self.root / "state",
            "logs": self.root / "logs",
            "worktrees": self.root / "worktrees",
            "locks": self.root / "locks",
            "scx": self.root / "scx",
            "sagy": self.root / "sagy",
            "sag": self.root / "sag",
            "scmd": self.root / "scmd",
            "scc": self.root / "scc",
            "native": self.root / "native",
        }
        self.paths = paths
        patchers = [
            mock.patch.object(harness, "DB_PATH", paths["state"] / "tasks.sqlite3"),
            mock.patch.object(harness, "STATE_DIR", paths["state"]),
            mock.patch.object(harness, "LOG_DIR", paths["logs"]),
            mock.patch.object(harness, "WORKTREE_ROOT", paths["worktrees"]),
            mock.patch.object(harness, "example-project_PATH", self.root / "example-project-portal"),
            mock.patch.object(harness, "example-project_PRODUCTIONS_PATH", self.root / "example-project-productions"),
            mock.patch.object(harness, "SESSION_LOCK_DIR", paths["locks"]),
            mock.patch.object(conversations, "SCX_DIR", paths["scx"]),
            mock.patch.object(conversations, "SAGY_DIR", paths["sagy"]),
            mock.patch.object(conversations, "SAG_DIR", paths["sag"]),
            mock.patch.object(conversations, "SCMD_DIR", paths["scmd"]),
            mock.patch.object(conversations, "SCC_DIR", paths["scc"]),
            mock.patch.object(conversations, "NATIVE_DIR", paths["native"]),
            mock.patch.object(conversations, "NATIVE_INDEX", paths["native"] / "session_index.jsonl"),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        harness.init_db()
        conversations.init()
        with harness.db() as db:
            db.execute(
                "INSERT INTO projects(id,name,path,default_branch,created_at) VALUES (?,?,?,?,?)",
                ("test-project", "Test project", str(self.project), "main", harness.now()),
            )

    def tearDown(self):
        self.temp.cleanup()

    def seed_task(self):
        task_id = "task-" + uuid.uuid4().hex[:8]
        created_at = harness.now()
        with harness.db() as db:
            db.execute(
                """INSERT INTO tasks
                   (id,project_id,project_path,agent,prompt,created_at,status,log_path,read_only,permission_mode)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (task_id, "test-project", str(self.project), "codex", "Preview task", created_at,
                 "finished", str(self.paths["logs"] / (task_id + ".log")), 1, "read-only"),
            )
        return task_id

    @contextmanager
    def running_server(self):
        instance = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        thread = threading.Thread(target=instance.serve_forever, daemon=True)
        thread.start()
        try:
            yield "http://127.0.0.1:" + str(instance.server_address[1])
        finally:
            instance.shutdown()
            instance.server_close()
            thread.join(timeout=2)

    @staticmethod
    def request(base_url, path, method="GET", body=None):
        payload = None if body is None else json.dumps(body).encode()
        request = Request(base_url + path, data=payload, method=method)
        if payload is not None:
            request.add_header("Content-Type", "application/json")
        with urlopen(request, timeout=3) as response:
            return response.status, json.loads(response.read())

    def test_dev_command_uses_nvm_and_localhost(self):
        command = harness.dev_command({"runtime": "nvm", "command": "npm run dev", "port": 3199})
        self.assertEqual(command[:2], ["/bin/bash", "-lc"])
        self.assertIn('export NVM_DIR=', command[2])
        self.assertIn('. "$NVM_DIR/nvm.sh"', command[2])
        self.assertIn("nvm use --silent", command[2])
        self.assertIn("npm run dev -- --hostname 127.0.0.1 --port", command[2])

    def test_tmux_adoption_requires_listener_ancestry(self):
        panes = [
            {"cwd": str(self.project), "pid": 90, "command": "node", "target": "%1"},
            {"cwd": str(self.project), "pid": 10, "command": "bash", "target": "%2"},
        ]
        with mock.patch.object(harness, "port_available", return_value=False), \
             mock.patch.object(harness, "tmux_panes", return_value=panes), \
             mock.patch.object(harness.subprocess, "run", return_value=mock.Mock(returncode=0, stdout='users:(("node",pid=20,fd=4))')), \
             mock.patch.object(Path, "read_text", side_effect=['20 (node) S 10', '10 (bash) S 1']):
            self.assertEqual(harness.tmux_dev_process(self.project, 3199)["target"], "%2")
        command = harness.tmux_dev_start_command({"runtime": "nvm", "command": "npm run dev", "port": 3199})
        self.assertTrue(command.startswith('env AGENT_DEV_PORT=3199 /bin/bash -lc '))

    def test_run_dev_streams_raw_stdout_and_stderr(self):
        dev_id = "dev-stream-test"
        log_path = self.paths["logs"] / (dev_id + ".log")
        with harness.db() as db:
            db.execute(
                """INSERT INTO dev_sessions
                   (id,project_id,project_path,cwd,command,runtime,port,preview_port,created_at,status,log_path)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (dev_id, "test-project", str(self.project), str(self.project), "npm run dev", "nvm",
                 3199, 8499, harness.now(), "launching", str(log_path)),
            )
        with mock.patch.object(
            harness,
            "dev_command",
            return_value=["/bin/bash", "-lc", "printf 'raw stdout\\n'; printf 'raw stderr\\n' >&2"],
        ):
            self.assertEqual(harness.run_dev(dev_id), 0)
        events = harness.dev_events_since(dev_id, 0, 100)
        self.assertEqual(
            [(event["stream"], event["text"]) for event in events if event["stream"] in {"stdout", "stderr"}],
            [("stdout", "raw stdout"), ("stderr", "raw stderr")],
        )
        self.assertEqual(harness.dev_row(dev_id)["status"], "finished")

    def test_dev_start_targets_worktree_and_deduplicates(self):
        worktree = self.root / "worktree"
        worktree.mkdir()
        task_id = self.seed_task()
        with harness.db() as db:
            db.execute("UPDATE tasks SET worktree=? WHERE id=?", (str(worktree), task_id))
        config = {"command": "npm run dev", "runtime": "nvm", "port": 3199, "preview_port": 8499}
        with mock.patch.object(harness, "DEV_PROJECTS", {"test-project": config}), \
             mock.patch.object(harness, "port_available", return_value=True), \
             mock.patch.object(harness, "configure_dev_preview"), \
             mock.patch.object(harness, "launch_dev_unit", return_value="agent-hub-dev-stream.service") as launch, \
             mock.patch.object(harness, "record_dev_worker_pid"), \
             mock.patch.object(harness, "worker_unit_status", return_value={"active_state": "active", "main_pid": 1234}):
            first = harness.start_dev(task_id)
            second = harness.start_dev(task_id)
        self.assertEqual(first["cwd"], str(worktree))
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(launch.call_count, 1)
        with harness.db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM dev_sessions WHERE cwd=?", (str(worktree),)).fetchone()[0], 1)

    def test_private_preview_uses_tailscale_serve_only(self):
        result = mock.Mock(returncode=0, stdout="", stderr="")
        with mock.patch.object(harness.shutil, "which", return_value="/usr/bin/tailscale"), \
             mock.patch.object(harness.subprocess, "run", return_value=result) as run:
            harness.configure_dev_preview({"port": 3199, "preview_port": 8499})
        command = run.call_args.args[0]
        self.assertIn("serve", command)
        self.assertIn("--bg", command)
        self.assertIn("--https=8499", command)
        self.assertIn("http://127.0.0.1:3199", command)
        self.assertNotIn("funnel", command)

    def test_codex_native_and_explicit_tiers_are_preserved(self):
        config = {"model_reasoning_effort": "medium", "service_tier": "priority"}
        with mock.patch.object(harness, "agent_executable", return_value="/usr/bin/codex"), \
             mock.patch.object(harness, "start_process"), \
             mock.patch.object(harness, "codex_config_value", side_effect=config.get):
            task = harness.create_task("test-project", "codex", "Use the native tier")
            explicit = harness.create_task("test-project", "codex", "Use explicit priority", service_tier="priority")
            standard = harness.create_task("test-project", "codex", "Use explicit standard", service_tier="default")
            with self.assertRaises(ValueError):
                harness.create_task("test-project", "codex", "Reject an invalid tier", service_tier="turbo")
        self.assertIsNone(task["service_tier"])
        self.assertEqual(explicit["service_tier"], "fast")
        self.assertEqual(standard["service_tier"], "default")

    def test_non_codex_json_failure_sets_failed_status_and_error(self):
        task_id = "task-" + uuid.uuid4().hex[:8]
        log_path = self.paths["logs"] / (task_id + ".log")
        with harness.db() as db:
            db.execute(
                """INSERT INTO tasks
                   (id,project_id,project_path,agent,prompt,created_at,status,log_path,read_only,permission_mode)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (task_id, "test-project", str(self.project), "cmd", "run", harness.now(), "queued",
                 str(log_path), 1, "plan"),
            )
        command = [sys.executable, "-c", "import json,sys; print(json.dumps({'type':'result','subtype':'error','error':'Not authenticated'})); sys.exit(3)"]
        with mock.patch.object(harness, "command_for", return_value=command):
            self.assertEqual(harness.run_worker(task_id, False, "run"), 3)
        task = harness.get_task(task_id)
        self.assertEqual(task["status"], "failed")
        self.assertEqual(task["exit_code"], 3)
        self.assertEqual(task["error"], "Not authenticated")

    def test_existing_tmux_preview_is_adopted_with_safe_controls_and_logs(self):
        task_id = self.seed_task()
        config = {"command": "npm run dev", "runtime": "nvm", "port": 3199, "preview_port": 8499}
        server_info = {
            "session": "amportal-localhost",
            "target": "%42",
            "pid": 554012,
            "cwd": str(self.project),
            "port": 3199,
        }
        with mock.patch.object(harness, "DEV_PROJECTS", {"test-project": config}), \
             mock.patch.object(harness, "tmux_dev_process", side_effect=[server_info, server_info, server_info, None]), \
             mock.patch.object(harness, "configure_dev_preview"), \
             mock.patch.object(harness, "launch_dev_unit") as launch, \
             mock.patch.object(harness, "tmux_send_keys", return_value=True) as send_keys:
            preview = harness.start_dev(task_id)
            self.assertEqual(preview["owner"], "tmux")
            self.assertEqual(preview["tmux_target"], server_info["target"])
            stopped = harness.stop_dev(task_id)
            self.assertEqual(stopped["status"], "stopped")
            send_keys.assert_called_once_with("%42", "C-c")
        launch.assert_not_called()

        with mock.patch.object(harness, "DEV_PROJECTS", {"test-project": config}), \
             mock.patch.object(harness, "tmux_dev_process", return_value=None), \
             mock.patch.object(harness, "tmux_pane", return_value={"pid": 554013, "command": "bash"}), \
             mock.patch.object(harness, "port_available", return_value=True), \
             mock.patch.object(harness, "configure_dev_preview"), \
             mock.patch.object(harness, "tmux_send_keys", return_value=True) as restart_keys:
            restarted = harness.restart_dev(task_id)
        self.assertEqual(restarted["owner"], "tmux")
        self.assertEqual(restarted["status"], "starting")
        self.assertIn("--hostname 127.0.0.1", restart_keys.call_args.args[1])

        with mock.patch.object(harness, 'tmux_dev_process', return_value=None):
            harness.reconcile_dev_sessions()
            self.assertEqual(harness.dev_row(preview['id'])['status'], 'starting')
            harness.update_dev(preview['id'], started_at='2000-01-01T00:00:00Z')
            harness.reconcile_dev_sessions()
            self.assertEqual(harness.dev_row(preview['id'])['status'], 'stopped')

        capture = mock.Mock(returncode=0, stdout="ready\nrequest /\n", stderr="")
        with mock.patch.object(harness.subprocess, "run", return_value=capture):
            harness.sync_adopted_dev_logs(preview["id"])
            harness.sync_adopted_dev_logs(preview["id"])
        events = harness.dev_events_since(preview["id"], 0, 100)
        tmux_events = [event["text"] for event in events if event["stream"] == "tmux-snapshot"]
        self.assertEqual(tmux_events, ["ready", "request /"])

    def test_server_dev_routes_dispatch(self):
        task_id = self.seed_task()
        payload = {"dev": {"supported": True, "status": "running"}, "logs": [{"id": 1}], "cursor": 1}
        with self.running_server() as base_url:
            with mock.patch.object(harness, "dev_logs", return_value=payload) as logs:
                status, data = self.request(base_url, "/api/conversations/" + task_id + "/dev/logs?after=7")
                self.assertEqual(status, 200)
                self.assertEqual(data, payload)
                logs.assert_called_once_with(task_id, 7)
            with mock.patch.object(harness, "start_dev") as start, mock.patch.object(
                conversations, "get", return_value={"id": task_id}
            ):
                status, data = self.request(base_url, "/api/conversations/" + task_id + "/dev/start", "POST", {})
                self.assertEqual(status, 200)
                self.assertEqual(data, {"id": task_id})
                start.assert_called_once_with(task_id)
