"""Tests for the Groq Whisper adapter."""

from __future__ import annotations

import json
import os
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import groq_adapter


def _vint(value: int) -> bytes:
    """Eight byte EBML variable-length integer (always a valid encoding)."""
    return b"\x01" + value.to_bytes(7, "big")


def _elem(element_id: bytes, payload: bytes) -> bytes:
    return element_id + _vint(len(payload)) + payload


def _fake_webm(declared_ms: float, ticks, scale: int = 1_000_000) -> bytes:
    """Minimal WebM: one cluster per packet, so packet timecodes are exactly `ticks`."""
    info = _elem(b"\x2a\xd7\xb1", scale.to_bytes(3, "big")) + _elem(b"\x44\x89", struct.pack(">f", declared_ms))
    body = _elem(b"\x15\x49\xa9\x66", info)
    for tick in ticks:
        block = b"\x81" + (0).to_bytes(2, "big", signed=True) + b"\x00" + b"opus-payload"
        cluster = _elem(b"\xe7", tick.to_bytes(3, "big")) + _elem(b"\xa3", block)
        body += _elem(b"\x1f\x43\xb6\x75", cluster)
    return _elem(b"\x1a\x45\xdf\xa3", b"") + _elem(b"\x18\x53\x80\x67", body)


def _declared_ms(data: bytes) -> float:
    offset, _, value = groq_adapter._declared_duration(data)
    return value


class TestWebmDurationRepair(unittest.TestCase):
    """Chrome on Android stamps a discontinuous timeline, so the declared Duration is minutes
    too long and Groq rejects the upload with a raw 500 even though the audio is fine."""

    def setUp(self):
        # 168 packets 60 ms apart: ten seconds of audio, which Groq accepts.
        self.ticks = [index * 60 for index in range(168)]
        self.honest = _fake_webm(10080.0, self.ticks)

    def test_repairs_a_wildly_inflated_duration(self):
        inflated = _fake_webm(986249.875, self.ticks)

        repaired = groq_adapter.repair_webm_duration(inflated)

        self.assertNotEqual(repaired, inflated)
        self.assertAlmostEqual(_declared_ms(repaired), 10080.0, places=1)
        self.assertEqual(len(repaired), len(inflated), "repair must not move any offset")

    def test_repairs_a_zero_duration(self):
        repaired = groq_adapter.repair_webm_duration(_fake_webm(0.0, self.ticks))

        self.assertAlmostEqual(_declared_ms(repaired), 10080.0, places=1)

    def test_leaves_an_honest_duration_alone(self):
        self.assertEqual(groq_adapter.repair_webm_duration(self.honest), self.honest)

    def test_returns_untouched_bytes_when_unparseable(self):
        for payload in (b"", b"not a webm at all", b"\x1a\x45\xdf\xa3\xff\xff"):
            self.assertEqual(groq_adapter.repair_webm_duration(payload), payload)

    @patch("groq_adapter.time.sleep")
    @patch("groq_adapter.requests.post")
    def test_transcribe_repairs_webm_before_upload(self, mock_post, mock_sleep):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"text": "repaired"}
        mock_post.return_value = mock_resp

        result = groq_adapter.transcribe(_fake_webm(986249.875, self.ticks), api_key="gsk_valid")

        self.assertEqual(result, "repaired")
        uploaded = mock_post.call_args.kwargs["files"]["file"][1]
        self.assertAlmostEqual(_declared_ms(uploaded), 10080.0, places=1)
        mock_sleep.assert_not_called()

    @patch("groq_adapter.time.sleep")
    @patch("groq_adapter.requests.post")
    def test_transcribe_leaves_other_containers_alone(self, mock_post, mock_sleep):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"text": "wav"}
        mock_post.return_value = mock_resp

        wav = _fake_webm(986249.875, self.ticks)
        groq_adapter.transcribe(wav, mime_type="audio/wav", api_key="gsk_valid")

        self.assertEqual(mock_post.call_args.kwargs["files"]["file"][1], wav)


class TestGroqAdapter(unittest.TestCase):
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

    def test_normalize_model(self):
        self.assertEqual(groq_adapter.normalize_model(None), "whisper-large-v3-turbo")
        self.assertEqual(groq_adapter.normalize_model(""), "whisper-large-v3-turbo")
        self.assertEqual(groq_adapter.normalize_model("whisper-v3-turbo"), "whisper-large-v3-turbo")
        self.assertEqual(groq_adapter.normalize_model("whisper-large-v3-turbo"), "whisper-large-v3-turbo")
        self.assertEqual(groq_adapter.normalize_model("whisper-large-v3"), "whisper-large-v3")
        self.assertEqual(groq_adapter.normalize_model("custom-model"), "custom-model")

    def test_extension_for_mime(self):
        self.assertEqual(groq_adapter.extension_for_mime("audio/webm"), "webm")
        self.assertEqual(groq_adapter.extension_for_mime("audio/webm;codecs=opus"), "webm")
        self.assertEqual(groq_adapter.extension_for_mime("audio/mp4"), "mp4")
        self.assertEqual(groq_adapter.extension_for_mime("audio/m4a"), "m4a")
        self.assertEqual(groq_adapter.extension_for_mime("audio/wav"), "wav")
        self.assertEqual(groq_adapter.extension_for_mime("unknown/format"), "webm")

    def test_get_and_save_api_key(self):
        # Initial state: None
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(groq_adapter.get_api_key())

            # Save key
            groq_adapter.save_api_key("gsk_test123")
            self.assertEqual(groq_adapter.get_api_key(), "gsk_test123")

            # Explicit key overrides saved
            self.assertEqual(groq_adapter.get_api_key("gsk_override"), "gsk_override")

            # Clear key
            groq_adapter.clear_api_key()
            self.assertIsNone(groq_adapter.get_api_key())

    def test_env_api_key(self):
        with patch.dict(os.environ, {"GROQ_API_KEY": "gsk_from_env"}):
            self.assertEqual(groq_adapter.get_api_key(), "gsk_from_env")

    def test_transcribe_missing_key(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ValueError) as ctx:
                groq_adapter.transcribe(b"fake audio bytes")
            self.assertIn("Groq API key not configured", str(ctx.exception))

    def test_transcribe_empty_bytes(self):
        with self.assertRaises(ValueError) as ctx:
            groq_adapter.transcribe(b"")
        self.assertIn("No audio data provided", str(ctx.exception))

    @patch("groq_adapter.requests.post")
    def test_transcribe_success_requests(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"text": "Hello, this is agent hub."}
        mock_post.return_value = mock_resp

        result = groq_adapter.transcribe(
            b"test audio data",
            mime_type="audio/webm",
            api_key="gsk_valid",
            model="whisper-v3-turbo",
        )
        self.assertEqual(result, "Hello, this is agent hub.")
        mock_post.assert_called_once()
        _, kwargs = mock_post.call_args
        self.assertIn("Authorization", kwargs["headers"])
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer gsk_valid")
        self.assertEqual(kwargs["data"]["model"], "whisper-large-v3-turbo")

    @patch("groq_adapter.requests.post")
    def test_transcribe_error_401(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 401
        mock_resp.json.return_value = {"error": {"message": "Invalid API key"}}
        mock_post.return_value = mock_resp

        with self.assertRaises(ValueError) as ctx:
            groq_adapter.transcribe(
                b"test audio data",
                api_key="gsk_bad",
            )
        self.assertIn("Invalid Groq API key", str(ctx.exception))

    @staticmethod
    def response(status_code, payload):
        resp = MagicMock()
        resp.status_code = status_code
        resp.text = json.dumps(payload)
        resp.json.return_value = payload
        resp.headers = {"x-groq-id": "req-test"}
        return resp

    @patch("groq_adapter.time.sleep")
    @patch("groq_adapter.requests.post")
    def test_transcribe_retries_transient_500(self, mock_post, mock_sleep):
        mock_post.side_effect = [
            self.response(500, {"error": {"message": "Internal Server Error"}}),
            self.response(200, {"text": "Recovered after retry"}),
        ]

        result = groq_adapter.transcribe(b"test audio data", api_key="gsk_valid")

        self.assertEqual(result, "Recovered after retry")
        self.assertEqual(mock_post.call_count, 2)
        mock_sleep.assert_called_once()

    @patch("groq_adapter.time.sleep")
    @patch("groq_adapter.requests.post")
    def test_transcribe_retries_rate_limit_then_succeeds(self, mock_post, mock_sleep):
        mock_post.side_effect = [
            self.response(429, {"error": {"message": "Rate limit reached"}}),
            self.response(200, {"text": "After the rate limit"}),
        ]

        result = groq_adapter.transcribe(b"test audio data", api_key="gsk_valid")

        self.assertEqual(result, "After the rate limit")
        self.assertEqual(mock_post.call_count, 2)

    @patch("groq_adapter.time.sleep")
    @patch("groq_adapter.requests.post")
    def test_transcribe_gives_up_after_max_attempts(self, mock_post, mock_sleep):
        mock_post.return_value = self.response(500, {"error": {"message": "Internal Server Error"}})

        with self.assertRaises(groq_adapter.GroqTransientError) as ctx:
            groq_adapter.transcribe(b"test audio data", api_key="gsk_valid")

        self.assertIn("500", str(ctx.exception))
        self.assertIn("temporarily unavailable", str(ctx.exception))
        self.assertEqual(mock_post.call_count, groq_adapter.MAX_ATTEMPTS)

    @patch("groq_adapter.time.sleep")
    @patch("groq_adapter.requests.post")
    def test_transcribe_does_not_retry_client_errors(self, mock_post, mock_sleep):
        mock_post.return_value = self.response(400, {"error": {"message": "could not process file"}})

        with self.assertRaises(ValueError):
            groq_adapter.transcribe(b"test audio data", api_key="gsk_valid")

        self.assertEqual(mock_post.call_count, 1)
        mock_sleep.assert_not_called()

    def test_retry_delay_honors_retry_after(self):
        resp = MagicMock()
        resp.headers = {"Retry-After": "3"}
        self.assertEqual(groq_adapter._retry_delay(0, resp), 3.0)

    def test_retry_delay_backs_off_with_jitter(self):
        for attempt in range(6):
            delay = groq_adapter._retry_delay(attempt)
            ceiling = min(groq_adapter.MAX_BACKOFF, 1.0 * (2 ** attempt)) * 1.15
            self.assertGreater(delay, 0)
            self.assertLessEqual(delay, ceiling)


if __name__ == "__main__":
    unittest.main()
