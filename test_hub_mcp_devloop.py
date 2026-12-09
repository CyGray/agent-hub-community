"""Unit/integration tests for explicit solo-dev MCP checks and browser diagnostics.

Uses temporary Git repos and mocks for production health; never touches a
production service or connects to a public URL.
"""
from __future__ import annotations

import hashlib
import http.server
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import hub_mcp_devloop as devloop
import hub_mcp_workspace as ws
from test_hub_mcp_workspace import WorkspaceTestCase, IDENTITY, OTHER


class VerificationTests(WorkspaceTestCase):
    def setUp(self):
        super().setUp()
        self.receipt_root = self.root / "private-receipts"
        self.service_obj = self.service(devloop={"result_root": str(self.receipt_root)})
        self.created = self.create(service=self.service_obj)
        self.args = {"workspace_id": self.created["workspace_id"]}
        self.checkout = Path(self.created["path"])

    def test_unittest_success_persists_bounded_receipt(self):
        (self.checkout / "test_sample.py").write_text(
            "import unittest\n"
            "class Sample(unittest.TestCase):\n"
            "    def test_one(self): self.assertEqual(1+1, 2)\n", encoding="utf-8")
        result = self.service_obj.workspace_run_check(
            {**self.args, "kind": "unittest", "target": "test_sample"}, IDENTITY)
        self.assertEqual(result["status"], "passed", result)
        self.assertEqual(result["counts"].get("total"), 1)
        self.assertEqual(result["counts"].get("passed"), 1)
        self.assertFalse(result["sandboxed"])
        self.assertTrue(result["workspace_dirty"])
        stored = self.service_obj.workspace_check_result(
            {**self.args, "check_id": result["check_id"]}, IDENTITY)
        self.assertEqual(stored["exit_code"], 0)
        self.assertEqual(stored["workspace_id"], self.created["workspace_id"])
        self.assertFalse(stored["head_changed_since_check"])
        self.assertEqual((self.receipt_root / self.created["workspace_id"]).stat().st_mode & 0o777, 0o700)
        self.assertIn("run_check", {item["operation"] for item in
            self.service_obj.get_coding_workspace(self.args, IDENTITY)["recent_operations"]})

    def test_failing_unittest_is_a_failure_not_a_successful_summary(self):
        (self.checkout / "test_fail.py").write_text(
            "import unittest\n"
            "class Failing(unittest.TestCase):\n"
            "    def test_fail(self): self.fail('expected failure')\n")
        result = self.service_obj.workspace_run_check(
            {**self.args, "kind": "unittest", "target": "test_fail"}, IDENTITY)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["counts"].get("failures"), 1)
        self.assertNotEqual(result["exit_code"], 0)

    def test_invalid_runner_and_injected_target_rejected(self):
        for kind, target in [
            ("bash", None),
            ("npm_script", "preinstall"),
            ("unittest", ";rm -rf /"),
            ("go_test", "./../../etc"),
            ("pytest", "../outside"),
        ]:
            with self.subTest(kind=kind, target=target), self.assertRaises(ws.WorkspaceError):
                self.service_obj.workspace_run_check({
                    **self.args, "kind": kind, "target": target}, IDENTITY)

    def test_receipt_ownership_and_invalid_id(self):
        with self.assertRaises(ws.WorkspaceError) as denied:
            self.service_obj.workspace_check_result(
                {**self.args, "check_id": "check-0123456789abcdef"}, OTHER)
        self.assertEqual(denied.exception.status, 404)
        with self.assertRaises(ws.WorkspaceError) as denied:
            self.service_obj.workspace_check_result(
                {**self.args, "check_id": "../../.ssh/id_rsa"}, IDENTITY)
        self.assertEqual(denied.exception.status, 404)

    def test_run_check_times_out_and_uses_argv_not_shell(self):
        with mock.patch.object(devloop, "_run", return_value={
            "exit_code": -9, "timed_out": True, "stdout": "Ran 0 tests in",
            "stderr": "", "duration_ms": 5000, "truncated": False}) as run:
            receipt = self.service_obj.workspace_run_check(
                {**self.args, "kind": "go_test", "timeout_seconds": 5}, IDENTITY)
        self.assertEqual(receipt["status"], "timeout")
        self.assertIsInstance(run.call_args.args[0], list)
        self.assertEqual(run.call_args.args[0][:3], ["go", "test", "-json"])
        self.assertEqual(run.call_args.args[2], 5)

    def test_receipt_quota_bounds_growth(self):
        folder = self.receipt_root / self.created["workspace_id"]
        folder.mkdir(parents=True)
        for i in range(devloop.MAX_RESULTS_PER_WORKSPACE):
            (folder / ("check-" + f"{i:016x}" + ".json")).write_text("{}")
        with self.assertRaises(ws.WorkspaceError) as denied:
            self.service_obj.workspace_run_check({**self.args, "kind": "unittest"}, IDENTITY)
        self.assertEqual(denied.exception.status, 429)


class BrowserAndReleaseTests(WorkspaceTestCase):
    def setUp(self):
        super().setUp()
        self.service_obj = self.service(devloop={"result_root": str(self.root / "artifacts")})
        self.created = self.create(service=self.service_obj)
        self.args = {"workspace_id": self.created["workspace_id"]}

    def test_browser_localhost_only_and_project_dependency(self):
        with mock.patch.object(devloop, "_run", return_value={
            "exit_code": 0, "timed_out": False, "stdout": json.dumps({
                "ok": True, "status": 200, "title": "Test Preview",
                "console_errors": [], "failed_requests": []}),
            "stderr": "", "duration_ms": 410, "truncated": False}) as run:
            result = self.service_obj.workspace_browser_smoke(
                {**self.args, "port": 3100, "path": "/hello"}, IDENTITY)
        self.assertTrue(result["ok"])
        self.assertEqual(result["title"], "Test Preview")
        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["http_status"], 200)
        receipt = self.service_obj.workspace_check_result(
            {**self.args, "check_id": result["check_id"]}, IDENTITY)
        self.assertEqual(receipt["kind"], "browser_smoke")
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[0], "node")
        payload = json.loads(cmd[2])
        self.assertEqual(payload["port"], 3100)
        self.assertEqual(payload["path"], "/hello")
        self.assertEqual(payload["workspace_root"], self.created["path"])

    def test_browser_rejects_internal_service_ports_and_path_tricks(self):
        for port, path in [(8791, "/"), (8787, "/"), (3100, "//example.com"),
                           (3100, "http://example.com"), (3100, "/bad\nheader")]:
            with self.subTest(port=port, path=path), self.assertRaises(ws.WorkspaceError):
                self.service_obj.workspace_browser_smoke(
                    {**self.args, "port": port, "path": path}, IDENTITY)
        with self.assertRaises(ws.WorkspaceError):
            self.service_obj.workspace_browser_smoke(
                {**self.args, "port": 3100}, OTHER)

    def test_release_snapshot_checks_manifest_and_runtime_differences(self):
        project = self.git.repo
        (project / "bin").mkdir()
        (project / "bin" / "release.json").write_text(json.dumps({
            "source": {"commit": self.git.local_head},
            "binary": {"sha256": "testsha"}, "built_at": "2026-01-01T00:00:00Z"}))
        with mock.patch.object(devloop, "_run", return_value={
            "stdout": "active\n", "stderr": "", "exit_code": 0}) as cmd:
            with mock.patch.object(devloop.http.client, "HTTPConnection") as conn:
                fake = mock.Mock()
                fake.status = 200
                fake.read.return_value = json.dumps({
                    "ready": True, "release": {"commit": self.git.local_head}}).encode()
                conn.return_value.getresponse.return_value = fake
                report = self.service_obj.workspace_release_snapshot(self.args, IDENTITY)
        self.assertEqual(report["workspace_head"], self.git.origin_main)
        self.assertEqual(report["checkout_head"], self.git.local_head)
        self.assertTrue(report["source_matches_manifest"])
        self.assertTrue(report["running_release_matches_manifest"])
        self.assertTrue(report["read_only"])
        self.assertEqual(cmd.call_count, 3)


    def test_release_snapshot_does_not_follow_symlinked_manifest(self):
        project = self.git.repo
        (project / "bin").mkdir()
        outside = self.root / "other-release.json"
        outside.write_text('{"source":{"commit":"secret"}}')
        (project / "bin" / "release.json").symlink_to(outside)
        with mock.patch.object(devloop, "_run", return_value={
            "stdout": "active\\n", "stderr": "", "exit_code": 0}):
            with mock.patch.object(devloop.http.client, "HTTPConnection") as conn:
                fake = mock.Mock()
                fake.status = 200
                fake.read.return_value = b'{"ready":true}'
                conn.return_value.getresponse.return_value = fake
                snapshot = self.service_obj.workspace_release_snapshot(self.args, IDENTITY)
        self.assertIn("symlink", snapshot["manifest"]["error"])
        self.assertFalse(snapshot["source_matches_manifest"])


class ParsingTests(unittest.TestCase):
    def test_unittest_pytest_go_cargo(self):
        self.assertEqual(devloop._summary("unittest", "Ran 4 tests in 0.1s\nOK\n"),
                         {"total": 4, "passed": 4})
        self.assertEqual(devloop._summary("unittest", "Ran 4 tests in 0.1s\nOK (skipped=1)\n"),
                         {"total": 4, "passed": 3, "skipped": 1})
        self.assertEqual(devloop._summary("pytest", "=== 2 failed, 10 passed, 1 skipped in 1.2s ==="),
                         {"failed": 2, "passed": 10, "skipped": 1})
        self.assertEqual(devloop._summary("go_test", '\n'.join([
            '{"Action":"pass","Test":"TestA"}',
            '{"Action":"fail","Test":"TestB"}',
            '{"Action":"pass","Package":"pkg"}'])),
                         {"passed": 1, "failed": 1})
        self.assertEqual(devloop._summary("cargo_test", "test result: ok. 6 passed; 0 failed; 2 ignored;"),
                         {"passed": 6, "failed": 0, "ignored": 2})

    def test_no_gateway_secret_env_forwarded(self):
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "very-secret", "API_SECRET": "x"}):
            env = devloop._safe_environment()
        self.assertNotIn("GITHUB_TOKEN", env)
        self.assertNotIn("API_SECRET", env)


if __name__ == "__main__":
    unittest.main()
