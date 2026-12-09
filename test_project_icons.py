"""Tests for project icon and logo discovery and resolution."""
import json
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(1, str(Path(__file__).resolve().parent / "agent-harness"))
import conversations
import server


class ProjectIconResolutionTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory(prefix="hub-icon-test-")
        self.root = Path(self.temp_dir.name)
        conversations.clear_project_icon_cache()

    def tearDown(self):
        conversations.clear_project_icon_cache()
        self.temp_dir.cleanup()

    def test_explicit_hub_icon_file(self):
        hub_dir = self.root / ".hub"
        hub_dir.mkdir(parents=True)
        icon = hub_dir / "icon.png"
        icon.write_bytes(b"png-data")
        # Also create a lower priority public logo
        pub_dir = self.root / "public"
        pub_dir.mkdir()
        (pub_dir / "logo.png").write_bytes(b"pub-logo")

        found = conversations.resolve_project_icon(self.root)
        self.assertEqual(found, icon.resolve())

    def test_hub_json_config(self):
        custom_dir = self.root / "assets" / "branding"
        custom_dir.mkdir(parents=True)
        custom_icon = custom_dir / "custom.svg"
        custom_icon.write_text("<svg></svg>", encoding="utf-8")

        config = self.root / ".hub.json"
        config.write_text(json.dumps({"icon": "assets/branding/custom.svg"}), encoding="utf-8")

        found = conversations.resolve_project_icon(self.root)
        self.assertEqual(found, custom_icon.resolve())

    def test_package_json_config(self):
        custom_dir = self.root / "media"
        custom_dir.mkdir(parents=True)
        custom_icon = custom_dir / "brand.png"
        custom_icon.write_bytes(b"brand-png")

        pkg = self.root / "package.json"
        pkg.write_text(json.dumps({"name": "test-app", "icon": "media/brand.png"}), encoding="utf-8")

        found = conversations.resolve_project_icon(self.root)
        self.assertEqual(found, custom_icon.resolve())

    def test_nextjs_app_router_icon(self):
        app_dir = self.root / "app"
        app_dir.mkdir(parents=True)
        icon = app_dir / "icon.png"
        icon.write_bytes(b"app-icon")

        found = conversations.resolve_project_icon(self.root)
        self.assertEqual(found, icon.resolve())

    def test_public_logo_and_favicons(self):
        pub_dir = self.root / "public"
        pub_dir.mkdir(parents=True)
        fav = pub_dir / "favicon.ico"
        fav.write_bytes(b"fav-data")

        found = conversations.resolve_project_icon(self.root)
        self.assertEqual(found, fav.resolve())

        # When public/logo.png exists, it takes precedence over favicon
        logo = pub_dir / "logo.png"
        logo.write_bytes(b"logo-data")
        conversations.clear_project_icon_cache()
        found_logo = conversations.resolve_project_icon(self.root)
        self.assertEqual(found_logo, logo.resolve())

    def test_mobile_web_flutter_icons(self):
        web_icons = self.root / "web" / "icons"
        web_icons.mkdir(parents=True)
        icon_192 = web_icons / "Icon-192.png"
        icon_192.write_bytes(b"icon-192")

        found = conversations.resolve_project_icon(self.root)
        self.assertEqual(found, icon_192.resolve())

    def test_no_icon_returns_none(self):
        self.assertIsNone(conversations.resolve_project_icon(self.root))
        self.assertIsNone(conversations.resolve_project_icon(None))
        self.assertIsNone(conversations.resolve_project_icon("/nonexistent/path"))

    def test_path_traversal_prevention(self):
        outside_file = Path(tempfile.gettempdir()) / "outside-leak.png"
        outside_file.write_bytes(b"leaked")
        try:
            config = self.root / ".hub.json"
            config.write_text(json.dumps({"icon": "../../../../../tmp/outside-leak.png"}), encoding="utf-8")
            self.assertIsNone(conversations.resolve_project_icon(self.root))
        finally:
            outside_file.unlink(missing_ok=True)

    def test_malformed_config_and_symlink_escape_are_ignored(self):
        config = self.root / ".hub.json"
        config.write_text("{broken", encoding="utf-8")
        conversations.clear_project_icon_cache()
        self.assertIsNone(conversations.resolve_project_icon(self.root))

        outside = Path(self.temp_dir.name).parent / (self.root.name + "-outside.png")
        outside.write_bytes(b"outside")
        try:
            config.write_text(json.dumps({"icon": "outside.png"}), encoding="utf-8")
            (self.root / "outside.png").symlink_to(outside)
            conversations.clear_project_icon_cache()
            self.assertIsNone(conversations.resolve_project_icon(self.root))
        finally:
            outside.unlink(missing_ok=True)


class ProjectIconHttpTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory(prefix="hub-icon-http-")
        self.root = Path(self.temp_dir.name)
        icon = self.root / ".hub" / "icon.svg"
        icon.parent.mkdir()
        icon.write_text("<svg></svg>", encoding="utf-8")
        conversations.clear_project_icon_cache()

    def tearDown(self):
        conversations.clear_project_icon_cache()
        self.temp_dir.cleanup()

    def request(self, path):
        class Stream(io.BytesIO):
            def close(self):
                pass

        class RequestSocket:
            def __init__(self):
                self.input = Stream(f"GET {path} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n".encode())
                self.output = Stream()

            def settimeout(self, _timeout):
                pass

            def makefile(self, mode, _buffering=None):
                return self.input if "r" in mode else self.output

            def sendall(self, data):
                self.output.write(data)

        request = RequestSocket()
        server.Handler(request, ("127.0.0.1", 0), object())
        status_headers, body = request.output.getvalue().split(b"\r\n\r\n", 1)
        status = int(status_headers.split(b" ", 2)[1])
        content_type = next(
            line.split(b": ", 1)[1].decode() for line in status_headers.split(b"\r\n")
            if line.lower().startswith(b"content-type:")
        )
        return status, body, content_type

    def test_project_listing_and_icon_routes(self):
        project = {"id": "demo", "name": "Demo", "path": str(self.root)}
        with mock.patch.object(server.harness, "list_projects", return_value=[project]), mock.patch.object(
            server.harness, "get_project", return_value=project
        ):
            status, body, _ = self.request("/api/projects")
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)[0]["icon_url"], "/api/projects/demo/icon")

            status, body, content_type = self.request("/api/projects/demo/icon")
            self.assertEqual((status, body, content_type), (200, b"<svg></svg>", "image/svg+xml"))


if __name__ == "__main__":
    unittest.main()
