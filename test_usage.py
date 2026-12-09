"""Usage windows come from three different provider shapes; none may hide another."""
from __future__ import annotations

import http.client
import io
import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

HARNESS_ROOT = (Path(__file__).resolve().parent / "agent-harness")
sys.path.insert(0, str(HARNESS_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import server  # noqa: E402
import usage  # noqa: E402


def response(payload, status=200):
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
    handle = io.BytesIO(body)
    handle.status = status
    return handle


CREDITS = {
    "credits": {"belowThreshold": False, "creditThreshold": 0, "monthlyCredits": 31.0, "purchasedCredits": 0, "freeCredits": 1.5},
    "windowLimits": {
        "limited": True,
        "exceeded": None,
        "fiveHour": {"used": 2.0, "cap": 14, "exceeded": False, "resetAt": 1790005327179},
        "weekly": {"used": 5.8, "cap": 35, "exceeded": False, "resetAt": 1790353226560},
    },
}

AGY_OUTPUT = (
    "Gemini Models\tWeekly Limit Remaining\t18%\t2026-09-23T06:13:27Z\n"
    "Gemini Models\tFive Hour Limit Remaining\t56%\t2026-09-21T18:42:32Z\n"
    "Claude and GPT models\tWeekly Limit Remaining\t89%\t2026-09-24T17:23:24Z\n"
    "Claude and GPT models\tFive Hour Limit Remaining\t100%\t2026-09-21T19:30:19Z\n"
)


class FakeProcess:
    """Stand-in for `codex app-server`: reads requests, replays canned JSON-RPC lines."""

    def __init__(self, lines):
        self.stdin = io.StringIO()
        self.stdout = iter(lines)
        self.terminated = False
        self.killed = False

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True

    def wait(self, timeout=None):
        return 0


def codex_lines(result):
    return [
        json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"userAgent": "probe"}}),
        json.dumps({"jsonrpc": "2.0", "id": 2, **result}),
    ]


class UsageProbeTests(unittest.TestCase):
    def setUp(self):
        usage._wait_for_refresh()
        usage._cache.clear()
        usage._refresh_inflight.clear()

    def tearDown(self):
        usage._wait_for_refresh()
        usage._cache.clear()
        usage._refresh_inflight.clear()

    def test_iso_accepts_seconds_and_milliseconds(self):
        self.assertEqual(usage._iso(1790005327), "2026-09-21T15:42:07Z")
        self.assertEqual(usage._iso(1790005327179), "2026-09-21T15:42:07Z")
        self.assertIsNone(usage._iso(None))
        self.assertIsNone(usage._iso("not a time"))
        self.assertEqual(usage._iso("2026-09-23T06:13:27Z"), "2026-09-23T06:13:27Z")

    def test_command_code_reports_both_windows_and_credits(self):
        with mock.patch.object(usage.urllib.request, "urlopen", return_value=response(CREDITS)):
            result = usage.probe_command_code()
        windows = {item["key"]: item for item in result["groups"][0]["windows"]}
        self.assertEqual(set(windows), {"5h", "weekly"})
        self.assertAlmostEqual(windows["5h"]["remainingPercent"], 85.7, places=1)
        self.assertEqual(windows["5h"]["resetsAt"], "2026-09-21T15:42:07Z")
        self.assertEqual(windows["weekly"]["windowMinutes"], 10080)
        self.assertIn("32.50", result["note"])

    def test_command_code_sends_a_user_agent_cloudflare_accepts(self):
        captured = {}

        def capture(request, timeout=None):
            captured["agent"] = request.get_header("User-agent")
            return response(CREDITS)

        with mock.patch.object(usage.urllib.request, "urlopen", side_effect=capture):
            usage.probe_command_code()
        self.assertTrue(captured["agent"] and "urllib" not in captured["agent"].lower())

    def test_command_code_rejects_missing_credentials(self):
        with mock.patch.object(usage, "COMMAND_CODE_AUTH", Path("/nonexistent/auth.json")):
            with self.assertRaises(ValueError) as caught:
                usage.probe_command_code()
        self.assertIn("command-code status", str(caught.exception))

    def test_command_code_retries_one_dropped_connection(self):
        attempts = []

        def flaky(request, timeout=None):
            attempts.append(request)
            if len(attempts) == 1:
                raise urllib.error.URLError(ConnectionResetError("connection reset by peer"))
            return response(CREDITS)

        with mock.patch.object(usage.urllib.request, "urlopen", side_effect=flaky), \
             mock.patch.object(usage.time, "sleep"):
            result = usage.probe_command_code()
        self.assertEqual(len(attempts), 2)
        self.assertEqual(len(result["groups"][0]["windows"]), 2)

    def test_command_code_gives_up_after_one_retry(self):
        with mock.patch.object(usage.urllib.request, "urlopen", side_effect=urllib.error.URLError("down")) as call, \
             mock.patch.object(usage.time, "sleep"):
            with self.assertRaises(ValueError) as caught:
                usage.probe_command_code()
        self.assertEqual(call.call_count, 2)
        self.assertIn("unreachable", str(caught.exception))

    def test_codex_reads_primary_and_secondary_windows(self):
        payload = {"result": {"rateLimits": {
            "planType": "plus",
            "primary": {"usedPercent": 18, "resetsAt": 1790005327, "windowDurationMins": 300},
            "secondary": {"usedPercent": 62, "resetsAt": 1790353226, "windowDurationMins": 10080},
        }}}
        process = FakeProcess(codex_lines(payload))
        with mock.patch.object(usage, "_binary", return_value="/usr/bin/codex"), \
             mock.patch.object(usage.subprocess, "Popen", return_value=process):
            result = usage.probe_codex()
        windows = {item["key"]: item for item in result["groups"][0]["windows"]}
        self.assertEqual(windows["5h"]["remainingPercent"], 82.0)
        self.assertEqual(windows["weekly"]["usedPercent"], 62.0)
        self.assertEqual(windows["weekly"]["resetsAt"], "2026-09-25T16:20:26Z")
        self.assertEqual(result["plan"], "plus")
        self.assertTrue(process.terminated)

    def test_codex_primary_weekly_window_is_labelled_by_duration(self):
        payload = {"result": {"rateLimits": {"primary": {
            "usedPercent": 78, "resetsAt": 1790353226, "windowDurationMins": 10080,
        }}}}
        process = FakeProcess(codex_lines(payload))
        with mock.patch.object(usage, '_binary', return_value='/usr/bin/codex'), \
             mock.patch.object(usage.subprocess, 'Popen', return_value=process):
            result = usage.probe_codex()
        window = result['groups'][0]['windows'][0]
        self.assertEqual((window['key'], window['label'], window['windowMinutes']), ('weekly', 'Weekly', 10080))

    def test_codex_reports_a_dead_login_instead_of_a_raw_error(self):
        payload = {"error": {"code": -32603, "message": "failed to fetch codex rate limits: GET https://chatgpt.com/backend-api/wham/usage failed: 401 Unauthorized; body={...\"code\":\"token_revoked\"}"}}
        process = FakeProcess(codex_lines(payload))
        with mock.patch.object(usage, "_binary", return_value="/usr/bin/codex"), \
             mock.patch.object(usage.subprocess, "Popen", return_value=process):
            with self.assertRaises(ValueError) as caught:
                usage.probe_codex()
        self.assertIn("codex login", str(caught.exception))

    def test_antigravity_groups_its_two_model_families(self):
        result = usage.parse_antigravity(AGY_OUTPUT)
        self.assertEqual([group["name"] for group in result["groups"]], ["Gemini Models", "Claude and GPT models"])
        gemini = {item["key"]: item for item in result["groups"][0]["windows"]}
        self.assertEqual(gemini["weekly"]["remainingPercent"], 18.0)
        self.assertEqual(gemini["5h"]["remainingPercent"], 56.0)
        self.assertEqual(gemini["weekly"]["resetsAt"], "2026-09-23T06:13:27Z")

    def test_antigravity_rejects_output_without_windows(self):
        with self.assertRaises(ValueError):
            usage.parse_antigravity("no quota table here\n")

    def test_antigravity_probe_surfaces_the_cli_error(self):
        completed = mock.Mock(stdout="", stderr="quota service unavailable")
        with mock.patch.object(usage, "_binary", return_value="/usr/bin/agy"), \
             mock.patch.object(usage.subprocess, "run", return_value=completed):
            with self.assertRaises(ValueError) as caught:
                usage.probe_antigravity()
        self.assertIn("quota service unavailable", str(caught.exception))

    def test_claude_reports_its_session_and_week_windows(self):
        result = usage.parse_claude(
            "You are currently using your subscription to power your Claude Code usage\n\n"
            "Current session: 12.5% used · resets Oct 12, 4:39pm (Europe/Berlin)\n"
            "Current week (all models): 3% used · resets Oct 18, 12:59pm (Europe/Berlin)\n"
        )
        self.assertEqual([group["name"] for group in result["groups"]], ["Subscription"])
        windows = {item["key"]: item for item in result["groups"][0]["windows"]}
        self.assertEqual([window["key"] for window in result["groups"][0]["windows"]], ["5h", "weekly"])
        self.assertEqual(windows["5h"]["remainingPercent"], 87.5)
        self.assertEqual(windows["5h"]["usedPercent"], 12.5)
        self.assertEqual(windows["weekly"]["remainingPercent"], 97.0)
        self.assertTrue(windows["weekly"]["resetsAt"].endswith("Z"))

    def test_claude_rejects_output_without_windows(self):
        with self.assertRaises(ValueError):
            usage.parse_claude("no quota table here\n")

    def test_one_failing_provider_does_not_hide_the_others(self):
        with mock.patch.object(usage, "PROBES", (
            ("cmd", mock.Mock(side_effect=ValueError("command code exploded"))),
            ("codex", mock.Mock(side_effect=ValueError("codex exploded"))),
            ("agy", lambda: usage.parse_antigravity(AGY_OUTPUT)),
        )):
            data = usage.snapshot(refresh=True)
        agents = {agent["agent"]: agent for agent in data["agents"]}
        self.assertFalse(agents["cmd"]["ok"])
        self.assertIn("command code exploded", agents["cmd"]["error"])
        self.assertTrue(agents["agy"]["ok"])
        self.assertEqual(len(agents["agy"]["groups"]), 2)
        self.assertNotIn("Traceback", json.dumps(data))

    def test_snapshot_caches_until_forced(self):
        probe = mock.Mock(return_value=usage.parse_antigravity(AGY_OUTPUT))
        with mock.patch.object(usage, "PROBES", (("agy", probe),)):
            usage.snapshot(refresh=True)
            usage.snapshot()
            self.assertEqual(probe.call_count, 1)
            usage.snapshot(refresh=True)
            self.assertEqual(probe.call_count, 2)

    def test_failures_are_retried_sooner_than_successes(self):
        failing = mock.Mock(side_effect=ValueError("agy is down"))
        with mock.patch.object(usage, "PROBES", (("agy", failing),)):
            usage.snapshot(refresh=True)
            self.assertFalse(usage._cache["agy"]["ok"])
            usage.snapshot()
            self.assertEqual(failing.call_count, 1)
            usage._cache["agy"]["at"] -= usage.FAILURE_TTL + 1
            stale = usage.snapshot()
            self.assertFalse(stale["agents"][0]["ok"])
            self.assertTrue(usage._wait_for_refresh())
            self.assertEqual(failing.call_count, 2)
            self.assertFalse(usage.snapshot()["agents"][0]["ok"])

    def test_cache_ttl_defaults_are_five_minutes_and_one_minute(self):
        self.assertEqual(usage.CACHE_TTL, 300.0)
        self.assertEqual(usage.FAILURE_TTL, 60.0)

    def test_claude_probe_disables_mcp_and_session_persistence(self):
        completed = mock.Mock(
            stdout="Current session: 10% used · resets Oct 12, 4:39pm (Europe/Berlin)\n",
            stderr="",
        )
        with mock.patch.object(usage, "_binary", return_value="/usr/bin/claude"), \
             mock.patch.object(usage.subprocess, "run", return_value=completed) as run:
            result = usage.probe_claude()
        self.assertEqual(result["groups"][0]["windows"][0]["remainingPercent"], 90.0)
        argv = run.call_args.args[0]
        self.assertEqual(argv[:3], ["/usr/bin/claude", "-p", "/usage"])
        self.assertIn("--strict-mcp-config", argv)
        self.assertIn("--mcp-config", argv)
        self.assertEqual(argv[argv.index("--mcp-config") + 1], '{"mcpServers":{}}')
        self.assertIn("--no-session-persistence", argv)
        self.assertNotIn("--disable-slash-commands", argv)

    def test_antigravity_probe_isolates_home_to_disable_mcp(self):
        completed = mock.Mock(stdout=AGY_OUTPUT, stderr="")
        seen_mcp = {}

        def fake_run(argv, **kwargs):
            home = Path(kwargs["env"]["HOME"])
            seen_mcp["cfg"] = json.loads((home / ".gemini" / "config" / "mcp_config.json").read_text(encoding="utf-8"))
            seen_mcp["token_link"] = (home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token").is_symlink()
            return completed

        with tempfile.TemporaryDirectory(prefix="agy-usage-home-") as fake_home:
            home = Path(fake_home)
            cli = home / ".gemini" / "antigravity-cli"
            (cli / "cache").mkdir(parents=True)
            (cli / "antigravity-oauth-token").write_text("tok", encoding="utf-8")
            with mock.patch.dict("os.environ", {"HOME": str(home)}), \
                 mock.patch.object(usage, "_binary", return_value="/usr/bin/agy"), \
                 mock.patch.object(usage.subprocess, "run", side_effect=fake_run):
                result = usage.probe_antigravity()
        self.assertEqual(len(result["groups"]), 2)
        self.assertEqual(seen_mcp["cfg"], {"mcpServers": {}})
        self.assertTrue(seen_mcp["token_link"])

    def test_snapshot_stale_while_revalidate_returns_cached_and_deduplicates_refresh(self):
        first_payload = usage.parse_antigravity(AGY_OUTPUT)
        updated_output = AGY_OUTPUT.replace("56%", "91%")
        second_payload = usage.parse_antigravity(updated_output)
        started = threading.Event()
        release = threading.Event()
        calls = 0

        def probe():
            nonlocal calls
            calls += 1
            if calls == 1:
                return first_payload
            started.set()
            release.wait(timeout=5)
            return second_payload

        with mock.patch.object(usage, "PROBES", (("agy", probe),)):
            cold = usage.snapshot()
            self.assertEqual(calls, 1)
            self.assertEqual(cold["agents"][0]["groups"][0]["windows"][1]["remainingPercent"], 56.0)

            # Expire cache; subsequent calls must return stale immediately and trigger 1 bg refresh.
            usage._cache["agy"]["at"] -= usage.CACHE_TTL + 1
            t0 = time.monotonic()
            stale1 = usage.snapshot()
            stale2 = usage.snapshot()
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 0.5)
            self.assertEqual(stale1["agents"][0]["groups"][0]["windows"][1]["remainingPercent"], 56.0)
            self.assertEqual(stale2["agents"][0]["groups"][0]["windows"][1]["remainingPercent"], 56.0)
            self.assertTrue(started.wait(timeout=2))
            self.assertEqual(calls, 2)

            release.set()
            self.assertTrue(usage._wait_for_refresh())
            fresh = usage.snapshot()
            self.assertEqual(fresh["agents"][0]["groups"][0]["windows"][1]["remainingPercent"], 91.0)
            self.assertEqual(calls, 2)


class UsageRouteTests(unittest.TestCase):
    def setUp(self):
        self.httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3)

    def request(self, path):
        connection = http.client.HTTPConnection(*self.httpd.server_address, timeout=5)
        try:
            connection.request("GET", path)
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def test_usage_route_passes_refresh_through(self):
        payload = {"agents": [], "fetchedAt": None}
        with mock.patch.object(server.usage, "snapshot", return_value=payload) as snapshot:
            self.assertEqual(self.request("/api/usage")[1], payload)
            snapshot.assert_called_once_with(refresh=False)
            self.request("/api/usage?refresh=1")
            snapshot.assert_called_with(refresh=True)

    def test_usage_shell_assets_are_served(self):
        for path, kind in (("/usage-ui.js", "javascript"), ("/usage-ui.css", "css")):
            connection = http.client.HTTPConnection(*self.httpd.server_address, timeout=5)
            try:
                connection.request("GET", path)
                response = connection.getresponse()
                self.assertEqual(response.status, 200)
                self.assertIn(kind, response.getheader("Content-Type"))
                self.assertTrue(response.read())
            finally:
                connection.close()


if __name__ == "__main__":
    unittest.main()
