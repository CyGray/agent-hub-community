from __future__ import annotations

import datetime as dt
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from contextlib import contextmanager
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen


HARNESS_ROOT = (Path(__file__).resolve().parent / "agent-harness")
sys.path.insert(0, str(HARNESS_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import conversations  # noqa: E402
import harness  # noqa: E402
import hub_prompts  # noqa: E402
import interactive  # noqa: E402
import server  # noqa: E402


# Command Code renders a waiting question as numbered rows under the question, with the
# focused row marked by a cursor, so these are copies of a live pane at each stage.
PANE_CHOOSER = """✻ Thought for 1 second [ctrl+o to expand]
 QUESTION  [User answered questions]
 └  Processing…
────────────────────────────────────────────────────────────────────────────────
● DB choice | ◯ Review
Which database should I use for this project?
❯ 1. PostgreSQL
     Use a full server-based relational database; better for concurrency.
  2. SQLite
     Use a single-file embedded database; zero setup.
  3. Type something...
"""

PANE_REVIEW = """ QUESTION  [User answered questions]
 └  Processing…
────────────────────────────────────────────────────────────────────────────────
✔ DB choice | ● Review
1. Which database should I use for this project?
   SQLite
❯ 1. Submit
  2. Cancel
← to go back and edit
"""

PANE_ANSWERED = """ └ Which database should I use for this project? → SQLite
✻ Worked for 2s
❯ Ask your question...
  ? for shortcuts · taste on
"""

# Two questions asked together: cmd draws a navigation hint under the rows, so the
# last visible line is not a choice.
PANE_CHOOSER_MULTI = """✻ Thought for 2 seconds [ctrl+o to expand]
 QUESTION  [User answered questions]
 └  Processing…
────────────────────────────────────────────────────────────────────────────────
● Store | ◯ Cache | ◯ Review
Which stores should the release ship with?
❯ 1. PostgreSQL
     Relational store behind the API.
  2. Redis
     Cache and rate-limit counters.
  3. Type something...
Enter to select | Arrow keys to navigate | Esc to cancel
"""

# A multi-select question: every row carries a checkbox and cmd adds a Submit row.
PANE_CHOOSER_MULTI_SELECT = """✻ Thought for 1 second [ctrl+o to expand]
 QUESTION  [User answered questions]
 └  Processing…
────────────────────────────────────────────────────────────────────────────────
● Services | ◯ Review
Which services should I take down for the migration?
❯ 1. [ ] api
     The public HTTP service.
  2. [✓] worker
     Background job runner.
  3. [ ] Type something...
❯ Submit
"""

# A confirmation cmd renders with no free-text row, so the last visible line is the
# last option's own description rather than a numbered row. Captured from a live
# `enter_plan_mode` approval.
PANE_CONFIRMATION = """❯ Enter plan mode right now.
✻ Thought for 1 second [ctrl+o to expand]
 PLAN(enter)
 └  Processing…

────────────────────────────────────────────────────────────────────────────────

Enter plan mode for read-only exploration and planning?

❯ 1. Yes (Recommended)
     Switch to plan mode — explore the codebase and create an implementation plan
  2. No, stay in current mode
     Continue without entering plan mode
"""

# The plan-approval screen cmd draws outside its numbered chooser grammar: it approves
# with ctrl+a, not a digit, so the Hub can only show that the agent is waiting.
PANE_PLAN_REVIEW = """────────────────────────────────────────────────────────────────────────────────
Plan review: Plan · plan.md · v1
Review the plan like a PR — type on any line to comment, enter pins it under the line.
   1   Add a minimal `README.md` at the project root with a one-line project
       description.
────────────────────────────────────────────────────────────────────────────────
 REVIEW
Approve ctrl+a   executes the plan
Cancel esc
type + enter to comment · quick: ? why  x cut  ! risky · ctrl+g $EDITOR
"""

CAVEMAN_UNSUPPORTED_PANE = """• Unrecognized command '/caveman'. Type "/" for a list of supported commands.

› /caveman
"""


class ConversationIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="agent-hub-tests-")
        root = Path(self.temp.name)
        self.root = root
        self.project = root / "project"
        self.project.mkdir()
        paths = {
            "state": root / "state",
            "logs": root / "logs",
            "worktrees": root / "worktrees",
            "example-project": root / "example-project-portal",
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
            mock.patch.object(harness, "example-project_PATH", paths["example-project"]),
            mock.patch.object(harness, "example-project_PRODUCTIONS_PATH", paths["example-project"]),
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
        ]
        self.addCleanup(self.temp.cleanup)
        for patcher in self.path_patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.tmux_panes_patcher = mock.patch.object(conversations, "tmux_panes", return_value=[])
        self.tmux_panes = self.tmux_panes_patcher.start()
        self.addCleanup(self.tmux_panes_patcher.stop)
        self.native_processes_patcher = mock.patch.object(harness, "native_processes", return_value=[])
        self.native_processes = self.native_processes_patcher.start()
        self.addCleanup(self.native_processes_patcher.stop)
        self.tui_ready_patcher = mock.patch.object(conversations, "tui_ready", return_value=True)
        self.tui_ready_patcher.start()
        self.addCleanup(self.tui_ready_patcher.stop)
        self.delivery_patcher = mock.patch.object(conversations, "wait_for_prompt_delivery", return_value=True)
        self.delivery_patcher.start()
        self.addCleanup(self.delivery_patcher.stop)
        self.tmux_state_patcher = mock.patch.object(conversations, "tmux_session_state", return_value="absent")
        self.tmux_state_patcher.start()
        self.addCleanup(self.tmux_state_patcher.stop)
        self.codex_config_patcher = mock.patch.object(
            harness, "CODEX_CONFIG_PATH", paths["state"] / "codex-config.toml"
        )
        self.codex_config_patcher.start()
        self.addCleanup(self.codex_config_patcher.stop)
        self.validate_agent_patcher = mock.patch.object(harness, "validate_agent")
        self.validate_agent = self.validate_agent_patcher.start()
        self.addCleanup(self.validate_agent_patcher.stop)
        self.session_namer_patcher = mock.patch.object(conversations.session_namer, "enabled", return_value=False)
        self.session_namer_patcher.start()
        self.addCleanup(self.session_namer_patcher.stop)

        harness.init_db()
        conversations.init()
        with harness.db() as db:
            db.execute(
                "INSERT INTO projects(id, name, path, default_branch, created_at) VALUES (?, ?, ?, ?, ?)",
                ("test-project", "Test project", str(self.project), "main", harness.now()),
            )

    def seed_task(self, task_id=None, native_id=None, status="finished", prompt="Initial prompt"):
        task_id = task_id or "task-" + uuid.uuid4().hex[:8]
        native_id = native_id or str(uuid.uuid4())
        created_at = harness.now()
        task = {
            "id": task_id,
            "project_id": "test-project",
            "project_path": str(self.project),
            "agent": "codex",
            "native_session_id": native_id,
            "prompt": prompt,
            "created_at": created_at,
            "started_at": None,
            "finished_at": created_at,
            "status": status,
            "pid": None,
            "worker_pid": None,
            "exit_code": 0 if status == "finished" else None,
            "branch": None,
            "worktree": None,
            "log_path": str(self.paths["logs"] / (task_id + ".log")),
            "base_commit_sha": None,
            "commit_sha": None,
            "pr_url": None,
            "read_only": 1,
            "model": None,
            "permission_mode": "read-only",
            "error": None,
            "archived_at": None,
            "log_offset": 0,
        }
        columns = ", ".join(task)
        placeholders = ", ".join("?" for _ in task)
        with harness.db() as db:
            db.execute(f"INSERT INTO tasks({columns}) VALUES ({placeholders})", tuple(task.values()))
            db.execute(
                "INSERT INTO events(task_id, created_at, stream, text) VALUES (?, ?, ?, ?)",
                (task_id, created_at, "input", prompt),
            )
        return task

    def write_scx(self, name, native_id, project=None, display_name=None, mode="safe", model=None):
        project = project or self.project
        self.paths["scx"].mkdir(parents=True, exist_ok=True)
        record = {
            "name": name,
            "tmux_session": name,
            "codex_session_id": native_id,
            "mode": mode,
            "project": str(project),
            "codex_display_name": display_name or name,
            "created_at": harness.now(),
            "last_resumed_at": harness.now(),
        }
        if model is not None:
            record["model"] = model
        path = self.paths["scx"] / (name + ".json")
        path.write_text(json.dumps(record), encoding="utf-8")
        return record

    def write_cmd_terminal(self, name, native_id):
        self.paths["scmd"].mkdir(parents=True, exist_ok=True)
        (self.paths["scmd"] / (name + ".json")).write_text(json.dumps({
            "agent": "cmd",
            "name": name,
            "tmux_session": name,
            "native_session_id": native_id,
            "display_name": name,
            "project": str(self.project),
            "created_at": harness.now(),
            "last_resumed_at": harness.now(),
            "mode": "yolo",
        }))
        return name

    def write_terminal_record(self, directory, agent, name, native_id):
        directory.mkdir(parents=True, exist_ok=True)
        (directory / (name + ".json")).write_text(json.dumps({
            "agent": agent,
            "name": name,
            "tmux_session": name,
            "native_session_id": native_id,
            "display_name": name,
            "project": str(self.project),
            "created_at": harness.now(),
            "last_resumed_at": harness.now(),
            "mode": "yolo",
        }))
        return name

    def cmd_native_path(self, fake_home, native_id):
        path = fake_home / ".commandcode/projects" / str(self.project).strip("/").replace("/", "-") / (native_id + ".jsonl")
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    @staticmethod
    def cmd_tool_call(name, arguments, call_id, text=None):
        content = []
        if text:
            content.append({"type": "text", "text": text})
        content.append({"type": "tool_use", "id": call_id, "name": name, "input": arguments})
        return {"type": "message", "id": "m-" + call_id, "message": {"role": "assistant", "content": content}}

    @staticmethod
    def cmd_tool_result(call_id, text):
        return {"type": "message", "id": "m-" + call_id + "-result", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": call_id, "content": [{"type": "text", "text": text}]},
        ]}}

    @staticmethod
    def question_arguments(multi_select=False):
        return {"questions": [{
            "question": "Which store should the worker use?",
            "header": "Which store?",
            "options": [
                {"label": "Postgres (Recommended)", "description": "Existing managed database."},
                {"label": "SQLite", "description": "No new service."},
            ],
            "multiSelect": multi_select,
        }]}

    def write_native(self, native_id, project=None, records=()):
        project = project or self.project
        path = self.paths["native"] / "2026" / ("session-" + native_id + ".jsonl")
        path.parent.mkdir(parents=True, exist_ok=True)
        meta = {
            "timestamp": "2026-01-01T00:00:00.000Z",
            "type": "session_meta",
            "payload": {"session_id": native_id, "cwd": str(project)},
        }
        with path.open("w", encoding="utf-8") as handle:
            for record in (meta, *records):
                handle.write(json.dumps(record) + "\n")
        return path

    @staticmethod
    def native_message(role, text):
        return {
            "timestamp": "2026-01-01T00:00:01.000Z",
            "type": "response_item",
            "payload": {"type": "message", "role": role, "content": [{"text": text}]},
        }

    @contextmanager
    def running_server(self):
        httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{httpd.server_port}"
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=5)

    @staticmethod
    def request(base_url, path, method="GET", body=None, headers=None):
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = Request(base_url + path, data=data, method=method)
        request.add_header("Content-Type", "application/json")
        for name, value in (headers or {}).items():
            request.add_header(name, value)
        try:
            with urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read())
        except HTTPError as error:
            return error.code, json.loads(error.read())

    def test_discovery_is_idempotent_and_deduplicates_native_sessions(self):
        native_a = str(uuid.uuid4())
        native_b = str(uuid.uuid4())
        self.write_native(native_a)
        self.write_native(native_b)
        self.write_scx("alpha-session", native_a, display_name="Alpha terminal")
        self.write_scx("alpha-copy", native_a, display_name="Alpha terminal")
        self.write_scx("beta_session", native_b, display_name="Beta terminal")
        self.write_scx("bad name", str(uuid.uuid4()))
        mismatch = self.write_scx("mismatch", str(uuid.uuid4()))
        mismatch["name"] = "different-name"
        (self.paths["scx"] / "mismatch.json").write_text(json.dumps(mismatch), encoding="utf-8")

        self.assertEqual(
            {record["name"] for record in conversations.scx_records()},
            {"alpha-session", "alpha-copy", "beta_session"},
        )
        conversations.discover()
        conversations.discover()

        tasks = harness.list_tasks()
        self.assertEqual(len(tasks), 2)
        self.assertEqual({task["native_session_id"] for task in tasks}, {native_a, native_b})
        self.assertEqual({task["read_only"] for task in tasks}, {0})
        self.assertEqual({task["permission_mode"] for task in tasks}, {"workspace-write"})
        with harness.db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM projects").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM conversation_meta").fetchone()[0], 2)
            for native_id in (native_a, native_b):
                self.assertEqual(
                    db.execute("SELECT COUNT(*) FROM tasks WHERE native_session_id=?", (native_id,)).fetchone()[0],
                    1,
                )

        titles = {conversations.get(task["id"])["title"] for task in tasks}
        self.assertEqual(titles, {"Alpha terminal", "Beta terminal"})

    def test_unregistered_sessions_are_grouped_under_external(self):
        native_id = str(uuid.uuid4())
        external = self.root / "outside"
        external.mkdir()
        self.write_native(native_id, external)
        self.write_scx("external-session", native_id, external, display_name="External session")

        conversations.discover()

        task = conversations.get("scx-" + native_id)
        self.assertEqual(task["project_id"], "external")
        self.assertEqual(task["project_name"], "External")
        listing = conversations.listing()
        self.assertEqual(sum(project["id"] == "external" for project in listing["projects"]), 1)
        self.assertFalse(any(project["id"].startswith("terminal-") for project in listing["projects"]))

    def test_listing_discovers_git_projects_and_hides_legacy_smoke_test(self):
        projects_root = self.root / "projects"
        projects_root.mkdir()
        for name in ("lsface", "tanam-snap"):
            project = projects_root / name
            project.mkdir()
            subprocess.run(["git", "init", "--quiet", str(project)], check=True)
        with harness.db() as db:
            db.execute(
                "INSERT INTO projects(id, name, path, created_at) VALUES (?, ?, ?, ?)",
                ("harness-test", "Harness Smoke Test", str(self.root / "smoke"), harness.now()),
            )
            db.execute(
                "INSERT INTO projects(id, name, path, created_at) VALUES (?, ?, ?, ?)",
                ("terminal-tanam", "tanam-snap", str(projects_root / "tanam-snap"), harness.now()),
            )

        with mock.patch.object(conversations, "PROJECTS_DIR", projects_root):
            listing = conversations.listing()

        project_ids = {project["id"] for project in listing["projects"]}
        self.assertTrue({"lsface", "tanam-snap"}.issubset(project_ids))
        self.assertNotIn("harness-test", project_ids)

    def test_explicit_scx_read_only_metadata_remains_read_only(self):
        native_id = str(uuid.uuid4())
        self.write_native(native_id)
        self.write_scx("read-only-session", native_id, mode="read-only", model="gpt-6-astra")
        conversations.discover()

        task = conversations.get("scx-" + native_id)
        self.assertEqual(task["read_only"], 1)
        self.assertEqual(task["permission_mode"], "read-only")
        self.assertEqual(task["model"], "gpt-6-astra")

    def test_title_stays_stable_when_the_native_thread_is_renamed(self):
        native_id = str(uuid.uuid4())
        self.write_scx('named-thread', native_id, display_name='Old metadata name')
        path = self.write_native(native_id, records=[
            {'type': 'turn_context', 'payload': {'model': 'gpt-5.6-luna', 'sandbox_policy': {'type': 'read-only'}}},
            {'type': 'event_msg', 'payload': {'type': 'task_started'}},
            self.native_message('user', 'A question'),
        ])
        conversations.NATIVE_INDEX.write_text(json.dumps({'id': native_id, 'thread_name': 'Actual agent title'}) + '\n')
        conversations.discover()
        self.tmux_panes.return_value = [12345]
        task_id = 'scx-' + native_id
        task = conversations.get(task_id)
        # Codex rewrites thread_name as the conversation evolves; the Hub keeps the
        # session's own identity instead of chasing that mutable native title.
        self.assertEqual(task['title'], 'Old metadata name')
        self.assertEqual(task['activity_status'], 'working')
        self.assertEqual(task['model'], 'gpt-5.6-luna')
        self.assertEqual(task['read_only'], 1)
        conversations.NATIVE_INDEX.write_text(
            json.dumps({'id': native_id, 'thread_name': 'Renamed by Codex'}) + '\n'
        )
        self.assertEqual(conversations.get(task_id)['title'], 'Old metadata name')
        with path.open('a') as handle:
            handle.write(json.dumps({'type': 'event_msg', 'payload': {'type': 'task_complete'}}) + '\n')
        self.assertEqual(conversations.get(task_id)['activity_status'], 'idle')
        with path.open('a') as handle:
            handle.write(json.dumps({'type': 'event_msg', 'payload': {'type': 'approval_requested'}}) + '\n')
        self.assertEqual(conversations.get(task_id)['activity_status'], 'pending')
        self.assertEqual(conversations.mutate(task_id, 'rename', {'title': 'My title'})['title'], 'My title')

    def test_native_history_normalizes_paginates_and_ignores_partial_lines(self):
        native_id = str(uuid.uuid4())
        self.write_scx("history-session", native_id)
        path = self.write_native(native_id)
        conversations.discover()
        task_id = "scx-" + native_id

        records = [
            self.native_message("user", "# AGENTS.md instructions\nprivate developer context"),
            self.native_message("developer", "developer-secret must not appear"),
            {
                "timestamp": "2026-01-01T00:00:02.000Z",
                "type": "response_item",
                "payload": {"type": "reasoning", "text": "reasoning-secret must not appear"},
            },
            self.native_message("user", "user-visible"),
            self.native_message("assistant", "assistant-visible sk-super_secret"),
            {
                "timestamp": "2026-01-01T00:00:03.000Z",
                "type": "response_item",
                "payload": {"type": "function_call", "name": "inspect_workspace"},
            },
        ]
        records.extend(self.native_message("assistant", f"message-{index:03d}") for index in range(102))
        with path.open("ab") as handle:
            for record in records:
                handle.write(json.dumps(record).encode("utf-8") + b"\n")
            partial = json.dumps(self.native_message("assistant", "partial-visible")).encode("utf-8")
            partial_start = handle.tell()
            split = len(partial) // 2
            handle.write(partial[:split])
        first_page = conversations.messages(task_id)
        self.assertTrue(first_page["has_more"])
        self.assertNotIn("partial-visible", {message["text"] for message in first_page["messages"]})
        with harness.db() as db:
            self.assertEqual(
                db.execute("SELECT native_offset FROM conversation_meta WHERE task_id=?", (task_id,)).fetchone()[0],
                partial_start,
            )

        with path.open("ab") as handle:
            handle.write(partial[split:] + b"\n")
        page = conversations.messages(task_id)
        all_messages = list(page["messages"])
        while page["has_more"]:
            page = conversations.messages(task_id, before=page["before"])
            all_messages.extend(page["messages"])

        ids = [message["id"] for message in all_messages]
        texts = [message["text"] for message in all_messages]
        self.assertEqual(len(all_messages), 106)
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(texts.count("partial-visible"), 1)
        self.assertIn("user-visible", texts)
        self.assertIn("assistant-visible [REDACTED]", texts)
        self.assertIn("Read · inspect workspace", texts)
        self.assertTrue(all(role in {"user", "assistant", "activity"} for role in (m["role"] for m in all_messages)))
        leaked = "\n".join(texts)
        self.assertNotIn("AGENTS.md instructions", leaked)
        self.assertNotIn("developer-secret", leaked)
        self.assertNotIn("reasoning-secret", leaked)
        self.assertNotIn("sk-super_secret", leaked)

    def test_malformed_saved_activity_does_not_break_messages(self):
        native_id = str(uuid.uuid4())
        self.write_scx("malformed-activity", native_id)
        self.write_native(native_id)
        conversations.discover()
        task_id = "scx-" + native_id
        with harness.db() as db:
            db.execute(
                "INSERT INTO events(task_id,created_at,stream,text) VALUES (?,?,?,?)",
                (task_id, harness.now(), "native", '{"role":"activity","text":"broken"'),
            )
            db.execute(
                "INSERT INTO events(task_id,created_at,stream,text) VALUES (?,?,?,?)",
                (task_id, harness.now(), "native", json.dumps({"role": "assistant", "text": "still visible"})),
            )

        page = conversations.messages(task_id)
        self.assertEqual([message["role"] for message in page["messages"]], ["error", "assistant"])
        self.assertIn("could not be read", page["messages"][0]["text"])
        self.assertEqual(page["messages"][1]["text"], "still visible")

    def test_structured_activity_redaction_keeps_json_valid(self):
        value = {"raw": {"text": 'const config = {clientSecret: "adobe-secret"}'}}
        encoded = json.dumps(conversations.redacted_json_value(value), ensure_ascii=False)
        redacted = json.loads(encoded)["raw"]["text"]
        self.assertNotIn("adobe-secret", redacted)
        self.assertIn("[REDACTED]", redacted)

    def test_scx_default_caveman_is_applied_once(self):
        native_id = str(uuid.uuid4())
        self.write_scx("caveman-session", native_id)
        self.write_native(native_id)
        conversations.discover()
        task = conversations.get("scx-" + native_id)
        self.tmux_panes.return_value = [4242]
        self.native_processes.return_value = [4242]
        commands = []

        def run(args, **_kwargs):
            commands.append(args)
            return mock.Mock(returncode=0, stdout="", stderr="")

        with mock.patch.object(conversations.subprocess, "run", side_effect=run), mock.patch.object(
            conversations, "tmux_snapshot", side_effect=[
                "Composer\nAsk Codex to do anything",
                "/caveman accepted\nComposer\nAsk Codex to do anything",
            ],
        ):
            conversations.ensure_default_caveman(task)
            conversations.ensure_default_caveman(conversations.get(task["id"]))

        self.assertEqual(
            [args for args in commands if args[:4] == ["tmux", "send-keys", "-t", "=caveman-session:"]],
            [
                ["tmux", "send-keys", "-t", "=caveman-session:", "-l", "\x1b[200~" + conversations.CAVEMAN_COMMAND + "\x1b[201~"],
                ["tmux", "send-keys", "-t", "=caveman-session:", "Enter"],
            ],
        )

    def test_scx_prompt_waits_for_default_caveman_tui_ready_transition(self):
        native_id = str(uuid.uuid4())
        self.write_scx("caveman-wait", native_id)
        self.write_native(native_id)
        conversations.discover()
        task_id = "scx-" + native_id
        self.tmux_panes.return_value = [4242]
        self.native_processes.return_value = [4242]
        commands = []

        def run(args, **_kwargs):
            commands.append(args)
            return mock.Mock(returncode=0, stdout="", stderr="")

        with mock.patch.object(conversations.subprocess, "run", side_effect=run), \
                mock.patch.object(conversations, "tmux_snapshot", return_value="Composer\nAsk Codex to do anything"), \
                mock.patch.object(conversations, "SCX_DELIVERY_TIMEOUT", 0.01):
            with self.assertRaisesRegex(RuntimeError, "did not return the terminal to its ready prompt"):
                conversations.mutate(task_id, "follow-up", {
                    "prompt": "Keep this separate", "requestId": "caveman-wait-request",
                })

        sends = [args for args in commands if args[:3] == ["tmux", "send-keys", "-t"]]
        self.assertEqual(sends, [
            ["tmux", "send-keys", "-t", "=caveman-wait:", "-l",
             "\x1b[200~" + conversations.CAVEMAN_COMMAND + "\x1b[201~"],
            ["tmux", "send-keys", "-t", "=caveman-wait:", "Enter"],
        ])
        with harness.db() as db:
            request = db.execute(
                "SELECT status,prompt FROM conversation_requests WHERE id=?",
                ("caveman-wait-request",),
            ).fetchone()
            self.assertEqual(request["status"], "uncertain")
            self.assertEqual(request["prompt"], "Keep this separate")
            meta = db.execute("SELECT caveman_defaulted FROM conversation_meta WHERE task_id=?", (task_id,)).fetchone()
            self.assertFalse(meta["caveman_defaulted"])

    def test_unsupported_caveman_is_cleared_once_before_sending_original_prompt(self):
        native_id = str(uuid.uuid4())
        self.write_scx("caveman-unsupported", native_id)
        self.write_native(native_id)
        conversations.discover()
        task_id = "scx-" + native_id
        self.tmux_panes.return_value = [4242]
        self.native_processes.return_value = [4242]
        commands = []

        def run(args, **_kwargs):
            commands.append(args)
            return mock.Mock(returncode=0, stdout="", stderr="")

        with mock.patch.object(conversations.subprocess, "run", side_effect=run), \
                mock.patch.object(conversations, "tmux_snapshot", side_effect=[
                    "Composer\nAsk Codex to do anything",
                    CAVEMAN_UNSUPPORTED_PANE,
                    "Composer\nAsk Codex to do anything",
                ]):
            result = conversations.mutate(task_id, "follow-up", {
                "prompt": "Keep this separate", "requestId": "caveman-unsupported-request",
            })
            conversations.ensure_default_caveman(conversations.get(task_id))

        self.assertEqual(result["id"], task_id)
        sends = [args for args in commands if args[:3] == ["tmux", "send-keys", "-t"]]
        self.assertEqual(sends, [
            ["tmux", "send-keys", "-t", "=caveman-unsupported:", "-l",
             "\x1b[200~" + conversations.CAVEMAN_COMMAND + "\x1b[201~"],
            ["tmux", "send-keys", "-t", "=caveman-unsupported:", "Enter"],
            ["tmux", "send-keys", "-t", "=caveman-unsupported:", "C-e"],
            ["tmux", "send-keys", "-t", "=caveman-unsupported:", "C-u"],
            ["tmux", "send-keys", "-t", "=caveman-unsupported:", "-l",
             "\x1b[200~Keep this separate\x1b[201~"],
            ["tmux", "send-keys", "-t", "=caveman-unsupported:", "Enter"],
        ])
        with harness.db() as db:
            meta = db.execute(
                "SELECT caveman_defaulted,caveman_unavailable FROM conversation_meta WHERE task_id=?",
                (task_id,),
            ).fetchone()
            self.assertEqual(tuple(meta), (0, 1))
            notices = db.execute(
                "SELECT text FROM events WHERE task_id=? AND stream='system' AND text LIKE 'Codex does not support the default /caveman command%'",
                (task_id,),
            ).fetchall()
            self.assertEqual(len(notices), 1)

    def test_caveman_fallback_does_not_clear_a_different_composer_line(self):
        native_id = str(uuid.uuid4())
        self.write_scx("caveman-composer-guard", native_id)
        self.write_native(native_id)
        conversations.discover()
        task_id = "scx-" + native_id
        self.tmux_panes.return_value = [4242]
        self.native_processes.return_value = [4242]
        commands = []

        def run(args, **_kwargs):
            commands.append(args)
            return mock.Mock(returncode=0, stdout="", stderr="")

        wrong_composer = CAVEMAN_UNSUPPORTED_PANE.replace("› /caveman", "› /caveman extra user text")
        with mock.patch.object(conversations.subprocess, "run", side_effect=run), \
                mock.patch.object(conversations, "tmux_snapshot", side_effect=[
                    "Composer\nAsk Codex to do anything", wrong_composer, wrong_composer,
                ]), \
                mock.patch.object(conversations, "SCX_DELIVERY_TIMEOUT", 0.01):
            with self.assertRaisesRegex(RuntimeError, "did not return the terminal to its ready prompt"):
                conversations.mutate(task_id, "follow-up", {
                    "prompt": "Leave the composer alone", "requestId": "caveman-composer-guard-request",
                })

        sends = [args for args in commands if args[:3] == ["tmux", "send-keys", "-t"]]
        self.assertEqual(len(sends), 2)
        self.assertEqual(sends[-1][-1], "Enter")
        self.assertFalse(any("C-u" in args for args in sends))
        with harness.db() as db:
            meta = db.execute(
                "SELECT caveman_defaulted,caveman_unavailable FROM conversation_meta WHERE task_id=?",
                (task_id,),
            ).fetchone()
            self.assertEqual(tuple(meta), (0, 0))

    def test_server_conversation_apis_and_metadata_persist(self):
        task = self.seed_task(prompt="server conversation")
        self.write_native(task["native_session_id"], records=[
            self.native_message("user", "server conversation"),
            self.native_message("assistant", "server answer"),
        ])
        with harness.db() as db:
            db.execute(
                "INSERT INTO conversation_meta(task_id, native_path) VALUES (?, ?)",
                (task["id"], str(self.paths["native"] / "2026" / ("session-" + task["native_session_id"] + ".jsonl"))),
            )

        with self.running_server() as base_url:
            status, listing = self.request(base_url, "/api/conversations")
            self.assertEqual(status, 200)
            self.assertEqual([item["id"] for item in listing["conversations"]], [task["id"]])
            status, _ = self.request(base_url, "/api/health", headers={"Origin": "https://evil.example"})
            self.assertEqual(status, 403)
            status, _ = self.request(base_url, "/api/health", headers={"Host": "evil.example"})
            self.assertEqual(status, 403)
            with mock.patch.object(conversations, '_queue_thread', mock.Mock(is_alive=mock.Mock(return_value=True))):
                status, health = self.request(base_url, "/api/health", headers={"Origin": base_url})
            self.assertEqual(status, 200)
            self.assertTrue(health["ok"])

            status, detail = self.request(base_url, "/api/conversations/" + task["id"])
            self.assertEqual(status, 200)
            self.assertEqual(detail["id"], task["id"])

            status, page = self.request(base_url, "/api/conversations/" + task["id"] + "/messages")
            self.assertEqual(status, 200)
            self.assertEqual([message["role"] for message in page["messages"]], ["user", "assistant"])

            with mock.patch.object(harness, "create_task", return_value=task) as create_task:
                status, created = self.request(
                    base_url,
                    "/api/conversations",
                    "POST",
                    {"projectId": "test-project", "agent": "codex", "prompt": "created", "requestId": "create-1234"},
                )
                self.assertEqual(status, 201)
                self.assertEqual(created["id"], task["id"])
                create_task.assert_called_once_with("test-project", "codex", "created", False, None, None,
                                                    reasoning_effort=None, service_tier=None)

            with mock.patch.object(conversations, "send_scx_prompt") as send_prompt, mock.patch.object(
                conversations, "ensure_default_caveman"
            ):
                followup = {"prompt": "next", "requestId": "server-1234"}
                status, _ = self.request(base_url, "/api/conversations/" + task["id"] + "/follow-up", "POST", followup)
                self.assertEqual(status, 200)
                status, _ = self.request(base_url, "/api/conversations/" + task["id"] + "/follow-up", "POST", followup)
                self.assertEqual(status, 200)
                send_prompt.assert_called_once_with(mock.ANY, "next")

            status, renamed = self.request(
                base_url,
                "/api/conversations/" + task["id"] + "/rename",
                "POST",
                {"title": "  Renamed   conversation  "},
            )
            self.assertEqual(status, 200)
            self.assertEqual(renamed["title"], "Renamed conversation")

            status, archived = self.request(base_url, "/api/conversations/" + task["id"] + "/archive", "POST", {})
            self.assertEqual(status, 200)
            self.assertIsNotNone(archived["archived_at"])
            self.assertFalse(archived["can_send"])

            status, restored = self.request(base_url, "/api/conversations/" + task["id"] + "/restore", "POST", {})
            self.assertEqual(status, 200)
            self.assertIsNone(restored["archived_at"])
            self.assertTrue(restored["can_send"])

        conversations.init()
        persisted = conversations.get(task["id"])
        self.assertEqual(persisted["title"], "Renamed conversation")
        self.assertIsNone(persisted["archived_at"])

    def test_reasoning_and_fast_settings_persist_and_reach_codex_resume(self):
        task = self.seed_task()
        with self.running_server() as base_url:
            status, updated = self.request(
                base_url,
                "/api/conversations/" + task["id"] + "/reasoning",
                "POST",
                {"effort": "high"},
            )
            self.assertEqual(status, 200)
            self.assertEqual(updated["reasoning_effort"], "high")

            status, updated = self.request(
                base_url,
                "/api/conversations/" + task["id"] + "/fast",
                "POST",
                {"mode": "on"},
            )
            self.assertEqual(status, 200)
            self.assertEqual(updated["service_tier"], "fast")

        with harness.db() as db:
            stored = db.execute(
                "SELECT reasoning_effort,service_tier FROM tasks WHERE id=?", (task["id"],)
            ).fetchone()
        self.assertEqual(tuple(stored), ("high", "fast"))

        with mock.patch.object(harness, "agent_executable", return_value="/usr/bin/codex"):
            command = harness.command_for(harness.get_task(task["id"]), "continue", resume=True)
        self.assertIn('model_reasoning_effort="high"', command)
        self.assertIn('service_tier="fast"', command)

        with self.running_server() as base_url:
            status, updated = self.request(
                base_url,
                "/api/conversations/" + task["id"] + "/fast",
                "POST",
                {"mode": "off"},
            )
            self.assertEqual(status, 200)
            self.assertEqual(updated["service_tier"], "default")
            status, _ = self.request(
                base_url,
                "/api/conversations/" + task["id"] + "/reasoning",
                "POST",
                {"effort": "default"},
            )
            self.assertEqual(status, 200)

        with harness.db() as db:
            stored = db.execute(
                "SELECT reasoning_effort,service_tier FROM tasks WHERE id=?", (task["id"],)
            ).fetchone()
        self.assertEqual(tuple(stored), (None, "default"))
        harness.CODEX_CONFIG_PATH.write_text('service_tier="fast"\n')
        reset = conversations.mutate(task['id'], 'fast', {'mode': 'default'})
        self.assertIsNone(reset['service_tier'])

    def test_create_preserves_codex_settings_through_native_launch(self):
        harness.CODEX_CONFIG_PATH.write_text('model_reasoning_effort="low"\nservice_tier="fast"\n')
        with mock.patch.object(harness, 'start_process'), mock.patch.object(conversations, 'reserve_session_name'):
            task = conversations.mutate(None, 'create', {
                'projectId': 'test-project', 'agent': 'codex', 'readOnly': True,
                'model': 'gpt-6.1-sol', 'reasoningEffort': 'high', 'serviceTier': 'default',
                'prompt': 'Check the settings', 'requestId': 'settings-create-1234',
            })
        self.assertEqual(task['reasoning_effort'], 'high')
        self.assertEqual(task['service_tier'], 'default')
        for resume in (False, True):
            with mock.patch.object(harness, 'agent_executable', return_value='/usr/bin/codex'):
                command = harness.command_for(task, 'hello', resume=resume)
            self.assertIn('gpt-6.1-sol', command)
            self.assertIn('model_reasoning_effort="high"', command)
            self.assertIn('service_tier="default"', command)

    def test_invalid_create_settings_never_launch(self):
        for field, value in (('reasoningEffort', 'bogus'), ('serviceTier', False)):
            with self.subTest(field=field), mock.patch.object(harness, 'create_task') as create:
                with self.assertRaises(ValueError):
                    conversations.mutate(None, 'create', {
                        'projectId': 'test-project', 'agent': 'codex', 'prompt': 'hello',
                        'requestId': 'bad-settings-' + field, field: value,
                    })
                create.assert_not_called()

    def test_live_terminal_settings_fail_without_claiming_success(self):
        native_id = str(uuid.uuid4())
        self.write_scx('settings-live', native_id)
        self.write_native(native_id)
        conversations.discover()
        self.tmux_panes.return_value = [4242]
        for operation, data in (('model', {'model': 'gpt-6.1-sol'}),
                                ('reasoning', {'effort': 'high'}), ('fast', {'mode': 'off'})):
            with self.subTest(operation=operation), mock.patch.object(conversations, 'send_terminal_command') as send:
                with self.assertRaisesRegex(ValueError, 'Pause the terminal'):
                    conversations.mutate('scx-' + native_id, operation, data)
                send.assert_not_called()

    def test_observed_settings_do_not_overwrite_next_turn_selection(self):
        native_id = str(uuid.uuid4())
        self.write_scx('settings-observed', native_id)
        path = self.write_native(native_id)
        conversations.discover()
        task_id = 'scx-' + native_id
        conversations.mutate(task_id, 'model', {'model': 'gpt-6.1-sol'})
        conversations.mutate(task_id, 'reasoning', {'effort': 'high'})
        with path.open('a') as handle:
            handle.write(json.dumps({'type': 'turn_context', 'payload': {
                'model': 'gpt-6-luna', 'effort': 'low',
            }}) + '\n')
        task = conversations.get(task_id)
        self.assertEqual(task['model'], 'gpt-6.1-sol')
        self.assertEqual(task['reasoning_effort'], 'high')
        self.assertEqual(task['last_turn_settings'], {'model': 'gpt-6-luna', 'reasoning_effort': 'low'})

    def test_imported_terminal_retains_its_explicit_settings(self):
        native_id = str(uuid.uuid4())
        record = self.write_scx('settings-imported', native_id)
        record.update(reasoning_effort='max', service_tier='default')
        (conversations.SCX_DIR / 'settings-imported.json').write_text(json.dumps(record))
        self.write_native(native_id)
        conversations.discover()
        task = harness.get_task('scx-' + native_id)
        self.assertEqual(task['reasoning_effort'], 'max')
        self.assertEqual(task['service_tier'], 'default')
        self.assertEqual(harness.normalize_service_tier('priority'), 'fast')

    def test_batch_settings_restart_an_idle_terminal_once(self):
        native_id = str(uuid.uuid4())
        self.write_scx('batch-idle', native_id)
        path = self.write_native(native_id)
        conversations.discover()
        self.tmux_panes.return_value = [4242]
        self.native_processes.return_value = [4242]
        history = path.read_bytes()
        def stop(task): self.tmux_panes.return_value = []
        def resume(task): self.tmux_panes.return_value = [4242]
        catalog = {'codex': [{'id': 'gpt-6.1-sol', 'reasoning_efforts': ['high', 'max', 'ultra']}]}
        with mock.patch.object(conversations, 'model_options', return_value=catalog), \
             mock.patch.object(conversations, 'stop_terminal', side_effect=stop) as stopped, \
             mock.patch.object(conversations, 'resume_terminal', side_effect=resume) as resumed:
            result = conversations.mutate('scx-' + native_id, 'settings', {
                'model': 'gpt-6.1-sol', 'reasoningEffort': 'high', 'serviceTier': 'default',
            })
            stopped.assert_called_once()
            resumed.assert_called_once()
            self.assertIsNone(result['pending_settings'])
            self.assertIsNone(result['settings_error'])
            conversations.mutate(result['id'], 'settings', {
                'model': 'gpt-6.1-sol', 'reasoningEffort': 'high', 'serviceTier': 'default',
            })
            self.assertEqual(stopped.call_count, 1)
        self.assertEqual(result['model'], 'gpt-6.1-sol')
        self.assertEqual(result['reasoning_effort'], 'high')
        self.assertEqual(result['service_tier'], 'default')
        self.assertEqual(result['native_session_id'], native_id)
        self.assertEqual(path.read_bytes(), history)

    def test_busy_terminal_defers_settings_and_queued_message_until_idle(self):
        native_id = str(uuid.uuid4())
        self.write_scx('batch-busy', native_id)
        path = self.write_native(native_id, records=[{'type': 'event_msg', 'payload': {'type': 'task_started'}}])
        conversations.discover()
        self.tmux_panes.return_value = [4242]
        self.native_processes.return_value = [4242]
        def stop(task): self.tmux_panes.return_value = []
        def resume(task): self.tmux_panes.return_value = [4242]
        with mock.patch.object(conversations, 'model_options', return_value={}), \
             mock.patch.object(conversations, 'stop_terminal', side_effect=stop) as stopped, \
             mock.patch.object(conversations, 'resume_terminal', side_effect=resume):
            result = conversations.mutate('scx-' + native_id, 'settings', {
                'model': 'gpt-6.1-sol', 'reasoningEffort': 'high', 'serviceTier': 'default',
            })
            self.assertEqual(result['pending_settings']['model'], 'gpt-6.1-sol')
            stopped.assert_not_called()
            conversations.mutate(result['id'], 'follow-up', {'prompt': 'Use the new model', 'requestId': 'batch-next-1234'})
            self.assertFalse(conversations.dispatch_queued())
            with path.open('a') as handle:
                handle.write(json.dumps({'type': 'event_msg', 'payload': {'type': 'task_complete'}}) + '\n')
            conversations.apply_pending_settings()
            stopped.assert_called_once()
            with mock.patch.object(conversations, 'send_terminal_prompt') as sent, \
                 mock.patch.object(conversations, 'ensure_default_caveman') as caveman, \
                 mock.patch.object(harness, 'send_followup') as headless:
                self.assertTrue(conversations.dispatch_queued())
                sent.assert_called_once()
                self.assertEqual(sent.call_args.args[1], 'Use the new model')
                headless.assert_not_called()
                caveman.assert_called_once()
            self.assertIsNone(conversations.get(result['id'])['pending_settings'])

    def test_live_queued_commands_keep_the_command_delivery_path(self):
        native_id = str(uuid.uuid4())
        self.write_scx('batch-command', native_id)
        self.write_native(native_id)
        conversations.discover()
        self.tmux_panes.return_value = [4242]
        self.native_processes.return_value = [4242]
        task_id = 'scx-' + native_id
        conversations.queue_turn(task_id, 'queued-command-1234', 'fingerprint', '/status', 'command')
        with mock.patch.object(conversations, 'send_terminal_command') as command, \
             mock.patch.object(conversations, 'send_terminal_prompt') as prompt:
            self.assertTrue(conversations.dispatch_queued())
            command.assert_called_once()
            prompt.assert_not_called()

    def test_settings_wait_for_a_working_turn_and_apply_after_an_error(self):
        native_id = str(uuid.uuid4())
        self.write_scx('batch-error', native_id)
        path = self.write_native(native_id, records=[{'type': 'event_msg', 'payload': {'type': 'task_started'}}])
        conversations.discover()
        self.tmux_panes.return_value = [4242]
        self.native_processes.return_value = [4242]
        with mock.patch.object(conversations, 'model_options', return_value={}), \
             mock.patch.object(conversations, 'stop_terminal') as stopped, \
             mock.patch.object(conversations, 'resume_terminal'):
            task = conversations.mutate('scx-' + native_id, 'settings', {'model': 'gpt-6.1-sol', 'reasoningEffort': 'high'})
            stopped.assert_not_called()
            with path.open('a') as handle:
                handle.write(json.dumps({'type': 'event_msg', 'payload': {'type': 'error', 'message': 'Turn failed'}}) + '\n')
            conversations.apply_pending_settings()
            stopped.assert_called_once()
            self.assertIsNone(conversations.get(task['id'])['pending_settings'])

    def test_settings_restart_failure_is_visible_and_retryable(self):
        native_id = str(uuid.uuid4())
        self.write_scx('batch-retry', native_id)
        self.write_native(native_id)
        conversations.discover()
        self.tmux_panes.return_value = [4242]
        self.native_processes.return_value = [4242]
        payload = {'model': 'gpt-6.1-sol', 'reasoningEffort': 'high', 'serviceTier': 'fast'}
        def stop(task): self.tmux_panes.return_value = []
        with mock.patch.object(conversations, 'model_options', return_value={}), \
             mock.patch.object(conversations, 'stop_terminal', side_effect=stop), \
             mock.patch.object(conversations, 'resume_terminal', side_effect=RuntimeError('resume unavailable')) as resume:
            result = conversations.mutate('scx-' + native_id, 'settings', payload)
            self.assertEqual(result['settings_error'], 'resume unavailable')
            self.assertIsNotNone(result['pending_settings'])
            conversations.apply_pending_settings()
            self.assertEqual(resume.call_count, 1)
        with mock.patch.object(conversations, 'model_options', return_value={}), \
             mock.patch.object(conversations, 'resume_terminal') as resume:
            result = conversations.mutate(result['id'], 'settings', payload)
            resume.assert_called_once()
        self.assertIsNone(result['pending_settings'])
        self.assertIsNone(result['settings_error'])

    def test_agent_settings_are_validated_before_any_field_changes(self):
        task = self.seed_task(status='running')
        catalog = {'codex': [{'id': 'gpt-6.1-sol', 'reasoning_efforts': ['low', 'high']}]}
        with mock.patch.object(conversations, 'model_options', return_value=catalog):
            for effort in ('max', [], False):
                with self.subTest(effort=effort), self.assertRaises(ValueError):
                    conversations.mutate(task['id'], 'settings', {
                        'model': 'gpt-6.1-sol', 'reasoningEffort': effort, 'serviceTier': 'default',
                    })
            self.assertIsNone(harness.get_task(task['id'])['model'])
            result = conversations.mutate(task['id'], 'settings', {
                'model': 'gpt-6.1-sol', 'reasoningEffort': 'high', 'serviceTier': 'default',
            })
        self.assertEqual(result['reasoning_effort'], 'high')
        self.assertEqual(result['status'], 'running')

    def test_claude_and_cmd_effort_reach_the_native_command(self):
        for agent, effort in [('claude', 'xhigh'), ('cmd', 'off'), ('codex', 'ultra')]:
            with self.subTest(agent=agent), mock.patch.object(harness, 'start_process'), \
                 mock.patch.object(harness, 'agent_executable', return_value='/bin/' + agent):
                task = harness.create_task('test-project', agent, 'Settings only', reasoning_effort=effort)
                command = harness.command_for(task, 'continue', resume=False)
                self.assertIn('model_reasoning_effort="ultra"' if agent == 'codex' else '--effort', command)
                if agent != 'codex': self.assertEqual(command[command.index('--effort') + 1], effort)

    def test_metadata_mutations_do_not_touch_native_history(self):
        native_id = str(uuid.uuid4())
        self.write_scx("metadata-session", native_id)
        path = self.write_native(native_id)
        conversations.discover()
        task_id = "scx-" + native_id
        original = path.read_bytes()

        renamed = conversations.mutate(task_id, "rename", {"title": "Native title"})
        archived = conversations.mutate(task_id, "archive", {})
        restored = conversations.mutate(task_id, "restore", {})

        self.assertEqual(renamed["title"], "Native title")
        self.assertIsNotNone(archived["archived_at"])
        self.assertIsNone(restored["archived_at"])
        self.assertEqual(path.read_bytes(), original)

    def test_tmux_view_and_command_use_verified_session_only(self):
        native_id = str(uuid.uuid4())
        self.write_scx("view-session", native_id)
        self.write_native(native_id)
        conversations.discover()
        task_id = "scx-" + native_id
        self.tmux_panes.return_value = [4242]
        self.native_processes.return_value = [4242]
        commands = []

        def run(args, **_kwargs):
            commands.append(args)
            return mock.Mock(returncode=0, stdout="Codex terminal output\n")

        with mock.patch.object(conversations.subprocess, "run", side_effect=run):
            view = conversations.terminal_view(conversations.get(task_id))
            self.assertEqual(view["session"], "view-session")
            self.assertTrue(view["available"])
            self.assertEqual(view["snapshot"], "Codex terminal output\n")
            sent = conversations.mutate(
                task_id,
                "command",
                {"command": "/status", "requestId": "command-1234"},
            )
            self.assertEqual(sent["id"], task_id)
            self.assertEqual(len(commands), 3)
            self.assertEqual(commands[1], ["tmux", "send-keys", "-t", "=view-session:", "-l", "/status"])
            self.assertEqual(commands[2], ["tmux", "send-keys", "-t", "=view-session:", "Enter"])
            conversations.mutate(task_id, "command", {"command": "/status", "requestId": "command-1234"})
            self.assertEqual(len(commands), 3)

        with self.assertRaisesRegex(ValueError, "without newlines"):
            conversations.mutate(task_id, "command", {"command": "/status\nrm", "requestId": "command-5678"})

    def test_literal_scx_prompt_uses_bracketed_paste_and_rejects_controls(self):
        native_id = str(uuid.uuid4())
        self.write_scx("literal-session", native_id)
        self.write_native(native_id)
        conversations.discover()
        task = conversations.get("scx-" + native_id)
        self.tmux_panes.return_value = [4242]
        self.native_processes.return_value = [4242]
        commands = []

        def run(args, **_kwargs):
            commands.append(args)
            return mock.Mock(returncode=0, stdout="", stderr="")

        with mock.patch.object(conversations.subprocess, "run", side_effect=run):
            conversations.send_terminal_text(task, "line one\nline two\tliteral")

        self.assertEqual(commands[0], [
            "tmux", "send-keys", "-t", "=literal-session:", "-l",
            "\x1b[200~line one\nline two\tliteral\x1b[201~",
        ])
        self.assertEqual(commands[1], ["tmux", "send-keys", "-t", "=literal-session:", "Enter"])
        with self.assertRaisesRegex(ValueError, "control"):
            conversations.normalize_terminal_text("unsafe\x1b[2J")

    def test_scx_readiness_fails_closed_before_input(self):
        native_id = str(uuid.uuid4())
        self.write_scx("not-ready", native_id)
        self.write_native(native_id)
        conversations.discover()
        task = conversations.get("scx-" + native_id)
        self.tmux_panes.return_value = [4242]
        self.native_processes.return_value = [4242]
        with mock.patch.object(conversations, "tui_ready", return_value=False), self.assertRaisesRegex(
            ValueError, "not ready"
        ):
            conversations.wait_for_terminal(task, timeout=0)

    def test_recovery_never_reports_create_success_without_native_prompt_proof(self):
        native_id = str(uuid.uuid4())
        self.write_scx("proof-session", native_id)
        path = self.write_native(native_id)
        conversations.discover()
        data = {
            "projectId": "test-project",
            "agent": "codex",
            "name": "proof-session",
            "mode": "direct",
            "readOnly": True,
            "prompt": "deliver exactly once",
            "requestId": "proof-request-1234",
        }
        fingerprint = conversations.hashlib.sha256(
            json.dumps([None, "create", data], sort_keys=True).encode()
        ).hexdigest()
        conversations.begin_request(data["requestId"], fingerprint, None, data["prompt"], "create", None)

        with self.assertRaisesRegex(ValueError, "unconfirmed"):
            conversations.mutate(None, "create", data)
        with harness.db() as db:
            pending = db.execute(
                "SELECT task_id,status FROM conversation_requests WHERE id=?", (data["requestId"],)
            ).fetchone()
        self.assertEqual(pending["task_id"], "scx-" + native_id)
        self.assertEqual(pending["status"], "pending")

        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(self.native_message("user", data["prompt"])) + "\n")
        recovered = conversations.mutate(None, "create", data)
        self.assertEqual(recovered["id"], "scx-" + native_id)
        with harness.db() as db:
            self.assertEqual(
                db.execute("SELECT status FROM conversation_requests WHERE id=?", (data["requestId"],)).fetchone()[0],
                "delivered",
            )

    def test_uncertain_scx_followup_reconciles_late_native_prompt_without_resend(self):
        native_id = str(uuid.uuid4())
        path = self.write_native(native_id)
        self.write_scx("late-proof", native_id)
        conversations.discover()
        task_id = "scx-" + native_id
        prompt = "late native confirmation"
        data = {"prompt": prompt, "requestId": "late-proof-request-1234"}
        offset = path.stat().st_size
        fingerprint = conversations.hashlib.sha256(
            json.dumps([task_id, "follow-up", data], sort_keys=True).encode()
        ).hexdigest()
        conversations.begin_request(
            data["requestId"], fingerprint, task_id, prompt, "follow-up", offset
        )
        conversations.mark_request_uncertain(data["requestId"], "transport response was lost")
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(self.native_message("user", prompt)) + "\n")

        with mock.patch.object(conversations, "send_scx_prompt") as send:
            result = conversations.mutate(task_id, "follow-up", data)

        self.assertEqual(result["id"], task_id)
        send.assert_not_called()
        with harness.db() as db:
            self.assertEqual(
                db.execute(
                    "SELECT status FROM conversation_requests WHERE id=?", (data["requestId"],)
                ).fetchone()[0],
                "delivered",
            )

    def test_ambiguous_tmux_failure_keeps_create_reservation(self):
        data = {
            "projectId": "test-project",
            "agent": "codex",
            "name": "ambiguous-session",
            "mode": "direct",
            "readOnly": True,
            "prompt": "preserve this reservation",
            "requestId": "ambiguous-request-1234",
        }
        fingerprint = conversations.hashlib.sha256(
            json.dumps([None, "create", data], sort_keys=True).encode()
        ).hexdigest()
        conversations.begin_request(data["requestId"], fingerprint, None, data["prompt"], "create", None)
        with mock.patch.object(conversations, "tmux_session_state", return_value="unknown"):
            with self.assertRaisesRegex(ValueError, "unconfirmed"):
                conversations.mutate(None, "create", data)
        with harness.db() as db:
            row = db.execute(
                "SELECT status FROM conversation_requests WHERE id=?", (data["requestId"],)
            ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["status"], "pending")

    def test_named_codex_creation_uses_scx_and_keeps_native_identity(self):
        native_id = str(uuid.uuid4())
        commands = []

        def run(args, **kwargs):
            commands.append((args, kwargs))
            if args[:2] == [str(conversations.SCX_BIN), "new"]:
                self.write_native(native_id)
                self.write_scx("mobile-thread", native_id)
            return mock.Mock(returncode=0, stdout="", stderr="")

        data = {
            "projectId": "test-project",
            "agent": "codex",
            "name": "mobile-thread",
            "mode": "direct",
            "readOnly": False,
            "permissionMode": "yolo",
            "prompt": "Start from the mobile client",
            "requestId": "scx-create-1234",
            "reasoningEffort": "high",
            "serviceTier": "default",
        }
        self.tmux_panes.return_value = [4242]
        self.native_processes.return_value = [4242]
        with mock.patch.object(conversations.subprocess, "run", side_effect=run), mock.patch.object(
            conversations, "tmux_snapshot", side_effect=[
                "Composer\nAsk Codex to do anything",
                "/caveman accepted\nComposer\nAsk Codex to do anything",
            ],
        ), mock.patch.object(
            harness, "create_task", side_effect=AssertionError("named Codex must not use the harness")
        ):
            result = conversations.mutate(None, "create", data)

        self.assertEqual(result["id"], "scx-" + native_id)
        self.assertEqual(result["source"], "terminal")
        self.assertTrue(result["terminal_verified"])
        self.assertEqual(commands[0][0], [str(conversations.SCX_BIN), "new", "mobile-thread", "--yolo",
                                        "--reasoning-effort", "high", "--service-tier", "default"])
        self.assertEqual(result['reasoning_effort'], 'high')
        self.assertEqual(result['service_tier'], 'default')
        self.assertEqual(commands[0][1]["cwd"], str(self.project))
        self.assertIn(
            ["tmux", "send-keys", "-t", "=mobile-thread:", "-l",
             "\x1b[200~Start from the mobile client\x1b[201~"],
            [args for args, _kwargs in commands],
        )

    def test_move_scx_session_reassigns_project_without_losing_terminal_identity(self):
        native_id = str(uuid.uuid4())
        self.write_native(native_id)
        self.write_scx("moved-session", native_id, project=self.project)
        conversations.discover()
        target = self.root / "target-project"
        target.mkdir()
        with harness.db() as db:
            db.execute(
                "INSERT INTO projects(id, name, path, default_branch, created_at) VALUES (?, ?, ?, ?, ?)",
                ("target-project", "Target project", str(target), "main", harness.now()),
            )
        self.tmux_panes.return_value = [4242]
        self.native_processes.return_value = [4242]

        moved = conversations.mutate("scx-" + native_id, "move", {"projectId": "target-project"})

        self.assertEqual(moved["project_id"], "target-project")
        self.assertEqual(moved["project_path"], str(target))
        self.assertEqual(moved["session_project_path"], str(self.project))
        self.assertTrue(moved["terminal_verified"])
        with harness.db() as db:
            task = db.execute("SELECT project_id,project_path FROM tasks WHERE id=?", ("scx-" + native_id,)).fetchone()
            meta = db.execute("SELECT project_id,session_project_path FROM conversation_meta WHERE task_id=?", ("scx-" + native_id,)).fetchone()
        self.assertEqual(dict(task), {"project_id": "target-project", "project_path": str(target)})
        self.assertEqual(dict(meta), {"project_id": "target-project", "session_project_path": str(self.project)})

    def test_failed_named_scx_create_can_be_retried(self):
        native_id = str(uuid.uuid4())
        attempts = []
        data = {
            "projectId": "test-project",
            "agent": "codex",
            "name": "retry-thread",
            "mode": "direct",
            "readOnly": False,
            "permissionMode": "yolo",
            "prompt": "Retry this from mobile",
            "requestId": "scx-retry-1234",
        }
        self.native_processes.return_value = [4242]
        # The bulk form (no session name) answers {} so the cache falls back to this
        # per-session fake below, which is what this test is actually asserting about.
        self.tmux_panes.side_effect = lambda name=None: {} if name is None else ([4242] if conversations.scx_record(name) else [])

        def run(args, **kwargs):
            attempts.append(args)
            if args[:2] == [str(conversations.SCX_BIN), "new"]:
                if len([command for command in attempts if command[:2] == [str(conversations.SCX_BIN), "new"]]) == 1:
                    raise RuntimeError("scx: Codex executable not found")
                self.write_native(native_id)
                self.write_scx("retry-thread", native_id)
            return mock.Mock(returncode=0, stdout="", stderr="")

        with mock.patch.object(conversations, 'wait_for_caveman_feedback', return_value=('applied', conversations.SCX_TUI_READY_MARKER)), mock.patch.object(conversations.subprocess, "run", side_effect=run):
            with self.assertRaisesRegex(RuntimeError, "Codex executable"):
                conversations.mutate(None, "create", data)
            result = conversations.mutate(None, "create", data)

        self.assertEqual(result["id"], "scx-" + native_id)
        self.assertEqual(len([command for command in attempts if command[:2] == [str(conversations.SCX_BIN), "new"]]), 2)

    def test_live_codex_followup_sends_to_existing_scx_terminal(self):
        native_id = str(uuid.uuid4())
        self.write_scx("live-thread", native_id)
        self.write_native(native_id)
        conversations.discover()
        task_id = "scx-" + native_id
        self.tmux_panes.return_value = [4242]
        self.native_processes.return_value = [4242]
        commands = []

        def run(args, **_kwargs):
            commands.append(args)
            return mock.Mock(returncode=0, stdout="", stderr="")

        def capture_snapshot(name):
            sent = len([args for args in commands if "send-keys" in args])
            if sent == 0:
                return "Composer\nAsk Codex to do anything"
            self.assertEqual(len([args for args in commands if "send-keys" in args]), 2)
            return "/caveman accepted\nComposer\nAsk Codex to do anything"

        with mock.patch.object(conversations.subprocess, "run", side_effect=run), mock.patch.object(
            harness, "send_followup", side_effect=AssertionError("live Codex must stay in SCX")
        ), mock.patch.object(conversations, "tmux_snapshot", side_effect=capture_snapshot):
            result = conversations.mutate(
                task_id,
                "follow-up",
                {"prompt": "Use the existing terminal", "requestId": "scx-live-1234"},
            )

        self.assertEqual(result["id"], task_id)
        with harness.db() as db:
            self.assertEqual(db.execute("SELECT status FROM conversation_requests WHERE id=?", ("scx-live-1234",)).fetchone()[0], "delivered")
        self.assertEqual(commands, [
            ["tmux", "send-keys", "-t", "=live-thread:", "-l",
             "\x1b[200~" + conversations.CAVEMAN_COMMAND + "\x1b[201~"],
            ["tmux", "send-keys", "-t", "=live-thread:", "Enter"],
            ["tmux", "send-keys", "-t", "=live-thread:", "-l",
             "\x1b[200~Use the existing terminal\x1b[201~"],
            ["tmux", "send-keys", "-t", "=live-thread:", "Enter"],
        ])

    def test_dead_codex_followup_resumes_by_scx_name_before_sending(self):
        native_id = str(uuid.uuid4())
        self.write_scx("dead-thread", native_id)
        self.write_native(native_id)
        conversations.discover()
        task_id = "scx-" + native_id
        conversations.mutate(task_id, 'reasoning', {'effort': 'high'})
        conversations.mutate(task_id, 'fast', {'mode': 'off'})
        state_data = json.loads((conversations.SCX_DIR / 'dead-thread.json').read_text())
        self.assertEqual(state_data['reasoning_effort'], 'high')
        self.assertEqual(state_data['service_tier'], 'default')
        self.native_processes.return_value = [4242]
        commands = []

        def run(args, **kwargs):
            commands.append((args, kwargs))
            if args[:2] == [str(conversations.SCX_BIN), "resume"]:
                self.tmux_panes.return_value = [4242]
            return mock.Mock(returncode=0, stdout="", stderr="")

        with mock.patch.object(conversations, 'wait_for_caveman_feedback', return_value=('applied', conversations.SCX_TUI_READY_MARKER)), mock.patch.object(conversations.subprocess, "run", side_effect=run), mock.patch.object(
            harness, "send_followup", side_effect=AssertionError("dead SCX must resume natively")
        ):
            result = conversations.mutate(
                task_id,
                "follow-up",
                {"prompt": "Resume the saved native session", "requestId": "scx-dead-1234"},
            )

        self.assertEqual(result["id"], task_id)
        self.assertEqual(commands[0][0], [str(conversations.SCX_BIN), "resume", "dead-thread"])
        self.assertEqual(commands[0][1]["cwd"], str(self.project))
        state_data = json.loads((conversations.SCX_DIR / 'dead-thread.json').read_text())
        self.assertEqual(state_data['reasoning_effort'], 'high')
        self.assertEqual(state_data['service_tier'], 'default')
        self.assertIn(
            ["tmux", "send-keys", "-t", "=dead-thread:", "-l",
             "\x1b[200~Resume the saved native session\x1b[201~"],
            [args for args, _kwargs in commands],
        )

    def test_followup_that_fails_before_typing_can_retry(self):
        native_id = str(uuid.uuid4())
        self.write_scx("retry-thread", native_id)
        self.write_native(native_id)
        conversations.discover()
        task_id = "scx-" + native_id
        self.tmux_panes.return_value = [4242]
        data = {"prompt": "Retry the same message", "requestId": "scx-retry-1234"}

        # The pane exists but its process cannot be verified, so the send fails before
        # any text reaches the composer and the request must remain retryable.
        self.native_processes.return_value = []
        with mock.patch.object(conversations, "ensure_default_caveman"), mock.patch.object(
            conversations, "wait_for_terminal",
            side_effect=ValueError("Codex pane is not ready for input yet. Refresh and retry."),
        ), mock.patch.object(conversations.subprocess, "run") as run:
            with self.assertRaisesRegex(ValueError, "not ready"):
                conversations.mutate(task_id, "follow-up", data)
            run.assert_not_called()
        with harness.db() as db:
            status = db.execute(
                "SELECT status FROM conversation_requests WHERE id=?", (data["requestId"],)
            ).fetchone()[0]
        self.assertEqual(status, "failed")

        self.native_processes.return_value = [4242]
        commands = []

        def send(args, **_kwargs):
            commands.append(args)
            return mock.Mock(returncode=0, stdout="", stderr="")

        with mock.patch.object(conversations.subprocess, "run", side_effect=send), mock.patch.object(
            conversations, "ensure_default_caveman"
        ):
            result = conversations.mutate(task_id, "follow-up", data)

        self.assertEqual(result["id"], task_id)
        self.assertIn(
            ["tmux", "send-keys", "-t", "=retry-thread:", "-l",
             "\x1b[200~Retry the same message\x1b[201~"],
            commands,
        )
        with harness.db() as db:
            self.assertEqual(
                db.execute("SELECT status FROM conversation_requests WHERE id=?", (data["requestId"],)).fetchone()[0],
                "delivered",
            )

    def test_followup_that_fails_after_typing_stays_unconfirmed(self):
        native_id = str(uuid.uuid4())
        self.write_scx("typed-thread", native_id)
        self.write_native(native_id)
        conversations.discover()
        task_id = "scx-" + native_id
        self.tmux_panes.return_value = [4242]
        self.native_processes.return_value = [4242]
        data = {"prompt": "Maybe already sent", "requestId": "scx-typed-1234"}

        def send(args, **_kwargs):
            if args[-1] == "Enter":
                raise RuntimeError("tmux send-keys failed")
            return mock.Mock(returncode=0, stdout="", stderr="")

        with mock.patch.object(conversations.subprocess, "run", side_effect=send), mock.patch.object(
            conversations, "ensure_default_caveman"
        ):
            with self.assertRaisesRegex(RuntimeError, "send-keys"):
                conversations.mutate(task_id, "follow-up", data)

        with harness.db() as db:
            self.assertEqual(
                db.execute("SELECT status FROM conversation_requests WHERE id=?", (data["requestId"],)).fetchone()[0],
                "uncertain",
            )
        with self.assertRaisesRegex(ValueError, "unconfirmed"):
            conversations.mutate(task_id, "follow-up", data)

    def test_archiving_completed_task_preserves_worktree(self):
        task = self.seed_task()
        worktree = self.root / "completed-worktree"
        worktree.mkdir()
        harness.update_task(task["id"], worktree=str(worktree))
        archived = harness.archive_task(task["id"])
        self.assertEqual(archived["status"], "archived")
        self.assertTrue(worktree.exists())

    def test_followup_request_ids_are_idempotent_and_validated(self):
        task = self.seed_task()
        with mock.patch.object(harness, "send_followup", return_value={"id": task["id"]}) as send_followup:
            request = {"prompt": "  follow me  ", "requestId": "req-1234"}
            first = conversations.mutate(task["id"], "follow-up", request)
            second = conversations.mutate(task["id"], "follow-up", request)
            self.assertEqual(first["id"], task["id"])
            self.assertEqual(second["id"], task["id"])
            send_followup.assert_called_once_with(task["id"], "follow me")

            with self.assertRaisesRegex(ValueError, "Request identity"):
                conversations.mutate(task["id"], "follow-up", {"prompt": "different", "requestId": "req-1234"})

        uncertain = {"prompt": "might have sent", "requestId": "uncertain-1234"}
        with mock.patch.object(harness, "send_followup", side_effect=RuntimeError("transport uncertain")) as send_followup:
            with self.assertRaisesRegex(RuntimeError, "transport uncertain"):
                conversations.mutate(task["id"], "follow-up", uncertain)
            with self.assertRaisesRegex(ValueError, "unconfirmed"):
                conversations.mutate(task["id"], "follow-up", uncertain)
            send_followup.assert_called_once_with(task["id"], "might have sent")
        with harness.db() as db:
            stored = db.execute(
                "SELECT task_id,status FROM conversation_requests WHERE id=?", (uncertain["requestId"],)
            ).fetchone()
        self.assertEqual(stored["task_id"], task["id"])
        self.assertEqual(stored["status"], "uncertain")

        invalid = (
            {"prompt": "", "requestId": "req-5678"},
            {"prompt": "ok", "requestId": "short"},
            {"prompt": "ok", "requestId": "bad id!"},
            {"prompt": "ok"},
            {"prompt": "x" * 32_001, "requestId": "req-9012"},
            {"prompt": None, "requestId": "req-3456"},
        )
        for data in invalid:
            with self.subTest(data={key: value if key != "prompt" else str(value)[:20] for key, value in data.items()}):
                with self.assertRaises(ValueError):
                    conversations.mutate(task["id"], "follow-up", data)

    def test_queued_followup_returns_the_prompt_for_mobile_rendering(self):
        task = self.seed_task(status="running")
        result = conversations.mutate(
            task["id"], "follow-up", {"prompt": "show me that this is queued", "requestId": "queued-mobile-1234"}
        )

        self.assertEqual(result["queued_count"], 1)
        self.assertEqual(result["queued_messages"][0]["text"], "show me that this is queued")
        self.assertEqual(result["queued_messages"][0]["queue_status"], "queued")

    def test_takeover_verifies_terminal_identity_and_refuses_wrong_terminal(self):
        native_id = str(uuid.uuid4())
        self.write_scx("takeover-session", native_id)
        self.write_native(native_id)
        conversations.discover()
        task_id = "scx-" + native_id
        expected_pid = 4242
        live = True

        def panes(name=None):
            return {} if name is None else ([expected_pid] if live else [])

        def native_processes(_native_id):
            return [expected_pid] if live else []

        stops = []

        def runner(agent, arguments, _project, env=None):
            nonlocal live
            self.assertEqual(agent, "codex")
            self.assertEqual(arguments, ["stop", "takeover-session"])
            stops.append(arguments)
            live = False
            return mock.Mock()

        self.tmux_panes.side_effect = panes
        self.native_processes.side_effect = native_processes
        with mock.patch.object(conversations, "run_terminal", side_effect=runner), mock.patch.object(
            harness, "send_followup", return_value={"id": task_id}
        ) as send_followup:
            result = conversations.mutate(
                task_id,
                "takeover",
                {"prompt": "continue here", "requestId": "takeover-1234"},
            )
            self.assertFalse(result["terminal_live"])
            send_followup.assert_called_once_with(task_id, "continue here")
            self.assertEqual(stops, [["stop", "takeover-session"]])

        self.tmux_panes.side_effect = None
        self.tmux_panes.return_value = []
        self.native_processes.side_effect = None
        self.native_processes.return_value = []
        wrong_pid = 4343
        with mock.patch.object(conversations, "tmux_panes", return_value=[wrong_pid]), mock.patch.object(
            harness, "native_processes", return_value=[expected_pid]
        ), mock.patch.object(harness, "send_followup") as send_followup:
            with self.assertRaisesRegex(ValueError, "Cannot verify the terminal process"):
                conversations.mutate(
                    task_id,
                    "takeover",
                    {"prompt": "unsafe", "requestId": "takeover-5678"},
                )
            send_followup.assert_not_called()

    def test_session_lock_and_concurrent_resume_launch_guard(self):
        with harness.session_lock("same-session"):
            with self.assertRaisesRegex(ValueError, "already in use"):
                with harness.session_lock("same-session"):
                    pass
        with self.assertRaisesRegex(ValueError, "Invalid session identity"):
            with harness.session_lock("../unsafe"):
                pass

        task = self.seed_task()
        native_id = task["native_session_id"]
        self.native_processes.return_value = [9191]
        with mock.patch.object(harness, "command_for", return_value=["mock-agent"]), mock.patch.object(
            harness.subprocess, "Popen"
        ) as popen:
            with self.assertRaisesRegex(ValueError, "open in a terminal"):
                harness.start_process(task["id"], resume=True, prompt="blocked")
            popen.assert_not_called()

        self.native_processes.return_value = []
        entered = threading.Event()
        release = threading.Event()
        launch_errors = []

        def blocking_launch(*_args, **_kwargs):
            entered.set()
            if not release.wait(timeout=5):
                raise AssertionError("mock worker was not released")
            return harness.worker_unit_name(task["id"])

        def launch():
            try:
                harness.start_process(task["id"], resume=True, prompt="first")
            except BaseException as error:  # surfaced below after the worker is released
                launch_errors.append(error)

        with mock.patch.object(harness, "worker_unit_status", return_value=None), mock.patch.object(
            harness, "record_worker_pid"
        ), mock.patch.object(harness, "command_for", return_value=["mock-agent"]), mock.patch.object(
            harness, "launch_worker_unit", side_effect=blocking_launch
        ) as launch_worker:
            thread = threading.Thread(target=launch)
            thread.start()
            self.assertTrue(entered.wait(timeout=5))
            with self.assertRaisesRegex(ValueError, "already in use"):
                harness.start_process(task["id"], resume=True, prompt="second")
            release.set()
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive())
            self.assertEqual(launch_errors, [])
            launch_worker.assert_called_once_with(task["id"], True, "first")
        self.native_processes.assert_called_with(native_id)

    def test_codex_yolo_and_safe_modes_are_preserved_for_resume(self):
        yolo = {
            "agent": "codex",
            "native_session_id": str(uuid.uuid4()),
            "read_only": 0,
            "permission_mode": "yolo",
            "project_path": str(self.project),
            "worktree": None,
            "model": None,
        }
        safe = yolo | {"read_only": 1, "permission_mode": "read-only"}
        safe_write = yolo | {"permission_mode": "workspace-write"}
        with mock.patch.object(harness, "agent_executable", return_value="codex"):
            yolo_new = harness.command_for(yolo, "patch it", resume=False)
            yolo_resume = harness.command_for(yolo, "continue", resume=True)
            safe_new = harness.command_for(safe, "inspect", resume=False)
            safe_resume = harness.command_for(safe, "continue safely", resume=True)
            safe_write_resume = harness.command_for(safe_write, "continue writing", resume=True)

        self.assertIn("--dangerously-bypass-approvals-and-sandbox", yolo_new)
        self.assertIn("--dangerously-bypass-approvals-and-sandbox", yolo_resume)
        self.assertNotIn("--sandbox", yolo_new)
        self.assertNotIn("sandbox_mode", yolo_resume)
        self.assertEqual(safe_new[safe_new.index("--sandbox") + 1], "read-only")
        self.assertIn('sandbox_mode="read-only"', safe_resume)
        self.assertIn('sandbox_mode="workspace-write"', safe_write_resume)

    def test_codex_writing_default_is_yolo_and_workspace_write_is_explicit(self):
        with mock.patch.object(harness, "start_process"), mock.patch.object(
            harness, "make_worktree", return_value=("branch", str(self.project))
        ):
            yolo = harness.create_task("test-project", "codex", "default yolo", read_only=False)
            safe = harness.create_task(
                "test-project", "codex", "explicit safe", read_only=False, permission_mode="workspace-write"
            )

        self.assertEqual(yolo["permission_mode"], "yolo")
        self.assertEqual(safe["permission_mode"], "workspace-write")

    def test_agy_yolo_uses_skip_permissions_flag(self):
        with mock.patch.object(harness, "start_process"), mock.patch.object(
            harness, "make_worktree", return_value=("branch", str(self.project))
        ):
            task = harness.create_task("test-project", "agy", "unrestricted AGY", read_only=False, permission_mode="yolo")

        self.assertEqual(task["permission_mode"], "yolo")
        with mock.patch.object(harness, "agent_executable", return_value="/usr/bin/agy"):
            command = harness.command_for(task, "continue", resume=False)
        self.assertIn("--dangerously-skip-permissions", command)

    def test_create_task_does_not_create_worktree_by_default(self):
        with mock.patch.object(harness, "start_process"), mock.patch.object(
            harness, "make_worktree", return_value=("agent/agy/task-12345678", str(self.project))
        ) as make_wt:
            task = harness.create_task("test-project", "agy", "work directly", read_only=False, permission_mode="yolo")
        make_wt.assert_not_called()
        self.assertIsNone(task["worktree"])
        self.assertIsNone(task["branch"])
        self.assertEqual(harness.task_cwd(task), self.project)

        with mock.patch.object(harness, "start_process"), mock.patch.object(
            harness, "make_worktree", return_value=("agent/agy/task-87654321", str(self.project))
        ) as make_wt:
            explicit = harness.create_task(
                "test-project", "agy", "explicit worktree", read_only=False, create_worktree=True
            )
        make_wt.assert_called_once()
        self.assertEqual(explicit["worktree"], str(self.project))
        self.assertEqual(explicit["branch"], "agent/agy/task-87654321")

    def test_native_head_is_processed_once_so_a_late_model_is_still_learned(self):
        """The head replay is gated on activity, not on the model, without losing discovery."""
        native_id = str(uuid.uuid4())
        self.write_scx("late-head-session", native_id)
        path = self.write_native(native_id, records=[])
        conversations.discover()
        task_id = "scx-" + native_id
        self.assertIsNone(conversations.get(task_id)["model"])

        with path.open("a") as handle:
            handle.write(json.dumps({"type": "turn_context", "payload": {
                "model": "gpt-5.6-luna", "sandbox_policy": {"type": "read-only"}}}) + "\n")

        task = conversations.get(task_id)
        self.assertEqual(task["model"], "gpt-5.6-luna")
        self.assertEqual(task["read_only"], 1)

    def test_native_sync_imports_each_message_once_when_the_model_is_unknown(self):
        native_id = str(uuid.uuid4())
        self.write_scx("no-model-session", native_id)
        self.write_native(native_id, records=[
            self.native_message("user", "first question"),
            self.native_message("assistant", "first answer"),
        ])
        conversations.discover()
        task_id = "scx-" + native_id

        for _ in range(3):
            conversations.get(task_id)

        with harness.db() as db:
            count = db.execute(
                "SELECT COUNT(*) FROM events WHERE task_id=? AND stream='native'", (task_id,)
            ).fetchone()[0]
        self.assertEqual(count, 2)

    def test_db_connections_are_closed_when_their_block_ends(self):
        import sqlite3

        with harness.db() as connection:
            connection.execute("SELECT 1")
        with self.assertRaises(sqlite3.ProgrammingError):
            connection.execute("SELECT 1")

    def test_init_db_migrates_a_database_only_once(self):
        harness._schema_ready.pop(str(harness.DB_PATH), None)
        with mock.patch.object(harness, "_init_schema") as schema:
            harness.init_db()
            harness.init_db()
            harness.init_db()
        self.assertEqual(schema.call_count, 1)

    def test_reconcile_keeps_tasks_alive_when_the_systemd_query_fails(self):
        """A transient systemd failure must not be read as 'the worker disappeared'."""
        with mock.patch.object(harness, "start_process"), mock.patch.object(
            harness, "make_worktree", return_value=("branch", str(self.project))
        ):
            task = harness.create_task("test-project", "agy", "systemd hiccup", read_only=False)
        harness.update_task(task["id"], status="running", worker_unit=harness.worker_unit_name(task["id"]))

        failed = mock.Mock(returncode=1, stdout="", stderr="Failed to connect to bus: No such file or directory")
        with mock.patch.object(harness, "systemctl_user", return_value=failed):
            harness.reconcile()
            current = harness.get_task(task["id"])
        self.assertEqual(current["status"], "running")
        self.assertIsNone(current.get("error"))

    def test_redaction_covers_json_and_assignment_credential_shapes(self):
        cases = {
            "password=hunter2": "hunter2",
            "AWS_SECRET_ACCESS_KEY=abcdEFGH1234": "abcdEFGH1234",
            '{"api_key": "opaque-value"}': "opaque-value",
            "client_secret: 'topsecret'": "topsecret",
            "-----BEGIN RSA PRIVATE KEY-----\nMIIsecret\n-----END RSA PRIVATE KEY-----": "MIIsecret",
        }
        for text, secret in cases.items():
            self.assertNotIn(secret, harness.redact(text), text)

    def test_listing_snapshot_is_shared_then_recomputed_after_a_mutation(self):
        with mock.patch.object(conversations, "LISTING_SNAPSHOT_TTL", 60):
            first = conversations.listing_snapshot()
            self.assertIs(conversations.listing_snapshot(), first)
            conversations.invalidate_listing_snapshot()
            self.assertIsNot(conversations.listing_snapshot(), first)

    def test_listing_snapshot_recomputes_when_a_computing_pass_is_wedged(self):
        key = str(harness.DB_PATH)
        self.addCleanup(conversations.invalidate_listing_snapshot)
        with conversations._listing_snapshot_lock:
            conversations._listing_snapshot[key] = {
                'computing': True, 'started': time.monotonic() - 1000.0, 'at': 0.0, 'value': None,
            }
        with mock.patch.object(conversations, "listing", return_value={"conversations": [], "projects": []}):
            value = conversations.listing_snapshot()
        self.assertEqual(value, {"conversations": [], "projects": []})
        self.assertFalse(conversations._listing_snapshot[key]['computing'])

    def test_listing_skips_detail_queries_and_omits_their_fields(self):
        self.seed_task()
        with mock.patch.object(conversations, "discover_projects"), \
                mock.patch.object(conversations, "discover"), \
                mock.patch.object(conversations, "cleanup_archived"), \
                mock.patch.object(conversations, "latest_assistant_answer", side_effect=AssertionError("list scanned events")), \
                mock.patch.object(conversations, "maybe_publish_checkpoint", side_effect=AssertionError("list published checkpoint")), \
                mock.patch.object(harness, "dev_for_task", side_effect=AssertionError("list requested dev details")), \
                mock.patch.object(harness, "get_task_claims", side_effect=AssertionError("list requested claims")), \
                mock.patch.object(harness, "check_claim_conflicts", side_effect=AssertionError("list requested conflicts")):
            result = conversations.listing()
        entry = result["conversations"][0]
        for key in ("dev", "file_claims", "claim_conflicts", "worktree", "project_path", "native_session_id", "queued_messages", "base_commit_sha"):
            self.assertNotIn(key, entry)

    def test_listing_trims_summary_omits_defaults_and_supports_filters(self):
        self.seed_task(task_id="old-active", prompt="A" * 300)
        harness.update_task("old-active", created_at="2026-11-19T00:00:00Z", finished_at="2026-11-19T00:00:00Z")
        self.seed_task(task_id="new-active", prompt="B" * 300)
        harness.update_task("new-active", created_at="2026-11-20T01:00:00Z", finished_at="2026-11-20T01:00:00Z")
        self.seed_task(task_id="arch-task", prompt="C" * 300)
        harness.update_task("arch-task", created_at="2026-11-20T02:00:00Z", finished_at="2026-11-20T02:00:00Z", archived_at="2026-11-20T03:00:00Z")
        with harness.db() as db:
            db.execute("UPDATE events SET created_at='2026-11-19T00:00:00Z' WHERE task_id='old-active'")
            db.execute("UPDATE events SET created_at='2026-11-20T01:00:00Z' WHERE task_id='new-active'")
            db.execute("UPDATE events SET created_at='2026-11-20T02:00:00Z' WHERE task_id='arch-task'")

        with mock.patch.object(conversations, "discover_projects"), \
                mock.patch.object(conversations, "discover"), \
                mock.patch.object(conversations, "cleanup_archived"):
            full = conversations.listing()

        by_id = {c["id"]: c for c in full["conversations"]}
        self.assertLessEqual(len(by_id["new-active"]["summary"]), conversations.LISTING_SUMMARY_LIMIT)
        self.assertTrue(by_id["new-active"]["summary"].endswith("…"))
        self.assertNotIn("summary", by_id["arch-task"])
        self.assertNotIn("queued_count", by_id["new-active"])
        self.assertNotIn("review_required", by_id["new-active"])

        active_only = conversations.filter_listing(full, archived="0")
        self.assertEqual([c["id"] for c in active_only["conversations"]], ["new-active", "old-active"])
        self.assertEqual(active_only["total"], 2)

        archived_only = conversations.filter_listing(full, archived="1")
        self.assertEqual([c["id"] for c in archived_only["conversations"]], ["arch-task"])

        since_only = conversations.filter_listing(full, since="2026-11-20T00:00:00Z")
        self.assertEqual([c["id"] for c in since_only["conversations"]], ["arch-task", "new-active"])

        limited = conversations.filter_listing(full, limit=1)
        self.assertEqual(len(limited["conversations"]), 1)
        self.assertTrue(limited["has_more"])
        self.assertEqual(limited["total"], 3)

        with self.assertRaises(ValueError):
            conversations.filter_listing(full, limit=0)
        with self.assertRaises(ValueError):
            conversations.filter_listing(full, since="not-a-timestamp")
        with self.assertRaises(ValueError):
            conversations.filter_listing(full, archived="maybe")

    def test_sync_hub_terminal_records_does_not_rewrite_unchanged_display_name(self):
        native_id = str(uuid.uuid4())
        self.write_scx("stable-name", native_id, display_name="stable-name")
        self.write_native(native_id)
        conversations.discover()
        with mock.patch.object(conversations, "write_terminal_state", side_effect=AssertionError("unexpected rewrite")):
            conversations.sync_hub_terminal_records()

    def test_discover_skips_native_path_when_valid_and_negative_caches_missing(self):
        native_ok = str(uuid.uuid4())
        native_missing = str(uuid.uuid4())
        self.write_scx("valid-session", native_ok)
        self.write_native(native_ok)
        conversations.discover()

        # Once valid native_path is stored, repeated discover() does not re-scan native_path.
        with mock.patch.object(conversations, "native_path", side_effect=AssertionError("rescanned valid path")):
            conversations.discover()

        # Missing transcript hits negative cache until invalidate_terminal_cache() is called.
        self.write_scx("missing-session", native_missing)
        with mock.patch.object(conversations, "native_path", return_value=None) as lookup:
            conversations.discover()
            conversations.discover()
            self.assertEqual(lookup.call_count, 1)
            conversations.invalidate_terminal_cache()
            conversations.discover()
            self.assertEqual(lookup.call_count, 2)

    def test_sync_native_is_zero_lock_when_unchanged(self):
        native_id = str(uuid.uuid4())
        self.write_scx("zero-lock-session", native_id)
        self.write_native(native_id, records=[self.native_message("assistant", "done")])
        conversations.discover()
        task_id = "scx-" + native_id
        conversations.sync_native(task_id)

        class FailLock:
            def __enter__(self):
                raise AssertionError("LOCK acquired on unchanged transcript")

            def __exit__(self, *_args):
                return False

        with mock.patch.object(conversations, "LOCK", FailLock()):
            conversations.sync_native(task_id)

    def test_listing_snapshot_stale_while_revalidate_and_wire_cache(self):
        self.addCleanup(conversations.invalidate_listing_snapshot)
        first = {"conversations": [{"id": "a"}], "projects": []}
        second = {"conversations": [{"id": "b"}], "projects": []}
        refreshed = threading.Event()
        calls = 0

        def fake_listing():
            nonlocal calls
            calls += 1
            if calls == 1:
                return first
            refreshed.set()
            return second

        with mock.patch.object(conversations, "listing", side_effect=fake_listing):
            with mock.patch.object(conversations, "LISTING_SNAPSHOT_TTL", 60):
                self.assertIs(conversations.listing_snapshot(), first)
                etag1, body1, gz1 = conversations.listing_snapshot_wire()
                etag2, body2, gz2 = conversations.listing_snapshot_wire()
                self.assertEqual(etag1, etag2)
                self.assertIs(body1, body2)
                self.assertIs(gz1, gz2)
            with mock.patch.object(conversations, "LISTING_SNAPSHOT_TTL", 0):
                # Expired snapshot serves stale immediately and triggers one background refresh.
                self.assertIs(conversations.listing_snapshot(), first)
        self.assertTrue(refreshed.wait(2))
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            with mock.patch.object(conversations, "LISTING_SNAPSHOT_TTL", 60):
                if conversations.listing_snapshot() is second:
                    break
            time.sleep(0.01)
        with mock.patch.object(conversations, "LISTING_SNAPSHOT_TTL", 60):
            self.assertIs(conversations.listing_snapshot(), second)

        conversations.invalidate_listing_snapshot()
        tiny = {"conversations": [], "projects": []}
        with mock.patch.object(conversations, "listing", return_value=tiny):
            _etag, _body, gz_tiny = conversations.listing_snapshot_wire()
        self.assertIsNone(gz_tiny)

    def test_without_global_lock_unwinds_nested_rlock_and_restores_depth(self):
        acquired_elsewhere = threading.Event()

        def probe():
            def check():
                if conversations.LOCK.acquire(blocking=False):
                    try:
                        acquired_elsewhere.set()
                    finally:
                        conversations.LOCK.release()

            t = threading.Thread(target=check)
            t.start()
            t.join(timeout=2)
            return "ok"

        with conversations.LOCK:
            with conversations.LOCK:
                result = conversations.without_global_lock(probe)
            self.assertEqual(result, "ok")
        self.assertTrue(acquired_elsewhere.is_set())
        # Confirm LOCK was fully restored and released cleanly on exit from both `with` blocks.
        self.assertTrue(conversations.LOCK.acquire(blocking=False))
        conversations.LOCK.release()

    def test_keep_terminal_sessions_alive_retries_transient_errors_and_prunes(self):
        native_id = str(uuid.uuid4())
        self.write_scx("keepalive-session", native_id)
        self.write_native(native_id)
        conversations.discover()
        task_id = "scx-" + native_id
        harness.update_task(task_id, finished_at=harness.now())
        conversations._keepalive_seen.clear()
        conversations._keepalive_seen["expired-task"] = ("2020-01-01T00:00:00Z", 1, True)

        with mock.patch.object(conversations, "resume_terminal", side_effect=[RuntimeError("blip"), RuntimeError("blip2"), None]) as resume:
            conversations.keep_terminal_sessions_alive()
            self.assertNotIn("expired-task", conversations._keepalive_seen)
            conversations.keep_terminal_sessions_alive()
            conversations.keep_terminal_sessions_alive()
            conversations.keep_terminal_sessions_alive()
        self.assertEqual(resume.call_count, 3)

        # Exhausting 3 failures stops retrying for that finished_at.
        conversations._keepalive_seen.clear()
        with mock.patch.object(conversations, "resume_terminal", side_effect=RuntimeError("always")) as resume:
            for _ in range(5):
                conversations.keep_terminal_sessions_alive()
        self.assertEqual(resume.call_count, 3)

    def test_auto_session_name_caps_slow_namer_and_falls_back_to_slug(self):
        gate = threading.Event()
        self.addCleanup(gate.set)

        def slow_decide(_prompt, timeout=None):
            gate.wait(2)
            return "too-late-name"

        with mock.patch.object(conversations.session_namer, "enabled", return_value=True), \
                mock.patch.object(conversations.session_namer, "decide", side_effect=slow_decide), \
                mock.patch.object(conversations, "AUTO_NAME_SYNC_WAIT", 0.05):
            started = time.monotonic()
            chosen = conversations.auto_session_name({"prompt": "Add dark mode toggle"}, None)
            elapsed = time.monotonic() - started
        self.assertLess(elapsed, 0.5)
        self.assertEqual(chosen, "add-dark-mode")

    def test_terminal_check_uses_cached_state_without_sync_or_fresh_proc(self):
        native_id = str(uuid.uuid4())
        self.write_scx("check-session", native_id)
        self.write_native(native_id)
        conversations.discover()
        task_id = "scx-" + native_id
        with mock.patch.object(conversations, "tmux_panes", return_value={"check-session": [4242]}), \
                mock.patch.object(conversations, "sync_native", side_effect=AssertionError("terminal_check synced")), \
                mock.patch.object(conversations, "maybe_publish_checkpoint", side_effect=AssertionError("terminal_check checkpointed")):
            self.assertEqual(conversations.terminal_check(task_id), "check-session")

    def test_push_candidates_queries_only_attention_tasks(self):
        self.seed_task(task_id="ok-task", status="finished")
        self.seed_task(task_id="bad-task", status="failed")
        with mock.patch.object(conversations, "listing_snapshot", side_effect=AssertionError("used full listing")):
            candidates = conversations.push_candidates()["conversations"]
        ids = [item["id"] for item in candidates]
        self.assertIn("bad-task", ids)
        self.assertNotIn("ok-task", ids)

    def test_listing_snapshot_throttles_maintenance_while_direct_listing_runs_it(self):
        self.addCleanup(conversations.invalidate_listing_snapshot)
        conversations._snapshot_maintenance.pop(str(harness.DB_PATH), None)
        with mock.patch.object(conversations, "discover_projects") as disc_proj, \
                mock.patch.object(conversations, "discover") as disc, \
                mock.patch.object(conversations, "cleanup_archived") as cleanup:
            conversations.listing()
            self.assertEqual((disc_proj.call_count, disc.call_count, cleanup.call_count), (1, 1, 1))
            with mock.patch.object(conversations, "LISTING_SNAPSHOT_TTL", 0):
                conversations.listing_snapshot()
                self.assertEqual((disc_proj.call_count, disc.call_count, cleanup.call_count), (2, 2, 2))
                # Immediate second snapshot refresh within maintenance TTLs skips maintenance.
                conversations.invalidate_listing_snapshot()
                conversations.listing_snapshot()
                self.assertEqual((disc_proj.call_count, disc.call_count, cleanup.call_count), (2, 2, 2))

    def test_review_acknowledgement_tracks_the_current_explicit_completion(self):
        task = self.seed_task(task_id="reviewable-completion")
        with harness.db() as db:
            db.execute("INSERT INTO conversation_meta(task_id,agent_done_at) VALUES (?,?)",
                       (task["id"], harness.now()))
        harness.append_event(task["id"], "native", json.dumps({"role": "assistant", "text": "First completion"}))

        first = conversations.get(task["id"])
        self.assertTrue(first["completion_stamp"])
        self.assertTrue(first["review_required"])
        self.assertIsNone(first["reviewed_completion_stamp"])

        # An answer arriving after the list rendered its old completion makes that
        # acknowledgement stale; it must not mark the newer work as reviewed.
        harness.append_event(task["id"], "native", json.dumps({"role": "assistant", "text": "Updated completion"}))
        with self.assertRaisesRegex(ValueError, "completion changed"):
            conversations.mutate(task["id"], "review", {
                "reviewed": True, "completionStamp": first["completion_stamp"],
            })
        current = conversations.get(task["id"])
        self.assertTrue(current["review_required"])
        reviewed = conversations.mutate(task["id"], "review", {
            "reviewed": True, "completionStamp": current["completion_stamp"],
        })
        self.assertFalse(reviewed["review_required"])
        self.assertEqual(reviewed["reviewed_completion_stamp"], current["completion_stamp"])
        reopened = conversations.mutate(task["id"], "review", {
            "reviewed": False, "completionStamp": current["completion_stamp"],
        })
        self.assertTrue(reopened["review_required"])

    def test_resolving_an_error_hides_it_until_a_different_failure_arrives(self):
        task = self.seed_task(task_id="resolvable-failure", status="failed")
        with harness.db() as db:
            db.execute("INSERT INTO conversation_meta(task_id) VALUES (?)", (task["id"],))
            db.execute("UPDATE tasks SET error=?, agent='claude' WHERE id=?", ("Agent reported status failed", task["id"]))

        failed = conversations.get(task["id"])
        self.assertEqual(failed["activity_status"], "blocked")
        self.assertEqual(failed["error"], "Agent reported status failed")
        self.assertTrue(failed["error_signature"])
        self.assertFalse(failed["error_resolved"])

        with self.assertRaisesRegex(ValueError, "error changed"):
            conversations.mutate(task["id"], "resolve-error", {"errorSignature": "stale"})
        with self.assertRaisesRegex(ValueError, "errorSignature is required"):
            conversations.mutate(task["id"], "resolve-error", {})

        resolved = conversations.mutate(task["id"], "resolve-error", {"errorSignature": failed["error_signature"]})
        self.assertTrue(resolved["error_resolved"])
        self.assertIsNone(resolved["error"])
        self.assertIsNone(resolved["error_signature"])
        self.assertIsNone(resolved["attention_reason"])
        self.assertEqual(resolved["activity_status"], "idle")
        # Resolving leaves the recorded failure alone; only what the Hub shows changes.
        self.assertEqual(conversations.get(task["id"])["error_resolved"], True)
        with harness.db() as db:
            self.assertEqual(db.execute("SELECT error FROM tasks WHERE id=?", (task["id"],)).fetchone()["error"],
                             "Agent reported status failed")

        with harness.db() as db:
            db.execute("UPDATE tasks SET error=? WHERE id=?", ("Worker unit disappeared", task["id"]))
        again = conversations.get(task["id"])
        self.assertFalse(again["error_resolved"])
        self.assertEqual(again["activity_status"], "blocked")
        self.assertEqual(again["error"], "Worker unit disappeared")

    def test_resolving_an_error_covers_native_error_attention(self):
        task = self.seed_task(task_id="resolvable-attention")
        attention = json.dumps({"type": "error", "text": "API error: RESOURCE_EXHAUSTED"})
        with harness.db() as db:
            db.execute("INSERT INTO conversation_meta(task_id,attention_reason) VALUES (?,?)", (task["id"], attention))
            db.execute("UPDATE tasks SET agent='claude' WHERE id=?", (task["id"],))
        flagged = conversations.get(task["id"])
        self.assertEqual(flagged["attention_reason"]["type"], "error")
        resolved = conversations.mutate(task["id"], "resolve-error", {"errorSignature": flagged["error_signature"]})
        self.assertIsNone(resolved["attention_reason"])

        clean = self.seed_task(task_id="nothing-to-resolve")
        with harness.db() as db:
            db.execute("INSERT INTO conversation_meta(task_id) VALUES (?)", (clean["id"],))
            db.execute("UPDATE tasks SET agent='claude' WHERE id=?", (clean["id"],))
        self.assertIsNone(conversations.get(clean["id"])["error_signature"])
        with self.assertRaisesRegex(ValueError, "error changed"):
            conversations.mutate(clean["id"], "resolve-error", {"errorSignature": "anything"})

    def test_idle_assistant_text_does_not_create_review_work(self):
        task = self.seed_task(task_id="idle-assistant")
        harness.append_event(task["id"], "native", json.dumps({"role": "assistant", "text": "An ordinary answer"}))
        result = conversations.get(task["id"])
        self.assertIsNone(result["completion_stamp"])
        self.assertFalse(result["review_required"])

    def test_lexical_search_returns_redacted_project_scoped_message_and_checkpoint_hits(self):
        task = self.seed_task(task_id="searchable-conversation")
        harness.append_event(task["id"], "input", "Café inventory report password=hunter2")
        with harness.db() as db:
            db.execute(
                "INSERT INTO conversation_meta(task_id,project_id,checkpoint_text,checkpoint_at) VALUES (?,?,?,?)",
                (task["id"], "test-project", "Agent Hub checkpoint\n\nUniqueCheckpointNeedle", harness.now()),
            )

        message_hits = conversations.search("cafe", project_id="test-project")["results"]
        self.assertTrue(any(hit["source"] == "message" and hit["task_id"] == task["id"] for hit in message_hits))
        message_hit = next(hit for hit in message_hits if hit["source"] == "message")
        self.assertIsNotNone(message_hit["message_id"])
        self.assertNotIn("hunter2", message_hit["snippet"])
        self.assertEqual(conversations.search("cafe", project_id="another-project")["results"], [])

        checkpoint_hits = conversations.search("UniqueCheckpointNeedle", project_id="test-project")["results"]
        self.assertTrue(any(hit["source"] == "checkpoint" and hit["task_id"] == task["id"]
                            for hit in checkpoint_hits))

        # The FTS delete trigger keeps pruned messages out of subsequent results.
        with harness.db() as db:
            db.execute("DELETE FROM events WHERE task_id=? AND stream='input'", (task["id"],))
        self.assertFalse(any(hit["source"] == "message" for hit in conversations.search("cafe")["results"]))

    def test_search_index_migration_resumes_between_batches_with_live_writes(self):
        task = self.seed_task(task_id="search-index-migration")
        event_ids = []
        for number in range(5):
            harness.append_event(task["id"], "input", f"MigrationOldToken{number}")
        with harness.db() as db:
            event_ids = {row["text"]: row["id"] for row in db.execute(
                "SELECT id,text FROM events WHERE task_id=?", (task["id"],)
            )}
            db.execute(
                "INSERT INTO conversation_meta(task_id,project_id,checkpoint_text,checkpoint_at) VALUES (?,?,?,?)",
                (task["id"], "test-project", "MigrationCheckpointOld", harness.now()),
            )
            # Model the deployed v1 external-content indexes; this migration may replace
            # only these derived tables, while all source rows remain the authority.
            for name in conversations._SEARCH_TRIGGERS:
                db.execute(f"DROP TRIGGER IF EXISTS {name}")
            db.execute("DROP TABLE conversation_events_fts")
            db.execute("DROP TABLE conversation_checkpoints_fts")
            db.execute("CREATE VIRTUAL TABLE conversation_events_fts USING fts5(text, content='events', content_rowid='id')")
            db.execute("CREATE VIRTUAL TABLE conversation_checkpoints_fts USING fts5(checkpoint_text, content='conversation_meta', content_rowid='rowid')")
            db.execute("DELETE FROM conversation_search_schema")
            db.execute("INSERT INTO conversation_search_schema(version) VALUES (1)")

        real_db = harness.db
        interrupted = {"value": False}

        @contextmanager
        def interrupt_after_first_batch():
            reached_batch = False
            with real_db() as db:
                yield db
                state = db.execute(
                    "SELECT event_cursor FROM conversation_search_schema WHERE version=2"
                ).fetchone()
                reached_batch = bool(state and state[0] >= 2 and not interrupted["value"])
            if reached_batch:
                # This independent writer commits after one backfill transaction and
                # before the next batch, exercising the live insert trigger.
                with real_db() as writer:
                    writer.execute(
                        "INSERT INTO events(task_id,created_at,stream,text) VALUES (?,?,?,?)",
                        (task["id"], harness.now(), "input", "MigrationConcurrentWriterToken"),
                    )
                interrupted["value"] = True
                raise RuntimeError("simulated process interruption after first FTS batch")

        with mock.patch.object(conversations, "SEARCH_INDEX_BATCH_SIZE", 2), \
             mock.patch.object(harness, "db", side_effect=interrupt_after_first_batch):
            with self.assertRaisesRegex(RuntimeError, "simulated process interruption"):
                conversations.init()

        # A fresh process resumes from the committed cursor instead of rebuilding the
        # whole index. All source rows and the inter-batch write must be searchable.
        with mock.patch.object(conversations, "SEARCH_INDEX_BATCH_SIZE", 2):
            conversations.init()
        for number in range(5):
            hits = conversations.search(f"MigrationOldToken{number}")["results"]
            self.assertTrue(any(hit["task_id"] == task["id"] for hit in hits), number)
        self.assertTrue(any(hit["task_id"] == task["id"] for hit in
                            conversations.search("MigrationConcurrentWriterToken")["results"]))
        self.assertTrue(any(hit["source"] == "checkpoint" and hit["task_id"] == task["id"] for hit in
                            conversations.search("MigrationCheckpointOld")["results"]))

        with harness.db() as db:
            db.execute("UPDATE events SET text='MigrationUpdatedToken' WHERE id=?",
                       (event_ids["MigrationOldToken0"],))
            db.execute("DELETE FROM events WHERE id=?", (event_ids["MigrationOldToken1"],))
            db.execute("UPDATE conversation_meta SET checkpoint_text='MigrationCheckpointUpdated' WHERE task_id=?",
                       (task["id"],))
        self.assertFalse(conversations.search("MigrationOldToken0")["results"])
        self.assertFalse(conversations.search("MigrationOldToken1")["results"])
        self.assertTrue(any(hit["task_id"] == task["id"] for hit in
                            conversations.search("MigrationUpdatedToken")["results"]))
        self.assertFalse(any(hit["source"] == "checkpoint" for hit in
                             conversations.search("MigrationCheckpointOld")["results"]))
        self.assertTrue(any(hit["source"] == "checkpoint" and hit["task_id"] == task["id"] for hit in
                            conversations.search("MigrationCheckpointUpdated")["results"]))

    def test_get_can_skip_the_native_pass_for_a_caller_that_already_synced(self):
        task = self.seed_task()
        with mock.patch.object(conversations, "sync_native") as sync:
            conversations.get(task["id"], sync=False)
            sync.assert_not_called()
            conversations.get(task["id"])
            sync.assert_called_once_with(task["id"])

    def test_queued_request_retry_is_idempotent_once_accepted(self):
        task = self.seed_task(status="running")
        request = {"prompt": "queued once", "requestId": "queued-idempotent-1234"}
        first = conversations.mutate(task["id"], "follow-up", request)

        # The response was lost and the client retries the identical request. Leaving the
        # request pending with no prompt made this fail as "unconfirmed" even though the
        # message was accepted; it must be idempotent instead.
        second = conversations.mutate(task["id"], "follow-up", dict(request))
        self.assertEqual(second["id"], first["id"])
        self.assertEqual(second["queued_count"], 1)
        with harness.db() as db:
            row = db.execute(
                "SELECT status FROM conversation_requests WHERE id=?", ("queued-idempotent-1234",)
            ).fetchone()
            self.assertEqual(row["status"], "delivered")

    def test_followup_on_running_hub_task_with_terminal_record_queues_instead_of_spawning_second_process(self):
        native_id = str(uuid.uuid4())
        task = self.seed_task(task_id="running-with-record", status="running", native_id=native_id)
        self.write_cmd_terminal("running-record-cmd", native_id)
        with harness.db() as db:
            db.execute("UPDATE tasks SET agent='cmd' WHERE id=?", (task["id"],))
            db.execute("INSERT OR REPLACE INTO conversation_meta(task_id, scx_name) VALUES (?, ?)",
                       (task["id"], "running-record-cmd"))
        with mock.patch.object(conversations, "tmux_panes", return_value=[]), \
                mock.patch.object(conversations, "send_terminal_prompt", side_effect=AssertionError("must not start terminal while Hub turn is running")):
            updated = conversations.mutate(task["id"], "follow-up", {
                "prompt": "So? How are things?",
                "requestId": "req-queue-while-running",
            })
            self.assertEqual(updated["queued_count"], 1)
            self.assertEqual(updated["queued_messages"][0]["text"], "So? How are things?")
            with self.assertRaisesRegex(ValueError, "currently running"):
                conversations.resume_terminal(conversations.get(task["id"], sync=False))

    def queue_helper(self, task, prompts):
        """Queue turns directly, numbered the way the app numbers them."""
        queue_ids = []
        with harness.db() as db:
            for index, prompt in enumerate(prompts):
                request_id = f"req-{task['id']}-{index}"
                db.execute(
                    "INSERT INTO conversation_requests(id,fingerprint,task_id) VALUES (?,?,?)",
                    (request_id, "fingerprint", task["id"]),
                )
                cursor = db.execute(
                    "INSERT INTO conversation_queue(task_id,request_id,prompt,kind,created_at,queue_order)"
                    " VALUES (?,?,?,?,?,(SELECT COALESCE(MAX(queue_order),0)+1 FROM conversation_queue WHERE task_id=?))",
                    (task["id"], request_id, prompt, "message", harness.now(), task["id"]),
                )
                queue_ids.append(cursor.lastrowid)
        return queue_ids

    def queued_texts(self, task_id):
        return [item["text"] for item in conversations.get(task_id)["queued_messages"]]

    def test_queue_reorder_decides_which_waiting_turn_is_sent_first(self):
        task = self.seed_task()
        _, second = self.queue_helper(task, ["first", "second"])
        self.assertEqual(self.queued_texts(task["id"]), ["first", "second"])

        # Reordering is allowed while the agent is mid-turn: that is when a queue exists to
        # change your mind about.
        conversations.mutate(task["id"], "queue", {"queueId": second, "action": "up"})
        self.assertEqual(self.queued_texts(task["id"]), ["second", "first"])

        sent = []
        with mock.patch.object(
            harness, "send_followup", side_effect=lambda task_id, prompt: sent.append(prompt) or harness.get_task(task_id)
        ):
            self.assertTrue(conversations.dispatch_queued())
        self.assertEqual(sent, ["second"], "the dispatcher must follow the order the user chose")

    def test_queue_reorder_refuses_to_move_past_either_end(self):
        task = self.seed_task(status="running")
        first, second = self.queue_helper(task, ["first", "second"])
        with self.assertRaises(ValueError):
            conversations.mutate(task["id"], "queue", {"queueId": first, "action": "up"})
        with self.assertRaises(ValueError):
            conversations.mutate(task["id"], "queue", {"queueId": second, "action": "down"})
        self.assertEqual(self.queued_texts(task["id"]), ["first", "second"], "a refused move must leave the order alone")

    def test_queue_cancel_withdraws_a_waiting_turn(self):
        task = self.seed_task(status="running")
        first, _ = self.queue_helper(task, ["first", "second"])
        conversations.mutate(task["id"], "queue", {"queueId": first, "action": "cancel"})

        self.assertEqual(self.queued_texts(task["id"]), ["second"])
        self.assertEqual(conversations.get(task["id"])["queued_count"], 1)
        with harness.db() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM conversation_queue WHERE id=?", (first,)).fetchone())
            # The request identity is released too. Keeping it 'delivered' would let a lost
            # response retry report success for a message the user had just withdrawn, and
            # reusing the request id would collide with the row that is gone.
            self.assertIsNone(
                db.execute("SELECT 1 FROM conversation_requests WHERE id=?", (f"req-{task['id']}-0",)).fetchone()
            )

    def test_queue_retry_resends_a_failed_turn_at_the_back_of_the_queue(self):
        task = self.seed_task(status="running")
        first, _ = self.queue_helper(task, ["first", "second"])
        with harness.db() as db:
            db.execute("UPDATE conversation_queue SET status='failed',error='boom' WHERE id=?", (first,))

        conversations.mutate(task["id"], "queue", {"queueId": first, "action": "retry"})

        rows = conversations.get(task["id"])["queued_messages"]
        self.assertEqual([item["text"] for item in rows], ["second", "first"],
                         "a retried turn goes to the back instead of overtaking the work already queued")
        self.assertEqual([item["queue_status"] for item in rows], ["queued", "queued"])
        self.assertEqual([item["error"] for item in rows], [None, None], "the old failure must not linger on a requeued turn")

    def test_queue_cannot_cancel_a_turn_already_being_sent(self):
        task = self.seed_task(status="running")
        (queue_id,) = self.queue_helper(task, ["in flight"])
        with harness.db() as db:
            db.execute("UPDATE conversation_queue SET status='dispatching' WHERE id=?", (queue_id,))
        with self.assertRaises(ValueError):
            conversations.mutate(task["id"], "queue", {"queueId": queue_id, "action": "cancel"})
        with self.assertRaises(ValueError):
            conversations.mutate(task["id"], "queue", {"queueId": queue_id, "action": "up"})

    def test_restart_turns_dispatching_and_legacy_restart_failures_into_uncertain(self):
        task = self.seed_task(status="running")
        with harness.db() as db:
            db.execute("INSERT INTO conversation_requests(id,fingerprint,task_id,status) VALUES (?,?,?,'delivered')",
                       ("req-interrupted", "fingerprint", task["id"]))
            db.execute("INSERT INTO conversation_queue(task_id,request_id,prompt,kind,created_at,status) VALUES (?,?,?,?,?,'dispatching')",
                       (task["id"], "req-interrupted", "possibly delivered", "message", harness.now()))
            db.execute("INSERT INTO conversation_requests(id,fingerprint,task_id,status) VALUES (?,?,?,'delivered')",
                       ("req-legacy-interrupted", "fingerprint", task["id"]))
            db.execute("INSERT INTO conversation_queue(task_id,request_id,prompt,kind,created_at,status,error) VALUES (?,?,?,?,?,'failed',?)",
                       (task["id"], "req-legacy-interrupted", "possibly delivered too", "message", harness.now(),
                        "Delivery was interrupted by a service restart; resend if the agent never received it."))
            db.execute("INSERT INTO conversation_requests(id,fingerprint,task_id,status) VALUES (?,?,?,'delivered')",
                       ("req-definite-failure", "fingerprint", task["id"]))
            db.execute("INSERT INTO conversation_queue(task_id,request_id,prompt,kind,created_at,status,error) VALUES (?,?,?,?,?,'failed','not sent')",
                       (task["id"], "req-definite-failure", "definitely not sent", "message", harness.now()))

        conversations.init()

        with harness.db() as db:
            rows = {row["request_id"]: row for row in db.execute(
                "SELECT request_id,status,error FROM conversation_queue"
            )}
            self.assertEqual(rows["req-interrupted"]["status"], "uncertain")
            self.assertEqual(rows["req-legacy-interrupted"]["status"], "uncertain")
            self.assertEqual(rows["req-definite-failure"]["status"], "failed")
            self.assertIsNotNone(db.execute("SELECT 1 FROM conversation_requests WHERE id='req-interrupted'").fetchone())

    def test_uncertain_queue_rows_require_ack_and_cannot_be_cancelled_or_reordered(self):
        task = self.seed_task(status="running")
        (queue_id,) = self.queue_helper(task, ["possibly delivered"])
        with harness.db() as db:
            db.execute("UPDATE conversation_queue SET status='uncertain',error='restart' WHERE id=?", (queue_id,))

        for action in ("cancel", "up", "down"):
            with self.assertRaises(ValueError):
                conversations.mutate(task["id"], "queue", {"queueId": queue_id, "action": action})
        with self.assertRaisesRegex(ValueError, "Confirm"):
            conversations.mutate(task["id"], "queue", {"queueId": queue_id, "action": "retry"})

        retried = conversations.mutate(task["id"], "queue", {
            "queueId": queue_id, "action": "retry", "confirmUncertain": True,
        })
        self.assertEqual(retried["queued_messages"][0]["queue_status"], "queued")
        with harness.db() as db:
            self.assertIsNotNone(db.execute("SELECT 1 FROM conversation_requests WHERE id=?",
                                            (f"req-{task['id']}-0",)).fetchone())

    def test_queue_operation_rejects_an_unknown_row_action_or_id_type(self):
        task = self.seed_task(status="running")
        (queue_id,) = self.queue_helper(task, ["only"])
        with self.assertRaises(ValueError):
            conversations.mutate(task["id"], "queue", {"queueId": 999999, "action": "cancel"})
        with self.assertRaises(ValueError):
            conversations.mutate(task["id"], "queue", {"queueId": queue_id, "action": "promote"})
        with self.assertRaises(ValueError):
            conversations.mutate(task["id"], "queue", {"queueId": "1", "action": "cancel"})
        # A retry is only meaningful for a row that actually failed.
        with self.assertRaises(ValueError):
            conversations.mutate(task["id"], "queue", {"queueId": queue_id, "action": "retry"})

    def test_queue_cancel_releases_the_request_id_for_a_deliberate_resend(self):
        task = self.seed_task(status="running")
        request = {"prompt": "withdrawn then sent again", "requestId": "cancelled-then-resent-1"}
        first = conversations.mutate(task["id"], "follow-up", request)
        queue_id = first["queued_messages"][0]["queue_id"]
        conversations.mutate(task["id"], "queue", {"queueId": queue_id, "action": "cancel"})
        self.assertEqual(conversations.get(task["id"])["queued_count"], 0)

        # The same text is sent again, reusing the request identity the client stores per body.
        again = conversations.mutate(task["id"], "follow-up", dict(request))
        self.assertEqual(again["queued_count"], 1)
        self.assertEqual([item["text"] for item in again["queued_messages"]], ["withdrawn then sent again"])

    def test_dispatch_queued_survives_one_failing_row_and_dispatches_the_next(self):
        broken = self.seed_task(status="finished")
        healthy = self.seed_task(status="finished")
        with harness.db() as db:
            for task, request_id in ((broken, "req-broken"), (healthy, "req-healthy")):
                db.execute(
                    "INSERT INTO conversation_requests(id,fingerprint,task_id) VALUES (?,?,?)",
                    (request_id, "fingerprint", task["id"]),
                )
                db.execute(
                    "INSERT INTO conversation_queue(task_id,request_id,prompt,kind,created_at,status)"
                    " VALUES (?,?,?,?,?, 'queued')",
                    (task["id"], request_id, request_id, "message", harness.now()),
                )

        real_get = conversations.get

        def failing_get(task_id, sync=True):
            if task_id == broken["id"]:
                raise ValueError("native read failed")
            return real_get(task_id, sync=sync)

        sent = []
        with mock.patch.object(conversations, "get", side_effect=failing_get), mock.patch.object(
            harness, "send_followup", side_effect=lambda task_id, prompt: sent.append(task_id) or harness.get_task(task_id)
        ):
            self.assertTrue(conversations.dispatch_queued())

        # The bad row is retired and the healthy queued turn behind it still runs.
        self.assertEqual(sent, [healthy["id"]])
        with harness.db() as db:
            statuses = {
                row["request_id"]: row["status"]
                for row in db.execute("SELECT request_id, status FROM conversation_queue").fetchall()
            }
        self.assertEqual(statuses, {"req-broken": "failed", "req-healthy": "delivered"})

    def test_dispatch_queued_fails_a_turn_whose_conversation_can_no_longer_accept_it(self):
        task = self.seed_task(status="failed")
        with harness.db() as db:
            db.execute(
                "INSERT INTO conversation_requests(id,fingerprint,task_id) VALUES (?,?,?)",
                ("req-ended", "fingerprint", task["id"]),
            )
            db.execute(
                "INSERT INTO conversation_queue(task_id,request_id,prompt,kind,created_at,status)"
                " VALUES (?,?,?,?,?, 'queued')",
                (task["id"], "req-ended", "too late", "message", harness.now()),
            )

        # This is the failure path that used to raise AttributeError on a sqlite3.Row and
        # wedge the dispatcher on the same row forever.
        self.assertTrue(conversations.dispatch_queued())

        with harness.db() as db:
            row = db.execute(
                "SELECT status,error FROM conversation_queue WHERE request_id=?", ("req-ended",)
            ).fetchone()
            self.assertEqual(row["status"], "failed")
            self.assertIn("ended before", row["error"])
            event = db.execute(
                "SELECT text FROM events WHERE task_id=? AND stream='system' ORDER BY id DESC LIMIT 1",
                (task["id"],),
            ).fetchone()
            self.assertIn("Queued turn failed", event["text"])

    def test_pane_lines_cached_reuses_one_snapshot_until_invalidated(self):
        name = "pane-lines-" + uuid.uuid4().hex
        with mock.patch.object(conversations, "pane_lines", return_value="pane") as capture:
            conversations.pane_lines_cached(name)
            conversations.pane_lines_cached(name)
            self.assertEqual(capture.call_count, 1)
            conversations.invalidate_terminal_cache()
            conversations.pane_lines_cached(name)
            self.assertEqual(capture.call_count, 2)

    def test_pending_prompt_captures_the_pane_once_per_poll_burst(self):
        record = {"name": "pane-prompt-" + uuid.uuid4().hex, "tmux_session": None}
        record["tmux_session"] = record["name"]
        self.addCleanup(conversations.invalidate_terminal_cache)
        with mock.patch.object(conversations, "pane_lines", return_value=PANE_CHOOSER) as capture:
            first = conversations.pending_prompt({}, True, True, record, "cmd")
            second = conversations.pending_prompt({}, True, True, record, "cmd")
        self.assertEqual(capture.call_count, 1)
        self.assertIsNotNone(first)
        self.assertEqual(first["kind"], "question")
        self.assertEqual(first["id"], second["id"])

    def test_reconcile_keeps_a_task_usable_when_its_native_session_still_runs(self):
        task = self.seed_task(status="running", native_id=str(uuid.uuid4()))
        harness.update_task(task["id"], worker_unit=harness.worker_unit_name(task["id"]))
        self.native_processes.return_value = [4242]
        with mock.patch.object(harness, "worker_unit_status", return_value={
            "active_state": "inactive", "sub_state": "dead", "main_pid": 0, "result": "success",
        }):
            harness.reconcile()

        current = harness.get_task(task["id"])
        self.assertEqual(current["status"], "finished")
        self.assertIsNone(current.get("error"))
        with harness.db() as db:
            event = db.execute(
                "SELECT text FROM events WHERE task_id=? ORDER BY id DESC LIMIT 1", (task["id"],)
            ).fetchone()[0]
        self.assertIn("agent continued in its native session", event)

    def test_reconcile_preserves_newly_queued_task_during_activation_window(self):
        with mock.patch.object(harness, "start_process"), mock.patch.object(
            harness, "make_worktree", return_value=("branch", str(self.project))
        ):
            task = harness.create_task("test-project", "agy", "queued task test", read_only=False)

        unit_name = harness.worker_unit_name(task["id"])
        harness.update_task(task["id"], status="queued", worker_unit=unit_name)

        with mock.patch.object(
            harness, "worker_unit_status", return_value={"active_state": "inactive", "sub_state": "dead", "main_pid": 0, "result": "success"}
        ):
            harness.reconcile()

        current = harness.get_task(task["id"])
        self.assertEqual(current["status"], "queued")
        self.assertIsNone(current.get("error"))

        old_time = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=20)).isoformat()
        with harness.db() as connection:
            connection.execute("UPDATE events SET created_at = ? WHERE task_id = ?", (old_time, task["id"]))

        with mock.patch.object(
            harness, "worker_unit_status", return_value={"active_state": "inactive", "sub_state": "dead", "main_pid": 0, "result": "success"}
        ):
            harness.reconcile()

        current = harness.get_task(task["id"])
        self.assertEqual(current["status"], "failed")
        self.assertIn("Worker unit disappeared", current.get("error", ""))


    def test_scx_archive_pauses_live_session_and_delete_keeps_native_history(self):
        native_id = str(uuid.uuid4())
        self.write_scx("managed-session", native_id)
        native_path = self.write_native(native_id)
        conversations.discover()
        task_id = "scx-" + native_id
        live = True

        def panes(name=None):
            return {} if name is None else ([4242] if live else [])

        def native_processes(_native_id):
            return [4242] if live else []

        commands = []

        def run(args, **_kwargs):
            nonlocal live
            commands.append(args)
            if args[1:2] == ["stop"]:
                live = False
            return mock.Mock(returncode=0, stdout="", stderr="")

        self.tmux_panes.side_effect = panes
        self.native_processes.side_effect = native_processes
        with mock.patch.object(conversations.subprocess, "run", side_effect=run):
            archived = conversations.mutate(task_id, "archive", {})

        self.assertTrue(archived["archived_at"])
        self.assertEqual(commands, [[str(conversations.SCX_BIN), "stop", "managed-session"]])
        self.assertTrue(native_path.exists())
        self.assertTrue((self.paths["scx"] / "managed-session.json").exists())

        deleted = conversations.mutate(task_id, "scx-delete", {})
        self.assertTrue(deleted["deleted"])
        self.assertFalse((self.paths["scx"] / "managed-session.json").exists())
        self.assertTrue(native_path.exists())
        with self.assertRaisesRegex(ValueError, "Unknown task"):
            harness.get_task(task_id)

    def test_archive_succeeds_when_the_session_name_is_used_by_another_agent(self):
        agy_native = str(uuid.uuid4())
        claude_native = str(uuid.uuid4())
        self.write_terminal_record(self.paths["sagy"], "agy", "auto-trader", agy_native)
        self.write_terminal_record(self.paths["sclaude"], "claude", "auto-trader", claude_native)
        conversations.discover()
        conversations.invalidate_terminal_cache()
        task_id = "sag-" + agy_native
        pane = 99_999_999

        def panes(name=None):
            return {} if name is None else [pane]

        def native_processes(native_id, agent=None):
            return [pane] if native_id == claude_native else []

        self.tmux_panes.side_effect = panes
        self.native_processes.side_effect = native_processes
        task = conversations.get(task_id)
        self.assertFalse(task["terminal_live"])
        self.assertFalse(task["terminal_verified"])

        with mock.patch.object(conversations, "run_terminal") as runner:
            archived = conversations.mutate(task_id, "archive", {})

        self.assertTrue(archived["archived_at"])
        runner.assert_not_called()

    def test_checkpoint_publishes_after_quiet_period_with_project_context(self):
        native_id = str(uuid.uuid4())
        answer = self.native_message("assistant", "Completed the requested work; next steps are documented.")
        answer["payload"]["phase"] = "final_answer"
        self.write_scx("checkpoint-session", native_id)
        self.write_native(native_id, records=[answer])
        conversations.discover()
        task_id = "scx-" + native_id
        self.assertFalse(conversations.get(task_id)["checkpoint_text"])
        with harness.db() as db:
            db.execute("UPDATE conversation_meta SET last_activity_at=? WHERE task_id=?", ("2026-09-01T00:00:00Z", task_id))

        result = conversations.get(task_id)
        self.assertEqual(result["checkpoint_source"], "final_answer")
        self.assertIn("Project: Test project", result["checkpoint_text"])
        self.assertIn("Completed the requested work", result["checkpoint_text"])
        path = conversations.checkpoint_path(task_id)
        self.assertTrue(path.exists())
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(conversations.get(task_id)["checkpoint_source"], "final_answer")

    def test_scx_lifecycle_routes_are_available(self):
        native_id = str(uuid.uuid4())
        self.write_scx("route-session", native_id)
        self.write_native(native_id)
        conversations.discover()
        task_id = "scx-" + native_id
        with mock.patch.object(conversations, "start_scx") as start, mock.patch.object(conversations, "pause_scx") as pause, mock.patch.object(conversations, "restart_scx") as restart:
            with self.running_server() as base_url:
                for operation, spy in (("start", start), ("pause", pause), ("restart", restart)):
                    status, result = self.request(base_url, f"/api/conversations/{task_id}/scx/{operation}", "POST", {})
                    self.assertEqual(status, 200)
                    self.assertEqual(result["id"], task_id)
                    spy.assert_called_once()

    def test_agy_transcript_sync_and_messages_and_activity(self):
        native_id = str(uuid.uuid4())
        self.paths["sagy"].mkdir(parents=True, exist_ok=True)
        (self.paths["sagy"] / "test-agy.json").write_text(json.dumps({
            "agent": "agy",
            "name": "test-agy",
            "tmux_session": "test-agy",
            "native_session_id": native_id,
            "display_name": "test-agy",
            "project": str(self.project),
            "created_at": harness.now(),
            "last_resumed_at": harness.now(),
            "mode": "safe",
        }))

        fake_home = Path(self.temp.name) / "fake_home"
        brain_path = fake_home / ".gemini/antigravity-cli/brain" / native_id / ".system_generated/logs/transcript.jsonl"
        brain_path.parent.mkdir(parents=True, exist_ok=True)
        lines = [
            json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE", "content": "<USER_REQUEST>\nFix the button\n</USER_REQUEST>"}),
            json.dumps({"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "git status"}}]}),
            json.dumps({"step_index": 2, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": "I fixed the button."}),
        ]
        brain_path.write_text("\n".join(lines) + "\n")

        with mock.patch("pathlib.Path.home", return_value=fake_home):
            conversations.discover()
            task_id = "sag-" + native_id
            task = conversations.get(task_id)
            self.assertIsNotNone(task)
            self.assertEqual(task["agent"], "agy")

            msgs = conversations.messages(task_id)
            roles = [m["role"] for m in msgs["messages"]]
            self.assertIn("user", roles)
            self.assertIn("assistant", roles)
            user_msg = next(m for m in msgs["messages"] if m["role"] == "user")
            self.assertEqual(user_msg["text"], "Fix the button")
            asst_msg = next(m for m in msgs["messages"] if m["role"] == "assistant")
            self.assertEqual(asst_msg["text"], "I fixed the button.")

    def test_antigravity_stream_events_render_tool_steps_and_result(self):
        step = conversations.present({'stream': 'agent', 'text': json.dumps({
            'event': 'step_update',
            'step_update': {'conversation_id': 'c1', 'step_index': 2, 'state': 'DONE', 'step_type': 'tool',
                            'tool_name': 'run_command', 'duration_seconds': 0.048,
                            'tool_info': {'name': 'run_command', 'parameters': {'CommandLine': 'git status'}, 'output': 'clean'}},
        })})
        self.assertEqual(step['role'], 'activity')
        self.assertEqual(step['text'], 'Git · git status · 0.048s')
        self.assertEqual(step['activity']['phase'], 'result')
        self.assertEqual(conversations.present({'stream': 'agent', 'text': json.dumps({
            'event': 'step_update',
            'step_update': {'conversation_id': 'c1', 'step_index': 3, 'state': 'DONE', 'step_type': 'tool',
                            'tool_name': 'view_file', 'tool_info': {'name': 'view_file', 'parameters': {'AbsolutePath': '/home/operator/projects/demo/app/page.tsx'}}},
        })})['text'], 'Read · read app/page.tsx')
        for skipped in ({'event': 'init', 'conversation_id': 'c1'},
                        {'event': 'step_update', 'step_update': {'conversation_id': 'c1', 'step_index': 4,
                                                                  'state': 'ACTIVE', 'step_type': 'agent_response', 'text_delta': 'chunk'}}):
            self.assertIsNone(conversations.present({'stream': 'agent', 'text': json.dumps(skipped)}))
        self.assertEqual(conversations.present({'stream': 'agent', 'text': json.dumps({
            'event': 'result', 'result': {'conversation_id': 'c1', 'status': 'SUCCESS', 'response': 'All clean.'},
        })}), {'role': 'assistant', 'text': 'All clean.'})
        self.assertEqual(conversations.present({'stream': 'agent', 'text': json.dumps({
            'event': 'result', 'result': {'conversation_id': 'c1', 'status': 'ERROR', 'response': ''},
        })}), {'role': 'error', 'text': 'Agent reported status ERROR'})

    def test_command_code_stream_events_render_tool_rows_and_final_text(self):
        queued = conversations.present({'stream': 'agent', 'text': json.dumps({
            'type': 'event',
            'event': {'type': 'tool_queued', 'toolCallId': 'call_9', 'toolName': 'shell_command',
                      'input': {'command': 'npm test', 'description': 'Run tests'}},
        })})
        self.assertEqual(queued['role'], 'activity')
        self.assertEqual(queued['text'], 'Test · npm test')
        self.assertEqual(queued['activity']['phase'], 'call')
        for skipped in ({'type': 'event', 'event': {'type': 'text_delta', 'delta': 'Let'}},
                        {'type': 'event', 'event': {'type': 'tool_completed', 'toolCallId': 'call_9', 'toolName': 'shell_command',
                                                    'result': [{'type': 'text', 'text': 'ok'}]}},
                        {'type': 'event', 'event': {'type': 'message_update', 'content': [{'type': 'thinking', 'thinking': 'hmm'}]}}):
            self.assertIsNone(conversations.present({'stream': 'agent', 'text': json.dumps(skipped)}))
        self.assertEqual(conversations.present({'stream': 'agent', 'text': json.dumps({
            'type': 'result', 'subtype': 'success', 'sessionId': 's1', 'durationMs': 1200, 'finalText': 'All tests pass.',
        })}), {'role': 'assistant', 'text': 'All tests pass.'})

    def test_clean_summary_and_extract_question_info(self):
        text = "### Done!\n\nHere is the report:\n```js\nconsole.log(1)\n```\n- Fixed **bug** in `server.py`.\n- See [link](http://example.com)."
        summary = conversations.clean_summary(text)
        self.assertNotIn("```", summary)
        self.assertNotIn("###", summary)
        self.assertIn("Fixed bug in server.py", summary)
        self.assertIn("See link", summary)

        # Question info parsing
        raw_args = {"questions": json.dumps([{"question": "Where should the view live?", "options": ["Option A", "Option B"]}])}
        info = conversations.extract_question_info(raw_args)
        self.assertEqual(info["question"], "Where should the view live?")
        self.assertEqual(info["options"], ["Option A", "Option B"])

    def test_sync_native_agy_ask_question_sets_pending_and_attention(self):
        task_id = "task-agy-q"
        native_id = "native-agy-q"
        self.paths["native"].mkdir(parents=True, exist_ok=True)
        session_file = self.paths["native"] / f"{native_id}.jsonl"
        session_file.write_text(
            json.dumps({"type": "USER_INPUT", "content": "<USER_REQUEST>Start task</USER_REQUEST>"}) + "\n" +
            json.dumps({
                "type": "PLANNER_RESPONSE",
                "tool_calls": [{
                    "name": "ask_question",
                    "args": {"questions": json.dumps([{"question": "Confirm deployment?", "options": ["Yes", "No"]}])}
                }]
            }) + "\n"
        )
        self.seed_task(task_id, native_id=native_id, status="running")
        with harness.db() as db:
            db.execute("UPDATE tasks SET agent='agy' WHERE id=?", (task_id,))
            db.execute("INSERT OR REPLACE INTO conversation_meta(task_id, native_path) VALUES (?, ?)", (task_id, str(session_file)))

        conversations.sync_native(task_id)
        task = conversations.get(task_id)
        self.assertEqual(task["activity_status"], "pending")
        self.assertIsNotNone(task["attention_reason"])
        self.assertEqual(task["attention_reason"]["type"], "question")
        self.assertEqual(task["attention_reason"]["text"], "Confirm deployment?")
        self.assertEqual(task["attention_reason"]["options"], ["Yes", "No"])


    def test_native_tool_activity_keeps_agent_done_until_a_new_user_message(self):
        native_id = str(uuid.uuid4())
        task_id = "task-codex-done-sync"
        self.write_native(native_id, records=[self.native_message("user", "start the task")])
        self.seed_task(task_id, native_id=native_id, status="running")
        conversations.sync_native(task_id)
        conversations.mark_agent_done(None, task_id, "finished")

        path = self.paths["native"] / "2026" / ("session-" + native_id + ".jsonl")

        def append(record):
            with path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record) + "\n")

        append({
            "timestamp": "2026-01-01T00:00:02.000Z",
            "type": "response_item",
            "payload": {"type": "function_call", "name": "hub_list_agents", "arguments": "{}", "call_id": "call_done"},
        })
        conversations.sync_native(task_id)
        self.assertEqual(conversations.get(task_id, sync=False)["activity_status"], "working")
        self.assertIsNotNone(conversations.get(task_id, sync=False)["agent_done_at"],
                             "a tool call in the declaring turn must not undo hub_mark_done")

        follow_up = self.native_message("user", "a follow-up turn")
        follow_up["timestamp"] = harness.now()
        append(follow_up)
        conversations.sync_native(task_id)
        self.assertIsNone(conversations.get(task_id, sync=False)["agent_done_at"],
                          "a new user turn clears the earlier completion")

    def test_command_code_question_is_hosted_and_answered_with_one_key(self):
        native_id = str(uuid.uuid4())
        self.write_cmd_terminal("test-cmd", native_id)
        fake_home = Path(self.temp.name) / "fake_home"
        path = self.cmd_native_path(fake_home, native_id)
        call = self.cmd_tool_call("ask_user_question", self.question_arguments(), "call_q1")
        answered = self.cmd_tool_result(
            "call_q1", "Which store should the worker use? → SQLite\n\nContinue with the user's answers in mind."
        )
        path.write_text(json.dumps(call) + "\n")

        self.tmux_panes.return_value = [4242]
        self.native_processes.return_value = [4242]
        commands = []
        pane = {"text": "Which store?\nWhich store should the worker use?\n1. Postgres (Recommended)\n2. SQLite\n"}

        def run(args, **_kwargs):
            commands.append(args)
            if "capture-pane" in args:
                return mock.Mock(returncode=0, stdout=pane["text"])
            if args[-2:] == ["-l", "2"]:
                pane["text"] = " └ Which store should the worker use? → SQLite\n❯ Ask your question...\n"
                with path.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(answered) + "\n")
            return mock.Mock(returncode=0, stdout="", stderr="")

        with mock.patch("pathlib.Path.home", return_value=fake_home), mock.patch.object(
            conversations.subprocess, "run", side_effect=run
        ):
            conversations.discover()
            task_id = "scc-" + native_id
            prompt = conversations.get(task_id)["pending_prompt"]
            self.assertEqual(prompt["id"], "call_q1")
            self.assertEqual(prompt["kind"], "question")
            self.assertTrue(prompt["hosted"])
            self.assertTrue(prompt["terminal"])
            self.assertEqual(prompt["reason"], "")
            self.assertEqual(prompt["questions"][0]["header"], "Which store?")
            self.assertEqual([option["label"] for option in prompt["questions"][0]["options"]],
                             ["Postgres (Recommended)", "SQLite"])
            # The waiting question is hosted, not collapsed into a generic tool row.
            self.assertEqual([m for m in conversations.messages(task_id)["messages"] if m["role"] == "activity"], [])

            updated = conversations.mutate(task_id, "answer",
                                           {"requestId": "answer-1234", "promptId": "call_q1", "choice": 1})
            self.assertIn(["tmux", "send-keys", "-t", "=test-cmd:", "-l", "2"], commands)
            self.assertNotIn(["tmux", "send-keys", "-t", "=test-cmd:", "Enter"], commands)
            self.assertIsNone(updated["pending_prompt"])

            conversations.mutate(task_id, "answer", {"requestId": "answer-1234", "promptId": "call_q1", "choice": 1})
            self.assertEqual(commands.count(["tmux", "send-keys", "-t", "=test-cmd:", "-l", "2"]), 1)

            history = [m for m in conversations.messages(task_id)["messages"] if m["role"] == "prompt"]
            self.assertEqual(len(history), 1)
            self.assertEqual(history[0]["prompt"]["phase"], "result")
            self.assertEqual(history[0]["prompt"]["answer"], "SQLite")
            # A verified terminal answered this one, so nothing is marked as assumed.
            self.assertFalse(history[0]["prompt"]["assumed"])
            self.assertEqual([option["label"] for option in history[0]["prompt"]["questions"][0]["options"]],
                             ["Postgres (Recommended)", "SQLite"])

    def test_question_is_hosted_when_the_message_also_carries_text(self):
        native_id = str(uuid.uuid4())
        self.write_cmd_terminal("mixed-cmd", native_id)
        fake_home = Path(self.temp.name) / "fake_home"
        path = self.cmd_native_path(fake_home, native_id)
        path.write_text(json.dumps(self.cmd_tool_call(
            "ask_user_question", self.question_arguments(), "call_mixed",
            text="Before I pick a store:"
        )) + "\n", encoding="utf-8")

        self.tmux_panes.return_value = [4242]
        self.native_processes.return_value = [4242]

        def run(args, **_kwargs):
            if "capture-pane" in args:
                return mock.Mock(returncode=0, stdout=(
                    "Which store should the worker use?\n"
                    "1. Postgres (Recommended)\n2. SQLite\n"
                ))
            return mock.Mock(returncode=0, stdout="", stderr="")

        with mock.patch("pathlib.Path.home", return_value=fake_home), mock.patch.object(
            conversations.subprocess, "run", side_effect=run
        ):
            conversations.discover()
            task_id = "scc-" + native_id
            detail = conversations.get(task_id)
            prompt = detail["pending_prompt"]
            self.assertIsNotNone(prompt)
            self.assertEqual(prompt["id"], "call_mixed")
            self.assertTrue(prompt["hosted"])
            # A waiting question keeps the thread out of the idle state.
            self.assertEqual(detail["activity_status"], "pending")
            # The sentence that introduced the question is still shown as chat.
            self.assertEqual(
                [m["text"] for m in conversations.messages(task_id)["messages"] if m["role"] == "assistant"],
                ["Before I pick a store:"],
            )

    def test_hub_run_question_is_hosted_without_a_terminal(self):
        native_id = str(uuid.uuid4())
        task_id = "task-20260921-000000-deadbeef"
        self.seed_task(task_id, native_id=native_id, status="finished")
        fake_home = Path(self.temp.name) / "fake_home"
        path = self.cmd_native_path(fake_home, native_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(json.dumps(record) for record in (
            self.cmd_tool_call("ask_user_question", self.question_arguments(), "call_headless",
                               text="Asking before I pick a store:"),
            self.cmd_tool_result(
                "call_headless",
                "Which store should the worker use? → Postgres (Recommended)\n\nContinue with the user's answers in mind.",
            ),
        )) + "\n", encoding="utf-8")
        with harness.db() as db:
            db.execute("UPDATE tasks SET agent='cmd' WHERE id=?", (task_id,))
            db.execute("INSERT OR REPLACE INTO conversation_meta(task_id, native_path) VALUES (?, ?)",
                       (task_id, str(path)))

        with mock.patch("pathlib.Path.home", return_value=fake_home):
            # A headless run has no pane, so the answer the agent took is still recorded.
            self.assertIsNone(conversations.get(task_id)["pending_prompt"])
            history = [m for m in conversations.messages(task_id)["messages"] if m["role"] == "prompt"]
            self.assertEqual(len(history), 1)
            self.assertEqual(history[0]["prompt"]["phase"], "result")
            self.assertEqual(history[0]["prompt"]["answer"], "Postgres (Recommended)")
            # Nothing interactive was attached, so the answer is the agent's own default.
            self.assertTrue(history[0]["prompt"]["assumed"])
            self.assertIn("answered automatically", history[0]["text"])

            # A question still waiting in a Hub-run session is hosted, and marked unanswerable
            # here because only a verified terminal can deliver a key to it.
            with path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(self.cmd_tool_call(
                    "ask_user_question", self.question_arguments(), "call_headless2",
                    text="One more store question:"
                )) + "\n")
            detail = conversations.get(task_id)
            pending = detail["pending_prompt"]
            self.assertIsNotNone(pending)
            self.assertEqual(pending["id"], "call_headless2")
            self.assertFalse(pending["hosted"])
            self.assertIn("agent session", pending["reason"])
            self.assertEqual(detail["activity_status"], "pending")

    def test_pending_question_is_hosted_from_the_pane_and_answered_in_two_steps(self):
        native_id = str(uuid.uuid4())
        self.write_cmd_terminal("pane-cmd", native_id)
        self.tmux_panes.return_value = [4242]
        self.native_processes.return_value = [4242]
        # Command Code writes the turn to its session file only once the turn ends, so a
        # question that is still open exists in the pane alone.
        state = {"pane": PANE_CHOOSER}
        commands = []

        def run(args, **_kwargs):
            commands.append(args)
            if "capture-pane" in args:
                return mock.Mock(returncode=0, stdout=state["pane"])
            if args[-2:] == ["-l", "2"]:
                state["pane"] = PANE_REVIEW
            elif args[-2:] == ["-l", "1"]:
                state["pane"] = PANE_ANSWERED
            return mock.Mock(returncode=0, stdout="", stderr="")

        with mock.patch("pathlib.Path.home", return_value=Path(self.temp.name) / "fake_home"), \
                mock.patch.object(conversations.subprocess, "run", side_effect=run):
            conversations.discover()
            task_id = "scc-" + native_id
            detail = conversations.get(task_id)
            prompt = detail["pending_prompt"]
            self.assertIsNotNone(prompt)
            self.assertTrue(prompt["pane"])
            self.assertTrue(prompt["hosted"])
            self.assertEqual(prompt["reason"], "")
            self.assertEqual(prompt["question"], "Which database should I use for this project?")
            self.assertEqual(prompt["questions"][0]["header"], "DB choice")
            self.assertEqual([option["label"] for option in prompt["questions"][0]["options"]],
                             ["PostgreSQL", "SQLite"])
            self.assertEqual(detail["activity_status"], "pending")

            conversations.mutate(task_id, "answer",
                                 {"requestId": "answer-pane", "promptId": prompt["id"], "choice": 1})
            self.assertIsNone(conversations.get(task_id)["pending_prompt"])

        sent = [args[-1] for args in commands if "send-keys" in args]
        self.assertEqual(sent, ["2", "1"])
        self.assertNotIn(["tmux", "send-keys", "-t", "=pane-cmd:", "Enter"], commands)

    def test_a_hub_question_is_hosted_and_answered_through_the_hub(self):
        native_id = str(uuid.uuid4())
        self.write_cmd_terminal("hub-cmd", native_id)
        conversations.discover()
        task_id = "scc-" + native_id
        questions = [{
            "question": "Which store should the worker use?",
            "header": "Which store?",
            "options": [{"label": "Postgres"}, {"label": "SQLite"}],
        }]
        task, prompt = conversations.create_hub_prompt("hub-cmd", questions)
        self.assertEqual(task["id"], task_id)
        self.assertEqual(prompt["transport"], "hub")

        # Hosted with no terminal pane involved: answering is a Hub action.
        hosted = conversations.get(task_id)["pending_prompt"]
        self.assertIsNotNone(hosted)
        self.assertTrue(hosted["hosted"])
        self.assertEqual(hosted["reason"], "")
        self.assertEqual(hosted["transport"], "hub")
        self.assertEqual(hosted["questions"][0]["header"], "Which store?")

        conversations.mutate(task_id, "answer",
                             {"requestId": "hub-answer-1", "promptId": prompt["id"], "choice": 1})
        self.assertIsNone(conversations.get(task_id)["pending_prompt"])
        self.assertEqual(hub_prompts.state(prompt["id"]), "answered")
        self.assertEqual(hub_prompts.answers(prompt["id"]),
                         [{"question": "Which store should the worker use?", "answer": "SQLite"}])
        # The answered question joins the thread.
        text = "\n".join(item["text"] for item in conversations.messages(task_id)["messages"])
        self.assertIn("SQLite", text)

    def test_a_hub_question_cannot_be_answered_twice(self):
        native_id = str(uuid.uuid4())
        self.write_cmd_terminal("hub-twice", native_id)
        conversations.discover()
        task_id = "scc-" + native_id
        _task, prompt = conversations.create_hub_prompt("hub-twice", [{
            "question": "Which store?", "options": [{"label": "Postgres"}, {"label": "SQLite"}]}])
        conversations.mutate(task_id, "answer",
                             {"requestId": "hub-answer-a", "promptId": prompt["id"], "choice": 0})
        with self.assertRaisesRegex(ValueError, "no longer waiting"):
            conversations.mutate(task_id, "answer",
                                 {"requestId": "hub-answer-b", "promptId": prompt["id"], "choice": 1})

    def test_orphaned_hub_prompt_is_auto_cleared_and_dismiss_prompt_resolves_dead_questions(self):
        native_id = str(uuid.uuid4())
        self.write_cmd_terminal("hub-orphan", native_id)
        conversations.discover()
        task_id = "scc-" + native_id
        _task, prompt = conversations.create_hub_prompt("hub-orphan", [{
            "question": "Deploy now?", "options": [{"label": "Yes"}, {"label": "No"}]}])
        self.assertIsNotNone(conversations.get(task_id)["pending_prompt"])
        # Simulate worker restart or waiter exit dropping the in-memory waiter.
        hub_prompts.discard(prompt["id"])
        refreshed = conversations.get(task_id)
        self.assertIsNone(refreshed["pending_prompt"])
        self.assertNotEqual(refreshed["activity_status"], "pending")

        # Also verify explicit dismiss-prompt on a terminal question whose pane died.
        native_id2 = str(uuid.uuid4())
        self.write_cmd_terminal("dead-dismiss", native_id2)
        fake_home = Path(self.temp.name) / "fake_home"
        path = self.cmd_native_path(fake_home, native_id2)
        path.write_text(json.dumps(self.cmd_tool_call("ask_user_question", self.question_arguments(), "call_dead")) + "\n")
        with mock.patch("pathlib.Path.home", return_value=fake_home), \
                mock.patch.object(conversations, "tmux_panes", return_value=[]):
            conversations.discover()
            dead_task_id = "scc-" + native_id2
            stuck = conversations.get(dead_task_id)
            self.assertEqual(stuck["pending_prompt"]["id"], "call_dead")
            self.assertFalse(stuck["pending_prompt"]["hosted"])
            dismissed = conversations.mutate(dead_task_id, "dismiss-prompt", {"promptId": "call_dead"})
            self.assertIsNone(dismissed["pending_prompt"])
            self.assertEqual(dismissed["activity_status"], "idle")
            self.assertIsNone(dismissed["attention_reason"])

    def test_a_hub_question_can_be_routed_by_task_id(self):
        native_id = str(uuid.uuid4())
        self.write_cmd_terminal("hub-by-id", native_id)
        conversations.discover()
        task_id = "scc-" + native_id
        _task, prompt = conversations.create_hub_prompt(None, [{
            "question": "Which store?", "options": [{"label": "Postgres"}, {"label": "SQLite"}]}],
            task_id=task_id)
        self.assertEqual(prompt["transport"], "hub")
        self.assertTrue(conversations.get(task_id)["pending_prompt"]["hosted"])

    def test_a_hub_question_needs_a_routable_session_and_a_usable_shape(self):
        conversations.discover()
        with self.assertRaisesRegex(ValueError, "Unknown Hub session"):
            conversations.create_hub_prompt("does-not-exist", [{
                "question": "Which store?", "options": [{"label": "Postgres"}, {"label": "SQLite"}]}])
        native_id = str(uuid.uuid4())
        self.write_cmd_terminal("hub-shape", native_id)
        conversations.discover()
        with self.assertRaisesRegex(ValueError, "one to nine options"):
            conversations.create_hub_prompt("hub-shape", [{"question": "No options?", "options": []}])
        with self.assertRaisesRegex(ValueError, "one to nine options"):
            conversations.create_hub_prompt("hub-shape", [{
                "question": "Two at once?", "options": [{"label": "a"}]},
                {"question": "And another?", "options": [{"label": "b"}]}])

    def test_hub_agent_env_targets_only_agents_with_a_mod_system(self):
        self.assertIsNone(conversations.hub_agent_env("codex", name="codex-1"))
        self.assertIsNone(conversations.hub_agent_env("cmd"))
        env = conversations.hub_agent_env("cmd", name="hub-cmd")
        self.assertEqual(env["AGENT_HUB_SESSION"], "hub-cmd")
        self.assertIn("AGENT_HUB_URL", env)
        self.assertNotIn("AGENT_HUB_TASK", env)
        resumed = conversations.hub_agent_env("cmd", name="hub-cmd", task_id="scc-1")
        self.assertEqual(resumed["AGENT_HUB_TASK"], "scc-1")

    def test_a_headless_hub_question_routes_by_task_id(self):
        # A headless task has no pane and no session name; the Hub hands the mod the
        # task id instead, and the prompt must still be hosted and answerable.
        self.seed_task(task_id="headless-cmd", status="running")
        task, prompt = conversations.create_hub_prompt(None, [{
            "question": "Which store?",
            "options": [{"label": "Postgres"}, {"label": "SQLite"}],
        }], task_id="headless-cmd")
        self.assertEqual(task["id"], "headless-cmd")
        self.assertEqual(prompt["transport"], "hub")

        hosted = conversations.get("headless-cmd")["pending_prompt"]
        self.assertIsNotNone(hosted)
        self.assertTrue(hosted["hosted"])
        self.assertEqual(hosted["reason"], "")

        self.assertIsNone(conversations.hub_task_for_id("does-not-exist"))
        with self.assertRaisesRegex(ValueError, "Unknown Hub session"):
            conversations.create_hub_prompt(None, [{
                "question": "Which store?", "options": [{"label": "Postgres"}]}],
                task_id="does-not-exist")

    def test_agent_completion_is_declared_and_clears_when_work_resumes(self):
        self.seed_task(task_id="done-cmd", status="running")
        self.assertIsNone(conversations.get("done-cmd")["agent_done_at"])

        result = conversations.mark_agent_done(None, "done-cmd", "Wired the completion tool")
        self.assertEqual(result["taskId"], "done-cmd")
        self.assertEqual(result["agent_done_summary"], "Wired the completion tool")

        task = conversations.get("done-cmd")
        self.assertTrue(task["agent_done_at"])
        self.assertEqual(task["agent_done_summary"], "Wired the completion tool")

        # The declaration joins the thread like any other turn record.
        text = "\n".join(item["text"] for item in conversations.messages("done-cmd")["messages"])
        self.assertIn("Agent marked the work done", text)
        self.assertIn("Wired the completion tool", text)

        # Asking for more work means the earlier declaration no longer stands.
        conversations.mutate("done-cmd", "follow-up", {"requestId": "done-follow-1", "prompt": "One more thing"})
        self.assertIsNone(conversations.get("done-cmd")["agent_done_at"])
        self.assertIsNone(conversations.get("done-cmd")["agent_done_summary"])

    def test_agent_completion_clears_when_a_turn_starts(self):
        native_id = str(uuid.uuid4())
        self.write_cmd_terminal("done-resume", native_id)
        conversations.discover()
        task_id = "scc-" + native_id
        conversations.mark_agent_done(None, task_id, "First pass")
        self.assertTrue(conversations.get(task_id)["agent_done_at"])

        # A fresh agent turn is the real signal that work resumed.
        conversations.clear_agent_done(task_id)
        self.assertIsNone(conversations.get(task_id)["agent_done_at"])

    def test_agent_completion_needs_a_routable_session(self):
        conversations.discover()
        with self.assertRaisesRegex(ValueError, "Unknown Hub session"):
            conversations.mark_agent_done("does-not-exist")
        with self.assertRaisesRegex(ValueError, "Unknown Hub session"):
            conversations.mark_agent_done(None, task_id="does-not-exist")

    def test_agent_completion_is_refused_on_an_archived_conversation(self):
        self.seed_task(task_id="done-archived", status="finished")
        with harness.db() as db:
            db.execute("UPDATE tasks SET archived_at=? WHERE id=?", (harness.now(), "done-archived"))
        with self.assertRaisesRegex(ValueError, "Restore the conversation"):
            conversations.mark_agent_done(None, "done-archived", "nope")

    def test_a_stale_pane_question_cannot_be_answered(self):
        native_id = str(uuid.uuid4())
        self.write_cmd_terminal("stale-cmd", native_id)
        self.tmux_panes.return_value = [4242]
        self.native_processes.return_value = [4242]
        state = {"pane": PANE_CHOOSER}
        commands = []

        def run(args, **_kwargs):
            commands.append(args)
            if "capture-pane" in args:
                return mock.Mock(returncode=0, stdout=state["pane"])
            return mock.Mock(returncode=0, stdout="", stderr="")

        with mock.patch("pathlib.Path.home", return_value=Path(self.temp.name) / "fake_home"), \
                mock.patch.object(conversations.subprocess, "run", side_effect=run):
            conversations.discover()
            task_id = "scc-" + native_id
            prompt_id = conversations.get(task_id)["pending_prompt"]["id"]
            # The agent moved on before the answer arrived.
            state["pane"] = PANE_ANSWERED
            with self.assertRaisesRegex(ValueError, "no longer waiting"):
                conversations.mutate(task_id, "answer",
                                     {"requestId": "answer-stale", "promptId": prompt_id, "choice": 0})

        self.assertEqual([args for args in commands if "send-keys" in args], [])

    def test_multi_select_questions_stay_in_the_terminal(self):
        native_id = str(uuid.uuid4())
        self.write_cmd_terminal("multi-cmd", native_id)
        fake_home = Path(self.temp.name) / "fake_home"
        path = self.cmd_native_path(fake_home, native_id)
        path.write_text(json.dumps(self.cmd_tool_call(
            "ask_user_question", self.question_arguments(multi_select=True), "call_multi"
        )) + "\n")
        self.tmux_panes.return_value = [4242]
        self.native_processes.return_value = [4242]
        commands = []

        def run(args, **_kwargs):
            commands.append(args)
            if "capture-pane" in args:
                return mock.Mock(returncode=0, stdout="Which store should the worker use?\n")
            return mock.Mock(returncode=0, stdout="", stderr="")

        with mock.patch("pathlib.Path.home", return_value=fake_home), mock.patch.object(
            conversations.subprocess, "run", side_effect=run
        ):
            conversations.discover()
            task_id = "scc-" + native_id
            prompt = conversations.get(task_id)["pending_prompt"]
            self.assertEqual(prompt["id"], "call_multi")
            self.assertFalse(prompt["hosted"])
            self.assertIn("multiple", prompt["reason"])
            with self.assertRaisesRegex(ValueError, "multiple"):
                conversations.mutate(task_id, "answer",
                                     {"requestId": "answer-multi", "promptId": "call_multi", "choice": 0})
            self.assertEqual(commands, [])

    def test_answers_need_the_question_on_screen_and_a_waiting_prompt(self):
        native_id = str(uuid.uuid4())
        self.write_cmd_terminal("offscreen-cmd", native_id)
        fake_home = Path(self.temp.name) / "fake_home"
        path = self.cmd_native_path(fake_home, native_id)
        path.write_text(json.dumps(self.cmd_tool_call("ask_user_question", self.question_arguments(), "call_q1")) + "\n")
        self.tmux_panes.return_value = [4242]
        self.native_processes.return_value = [4242]
        commands = []

        def run(args, **_kwargs):
            commands.append(args)
            if "capture-pane" in args:
                return mock.Mock(returncode=0, stdout="unrelated terminal output\n")
            return mock.Mock(returncode=0, stdout="", stderr="")

        with mock.patch("pathlib.Path.home", return_value=fake_home), mock.patch.object(
            conversations.subprocess, "run", side_effect=run
        ):
            conversations.discover()
            task_id = "scc-" + native_id
            self.assertTrue(conversations.get(task_id)["pending_prompt"]["hosted"])
            with self.assertRaisesRegex(ValueError, "not on screen"):
                conversations.mutate(task_id, "answer",
                                     {"requestId": "answer-offscreen", "promptId": "call_q1", "choice": 0})
            with self.assertRaisesRegex(ValueError, "no longer waiting"):
                conversations.mutate(task_id, "answer",
                                     {"requestId": "answer-stale", "promptId": "call-other", "choice": 0})
            self.assertEqual([args for args in commands if "send-keys" in args], [])

    def test_questions_are_withdrawn_when_the_terminal_cannot_be_verified(self):
        native_id = str(uuid.uuid4())
        self.write_cmd_terminal("dead-cmd", native_id)
        fake_home = Path(self.temp.name) / "fake_home"
        path = self.cmd_native_path(fake_home, native_id)
        path.write_text(json.dumps(self.cmd_tool_call("ask_user_question", self.question_arguments(), "call_q1")) + "\n")
        self.native_processes.return_value = [4242]

        with mock.patch("pathlib.Path.home", return_value=fake_home), \
                mock.patch.object(conversations, "tmux_panes", return_value=[]):
            conversations.discover()
            task_id = "scc-" + native_id
            prompt = conversations.get(task_id)["pending_prompt"]
            self.assertEqual(prompt["id"], "call_q1")
            self.assertFalse(prompt["hosted"])
            with self.assertRaisesRegex(ValueError, "verify"):
                conversations.mutate(task_id, "answer",
                                     {"requestId": "answer-dead", "promptId": "call_q1", "choice": 0})

    def test_codex_approval_is_surfaced_until_the_agent_moves_on(self):
        native_id = str(uuid.uuid4())
        self.write_scx("approval-session", native_id)
        path = self.write_native(native_id, records=[{"type": "event_msg", "payload": {"type": "approval_requested"}}])
        conversations.discover()
        self.tmux_panes.return_value = [4242]
        self.native_processes.return_value = [4242]
        task_id = "scx-" + native_id
        prompt = conversations.get(task_id)["pending_prompt"]
        self.assertEqual(prompt["kind"], "permission")
        self.assertEqual(prompt["summary"], "Waiting for your approval")
        self.assertFalse(prompt["hosted"])
        self.assertIn("terminal", prompt["reason"])
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"type": "event_msg", "payload": {"type": "turn_complete"}}) + "\n")
        self.assertIsNone(conversations.get(task_id)["pending_prompt"])

    def test_old_finished_conversations_keep_a_tail_when_history_is_pruned(self):
        task_id = self.seed_task()["id"]
        with harness.db() as db:
            db.execute(
                "UPDATE tasks SET created_at='2020-01-01T00:00:00.000Z', finished_at='2020-01-01T00:00:00.000Z' WHERE id=?",
                (task_id,),
            )
            for index in range(40):
                db.execute(
                    "INSERT INTO events(task_id, created_at, stream, text) VALUES (?,?,?,?)",
                    (task_id, harness.now(), "system", f"line {index}"),
                )
        with mock.patch.dict(os.environ, {"AGENT_HUB_EVENT_RETENTION_DAYS": "30", "AGENT_HUB_EVENT_RETENTION_KEEP": "5"}):
            removed = conversations.prune_history()
        # seed_task writes one event and the loop adds forty; the newest five stay readable.
        self.assertEqual(removed, 36)
        with harness.db() as db:
            remaining = db.execute("SELECT COUNT(*) FROM events WHERE task_id=?", (task_id,)).fetchone()[0]
        self.assertEqual(remaining, 5)

    def test_a_recent_conversation_is_never_pruned(self):
        self.seed_task()
        with mock.patch.dict(os.environ, {"AGENT_HUB_EVENT_RETENTION_DAYS": "30"}):
            self.assertEqual(conversations.prune_history(), 0)

    def test_history_pruning_can_be_disabled(self):
        task_id = self.seed_task()["id"]
        with harness.db() as db:
            db.execute("UPDATE tasks SET finished_at='2020-01-01T00:00:00.000Z' WHERE id=?", (task_id,))
        with mock.patch.dict(os.environ, {"AGENT_HUB_EVENT_RETENTION_DAYS": "0"}):
            self.assertEqual(conversations.prune_history(), 0)
        with harness.db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM events WHERE task_id=?", (task_id,)).fetchone()[0], 1)

    def test_lock_never_held_across_subprocess_or_worktree_lock(self):
        real_run = subprocess.run

        def guarded_run(*args, **kwargs):
            self.assertFalse(
                conversations.LOCK.held_by_current_thread(),
                f"conversations.LOCK held during subprocess.run: {args[:1]}",
            )
            cmd = args[0] if args else kwargs.get("args", [])
            if isinstance(cmd, list) and cmd and "tmux" in str(cmd[0]):
                return mock.Mock(returncode=0, stdout="", stderr="")
            if isinstance(cmd, list) and cmd and ("agy" in str(cmd[0]) or "cmd" in str(cmd[0])):
                return mock.Mock(returncode=1, stdout="", stderr="")
            return real_run(*args, **kwargs)

        @contextmanager
        def guarded_worktree_lock(cwd, timeout=30.0):
            self.assertFalse(
                conversations.LOCK.held_by_current_thread(),
                "conversations.LOCK held across harness.worktree_lock",
            )
            yield

        seeded = self.seed_task(task_id="lock-stop-task", status="running")
        with (
            mock.patch.object(conversations.subprocess, "run", side_effect=guarded_run),
            mock.patch.object(harness.subprocess, "run", side_effect=guarded_run),
            mock.patch.object(harness, "worktree_lock", side_effect=guarded_worktree_lock),
        ):
            conversations._models = None
            conversations._models_stamp = 0
            with conversations.LOCK:
                conversations.model_options()

            with mock.patch.object(harness, "create_task", side_effect=lambda *a, **kw: (
                guarded_worktree_lock(self.project).__enter__(),
                guarded_run(["echo", "create"]),
                seeded,
            )[-1]):
                conversations.mutate(
                    None,
                    "create",
                    {
                        "projectId": "test-project",
                        "agent": "codex",
                        "prompt": "Check locks",
                        "readOnly": True,
                        "requestId": "lock-check-create-1",
                    },
                )

            with mock.patch.object(harness, "stop_task", side_effect=lambda tid: (
                guarded_run(["systemctl", "--user", "stop", tid]),
                seeded | {"status": "stopped"},
            )[-1]):
                conversations.mutate(seeded["id"], "stop", {})

            conversations.mutate(
                seeded["id"],
                "settings",
                {"model": "gpt-6.1-sol", "reasoningEffort": "medium"},
            )

            # Live terminal queued dispatch must drop LOCK before caveman/prompt subprocesses
            native_id = str(uuid.uuid4())
            self.write_scx("lock-live-scx", native_id)
            self.write_native(native_id)
            conversations.discover()
            scx_id = "scx-" + native_id
            conversations.queue_turn(scx_id, "q-lock-check-1", "fp-q-1", "Follow up", "message")
            with (
                mock.patch.object(conversations, "tmux_panes", return_value={"lock-live-scx": [5150]}),
                mock.patch.object(harness, "native_processes", return_value=[5150]),
                mock.patch.object(conversations, "ensure_default_caveman", side_effect=lambda t: guarded_run(["tmux", "send-keys"])),
                mock.patch.object(conversations, "send_terminal_prompt", side_effect=lambda t, p: guarded_run(["tmux", "send-keys"])),
            ):
                conversations.invalidate_terminal_cache()
                self.assertTrue(conversations.dispatch_queued())
                conversations.apply_pending_settings()
                conversations.keep_terminal_sessions_alive()

    def test_cached_projects_list_caches_and_invalidates(self):
        conversations.invalidate_projects_cache()
        self.addCleanup(conversations.invalidate_projects_cache)
        with mock.patch.object(harness, "list_projects", wraps=harness.list_projects) as list_spy:
            first = conversations.cached_projects_list()
            second = conversations.cached_projects_list()
            self.assertEqual(list_spy.call_count, 1)
            self.assertEqual([p["id"] for p in first], ["test-project"])
            self.assertEqual(first, second)

            conversations.invalidate_projects_cache()
            third = conversations.cached_projects_list()
            self.assertEqual(list_spy.call_count, 2)
            self.assertEqual([p["id"] for p in third], ["test-project"])

            fourth = conversations.cached_projects_list(refresh=True)
            self.assertEqual(list_spy.call_count, 3)
            self.assertEqual([p["id"] for p in fourth], ["test-project"])


class PanePromptTests(unittest.TestCase):
    def test_a_waiting_chooser_is_read_with_its_rows(self):
        question = conversations.pane_question(PANE_CHOOSER)
        self.assertEqual(question["question"], "Which database should I use for this project?")
        self.assertEqual(question["header"], "DB choice")
        self.assertEqual([option["label"] for option in question["options"]], ["PostgreSQL", "SQLite"])
        self.assertEqual(question["options"][0]["description"],
                         "Use a full server-based relational database; better for concurrency.")
        self.assertEqual(question["options"][1]["description"],
                         "Use a single-file embedded database; zero setup.")
        self.assertFalse(question["multiSelect"])

    def test_the_review_screen_and_the_answered_row_wait_on_nothing(self):
        self.assertIsNone(conversations.pane_question(PANE_REVIEW))
        self.assertIsNone(conversations.pane_question(PANE_ANSWERED))
        self.assertIsNone(conversations.pane_question(""))
        self.assertIsNone(conversations.pane_question(None))

    def test_a_chooser_with_a_hint_below_its_rows_is_still_read(self):
        question = conversations.pane_question(PANE_CHOOSER_MULTI)
        self.assertEqual(question["question"], "Which stores should the release ship with?")
        self.assertEqual([option["label"] for option in question["options"]], ["PostgreSQL", "Redis"])
        self.assertFalse(question["multiSelect"])
        # Two questions are asked together and the pane shows one, so one digit cannot
        # finish the answer; it must stay display-only.
        self.assertTrue(question["multiQuestion"])
        self.assertFalse(interactive.answerable(conversations.pane_prompt({"tmux_session": "pane-cmd"}, PANE_CHOOSER_MULTI)))

    def test_a_multi_select_chooser_keeps_its_checkbox_out_of_the_labels(self):
        question = conversations.pane_question(PANE_CHOOSER_MULTI_SELECT)
        self.assertEqual([option["label"] for option in question["options"]], ["api", "worker"])
        self.assertTrue(question["multiSelect"])
        self.assertFalse(question["multiQuestion"])
        self.assertFalse(interactive.answerable(conversations.pane_prompt({"tmux_session": "pane-cmd"}, PANE_CHOOSER_MULTI_SELECT)))

    def test_a_plain_chooser_stays_answerable_from_the_pane(self):
        prompt = conversations.pane_prompt({"tmux_session": "pane-cmd"}, PANE_CHOOSER)
        self.assertFalse(prompt["questions"][0]["multiQuestion"])
        self.assertTrue(interactive.answerable(prompt))

    def test_a_confirmation_ending_on_its_last_description_is_read(self):
        question = conversations.pane_question(PANE_CONFIRMATION)
        self.assertEqual(question["question"], "Enter plan mode for read-only exploration and planning?")
        self.assertEqual([option["label"] for option in question["options"]],
                         ["Yes (Recommended)", "No, stay in current mode"])
        self.assertEqual(question["options"][1]["description"], "Continue without entering plan mode")
        self.assertFalse(question["multiSelect"])
        self.assertFalse(question["multiQuestion"])
        self.assertTrue(interactive.answerable(conversations.pane_prompt({"tmux_session": "pane-cmd"}, PANE_CONFIRMATION)))

    def test_a_plan_approval_is_a_notice_not_a_chooser(self):
        self.assertIsNone(conversations.pane_question(PANE_PLAN_REVIEW))
        notice = conversations.pane_plan_review(PANE_PLAN_REVIEW)
        self.assertEqual(notice["id"], "pane-plan-review")
        self.assertEqual(notice["questions"], [])
        self.assertIn("plan approval", notice["summary"])
        self.assertIsNone(conversations.pane_plan_review(PANE_CHOOSER))

    def test_a_plan_approval_hosts_as_a_display_only_prompt(self):
        prompt = conversations.pane_prompt({"tmux_session": "pane-cmd"}, PANE_PLAN_REVIEW)
        self.assertEqual(prompt["id"], "pane-plan-review")
        self.assertFalse(interactive.answerable(prompt))
        self.assertIn("terminal", interactive.blocked_reason(prompt))

    def test_an_indented_transcript_line_is_not_a_chooser(self):
        # The reader walks past indented lines to reach the last row, so an idle pane
        # whose footer and hint are indented must still read as no prompt.
        pane = ("✻ Worked for 2s\n"
                "────────────────────────────────────────────────────────────────\n"
                "❯ Ask your question...\n"
                "────────────────────────────────────────────────────────────────\n"
                "  » permission bypass on [shift+tab]\n"
                "  ? for shortcuts · taste on\n")
        self.assertIsNone(conversations.pane_question(pane))

    def test_the_submit_key_comes_only_from_a_review_of_the_chosen_row(self):
        self.assertEqual(conversations.pane_review(PANE_REVIEW, "SQLite"), 1)
        self.assertIsNone(conversations.pane_review(PANE_REVIEW, "PostgreSQL"))
        self.assertIsNone(conversations.pane_review(PANE_CHOOSER, "SQLite"))
        self.assertIsNone(conversations.pane_review(PANE_ANSWERED, "SQLite"))

    def test_a_hosted_prompt_keeps_one_id_for_the_question_it_was_read_from(self):
        record = {"tmux_session": "pane-cmd"}
        first = conversations.pane_prompt(record, PANE_CHOOSER)
        self.assertTrue(first["id"].startswith("pane-"))
        self.assertEqual(first["id"], conversations.pane_prompt(record, PANE_CHOOSER)["id"])
        self.assertIsNone(conversations.pane_prompt(record, PANE_ANSWERED))


class TmuxPaneBatchTests(unittest.TestCase):
    """The listing pass reads every session with one tmux call instead of one per name."""

    def setUp(self):
        conversations.invalidate_terminal_cache()
        self.addCleanup(conversations.invalidate_terminal_cache)

    def test_bulk_read_parses_every_session(self):
        output = "alpha\t101\nalpha\t102\nbeta\t201\nbroken-line\n"
        with mock.patch.object(conversations.subprocess, "run",
                               return_value=mock.Mock(returncode=0, stdout=output, stderr="")) as run:
            panes = conversations.tmux_panes()
        self.assertEqual(panes, {"alpha": [101, 102], "beta": [201]})
        # One fork for every session, and the exact-name read is not what ran.
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.args[0][1:3], ["list-panes", "-a"])

    def test_cached_lookup_serves_from_the_bulk_snapshot(self):
        output = "alpha\t101\nbeta\t201\n"
        with mock.patch.object(conversations.subprocess, "run",
                               return_value=mock.Mock(returncode=0, stdout=output, stderr="")) as run:
            self.assertEqual(conversations.tmux_panes_cached("beta"), [201])
            self.assertEqual(conversations.tmux_panes_cached("missing"), [])
            # The memoized snapshot answers the second lookup without another fork.
            self.assertEqual(run.call_count, 1)

    def test_exact_session_read_is_unchanged(self):
        with mock.patch.object(conversations.subprocess, "run",
                               return_value=mock.Mock(returncode=0, stdout="4242\n", stderr="")) as run:
            self.assertEqual(conversations.tmux_panes("solo"), [4242])
        self.assertEqual(run.call_args.args[0][1:], ["list-panes", "-s", "-t", "=solo", "-F", "#{pane_pid}"])

    def test_a_failed_bulk_call_reports_no_panes(self):
        with mock.patch.object(conversations.subprocess, "run",
                               return_value=mock.Mock(returncode=1, stdout="", stderr="no server")):
            self.assertEqual(conversations.tmux_panes(), {})

    def test_transient_tmux_timeout_preserves_last_known_good_panes(self):
        output = "alpha\t101\n"
        with mock.patch.object(conversations.subprocess, "run",
                               return_value=mock.Mock(returncode=0, stdout=output, stderr="")):
            self.assertEqual(conversations.tmux_panes_all(), {"alpha": [101]})
        with conversations._terminal_cache_lock:
            conversations._tmux_all_cache["at"] = 0.0
        with mock.patch.object(conversations.subprocess, "run",
                               side_effect=conversations.subprocess.TimeoutExpired("tmux", 3)):
            self.assertIsNone(conversations.tmux_panes())
            self.assertEqual(conversations.tmux_panes_all(), {"alpha": [101]})

    def test_cached_lookup_does_not_fallback_when_bulk_server_is_empty(self):
        with mock.patch.object(conversations.subprocess, "run",
                               return_value=mock.Mock(returncode=1, stdout="", stderr="no server")) as run:
            self.assertEqual(conversations.tmux_panes_cached("missing-a"), [])
            self.assertEqual(conversations.tmux_panes_cached("missing-b"), [])
            self.assertEqual(run.call_count, 1)


class ModelOptionsTests(unittest.TestCase):
    def setUp(self):
        conversations._models = None
        conversations._models_stamp = 0

    def test_model_options_returns_fallbacks_when_sources_unavailable(self):
        with mock.patch.object(conversations, "MODEL_CACHE_PATH", mock.Mock(read_text=mock.Mock(side_effect=OSError))), \
             mock.patch.object(conversations.subprocess, "run", side_effect=OSError):
            models = conversations.model_options()
        self.assertIn("codex", models)
        self.assertIn("agy", models)
        self.assertIn("cmd", models)
        codex_ids = [m["id"] for m in models["codex"]]
        self.assertIn("gpt-6.1-sol", codex_ids)
        self.assertIn("gpt-6-astra", codex_ids)
        agy_ids = [m["id"] for m in models["agy"]]
        self.assertIn("gemini-3.8-flash-high", agy_ids)
        self.assertIn("claude-sonnet-4-6", agy_ids)
        self.assertIn("gpt-oss-120b-medium", agy_ids)
        cmd_ids = [m["id"] for m in models["cmd"]]
        self.assertIn("claude-sonnet-5-5", cmd_ids)
        self.assertIn("gpt-6-astra", cmd_ids)

    def test_model_options_parses_cmd_and_agy_output(self):
        agy_stdout = "gemini-3.8-flash-high\tGemini 3.8 Flash (High)\nclaude-sonnet-4-6\tClaude Sonnet 4.6 (Thinking)\n"
        cmd_stdout = (
            "Available models · 2 models\n\n"
            "Anthropic\n"
            "claude-sonnet-5-5    best combo of speed & intelligence (recommended)\n"
            "OpenAI\n"
            "gpt-6-astra          most capable OpenAI model for demanding reasoning & agents\n"
        )
        def mock_run(args, **kwargs):
            cmd = args[0]
            if "agy" in str(cmd):
                return mock.Mock(returncode=0, stdout=agy_stdout, stderr="")
            if "cmd" in str(cmd):
                return mock.Mock(returncode=0, stdout=cmd_stdout, stderr="")
            return mock.Mock(returncode=1, stdout="", stderr="")

        with mock.patch.object(conversations, "MODEL_CACHE_PATH", mock.Mock(read_text=mock.Mock(side_effect=OSError))), \
             mock.patch.object(conversations.harness, "agent_executable", return_value="/bin/cmd"), \
             mock.patch.object(conversations.subprocess, "run", side_effect=mock_run):
            models = conversations.model_options()
        cmd_models = models["cmd"]
        self.assertEqual(len(cmd_models), 2)
        self.assertEqual(cmd_models[0]["id"], "claude-sonnet-5-5")
        self.assertEqual(cmd_models[0]["label"], "Claude Sonnet 5.5 (Recommended)")
        self.assertEqual(cmd_models[1]["id"], "gpt-6-astra")
        self.assertEqual(cmd_models[1]["label"], "GPT-6-Astra")


if __name__ == "__main__":
    unittest.main()
