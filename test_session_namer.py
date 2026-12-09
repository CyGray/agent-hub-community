from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

HARNESS_ROOT = (Path(__file__).resolve().parent / "agent-harness")
sys.path.insert(0, str(HARNESS_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import conversations  # noqa: E402
import harness  # noqa: E402
import session_namer  # noqa: E402


class SessionNamerUnitTests(unittest.TestCase):
    def setUp(self):
        self.environment = mock.patch.dict("os.environ", {}, clear=False)
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.addCleanup(session_namer._CACHE.clear)
        self.addCleanup(session_namer.reset_circuit_breaker)
        session_namer._CACHE.clear()
        session_namer.reset_circuit_breaker()

    def test_normalize_returns_dash_separated_names(self):
        self.assertEqual(session_namer.normalize("fix-login-redirect"), "fix-login-redirect")
        self.assertEqual(session_namer.normalize("`Fix-Login-Redirect.`"), "fix-login-redirect")
        self.assertEqual(session_namer.normalize("Name: fix_login_redirect"), "fix-login-redirect")
        self.assertEqual(session_namer.normalize("  \n  session name: fix-login-redirect\n"), "fix-login-redirect")

    def test_normalize_caps_words_and_length(self):
        self.assertEqual(session_namer.normalize("fix-login-redirect-loop"), "fix-login-redirect")
        name = session_namer.normalize("supercalifragilistic expialidocious antidisestablishmentarianism")
        self.assertLessEqual(len(name), session_namer.NAME_LENGTH)
        self.assertLessEqual(len(name.split("-")), session_namer.NAME_WORDS)
        self.assertFalse(name.endswith("-"))

    def test_normalize_rejects_prose_and_generic_single_words(self):
        self.assertIsNone(session_namer.normalize(""))
        self.assertIsNone(session_namer.normalize("I cannot help with that"))
        self.assertIsNone(session_namer.normalize("Here is a name: the export"))
        self.assertIsNone(session_namer.normalize("Let me know how it goes"))
        self.assertIsNone(session_namer.normalize("agent"))
        self.assertIsNone(session_namer.normalize("session"))
        self.assertIsNone(session_namer.normalize("../../etc/passwd"))

    def test_models_come_from_environment(self):
        self.assertEqual(session_namer.models(), tuple(
            (model, "low") for model in session_namer.DEFAULT_MODELS
        ))
        with mock.patch.dict("os.environ", {"AGENT_HUB_SESSION_NAMER_MODELS": "z-ai/glm-5.3-flash:high, bad model, google/gemini-3.5-flash"}):
            self.assertEqual(
                session_namer.models(),
                (("z-ai/glm-5.3-flash", "high"), ("google/gemini-3.5-flash", "low")),
            )

    def test_disabled_by_environment(self):
        with mock.patch.dict("os.environ", {"AGENT_HUB_SESSION_NAMER": "off"}):
            self.assertFalse(session_namer.enabled())
            with mock.patch.object(session_namer, "ask") as ask:
                self.assertIsNone(session_namer.decide("Add a dark mode toggle"))
                ask.assert_not_called()
        self.assertTrue(session_namer.enabled())

    def test_command_is_headless_and_session_less(self):
        argv = session_namer.command("/usr/bin/agy", "gemini-4-hydrogen-low", "low", "name it")
        self.assertEqual(argv[0], "/usr/bin/agy")
        self.assertEqual(argv[argv.index("-p") + 1], "name it")
        self.assertEqual(argv[argv.index("--model") + 1], "gemini-4-hydrogen-low")
        self.assertEqual(argv[argv.index("--effort") + 1], "low")
        self.assertEqual(argv[argv.index("--output-format") + 1], "text")
        self.assertIn("--disable-slash-commands", argv)
        self.assertNotIn("-t", argv)

        cmd_argv = session_namer.command("/usr/bin/cmdc", "deepseek/deepseek-v4.1-flash", "low", "name it")
        self.assertEqual(cmd_argv[0], "/usr/bin/cmdc")
        self.assertIn("--print=name it", cmd_argv)
        self.assertIn("--no-session", cmd_argv)
        self.assertIn("--permission-mode", cmd_argv)
        self.assertEqual(cmd_argv[cmd_argv.index("--effort") + 1], "low")

    def test_model_entries_default_to_agy_and_support_mixed_providers(self):
        self.assertEqual(
            session_namer.model_entries(),
            (("agy", "gemini-4-hydrogen-low", "low"),),
        )
        with mock.patch.dict(
            "os.environ",
            {"AGENT_HUB_SESSION_NAMER_MODELS": "agy:gemini-4-hydrogen-low:low,cmd:deepseek/deepseek-v4.1-flash:medium"},
        ):
            self.assertEqual(
                session_namer.model_entries(),
                (
                    ("agy", "gemini-4-hydrogen-low", "low"),
                    ("cmd", "deepseek/deepseek-v4.1-flash", "medium"),
                ),
            )

    def test_decide_falls_through_models_that_fail(self):
        replies = []

        def ask(_executable, model, _effort, _text, _timeout, provider=None):
            replies.append((provider, model))
            if model == "a/one":
                return None
            return "fix-login-loop"

        with mock.patch.dict("os.environ", {"AGENT_HUB_SESSION_NAMER_MODELS": "a/one,b/two"}):
            with mock.patch.object(session_namer, "executable", return_value="/usr/bin/cmdc"), \
                 mock.patch.object(session_namer, "ask", side_effect=ask):
                self.assertEqual(session_namer.decide("Fix the login redirect loop"), "fix-login-loop")
        self.assertEqual(replies, [("cmd", "a/one"), ("cmd", "b/two")])

    def test_decide_returns_none_when_every_model_fails(self):
        with mock.patch.object(session_namer, "executable", return_value="/usr/bin/agy"), \
             mock.patch.object(session_namer, "ask", return_value=None):
            self.assertIsNone(session_namer.decide("Fix the login redirect loop"))

    def test_uses_the_harness_cli_resolution_and_environment(self):
        success = mock.Mock(returncode=0, stdout="fix-login-redirect\n", stderr="")
        with mock.patch.object(session_namer.harness, "agent_executable", return_value="/opt/agy") as resolve, \
             mock.patch.object(session_namer.harness, "agent_environment", return_value={"PATH": "/opt", "HOME": "/nonexistent"}) as environment, \
             mock.patch.object(session_namer.subprocess, "run", return_value=success) as run:
            self.assertEqual(session_namer.decide("Fix the login redirect loop"), "fix-login-redirect")

        resolve.assert_called_once_with("agy")
        environment.assert_called_once_with("agy")
        self.assertEqual(run.call_args.kwargs["env"]["PATH"], "/opt")
        self.assertEqual(run.call_args.args[0][0], "/opt/agy")

    def test_isolated_agy_environment_disables_mcp_servers(self):
        with tempfile.TemporaryDirectory(prefix="agy-fake-home-") as fake_home:
            home = Path(fake_home)
            real_cli = home / ".gemini" / "antigravity-cli"
            (real_cli / "cache").mkdir(parents=True)
            (real_cli / "antigravity-oauth-token").write_text("token", encoding="utf-8")
            (real_cli / "cache" / "onboarding.json").write_text("{}", encoding="utf-8")
            with session_namer._isolated_agy_environment({"HOME": str(home), "PATH": "/usr/bin"}) as env:
                isolated = Path(env["HOME"])
                self.assertNotEqual(isolated, home)
                mcp_cfg = json.loads((isolated / ".gemini" / "config" / "mcp_config.json").read_text(encoding="utf-8"))
                self.assertEqual(mcp_cfg, {"mcpServers": {}})
                self.assertTrue((isolated / ".gemini" / "antigravity-cli" / "antigravity-oauth-token").is_symlink())
                self.assertTrue((isolated / ".gemini" / "antigravity-cli" / "cache" / "onboarding.json").is_symlink())

    def test_decide_returns_none_without_a_cli(self):
        with mock.patch.object(session_namer, "executable", return_value=None), \
             mock.patch.object(session_namer, "ask") as ask:
            self.assertIsNone(session_namer.decide("Fix the login redirect loop"))
            ask.assert_not_called()

    def test_decide_caches_a_decided_name(self):
        with mock.patch.object(session_namer, "executable", return_value="/usr/bin/agy"), \
             mock.patch.object(session_namer, "ask", return_value="parse-csv-export") as ask:
            self.assertEqual(session_namer.decide("Add a CSV export"), "parse-csv-export")
            self.assertEqual(session_namer.decide("Add a CSV export"), "parse-csv-export")
            ask.assert_called_once()

    def test_ask_survives_timeouts_and_failures(self):
        with mock.patch.object(session_namer.subprocess, "run", side_effect=subprocess.TimeoutExpired("cmdc", 1)):
            self.assertIsNone(session_namer.ask("/usr/bin/cmdc", "a/one", "low", "name it", 1))
        failure = mock.Mock(returncode=4, stdout="", stderr="Error: 403 MODEL_NOT_IN_PLAN")
        with mock.patch.object(session_namer.subprocess, "run", return_value=failure):
            self.assertIsNone(session_namer.ask("/usr/bin/cmdc", "a/one", "low", "name it", 1))
        success = mock.Mock(returncode=0, stdout="fix-login-redirect\n", stderr="")
        with mock.patch.object(session_namer.subprocess, "run", return_value=success):
            self.assertEqual(session_namer.ask("/usr/bin/cmdc", "a/one", "low", "name it", 1), "fix-login-redirect\n")

    def test_circuit_breaker_opens_provider_wide_on_credit_and_auth_errors(self):
        clock = [1000.0]
        credit_error = mock.Mock(returncode=10, stdout="", stderr="Insufficient credits")
        cmd_ok = mock.Mock(returncode=0, stdout="fix-auth-flow\n", stderr="")

        with mock.patch.object(session_namer.time, "monotonic", side_effect=lambda: clock[0]), \
             mock.patch.object(session_namer.harness, "agent_executable", side_effect=lambda p: f"/usr/bin/{p}"), \
             mock.patch.object(session_namer.harness, "agent_environment", return_value={"PATH": "/usr/bin", "HOME": "/nonexistent"}):
            with mock.patch.dict("os.environ", {"AGENT_HUB_SESSION_NAMER_MODELS": "agy:gemini-4-hydrogen-low,agy:gemini-3.8-flash-low"}), \
                 mock.patch.object(session_namer.subprocess, "run", return_value=credit_error) as run:
                # First call fails on model 1 -> opens provider-wide breaker so model 2 is skipped immediately.
                self.assertIsNone(session_namer.decide("Prompt one"))
                self.assertEqual(run.call_count, 1)
                # Subsequent call skips agy completely in 0ms without spawning subprocess.
                self.assertIsNone(session_namer.decide("Prompt two"))
                self.assertEqual(run.call_count, 1)

            # A different provider (cmd fallback) is NOT blocked by agy's provider breaker.
            with mock.patch.dict("os.environ", {"AGENT_HUB_SESSION_NAMER_MODELS": "agy:gemini-4-hydrogen-low,cmd:deepseek/deepseek-v4.1-flash"}), \
                 mock.patch.object(session_namer.subprocess, "run", return_value=cmd_ok) as run:
                self.assertEqual(session_namer.decide("Prompt three"), "fix-auth-flow")
                self.assertEqual(run.call_count, 1)
                self.assertEqual(run.call_args.args[0][0], "/usr/bin/cmd")

            # After cooldown expires, agy is tried again and success clears the breaker.
            clock[0] += session_namer.CREDIT_AUTH_COOLDOWN + 1
            agy_ok = mock.Mock(returncode=0, stdout="fix-billing-page\n", stderr="")
            with mock.patch.dict("os.environ", {"AGENT_HUB_SESSION_NAMER_MODELS": "agy:gemini-4-hydrogen-low"}), \
                 mock.patch.object(session_namer.subprocess, "run", return_value=agy_ok) as run:
                self.assertEqual(session_namer.decide("Prompt four"), "fix-billing-page")
                self.assertEqual(run.call_count, 1)
                self.assertEqual(session_namer.circuit_breaker_state(), {"providers": {}, "models": {}})

    def test_circuit_breaker_opens_on_consecutive_timeouts_and_recovers(self):
        clock = [500.0]
        with mock.patch.object(session_namer.time, "monotonic", side_effect=lambda: clock[0]), \
             mock.patch.object(session_namer.harness, "agent_executable", return_value="/usr/bin/agy"), \
             mock.patch.object(session_namer.harness, "agent_environment", return_value={"PATH": "/usr/bin", "HOME": "/nonexistent"}), \
             mock.patch.dict("os.environ", {"AGENT_HUB_SESSION_NAMER_MODELS": "agy:gemini-4-hydrogen-low,agy:gemini-3.8-flash-low"}):
            # 1st timeout on primary falls through to backup; breaker stays closed (threshold is 2).
            with mock.patch.object(
                session_namer.subprocess, "run",
                side_effect=[
                    subprocess.TimeoutExpired("agy", 1),
                    mock.Mock(returncode=0, stdout="fallback-one\n", stderr=""),
                ],
            ) as run:
                self.assertEqual(session_namer.decide("First prompt"), "fallback-one")
                self.assertEqual(run.call_count, 2)

            # 2nd consecutive timeout on primary opens primary's 5-min breaker.
            with mock.patch.object(
                session_namer.subprocess, "run",
                side_effect=[
                    subprocess.TimeoutExpired("agy", 1),
                    mock.Mock(returncode=0, stdout="fallback-two\n", stderr=""),
                ],
            ) as run:
                self.assertEqual(session_namer.decide("Second prompt"), "fallback-two")
                self.assertEqual(run.call_count, 2)

            # While breaker is open, primary is skipped (subprocess.run called only once for backup).
            with mock.patch.object(
                session_namer.subprocess, "run",
                return_value=mock.Mock(returncode=0, stdout="fallback-three\n", stderr=""),
            ) as run:
                self.assertEqual(session_namer.decide("Third prompt"), "fallback-three")
                self.assertEqual(run.call_count, 1)
                self.assertIn("gemini-3.8-flash-low", run.call_args.args[0])

            # Advance past 5-min timeout cooldown -> primary is tried again and resets on success.
            clock[0] += session_namer.TIMEOUT_COOLDOWN + 1
            with mock.patch.object(
                session_namer.subprocess, "run",
                return_value=mock.Mock(returncode=0, stdout="primary-recovered\n", stderr=""),
            ) as run:
                self.assertEqual(session_namer.decide("Fourth prompt"), "primary-recovered")
                self.assertEqual(run.call_count, 1)
                self.assertIn("gemini-4-hydrogen-low", run.call_args.args[0])
                self.assertEqual(session_namer.circuit_breaker_state(), {"providers": {}, "models": {}})

    def test_reset_circuit_breaker_clears_open_state(self):
        with mock.patch.object(session_namer.harness, "agent_executable", return_value="/usr/bin/agy"), \
             mock.patch.object(session_namer.harness, "agent_environment", return_value={"PATH": "/usr/bin", "HOME": "/nonexistent"}), \
             mock.patch.object(session_namer.subprocess, "run", return_value=mock.Mock(returncode=1, stdout="", stderr="401 unauthorized")):
            self.assertIsNone(session_namer.decide("Blocked prompt"))
        self.assertTrue(session_namer.circuit_breaker_state()["providers"])
        session_namer.reset_circuit_breaker()
        self.assertEqual(session_namer.circuit_breaker_state(), {"providers": {}, "models": {}})


class AgentNamedSessionTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(session_namer._CACHE.clear)
        session_namer._CACHE.clear()
        self.temp = tempfile.TemporaryDirectory(prefix="agent-hub-namer-")
        root = Path(self.temp.name)
        self.root = root
        self.project = root / "project"
        self.project.mkdir()
        paths = {
            "state": root / "state",
            "logs": root / "logs",
            "worktrees": root / "worktrees",
            "locks": root / "session-locks",
            "scx": root / "scx",
            "sagy": root / "sagy",
            "sag": root / "sag",
            "scmd": root / "scmd",
            "scc": root / "scc",
            "sclaude": root / "sclaude",
            "claude-projects": root / "claude-projects",
            "native": root / "native-sessions",
        }
        self.paths = paths
        self.path_patchers = [
            mock.patch.object(harness, "DB_PATH", paths["state"] / "tasks.sqlite3"),
            mock.patch.object(harness, "STATE_DIR", paths["state"]),
            mock.patch.object(harness, "LOG_DIR", paths["logs"]),
            mock.patch.object(harness, "WORKTREE_ROOT", paths["worktrees"]),
            mock.patch.object(harness, "SESSION_LOCK_DIR", paths["locks"]),
            mock.patch.object(conversations, "SCX_DIR", paths["scx"]),
            mock.patch.object(conversations, "SAGY_DIR", paths["sagy"]),
            mock.patch.object(conversations, "SAG_DIR", paths["sag"]),
            mock.patch.object(conversations, "SCMD_DIR", paths["scmd"]),
            mock.patch.object(conversations, "SCC_DIR", paths["scc"]),
            mock.patch.object(conversations, "SCLAUDE_DIR", paths["sclaude"]),
            mock.patch.object(conversations, "CLAUDE_PROJECTS_DIR", paths["claude-projects"]),
            mock.patch.object(conversations, "NATIVE_DIR", paths["native"]),
            mock.patch.object(conversations, "NATIVE_INDEX", paths["native"] / "session_index.jsonl"),
            mock.patch.object(conversations, "tmux_panes", return_value=[]),
            mock.patch.object(conversations, "tmux_session_state", return_value="absent"),
            mock.patch.object(conversations, "send_terminal_text"),
            mock.patch.object(conversations, "send_terminal_prompt"),
            mock.patch.object(conversations, "ensure_default_caveman"),
        ]
        self.addCleanup(self.temp.cleanup)
        for patcher in self.path_patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.decide = mock.patch.object(conversations.session_namer, "decide", return_value="fix-login-redirect")
        self.decide_mock = self.decide.start()
        self.addCleanup(self.decide.stop)

        harness.init_db()
        conversations.init()
        with harness.db() as db:
            db.execute(
                "INSERT INTO projects(id, name, path, default_branch, created_at) VALUES (?, ?, ?, ?, ?)",
                ("test-project", "Test project", str(self.project), "main", harness.now()),
            )

    def write_native(self, native_id, project=None):
        path = self.paths["native"] / "2026" / ("session-" + native_id + ".jsonl")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "timestamp": "2026-01-01T00:00:00.000Z",
            "type": "session_meta",
            "payload": {"session_id": native_id, "cwd": str(project or self.project)},
        }) + "\n", encoding="utf-8")
        return path

    def write_scx(self, name, native_id, project=None):
        self.paths["scx"].mkdir(parents=True, exist_ok=True)
        (self.paths["scx"] / (name + ".json")).write_text(json.dumps({
            "agent": "codex",
            "name": name,
            "tmux_session": name,
            "codex_session_id": native_id,
            "codex_display_name": name,
            "project": str(project or self.project),
            "created_at": harness.now(),
            "last_resumed_at": harness.now(),
            "mode": "yolo",
        }), encoding="utf-8")

    def seed_task(self, agent="cmd", prompt="Fix the login redirect loop"):
        task_id = "task-" + uuid.uuid4().hex[:8]
        created_at = harness.now()
        with harness.db() as db:
            db.execute(
                """INSERT INTO tasks(id,project_id,project_path,agent,prompt,created_at,finished_at,status,
                                     read_only,permission_mode,log_path)
                   VALUES (?,?,?,?,?,?,?,'finished',0,'yolo',?)""",
                (task_id, "test-project", str(self.project), agent, prompt, created_at, created_at,
                 str(self.paths["logs"] / (task_id + ".log"))),
            )
        return task_id

    def wait_for_naming(self, task_id, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not conversations.naming_pending(task_id):
                return
            time.sleep(0.01)
        self.fail("session naming did not finish")

    def reserved_name(self, task_id):
        with harness.db() as db:
            row = db.execute("SELECT session_name FROM conversation_meta WHERE task_id=?", (task_id,)).fetchone()
        return row["session_name"] if row else None

    @staticmethod
    def create_payload(name, prompt="Fix the login redirect loop", agent="codex", request_id="namer-create-0001"):
        return {
            "projectId": "test-project",
            "agent": agent,
            "name": name,
            "mode": "direct",
            "readOnly": False,
            "permissionMode": "yolo",
            "prompt": prompt,
            "requestId": request_id,
        }

    def test_agent_named_codex_create_uses_the_decided_name(self):
        native_id = str(uuid.uuid4())
        created = []

        def run_scx(arguments, project):
            created.append((arguments, project))
            self.write_native(native_id)
            self.write_scx(arguments[1], native_id)

        with mock.patch.object(conversations, "run_scx", side_effect=run_scx):
            result = conversations.mutate(None, "create", self.create_payload("auto"))

        self.assertEqual(created[0][0][:2], ["new", "fix-login-redirect"])
        self.assertEqual(result["id"], "scx-" + native_id)
        self.assertEqual(result["scx_name"], "fix-login-redirect")
        self.assertEqual(result["session_name"], "fix-login-redirect")
        self.assertTrue((self.paths["scx"] / "fix-login-redirect.json").is_file())
        with harness.db() as db:
            row = db.execute("SELECT session_name FROM conversation_requests WHERE id=?", ("namer-create-0001",)).fetchone()
        self.assertEqual(row["session_name"], "fix-login-redirect")

    def test_agent_named_terminal_create_uses_the_decided_name(self):
        created = []

        def run_terminal(agent, arguments, project, env=None):
            created.append((agent, arguments))
            self.paths["scmd"].mkdir(parents=True, exist_ok=True)
            (self.paths["scmd"] / (arguments[1] + ".json")).write_text(json.dumps({
                "agent": "cmd",
                "name": arguments[1],
                "tmux_session": arguments[1],
                "native_session_id": "cmd-native-1",
                "display_name": arguments[1],
                "project": str(project),
                "created_at": harness.now(),
                "last_resumed_at": harness.now(),
                "mode": arguments[2][2:],
            }), encoding="utf-8")

        with mock.patch.object(conversations, "run_terminal", side_effect=run_terminal):
            result = conversations.mutate(None, "create", self.create_payload("auto", agent="cmd", request_id="namer-create-cmd"))

        self.assertEqual(created[0], ("cmd", ["new", "fix-login-redirect", "--yolo"]))
        self.assertEqual(result["terminal_runner"], "scc")
        self.assertEqual(result["session_name"], "fix-login-redirect")

    def test_retry_reuses_the_decided_name(self):
        native_id = str(uuid.uuid4())
        attempts = []

        def run_scx(arguments, project):
            attempts.append(arguments)
            if len(attempts) == 1:
                raise RuntimeError("scx: Codex executable not found")
            self.write_native(native_id)
            self.write_scx(arguments[1], native_id)

        payload = self.create_payload("auto", request_id="namer-create-retry")
        with mock.patch.object(conversations, "run_scx", side_effect=run_scx):
            with self.assertRaisesRegex(RuntimeError, "Codex executable"):
                conversations.mutate(None, "create", payload)
            result = conversations.mutate(None, "create", payload)

        self.assertEqual([arguments[1] for arguments in attempts], ["fix-login-redirect", "fix-login-redirect"])
        self.decide_mock.assert_called_once()
        self.assertEqual(result["scx_name"], "fix-login-redirect")

    def test_namer_failure_falls_back_to_a_three_word_slug(self):
        self.decide_mock.return_value = None
        native_id = str(uuid.uuid4())
        created = []

        def run_scx(arguments, project):
            created.append(arguments)
            self.write_native(native_id)
            self.write_scx(arguments[1], native_id)

        payload = self.create_payload("auto", prompt="Fix the login redirect loop", request_id="namer-create-fallback")
        with mock.patch.object(conversations, "run_scx", side_effect=run_scx):
            result = conversations.mutate(None, "create", payload)

        self.assertEqual(created[0][1], "fix-the-login")
        self.assertEqual(result["scx_name"], "fix-the-login")

    def test_hub_task_reserves_the_agent_name_for_its_terminal_record(self):
        native_id = "cmd-native-reserved"
        prompts = []

        def decide(prompt, timeout=None):
            prompts.append(prompt)
            return "login-redirect-loop"

        with mock.patch.object(conversations.session_namer, "decide", side_effect=decide):
            with mock.patch.object(harness, "create_task", side_effect=lambda *args, **kwargs: {
                "id": task_id, "project_id": "test-project", "project_path": str(self.project),
            }):
                task_id = self.seed_task()
                result = conversations.mutate(None, "create", {
                    "projectId": "test-project", "agent": "cmd", "name": None, "mode": None,
                    "readOnly": False, "permissionMode": "yolo",
                    "prompt": "Fix the login redirect loop", "requestId": "namer-create-hub",
                })
        self.assertEqual(result["id"], task_id)

        self.wait_for_naming(task_id)
        self.assertEqual(prompts, ["Fix the login redirect loop"])
        self.assertEqual(self.reserved_name(task_id), "login-redirect-loop")

        harness.update_task(task_id, native_session_id=native_id)
        conversations.discover()

        state_file = self.paths["scmd"] / "login-redirect-loop.json"
        self.assertTrue(state_file.is_file())
        state = json.loads(state_file.read_text())
        self.assertEqual(state["name"], "login-redirect-loop")
        self.assertEqual(state["tmux_session"], "login-redirect-loop")
        self.assertEqual(state["native_session_id"], native_id)
        self.assertEqual(conversations.get(task_id)["session_name"], "login-redirect-loop")

    def test_the_decided_name_is_what_the_hub_displays(self):
        task_id = self.seed_task(prompt="Fix the login redirect loop")
        harness.update_task(task_id, native_session_id="cmd-native-titled")
        conversations.reserve_session_name(task_id, "Fix the login redirect loop")
        self.wait_for_naming(task_id)
        conversations.discover()

        session = conversations.get(task_id)
        self.assertEqual(session["session_name"], "fix-login-redirect")
        self.assertEqual(session["title"], "fix-login-redirect")
        state = json.loads((self.paths["scmd"] / "fix-login-redirect.json").read_text())
        self.assertEqual(state["display_name"], "fix-login-redirect")

    def test_a_session_the_namer_could_not_name_is_labelled_by_its_slug(self):
        self.decide_mock.return_value = None
        task_id = self.seed_task(prompt="Fix the login redirect loop")
        harness.update_task(task_id, native_session_id="cmd-native-slug-title")
        conversations.reserve_session_name(task_id, "Fix the login redirect loop")
        self.wait_for_naming(task_id)
        conversations.discover()

        session = conversations.get(task_id)
        self.assertEqual(session["session_name"], "fix-the-login-redirect-loop")
        self.assertEqual(session["title"], "fix-the-login-redirect-loop")

    def test_a_manual_rename_outranks_the_decided_name(self):
        task_id = self.seed_task(prompt="Fix the login redirect loop")
        harness.update_task(task_id, native_session_id="cmd-native-renamed")
        conversations.reserve_session_name(task_id, "Fix the login redirect loop")
        self.wait_for_naming(task_id)
        conversations.discover()

        renamed = conversations.mutate(task_id, "rename", {"title": "Login redirect hunt"})
        self.assertEqual(renamed["title"], "Login redirect hunt")
        self.assertEqual(renamed["session_name"], "fix-login-redirect")

        conversations.discover()
        state = json.loads((self.paths["scmd"] / "fix-login-redirect.json").read_text())
        self.assertEqual(state["display_name"], "Login redirect hunt")
        self.assertEqual(conversations.get(task_id)["title"], "Login redirect hunt")

    def test_a_record_written_before_naming_is_relabelled_with_the_session_name(self):
        task_id = self.seed_task(prompt="Fix the login redirect loop")
        harness.update_task(task_id, native_session_id="cmd-native-legacy")
        self.paths["scmd"].mkdir(parents=True, exist_ok=True)
        state_file = self.paths["scmd"] / "legacy-session.json"
        state_file.write_text(json.dumps({
            "agent": "cmd",
            "name": "legacy-session",
            "tmux_session": "legacy-session",
            "native_session_id": "cmd-native-legacy",
            "display_name": "Fix the login redirect loop",
            "project": str(self.project),
            "created_at": harness.now(),
            "last_resumed_at": harness.now(),
            "mode": "yolo",
        }), encoding="utf-8")
        with harness.db() as db:
            db.execute("INSERT OR IGNORE INTO conversation_meta(task_id, scx_name, session_name) VALUES (?,?,?)",
                       (task_id, "legacy-session", "legacy-session"))

        conversations.discover()

        self.assertEqual(json.loads(state_file.read_text())["display_name"], "legacy-session")
        self.assertEqual(state_file.stat().st_mode & 0o777, 0o600)
        self.assertEqual(conversations.get(task_id)["title"], "legacy-session")

    def test_create_requests_wait_only_for_a_bounded_naming_budget(self):
        with mock.patch.object(conversations.session_namer, "decide", return_value="parse-csv-export") as decide:
            self.assertEqual(conversations.auto_session_name({"prompt": "Add a CSV export"}, None), "parse-csv-export")
        decide.assert_called_once_with("Add a CSV export", timeout=session_namer.REQUEST_TIMEOUT)

    def test_terminal_record_waits_while_the_name_is_being_decided(self):
        task_id = self.seed_task()
        harness.update_task(task_id, native_session_id="cmd-native-pending")
        conversations.mark_naming_pending(task_id, True)
        self.addCleanup(conversations.mark_naming_pending, task_id, False)

        conversations.discover()
        self.assertEqual(list(self.paths["scmd"].glob("*.json")), [])

        conversations.store_session_name(task_id, "waiting-name")
        conversations.mark_naming_pending(task_id, False)
        conversations.discover()
        self.assertEqual([path.stem for path in self.paths["scmd"].glob("*.json")], ["waiting-name"])

    def test_reserved_name_that_is_taken_gets_a_suffix(self):
        first = self.seed_task()
        second = self.seed_task()
        conversations.store_session_name(first, "shared-name")
        conversations.store_session_name(second, "shared-name")
        harness.update_task(first, native_session_id="cmd-native-first")
        harness.update_task(second, native_session_id="cmd-native-second")

        conversations.discover()

        self.assertEqual(
            sorted(path.stem for path in self.paths["scmd"].glob("*.json")),
            ["shared-name", "shared-name-2"],
        )
        self.assertEqual(self.reserved_name(second), "shared-name-2")

    def test_hub_creates_still_fall_back_to_the_slug_without_a_reservation(self):
        task_id = self.seed_task(prompt="Check out the running anti-gravity session")
        harness.update_task(task_id, native_session_id="cmd-native-slug")

        conversations.discover()

        self.assertEqual(
            [path.stem for path in self.paths["scmd"].glob("*.json")],
            ["check-out-the-running-anti"],
        )


if __name__ == "__main__":
    unittest.main()
