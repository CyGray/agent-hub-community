"""Phase 3 tests: modularized helpers, worker background disable/bridge routes, and harness config patch."""
from __future__ import annotations

import contextlib
import http.client
import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import go_worker
import conversations
import harness
import model_catalog
import native_import
import tmux_bridge


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, socket_path: str, timeout: float = 10) -> None:
        super().__init__("localhost", timeout=timeout)
        self._socket_path = socket_path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._socket_path)
        self.sock = sock


def _request_unix(socket_path: str, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    conn = _UnixHTTPConnection(socket_path)
    try:
        headers = {"Content-Type": "application/json"} if body is not None else {}
        payload = json.dumps(body).encode("utf-8") if body is not None else None
        conn.request(method, path, body=payload, headers=headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8")
        return resp.status, json.loads(raw) if raw else {}
    finally:
        conn.close()


class Phase3ExtractedModulesTests(unittest.TestCase):
    def test_extracted_modules_stay_under_500_lines(self) -> None:
        root = Path(__file__).resolve().parent
        for rel in ("model_catalog.py", "tmux_bridge.py", "native_import.py"):
            lines = (root / rel).read_text(encoding="utf-8").splitlines()
            self.assertLess(len(lines), 500, f"{rel} has {len(lines)} lines (limit < 500)")

    def test_model_catalog_fallback_and_efforts(self) -> None:
        self.assertEqual(model_catalog.format_cmd_model_label("anthropic/claude-sonnet-5-5", "(Recommended)"), "Claude Sonnet 5.5 (Recommended)")
        with tempfile.TemporaryDirectory() as tmp:
            fake_cache = Path(tmp) / "missing.json"
            with mock.patch.object(conversations, "MODEL_CACHE_PATH", fake_cache), \
                 mock.patch.object(conversations, "CMD_MODEL_CACHE_DIR", Path(tmp) / "none"), \
                 mock.patch.object(conversations, "_models", None), \
                 mock.patch.object(conversations, "_models_stamp", 0), \
                 mock.patch.object(conversations.harness, "agent_executable", return_value=None):
                catalog = conversations.model_options()
        self.assertIn("codex", catalog)
        self.assertTrue(any(item["id"] == "opus" and "high" in item.get("reasoning_efforts", []) for item in catalog["claude"]))

    def test_tmux_bridge_validation_and_view_delegation(self) -> None:
        self.assertEqual(tmux_bridge.terminal_agent_label("cmd"), "Command Code")
        self.assertEqual(tmux_bridge.validate_terminal_command(" /review  now "), "/review  now")
        with self.assertRaises(ValueError):
            tmux_bridge.validate_terminal_command("not a slash command")
        with self.assertRaises(ValueError):
            tmux_bridge.normalize_terminal_text("bad\x00byte")

        tmux_bridge.begin_terminal_send()
        self.assertFalse(tmux_bridge.terminal_send_typed())
        tmux_bridge.mark_terminal_typed()
        self.assertTrue(tmux_bridge.terminal_send_typed())

        with mock.patch.object(conversations, "terminal_record", return_value=None):
            view = conversations.terminal_view({"id": "t1"})
        self.assertFalse(view["available"])
        self.assertEqual(view["pids"], [])

    def test_native_import_slug_and_delivery_check(self) -> None:
        self.assertEqual(native_import.cmd_project_slug("/home/operator/projects/sample-trader"), "home-operator-projects-sample-trader")
        self.assertEqual(native_import.claude_project_slugs("/a/b.c"), ["-a-b.c", "-a-b-c"])
        with tempfile.TemporaryDirectory() as tmp:
            transcript = Path(tmp) / "sess-123.jsonl"
            transcript.write_text(
                json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hello hub"}]}}) + "\n",
                encoding="utf-8",
            )
            task = {"id": "task-1", "agent": "codex", "native_session_id": "sess-123"}
            with mock.patch.object(conversations, "native_history_path", return_value=str(transcript)):
                self.assertTrue(conversations.wait_for_prompt_delivery(task, "hello hub", offset=0, timeout=0.05))
                self.assertFalse(conversations.native_prompt_delivered(task, "missing", offset=0))


class Phase3GoWorkerBridgeTests(unittest.TestCase):
    def test_worker_disables_py_background_threads_when_flagged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sock_path = Path(tmp) / "worker.sock"
            with mock.patch.dict(os.environ, {"AGENT_HUB_DISABLE_PY_BG_WORKERS": "1"}), \
                 mock.patch.object(go_worker.legacy_server.hub_logger, "init_logging"), \
                 mock.patch.object(go_worker.legacy_server.harness, "init_db"), \
                 mock.patch.object(go_worker.legacy_server.harness, "reconcile"), \
                 mock.patch.object(go_worker.legacy_server.conversations, "init"), \
                 mock.patch.object(go_worker.legacy_server.conversations, "discover"), \
                 mock.patch.object(go_worker.legacy_server.push_notifications, "init"), \
                 mock.patch.object(go_worker.legacy_server.conversations, "start_queue_dispatcher") as mock_q, \
                 mock.patch.object(go_worker.legacy_server.performance, "start_background_sync") as mock_p, \
                 mock.patch.object(go_worker.ThreadingUnixHTTPServer, "serve_forever", return_value=None):
                rc = self._run_main_with_argv(["go_worker.py", "--socket", str(sock_path)])
        self.assertEqual(rc, 0)
        mock_q.assert_not_called()
        mock_p.assert_not_called()

    @staticmethod
    def _run_main_with_argv(argv: list[str]) -> int:
        with mock.patch.object(sys, "argv", argv):
            return go_worker.main()

    def test_internal_cache_and_delivery_routes_over_unix_socket(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sock_path = str(Path(tmp) / "bridge.sock")
            srv = go_worker.ThreadingUnixHTTPServer(sock_path, go_worker.WorkerHandler)
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            try:
                with mock.patch.object(conversations, "clear_native_path_missing_cache") as clr, \
                     mock.patch.object(conversations, "invalidate_projects_cache") as inv_p, \
                     mock.patch.object(conversations, "invalidate_listing_snapshot") as inv_l:
                    st, body = _request_unix(sock_path, "POST", "/internal/invalidate-cache", {})
                self.assertEqual(st, 200)
                self.assertTrue(body["ok"])
                clr.assert_called_once()
                inv_p.assert_called_once()
                inv_l.assert_called_once()

                task_doc = {
                    "id": "conv-1",
                    "agent": "codex",
                    "source": "terminal",
                    "scx_name": "demo-scx",
                    "terminal_live": True,
                }
                with mock.patch.object(conversations, "get", return_value=task_doc), \
                     mock.patch.object(conversations, "scx_name_for_task", return_value="demo-scx"), \
                     mock.patch.object(conversations, "lifecycle_guard", return_value=contextlib.nullcontext()), \
                     mock.patch.object(conversations, "pause_scx") as pause_fn, \
                     mock.patch.object(conversations, "ensure_default_caveman") as cave_fn, \
                     mock.patch.object(conversations, "send_terminal_prompt") as send_fn:
                    st1, body1 = _request_unix(sock_path, "POST", "/internal/conversations/conv-1/terminal-pause", {})
                    st2, body2 = _request_unix(sock_path, "POST", "/internal/conversations/conv-1/deliver-turn", {"prompt": "ship it", "kind": "message"})
                self.assertEqual(st1, 200)
                self.assertTrue(body1["paused"])
                pause_fn.assert_called_once_with(task_doc)
                self.assertEqual(st2, 200)
                self.assertTrue(body2["ok"])
                cave_fn.assert_called_once_with(task_doc)
                send_fn.assert_called_once_with(task_doc, "ship it")
            finally:
                srv.shutdown()
                srv.server_close()


class Phase3HarnessPatchTests(unittest.TestCase):
    def test_harness_patch_preserves_wal_and_externalizes_projects(self) -> None:
        live_harness = Path(str(Path(__file__).resolve().parent / "agent-harness" / "harness.py"))
        if not live_harness.is_file():
            self.skipTest("live harness.py absent outside VPS")
        repo_root = Path(__file__).resolve().parent
        patch_file = repo_root / "deploy" / "phase3-harness" / "harness-config-paths.patch"
        example_cfg = repo_root / "deploy" / "phase3-harness" / "projects.json.example"

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            copied_harness = tmp_dir / "harness.py"
            shutil.copy2(live_harness, copied_harness)
            gate_src = live_harness.with_name("worktree_lifecycle_gate.py")
            if gate_src.is_file():
                shutil.copy2(gate_src, tmp_dir / "worktree_lifecycle_gate.py")

            proc = subprocess.run(
                ["patch", "--batch", "--forward", "-d", str(tmp_dir), "-p0"],
                input=patch_file.read_text(encoding="utf-8"),
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            patched_text = copied_harness.read_text(encoding="utf-8")

            # Mandatory rule: SQLite WAL tuning untouched and zero hardcoded project paths left.
            for pragma in (
                'connection.execute("PRAGMA journal_mode=WAL")',
                'connection.execute("PRAGMA busy_timeout=30000")',
                'connection.execute("PRAGMA synchronous=NORMAL")',
                'connection.execute("PRAGMA cache_size=-32000")',
                'connection.execute("PRAGMA temp_store=MEMORY")',
            ):
                self.assertIn(pragma, patched_text)
            for forbidden in ("example-project_PATH", "example-project_PRODUCTIONS_PATH", "sample-trader_PATH"):
                self.assertNotIn(forbidden, patched_text)

            db_path = tmp_dir / "tasks.sqlite3"
            git_proj = tmp_dir / "sample-repo"
            git_proj.mkdir()
            subprocess.run(["git", "init", "-q", str(git_proj)], check=True)
            cfg_path = tmp_dir / "projects.json"
            cfg_path.write_text(
                json.dumps({
                    "projects": [
                        {
                            "id": "sample-proj",
                            "name": "Sample Proj",
                            "path": str(git_proj),
                            "auto_register": True,
                            "dev": {"command": "{project_path}/run.sh", "runtime": "script", "port": 7000},
                        }
                    ]
                }),
                encoding="utf-8",
            )
            missing_cfg = tmp_dir / "nonexistent-projects.json"

            # Verify example file is valid JSON
            example_data = json.loads(example_cfg.read_text(encoding="utf-8"))
            self.assertIn("projects", example_data)

            # Import patched copy in isolated subprocess so global modules stay untouched
            probe = f"""
import os, sys, json
sys.path.insert(0, {str(tmp_dir)!r})
os.environ["AGENT_HARNESS_DB"] = {str(db_path)!r}
os.environ["AGENT_HUB_PROJECTS_CONFIG"] = {str(missing_cfg)!r}
import harness as patched_harness
patched_harness.init_db()
with patched_harness.db() as db:
    empty_ids = [r["id"] for r in db.execute("SELECT id FROM projects").fetchall()]
os.environ["AGENT_HUB_PROJECTS_CONFIG"] = {str(cfg_path)!r}
patched_harness._schema_ready.clear()
patched_harness.init_db()
with patched_harness.db() as db:
    reg_ids = [r["id"] for r in db.execute("SELECT id FROM projects").fetchall()]
cfg = patched_harness.dev_config({{"project_id": "sample-proj", "project_path": {str(git_proj)!r}}})
print(json.dumps({{"empty_ids": empty_ids, "reg_ids": reg_ids, "cmd": cfg["command"], "preview_port": cfg["preview_port"]}}))
"""
            res = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=True)
            out = json.loads(res.stdout)
            self.assertEqual(out["empty_ids"], [])
            self.assertEqual(out["reg_ids"], ["sample-proj"])
            self.assertEqual(out["cmd"], f"{git_proj}/run.sh")


if __name__ == "__main__":
    unittest.main()
