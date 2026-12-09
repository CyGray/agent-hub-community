"""Private, persistent Web Push subscriptions and attention delivery."""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import math
import os
import re
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import quote, urlsplit

logger = logging.getLogger("agent_hub.push")

_MAX_STATE_BYTES = 2 * 1024 * 1024
_MAX_SEEN = 4096
_MAX_OUTBOX = 256
_MAX_SUBSCRIPTIONS = 64
_POLL_SECONDS = 3.0
_SEND_SPACING = 2.0
_PUSH_HOSTS = (
    "fcm.googleapis.com",
    "updates.push.services.mozilla.com",
    "web.push.apple.com",
    "notify.windows.com",
    "wns.windows.com",
)


class PushUnavailable(RuntimeError):
    pass


def _host_is_allowed(host: str) -> bool:
    host = host.lower().rstrip(".")
    return any(host == suffix or host.endswith("." + suffix) for suffix in _PUSH_HOSTS)


def validate_endpoint(value: object) -> str:
    if (not isinstance(value, str) or len(value) > 2048
            or any(char.isspace() or ord(char) < 32 for char in value)):
        raise ValueError("Invalid push endpoint")
    try:
        url = urlsplit(value)
        port = url.port
        host = (url.hostname or "").encode("idna").decode("ascii").lower().rstrip(".")
    except (UnicodeError, ValueError):
        raise ValueError("Invalid push endpoint") from None
    if (url.scheme.lower() != "https" or not host or url.username or url.password
            or url.fragment or port not in (None, 443) or not _host_is_allowed(host)):
        raise ValueError("Untrusted push endpoint")
    return value


def _decode_key(value: object, expected: int) -> None:
    if (not isinstance(value, str) or len(value) > 128
            or re.fullmatch(r"[A-Za-z0-9_-]+={0,2}", value) is None):
        raise ValueError("Invalid push subscription keys")
    try:
        decoded = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    except Exception:
        raise ValueError("Invalid push subscription keys") from None
    if len(decoded) != expected:
        raise ValueError("Invalid push subscription keys")
    if expected == 65 and decoded[0] != 4:
        raise ValueError("Invalid push subscription keys")


def validate_subscription(value: object) -> dict:
    if not isinstance(value, dict):
        raise ValueError("Push subscription must be an object")
    endpoint = validate_endpoint(value.get("endpoint"))
    keys = value.get("keys")
    if not isinstance(keys, dict):
        raise ValueError("Invalid push subscription keys")
    _decode_key(keys.get("p256dh"), 65)
    _decode_key(keys.get("auth"), 16)
    return {"endpoint": endpoint, "keys": {"p256dh": keys["p256dh"], "auth": keys["auth"]}}


def _notification(task: object) -> dict | None:
    if not isinstance(task, dict) or not task.get("id") or task.get("archived_at"):
        return None
    # A spawned subagent is the parent agent's business. Its questions and failures
    # stay in the Hub's Subagents panel instead of waking the person's phone.
    if task.get("spawn_role") == "subagent":
        return None
    task_id = str(task["id"])
    if len(task_id) > 160 or any(ord(char) < 32 for char in task_id):
        return None
    prompt = task.get("pending_prompt")
    if isinstance(prompt, dict) and prompt.get("kind") in {"question", "permission"}:
        kind = "approval" if prompt.get("kind") == "permission" else "question"
        prompt_id = prompt.get("id") or prompt.get("created_at") or prompt.get("updated_at") or "active"
        digest = hashlib.sha256(f"{task_id}:{kind}:{prompt_id}".encode("utf-8")).hexdigest()
        return {
            "key": digest,
            "task_id": task_id,
            "kind": kind,
            "title": "Agent Hub: approval needed" if kind == "approval" else "Agent Hub: question waiting",
            "body": "An agent is waiting for your input.",
        }
    reason = task.get("attention_reason")
    failed = task.get("status") == "failed" or (
        isinstance(reason, dict) and reason.get("type") == "error"
    )
    if not failed:
        return None
    fingerprint = str(task.get("updated_at") or "failed")[:160]
    digest = hashlib.sha256(f"{task_id}:failure:{fingerprint}".encode("utf-8")).hexdigest()
    return {
        "key": digest,
        "task_id": task_id,
        "kind": "failure",
        "title": "Agent Hub: task failed",
        "body": "An agent task failed. Open Agent Hub to review it.",
    }


def _state_dir() -> Path:
    configured = os.environ.get("AGENT_HUB_PUSH_STATE_DIR")
    if configured:
        return Path(configured).expanduser()
    base = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state")).expanduser()
    return base / "agent-hub" / "push"


def _vapid_subject() -> str:
    value = os.environ.get("AGENT_HUB_VAPID_SUBJECT", "https://hub.example.invalid").strip()
    if re.fullmatch(r"mailto:[^@\s]+@[^@\s]+", value):
        return value
    try:
        url = urlsplit(value)
        if url.scheme == "https" and url.hostname and not url.username and not url.password and not url.path and not url.query and not url.fragment:
            return value.rstrip("/")
    except ValueError:
        pass
    raise PushUnavailable("Configure AGENT_HUB_VAPID_SUBJECT as a mailto or HTTPS URL")


class PushService:
    def __init__(self, snapshot_getter=None, state_dir: str | Path | None = None, sender=None):
        self.snapshot_getter = snapshot_getter
        self.state_dir = Path(state_dir) if state_dir else _state_dir()
        self.state_file = self.state_dir / "state.json"
        self.key_file = self.state_dir / "vapid-private.pem"
        self.sender = sender
        self.public_key = None
        self._subject = None
        self._state = {"schema": 1, "subscriptions": {}, "seen": [], "outbox": []}
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread = None
        self._enabled = False
        self._baseline = True
        self._started = 0.0
        self._last_send = 0.0

    @property
    def available(self) -> bool:
        return self._enabled

    def initialize(self) -> bool:
        if self._enabled:
            return True
        try:
            from py_vapid import Vapid
            from pywebpush import webpush

            self._subject = _vapid_subject()
            self._prepare_state_dir()
            self._load_state()
            vapid = self._load_or_create_key(Vapid)
            from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

            point = vapid.public_key.public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
            self.public_key = base64.urlsafe_b64encode(point).rstrip(b"=").decode("ascii")
            if self.sender is None:
                self.sender = webpush
            self._enabled = True
            self._started = time.monotonic()
            self._seed_startup()
            if self.snapshot_getter:
                self._thread = threading.Thread(target=self._run, name="agent-hub-push", daemon=True)
                self._thread.start()
            return True
        except Exception as error:
            logger.warning("Server Web Push is unavailable (%s)", type(error).__name__)
            self._enabled = False
            return False

    def _prepare_state_dir(self) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.state_dir.is_symlink() or not self.state_dir.is_dir():
            raise OSError("Push state path must be a private directory")
        os.chmod(self.state_dir, 0o700)

    def _load_or_create_key(self, vapid_type):
        if self.key_file.exists():
            if self.key_file.is_symlink() or not self.key_file.is_file():
                raise OSError("VAPID key path must be a regular file")
            os.chmod(self.key_file, 0o600)
            return vapid_type.from_file(str(self.key_file))
        vapid = vapid_type()
        vapid.generate_keys()
        try:
            descriptor = os.open(self.key_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            if self.key_file.is_symlink() or not self.key_file.is_file():
                raise OSError("VAPID key path must be a regular file")
            os.chmod(self.key_file, 0o600)
            return vapid_type.from_file(str(self.key_file))
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(vapid.private_pem())
            stream.flush()
            os.fsync(stream.fileno())
        return vapid

    def _load_state(self) -> None:
        if not self.state_file.exists():
            return
        if self.state_file.is_symlink() or not self.state_file.is_file() or self.state_file.stat().st_size > _MAX_STATE_BYTES:
            raise OSError("Invalid push state file")
        os.chmod(self.state_file, 0o600)
        state = json.loads(self.state_file.read_text(encoding="utf-8"))
        if not isinstance(state, dict) or state.get("schema") != 1:
            raise ValueError("Unsupported push state schema")
        raw_subscriptions = state.get("subscriptions", {})
        if not isinstance(raw_subscriptions, dict):
            raise ValueError("Invalid push subscriptions")
        subscriptions = {}
        for value in raw_subscriptions.values():
            subscription = validate_subscription(value)
            subscriptions[subscription["endpoint"]] = subscription
        if len(subscriptions) > _MAX_SUBSCRIPTIONS:
            raise ValueError("Too many push subscriptions in state")
        seen = state.get("seen", [])
        outbox = state.get("outbox", [])
        if not isinstance(seen, list) or not isinstance(outbox, list):
            raise ValueError("Invalid push state")
        self._state = {
            "schema": 1,
            "subscriptions": subscriptions,
            "seen": [item for item in seen[-_MAX_SEEN:] if isinstance(item, str) and len(item) == 64 and re.fullmatch(r"[0-9a-f]{64}", item)],
            "outbox": [item for item in outbox[-_MAX_OUTBOX:] if self._valid_event(item)],
        }

    @staticmethod
    def _valid_event(item: object) -> bool:
        if not isinstance(item, dict):
            return False
        key, task_id = item.get("key"), item.get("task_id")
        kind, title, body = item.get("kind"), item.get("title"), item.get("body")
        done = item.get("done", [])
        attempts = item.get("attempts", {})
        next_at = item.get("next_at", 0)
        return (
            isinstance(key, str) and re.fullmatch(r"[0-9a-f]{64}", key) is not None
            and isinstance(task_id, str) and 0 < len(task_id) <= 160
            and not any(ord(char) < 32 for char in task_id)
            and isinstance(kind, str) and kind in {"question", "approval", "failure"}
            and isinstance(title, str) and title in {"Agent Hub: approval needed", "Agent Hub: question waiting", "Agent Hub: task failed"}
            and isinstance(body, str) and body in {
                "An agent is waiting for your input.",
                "An agent task failed. Open Agent Hub to review it.",
            }
            and isinstance(done, list) and len(done) <= _MAX_SUBSCRIPTIONS
            and all(isinstance(endpoint, str) and len(endpoint) <= 2048 for endpoint in done)
            and isinstance(attempts, dict) and len(attempts) <= _MAX_SUBSCRIPTIONS
            and all(isinstance(endpoint, str) and len(endpoint) <= 2048
                    and isinstance(attempt, dict)
                    and type(attempt.get("count", 0)) is int and 0 <= attempt.get("count", 0) <= 3
                    and isinstance(attempt.get("next_at", 0), (int, float))
                    and math.isfinite(attempt.get("next_at", 0))
                    for endpoint, attempt in attempts.items())
            and isinstance(next_at, (int, float)) and math.isfinite(next_at)
        )

    def _save_state(self) -> None:
        encoded = json.dumps(self._state, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
        if len(encoded) > _MAX_STATE_BYTES:
            raise OSError("Push state exceeds its size limit")
        descriptor, temporary = tempfile.mkstemp(prefix=".push-state-", dir=self.state_dir)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(encoded)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.state_file)
            dir_fd = os.open(self.state_dir, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        finally:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass

    def _events(self, snapshot: object) -> list[dict]:
        tasks = snapshot.get("conversations", []) if isinstance(snapshot, dict) else snapshot
        if not isinstance(tasks, list):
            return []
        return [event for task in tasks if (event := _notification(task))]

    def _seed_startup(self) -> None:
        if not self.snapshot_getter:
            return
        try:
            events = self._events(self.snapshot_getter())
        except Exception as error:
            logger.warning("Could not seed Web Push state: %s", error)
            self._baseline = True
            return
        with self._lock:
            seen = self._state["seen"]
            seen_set = set(seen)
            dirty = False
            for event in events:
                dirty = self._remember(seen, seen_set, event["key"]) or dirty
            if dirty:
                self._save_state()
            self._baseline = False

    @staticmethod
    def _remember(seen: list[str], seen_set: set[str], key: str) -> bool:
        if key in seen_set:
            return False
        seen.append(key)
        seen_set.add(key)
        while len(seen) > _MAX_SEEN:
            seen_set.remove(seen.pop(0))
        return True

    def observe(self, snapshot: object) -> int:
        events = self._events(snapshot)
        with self._lock:
            seen = self._state["seen"]
            seen_set = set(seen)
            dirty = False
            if self._baseline:
                for event in events:
                    dirty = self._remember(seen, seen_set, event["key"]) or dirty
                self._baseline = False
                queued = 0
            else:
                queued = 0
                outbox = self._state["outbox"]
                for event in events:
                    if len(outbox) >= _MAX_OUTBOX:
                        break
                    if not self._remember(seen, seen_set, event["key"]):
                        continue
                    dirty = True
                    outbox.append({**event, "done": [], "attempts": {}, "next_at": time.time()})
                    queued += 1
            if dirty:
                self._save_state()
            return queued

    def subscribe(self, value: object) -> None:
        if not self._enabled:
            raise PushUnavailable("Server Web Push is unavailable")
        subscription = validate_subscription(value)
        with self._lock:
            if subscription["endpoint"] not in self._state["subscriptions"] and len(self._state["subscriptions"]) >= _MAX_SUBSCRIPTIONS:
                raise ValueError("Too many push subscriptions")
            self._state["subscriptions"][subscription["endpoint"]] = subscription
            self._save_state()

    def unsubscribe(self, endpoint: object) -> None:
        if not isinstance(endpoint, str) or not endpoint or len(endpoint) > 2048:
            raise ValueError("Invalid push endpoint")
        with self._lock:
            self._state["subscriptions"].pop(endpoint, None)
            self._save_state()

    def deliver_one(self, *, now: float | None = None) -> bool:
        monotonic_now = time.monotonic()
        if (not self._enabled or monotonic_now - self._started < _SEND_SPACING
                or monotonic_now - self._last_send < _SEND_SPACING):
            return False
        now = time.time() if now is None else now
        with self._lock:
            outbox = self._state["outbox"]
            subscriptions = self._state["subscriptions"]
            dirty = False
            for event in list(outbox):
                done = set(event.get("done", []))
                if not subscriptions:
                    outbox.remove(event)
                    dirty = True
                    continue
                for endpoint, subscription in subscriptions.items():
                    if endpoint in done:
                        continue
                    attempt = event.get("attempts", {}).get(endpoint, {})
                    if attempt.get("next_at", 0) > now:
                        break
                    if attempt.get("count", 0) >= 3:
                        done.add(endpoint)
                        event["done"] = list(done)
                        dirty = True
                        continue
                    event["done"] = list(done)
                    attempt_count = int(attempt.get("count", 0)) + 1
                    event.setdefault("attempts", {})[endpoint] = {"count": attempt_count, "next_at": 0}
                    self._last_send = monotonic_now
                    self._save_state()
                    try:
                        self.sender(
                            subscription_info=subscription,
                            data=json.dumps(self._payload(event), separators=(",", ":")),
                            vapid_private_key=str(self.key_file),
                            vapid_claims={"sub": self._subject},
                            ttl=60,
                            timeout=8,
                        )
                    except Exception as error:
                        response = getattr(error, "response", None)
                        status = getattr(error, "status_code", None) or getattr(response, "status_code", None)
                        if status in {404, 410}:
                            subscriptions.pop(endpoint, None)
                            done.add(endpoint)
                            logger.info("Removed expired Web Push subscription")
                        else:
                            try:
                                from requests.exceptions import RequestException
                                network_error = isinstance(error, RequestException)
                            except ImportError:
                                network_error = isinstance(error, (TimeoutError, ConnectionError))
                        retryable = status in {429, 500, 502, 503, 504} or status is None and network_error
                        if retryable and attempt_count < 3:
                            event["attempts"][endpoint] = {"count": attempt_count, "next_at": now + 30 * attempt_count}
                            logger.warning("Web Push delivery was temporarily rejected (%s)", status or "network error")
                        elif status not in {404, 410}:
                            done.add(endpoint)
                            logger.warning("Web Push delivery failed (%s)", type(error).__name__)
                    else:
                        done.add(endpoint)
                    event["done"] = list(done)
                    if all(item in done for item in subscriptions):
                        outbox.remove(event)
                    self._save_state()
                    return True
                event["done"] = list(done)
                if all(item in done or event.get("attempts", {}).get(item, {}).get("count", 0) >= 3 for item in subscriptions):
                    outbox.remove(event)
                    dirty = True
            if dirty:
                self._save_state()
            return False

    @staticmethod
    def _payload(event: dict) -> dict:
        task_id = event["task_id"]
        return {
            "title": event["title"],
            "body": event["body"],
            "data": {"taskId": task_id, "kind": event["kind"], "url": "/#task=" + quote(task_id, safe="")},
        }

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                with self._lock:
                    has_subscriptions = bool(self._state["subscriptions"])
                    has_outbox = bool(self._state["outbox"])
                if has_subscriptions and self.snapshot_getter:
                    self.observe(self.snapshot_getter())
                if has_subscriptions or has_outbox:
                    self.deliver_one()
            except Exception as error:
                logger.error("Web Push worker iteration failed: %s", type(error).__name__)
            self._stop.wait(_POLL_SECONDS)

    def stop(self) -> None:
        self._stop.set()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout=2)

    def public_vapid_key(self) -> str:
        if not self._enabled or not self.public_key:
            raise PushUnavailable("Server Web Push is unavailable")
        return self.public_key


_service = PushService()


def init(snapshot_getter) -> bool:
    _service.snapshot_getter = snapshot_getter
    return _service.initialize()


def public_vapid_key() -> str:
    return _service.public_vapid_key()


def subscribe(value: object) -> None:
    _service.subscribe(value)


def unsubscribe(endpoint: object) -> None:
    _service.unsubscribe(endpoint)
