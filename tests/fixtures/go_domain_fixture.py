#!/usr/bin/env python3
"""Run the real Go migration worker against deterministic in-memory domain data."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from urllib.parse import urlparse

SOURCE_ROOT = Path(os.environ.get("AGENT_HUB_SOURCE_ROOT", Path(__file__).resolve().parents[2])).resolve()
sys.path.insert(0, str(SOURCE_ROOT))

import go_worker


PROJECT = {
    "id": "fixture-project",
    "name": "Fixture Project",
    "path": os.environ.get("AGENT_HUB_FIXTURE_PROJECT", "/fixture/project"),
    "default_branch": "main",
}
TASK_ID = "fixture-task"
TASK = {
    "id": TASK_ID,
    "project_id": PROJECT["id"],
    "project_path": PROJECT["path"],
    "agent": "codex",
    "prompt": "Exercise the Go edge fixture",
    "status": "finished",
    "read_only": True,
    "created_at": "2026-10-21T10:00:00Z",
    "started_at": "2026-10-21T10:00:01Z",
    "finished_at": "2026-10-21T10:00:02Z",
    "archived_at": None,
    "native_session_id": None,
    "error": None,
}
CONVERSATION = TASK | {
    "title": "Go edge fixture",
    "summary": "A deterministic conversation for integration tests.",
    "activity_status": "idle",
    "terminal_live": False,
    "terminal_verified": False,
    "can_send": True,
    "completion_stamp": "fixture-stamp",
    "review_required": True,
    "reviewed_completion_stamp": None,
    "queued_count": 0,
    "queued_messages": [],
    "dev": {"id": "fixture-dev", "supported": True, "status": "stopped", "running": False},
}
MESSAGES = [
    {"id": 101, "role": "user", "text": "first fixture message", "created_at": "2026-10-21T10:00:01Z"},
    {"id": 102, "role": "assistant", "text": "second fixture message", "created_at": "2026-10-21T10:00:02Z"},
]
EVENTS = [
    {"id": 201, "task_id": TASK_ID, "stream": "user", "text": "first fixture event", "created_at": "2026-10-21T10:00:01Z"},
    {"id": 202, "task_id": TASK_ID, "stream": "assistant", "text": "second fixture event", "created_at": "2026-10-21T10:00:02Z"},
]
DEV_LOGS = [
    {"id": 301, "stream": "stdout", "text": "fixture dev log", "created_at": "2026-10-21T10:00:02Z"},
]
STATE = {"actions": []}


def page(items, after=0):
    selected = [item for item in items if int(item["id"]) > int(after or 0)][:100]
    return {
        "messages": selected,
        "cursor": int(selected[-1]["id"]) if selected else int(after or 0),
        "before": None,
        "has_more": False,
    }


def current_task(task_id=TASK_ID):
    if task_id != TASK_ID:
        raise KeyError(f"Unknown fixture task: {task_id}")
    return TASK.copy()


def current_conversation(task_id=TASK_ID, sync=True):
    current = current_task(task_id) | CONVERSATION
    current["archived_at"] = TASK["archived_at"]
    return current


def mutate(task_id, operation, data):
    STATE["actions"].append({"kind": "conversation", "task_id": task_id, "operation": operation, "data": data})
    return current_conversation()


def task_action(task_id, operation, data=None):
    STATE["actions"].append({"kind": "task", "task_id": task_id, "operation": operation, "data": data or {}})
    return current_task(task_id)


def create_task(project_id, agent, prompt, read_only, model=None, permission_mode=None,
                reasoning_effort=None, service_tier=None):
    action = {
        "kind": "create_task", "project_id": project_id, "agent": agent,
        "prompt": prompt, "read_only": read_only, "model": model,
        "permission_mode": permission_mode,
        "reasoning_effort": reasoning_effort, "service_tier": service_tier,
    }
    STATE["actions"].append(action)
    return current_task()


class FixtureHandler(go_worker.WorkerHandler):
    def do_GET(self):
        if self.path == "/internal/fixture-state":
            self.send_json(STATE)
            return
        if urlparse(self.path).path.endswith("/terminal/ws"):
            self.send_json({"error": "Terminal PTY is disabled in the fixture"}, 501)
            return
        super().do_GET()


def install_fixture():
    server = go_worker.legacy_server
    harness = server.harness
    conversations = server.conversations

    server.hub_logger.init_logging = lambda: None
    harness.init_db = lambda: None
    harness.db = lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("Fixture database access is disabled"))
    harness.reconcile = lambda: None
    harness.now = lambda: "2026-10-21T10:00:03Z"
    harness.redact = str
    harness.list_tasks = lambda: [current_task()]
    harness.get_task = current_task
    harness.list_projects = lambda: [PROJECT.copy()]
    harness.get_project = lambda project_id: PROJECT.copy() if project_id == PROJECT["id"] else (_ for _ in ()).throw(KeyError(project_id))
    harness.create_task = create_task
    harness.stop_task = lambda task_id: task_action(task_id, "stop")
    harness.resume_task = lambda task_id, prompt=None: task_action(task_id, "resume", {"prompt": prompt})
    harness.send_followup = lambda task_id, prompt: task_action(task_id, "follow-up", {"prompt": prompt})
    harness.archive_task = lambda task_id, force=False: task_action(task_id, "archive", {"force": force})
    harness.claim_files = lambda project_id, task_id, files, **kwargs: task_action(task_id, "claims", {"files": files, **kwargs})
    harness.release_claims = lambda task_id, files=None: task_action(task_id, "claims-release", {"files": files})
    harness.add_project_memory = lambda project_id, category, content, **kwargs: task_action(TASK_ID, "project-memory", {"project_id": project_id, "category": category, "content": content, **kwargs})
    for operation in ("start_dev", "stop_dev", "restart_dev"):
        setattr(harness, operation, lambda task_id, operation=operation: task_action(task_id, operation))
    harness.health = lambda: {"fixture": True}
    harness.dev_for_task = lambda task: CONVERSATION["dev"].copy()
    harness.dev_events_since = lambda dev_id, after, limit: [item for item in DEV_LOGS if item["id"] > after][:limit]
    harness.events_since = lambda task_id, after, limit: [item for item in EVENTS if item["task_id"] == task_id and item["id"] > after][:limit]
    harness.events_since_all = lambda after, limit: [item for item in EVENTS if item["id"] > after][:limit]
    harness.dev_logs = lambda task_id, after=0: page(DEV_LOGS, after)
    harness.history = lambda task_id: EVENTS.copy()
    harness.get_task_claims = lambda task_id: []
    harness.get_active_claims = lambda project_id: []
    harness.check_claim_conflicts = lambda *args, **kwargs: []
    harness.project_radar_data = lambda project_id: {"fixture": True}
    harness.list_project_memories = lambda project_id, category=None: []
    conversations.init = lambda: None
    conversations.discover = lambda: None
    conversations.start_queue_dispatcher = lambda: None
    conversations.listing_snapshot = lambda: {
        "conversations": [current_conversation()],
        "projects": [PROJECT.copy()],
        "failed_count": 0,
    }
    conversations.listing = conversations.listing_snapshot
    conversations.model_options = lambda: {"agents": ["codex"], "models": []}
    conversations.health = lambda: {"fixture": True, "queue_dispatcher_alive": True}
    conversations.resolve_project_icon = lambda path: None
    conversations.attach_project_branch_prefs = lambda projects, db=None: projects
    conversations.get = current_conversation
    conversations.messages = lambda task_id, before=None, after=None: page(
        [item for item in MESSAGES if before is None or item["id"] < before], after or 0
    )
    conversations.search = lambda q, project_id=None, limit=20: {
        "results": [{"task_id": TASK_ID, "title": "Go edge fixture", "project_id": PROJECT["id"], "project_name": PROJECT["name"], "source": "message", "message_id": 101, "created_at": MESSAGES[0]["created_at"], "role": "user", "snippet": "first fixture message"}],
        "truncated": False,
    }
    conversations.mutate = mutate
    conversations.create_hub_prompt = lambda *args, **kwargs: (current_task(), {"id": "fixture-prompt", "questions": []})
    conversations.mark_agent_done = lambda *args, **kwargs: {"ok": True}
    conversations.spawn_agent = lambda *args, **kwargs: current_conversation()
    conversations.spawn_status = lambda *args, **kwargs: {
        "taskId": TASK_ID, "done": True, "result": "fixture spawn result"}
    conversations.spawn_list = lambda *args, **kwargs: {"agents": []}
    conversations.answer_hub_prompt = lambda *args, **kwargs: {"ok": True}
    conversations.terminal_view = lambda task: {"fixture": True, "terminal_live": False}
    conversations.terminal_record = lambda task: {"name": "fixture-session", "tmux_session": "fixture-session"}
    conversations.terminal_tmux_name = lambda record: record["tmux_session"]
    conversations.verified_terminal = lambda task: conversations.terminal_record(task)
    conversations.validate_scx_name = lambda name: name
    server.management_listening = lambda: False
    server.management_public_url = lambda host: "http://localhost:8444"
    server.ensure_management = lambda host: {"running": False, "started": False, "url": "http://localhost:8444"}
    server.usage.snapshot = lambda refresh=False: {"fixture": True}
    server.performance.start_background_sync = lambda *args, **kwargs: None
    server.git_view.status = lambda task: {"fixture": True, "branch": "main"}
    server.git_view.diff = lambda task, path, staged: {"fixture": True, "diff": ""}
    server.groq_adapter.get_api_key = lambda: None
    server.groq_adapter.clear_api_key = lambda: None
    server.groq_adapter.save_api_key = lambda key: None
    server.groq_adapter.transcribe = lambda **kwargs: "fixture transcription"
    server.uploads.store = lambda *args, **kwargs: {"fixture": True}
    server.vision.describe_image = lambda path: {"fixture": True, "description": "fixture image"}
    server.hub_prompts.state = lambda prompt_id: "unknown"
    server.hub_prompts.answers = lambda prompt_id: []

    go_worker.WorkerHandler = FixtureHandler


if __name__ == "__main__":
    install_fixture()
    raise SystemExit(go_worker.main())
