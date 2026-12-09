"""Tests for the server transcription endpoints."""

from __future__ import annotations

import base64
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from unittest.mock import patch

import server
import groq_adapter


class TestServerTranscribe(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        server.ALLOWED_HOSTS.add("127.0.0.1")
        cls.httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.fake_config = Path(self.temp_dir.name)
        self.patch_config = patch.object(groq_adapter, "CONFIG_DIR", self.fake_config)
        self.patch_key = patch.object(groq_adapter, "KEY_FILE", self.fake_config / "groq_api_key")
        self.patch_config.start()
        self.patch_key.start()

    def tearDown(self):
        self.patch_key.stop()
        self.patch_config.stop()
        self.temp_dir.cleanup()

    def request(self, path, method="GET", body=None, headers=None):
        url = f"http://127.0.0.1:{self.port}{path}"
        req_headers = {
            "Host": f"127.0.0.1:{self.port}",
            "Origin": f"http://127.0.0.1:{self.port}",
        }
        if headers:
            req_headers.update(headers)
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            req_headers["Content-Type"] = "application/json"
        req = Request(url, data=data, headers=req_headers, method=method)
        try:
            with urlopen(req) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except HTTPError as error:
            return error.code, json.loads(error.read().decode("utf-8"))

    def test_transcribe_config_get(self):
        status, data = self.request("/api/transcribe/config")
        self.assertEqual(status, 200)
        self.assertFalse(data["configured"])
        self.assertEqual(data["model"], "whisper-large-v3-turbo")

    def test_transcribe_config_save_and_clear(self):
        # Save key
        status, data = self.request("/api/transcribe/config", method="POST", body={"api_key": "gsk_test456"})
        self.assertEqual(status, 200)
        self.assertTrue(data["configured"])

        # Check GET
        status, data = self.request("/api/transcribe/config")
        self.assertTrue(data["configured"])

        # Clear key
        status, data = self.request("/api/transcribe/config", method="POST", body={"clear": True})
        self.assertEqual(status, 200)
        self.assertFalse(data["configured"])

    @patch("groq_adapter.transcribe")
    def test_transcribe_endpoint(self, mock_transcribe):
        mock_transcribe.return_value = "Hello world from voice input"
        audio_b64 = base64.b64encode(b"dummy audio content").decode("utf-8")

        status, data = self.request(
            "/api/transcribe",
            method="POST",
            body={
                "audio": audio_b64,
                "mime_type": "audio/webm",
                "groq_api_key": "gsk_client_key",
                "model": "whisper-v3-turbo",
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(data["text"], "Hello world from voice input")
        self.assertEqual(data["model"], "whisper-large-v3-turbo")
        mock_transcribe.assert_called_once()

    @patch("groq_adapter.transcribe")
    def test_transcribe_degrades_to_503_when_groq_is_down(self, mock_transcribe):
        mock_transcribe.side_effect = groq_adapter.GroqTransientError(
            "Groq is temporarily unavailable (HTTP 500) after 6 attempts: Internal Server Error"
        )
        audio_b64 = base64.b64encode(b"dummy audio content").decode("utf-8")

        status, data = self.request(
            "/api/transcribe",
            method="POST",
            body={"audio": audio_b64, "mime_type": "audio/webm"},
        )

        # A degraded upstream must not be reported as a bad request: the client keys its
        # "Groq was temporarily unavailable" copy off 503 and treats 400 as a real failure.
        self.assertEqual(status, 503)
        self.assertTrue(data["transient"])
        self.assertIn("temporarily unavailable", data["error"])


if __name__ == "__main__":
    unittest.main()
