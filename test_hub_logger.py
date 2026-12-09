"""Unit tests for Agent Hub logging infrastructure and /api/logs endpoint."""
from __future__ import annotations

import http.client
import json
import logging
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import hub_logger
import server


class HubLoggerTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp(prefix="agent-hub-test-log-")
        self.log_dir = Path(self.temp_dir)
        self.log_file = self.log_dir / "agent-hub.log"
        self.error_log_file = self.log_dir / "agent-hub-errors.log"

        # Patch paths in hub_logger
        self.patches = [
            mock.patch.object(hub_logger, "LOG_DIR", self.log_dir),
            mock.patch.object(hub_logger, "LOG_FILE", self.log_file),
            mock.patch.object(hub_logger, "ERROR_LOG_FILE", self.error_log_file),
            mock.patch.object(hub_logger, "_INITIALIZED", False),
        ]
        for p in self.patches:
            p.start()
        hub_logger.init_logging()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_log_files_created_with_secure_permissions(self):
        logger = hub_logger.get_logger("test")
        logger.warning("A warning message")
        logger.error("An error message")

        self.assertTrue(self.log_file.exists())
        self.assertTrue(self.error_log_file.exists())

        # Test permissions: directory 0700, files 0600
        dir_mode = self.log_dir.stat().st_mode & 0o777
        self.assertEqual(dir_mode, 0o700)
        file_mode = self.log_file.stat().st_mode & 0o777
        self.assertEqual(file_mode, 0o600)
        error_file_mode = self.error_log_file.stat().st_mode & 0o777
        self.assertEqual(error_file_mode, 0o600)

    def test_error_log_file_captures_only_warnings_and_errors(self):
        logger = hub_logger.get_logger("test")
        logger.info("Normal operational info line")
        logger.warning("A critical warning encountered")
        logger.error("A major database error occurred")

        all_content = self.log_file.read_text(encoding="utf-8")
        error_content = self.error_log_file.read_text(encoding="utf-8")

        # Full log file contains all 3
        self.assertIn("[INFO] [test] Normal operational info line", all_content)
        self.assertIn("[WARNING] [test] A critical warning encountered", all_content)
        self.assertIn("[ERROR] [test] A major database error occurred", all_content)

        # Error log file contains ONLY warning and error, NOT info
        self.assertNotIn("Normal operational info line", error_content)
        self.assertIn("[WARNING] [test] A critical warning encountered", error_content)
        self.assertIn("[ERROR] [test] A major database error occurred", error_content)

    def test_redaction_in_log_records(self):
        logger = hub_logger.get_logger("security")
        logger.warning("Connection failure using key api_key=sk-ant-1234567890abcdef")
        logger.error("Failed with header Authorization: Bearer secret-token-xyz")

        error_content = self.error_log_file.read_text(encoding="utf-8")
        self.assertNotIn("sk-ant-1234567890abcdef", error_content)
        self.assertNotIn("secret-token-xyz", error_content)
        self.assertIn("[REDACTED]", error_content)

    def test_get_recent_logs_filtering_and_limits(self):
        logger = hub_logger.get_logger("test")
        for i in range(10):
            logger.info(f"info line {i}")
            logger.warning(f"warn line {i}")

        recent_errors = hub_logger.get_recent_logs("error", limit=3)
        self.assertEqual(len(recent_errors), 3)
        self.assertTrue(all("WARNING" in line for line in recent_errors))

        recent_all = hub_logger.get_recent_logs("all", limit=5)
        self.assertEqual(len(recent_all), 5)


class RedactorResolutionTests(unittest.TestCase):
    """Redaction must resolve once and must never fail open."""

    def setUp(self):
        self.saved = hub_logger._redactor
        hub_logger._redactor = None

    def tearDown(self):
        hub_logger._redactor = self.saved

    def test_formatting_records_does_not_grow_sys_path(self):
        formatter = hub_logger.RedactingFormatter("%(message)s")
        before = len(sys.path)
        for index in range(25):
            record = logging.LogRecord("agent-hub.test", logging.WARNING, __file__, 1, f"line {index}", None, None)
            self.assertIn(f"line {index}", formatter.format(record))
        # An earlier version inserted the harness root on every record, leaking one
        # sys.path entry per line logged.
        self.assertEqual(len(sys.path), before)

    def test_resolution_falls_back_when_the_harness_is_not_importable(self):
        before = list(sys.path)
        try:
            with mock.patch.dict(sys.modules, {"harness": None}), mock.patch.object(
                hub_logger, "HARNESS_ROOT", Path("/nonexistent-agent-harness")
            ):
                resolved = hub_logger._resolve_redactor()
        finally:
            sys.path[:] = before
        self.assertIs(resolved, hub_logger._fallback_redact)

    def test_fallback_rules_redact_common_credential_shapes(self):
        hub_logger._redactor = hub_logger._fallback_redact
        redacted = hub_logger.redact(
            'api_key: "sk-live-abcdef123456" password=hunter2 '
            "Authorization: Bearer abcdefghijklmnop"
        )
        self.assertNotIn("sk-live-abcdef123456", redacted)
        self.assertNotIn("hunter2", redacted)
        self.assertNotIn("abcdefghijklmnop", redacted)
        self.assertIn("[REDACTED]", redacted)

    def test_a_failing_redactor_still_redacts_instead_of_failing_open(self):
        def broken(_value):
            raise RuntimeError("harness unavailable")

        hub_logger._redactor = broken
        redacted = hub_logger.redact("Bearer abcdefghijklmnop")
        self.assertNotIn("abcdefghijklmnop", redacted)
        self.assertIn("[REDACTED]", redacted)


class ServerLogEndpointTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp(prefix="agent-hub-server-log-")
        self.log_dir = Path(self.temp_dir)
        self.log_file = self.log_dir / "agent-hub.log"
        self.error_log_file = self.log_dir / "agent-hub-errors.log"

        self.patches = [
            mock.patch.object(hub_logger, "LOG_DIR", self.log_dir),
            mock.patch.object(hub_logger, "LOG_FILE", self.log_file),
            mock.patch.object(hub_logger, "ERROR_LOG_FILE", self.error_log_file),
            mock.patch.object(hub_logger, "_INITIALIZED", False),
        ]
        for p in self.patches:
            p.start()
        hub_logger.init_logging()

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
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def request(self, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection(*self.httpd.server_address, timeout=3)
        try:
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            return response.status, response.read().decode("utf-8")
        finally:
            connection.close()

    def test_api_logs_endpoint_returns_json_and_records_failures(self):
        # Trigger some server events: untrusted request, 404, bad JSON
        self.request("GET", "/api/not-a-real-route", headers={"Host": "localhost"})
        self.request("POST", "/api/conversations", body="bad json", headers={"Host": "localhost", "Content-Type": "application/json"})
        self.request("GET", "/api/conversations", headers={"Host": "evil.example"})

        # Now query /api/logs
        status, raw = self.request("GET", "/api/logs?level=error&limit=10", headers={"Host": "localhost"})
        self.assertEqual(status, 200)
        data = json.loads(raw)
        self.assertTrue(data.get("ok"))
        lines = data.get("lines", [])
        self.assertTrue(len(lines) >= 2)
        # Verify route not found or bad request was logged in error file
        text = "\n".join(lines)
        self.assertIn("[WARNING]", text)
        self.assertIn("server", text)


if __name__ == "__main__":
    unittest.main()
