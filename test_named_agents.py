from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent / "agent-harness"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import conversations  # noqa: E402
import harness  # noqa: E402


class NamedAgentDiscoveryTests(unittest.TestCase):
    def test_sag_and_scc_metadata_becomes_browser_terminal_conversations(self):
        with tempfile.TemporaryDirectory(prefix="agent-hub-named-") as root_name:
            root = Path(root_name)
            project = root / "project"
            project.mkdir()
            patches = [
                mock.patch.object(harness, "DB_PATH", root / "state/tasks.sqlite3"),
                mock.patch.object(harness, "STATE_DIR", root / "state"),
                mock.patch.object(harness, "LOG_DIR", root / "logs"),
                mock.patch.object(harness, "WORKTREE_ROOT", root / "worktrees"),
                mock.patch.object(harness, "SESSION_LOCK_DIR", root / "locks"),
                mock.patch.object(conversations, "SCX_DIR", root / "scx"),
                mock.patch.object(conversations, "SAGY_DIR", root / "sagy"),
                mock.patch.object(conversations, "SCMD_DIR", root / "scmd"),
                mock.patch.object(conversations, "SCLAUDE_DIR", root / "sclaude"),
                mock.patch.object(conversations, "CLAUDE_PROJECTS_DIR", root / "claude-projects"),
                mock.patch.object(conversations, "NATIVE_DIR", root / "native"),
                mock.patch.object(conversations, "NATIVE_INDEX", root / "native/index.jsonl"),
                mock.patch.object(conversations, "tmux_panes", return_value=[]),
            ]
            for patcher in patches:
                patcher.start()
            try:
                harness.init_db()
                conversations.init()
                with harness.db() as db:
                    db.execute(
                        "INSERT INTO projects(id,name,path,created_at) VALUES (?,?,?,?)",
                        ("project", "Project", str(project), harness.now()),
                    )
                for agent, directory, native_id in (
                    ("agy", conversations.SAGY_DIR, "agy-session-1"),
                    ("cmd", conversations.SCMD_DIR, "cmd-session-1"),
                ):
                    directory.mkdir()
                    (directory / (agent + ".json")).write_text(json.dumps({
                        "agent": agent,
                        "name": agent,
                        "tmux_session": agent,
                        "native_session_id": native_id,
                        "display_name": agent,
                        "project": str(project),
                        "created_at": harness.now(),
                        "last_resumed_at": harness.now(),
                        "mode": "safe",
                    }))

                conversations.discover()

                sag = conversations.get("sag-agy-session-1")
                scc = conversations.get("scc-cmd-session-1")
                self.assertEqual((sag["agent"], sag["terminal_runner"], sag["source"]), ("agy", "sag", "terminal"))
                self.assertEqual((scc["agent"], scc["terminal_runner"], scc["source"]), ("cmd", "scc", "terminal"))
                self.assertFalse(sag["error"])
                self.assertFalse(scc["error"])
                with mock.patch.object(conversations, "start_terminal") as start:
                    result = conversations.mutate("sag-agy-session-1", "sagy-start", {})
                    self.assertEqual(result["terminal_runner"], "sag")
                    start.assert_called_once()
                with mock.patch.object(conversations, "pause_terminal") as pause:
                    result = conversations.mutate("sag-agy-session-1", "sag-pause", {})
                    pause.assert_called_once()
                with mock.patch.object(conversations, "restart_terminal") as restart:
                    result = conversations.mutate("sag-agy-session-1", "sag-restart", {})
                    restart.assert_called_once()

                # Test scc runner and scmd / scmdc aliases
                with mock.patch.object(conversations, "start_terminal") as start:
                    result = conversations.mutate("scc-cmd-session-1", "scc-start", {})
                    self.assertEqual(result["terminal_runner"], "scc")
                    start.assert_called_once()
                with mock.patch.object(conversations, "pause_terminal") as pause:
                    result = conversations.mutate("scc-cmd-session-1", "scmd-pause", {})
                    pause.assert_called_once()
                with mock.patch.object(conversations, "restart_terminal") as restart:
                    result = conversations.mutate("scc-cmd-session-1", "scmdc-restart", {})
                    restart.assert_called_once()
            finally:
                for patcher in reversed(patches):
                    patcher.stop()

    def test_live_agent_native_id_rotation_verification(self):
        with tempfile.TemporaryDirectory(prefix="agent-hub-rotation-") as root_name:
            root = Path(root_name)
            project = root / "project"
            project.mkdir()
            patches = [
                mock.patch.object(harness, "DB_PATH", root / "state/tasks.sqlite3"),
                mock.patch.object(harness, "STATE_DIR", root / "state"),
                mock.patch.object(harness, "LOG_DIR", root / "logs"),
                mock.patch.object(harness, "WORKTREE_ROOT", root / "worktrees"),
                mock.patch.object(harness, "SESSION_LOCK_DIR", root / "locks"),
                mock.patch.object(conversations, "SCX_DIR", root / "scx"),
                mock.patch.object(conversations, "SAGY_DIR", root / "sagy"),
                mock.patch.object(conversations, "SAG_DIR", root / "sag"),
                mock.patch.object(conversations, "SCMD_DIR", root / "scmd"),
                mock.patch.object(conversations, "SCLAUDE_DIR", root / "sclaude"),
                mock.patch.object(conversations, "CLAUDE_PROJECTS_DIR", root / "claude-projects"),
                mock.patch.object(conversations, "SCC_DIR", root / "scc"),
                mock.patch.object(conversations, "NATIVE_DIR", root / "native"),
                mock.patch.object(conversations, "NATIVE_INDEX", root / "native/index.jsonl"),
            ]
            for patcher in patches:
                patcher.start()
            try:
                harness.init_db()
                conversations.init()
                with harness.db() as db:
                    db.execute(
                        "INSERT INTO projects(id,name,path,created_at) VALUES (?,?,?,?)",
                        ("project", "Project", str(project), harness.now()),
                    )
                conversations.SAGY_DIR.mkdir(parents=True, exist_ok=True)
                (conversations.SAGY_DIR / "test-session-hub.json").write_text(json.dumps({
                    "agent": "agy",
                    "name": "test-session-hub",
                    "tmux_session": "test-session-hub",
                    "native_session_id": "initial-uuid-1",
                    "display_name": "test-session-hub",
                    "project": str(project),
                    "created_at": harness.now(),
                    "last_resumed_at": harness.now(),
                    "mode": "safe",
                }))

                conversations.discover()
                task = conversations.get("sag-initial-uuid-1")
                self.assertIsNotNone(task)
                self.assertEqual(task["native_session_id"], "initial-uuid-1")

                # Simulate agy rotating conversation ID in live tmux pane 9999
                with mock.patch.object(conversations, "tmux_panes", return_value=[9999]), \
                     mock.patch.object(harness, "native_processes", return_value=[]), \
                     mock.patch.object(conversations, "live_agent_native_id", return_value="rotated-uuid-2"):
                    procs = conversations.terminal_native_processes(task)
                    self.assertEqual(procs, [9999])
                    # Verify task's native_session_id was synced
                    self.assertEqual(task["native_session_id"], "rotated-uuid-2")

                    # Verify SQLite database tasks row was updated
                    with harness.db() as db:
                        row = db.execute("SELECT native_session_id FROM tasks WHERE id=?", (task["id"],)).fetchone()
                        self.assertEqual(row["native_session_id"], "rotated-uuid-2")
            finally:
                for patcher in reversed(patches):
                    patcher.stop()

    def test_alias_state_dirs_discovered(self):
        with tempfile.TemporaryDirectory(prefix="agent-hub-alias-dirs-") as root_name:
            root = Path(root_name)
            project = root / "project"
            project.mkdir()
            patches = [
                mock.patch.object(harness, "DB_PATH", root / "state/tasks.sqlite3"),
                mock.patch.object(harness, "STATE_DIR", root / "state"),
                mock.patch.object(harness, "LOG_DIR", root / "logs"),
                mock.patch.object(harness, "WORKTREE_ROOT", root / "worktrees"),
                mock.patch.object(harness, "SESSION_LOCK_DIR", root / "locks"),
                mock.patch.object(conversations, "SCX_DIR", root / "scx"),
                mock.patch.object(conversations, "SAGY_DIR", root / "sagy"),
                mock.patch.object(conversations, "SAG_DIR", root / "sag"),
                mock.patch.object(conversations, "SCMD_DIR", root / "scmd"),
                mock.patch.object(conversations, "SCLAUDE_DIR", root / "sclaude"),
                mock.patch.object(conversations, "CLAUDE_PROJECTS_DIR", root / "claude-projects"),
                mock.patch.object(conversations, "SCC_DIR", root / "scc"),
                mock.patch.object(conversations, "NATIVE_DIR", root / "native"),
                mock.patch.object(conversations, "NATIVE_INDEX", root / "native/index.jsonl"),
                mock.patch.object(conversations, "tmux_panes", return_value=[]),
            ]
            for patcher in patches:
                patcher.start()
            try:
                harness.init_db()
                conversations.init()
                with harness.db() as db:
                    db.execute(
                        "INSERT INTO projects(id,name,path,created_at) VALUES (?,?,?,?)",
                        ("project", "Project", str(project), harness.now()),
                    )
                # Write to SAG_DIR (~/.local/state/sag) and SCC_DIR (~/.local/state/scc)
                conversations.SAG_DIR.mkdir(parents=True, exist_ok=True)
                conversations.SCC_DIR.mkdir(parents=True, exist_ok=True)
                (conversations.SAG_DIR / "alias-sag.json").write_text(json.dumps({
                    "agent": "agy",
                    "name": "alias-sag",
                    "tmux_session": "alias-sag",
                    "native_session_id": "sag-alias-session-1",
                    "display_name": "alias-sag",
                    "project": str(project),
                    "created_at": harness.now(),
                    "last_resumed_at": harness.now(),
                    "mode": "safe",
                }))
                (conversations.SCC_DIR / "alias-scc.json").write_text(json.dumps({
                    "agent": "cmd",
                    "name": "alias-scc",
                    "tmux_session": "alias-scc",
                    "native_session_id": "scc-alias-session-1",
                    "display_name": "alias-scc",
                    "project": str(project),
                    "created_at": harness.now(),
                    "last_resumed_at": harness.now(),
                    "mode": "safe",
                }))

                conversations.discover()

                sag = conversations.get("sag-sag-alias-session-1")
                scc = conversations.get("scc-scc-alias-session-1")
                self.assertIsNotNone(sag)
                self.assertIsNotNone(scc)
                self.assertEqual(sag["terminal_runner"], "sag")
                self.assertEqual(scc["terminal_runner"], "scc")
            finally:
                for patcher in reversed(patches):
                    patcher.stop()

    def test_scc_transcript_sync_and_messages_ignores_checkpoints(self):
        with tempfile.TemporaryDirectory(prefix="agent-hub-scc-sync-") as root_name:
            root = Path(root_name)
            fake_home = root / "fake_home"
            project = fake_home / "projects/my-app"
            project.mkdir(parents=True)
            patches = [
                mock.patch.object(harness, "DB_PATH", root / "state/tasks.sqlite3"),
                mock.patch.object(harness, "STATE_DIR", root / "state"),
                mock.patch.object(harness, "LOG_DIR", root / "logs"),
                mock.patch.object(harness, "WORKTREE_ROOT", root / "worktrees"),
                mock.patch.object(harness, "SESSION_LOCK_DIR", root / "locks"),
                mock.patch.object(conversations, "SCX_DIR", root / "scx"),
                mock.patch.object(conversations, "SAGY_DIR", root / "sagy"),
                mock.patch.object(conversations, "SAG_DIR", root / "sag"),
                mock.patch.object(conversations, "SCMD_DIR", root / "scmd"),
                mock.patch.object(conversations, "SCLAUDE_DIR", root / "sclaude"),
                mock.patch.object(conversations, "CLAUDE_PROJECTS_DIR", root / "claude-projects"),
                mock.patch.object(conversations, "SCC_DIR", root / "scc"),
                mock.patch.object(conversations, "NATIVE_DIR", root / "native"),
                mock.patch.object(conversations, "NATIVE_INDEX", root / "native/index.jsonl"),
                mock.patch.object(conversations, "tmux_panes", return_value=[]),
                mock.patch("pathlib.Path.home", return_value=fake_home),
            ]
            for patcher in patches:
                patcher.start()
            try:
                harness.init_db()
                conversations.init()
                with harness.db() as db:
                    db.execute(
                        "INSERT INTO projects(id,name,path,created_at) VALUES (?,?,?,?)",
                        ("my-app", "my-app", str(project), harness.now()),
                    )
                native_id = "cmd-uuid-12345"
                proj_dirname = str(project).strip("/").replace("/", "-")
                cmd_proj_dir = fake_home / ".commandcode/projects" / proj_dirname
                cmd_proj_dir.mkdir(parents=True)

                # Checkpoint file that sorts BEFORE the jsonl file alphabetically
                (cmd_proj_dir / f"{native_id}.checkpoints.jsonl").write_text(
                    json.dumps({"id": "chk-1", "turnNumber": 1, "prompt": "test prompt"}) + "\n"
                )
                # Actual message log
                lines = [
                    json.dumps({"type": "session", "version": 3, "id": native_id, "cwd": str(project)}),
                    json.dumps({"type": "message", "id": "m1", "message": {"role": "user", "content": [{"type": "text", "text": "Fix the header component"}]}}),
                    json.dumps({"type": "message", "id": "m2", "message": {"role": "assistant", "content": [{"type": "text", "text": "Header component fixed."}]}}),
                ]
                (cmd_proj_dir / f"{native_id}.jsonl").write_text("\n".join(lines) + "\n")

                conversations.SCMD_DIR.mkdir(parents=True, exist_ok=True)
                (conversations.SCMD_DIR / "my-session.json").write_text(json.dumps({
                    "agent": "cmd",
                    "name": "my-session",
                    "tmux_session": "my-session",
                    "native_session_id": native_id,
                    "display_name": "my-session",
                    "project": str(project),
                    "created_at": harness.now(),
                    "last_resumed_at": harness.now(),
                    "mode": "safe",
                }))

                conversations.discover()
                task_id = "scc-" + native_id
                task = conversations.get(task_id)
                self.assertIsNotNone(task)
                self.assertEqual(task["agent"], "cmd")
                self.assertEqual(task["terminal_runner"], "scc")

                msgs = conversations.messages(task_id)
                roles = [m["role"] for m in msgs["messages"]]
                self.assertIn("user", roles)
                self.assertIn("assistant", roles)
                user_msg = next(m for m in msgs["messages"] if m["role"] == "user")
                self.assertEqual(user_msg["text"], "Fix the header component")
                asst_msg = next(m for m in msgs["messages"] if m["role"] == "assistant")
                self.assertEqual(asst_msg["text"], "Header component fixed.")
            finally:
                for patcher in reversed(patches):
                    patcher.stop()

    def test_cmd_transcript_lookup_is_project_scoped(self):
        # Command Code slugs an uppercase project path to a kebab/lowercase dir;
        # a case-preserving rewrite misses it and used to fall back to a global
        # filename search that could bind another project's transcript.
        self.assertEqual(
            conversations.cmd_project_slug("/home/operator/agent-worktrees/sample-trader/task-1"),
            "home-operator-agent-worktrees-sample-trader-task-1",
        )
        with tempfile.TemporaryDirectory(prefix="agent-hub-cmd-path-") as root_name:
            root = Path(root_name)
            fake_home = root / "fake_home"
            project = fake_home / "worktrees/sample-trader/task-1"
            project.mkdir(parents=True)
            foreign = fake_home / "projects/example-project"
            foreign.mkdir(parents=True)
            with mock.patch("pathlib.Path.home", return_value=fake_home):
                cmd_root = fake_home / ".commandcode/projects"
                own_dir = cmd_root / conversations.cmd_project_slug(str(project))
                own_dir.mkdir(parents=True)
                own = own_dir / "own-id.jsonl"
                own.write_text(json.dumps({"type": "session", "id": "own-id", "cwd": str(project)}) + "\n")
                foreign_dir = cmd_root / conversations.cmd_project_slug(str(foreign))
                foreign_dir.mkdir(parents=True)
                (foreign_dir / "foreign-id.jsonl").write_text(
                    json.dumps({"type": "session", "id": "foreign-id", "cwd": str(foreign)}) + "\n"
                )

                self.assertEqual(conversations.native_path("own-id", str(project), "cmd"), str(own))
                # An id that only exists under a different project must not match.
                self.assertIsNone(conversations.native_path("foreign-id", str(project), "cmd"))
                self.assertTrue(conversations.cmd_transcript_elsewhere("foreign-id", str(project)))
                self.assertFalse(conversations.cmd_transcript_elsewhere("own-id", str(project)))
                self.assertFalse(conversations.cmd_transcript_elsewhere("brand-new-id", str(project)))

    def test_create_cmd_terminal_conversation_defaults_to_yolo(self):
        with tempfile.TemporaryDirectory(prefix="agent-hub-cmd-create-") as root_name:
            root = Path(root_name)
            project = root / "project"
            project.mkdir()
            patches = [
                mock.patch.object(harness, "DB_PATH", root / "state/tasks.sqlite3"),
                mock.patch.object(harness, "STATE_DIR", root / "state"),
                mock.patch.object(harness, "LOG_DIR", root / "logs"),
                mock.patch.object(harness, "WORKTREE_ROOT", root / "worktrees"),
                mock.patch.object(harness, "SESSION_LOCK_DIR", root / "locks"),
                mock.patch.object(conversations, "SCX_DIR", root / "scx"),
                mock.patch.object(conversations, "SAGY_DIR", root / "sagy"),
                mock.patch.object(conversations, "SCMD_DIR", root / "scmd"),
                mock.patch.object(conversations, "SCLAUDE_DIR", root / "sclaude"),
                mock.patch.object(conversations, "CLAUDE_PROJECTS_DIR", root / "claude-projects"),
                mock.patch.object(conversations, "NATIVE_DIR", root / "native"),
                mock.patch.object(conversations, "NATIVE_INDEX", root / "native/index.jsonl"),
                mock.patch.object(conversations, "tmux_panes", return_value=[]),
            ]
            for patcher in patches:
                patcher.start()
            try:
                harness.init_db()
                conversations.init()
                with harness.db() as db:
                    db.execute(
                        "INSERT INTO projects(id,name,path,created_at) VALUES (?,?,?,?)",
                        ("project", "Project", str(project), harness.now()),
                    )
                commands = []

                def fake_run_terminal(agent, arguments, project_path, env=None):
                    commands.append((agent, arguments, project_path))
                    conversations.SCMD_DIR.mkdir(parents=True, exist_ok=True)
                    (conversations.SCMD_DIR / f"{arguments[1]}.json").write_text(json.dumps({
                        "agent": "cmd",
                        "name": arguments[1],
                        "tmux_session": arguments[1],
                        "native_session_id": f"native-{arguments[1]}",
                        "display_name": arguments[1],
                        "project": str(project_path),
                        "created_at": harness.now(),
                        "last_resumed_at": harness.now(),
                        "mode": arguments[2][2:],
                    }))

                with mock.patch.object(conversations, "run_terminal", side_effect=fake_run_terminal), \
                     mock.patch.object(conversations, "send_terminal_prompt"):
                    # 1. Default creation (no permissionMode, no readOnly specified) -> --yolo
                    data = {"projectId": "project", "agent": "cmd", "name": "cmd-yolo-default", "requestId": "request-0001"}
                    res = conversations.mutate(None, "create", {**data, "prompt": "test prompt"})
                    self.assertEqual(commands[-1][1], ["new", "cmd-yolo-default", "--yolo"])

                    # 2. cmdc alias -> normalized to cmd, --yolo
                    data_cmdc = {"projectId": "project", "agent": "cmdc", "name": "cmdc-session", "requestId": "request-0002"}
                    res = conversations.mutate(None, "create", {**data_cmdc, "prompt": "cmdc prompt"})
                    self.assertEqual(commands[-1][0], "cmd")
                    self.assertEqual(commands[-1][1], ["new", "cmdc-session", "--yolo"])

                    # 3. Explicit safe/auto-accept mode -> --safe
                    data_safe = {"projectId": "project", "agent": "cmd", "name": "cmd-safe", "permissionMode": "auto-accept", "readOnly": False, "requestId": "request-0003"}
                    res = conversations.mutate(None, "create", {**data_safe, "prompt": "safe prompt"})
                    self.assertEqual(commands[-1][1], ["new", "cmd-safe", "--safe"])

                    # 4. Explicit read-only mode -> --read-only
                    data_ro = {"projectId": "project", "agent": "cmd", "name": "cmd-ro", "readOnly": True, "requestId": "request-0004"}
                    res = conversations.mutate(None, "create", {**data_ro, "prompt": "ro prompt"})
                    self.assertEqual(commands[-1][1], ["new", "cmd-ro", "--read-only"])
            finally:
                for patcher in reversed(patches):
                    patcher.stop()

    def test_harness_cmd_task_creation_defaults_to_yolo(self):
        with tempfile.TemporaryDirectory(prefix="harness-cmd-") as root_name:
            root = Path(root_name)
            project = root / "project"
            project.mkdir()
            patches = [
                mock.patch.object(harness, "DB_PATH", root / "state/tasks.sqlite3"),
                mock.patch.object(harness, "STATE_DIR", root / "state"),
                mock.patch.object(harness, "LOG_DIR", root / "logs"),
                mock.patch.object(harness, "WORKTREE_ROOT", root / "worktrees"),
                mock.patch.object(harness, "SESSION_LOCK_DIR", root / "locks"),
                mock.patch.object(harness, "agent_executable", return_value=str(root / "fake_cmd")),
            ]
            for patcher in patches:
                patcher.start()
            try:
                harness.init_db()
                with harness.db() as db:
                    db.execute(
                        "INSERT INTO projects(id,name,path,created_at) VALUES (?,?,?,?)",
                        ("project", "Project", str(project), harness.now()),
                    )
                # Default cmd task (read_only=False) -> permission_mode="yolo"
                task = harness.create_task("project", "cmd", "Hello cmd", read_only=False)
                self.assertEqual(task["permission_mode"], "yolo")
                cmd = harness.command_for(task, "Hello cmd", False)
                self.assertIn("--yolo", cmd)

                # Explicit yolo
                task_yolo = harness.create_task("project", "cmd", "Hello yolo", read_only=False, permission_mode="yolo")
                self.assertEqual(task_yolo["permission_mode"], "yolo")
                cmd_yolo = harness.command_for(task_yolo, "Hello yolo", False)
                self.assertIn("--yolo", cmd_yolo)

                # Auto-accept
                task_auto = harness.create_task("project", "cmd", "Hello auto", read_only=False, permission_mode="auto-accept")
                self.assertEqual(task_auto["permission_mode"], "auto-accept")
                cmd_auto = harness.command_for(task_auto, "Hello auto", False)
                self.assertIn("--permission-mode", cmd_auto)
                self.assertIn("auto-accept", cmd_auto)

                # Read only
                task_ro = harness.create_task("project", "cmd", "Hello ro", read_only=True)
                self.assertEqual(task_ro["permission_mode"], "plan")
                cmd_ro = harness.command_for(task_ro, "Hello ro", False)
                self.assertIn("--permission-mode", cmd_ro)
                self.assertIn("plan", cmd_ro)
            finally:
                for patcher in reversed(patches):
                    patcher.stop()

    def test_hub_created_sessions_synced_to_terminal_state(self):
        with tempfile.TemporaryDirectory(prefix="agent-hub-sync-") as root_name:
            root = Path(root_name)
            project = root / "project"
            project.mkdir()
            worktree = root / "worktrees/project/task-1"
            worktree.mkdir(parents=True)
            patches = [
                mock.patch.object(harness, "DB_PATH", root / "state/tasks.sqlite3"),
                mock.patch.object(harness, "STATE_DIR", root / "state"),
                mock.patch.object(harness, "LOG_DIR", root / "logs"),
                mock.patch.object(harness, "WORKTREE_ROOT", root / "worktrees"),
                mock.patch.object(harness, "SESSION_LOCK_DIR", root / "locks"),
                mock.patch.object(conversations, "SCX_DIR", root / "scx"),
                mock.patch.object(conversations, "SAGY_DIR", root / "sagy"),
                mock.patch.object(conversations, "SAG_DIR", root / "sag"),
                mock.patch.object(conversations, "SCMD_DIR", root / "scmd"),
                mock.patch.object(conversations, "SCLAUDE_DIR", root / "sclaude"),
                mock.patch.object(conversations, "CLAUDE_PROJECTS_DIR", root / "claude-projects"),
                mock.patch.object(conversations, "SCC_DIR", root / "scc"),
                mock.patch.object(conversations, "NATIVE_DIR", root / "native"),
                mock.patch.object(conversations, "NATIVE_INDEX", root / "native/index.jsonl"),
                mock.patch.object(conversations, "tmux_panes", return_value=[]),
            ]
            for patcher in patches:
                patcher.start()
            try:
                harness.init_db()
                conversations.init()
                with harness.db() as db:
                    db.execute(
                        "INSERT INTO projects(id,name,path,created_at) VALUES (?,?,?,?)",
                        ("project", "Project", str(project), harness.now()),
                    )
                # Create agy task with worktree (as if launched in Hub)
                agy_task = harness.create_task("project", "agy", "When I hold my own messages please show popover", read_only=False, permission_mode="yolo")
                harness.update_task(agy_task["id"], native_session_id="agy-native-uuid-1", worktree=str(worktree))

                # Create cmd task without worktree (as if launched in Hub)
                cmd_task = harness.create_task("project", "cmd", "Check out the running anti-gravity session", read_only=False, permission_mode="yolo")
                harness.update_task(cmd_task["id"], native_session_id="cmd-native-uuid-1")

                # Run discover
                conversations.discover()

                # Verify sagy and scmd files exist
                sagy_files = list(conversations.SAGY_DIR.glob("*.json"))
                scmd_files = list(conversations.SCMD_DIR.glob("*.json"))
                self.assertEqual(len(sagy_files), 1)
                self.assertEqual(len(scmd_files), 1)

                agy_state = json.loads(sagy_files[0].read_text())
                self.assertEqual(agy_state["agent"], "agy")
                self.assertEqual(agy_state["native_session_id"], "agy-native-uuid-1")
                self.assertEqual(agy_state["project"], str(worktree))
                self.assertEqual(agy_state["worktree"], str(worktree))
                self.assertEqual(agy_state["base_repo"], str(project))
                self.assertEqual(agy_state["mode"], "yolo")
                self.assertTrue(agy_state["name"].startswith("when-i-hold-my-own-messages"))

                cmd_state = json.loads(scmd_files[0].read_text())
                self.assertEqual(cmd_state["agent"], "cmd")
                self.assertEqual(cmd_state["native_session_id"], "cmd-native-uuid-1")
                self.assertEqual(cmd_state["project"], str(project))
                self.assertIsNone(cmd_state["worktree"])
                self.assertTrue(cmd_state["name"].startswith("check-out-the-running"))

                # Test rename propagates to display_name
                conversations.mutate(agy_task["id"], "rename", {"title": "Holding Messages Feature"})
                updated_agy = json.loads(sagy_files[0].read_text())
                self.assertEqual(updated_agy["display_name"], "Holding Messages Feature")

                # Test collision handling: second task with same prompt gets -2
                agy_task_2 = harness.create_task("project", "agy", "When I hold my own messages please show popover", read_only=False, permission_mode="yolo")
                harness.update_task(agy_task_2["id"], native_session_id="agy-native-uuid-2")
                conversations.discover()
                sagy_files_after = sorted(conversations.SAGY_DIR.glob("*.json"))
                self.assertEqual(len(sagy_files_after), 2)
                stems = [f.stem for f in sagy_files_after]
                self.assertTrue(any(s.endswith("-2") for s in stems))
            finally:
                for patcher in reversed(patches):
                    patcher.stop()


if __name__ == "__main__":
    unittest.main()

