import http.client
import json
import socket
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from unittest import mock

import go_worker


class GoWorkerTests(unittest.TestCase):
    def test_private_snapshot_success_is_quiet_but_errors_and_public_routes_are_logged(self):
        handler = object.__new__(go_worker.WorkerHandler)
        handler.path = "/internal/events-page"
        with mock.patch.object(go_worker.legacy_server.Handler, "log_request") as log:
            handler.log_request(200)
            log.assert_not_called()
            handler.log_request(400)
            log.assert_called_once_with(400, "-")
            log.reset_mock()
            handler.path = "/api/health"
            handler.log_request(200)
            log.assert_called_once_with(200, "-")

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.socket_path = Path(self.temp.name) / "worker.sock"
        self.server = go_worker.ThreadingUnixHTTPServer(self.socket_path, go_worker.WorkerHandler)
        self.thread = threading.Thread(target=self.server.serve_forever)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.temp.cleanup()

    def get_json(self, target):
        conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        conn.connect(str(self.socket_path))
        conn.sendall(f"GET {target} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n".encode())
        response = http.client.HTTPResponse(conn)
        response.begin()
        body = response.read()
        conn.close()
        return response.status, json.loads(body)

    def test_stream_page_matches_the_domain_snapshot(self):
        conversation = {"id": "task", "dev": {"id": "dev", "supported": True}}
        page = {"messages": [{"id": 8}], "cursor": 8, "has_more": True}
        dev_logs = [{"id": 5}]
        with (
            mock.patch.object(go_worker.legacy_server.conversations, "messages", return_value=page) as messages,
            mock.patch.object(go_worker.legacy_server.conversations, "get", return_value=conversation) as get,
            mock.patch.object(go_worker.legacy_server.harness, "dev_events_since", return_value=dev_logs) as dev_events,
        ):
            status, result = self.get_json("/internal/conversations/task/stream-page?after=3&devAfter=4")

        self.assertEqual(status, 200)
        self.assertEqual(result, {
            "conversation": conversation,
            "messages": page["messages"],
            "cursor": 8,
            "dev_logs": dev_logs,
            "dev_cursor": 5,
            "has_more": True,
        })
        messages.assert_called_once_with("task", after=3)
        get.assert_called_once_with("task", sync=False)
        dev_events.assert_called_once_with("dev", 4, 100)

    def test_project_directory_validates_registered_project(self):
        with mock.patch.object(go_worker.legacy_server.harness, "get_project", return_value={"path": self.temp.name}) as get_project:
            status, result = self.get_json("/internal/projects/project%20one/directory")
        self.assertEqual((status, result), (200, {"path": self.temp.name}))
        get_project.assert_called_once_with("project one")
        with mock.patch.object(go_worker.legacy_server.harness, "get_project", side_effect=KeyError("unknown")):
            status, result = self.get_json("/internal/projects/unknown/directory")
        self.assertEqual(status, 400)
        with mock.patch.object(go_worker.legacy_server.harness, "get_project", return_value={"path": str(Path(self.temp.name) / "missing")}):
            status, result = self.get_json("/internal/projects/project/directory")
        self.assertEqual(status, 400)
        self.assertIn("unavailable", result["error"])

        with mock.patch.object(go_worker.legacy_server.harness, "get_project", side_effect=RuntimeError("private failure")):
            status, result = self.get_json("/internal/projects/project/directory")
        self.assertEqual(status, 500)
        self.assertEqual(result, {"error": "Internal server error"})

    def test_internal_health_preserves_readiness_failure(self):
        payload = {"ok": False, "ready": False, "status": "not_ready", "database_ready": False}
        with mock.patch.object(go_worker.legacy_server, "health_payload", return_value=(payload, 503)):
            status, result = self.get_json("/internal/health")
        self.assertEqual(status, 503)
        self.assertEqual(result, payload)

    def test_global_events_page_returns_named_task_events_and_cursor(self):
        events = [{"id": 11, "task_id": "task", "stream": "system", "text": "process exited"}]
        task = {"id": "task", "prompt": "Build it", "status": "finished"}
        with (
            mock.patch.object(go_worker.legacy_server.harness, "events_since_all", return_value=events) as get_events,
            mock.patch.object(go_worker.legacy_server.harness, "get_task", return_value=task),
        ):
            status, result = self.get_json("/internal/events-page?after=10")

        self.assertEqual(status, 200)
        self.assertEqual(result, {
            "events": [{
                "event": events[0],
                "task": go_worker.legacy_server.payload_for_task_list(task),
                "name": "completion",
            }],
            "cursor": 11,
        })
        get_events.assert_called_once_with(10, 100)

    def test_public_journal_is_compact_and_never_exposes_prompts(self):
        event_rows = [{"id": 7, "task_id": "task", "stream": "system",
                       "text": "Process exited with code 0; status=finished"}]
        task = {
            "id": "task", "prompt": "SECRET PROMPT sk-abcdefghijklmnopqrstuvwx",
            "status": "finished", "project_id": "agent-hub",
            "pending_prompt": {"id": "q", "text": "continue?"},
        }
        with (
            mock.patch.object(go_worker.legacy_server.harness, "events_since_all", return_value=event_rows) as get_events,
            mock.patch.object(go_worker.legacy_server.harness, "get_task", return_value=task),
        ):
            status, result = self.get_json("/api/journal?after=6&limit=5")

        self.assertEqual(status, 200)
        self.assertEqual(result["cursor"], 7)
        item = result["items"][0]
        self.assertEqual(item["id"], 7)
        self.assertEqual(item["name"], "completion")
        self.assertEqual(item["status"], "finished")
        self.assertEqual(item["project_id"], "agent-hub")
        self.assertTrue(item["pending"])
        self.assertNotIn("prompt", item)
        self.assertNotIn("title", item)
        self.assertNotIn("text", item)
        get_events.assert_called_once_with(6, 5)

    def test_task_events_page_rejects_missing_task_even_without_events(self):
        with (
            mock.patch.object(go_worker.legacy_server.harness, "get_task", side_effect=KeyError("missing")) as get_task,
            mock.patch.object(go_worker.legacy_server.harness, "events_since") as get_events,
        ):
            status, result = self.get_json("/internal/events-page?taskId=missing&after=10")

        self.assertEqual(status, 400)
        get_task.assert_called_once_with("missing")
        get_events.assert_not_called()

    def test_terminal_target_returns_only_a_verified_validated_name(self):
        task = {"id": "task", "archived_at": None}
        record = {"name": "record-name", "tmux_session": "fixture-session"}
        with (
            mock.patch.object(go_worker.legacy_server.conversations, "get", return_value=task),
            mock.patch.object(go_worker.legacy_server.conversations, "verified_terminal", return_value=record) as verified,
            mock.patch.object(go_worker.legacy_server.conversations, "validate_scx_name", side_effect=lambda name: name) as validate,
        ):
            status, result = self.get_json("/internal/conversations/task/terminal-target")

        self.assertEqual((status, result), (200, {"name": "fixture-session"}))
        verified.assert_called_once_with(task)
        validate.assert_called_once_with("fixture-session")

    def test_terminal_target_rejects_archived_and_unverified_sessions(self):
        archived = {"id": "task", "archived_at": "2026-10-20T12:00:00Z"}
        with (
            mock.patch.object(go_worker.legacy_server.conversations, "get", return_value=archived),
            mock.patch.object(go_worker.legacy_server.conversations, "verified_terminal") as verified,
        ):
            status, result = self.get_json("/internal/conversations/task/terminal-target")
        self.assertEqual(status, 400)
        self.assertIn("Restore this conversation", result["error"])
        verified.assert_not_called()

        with (
            mock.patch.object(go_worker.legacy_server.conversations, "get", return_value={"id": "task"}),
            mock.patch.object(go_worker.legacy_server.conversations, "verified_terminal", side_effect=ValueError("pane is not verified")),
        ):
            status, result = self.get_json("/internal/conversations/task/terminal-target")
        self.assertEqual(status, 400)
        self.assertEqual(result["error"], "pane is not verified")

    def test_terminal_check_returns_lightweight_name_and_rejects_invalid(self):
        with mock.patch.object(go_worker.legacy_server.conversations, "terminal_check", return_value="alpha-session") as check:
            status, result = self.get_json("/internal/conversations/task%20one/terminal-check")
        self.assertEqual((status, result), (200, {"name": "alpha-session"}))
        check.assert_called_once_with("task one")

        with mock.patch.object(go_worker.legacy_server.conversations, "terminal_check", side_effect=ValueError("Restore this conversation")):
            status, result = self.get_json("/internal/conversations/task/terminal-check")
        self.assertEqual(status, 400)
        self.assertIn("Restore", result["error"])

    def test_events_page_memoizes_get_task_per_request(self):
        events = [
            {"id": 1, "task_id": "task-1", "stream": "system", "text": "one"},
            {"id": 2, "task_id": "task-1", "stream": "system", "text": "two"},
        ]
        task = {"id": "task-1", "prompt": "Build", "status": "finished"}
        with mock.patch.object(go_worker.legacy_server.harness, "events_since_all", return_value=events), \
                mock.patch.object(go_worker.legacy_server.harness, "get_task", return_value=task) as get_task:
            status, result = self.get_json("/internal/events-page?after=0")
        self.assertEqual(status, 200)
        self.assertEqual(len(result["events"]), 2)
        get_task.assert_called_once_with("task-1")

    def test_worker_socket_is_private_and_closed_with_its_owner(self):
        self.assertEqual(self.socket_path.stat().st_mode & 0o777, 0o600)
        self.server.shutdown()
        self.server.server_close()
        self.assertFalse(self.socket_path.exists())

    def test_close_does_not_remove_a_replacement_path(self):
        self.server.shutdown()
        self.socket_path.unlink()
        self.socket_path.write_text("replacement")
        self.server.server_close()
        self.assertEqual(self.socket_path.read_text(), "replacement")

    def test_active_socket_is_refused_and_left_untouched(self):
        identity = self.socket_path.stat().st_ino
        with self.assertRaisesRegex(FileExistsError, "already accepting connections"):
            go_worker.ThreadingUnixHTTPServer(self.socket_path, go_worker.WorkerHandler)
        self.assertEqual(self.socket_path.stat().st_ino, identity)

    def test_stale_socket_is_removed_before_binding(self):
        stale_path = Path(self.temp.name) / "stale.sock"
        stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        stale.bind(str(stale_path))
        stale.close()

        server = go_worker.ThreadingUnixHTTPServer(stale_path, go_worker.WorkerHandler)
        try:
            self.assertTrue(stale_path.exists())
            self.assertEqual(stale_path.stat().st_mode & 0o777, 0o600)
        finally:
            server.server_close()
        self.assertFalse(stale_path.exists())

    def test_non_socket_path_is_refused_and_preserved(self):
        regular_path = Path(self.temp.name) / "regular-file"
        regular_path.write_text("keep")
        with self.assertRaisesRegex(FileExistsError, "non-socket path"):
            go_worker.ThreadingUnixHTTPServer(regular_path, go_worker.WorkerHandler)
        self.assertEqual(regular_path.read_text(), "keep")

    def test_unix_listen_queue_holds_one_hundred_startup_connections(self):
        class ProbeHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(204)
                self.end_headers()

            def log_message(self, *_args):
                pass

        queue_path = Path(self.temp.name) / "queue.sock"
        server = go_worker.ThreadingUnixHTTPServer(queue_path, ProbeHandler)
        clients = []
        thread = None
        try:
            for _ in range(100):
                client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                client.connect(str(queue_path))
                clients.append(client)
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            for client in clients:
                client.sendall(b"GET / HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
            for client in clients:
                response = http.client.HTTPResponse(client)
                response.begin()
                self.assertEqual(response.status, 204)
                response.read()
        finally:
            for client in clients:
                client.close()
            if thread:
                server.shutdown()
                thread.join(timeout=2)
            server.server_close()

    def test_bind_failure_keeps_original_error_when_server_close_runs(self):
        with (
            mock.patch.object(go_worker.socketserver.UnixStreamServer, "server_bind", side_effect=OSError("bind failed")),
            self.assertRaisesRegex(OSError, "bind failed"),
        ):
            go_worker.ThreadingUnixHTTPServer(Path(self.temp.name) / "failed.sock", go_worker.WorkerHandler)


if __name__ == "__main__":
    unittest.main()
