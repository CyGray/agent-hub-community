"""Management Hub integration: URL selection, start-on-tap, and the HTTP routes.

Nothing here spawns the real launcher or touches the task database. The listener checks use
throwaway sockets so a developer's own Management Hub on 18420 is never disturbed.
"""
import http.client
import json
import pathlib
import socket
import threading
import unittest
from unittest import mock

import server


class PublicUrlTests(unittest.TestCase):
    def test_loopback_callers_use_the_bind_address(self):
        for host in ("", "127.0.0.1", "127.0.0.1:8787", "localhost", "localhost:8787", "[::1]:8787"):
            self.assertEqual(server.management_public_url(host), "http://127.0.0.1:18420/", host)

    def test_tailnet_callers_use_the_serve_https_port(self):
        for host in ("hub.example.invalid", "hub.example.invalid:8787"):
            self.assertEqual(
                server.management_public_url(host),
                "https://hub.example.invalid:8444/",
                host,
            )

    def test_ports_are_configurable(self):
        with mock.patch.object(server, "MANAGEMENT_PORT", 18411), \
             mock.patch.object(server, "MANAGEMENT_PUBLIC_PORT", 9443):
            self.assertEqual(server.management_public_url("127.0.0.1"), "http://127.0.0.1:18411/")
            self.assertEqual(server.management_public_url("host.example"), "https://host.example:9443/")


class ListeningTests(unittest.TestCase):
    @staticmethod
    def free_port():
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            return probe.getsockname()[1]

    def test_a_closed_port_is_not_running(self):
        self.assertFalse(server.management_listening(port=self.free_port(), timeout=0.2))

    def test_an_open_port_is_running(self):
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        try:
            self.assertTrue(server.management_listening(port=listener.getsockname()[1], timeout=0.5))
        finally:
            listener.close()


class StartTests(unittest.TestCase):
    def test_missing_launcher_fails_closed(self):
        with mock.patch.object(server, "MANAGEMENT_LAUNCHER", pathlib.Path("/nonexistent/run")):
            with self.assertRaises(RuntimeError):
                server.start_management()

    def test_launcher_uses_the_run_dispatcher_detached(self):
        with mock.patch.object(server.subprocess, "Popen") as popen:
            server.start_management()
        args, kwargs = popen.call_args
        self.assertEqual([args[0][0], *args[0][1:]], [str(server.MANAGEMENT_LAUNCHER), "management", "start"])
        # The Hub must not hold the launcher open or die with it.
        self.assertTrue(kwargs["start_new_session"])
        self.assertTrue(kwargs["close_fds"])


class EnsureTests(unittest.TestCase):
    def test_a_running_hub_is_never_launched_again(self):
        with mock.patch.object(server, "management_listening", return_value=True), \
             mock.patch.object(server, "start_management") as start:
            result = server.ensure_management("hub.example.invalid")
        start.assert_not_called()
        self.assertEqual(result, {
            "running": True,
            "started": False,
            "url": "https://hub.example.invalid:8444/",
        })

    def test_a_down_hub_is_started_and_then_confirmed(self):
        # Down for the first probe, up for every probe after the launcher runs.
        calls = []
        def listening(*args, **kwargs):
            calls.append(1)
            return len(calls) > 1
        with mock.patch.object(server, "management_listening", side_effect=listening), \
             mock.patch.object(server, "start_management") as start:
            result = server.ensure_management("127.0.0.1")
        start.assert_called_once()
        self.assertTrue(result["started"])
        self.assertEqual(result["url"], "http://127.0.0.1:18420/")

    def test_a_hub_that_never_comes_up_reports_failure(self):
        with mock.patch.object(server, "management_listening", return_value=False), \
             mock.patch.object(server, "MANAGEMENT_START_TIMEOUT", 0), \
             mock.patch.object(server, "start_management") as start:
            with self.assertRaises(RuntimeError):
                server.ensure_management("127.0.0.1")
        start.assert_called_once()


class RouteTests(unittest.TestCase):
    def setUp(self):
        self.httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3)

    def request(self, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection(*self.httpd.server_address, timeout=3)
        try:
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            return response.status, json.loads(response.read() or b"{}")
        finally:
            connection.close()

    def test_status_reports_the_url_without_starting_anything(self):
        with mock.patch.object(server, "management_listening", return_value=False), \
             mock.patch.object(server, "start_management") as start:
            status, body = self.request("GET", "/api/management", headers={"Host": "hub.example.invalid"})
        start.assert_not_called()
        self.assertEqual(status, 200)
        self.assertEqual(body, {
            "running": False,
            "started": False,
            "url": "https://hub.example.invalid:8444/",
        })

    def test_ensure_starts_and_reports_where_to_redirect(self):
        with mock.patch.object(server, "ensure_management", return_value={"running": True, "started": True, "url": "http://127.0.0.1:18420/"}) as ensure:
            status, body = self.request(
                "POST", "/api/management/ensure", b"{}", {"Content-Type": "application/json"}
            )
        ensure.assert_called_once_with(f"127.0.0.1:{self.httpd.server_address[1]}")
        self.assertEqual(status, 200)
        self.assertEqual(body["url"], "http://127.0.0.1:18420/")

    def test_a_failed_start_is_a_bad_gateway_not_a_bad_request(self):
        with mock.patch.object(server, "ensure_management", side_effect=RuntimeError("did not start")):
            status, body = self.request(
                "POST", "/api/management/ensure", b"{}", {"Content-Type": "application/json"}
            )
        self.assertEqual(status, 502)
        self.assertIn("did not start", body["error"])

    def test_an_untrusted_host_cannot_start_the_hub(self):
        with mock.patch.object(server, "ensure_management") as ensure:
            status, _ = self.request(
                "POST", "/api/management/ensure", b"{}",
                {"Content-Type": "application/json", "Host": "evil.example"},
            )
        self.assertEqual(status, 403)
        ensure.assert_not_called()


if __name__ == "__main__":
    unittest.main()
