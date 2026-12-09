#!/usr/bin/env python3
"""Private localhost web surface for the agent harness."""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse, urlsplit


HARNESS_ROOT = (Path(__file__).resolve().parent / "agent-harness")
sys.path.insert(0, str(HARNESS_ROOT))
import harness  # noqa: E402
import conversations
import hub_notify
import hub_prompts
import terminal_bridge
import git_view
import hub_logger
import groq_adapter
import uploads
import usage
import performance
import vision
import push_notifications
import file_viewer

logger = hub_logger.get_logger("server")

# Each conversation stream is a long-lived thread polling the conversation a few times a
# second, so cap how many a client can open; an unbounded tab leak would otherwise tie up
# request threads indefinitely. Generous enough that a normal handful of tabs never notices.
STREAMS = threading.BoundedSemaphore(64)

# The phone link, not the CPU, is the bottleneck: the shell is ~700 KB of highly
# compressible text and the conversation listing is another ~570 KB. gzip anything big
# enough to matter when the client asks for it. Static files are packed once and cached
# by (path, mtime, size) so a repeat poll never pays for it again.
COMPRESSIBLE_PREFIXES = (
    "text/",
    "application/json",
    "application/javascript",
    "application/manifest+json",
    "image/svg+xml",
)
COMPRESS_MIN_BYTES = 600
_compressed_cache = {}
_compressed_lock = threading.Lock()

# A conversation with a turn in flight (or an attached terminal) is still polled quickly:
# its output is written by a separate worker process that cannot wake this one. An idle
# conversation waits on the in-process broker instead, so a phone holding several idle
# tabs no longer makes the server re-read SQLite four times a second per tab.
ACTIVE_STREAM_POLL = 0.25
IDLE_STREAM_POLL = 5.0

_streams_open = 0
_streams_lock = threading.Lock()


def live_stream_count() -> int:
    with _streams_lock:
        return _streams_open


def is_compressible(content_type: str) -> bool:
    return any(content_type.startswith(prefix) for prefix in COMPRESSIBLE_PREFIXES)


ROOT = Path(__file__).resolve().parent
STATIC = {
    "/": (ROOT / "index.html", "text/html; charset=utf-8"),
    "/manifest.webmanifest": (ROOT / "manifest.webmanifest", "application/manifest+json"),
    "/sw.js": (ROOT / "sw.js", "application/javascript; charset=utf-8"),
    "/icon.svg": (ROOT / "icon.svg", "image/svg+xml"),
    "/icon-192.png": (ROOT / "icon-192.png", "image/png"),
    "/icon-512.png": (ROOT / "icon-512.png", "image/png"),
    "/badge-96.png": (ROOT / "badge-96.png", "image/png"),
    "/app.js": (ROOT / "app.js", "application/javascript; charset=utf-8"),
    "/app.css": (ROOT / "app.css", "text/css; charset=utf-8"),
    "/activity-ui.js": (ROOT / "activity-ui.js", "application/javascript; charset=utf-8"),
    "/activity-ui.css": (ROOT / "activity-ui.css", "text/css; charset=utf-8"),
    "/usage-ui.js": (ROOT / "usage-ui.js", "application/javascript; charset=utf-8"),
    "/usage-ui.css": (ROOT / "usage-ui.css", "text/css; charset=utf-8"),
    "/inbox-ui.js": (ROOT / "inbox-ui.js", "application/javascript; charset=utf-8"),
    "/inbox-ui.css": (ROOT / "inbox-ui.css", "text/css; charset=utf-8"),
    "/polish.css": (ROOT / "polish.css", "text/css; charset=utf-8"),
    "/file-viewer.css": (ROOT / "file-viewer.css", "text/css; charset=utf-8"),
    "/file-viewer.js": (ROOT / "file-viewer.js", "application/javascript; charset=utf-8"),
    "/shell-ui.js": (ROOT / "shell-ui.js", "application/javascript; charset=utf-8"),
    "/vendor/xterm/xterm.js": (ROOT / "vendor/xterm/xterm.js", "application/javascript; charset=utf-8"),
    "/vendor/xterm/addon-fit.js": (ROOT / "vendor/xterm/addon-fit.js", "application/javascript; charset=utf-8"),
    "/vendor/xterm/xterm.css": (ROOT / "vendor/xterm/xterm.css", "text/css; charset=utf-8"),
    "/icons/codex.svg": (ROOT / "icons/codex.svg", "image/svg+xml"),
    "/icons/agy.svg": (ROOT / "icons/agy.svg", "image/svg+xml"),
    "/icons/cmd.svg": (ROOT / "icons/cmd.svg", "image/svg+xml"),
    "/icons/claude.svg": (ROOT / "icons/claude.svg", "image/svg+xml"),
}
IMAGE_MIME_TYPES = {
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}
ALLOWED_HOSTS = {
    value.strip().lower()
    for value in os.environ.get(
        "AGENT_HUB_ALLOWED_HOSTS",
        "127.0.0.1,localhost,::1",
    ).split(",")
    if value.strip()
}
DEFAULT_ALLOWED_ORIGINS = ""


def canonical_origin(value: str, *, allow_root_path: bool = False) -> str | None:
    try:
        url = urlsplit(value)
        if (url.scheme.lower() not in {"http", "https"} or not url.netloc or url.username or url.password
                or url.query or url.fragment or (url.path not in {"", "/"} if allow_root_path else url.path != "")):
            return None
        host = (url.hostname or "").encode("idna").decode("ascii").lower().rstrip(".")
        port = url.port
        if not host or (port is not None and not 1 <= port <= 65535):
            return None
        default_port = 80 if url.scheme.lower() == "http" else 443
        display_host = f"[{host}]" if ":" in host else host
        suffix = f":{port}" if port is not None and port != default_port else ""
        return f"{url.scheme.lower()}://{display_host}{suffix}"
    except (UnicodeError, ValueError):
        return None


def configured_origins() -> set[str]:
    configured = os.environ.get("AGENT_HUB_ALLOWED_ORIGINS", DEFAULT_ALLOWED_ORIGINS)
    return {origin for value in configured.split(",") if (origin := canonical_origin(value.strip(), allow_root_path=True))}


def _request_hostname(host_header: str) -> str | None:
    try:
        host = urlsplit("//" + host_header)
        if not host.netloc or host.username or host.password or host.path or host.query or host.fragment:
            return None
        hostname = (host.hostname or "").encode("idna").decode("ascii").lower().rstrip(".")
        port = host.port
        if not hostname or (port is not None and not 1 <= port <= 65535):
            return None
        return hostname
    except (UnicodeError, ValueError):
        return None


def _loopback_origins(server_address: object) -> set[str]:
    try:
        port = int(server_address[1])
    except (IndexError, TypeError, ValueError):
        return set()
    if not 1 <= port <= 65535:
        return set()
    result = set()
    for host in ("localhost", "127.0.0.1", "::1"):
        if host in ALLOWED_HOSTS:
            result.add(canonical_origin(f"http://[{host}]:{port}" if ":" in host else f"http://{host}:{port}"))
    return {origin for origin in result if origin}


def release_identity() -> dict | None:
    try:
        path = ROOT / "bin" / "release.json"
        if path.stat().st_size > 16 * 1024:
            return None
        payload = json.loads(path.read_text(encoding="utf-8"))
        if payload.get("schema") != 1:
            return None
        source, binary = payload.get("source") or {}, payload.get("binary") or {}
        identity = {
            "commit": source.get("commit"),
            "dirty": source.get("dirty"),
            "binary_sha256": binary.get("sha256"),
        }
        return identity if any(value is not None for value in identity.values()) else None
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def health_payload() -> tuple[dict, int]:
    now = harness.now()
    py_bg_disabled = os.environ.get("AGENT_HUB_DISABLE_PY_BG_WORKERS", "").strip().lower() in {"1", "true", "yes"}
    payload = {
        "ok": False,
        "ready": False,
        "status": "not_ready",
        "service": "agent-hub",
        "time": now,
        "diagnostics_at": now,
        "live_streams": live_stream_count(),
        "stream_cap": 64,
        "database_ready": False,
        "queue_dispatcher_ready": False,
    }
    release = release_identity()
    if release:
        payload["release"] = release
    payload["database_checked_at"] = now
    try:
        diagnostics = conversations.health()
        payload.update(diagnostics)
        payload["database_ready"] = True
        payload["queue_dispatcher_ready"] = bool(diagnostics.get("queue_dispatcher_alive"))
        payload["queue_dispatcher_checked_at"] = now
    except Exception as error:
        payload["health_error"] = harness.redact(str(error))
    ready = payload["database_ready"] and (py_bg_disabled or payload["queue_dispatcher_ready"])
    payload.update(ok=ready, ready=ready, status="ready" if ready else "not_ready")
    return payload, 200 if ready else 503

# The Management Hub is a separate loopback service fronted by its own Tailscale Serve port.
# The Hub only starts it and links to it; it never proxies it, so the Management Hub keeps its
# own origin and its absolute asset/API paths keep working.
MANAGEMENT_HOST = os.environ.get("AGENT_HUB_MANAGEMENT_HOST", "127.0.0.1")
MANAGEMENT_PORT = int(os.environ.get("AGENT_HUB_MANAGEMENT_PORT", "18420"))
MANAGEMENT_PUBLIC_PORT = int(os.environ.get("AGENT_HUB_MANAGEMENT_PUBLIC_PORT", "8444"))
MANAGEMENT_LAUNCHER = Path(os.environ.get("AGENT_HUB_MANAGEMENT_LAUNCHER", str(Path.home() / ".local" / "bin" / "run")))
MANAGEMENT_START_TIMEOUT = float(os.environ.get("AGENT_HUB_MANAGEMENT_START_TIMEOUT", "6"))
MANAGEMENT_TRAY_URL = os.environ.get("AGENT_HUB_MANAGEMENT_TRAY_URL", "")
_management_lock = threading.Lock()


def payload_for_task(task: dict) -> dict:
    return {key: value for key, value in task.items() if key != "prompt"} | {"prompt": task.get("prompt", "")}


def task_title(prompt: object) -> str:
    text = " ".join(str(prompt or "").split())
    return text[:86] + ("…" if len(text) > 86 else "")


def payload_for_task_list(task: dict) -> dict:
    return {
        key: task.get(key)
        for key in (
            "id",
            "project_id",
            "agent",
            "created_at",
            "started_at",
            "finished_at",
            "status",
            "read_only",
            "archived_at",
        )
    } | {"title": task_title(task.get("prompt"))}


def attachment_project_path(project_id: object) -> Path:
    """Resolve a registered project to its working tree, for attachment storage."""
    if not isinstance(project_id, str) or not project_id.strip():
        raise ValueError("A project is required to store an image")
    project = harness.get_project(project_id.strip())
    path = Path(str(project.get("path") or ""))
    if not path.is_dir():
        raise ValueError("The project directory is unavailable")
    return path


def event_name(event: dict) -> str:
    stream = event.get("stream")
    text = str(event.get("text") or "")
    if stream == "input":
        return "input"
    if stream == "system":
        lowered = text.lower()
        if "error" in lowered or "failed" in lowered or "disappeared" in lowered:
            return "error"
        if "process exited" in lowered:
            return "completion"
        return "status"
    try:
        native = json.loads(text)
    except (TypeError, json.JSONDecodeError):
        return "output"
    if native.get("type") in {"item.started", "item.completed"}:
        item_type = (native.get("item") or {}).get("type")
        if item_type in {"command_execution", "file_change", "mcp_tool_call", "web_search"}:
            return "action"
        if item_type == "agent_message":
            return "output"
    if native.get("type") in {"thread.started", "turn.started", "turn.completed"}:
        return "status"
    if native.get("event") == "step_update":
        step = native.get("step_update") if isinstance(native.get("step_update"), dict) else {}
        return "action" if step.get("step_type") == "tool" else "status"
    if native.get("event") == "result":
        result = native.get("result") if isinstance(native.get("result"), dict) else {}
        status = str(result.get("status") or "").upper()
        return "output" if status in {"", "SUCCESS", "COMPLETED", "OK"} else "error"
    if native.get("type") == "event":
        inner = native.get("event") if isinstance(native.get("event"), dict) else {}
        return "action" if str(inner.get("type") or "").startswith("tool_") else "status"
    if native.get("subtype") == "error" or native.get("error"):
        return "error"
    return "output"


def management_listening(host: str = MANAGEMENT_HOST, port: int = MANAGEMENT_PORT, timeout: float = 0.5) -> bool:
    """True when the Management Hub accepts connections. A live PID file is not enough proof:
    a recycled PID would otherwise report a dead service as running."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def management_public_url(host_header: str) -> str:
    """Where the browser must be sent. The Management Hub binds loopback only, so a request that
    arrived over the tailnet goes to the Serve HTTPS port, while a loopback caller (SSH tunnel)
    talks to the bind address directly."""
    host = (host_header or "").split(",")[0].strip()
    if host.startswith("["):
        host = host.split("]", 1)[0].lstrip("[")
    elif ":" in host:
        host = host.split(":", 1)[0]
    if host in {"", "127.0.0.1", "localhost", "::1"}:
        return MANAGEMENT_TRAY_URL or f"http://{MANAGEMENT_HOST}:{MANAGEMENT_PORT}/"
    return f"https://{host}:{MANAGEMENT_PUBLIC_PORT}/"


def start_management() -> None:
    if not MANAGEMENT_LAUNCHER.exists():
        raise RuntimeError(f"Management Hub launcher not found: {MANAGEMENT_LAUNCHER}")
    subprocess.Popen(
        [str(MANAGEMENT_LAUNCHER), "management", "start"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )


def ensure_management(host_header: str) -> dict:
    """Start the Management Hub if it is down, then report where to send the browser. Serialized
    so two tabs tapping the button cannot race two launchers past the "already running" check."""
    with _management_lock:
        started = False
        if not management_listening():
            logger.info("Management Hub is not listening on %s:%s; starting it", MANAGEMENT_HOST, MANAGEMENT_PORT)
            start_management()
            started = True
            deadline = time.monotonic() + MANAGEMENT_START_TIMEOUT
            while time.monotonic() < deadline and not management_listening():
                time.sleep(0.2)
            if not management_listening():
                raise RuntimeError(
                    "Management Hub did not start; see ~/.local/state/management-hub/management-hub.log"
                )
        return {"running": True, "started": started, "url": management_public_url(host_header)}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    rbufsize = 0  # WebSocket upgrades consume the socket after HTTP headers.

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(60)

    def handle_one_request(self) -> None:
        self.raw_requestline = b""
        super().handle_one_request()

    def log_error(self, format: str, *args: object) -> None:
        if (format == "Request timed out: %r" and not getattr(self, "raw_requestline", b"")
                and args and isinstance(args[0], TimeoutError)):
            logger.debug(format, *args)
            return
        super().log_error(format, *args)

    def log_message(self, format: str, *args: object) -> None:
        # Keep access logs short. Agent output belongs in task history.
        logger.info(format % args)

    def send_security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; connect-src 'self'; img-src 'self' data:")

    def send_not_modified(self, etag: str, *, cache_control: str = "no-store") -> None:
        self.send_response(304)
        self.send_header("ETag", etag)
        self.send_header("Cache-Control", cache_control)
        self.send_security_headers()
        self.end_headers()

    def send_bytes(
        self,
        body: bytes,
        content_type: str,
        status: int = 200,
        cache_key: object = None,
        *,
        cache_control: str = "no-store",
        extra_headers: dict[str, str] | None = None,
        precompressed: bytes | None = None,
    ) -> None:
        encoding = None
        if (len(body) >= COMPRESS_MIN_BYTES and is_compressible(content_type)
                and "gzip" in (self.headers.get("Accept-Encoding") or "").lower()):
            packed = precompressed if precompressed is not None else None
            if precompressed is None and cache_key is not None:
                with _compressed_lock:
                    hit = _compressed_cache.get(cache_key)
                if hit is not None and hit[0] == len(body):
                    packed = hit[1]
            if packed is None and precompressed is None:
                try:
                    packed = gzip.compress(body, compresslevel=6, mtime=0)
                except (OSError, ValueError):
                    packed = None
                if packed is not None and cache_key is not None:
                    with _compressed_lock:
                        if len(_compressed_cache) > 32:
                            _compressed_cache.clear()
                        _compressed_cache[cache_key] = (len(body), packed)
            if packed and len(packed) < len(body):
                body = packed
                encoding = "gzip"
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        if encoding:
            self.send_header("Content-Encoding", encoding)
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache_control)
        for name, value in (extra_headers or {}).items():
            self.send_header(name, value)
        self.send_security_headers()
        self.end_headers()
        self.wfile.write(body)

    def send_json(
        self,
        value: object,
        status: int = 200,
        *,
        etag: str | None = None,
        cache_control: str = "no-store",
    ) -> None:
        # Escapes preserve unusual Git filenames, including surrogateescaped bytes.
        body = json.dumps(value, ensure_ascii=True).encode("utf-8")
        if etag and self._etag_matches(self.headers.get("If-None-Match", ""), etag):
            self.send_not_modified(etag, cache_control=cache_control)
            return
        headers = {"ETag": etag} if etag else None
        self.send_bytes(
            body,
            "application/json; charset=utf-8",
            status,
            cache_control=cache_control,
            extra_headers=headers,
        )

    @staticmethod
    def _etag_matches(header: str, etag: str) -> bool:
        expected = etag.removeprefix("W/")
        return any(
            token.strip() == "*" or token.strip().removeprefix("W/") == expected
            for token in header.split(",")
        )

    def request_is_trusted(self) -> bool:
        try:
            if len(self.headers.get_all('Host', [])) != 1 or len(self.headers.get_all('Origin', [])) > 1:
                return False
            host = _request_hostname(self.headers.get("Host", ""))
            if not host or host not in ALLOWED_HOSTS:
                return False
            # Static app files contain no session data. PWA/service-worker shell
            # fetches need not carry the same metadata as browser navigation.
            if self.command == 'GET' and urlparse(self.path).path in STATIC:
                return True
            origin = self.headers.get("Origin")
            if not origin:
                return self.headers.get('Sec-Fetch-Site') != 'cross-site'
            parsed_origin = canonical_origin(origin)
            return parsed_origin in configured_origins() | _loopback_origins(self.server.server_address)
        except (AttributeError, TypeError, ValueError):
            return False

    def reject_untrusted(self) -> bool:
        if self.request_is_trusted():
            return False
        self.close_connection = True
        logger.warning(
            "Rejected untrusted request: %s %s (Host=%r, Origin=%r)",
            self.command,
            self.path,
            self.headers.get("Host"),
            self.headers.get("Origin"),
        )
        self.send_json({"error": "Untrusted host or origin"}, 403)
        return True

    def _parse_perf_days(self, query: dict[str, list[str]]) -> int | None:
        raw_days = (query.get("days", ["7"])[0] or "7").strip().lower()
        if raw_days in {"all", "0", "none"}:
            return None
        try:
            days = int(raw_days)
        except ValueError as error:
            raise ValueError("days must be an integer or 'all'") from error
        if days < 1 or days > 365:
            raise ValueError("days must be between 1 and 365")
        return days

    def _parse_perf_int(self, query: dict[str, list[str]], key: str, default: int) -> int:
        raw = (query.get(key, [str(default)])[0] or str(default)).strip()
        try:
            return int(raw)
        except ValueError as error:
            raise ValueError(f"{key} must be an integer") from error

    def do_GET(self) -> None:
        if self.reject_untrusted():
            return
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            if path in STATIC:
                file_path, content_type = STATIC[path]
                try:
                    stat = file_path.stat()
                    cache_key = (str(file_path), stat.st_mtime_ns, stat.st_size)
                except OSError:
                    cache_key = None
                self.send_bytes(file_path.read_bytes(), content_type, cache_key=cache_key)
                return
            if path.startswith("/api/uploads/"):
                parts = [part for part in path.split("/") if part]
                if len(parts) != 4:
                    self.send_json({"error": "Not found"}, 404)
                    return
                project_path = attachment_project_path(parts[2])
                image_path = uploads.resolve(project_path, parts[3])
                if image_path is None:
                    self.send_json({"error": "Image not found"}, 404)
                    return
                # The file is served from the project's own upload directory and
                # only ever as an image type, so a stored file cannot be
                # reflected back as script or markup.
                self.send_bytes(image_path.read_bytes(), uploads.mime_for(image_path.name))
                return
            if path == "/api/health":
                payload, status = health_payload()
                self.send_json(payload, status)
                return
            if path == "/api/health/ready":
                payload, status = health_payload()
                self.send_json(payload, status)
                return
            if path == "/api/health/live":
                self.send_json({"ok": True, "status": "live", "service": "agent-hub", "time": harness.now()})
                return
            if path == "/api/push/vapid-public-key":
                self.send_json({"publicKey": push_notifications.public_vapid_key()})
                return
            if path == "/api/models":
                self.send_json(conversations.model_options())
                return
            if path == "/api/usage":
                refresh = parse_qs(parsed.query).get("refresh", ["0"])[0].lower() in {"1", "true", "yes"}
                self.send_json(usage.snapshot(refresh=refresh))
                return
            if path == "/api/performance":
                query = parse_qs(parsed.query)
                days = self._parse_perf_days(query)
                limit = self._parse_perf_int(query, "limit", 10)
                refresh = (query.get("refresh", ["0"])[0] or "0").lower() in {"1", "true", "yes"}
                rebuild = (query.get("rebuild", ["0"])[0] or "0").lower() in {"1", "true", "yes"}
                include_turns = (query.get("include_turns", ["0"])[0] or "0").lower() in {"1", "true", "yes"}
                force_sync = (query.get("force_sync", ["0"])[0] or "0").lower() in {"1", "true", "yes"}
                self.send_json(
                    performance.snapshot(
                        days=days,
                        agent=query.get("agent", [None])[0],
                        model=query.get("model", [None])[0],
                        project_id=query.get("project_id", [None])[0],
                        source=query.get("source", [None])[0],
                        status=query.get("status", [None])[0],
                        sort=query.get("sort", ["recent"])[0] or "recent",
                        include_turns=include_turns,
                        refresh=refresh,
                        force_sync=force_sync,
                        rebuild=rebuild,
                        limit=limit,
                    )
                )
                return
            if path == "/api/performance/tasks":
                query = parse_qs(parsed.query)
                days = self._parse_perf_days(query)
                limit = self._parse_perf_int(query, "limit", 25)
                offset = self._parse_perf_int(query, "offset", 0)
                refresh = (query.get("refresh", ["0"])[0] or "0").lower() in {"1", "true", "yes"}
                include_turns = (query.get("include_turns", ["0"])[0] or "0").lower() in {"1", "true", "yes"}
                self.send_json(
                    performance.list_tasks(
                        days=days,
                        agent=query.get("agent", [None])[0],
                        model=query.get("model", [None])[0],
                        project_id=query.get("project_id", [None])[0],
                        source=query.get("source", [None])[0],
                        status=query.get("status", [None])[0],
                        q=query.get("q", [None])[0],
                        sort=query.get("sort", ["recent"])[0] or "recent",
                        limit=limit,
                        offset=offset,
                        include_turns=include_turns,
                        refresh=refresh,
                    )
                )
                return
            if path.startswith("/api/performance/tasks/"):
                raw_id = path[len("/api/performance/tasks/"):]
                task_id = unquote(raw_id).strip()
                if not task_id or "/" in task_id:
                    self.send_json({"error": "Task not found"}, 404)
                    return
                query = parse_qs(parsed.query)
                refresh = (query.get("refresh", ["0"])[0] or "0").lower() in {"1", "true", "yes"}
                detail = performance.task_detail(task_id, refresh=refresh)
                if detail is None:
                    self.send_json({"error": "Task not found"}, 404)
                    return
                self.send_json(detail)
                return
            if path == "/api/management":
                self.send_json(
                    {
                        "running": management_listening(),
                        "started": False,
                        "url": management_public_url(self.headers.get("Host", "")),
                    }
                )
                return
            if path == "/api/transcribe/config":
                self.send_json(
                    {
                        "configured": bool(groq_adapter.get_api_key()),
                        "model": groq_adapter.DEFAULT_MODEL,
                    }
                )
                return
            if path == "/api/overview":
                tasks = harness.list_tasks()
                counts = {"running": 0, "waiting": 0, "finished": 0, "stopped": 0, "failed": 0}
                for task in tasks:
                    if task["status"] == "running":
                        counts["running"] += 1
                    elif task["status"] in {"queued", "waiting"}:
                        counts["waiting"] += 1
                    elif task["status"] in {"finished", "archived"}:
                        counts["finished"] += 1
                    elif task["status"] == "stopped":
                        counts["stopped"] += 1
                    elif task["status"] == "failed":
                        counts["failed"] += 1
                self.send_json(
                    {
                        "counts": counts,
                        "projects": [
                            {key: project.get(key) for key in ("id", "name", "default_branch")}
                            for project in harness.list_projects()
                        ],
                        "tasks": [payload_for_task_list(task) for task in tasks],
                    }
                )
                return
            if path == "/api/projects":
                query = parse_qs(parsed.query)
                refresh = (query.get("refresh", ["0"])[0] or "0").lower() in {"1", "true", "yes"}
                projects = conversations.cached_projects_list(refresh=refresh)
                conversations.attach_project_branch_prefs(projects)
                self.send_json(projects)
                return
            project_parts = [part for part in path.split('/') if part]
            if len(project_parts) == 4 and project_parts[:2] == ['api', 'projects'] and project_parts[3] in {'icon', 'logo'}:
                project_id = project_parts[2]
                try:
                    project = harness.get_project(project_id)
                except Exception:
                    project = None
                if not project or not project.get('path'):
                    self.send_json({'error': 'Project not found'}, 404)
                    return
                icon_path = conversations.resolve_project_icon(project['path'])
                if not icon_path or not icon_path.is_file():
                    self.send_json({'error': 'No icon found for project'}, 404)
                    return
                root_path = Path(project['path']).resolve()
                resolved_icon = icon_path.resolve()
                if not resolved_icon.is_relative_to(root_path):
                    self.send_json({'error': 'Access denied'}, 403)
                    return
                ext = resolved_icon.suffix.lower()
                mime = IMAGE_MIME_TYPES.get(ext, 'application/octet-stream')
                try:
                    data = resolved_icon.read_bytes()
                except OSError as error:
                    self.send_json({'error': f'Failed to read icon: {error}'}, 500)
                    return
                mtime = resolved_icon.stat().st_mtime
                etag = f'"{int(mtime)}-{len(data)}"'
                if self.headers.get('If-None-Match') == etag:
                    self.send_response(304)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header('Content-Type', mime)
                self.send_header('Content-Length', str(len(data)))
                self.send_header('ETag', etag)
                self.send_header('Cache-Control', 'public, max-age=300')
                self.send_header('X-Content-Type-Options', 'nosniff')
                self.end_headers()
                self.wfile.write(data)
                return
            if path == "/api/logs":
                query = parse_qs(parsed.query)
                level = query.get("level", ["all"])[0]
                limit = min(500, max(1, int(query.get("limit", ["100"])[0])))
                self.send_json({
                    "ok": True,
                    "level": level,
                    "log_file": str(hub_logger.LOG_FILE),
                    "error_log_file": str(hub_logger.ERROR_LOG_FILE),
                    "lines": hub_logger.get_recent_logs(level, limit),
                })
                return
            if path == '/api/conversations':
                query = parse_qs(parsed.query) if parsed.query else {}
                limit = query.get('limit', [None])[0]
                since = query.get('since', [None])[0]
                archived = query.get('archived', [None])[0]
                if limit is None and since is None and archived is None:
                    etag, encoded, gzipped = conversations.listing_snapshot_wire()
                else:
                    etag, encoded, gzipped = conversations.listing_snapshot_wire(
                        limit=limit,
                        since=since,
                        archived=archived,
                    )
                if etag and self._etag_matches(self.headers.get("If-None-Match", ""), etag):
                    self.send_not_modified(etag, cache_control="private, no-cache")
                    return
                self.send_bytes(
                    encoded,
                    "application/json; charset=utf-8",
                    cache_control="private, no-cache",
                    extra_headers={"ETag": etag} if etag else None,
                    precompressed=gzipped,
                )
                return
            conversation_parts = [part for part in path.split('/') if part]
            if len(conversation_parts) == 3 and conversation_parts[:2] == ['api', 'conversations'] and conversation_parts[2] == 'search':
                query = parse_qs(parsed.query)
                limit = int(query.get('limit', ['20'])[0])
                self.send_json(conversations.search(
                    query.get('q', [''])[0],
                    query.get('projectId', [None])[0],
                    limit,
                ))
                return
            if len(conversation_parts) == 5 and conversation_parts[:2] == ['api', 'conversations'] and conversation_parts[3:] == ['terminal', 'ws']:
                terminal_bridge.serve(self, conversation_parts[2])
                return
            if len(conversation_parts) in {4, 5} and conversation_parts[:2] == ['api', 'conversations'] and conversation_parts[3] == 'git':
                task = harness.get_task(conversation_parts[2])
                if len(conversation_parts) == 4:
                    self.send_json(git_view.status(task))
                elif conversation_parts[4] == 'diff':
                    query = parse_qs(parsed.query, errors='surrogateescape')
                    staged = query.get('staged', ['0'])[0]
                    if staged not in {'0', '1'}:
                        raise ValueError('staged must be 0 or 1')
                    self.send_json(git_view.diff(task, query.get('path', [''])[0], staged == '1'))
                else:
                    self.send_json({'error': 'Not found'}, 404)
                return
            if len(conversation_parts) == 5 and conversation_parts[:2] == ['api', 'conversations'] and conversation_parts[3:] == ['dev', 'logs']:
                task_id = conversation_parts[2]
                query = parse_qs(parsed.query)
                after = int(query['after'][0]) if 'after' in query else 0
                self.send_json(harness.dev_logs(task_id, after))
                return
            if len(conversation_parts) in {4, 5} and conversation_parts[:2] == ['api', 'conversations'] and conversation_parts[3] == 'subagents':
                task_id = unquote(conversation_parts[2])
                if len(conversation_parts) == 4:
                    self.send_json(conversations.subagents_overview(task_id))
                else:
                    self.send_json(conversations.subagent_thread(task_id, unquote(conversation_parts[4])))
                return
            if len(conversation_parts) == 4 and conversation_parts[:2] == ['api', 'conversations'] and conversation_parts[3] == 'file':
                task_id = unquote(conversation_parts[2])
                query = parse_qs(parsed.query)
                self.send_json(file_viewer.read_file(
                    query.get('path', [''])[0],
                    task_id=task_id,
                    project_id=query.get('projectId', [None])[0],
                ))
                return
            if path == '/api/files':
                query = parse_qs(parsed.query)
                self.send_json(file_viewer.read_file(
                    query.get('path', [''])[0],
                    task_id=query.get('taskId', [None])[0],
                    project_id=query.get('projectId', [None])[0],
                ))
                return
            if len(conversation_parts) in {3, 4} and conversation_parts[:2] == ['api', 'conversations']:
                task_id = conversation_parts[2]
                if len(conversation_parts) == 3:
                    self.send_json(conversations.get(task_id))
                    return
                if conversation_parts[3] == 'messages':
                    query = parse_qs(parsed.query)
                    before = int(query['before'][0]) if 'before' in query else None
                    after = int(query['after'][0]) if 'after' in query else None
                    if before is not None and after is not None:
                        raise ValueError('Choose before or after, not both')
                    self.send_json(conversations.messages(task_id, before, after))
                    return
                if conversation_parts[3] == 'terminal':
                    self.send_json(conversations.terminal_view(conversations.get(task_id)))
                    return
                if conversation_parts[3] == 'events':
                    after, dev_after = self.stream_cursors(parsed)
                    self.send_conversation_stream(task_id, after, dev_after)
                    return
            if path == "/api/events":
                self.send_event_stream(None, self.event_cursor(parsed))
                return
            if path == "/api/tasks":
                self.send_json(harness.list_tasks())
                return
            parts = [part for part in path.split("/") if part]
            if path == "/api/agent-spawn":
                query = parse_qs(parsed.query)
                self.send_json(conversations.spawn_list(
                    query.get("session", [None])[0], query.get("taskId", [None])[0]))
                return
            if len(parts) == 3 and parts[:2] == ["api", "agent-spawn"]:
                query = parse_qs(parsed.query)
                self.send_json(conversations.spawn_status(
                    query.get("session", [None])[0], query.get("taskId", [None])[0], parts[2]))
                return
            if len(parts) == 3 and parts[0] == "api" and parts[1] == "tasks" and parts[2]:
                self.send_json(payload_for_task(harness.get_task(parts[2])))
                return
            if len(parts) == 4 and parts[:3] == ["api", "tasks", parts[2]] and parts[3] == "history":
                self.send_json(harness.history(parts[2]))
                return
            if len(parts) == 4 and parts[:2] == ["api", "tasks"] and parts[3] == "events":
                self.send_event_stream(parts[2], self.event_cursor(parsed))
                return
            if len(parts) >= 3 and parts[0] == "api" and parts[1] == "projects":
                project_id = unquote(parts[2])
                if len(parts) == 4 and parts[3] == "branches":
                    self.send_json(conversations.project_branches(project_id))
                    return
                if len(parts) == 4 and parts[3] == "radar":
                    self.send_json(harness.project_radar_data(project_id))
                    return
                if len(parts) == 4 and parts[3] == "memories":
                    query = parse_qs(parsed.query)
                    category = query.get("category", [None])[0]
                    self.send_json(harness.list_project_memories(project_id, category=category))
                    return
                if len(parts) == 4 and parts[3] == "claims":
                    self.send_json(harness.get_active_claims(project_id))
                    return
            if len(parts) == 4 and parts[:2] == ["api", "tasks"] and parts[3] == "claims":
                self.send_json(harness.get_task_claims(parts[2]))
                return
            if len(parts) == 3 and parts[:2] == ["api", "agent-prompts"]:
                # The Hub question mod polls this: 'answered' carries the choice that
                # resolves its waiting tool call, 'unknown' means no such question.
                state = hub_prompts.state(parts[2])
                payload = {"state": state}
                if state == "answered":
                    payload["answers"] = hub_prompts.answers(parts[2]) or []
                self.send_json(payload)
                return
            logger.warning("Route not found: GET %s", path)
            self.send_json({"error": "Not found"}, 404)
        except (BrokenPipeError, ConnectionResetError, TimeoutError) as error:
            logger.warning("Connection reset or timeout in GET %s: %s", path, error)
            self.close_connection = True
        except push_notifications.PushUnavailable as error:
            self.send_json({"error": str(error)}, 503)
        except file_viewer.FileViewerError as error:
            logger.warning("File viewer error in GET %s: %s", path, error)
            self.send_json({"error": harness.redact(error.message), **error.extra}, error.status)
        except Exception as error:
            if isinstance(error, (ValueError, KeyError, UnicodeError)):
                logger.warning("Invalid request in GET %s: %s", path, error)
            else:
                logger.error("Unhandled error in GET %s: %s", path, error, exc_info=True)
            self.send_json(
                {"error": harness.redact(str(error))} if isinstance(error, (ValueError, KeyError, UnicodeError))
                else {"error": "Internal server error"},
                400 if isinstance(error, (ValueError, KeyError, UnicodeError)) else 500,
            )

    def send_sse_event(self, name: str, value: object, event_id: object = None) -> None:
        lines = []
        if event_id is not None:
            lines.append(f"id: {event_id}")
        lines.append(f"event: {name}")
        data = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        lines.extend(f"data: {line}" for line in data.splitlines() or [""])
        self.wfile.write(("\n".join(lines) + "\n\n").encode("utf-8"))
        self.wfile.flush()

    def send_conversation_stream(self, task_id: str, after: int, dev_after: int = 0) -> None:
        global _streams_open
        if not STREAMS.acquire(blocking=False):
            logger.warning("Conversation stream limit reached; refusing a stream for %s", task_id)
            self.close_connection = True
            self.send_json({'error': 'Too many live conversation streams; close an unused tab and retry'}, 503)
            return
        with _streams_lock:
            _streams_open += 1
        try:
            self._stream_conversation(task_id, after, dev_after)
        finally:
            with _streams_lock:
                _streams_open -= 1
            STREAMS.release()

    def _stream_conversation(self, task_id: str, after: int, dev_after: int = 0) -> None:
        conversation = conversations.get(task_id)
        dev = conversation.get('dev') or {}
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
        self.send_header('Cache-Control', 'no-cache, no-transform')
        self.send_header('Connection', 'keep-alive')
        self.send_header('X-Accel-Buffering', 'no')
        self.end_headers()
        previous = None
        previous_dev = None
        heartbeat = 0.0
        try:
            while True:
                # Record the version before reading: a notify that lands between here and the
                # wait below is seen by the wait, so it cannot be lost.
                watcher = hub_notify.snapshot(task_id)
                page = conversations.messages(task_id, after=after)
                # messages() already synced this tick; a second native pass would double the work.
                task = conversations.get(task_id, sync=False)
                dev = task.get('dev') or {}
                dev_events = harness.dev_events_since(dev['id'], dev_after, 100) if dev.get('supported') and dev.get('id') else []
                if dev_events:
                    dev_after = int(dev_events[-1]['id'])
                queue_signature = tuple((item.get('request_id'), item.get('queue_status')) for item in task.get('queued_messages', []))
                prompt = task.get('pending_prompt') or {}
                prompt_signature = (prompt.get('id'), prompt.get('kind'), bool(prompt.get('hosted')), prompt.get('reason'))
                subagent_signature = tuple(
                    (s.get('id'), s.get('status'), s.get('activity_status'), s.get('message_count'), s.get('tool_count'), s.get('summary'), s.get('updated_at'))
                    for s in (task.get('subagents') or [])
                    if isinstance(s, dict)
                )
                swarm_obj = task.get('swarm') or {}
                swarm_signature = (swarm_obj.get('title'), swarm_obj.get('board_count'), swarm_obj.get('updated_at'))
                signature = tuple(task.get(key) for key in ('status', 'activity_status', 'terminal_live', 'terminal_verified', 'title', 'archived_at', 'error', 'error_signature', 'error_resolved', 'project_id', 'queued_count', 'queue_error', 'model', 'reasoning_effort', 'service_tier', 'can_send', 'checkpoint_at', 'checkpoint_source', 'summary', 'attention_reason', 'agent_done_at', 'last_turn_settings', 'pending_settings', 'settings_error', 'completion_stamp', 'review_required', 'reviewed_completion_stamp')) + (queue_signature, prompt_signature, subagent_signature, swarm_signature)
                dev_signature = (dev.get('status'), dev.get('running'), dev.get('preview_url'), dev.get('error'), dev.get('cursor'))
                changed = page['cursor'] != after or signature != previous or dev_events or dev_signature != previous_dev
                if changed or time.monotonic() - heartbeat >= 10:
                    after = page['cursor']
                    self.send_sse_event(
                        'update',
                        {'conversation': task, 'messages': page['messages'], 'cursor': after, 'dev_logs': dev_events, 'dev_cursor': dev_after},
                        f'{after}:{dev_after}',
                    )
                    previous = signature
                    previous_dev = dev_signature
                    heartbeat = time.monotonic()
                if page['has_more']:
                    continue
                active = task.get('status') in {'running', 'queued', 'waiting'} or task.get('terminal_live')
                hub_notify.wait(task_id, watcher, ACTIVE_STREAM_POLL if active else IDLE_STREAM_POLL)
        except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
            return
        except Exception as error:
            logger.error("Conversation stream failure for %s: %s", task_id, error, exc_info=True)
            try:
                self.send_sse_event('stream-error', {'error': harness.redact(str(error))})
            except OSError:
                pass
        finally:
            self.close_connection = True

    @staticmethod
    def _cursor_value(value):
        try:
            return max(0, int(value))
        except (TypeError, ValueError):
            return None

    def stream_cursors(self, parsed):
        """Resume both cursors from the query string, falling back to Last-Event-ID.

        The explicit ?after=/?devAfter= are the client's *processed* positions, so they win.
        Last-Event-ID only fills in when the client did not send them; preferring it would
        resume past an event the client received but never managed to render.
        """
        query = parse_qs(parsed.query)
        last_after, _, last_dev = (self.headers.get("Last-Event-ID") or "").partition(":")
        after = self._cursor_value(query.get("after", [None])[0])
        if after is None:
            after = self._cursor_value(last_after)
        dev_after = self._cursor_value(query.get("devAfter", [None])[0])
        if dev_after is None:
            dev_after = self._cursor_value(last_dev)
        return after or 0, dev_after or 0

    def event_cursor(self, parsed) -> int:
        query = parse_qs(parsed.query)
        after = self._cursor_value(query.get("after", [None])[0])
        if after is None:
            after = self._cursor_value(self.headers.get("Last-Event-ID"))
        return after or 0

    def dev_event_cursor(self, parsed) -> int:
        query = parse_qs(parsed.query)
        dev_after = self._cursor_value(query.get("devAfter", [None])[0])
        if dev_after is None:
            _, _, last_dev = (self.headers.get("Last-Event-ID") or "").partition(":")
            dev_after = self._cursor_value(last_dev)
        return dev_after or 0

    def send_event_stream(self, task_id: str | None, after: int) -> None:
        if task_id:
            harness.get_task(task_id)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "default-src 'self'; connect-src 'self'")
        self.end_headers()
        cursor = after
        heartbeat_at = time.monotonic() + 10
        try:
            self.wfile.write(b": connected\n\n")
            self.wfile.flush()
            while True:
                events = harness.events_since(task_id, cursor, 100) if task_id else harness.events_since_all(cursor, 100)
                if events:
                    for event in events:
                        event_task_id = task_id or event["task_id"]
                        task = payload_for_task_list(harness.get_task(event_task_id))
                        self.send_sse_event(
                            event_name(event),
                            {"event": event, "task": task},
                            int(event["id"]),
                        )
                        cursor = int(event["id"])
                    heartbeat_at = time.monotonic() + 10
                if time.monotonic() >= heartbeat_at:
                    self.wfile.write(b": heartbeat\n\n")
                    self.wfile.flush()
                    heartbeat_at = time.monotonic() + 10
                # ponytail: short SQLite cursor poll; workers are separate processes, add IPC only if this is measured as a bottleneck.
                time.sleep(0.1)
        except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
            return

    def do_POST(self) -> None:
        if self.reject_untrusted():
            return
        path = urlparse(self.path).path
        if self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json":
            self.close_connection = True
            logger.warning("POST %s invalid Content-Type: %r", path, self.headers.get("Content-Type"))
            self.send_json({"error": "JSON requests required"}, 415)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if self.headers.get('Transfer-Encoding') or len(self.headers.get_all('Content-Length', [])) > 1:
                self.close_connection = True
                logger.warning(
                    "POST %s ambiguous framing: Transfer-Encoding=%r Content-Length=%r",
                    path, self.headers.get('Transfer-Encoding'), self.headers.get_all('Content-Length'),
                )
                self.send_json({'error': 'Ambiguous request framing'}, 400)
                return
            max_length = 256 * 1024
            post_parts = [part for part in path.split('/') if part]
            if path == "/api/transcribe":
                max_length = 25 * 1024 * 1024
            elif path == "/api/uploads":
                # base64 inflates an 8 MB image to about 11 MB on the wire.
                max_length = 12 * 1024 * 1024
            elif path == "/api/files" or (len(post_parts) == 4 and post_parts[:2] == ['api', 'conversations'] and post_parts[3] == 'file'):
                max_length = 2 * 1024 * 1024
            if length < 0 or length > max_length:
                self.close_connection = True
                logger.warning("POST %s body too large: %s bytes", path, length)
                self.send_json({"error": "Request too large"}, 413)
                return
            body = bytearray()
            while len(body) < length:
                chunk = self.rfile.read(length - len(body))
                if not chunk:
                    self.close_connection = True
                    raise ValueError('Incomplete request body')
                body.extend(chunk)
            body = bytes(body) if length else b"{}"
            data = json.loads(body.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError('JSON object required')
            if path == "/api/push/subscriptions":
                push_notifications.subscribe(data)
                self.send_json({"ok": True}, 201)
                return
            if path == "/api/transcribe/config":
                key = data.get("api_key", "").strip()
                if data.get("clear"):
                    groq_adapter.clear_api_key()
                elif key:
                    groq_adapter.save_api_key(key)
                self.send_json(
                    {
                        "ok": True,
                        "configured": bool(groq_adapter.get_api_key()),
                        "model": groq_adapter.DEFAULT_MODEL,
                    }
                )
                return
            if path == "/api/transcribe":
                raw_audio_b64 = data.get("audio", "")
                if not raw_audio_b64:
                    raise ValueError("Audio data required for transcription")
                if "," in raw_audio_b64:
                    raw_audio_b64 = raw_audio_b64.split(",", 1)[1]
                try:
                    audio_bytes = base64.b64decode(raw_audio_b64)
                except Exception as exc:
                    raise ValueError(f"Invalid base64 audio data: {exc}") from exc
                mime_type = data.get("mime_type", "audio/webm")
                client_key = (data.get("groq_api_key") or self.headers.get("X-Groq-Api-Key") or "").strip() or None
                model = data.get("model") or "whisper-large-v3-turbo"
                prompt = data.get("prompt")
                language = data.get("language")
                text = groq_adapter.transcribe(
                    audio_bytes=audio_bytes,
                    mime_type=mime_type,
                    api_key=client_key,
                    model=model,
                    prompt=prompt,
                    language=language,
                )
                self.send_json({"text": text, "model": groq_adapter.normalize_model(model)})
                return
            if path == "/api/uploads":
                raw_image_b64 = data.get("data", "")
                if not isinstance(raw_image_b64, str) or not raw_image_b64:
                    raise ValueError("Image data required")
                if "," in raw_image_b64:
                    raw_image_b64 = raw_image_b64.split(",", 1)[1]
                try:
                    image_bytes = base64.b64decode(raw_image_b64)
                except Exception as exc:
                    raise ValueError(f"Invalid base64 image data: {exc}") from exc
                project_path = attachment_project_path(data.get("projectId"))
                stored = uploads.store(
                    project_path,
                    str(data.get("projectId")),
                    str(data.get("name") or "image"),
                    image_bytes,
                )
                logger.info("Stored image attachment %s (%s bytes)", stored["name"], stored["bytes"])
                self.send_json(stored, 201)
                return
            if path == "/api/vision":
                # A description is best effort by design: the client already holds
                # the stored path, so a model that is down costs the agent the
                # description, not the attachment.
                project_path = attachment_project_path(data.get("projectId"))
                image_path = uploads.resolve(project_path, Path(str(data.get("path") or "")).name)
                if image_path is None:
                    raise ValueError("The stored image could not be found")
                result = vision.describe_image(image_path)
                self.send_json(result)
                return
            if path == "/api/management/ensure":
                try:
                    self.send_json(ensure_management(self.headers.get("Host", "")))
                except RuntimeError as error:
                    logger.error("Management Hub start failed: %s", error)
                    self.send_json({"error": harness.redact(str(error))}, 502)
                return
            if path == "/api/agent-prompts":
                task, prompt = conversations.create_hub_prompt(
                    data.get("session"), data.get("questions"), data.get("callId") or "",
                    data.get("taskId") or None)
                self.send_json({"id": prompt["id"], "taskId": task["id"], "questions": prompt["questions"]}, 201)
                return
            if path == "/api/agent-done":
                # The agent's own completion declaration: the Hub treats this, not a turn
                # ending, as the task being done. Routed by session name or task id.
                self.send_json(conversations.mark_agent_done(
                    data.get("session"), data.get("taskId") or None, data.get("summary") or ""))
                return
            if path == '/api/agent-spawn':
                # An agent creating a task or named session for another agent. The caller
                # is identified by the Hub env it was started with, never by the body alone.
                self.send_json(conversations.spawn_agent(
                    data.get('session'), data.get('taskId') or None, data), 201)
                return
            if path == '/api/files':
                self.send_json(file_viewer.write_file(
                    data.get('path', ''),
                    data.get('content'),
                    task_id=data.get('taskId') or None,
                    project_id=data.get('projectId') or None,
                    expected_sha256=data.get('expectedSha256') or None,
                    force=bool(data.get('force')),
                ))
                return
            parts = [part for part in path.split('/') if part]
            if path == '/api/conversations':
                self.send_json(conversations.mutate(None, 'create', data), 201)
                return
            if len(parts) == 4 and parts[:2] == ['api', 'conversations'] and parts[3] == 'file':
                self.send_json(file_viewer.write_file(
                    data.get('path', ''),
                    data.get('content'),
                    task_id=unquote(parts[2]),
                    project_id=data.get('projectId') or None,
                    expected_sha256=data.get('expectedSha256') or None,
                    force=bool(data.get('force')),
                ))
                return
            if len(parts) == 5 and parts[:2] == ['api', 'conversations'] and parts[3:] == ['terminal', 'resume']:
                self.send_json(conversations.mutate(parts[2], 'terminal-start', data))
                return
            if len(parts) == 5 and parts[:2] == ['api', 'conversations'] and parts[3] in {'scx', 'sag', 'sagy', 'scc', 'scmd', 'scmdc', 'sclaude'}:
                runner = {'sagy': 'sag', 'scmd': 'scc', 'scmdc': 'scc'}.get(parts[3], parts[3])
                operation = parts[4]
                if operation not in {'start', 'pause', 'restart', 'delete'}:
                    self.send_json({'error': 'Unsupported terminal operation'}, 404)
                    return
                self.send_json(conversations.mutate(parts[2], runner + '-' + operation, data))
                return
            if len(parts) == 5 and parts[:2] == ['api', 'conversations'] and parts[3] == 'dev':
                operation = parts[4]
                if operation not in {'start', 'stop', 'restart'}:
                    self.send_json({"error": "Unsupported dev operation"}, 404)
                    return
                getattr(harness, f"{operation}_dev")(parts[2])
                self.send_json(conversations.get(parts[2]))
                return
            if len(parts) == 4 and parts[:2] == ['api', 'conversations']:
                self.send_json(conversations.mutate(parts[2], parts[3], data))
                return
            if path == "/api/tasks":
                agent_val = data.get("agent")
                if agent_val == "cmdc":
                    agent_val = "cmd"
                read_only = data.get("readOnly", agent_val not in {"codex", "cmd", "claude"})
                if not isinstance(read_only, bool):
                    raise ValueError("readOnly must be a JSON boolean")
                task_branch_kwargs = {}
                if data.get("branchMode"):
                    task_branch_kwargs["branch_mode"] = data.get("branchMode")
                if data.get("branch"):
                    task_branch_kwargs["branch"] = data.get("branch")
                task = harness.create_task(
                    str(data.get("projectId", "")),
                    agent_val or "",
                    str(data.get("prompt", "")),
                    read_only,
                    data.get("model") or None,
                    data.get("permissionMode") or None,
                    reasoning_effort=conversations.reasoning_setting(data.get("reasoningEffort")),
                    service_tier=harness.normalize_service_tier(data.get("serviceTier")),
                    **task_branch_kwargs,
                )
                self.send_json(payload_for_task(task), 201)
                return
            parts = [part for part in path.split("/") if part]
            if len(parts) == 4 and parts[:2] == ["api", "tasks"]:
                task_id, operation = parts[2], parts[3]
                if operation == "stop":
                    result = harness.stop_task(task_id)
                elif operation == "resume":
                    result = harness.resume_task(task_id, data.get("prompt"))
                elif operation == "follow-up":
                    result = harness.send_followup(task_id, str(data.get("prompt", "")))
                elif operation == "archive":
                    result = harness.archive_task(task_id, False)
                elif operation == "claims":
                    task = harness.get_task(task_id)
                    files = data.get("files", [])
                    claim_type = data.get("claim_type", "exclusive")
                    intent = data.get("intent")
                    claimed = harness.claim_files(task["project_id"], task_id, files, claim_type=claim_type, intent=intent)
                    self.send_json({"claimed": claimed})
                    return
                else:
                    self.send_json({"error": "Unsupported operation"}, 404)
                    return
                self.send_json(payload_for_task(result))
                return
            if len(parts) >= 3 and parts[0] == "api" and parts[1] == "projects":
                project_id = unquote(parts[2])
                if len(parts) == 4 and parts[3] == "branch-preference":
                    self.send_json(conversations.set_project_branch_preference(project_id, data))
                    return
                if len(parts) == 4 and parts[3] == "memories":
                    category = data.get("category", "convention")
                    content = str(data.get("content", "")).strip()
                    if not content:
                        raise ValueError("content is required for project memory")
                    key = data.get("key")
                    source_task_id = data.get("source_task_id")
                    created = harness.add_project_memory(project_id, category, content, key=key, source_task_id=source_task_id)
                    self.send_json(created, 201)
                    return
            if len(parts) == 5 and parts[:2] == ["api", "tasks"] and parts[3] == "claims" and parts[4] == "release":
                task_id = parts[2]
                files = data.get("files")
                released = harness.release_claims(task_id, files=files)
                self.send_json({"released": released})
                return
            logger.warning("Route not found: POST %s", path)
            self.send_json({"error": "Not found"}, 404)
        except json.JSONDecodeError as error:
            logger.warning("Invalid JSON in POST %s: %s", path, error)
            self.send_json({"error": "Invalid JSON"}, 400)
        except (BrokenPipeError, ConnectionResetError, TimeoutError) as error:
            logger.warning("Connection reset or timeout in POST %s: %s", path, error)
            self.close_connection = True
        except groq_adapter.GroqTransientError as error:
            # Groq was degraded for every attempt. Report it as unavailable rather than as a
            # bad request so the Hub says "temporarily unavailable" instead of blaming the audio.
            logger.warning("Transient transcription failure in POST %s: %s", path, error)
            self.send_json({"error": harness.redact(str(error)), "transient": True}, 503)
        except push_notifications.PushUnavailable as error:
            self.send_json({"error": str(error)}, 503)
        except file_viewer.FileViewerError as error:
            logger.warning("File viewer error in POST %s: %s", path, error)
            self.send_json({"error": harness.redact(error.message), **error.extra}, error.status)
        except Exception as error:
            if isinstance(error, (ValueError, KeyError, UnicodeError)):
                logger.warning("Invalid request in POST %s: %s", path, error)
            else:
                logger.error("Unhandled error in POST %s: %s", path, error, exc_info=True)
            self.send_json(
                {"error": harness.redact(str(error))} if isinstance(error, (ValueError, KeyError, UnicodeError))
                else {"error": "Internal server error"},
                400 if isinstance(error, (ValueError, KeyError, UnicodeError)) else 500,
            )

    def do_DELETE(self) -> None:
        if self.reject_untrusted():
            return
        path = urlparse(self.path).path
        try:
            if path != "/api/push/subscriptions":
                self.send_json({"error": "Not found"}, 404)
                return
            if self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json":
                self.send_json({"error": "JSON requests required"}, 415)
                return
            if self.headers.get("Transfer-Encoding") or len(self.headers.get_all("Content-Length", [])) > 1:
                self.close_connection = True
                self.send_json({"error": "Ambiguous request framing"}, 400)
                return
            length = int(self.headers.get("Content-Length", "0"))
            if length < 0 or length > 8192:
                self.close_connection = True
                self.send_json({"error": "Request too large"}, 413)
                return
            body = self.rfile.read(length) if length else b"{}"
            if len(body) != length:
                self.close_connection = True
                raise ValueError("Incomplete request body")
            data = json.loads(body.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("JSON object required")
            push_notifications.unsubscribe(data.get("endpoint"))
            self.send_bytes(b"", "application/json; charset=utf-8", 204)
        except json.JSONDecodeError:
            self.send_json({"error": "Invalid JSON"}, 400)
        except (ValueError, KeyError, UnicodeError) as error:
            self.send_json({"error": harness.redact(str(error))}, 400)
        except Exception as error:
            logger.error("Unhandled error in DELETE %s: %s", path, error, exc_info=True)
            self.send_json({"error": "Internal server error"}, 500)


def main() -> int:
    host = os.environ.get("AGENT_HUB_HOST", "127.0.0.1")
    port = int(os.environ.get("AGENT_HUB_PORT", "8787"))
    if host not in {"127.0.0.1", "localhost", "::1"}:
        raise SystemExit("Agent Hub refuses non-loopback binds")
    hub_logger.init_logging()
    logger.info("Starting Agent Hub on http://%s:%s", host, port)
    logger.info("Persistent log files: %s and %s", hub_logger.LOG_FILE, hub_logger.ERROR_LOG_FILE)
    harness.init_db()
    harness.reconcile()
    conversations.init()
    conversations.discover()
    conversations.start_queue_dispatcher()
    performance.start_background_sync()
    push_notifications.init(conversations.push_candidates)
    performance.start_background_sync()
    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    print(f"agent-hub listening on http://{host}:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("Agent Hub interrupted by user")
    finally:
        performance.stop_background_sync()
        server.server_close()
        logger.info("Agent Hub server stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
