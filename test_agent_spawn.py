"""Agent spawn: one Hub-run agent creating another, with a parent/child contract."""

import os
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

HARNESS_PATH = (Path(__file__).resolve().parent / "agent-harness")
sys.path.insert(0, str(HARNESS_PATH))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import conversations  # noqa: E402
import harness  # noqa: E402


class AgentSpawnTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory(prefix="agent-hub-spawn-test-")
        self.root = Path(self.temp_dir.name)
        self.db_path = self.root / "tasks.sqlite3"
        self.lock_dir = self.root / "locks"
        self.lock_dir.mkdir(parents=True, exist_ok=True)
        self.project_dir = self.root / "demo-repo"
        self.project_dir.mkdir(parents=True, exist_ok=True)
        self.patches = [
            mock.patch.object(harness, "DB_PATH", self.db_path),
            mock.patch.object(harness, "STATE_DIR", self.root),
            mock.patch.object(harness, "SESSION_LOCK_DIR", self.lock_dir),
            mock.patch.dict(os.environ, {"AGENT_HARNESS_DB": str(self.db_path)}),
            mock.patch.object(harness, "agent_executable", return_value="/usr/bin/agent"),
            mock.patch.object(conversations, "reserve_session_name", lambda *args, **kwargs: None),
        ]
        for patch in self.patches:
            patch.start()
        harness.init_db()
        conversations.init()
        with harness.db() as db:
            db.execute(
                "INSERT INTO projects(id, name, path, created_at) VALUES (?, ?, ?, ?)",
                ("demo-project", "Demo", str(self.project_dir), harness.now()),
            )
        self.created = []
        self.create_patch = mock.patch.object(harness, "create_task", side_effect=self._create_task)
        self.create_patch.start()

    def tearDown(self):
        self.create_patch.stop()
        for patch in reversed(self.patches):
            patch.stop()
        self.temp_dir.cleanup()

    def _insert_task(self, task_id, agent="codex", status="running", model=None,
                     effort=None, tier=None, project_id="demo-project"):
        task = {
            "id": task_id,
            "project_id": project_id,
            "project_path": str(self.project_dir),
            "agent": agent,
            "prompt": "parent task",
            "created_at": harness.now(),
            "status": status,
            "log_path": str(self.root / f"{task_id}.log"),
            "read_only": 1,
            "model": model,
            "reasoning_effort": effort,
            "service_tier": tier,
            "permission_mode": "read-only",
        }
        with harness.db() as db:
            db.execute(
                """
                INSERT INTO tasks(id, project_id, project_path, agent, prompt, created_at, status,
                                  log_path, read_only, model, reasoning_effort, service_tier, permission_mode)
                VALUES (:id, :project_id, :project_path, :agent, :prompt, :created_at, :status,
                        :log_path, :read_only, :model, :reasoning_effort, :service_tier, :permission_mode)
                """,
                task,
            )
        return task

    def _create_task(self, project_id, agent, prompt, read_only=True, model=None,
                     permission_mode=None, reasoning_effort=None, service_tier=None):
        task_id = f"task-spawn-{uuid.uuid4().hex[:8]}"
        self.created.append({
            "task_id": task_id, "project_id": project_id, "agent": agent, "prompt": prompt,
            "read_only": read_only, "model": model, "permission_mode": permission_mode,
            "reasoning_effort": reasoning_effort, "service_tier": service_tier,
        })
        return self._insert_task(task_id, agent=agent, status="queued", model=model,
                                 effort=reasoning_effort, tier=service_tier, project_id=project_id)

    def _caller(self, agent="codex", **kwargs):
        task = self._insert_task(f"task-caller-{uuid.uuid4().hex[:8]}", agent=agent, **kwargs)
        return task, conversations.get(task["id"])

    def spawn(self, caller, **overrides):
        data = {
            "prompt": "Fix the failing test",
            "requestId": f"req-{uuid.uuid4().hex[:10]}",
        }
        data.update(overrides)
        return conversations.spawn_agent(None, caller["id"], data)

    def test_spawn_returns_child_and_records_lineage(self):
        caller, _ = self._caller()
        result = self.spawn(caller)
        self.assertTrue(result["taskId"].startswith("task-spawn-"))
        self.assertEqual(result["role"], "subagent")
        self.assertEqual(result["kind"], "task")
        self.assertEqual(result["parentTaskId"], caller["id"])
        self.assertEqual(self.created[0]["read_only"], True)
        self.assertEqual(self.created[0]["permission_mode"], "read-only")
        child = conversations.get(result["taskId"])
        self.assertEqual(child["parent_task_id"], caller["id"])
        self.assertEqual(child["spawn_depth"], 1)
        self.assertEqual(child["spawned_by"], caller["id"])

    def test_inherits_caller_settings(self):
        caller, _ = self._caller(model="gpt-6.1-sol", effort="high", tier="fast")
        self.spawn(caller)
        created = self.created[0]
        self.assertEqual(created["agent"], "codex")
        self.assertEqual(created["model"], "gpt-6.1-sol")
        self.assertEqual(created["reasoning_effort"], "high")
        self.assertEqual(created["service_tier"], "fast")

    def test_explicit_settings_override(self):
        caller, _ = self._caller(model="gpt-6.1-sol", effort="high")
        self.spawn(caller, model="gpt-6-luna", effort="low", speed="default")
        created = self.created[0]
        self.assertEqual(created["model"], "gpt-6-luna")
        self.assertEqual(created["reasoning_effort"], "low")
        self.assertEqual(created["service_tier"], "default")

    def test_yolo_access_is_unreachable(self):
        caller, _ = self._caller()
        with self.assertRaises(ValueError):
            self.spawn(caller, access="yolo")
        self.assertEqual(self.created, [])

    def test_writing_child_uses_explicit_permission(self):
        caller, _ = self._caller()
        self.spawn(caller, access="workspace-write")
        self.assertEqual(self.created[0]["read_only"], False)
        self.assertEqual(self.created[0]["permission_mode"], "workspace-write")

    def test_invalid_agent_role_kind_model(self):
        caller, _ = self._caller()
        for overrides in (
            {"role": "boss"},
            {"kind": "container"},
            {"agent": "nope"},
            {"model": "bad model!"},
        ):
            with self.subTest(overrides=overrides):
                with self.assertRaises(ValueError):
                    self.spawn(caller, **overrides)
        self.assertEqual(self.created, [])

    def test_effort_and_speed_are_agent_specific(self):
        caller, _ = self._caller()
        with self.assertRaises(ValueError):
            self.spawn(caller, agent="agy", effort="high")
        with self.assertRaises(ValueError):
            self.spawn(caller, agent="cmd", speed="fast")
        self.assertEqual(self.created, [])

    def test_access_is_agent_specific(self):
        caller, _ = self._caller(agent="claude")
        with self.assertRaises(ValueError):
            self.spawn(caller, access="workspace-write")
        with self.assertRaises(ValueError):
            self.spawn(caller, access="auto-accept")
        self.assertEqual(self.created, [])

    def test_cross_agent_child_does_not_inherit_model(self):
        caller, _ = self._caller(model="gpt-6.1-sol", effort="high", tier="fast")
        self.spawn(caller, agent="claude")
        created = self.created[0]
        self.assertIsNone(created["model"])
        self.assertIsNone(created["reasoning_effort"])
        self.assertIsNone(created["service_tier"])

    def test_auto_accept_only_for_command_code(self):
        caller, _ = self._caller(agent="cmd")
        with self.assertRaises(ValueError):
            self.spawn(caller, agent="claude", access="auto-accept")
        self.spawn(caller, agent="cmd", access="auto-accept")
        self.assertEqual(self.created[0]["permission_mode"], "auto-accept")

    def test_requires_known_live_caller(self):
        with self.assertRaises(ValueError):
            conversations.spawn_agent(None, "task-missing", {"prompt": "x", "requestId": "abcdefgh"})
        caller, _ = self._caller()
        with harness.db() as db:
            db.execute("INSERT OR IGNORE INTO conversation_meta(task_id) VALUES (?)", (caller["id"],))
            db.execute("UPDATE conversation_meta SET archived_at=? WHERE task_id=?", (harness.now(), caller["id"]))
        with self.assertRaises(ValueError):
            self.spawn(caller)

    def test_requires_prompt_and_request_id(self):
        caller, _ = self._caller()
        with self.assertRaises(ValueError):
            conversations.spawn_agent(None, caller["id"], {"prompt": "", "requestId": "abcdefgh"})
        with self.assertRaises(ValueError):
            conversations.spawn_agent(None, caller["id"], {"prompt": "x"})

    def test_retry_is_idempotent(self):
        caller, _ = self._caller()
        first = self.spawn(caller, requestId="same-request")
        second = self.spawn(caller, requestId="same-request")
        self.assertEqual(first["taskId"], second["taskId"])
        self.assertEqual(len(self.created), 1)

    def test_child_limit(self):
        caller, _ = self._caller()
        with mock.patch.dict(os.environ, {"AGENT_HUB_SPAWN_MAX_CHILDREN": "1"}):
            self.spawn(caller, requestId="one")
            with self.assertRaises(ValueError):
                self.spawn(caller, requestId="two")

    def test_depth_limit(self):
        caller, _ = self._caller()
        with mock.patch.dict(os.environ, {"AGENT_HUB_SPAWN_MAX_DEPTH": "1"}):
            child = self.spawn(caller, requestId="depth-one")
            with self.assertRaises(ValueError):
                self.spawn({"id": child["taskId"]}, requestId="depth-two")

    def test_spawn_can_be_disabled(self):
        caller, _ = self._caller()
        with mock.patch.dict(os.environ, {"AGENT_HUB_SPAWN": "0"}):
            with self.assertRaises(ValueError):
                self.spawn(caller)
        self.assertEqual(self.created, [])

    def test_status_authorization(self):
        owner, _ = self._caller()
        sibling, _ = self._caller()
        child = self.spawn(owner)
        self.assertEqual(conversations.spawn_status(None, owner["id"], child["taskId"])["taskId"], child["taskId"])
        with self.assertRaises(ValueError):
            conversations.spawn_status(None, sibling["id"], child["taskId"])
        listed = conversations.spawn_list(None, owner["id"])["agents"]
        self.assertEqual([item["taskId"] for item in listed], [child["taskId"]])

    def test_status_cannot_read_unspawned_conversation(self):
        caller, _ = self._caller()
        with self.assertRaises(ValueError):
            conversations.spawn_status(None, caller["id"], caller["id"])

    def test_result_is_the_bounded_agent_summary(self):
        caller, _ = self._caller()
        child = self.spawn(caller)
        with harness.db() as db:
            db.execute("UPDATE conversation_meta SET agent_done_summary=?,agent_done_at=? WHERE task_id=?",
                       ("done: " + "x" * 5000, harness.now(), child["taskId"]))
        status = conversations.spawn_status(None, caller["id"], child["taskId"])
        self.assertTrue(status["agentDone"])
        self.assertTrue(status["done"])
        self.assertLessEqual(len(status["result"]), conversations.SPAWN_RESULT_MAX)
        self.assertTrue(status["result"].startswith("done: "))

    def test_subagent_completion_is_never_queued_for_review(self):
        caller, _ = self._caller()
        child = self.spawn(caller)
        with harness.db() as db:
            db.execute("UPDATE tasks SET status='finished' WHERE id=?", (child["taskId"],))
            db.execute("UPDATE conversation_meta SET agent_done_at=?,agent_done_summary='done' WHERE task_id=?",
                       (harness.now(), child["taskId"]))
        subagent = conversations.get(child["taskId"], sync=False)
        self.assertTrue(subagent["completion_stamp"])
        self.assertFalse(subagent["review_required"], "a subagent's completion belongs to its parent, not the review queue")
        plain = self._insert_task("task-plain-review", status="finished")
        with harness.db() as db:
            db.execute("INSERT OR IGNORE INTO conversation_meta(task_id) VALUES (?)", (plain["id"],))
            db.execute("UPDATE conversation_meta SET agent_done_at=?,agent_done_summary='done' WHERE task_id=?",
                       (harness.now(), plain["id"]))
        self.assertTrue(conversations.get(plain["id"], sync=False)["review_required"],
                        "a normal conversation still queues for review")

    def test_files_are_claimed_for_the_child(self):
        caller, _ = self._caller()
        child = self.spawn(caller, files=["src/auth.py"])
        claims = [claim["file_path"] for claim in harness.get_task_claims(child["taskId"])]
        self.assertEqual(claims, ["src/auth.py"])

    def test_context_prefixes_prompt(self):
        caller, _ = self._caller()
        self.spawn(caller, context="Parent is editing src/auth.")
        self.assertIn("Parent is editing src/auth.", self.created[0]["prompt"])
        self.assertIn("Fix the failing test", self.created[0]["prompt"])

    def _create_session(self, data, prompt, request_id=None, fingerprint=None):
        self.created.append({
            "session": True, "name": data.get("name"), "agent": data.get("agent"),
            "read_only": data.get("readOnly"), "permission_mode": data.get("permissionMode"),
        })
        return self._insert_task("task-session-1", agent=data.get("agent"), status="queued")

    def test_session_kind_passes_name_and_access_through(self):
        caller, _ = self._caller()
        with mock.patch.object(conversations, "create_terminal_conversation", side_effect=self._create_session):
            child = self.spawn(caller, kind="session", agent="cmd", name="review-session")
        self.assertEqual(child["taskId"], "task-session-1")
        self.assertEqual(child["kind"], "session")
        self.assertEqual(self.created[0]["name"], "review-session")
        self.assertEqual(self.created[0]["permission_mode"], "read-only")

    def test_session_kind_auto_name_uses_the_namer(self):
        caller, _ = self._caller()
        with mock.patch.object(conversations, "auto_session_name", return_value="decided-name"):
            with mock.patch.object(conversations, "create_terminal_conversation", side_effect=self._create_session):
                self.spawn(caller, kind="session", agent="agy", name="auto")
        self.assertEqual(self.created[0]["name"], "decided-name")

    def test_antigravity_native_subagents_and_swarm_thread_viewer(self):
        import json
        brains_dir = self.root / "brain"
        parent_cid = "f6e10499-6db9-40d2-b2df-34c9b153f173"
        worker_cid = "06d7985a-6c38-4156-a31d-a68a7fbdb80f"
        auditor_cid = "1ef14ce8-6acd-482b-903f-f7fa06769dd1"

        parent_brain = brains_dir / parent_cid / ".system_generated"
        (parent_brain / "logs").mkdir(parents=True)
        (parent_brain / "subagents").mkdir(parents=True)
        (parent_brain / "swarm").mkdir(parents=True)
        parent_transcript = parent_brain / "logs" / "transcript.jsonl"
        parent_transcript.write_text(
            json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>Run swarm</USER_REQUEST>", "created_at": "2026-11-19T16:24:00Z"}) + "\n",
            encoding="utf-8",
        )

        # Write swarm members.json & board.jsonl
        (parent_brain / "swarm" / "members.json").write_text(json.dumps({
            "title": "Agent Hub reliability & speed",
            "members": {
                "coordinator": {"conversation_id": parent_cid, "role": "coordinator", "phase": "RUNNING", "model": "gemini-4-neon-xhigh"},
                "frontend": {
                    "conversation_id": worker_cid, "role": "worker", "phase": "KILLED",
                    "desired_state": "KILLED", "applied_model": "gemini-4-hydrogen-high",
                    "workspace_mode": "share", "killed": True, "model": "gemini-4-hydrogen-high",
                },
            },
        }), encoding="utf-8")
        (parent_brain / "swarm" / "board.jsonl").write_text(
            json.dumps({"seq": 1, "agent": "coordinator", "text": "@frontend Fix WS reconnect", "time": "2026-11-19 17:24:29", "kind": "brief"}) + "\n"
            + json.dumps({"seq": 2, "agent": "frontend", "text": "@coordinator [done] Committed WS fix", "time": "2026-11-19 17:47:46", "kind": "post"}) + "\n",
            encoding="utf-8",
        )

        # Write subagents/*.json
        (parent_brain / "subagents" / f"{worker_cid}.json").write_text(json.dumps({
            "conversationId": worker_cid,
            "subagentDescriptor": {"typeName": "worker", "role": "Swarm Worker (frontend)"},
            "state": "SUBAGENT_STATE_KILLED",
            "spawnStepIndex": 12,
            "workspaceUris": ["file:///tmp/swarm-frontend"],
        }), encoding="utf-8")
        (parent_brain / "subagents" / f"{auditor_cid}.json").write_text(json.dumps({
            "conversationId": auditor_cid,
            "subagentDescriptor": {"typeName": "research", "role": "Security Auditor"},
            "state": "SUBAGENT_STATE_ALIVE",
            "spawnStepIndex": 14,
            "workspaceUris": ["file:///tmp/demo-repo"],
        }), encoding="utf-8")

        # Write child transcripts
        worker_logs = brains_dir / worker_cid / ".system_generated" / "logs"
        worker_logs.mkdir(parents=True)
        (worker_logs / "transcript.jsonl").write_text(
            json.dumps({
                "step_index": 0, "type": "SYSTEM_MESSAGE", "source": "SYSTEM", "status": "DONE",
                "created_at": "2026-11-19T16:24:41Z",
                "content": "<SYSTEM_MESSAGE>\n[Message] timestamp=2026-11-19T16:24:41Z sender=" + parent_cid + " priority=MESSAGE_PRIORITY_HIGH content=You own the frontend files ONLY.\n</SYSTEM_MESSAGE>",
            }) + "\n"
            + json.dumps({
                "step_index": 1, "type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE",
                "created_at": "2026-11-19T16:25:00Z", "model": "gemini-4-hydrogen-high",
                "content": "Checking frontend files now.",
                "tool_calls": [{"name": "read_file", "args": {"Path": '"/workspace/app.js"'}}],
            }) + "\n"
            + json.dumps({
                "step_index": 2, "type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE",
                "created_at": "2026-11-19T16:47:46Z", "model": "gemini-4-hydrogen-high",
                "content": "",
                "truncated_fields": ["tool_calls"],
                "tool_calls": [{"name": "post_message", "args": {"text": '"@coordinator [done] Truncated summary"'}}, {"name": "swarm_wait", "args": {}}],
            }) + "\n",
            encoding="utf-8",
        )
        (worker_logs / "transcript_full.jsonl").write_text(
            json.dumps({"step_index": 0}) + "\n"
            + json.dumps({"step_index": 1}) + "\n"
            + json.dumps({
                "step_index": 2, "type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE",
                "created_at": "2026-11-19T16:47:46Z", "model": "gemini-4-hydrogen-high",
                "content": "",
                "tool_calls": [{"name": "post_message", "args": {"text": '"@coordinator [done] Full untruncated report from transcript_full.jsonl"'}}, {"name": "swarm_wait", "args": {}}],
            }) + "\n",
            encoding="utf-8",
        )

        auditor_logs = brains_dir / auditor_cid / ".system_generated" / "logs"
        auditor_logs.mkdir(parents=True)
        (auditor_logs / "transcript.jsonl").write_text(
            json.dumps({
                "step_index": 0, "type": "SYSTEM_MESSAGE", "source": "SYSTEM", "status": "DONE",
                "created_at": "2026-11-19T16:26:00Z",
                "content": "<SYSTEM_MESSAGE>\n[Message] timestamp=2026-11-19T16:26:00Z sender=" + parent_cid + " priority=MESSAGE_PRIORITY_HIGH content=Audit the CSP headers.\n</SYSTEM_MESSAGE>",
            }) + "\n"
            + json.dumps({
                "step_index": 1, "type": "PLANNER_RESPONSE", "source": "MODEL", "status": "RUNNING",
                "created_at": "2026-11-19T16:26:05Z", "model": "gemini-3.8-flash-high",
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": '"rg Content-Security-Policy server.py"'}}],
            }) + "\n",
            encoding="utf-8",
        )

        task = self._insert_task("task-agy-parent", agent="agy", status="running")
        with harness.db() as db:
            db.execute("UPDATE tasks SET native_session_id=? WHERE id=?", (parent_cid, task["id"]))
            db.execute(
                "INSERT OR REPLACE INTO conversation_meta(task_id, native_path) VALUES (?, ?)",
                (task["id"], str(parent_transcript)),
            )

        summary = conversations.get(task["id"])
        self.assertIsNotNone(summary.get("swarm"))
        self.assertEqual(summary["swarm"]["title"], "Agent Hub reliability & speed")
        self.assertEqual(summary["swarm"]["board_count"], 2)
        subagents = summary.get("subagents") or []
        self.assertEqual(len(subagents), 2)
        by_id = {item["id"]: item for item in subagents}
        self.assertEqual(by_id[auditor_cid]["activity_status"], "working")
        self.assertEqual(by_id[auditor_cid]["title"], "Security Auditor")
        self.assertEqual(by_id[worker_cid]["activity_status"], "done")
        self.assertEqual(by_id[worker_cid]["roster_name"], "frontend")
        self.assertEqual(by_id[worker_cid]["model"], "gemini-4-hydrogen-high")

        # Fetch worker subagent thread and verify transcript_full.jsonl untruncation
        thread = conversations.subagent_thread(task["id"], worker_cid)
        self.assertEqual(thread["subagent"]["id"], worker_cid)
        roles = [m["role"] for m in thread["messages"]]
        self.assertIn("user", roles)
        self.assertIn("assistant", roles)
        self.assertIn("activity", roles)
        texts = "\n".join(m.get("text", "") for m in thread["messages"])
        self.assertIn("You own the frontend files ONLY.", texts)
        self.assertIn("Full untruncated report from transcript_full.jsonl", texts)

        # Fetch swarm board thread
        board = conversations.subagent_thread(task["id"], "__swarm_board__")
        self.assertEqual(len(board["messages"]), 2)
        self.assertIn("@frontend Fix WS reconnect", board["messages"][0]["text"])
        self.assertIn("@coordinator [done] Committed WS fix", board["messages"][1]["text"])

    def test_claude_native_subagents_and_thread_viewer(self):
        import json
        claude_proj = self.root / "claude-projects" / "-workspace-demo"
        session_id = "fa03b3f4-cc23-401c-9e63-c2db0d276bb8"
        sub_dir = claude_proj / session_id / "subagents"
        sub_dir.mkdir(parents=True)
        parent_jsonl = claude_proj / f"{session_id}.jsonl"
        parent_jsonl.write_text(
            json.dumps({"type": "user", "message": {"role": "user", "content": "Deploy test copy"}}) + "\n",
            encoding="utf-8",
        )

        agent_id = "a44074dfe2d458b41"
        (sub_dir / f"agent-{agent_id}.meta.json").write_text(json.dumps({
            "agentType": "general-purpose",
            "isBuiltIn": True,
            "description": "Deploy contact-form test copy on VPS",
            "toolUseId": "toolu_01A9tMBXhRwPNmFzxjiJCK9G",
            "spawnDepth": 1,
            "requestShape": "background",
            "model": "sonnet",
            "pickedEffortModel": "claude-opus-5-5",
            "effort": "xhigh",
            "finished": True,
        }), encoding="utf-8")
        (sub_dir / f"agent-{agent_id}.jsonl").write_text(
            json.dumps({
                "isSidechain": True, "agentId": agent_id, "type": "user",
                "timestamp": "2026-11-19T16:10:00Z",
                "message": {"role": "user", "content": "Deploy a throwaway test copy of the Next.js site."},
            }) + "\n"
            + json.dumps({
                "isSidechain": True, "agentId": agent_id, "type": "assistant",
                "timestamp": "2026-11-19T16:11:00Z",
                "message": {
                    "role": "assistant", "model": "claude-sonnet-5-5",
                    "content": [
                        {"type": "text", "text": "Copying the repository and building now."},
                        {"type": "tool_use", "id": "toolu_bash_1", "name": "Bash", "input": {"command": "npm run build"}},
                    ],
                },
            }) + "\n"
            + json.dumps({
                "isSidechain": True, "agentId": agent_id, "type": "assistant",
                "timestamp": "2026-11-19T16:16:00Z",
                "message": {
                    "role": "assistant", "model": "claude-sonnet-5-5",
                    "content": [{"type": "text", "text": "Deployment verified and contact form delivered email."}],
                },
            }) + "\n",
            encoding="utf-8",
        )

        task = self._insert_task("task-claude-parent", agent="claude", status="finished")
        with harness.db() as db:
            db.execute("UPDATE tasks SET native_session_id=? WHERE id=?", (session_id, task["id"]))
            db.execute(
                "INSERT OR REPLACE INTO conversation_meta(task_id, native_path) VALUES (?, ?)",
                (task["id"], str(parent_jsonl)),
            )

        summary = conversations.get(task["id"])
        subagents = summary.get("subagents") or []
        self.assertEqual(len(subagents), 1)
        sub = subagents[0]
        self.assertEqual(sub["id"], agent_id)
        self.assertEqual(sub["agent"], "claude")
        self.assertEqual(sub["title"], "Deploy contact-form test copy on VPS")
        self.assertEqual(sub["type_name"], "general-purpose")
        self.assertEqual(sub["model"], "claude-sonnet-5-5")
        self.assertEqual(sub["effort"], "xhigh")
        self.assertEqual(sub["activity_status"], "done")
        self.assertEqual(sub["tool_count"], 1)
        self.assertIn("Deployment verified", sub["summary"])

        thread = conversations.subagent_thread(task["id"], agent_id)
        self.assertEqual(len(thread["messages"]), 4)
        self.assertEqual([m["role"] for m in thread["messages"]], ["user", "assistant", "activity", "assistant"])
        self.assertIn("Deploy a throwaway test copy", thread["messages"][0]["text"])
        self.assertIn("Deployment verified and contact form delivered email.", thread["messages"][3]["text"])
        with self.assertRaises(ValueError):
            conversations.subagent_thread(task["id"], "nonexistent-subagent")


if __name__ == "__main__":
    unittest.main()
