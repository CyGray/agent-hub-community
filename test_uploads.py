"""Tests for image attachments: upload storage, server routes, and vision parsing."""

from __future__ import annotations

import base64
import json
import os
import struct
import tempfile
import threading
import unittest
import zlib
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from unittest import mock

import server
import uploads
import vision


def png_bytes(width: int = 8, height: int = 8, color: tuple = (220, 30, 30)) -> bytes:
    """A real, minimal PNG - magic bytes matter to the upload validator."""
    raw = bytearray()
    for _ in range(height):
        raw.append(0)
        for _ in range(width):
            raw.extend(color)

    def chunk(tag: bytes, payload: bytes) -> bytes:
        return (
            struct.pack(">I", len(payload))
            + tag
            + payload
            + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)
        )

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(bytes(raw), 9))
        + chunk(b"IEND", b"")
    )


class TestUploadStore(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.project = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_sniff_identifies_supported_formats(self):
        self.assertEqual(uploads.sniff_suffix(png_bytes()), ".png")
        self.assertEqual(uploads.sniff_suffix(b"\xff\xd8\xff\xe0rest"), ".jpg")
        self.assertEqual(uploads.sniff_suffix(b"GIF89a...."), ".gif")
        self.assertEqual(uploads.sniff_suffix(b"RIFF\x00\x00\x00\x00WEBPVP8 "), ".webp")
        self.assertEqual(uploads.sniff_suffix(b"BM\x00\x00"), ".bmp")
        self.assertEqual(uploads.sniff_suffix(b"II*\x00"), ".tiff")

    def test_sniff_refuses_non_images(self):
        # A ".png" that is really markup must never be stored and served back.
        self.assertIsNone(uploads.sniff_suffix(b"<html><script>alert(1)</script>"))
        self.assertIsNone(uploads.sniff_suffix(b""))
        self.assertIsNone(uploads.sniff_suffix(b"RIFF\x00\x00\x00\x00AVI "))

    def test_store_writes_inside_the_project(self):
        stored = uploads.store(self.project, "proj-1", "My Photo.PNG", png_bytes())
        self.assertEqual(stored["path"], f"assets/upload/{stored['name']}")
        self.assertEqual(stored["url"], f"/api/uploads/proj-1/{stored['name']}")
        self.assertEqual(stored["mime"], "image/png")
        self.assertEqual(stored["bytes"], len(png_bytes()))
        self.assertTrue(uploads.upload_dir(self.project).joinpath(stored["name"]).is_file())
        self.assertIn("my-photo", stored["name"])
        self.assertTrue(stored["name"].endswith(".png"))

    def test_store_rejects_empty_oversize_and_disguised_content(self):
        with self.assertRaises(ValueError):
            uploads.store(self.project, "proj-1", "a.png", b"")
        with self.assertRaises(ValueError):
            uploads.store(self.project, "proj-1", "a.png", b"\x89PNG\r\n\x1a\n" + b"x" * (uploads.MAX_UPLOAD_BYTES))
        with self.assertRaises(ValueError):
            uploads.store(self.project, "proj-1", "evil.png", b"<html>nope</html>")
        # Nothing was left behind by the refused uploads.
        self.assertFalse(uploads.upload_dir(self.project).exists())

    def test_slug_is_safe_and_bounded(self):
        # Only the last path component survives, so a client name cannot inject a directory.
        self.assertEqual(uploads.slug("../../etc/passwd"), "passwd")
        self.assertEqual(uploads.slug("My Photo (1).PNG"), "my-photo-1")
        self.assertEqual(uploads.slug(""), "image")
        self.assertLessEqual(len(uploads.slug("a" * 400)), 40)

    def test_resolve_accepts_a_stored_file(self):
        stored = uploads.store(self.project, "proj-1", "shot.png", png_bytes())
        resolved = uploads.resolve(self.project, stored["name"])
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved.read_bytes(), png_bytes())

    def test_resolve_refuses_traversal_missing_and_bad_names(self):
        uploads.store(self.project, "proj-1", "shot.png", png_bytes())
        (self.project / "secret.png").write_bytes(png_bytes())
        for name in ("../secret.png", "../../secret.png", "..", "/etc/passwd", "", "no.png", "a" * 200 + ".png"):
            self.assertIsNone(uploads.resolve(self.project, name), name)

    def test_resolve_refuses_a_symlink_out_of_the_project(self):
        outside = Path(self.temp.name).parent / "outside-secret.png"
        outside.write_bytes(png_bytes())
        self.addCleanup(lambda: outside.unlink(missing_ok=True))
        directory = uploads.upload_dir(self.project)
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "linked.png").symlink_to(outside)
        self.assertIsNone(uploads.resolve(self.project, "linked.png"))


class TestUploadEndpoints(unittest.TestCase):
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
        self.temp = tempfile.TemporaryDirectory()
        self.project = Path(self.temp.name)
        self.project_patch = mock.patch.object(
            server.harness, "get_project", lambda project_id: {"id": project_id, "path": str(self.project)}
        )
        self.project_patch.start()

    def tearDown(self):
        self.project_patch.stop()
        self.temp.cleanup()

    def request(self, path, method="GET", body=None):
        url = f"http://127.0.0.1:{self.port}{path}"
        headers = {"Host": f"127.0.0.1:{self.port}", "Origin": f"http://127.0.0.1:{self.port}"}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = Request(url, data=data, headers=headers, method=method)
        try:
            with urlopen(request) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except HTTPError as error:
            return error.code, json.loads(error.read().decode("utf-8"))

    def raw_get(self, path):
        request = Request(
            f"http://127.0.0.1:{self.port}{path}",
            headers={"Host": f"127.0.0.1:{self.port}", "Origin": f"http://127.0.0.1:{self.port}"},
        )
        with urlopen(request) as response:
            return response.status, response.headers.get("Content-Type"), response.read()

    def upload(self, name="shot.png", data=None, project_id="proj-1"):
        return self.request(
            "/api/uploads",
            method="POST",
            body={
                "projectId": project_id,
                "name": name,
                "mime": "image/png",
                "data": "data:image/png;base64," + base64.b64encode(data or png_bytes()).decode("utf-8"),
            },
        )

    def test_upload_then_serve_round_trip(self):
        status, stored = self.upload()
        self.assertEqual(status, 201)
        self.assertTrue(stored["path"].startswith("assets/upload/"))

        status, content_type, body = self.raw_get(stored["url"])
        self.assertEqual(status, 200)
        self.assertEqual(content_type, "image/png")
        self.assertEqual(body, png_bytes())

    def test_upload_rejects_disguised_content(self):
        status, data = self.upload(name="evil.png", data=b"<html>alert(1)</html>")
        self.assertEqual(status, 400)
        self.assertIn("Only PNG", data["error"])

    def test_upload_requires_a_project(self):
        status, data = self.upload(project_id="")
        self.assertEqual(status, 400)
        self.assertIn("project", data["error"])

    def test_upload_rejects_an_unknown_project(self):
        with mock.patch.object(server.harness, "get_project", side_effect=ValueError("Unknown project: nope")):
            status, data = self.upload(project_id="nope")
        self.assertEqual(status, 400)
        self.assertIn("Unknown project", data["error"])

    def test_serving_refuses_traversal_and_unknown_files(self):
        # "/api/uploads/<project>/<name>" - an encoded traversal and a bare miss both 404.
        for path in ("/api/uploads/proj-1/%2e%2e%2fserver.py", "/api/uploads/proj-1/missing.png"):
            status, data = self.request(path)
            self.assertEqual(status, 404, path)

    def test_vision_returns_the_description(self):
        status, stored = self.upload()
        described = {"text": "A red square on white.", "model": vision.DEFAULT_MODELS[0][0], "described": True, "error": ""}
        with mock.patch.object(server.vision, "describe_image", return_value=described) as describe:
            status, data = self.request("/api/vision", method="POST", body={"projectId": "proj-1", "path": stored["path"]})
        self.assertEqual(status, 200)
        self.assertEqual(data["text"], "A red square on white.")
        self.assertTrue(data["described"])
        # The vision sub-agent is handed the resolved file, never the client's raw string.
        describe.assert_called_once()
        self.assertEqual(Path(describe.call_args.args[0]).name, stored["name"])

    def test_vision_degrades_when_the_model_is_unavailable(self):
        _, stored = self.upload()
        failed = {"text": "", "model": None, "described": False, "error": "The vision model is unavailable"}
        with mock.patch.object(server.vision, "describe_image", return_value=failed):
            status, data = self.request("/api/vision", method="POST", body={"projectId": "proj-1", "path": stored["path"]})
        # Best effort: the client still holds the stored path, so this is not a client error.
        self.assertEqual(status, 200)
        self.assertFalse(data["described"])

    def test_vision_rejects_an_unknown_stored_image(self):
        status, data = self.request("/api/vision", method="POST", body={"projectId": "proj-1", "path": "assets/upload/nope.png"})
        self.assertEqual(status, 400)
        self.assertIn("could not be found", data["error"])


class TestVisionAdapter(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.image = Path(self.temp.name) / "shot.png"
        self.image.write_bytes(png_bytes())

    def tearDown(self):
        self.temp.cleanup()

    def test_normalize_bounds_the_description(self):
        self.assertIsNone(vision.normalize(None))
        self.assertIsNone(vision.normalize("   \n  "))
        self.assertEqual(vision.normalize("A red square."), "A red square.")
        self.assertEqual(vision.normalize("a\n\n\n\nb"), "a\n\nb")
        bounded = vision.normalize("x" * (vision.DESCRIPTION_LIMIT + 500))
        self.assertEqual(len(bounded), vision.DESCRIPTION_LIMIT + 1)

    def test_missing_file_is_reported_not_raised(self):
        result = vision.describe_image(Path(self.temp.name) / "gone.png")
        self.assertFalse(result["described"])
        self.assertIn("not readable", result["error"])

    def test_disabled_vision_never_runs_a_model(self):
        with mock.patch.dict("os.environ", {"AGENT_HUB_VISION": "0"}), mock.patch.object(vision, "ask") as ask:
            result = vision.describe_image(self.image)
        self.assertFalse(result["described"])
        self.assertFalse(ask.called)

    def test_the_chain_falls_through_to_the_next_model(self):
        with mock.patch.object(vision, "executable", return_value="/bin/echo"), \
             mock.patch.object(vision, "ask", side_effect=[None, "A red square on white."]) as ask:
            result = vision.describe_image(self.image)
        self.assertTrue(result["described"])
        self.assertEqual(result["text"], "A red square on white.")
        self.assertEqual(result["model"], vision.DEFAULT_MODELS[1][0])
        self.assertEqual(ask.call_count, 2)

    def test_the_sub_agent_runs_in_an_empty_scratch_workspace(self):
        """A repository as the workspace makes the CLI explore it and, under a turn cap, answer nothing."""
        seen = {}

        def capture(path, model, effort, text, timeout, cwd):
            seen["cwd"] = cwd
            seen["entries"] = sorted(os.listdir(cwd))
            return "A red square."

        with mock.patch.object(vision, "executable", return_value="/bin/echo"), \
             mock.patch.object(vision, "ask", side_effect=capture):
            result = vision.describe_image(self.image)

        self.assertTrue(result["described"])
        self.assertNotEqual(Path(seen["cwd"]).resolve(), self.image.parent.resolve())
        # The image is copied in, not symlinked: read_file refuses a link that escapes the workspace.
        self.assertEqual(seen["entries"], [self.image.name])
        self.assertFalse(Path(seen["cwd"], self.image.name).is_symlink())
        # And the scratch directory is gone once the description is done.
        self.assertFalse(Path(seen["cwd"]).exists())

    def test_the_default_chain_pairs_each_model_with_a_supported_effort(self):
        # The V4 Flash vision experiment rejects "low", so effort is per model.
        for model, effort in vision.DEFAULT_MODELS:
            self.assertRegex(model, vision.MODEL_PATTERN)
            self.assertIn(effort, {"low", "medium", "high", "max"})

    def test_no_available_model_degrades_to_the_path_only(self):
        with mock.patch.object(vision, "executable", return_value="/bin/echo"), \
             mock.patch.object(vision, "ask", return_value=None):
            result = vision.describe_image(self.image)
        self.assertFalse(result["described"])
        self.assertTrue(result["error"])

    def test_an_unresolvable_cli_degrades_to_the_path_only(self):
        with mock.patch.object(vision, "executable", return_value=None):
            result = vision.describe_image(self.image)
        self.assertFalse(result["described"])


if __name__ == "__main__":
    unittest.main()
