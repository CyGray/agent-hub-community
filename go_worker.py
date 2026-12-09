#!/usr/bin/env python3
"""Private Unix-socket domain worker for the Go HTTP edge."""

from __future__ import annotations

import argparse
import errno
import json
import os
import signal
import socket
import socketserver
import stat
import threading
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import server as legacy_server

_mcp_bridge_lock = threading.Lock()
_mcp_bridge_state = {}


class _DirectHubNotFound(ValueError):
    status = 404


class _DirectHub:
    """In-process adapter replacing HTTP loopback calls inside the Unix worker."""

    def request(self, method: str, path: str, payload: dict | None = None):
        parsed = urlparse(path)
        p = parsed.path
        q = parse_qs(parsed.query)
        parts = [unquote(part) for part in p.split("/") if part]
        upper = method.upper()
        if upper == "GET" and p == "/api/projects":
            return legacy_server.conversations.cached_projects_list()
        if upper == "GET" and p == "/api/health":
            data, _ = legacy_server.health_payload()
            return data
        if upper == "GET" and p == "/api/journal":
            after = max(0, int((q.get("after", ["0"])[0]) or 0))
            limit = max(1, min(int((q.get("limit", ["50"])[0]) or 50), 100))
            events = legacy_server.harness.events_since_all(after, limit)
            tasks_cache: dict[str, dict] = {}
            items = []
            cursor = after
            for event in events:
                tid = event["task_id"]
                t = tasks_cache.get(tid)
                if t is None:
                    try:
                        t = legacy_server.harness.get_task(tid)
                    except Exception:
                        t = {}
                    tasks_cache[tid] = t
                items.append({
                    "id": int(event["id"]),
                    "task_id": tid,
                    "created_at": event.get("created_at"),
                    "name": legacy_server.event_name(event),
                    "status": t.get("status"),
                    "project_id": t.get("project_id"),
                    "pending": bool(t.get("pending_prompt")),
                })
                cursor = int(event["id"])
            return {"items": items, "cursor": cursor}
        if upper == "GET" and p == "/api/tasks":
            return legacy_server.harness.list_tasks()
        if upper == "GET" and len(parts) == 3 and parts[:2] == ["api", "tasks"]:
            try:
                return legacy_server.payload_for_task(legacy_server.harness.get_task(parts[2]))
            except KeyError as error:
                raise _DirectHubNotFound(str(error)) from error
        if upper == "GET" and p == "/api/conversations":
            return legacy_server.conversations.listing_snapshot()
        if upper == "GET" and parts == ["api", "conversations", "search"]:
            limit = int(q.get("limit", ["20"])[0])
            return legacy_server.conversations.search(
                q.get("q", [""])[0],
                q.get("projectId", [None])[0],
                limit,
            )
        if upper == "GET" and len(parts) == 4 and parts[:2] == ["api", "conversations"] and parts[3] == "messages":
            before = int(q["before"][0]) if "before" in q and q["before"][0] != "" else None
            after = int(q["after"][0]) if "after" in q and q["after"][0] != "" else None
            if before is not None and after is not None:
                raise ValueError("Choose before or after, not both")
            try:
                return legacy_server.conversations.messages(parts[2], before, after)
            except KeyError as error:
                raise _DirectHubNotFound(str(error)) from error
        if upper == "GET" and len(parts) == 3 and parts[:2] == ["api", "conversations"]:
            try:
                return legacy_server.conversations.get(parts[2])
            except KeyError as error:
                raise _DirectHubNotFound(str(error)) from error
        if upper == "POST" and p == "/api/conversations":
            return legacy_server.conversations.mutate(None, "create", payload or {})
        if (
            upper == "POST"
            and len(parts) == 4
            and parts[:2] == ["api", "conversations"]
            and parts[3] in {"follow-up", "answer", "stop", "archive", "restore", "rename", "review"}
        ):
            try:
                return legacy_server.conversations.mutate(parts[2], parts[3], payload or {})
            except KeyError as error:
                raise _DirectHubNotFound(str(error)) from error
        raise ValueError(f"Unsupported internal hub route: {method} {path}")


def _get_mcp_bridge():
    with _mcp_bridge_lock:
        if "ready" in _mcp_bridge_state:
            return _mcp_bridge_state
        import hub_mcp_auth as mcp_auth
        import hub_mcp_events as mcp_events
        import hub_mcp_files as mcp_files
        import hub_mcp_tools as mcp_tools
        import hub_mcp_workflow as mcp_workflow
        import hub_mcp_workspace as mcp_workspace

        cfg_path = os.environ.get("AGENT_HUB_MCP_CONFIG", os.path.expanduser("~/.config/agent-hub/mcp.json"))
        try:
            config = mcp_auth.load_config(cfg_path)
        except Exception:
            config = {
                "issuer": "https://127.0.0.1",
                "resource": "https://127.0.0.1/mcp",
                "hub_url": "http://127.0.0.1:8787",
                "allowed_emails": ["local@localhost"],
                "firebase": {"projectId": "local", "apiKey": "local", "authDomain": "local.firebaseapp.com"},
                "allowed_redirects": [mcp_auth.CHATGPT_REDIRECT, mcp_auth.CLAUDE_REDIRECT],
                "allow_loopback_redirects": True,
                "cimd_allowed_hosts": [],
                "db_path": os.path.expanduser("~/.local/share/agent-hub/mcp.sqlite3"),
                "listen_host": "127.0.0.1",
                "listen_port": 8791,
                "file_access": True,
                "shell_access": True,
                "events_enabled": False,
                "workflow": {},
                "workspaces": {},
            }
        hub = _DirectHub()
        files = mcp_files.Files(config) if (config.get("file_access", True) or config.get("shell_access", True)) else None
        workflows = mcp_workflow.build_service(hub, config.get("workflow") or {})
        workspaces = mcp_workspace.build_service(hub, files, config.get("workspaces") or {})
        tools = mcp_tools.Tools(hub, files, workflow=workflows, repo_config=config, workspaces=workspaces)
        events = mcp_events.EventsManager(
            config, hub, config["issuer"],
            start_threads=bool(config.get("events_enabled", False)), workflows=workflows,
        )
        _mcp_bridge_state.update({
            "ready": True,
            "tools": tools,
            "tools_module": mcp_tools,
            "events": events,
            "events_module": mcp_events,
            "workflows": workflows,
        })
        return _mcp_bridge_state


def _close_mcp_bridge():
    with _mcp_bridge_lock:
        if "events" in _mcp_bridge_state and _mcp_bridge_state["events"] is not None:
            try:
                _mcp_bridge_state["events"].close()
            except Exception:
                pass
        if "workflows" in _mcp_bridge_state and _mcp_bridge_state["workflows"] is not None:
            try:
                _mcp_bridge_state["workflows"].close()
            except Exception:
                pass
        _mcp_bridge_state.clear()


def _remove_stale_socket(path: Path) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(info.st_mode):
        raise FileExistsError(f"Refusing to replace non-socket path: {path}")

    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    probe.settimeout(0.25)
    try:
        probe.connect(str(path))
    except OSError as error:
        if error.errno != errno.ECONNREFUSED:
            raise OSError(f"Cannot verify existing Unix socket {path}: {error}") from error
    else:
        raise FileExistsError(f"Unix socket is already accepting connections: {path}")
    finally:
        probe.close()

    current = path.lstat()
    if (current.st_dev, current.st_ino) == (info.st_dev, info.st_ino) and stat.S_ISSOCK(current.st_mode):
        path.unlink()


class ThreadingUnixHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    request_queue_size = 128

    def __init__(self, socket_path: str | os.PathLike[str], handler: type[BaseHTTPRequestHandler]):
        self.socket_path = Path(socket_path).absolute()
        self._socket_identity = None
        _remove_stale_socket(self.socket_path)
        super().__init__(str(self.socket_path), handler)
        info = self.socket_path.lstat()
        self._socket_identity = (info.st_dev, info.st_ino)
        try:
            os.chmod(self.socket_path, 0o600)
        except OSError:
            self.server_close()
            raise

    def server_close(self) -> None:
        super().server_close()
        if not self._socket_identity:
            return
        try:
            info = self.socket_path.lstat()
        except OSError:
            return
        if self._socket_identity and (info.st_dev, info.st_ino) == self._socket_identity and stat.S_ISSOCK(info.st_mode):
            self.socket_path.unlink()


class WorkerHandler(legacy_server.Handler):
    def request_is_trusted(self) -> bool:
        # The private 0600 Unix socket receives public requests only after Go validates them.
        if isinstance(self.server, ThreadingUnixHTTPServer):
            return True
        return super().request_is_trusted()

    def log_request(self, code="-", size="-") -> None:
        # Snapshot polling must not turn each SSE client into an access-log firehose.
        if str(code) == "200" and self.path.startswith("/internal/"):
            return
        super().log_request(code, size)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        try:
            if parsed.path.startswith("/internal/projects/") and parsed.path.endswith("/directory"):
                parts = parsed.path.split("/")
                if len(parts) != 5 or not parts[3]:
                    self.send_json({"error": "Not found"}, 404)
                    return
                project_path = legacy_server.attachment_project_path(unquote(parts[3]))
                self.send_json({"path": str(project_path)})
                return

            if parsed.path.startswith("/internal/conversations/") and parsed.path.endswith("/stream-page"):
                parts = parsed.path.split("/")
                if len(parts) != 5 or not parts[3]:
                    self.send_json({"error": "Not found"}, 404)
                    return
                task_id = unquote(parts[3])
                after = self._cursor_value(query.get("after", [None])[0]) or 0
                dev_after = self._cursor_value(query.get("devAfter", [None])[0]) or 0
                conversations = legacy_server.conversations
                page = conversations.messages(task_id, after=after)
                conversation = conversations.get(task_id, sync=False)
                dev = conversation.get("dev") or {}
                dev_logs = (
                    legacy_server.harness.dev_events_since(dev["id"], dev_after, 100)
                    if dev.get("supported") and dev.get("id")
                    else []
                )
                if dev_logs:
                    dev_after = int(dev_logs[-1]["id"])
                self.send_json({
                    "conversation": conversation,
                    "messages": page["messages"],
                    "cursor": page["cursor"],
                    "dev_logs": dev_logs,
                    "dev_cursor": dev_after,
                    "has_more": page["has_more"],
                })
                return

            if parsed.path.startswith("/internal/conversations/") and parsed.path.endswith("/terminal-check"):
                parts = parsed.path.split("/")
                if len(parts) != 5 or not parts[3]:
                    self.send_json({"error": "Not found"}, 404)
                    return
                name = legacy_server.conversations.terminal_check(unquote(parts[3]))
                self.send_json({"name": name})
                return

            if parsed.path.startswith("/internal/conversations/") and parsed.path.endswith("/terminal-target"):
                parts = parsed.path.split("/")
                if len(parts) != 5 or not parts[3]:
                    self.send_json({"error": "Not found"}, 404)
                    return
                task = legacy_server.conversations.get(unquote(parts[3]))
                if task.get("archived_at"):
                    raise ValueError("Restore this conversation to use its terminal")
                record = legacy_server.conversations.verified_terminal(task)
                name = legacy_server.conversations.validate_scx_name(
                    legacy_server.conversations.terminal_tmux_name(record)
                )
                self.send_json({"name": name})
                return

            if parsed.path == "/internal/events-page":
                task_id = query.get("taskId", [""])[0] or None
                after = self._cursor_value(query.get("after", [None])[0]) or 0
                task_payloads: dict[str, dict] = {}
                if task_id:
                    task_payloads[task_id] = legacy_server.payload_for_task_list(
                        legacy_server.harness.get_task(task_id)
                    )
                events = (
                    legacy_server.harness.events_since(task_id, after, 100)
                    if task_id
                    else legacy_server.harness.events_since_all(after, 100)
                )
                items = []
                cursor = after
                for event in events:
                    event_task = task_id or event["task_id"]
                    task_payload = task_payloads.get(event_task)
                    if task_payload is None:
                        task_payload = legacy_server.payload_for_task_list(
                            legacy_server.harness.get_task(event_task)
                        )
                        task_payloads[event_task] = task_payload
                    items.append({
                        "event": event,
                        "task": task_payload,
                        "name": legacy_server.event_name(event),
                    })
                    cursor = int(event["id"])
                self.send_json({"events": items, "cursor": cursor})
                return
            if parsed.path == "/api/journal":
                # Public, bounded lifecycle journal for the MCP events watcher.
                # Only input/system rows carry lifecycle markers; no prompt text
                # or secrets are returned.
                after = self._cursor_value(query.get("after", [None])[0]) or 0
                limit = self._cursor_value(query.get("limit", [None])[0]) or 50
                limit = max(1, min(limit, 100))
                events = legacy_server.harness.events_since_all(after, limit)
                tasks: dict[str, dict] = {}
                items = []
                cursor = after
                for event in events:
                    task_id = event["task_id"]
                    task = tasks.get(task_id)
                    if task is None:
                        try:
                            task = legacy_server.harness.get_task(task_id)
                        except Exception:
                            task = {}
                        tasks[task_id] = task
                    items.append({
                        "id": int(event["id"]),
                        "task_id": task_id,
                        "created_at": event.get("created_at"),
                        "name": legacy_server.event_name(event),
                        "status": task.get("status"),
                        "project_id": task.get("project_id"),
                        "pending": bool(task.get("pending_prompt")),
                    })
                    cursor = int(event["id"])
                self.send_json({"items": items, "cursor": cursor})
                return

            if parsed.path == "/internal/health":
                payload, status = legacy_server.health_payload()
                self.send_json(payload, status)
                return
        except (BrokenPipeError, ConnectionResetError, TimeoutError) as error:
            legacy_server.logger.warning("Connection reset or timeout in GET %s: %s", parsed.path, error)
            self.close_connection = True
            return
        except Exception as error:
            if isinstance(error, (ValueError, KeyError, UnicodeError)):
                legacy_server.logger.warning("Invalid request in GET %s: %s", parsed.path, error)
                self.send_json({"error": legacy_server.harness.redact(str(error))}, 400)
            else:
                legacy_server.logger.error("Unhandled error in GET %s: %s", parsed.path, error, exc_info=True)
                self.send_json({"error": "Internal server error"}, 500)
            return
        super().do_GET()

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/internal/invalidate-cache":
            if not isinstance(self.server, ThreadingUnixHTTPServer):
                self.send_json({"error": "Not found"}, 404)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if 0 < length <= 64 * 1024:
                    self.rfile.read(length)
            except (OSError, ValueError):
                pass
            legacy_server.conversations.clear_native_path_missing_cache()
            legacy_server.conversations.invalidate_projects_cache()
            legacy_server.conversations.invalidate_listing_snapshot()
            self.send_json({"ok": True})
            return
        if parsed.path.startswith("/internal/conversations/") and (
            parsed.path.endswith("/terminal-pause") or parsed.path.endswith("/deliver-turn")
        ):
            if not isinstance(self.server, ThreadingUnixHTTPServer):
                self.send_json({"error": "Not found"}, 404)
                return
            parts = [unquote(part) for part in parsed.path.split("/") if part]
            if len(parts) != 4 or parts[:2] != ["internal", "conversations"]:
                self.send_json({"error": "Not found"}, 404)
                return
            tid, op = parts[2], parts[3]
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length < 0 or length > 2 * 1024 * 1024:
                    self.send_json({"error": "Request too large"}, 413)
                    return
                body = self.rfile.read(length) if length else b"{}"
                data = json.loads(body.decode("utf-8"))
                if not isinstance(data, dict):
                    raise ValueError("JSON object required")
                conv = legacy_server.conversations
                if op == "terminal-pause":
                    paused = False
                    task = conv.get(tid)
                    if task.get("source") == "terminal":
                        name = conv.scx_name_for_task(task)
                        with conv.lifecycle_guard(name, task.get("agent", "codex")):
                            current = conv.get(tid)
                            if current.get("source") == "terminal":
                                pause = conv.pause_scx if current.get("agent") == "codex" else conv.pause_terminal
                                pause(current)
                                paused = True
                    self.send_json({"ok": True, "paused": paused})
                    return
                # /internal/conversations/<id>/deliver-turn
                prompt = data.get("prompt")
                kind = data.get("kind") or "message"
                if not isinstance(prompt, str) or not prompt:
                    raise ValueError("prompt is required")
                task = conv.get(tid)
                if task.get("terminal_live"):
                    name = conv.scx_name_for_task(task) or task.get("session_name")
                    with conv.lifecycle_guard(name, task.get("agent", "codex")):
                        if kind == "command":
                            conv.send_terminal_command(task, prompt)
                        else:
                            if task.get("agent") == "codex":
                                conv.ensure_default_caveman(task)
                            conv.send_terminal_prompt(task, prompt)
                            if task.get("agent") != "codex":
                                legacy_server.harness.append_event(task["id"], "input", legacy_server.harness.redact(prompt))
                else:
                    legacy_server.harness.send_followup(task["id"], prompt)
                self.send_json({"ok": True})
                return
            except (ValueError, KeyError, UnicodeError) as error:
                self.send_json({"error": legacy_server.harness.redact(str(error))}, 400)
                return
            except Exception as error:
                legacy_server.logger.error("Unhandled error in POST %s: %s", parsed.path, error, exc_info=True)
                self.send_json({"error": legacy_server.harness.redact(str(error))}, 500)
                return
        if parsed.path in {"/internal/mcp/call", "/internal/mcp/events"}:
            if not isinstance(self.server, ThreadingUnixHTTPServer):
                self.send_json({"error": "Not found"}, 404)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length < 0 or length > 2 * 1024 * 1024:
                    self.send_json({"error": "Request too large"}, 413)
                    return
                body = self.rfile.read(length) if length else b"{}"
                data = json.loads(body.decode("utf-8"))
                if not isinstance(data, dict):
                    raise ValueError("JSON object required")
                bridge = _get_mcp_bridge()
                identity = data.get("identity") or {}
                if not isinstance(identity, dict) or not identity.get("uid"):
                    self.send_json({"error": "Authenticated identity required"}, 401)
                    return
                if parsed.path == "/internal/mcp/call":
                    name = data.get("name") or ""
                    args = data.get("arguments") or {}
                    try:
                        res = bridge["tools_module"].call_tool(bridge["tools"], name, args, identity)
                    except (ValueError, KeyError) as error:
                        status = int(getattr(error, "status", 400) or 400)
                        self.send_json({"error": legacy_server.harness.redact(getattr(error, "message", None) or str(error))}, status)
                        return
                    except Exception as error:
                        status = int(getattr(error, "status", 500) or 500)
                        msg = getattr(error, "message", None) or str(error)
                        self.send_json({"error": legacy_server.harness.redact(msg)}, status)
                        return
                    self.send_json(res, 200)
                    return
                # /internal/mcp/events
                method = data.get("method") or ""
                params = data.get("params") or {}
                manager = bridge["events"]
                try:
                    if method == "events/list":
                        res = manager.handle_list(identity, params)
                    elif method == "events/subscribe":
                        res = manager.handle_subscribe(identity, params)
                    elif method == "events/unsubscribe":
                        res = manager.handle_unsubscribe(identity, params)
                    else:
                        self.send_json({"code": -32601, "error": "Method not found"}, 400)
                        return
                except bridge["events_module"].EventError as error:
                    self.send_json({"code": error.code, "error": error.message, "data": error.data}, 400)
                    return
                self.send_json(res, 200)
                return
            except Exception as error:
                legacy_server.logger.error("Unhandled error in POST %s: %s", parsed.path, error, exc_info=True)
                self.send_json({"error": "Internal server error"}, 500)
                return
        super().do_POST()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--socket", required=True, help="Unix socket path for the private Go edge")
    args = parser.parse_args()

    legacy_server.hub_logger.init_logging()
    legacy_server.harness.init_db()
    legacy_server.harness.reconcile()
    legacy_server.conversations.init()
    legacy_server.conversations.discover()
    if os.environ.get("AGENT_HUB_DISABLE_PY_BG_WORKERS", "").strip().lower() not in {"1", "true", "yes"}:
        legacy_server.conversations.start_queue_dispatcher()
        legacy_server.performance.start_background_sync()
    legacy_server.push_notifications.init(legacy_server.conversations.push_candidates)

    server = ThreadingUnixHTTPServer(args.socket, WorkerHandler)

    def stop(_signum: int, _frame: object) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    previous = {sig: signal.signal(sig, stop) for sig in (signal.SIGINT, signal.SIGTERM)}
    print(f"agent-hub worker listening on unix:{server.socket_path}", flush=True)
    try:
        server.serve_forever()
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        _close_mcp_bridge()
        legacy_server.performance.stop_background_sync()
        server.server_close()
        legacy_server.logger.info("Agent Hub worker stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
