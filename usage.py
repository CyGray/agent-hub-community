"""Remaining usage windows for every installed agent CLI.

Each provider publishes its quota somewhere different: Command Code has a billing
endpoint, Codex answers a rate-limit read over its app-server protocol, and
Antigravity prints its windows from the `/usage` slash command. None of them needs
an agent turn, so reading them is free of model cost.

Providers are probed independently and the result is cached, so one broken login
never hides the other two. Every returned timestamp is an ISO-8601 UTC string.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from zoneinfo import ZoneInfo

import harness

COMMAND_CODE_AUTH = Path.home() / ".commandcode" / "auth.json"
COMMAND_CODE_API = "https://api.commandcode.ai"
LOCAL_BIN = Path.home() / ".local" / "bin"

CMD_WINDOWS = (("fiveHour", "5h", "5-hour", 300), ("weekly", "weekly", "Weekly", 10080))
CODEX_WINDOWS = (("primary", "5h", "5-hour"), ("secondary", "weekly", "Weekly"))
AGY_PERCENT = re.compile(r"^(\d+(?:\.\d+)?)\s*%$")

CACHE_TTL = 300.0
FAILURE_TTL = 60.0
HTTP_TIMEOUT = 15
CODEX_TIMEOUT = 25
AGY_TIMEOUT = 90
CLAUDE_TIMEOUT = 90
# Cloudflare fronts the Command Code API and rejects the urllib default agent.
USER_AGENT = "Agent-Hub/1.0"

AGENT_LABELS = {"cmd": "Command Code", "codex": "Codex", "agy": "Antigravity", "claude": "Claude"}

_probe_lock = threading.Lock()
_cache_lock = threading.Lock()
_refresh_lock = threading.Lock()
_cache: dict[str, dict] = {}
_refresh_inflight: set[str] = set()
_refresh_threads: list[threading.Thread] = []


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _iso(value):
    """Accept epoch seconds or milliseconds; ignore anything that is not a real time."""
    if isinstance(value, str) and value.strip():
        try:
            parsed = dt.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    number = _number(value)
    if number is None or number <= 0:
        return None
    seconds = number / 1000.0 if number > 1e11 else number
    try:
        return dt.datetime.fromtimestamp(seconds, dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    except (OverflowError, OSError, ValueError):
        return None


def _window(slug, label, remaining, used=None, cap=None, window_minutes=None, resets_at=None, exceeded=False):
    used_percent = None if remaining is None else round(100.0 - remaining, 1)
    return {
        "key": slug,
        "label": label,
        "remainingPercent": None if remaining is None else round(remaining, 1),
        "usedPercent": used_percent,
        "used": used,
        "cap": cap,
        "windowMinutes": window_minutes,
        "resetsAt": _iso(resets_at),
        "exceeded": bool(exceeded),
    }


def _binary(name):
    found = shutil.which(name)
    if found:
        return found
    candidate = LOCAL_BIN / name
    return str(candidate) if candidate.is_file() else None


def _redacted(message, limit=400):
    text = re.sub(r"\s+", " ", str(message or "")).strip()
    text = harness.redact(text)
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


# --------------------------------------------------------------------------- Command Code


def _command_code_base():
    return os.environ.get("AGENT_HUB_COMMAND_CODE_API", COMMAND_CODE_API).rstrip("/")


def _command_code_key():
    try:
        auth = json.loads(COMMAND_CODE_AUTH.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ValueError("Command Code credentials are unreadable. Run command-code status.") from error
    key = auth.get("apiKey") if isinstance(auth, dict) else None
    if not isinstance(key, str) or not key.strip():
        raise ValueError("Command Code is not signed in. Run command-code status.")
    return key.strip()


def _get_json(url, headers):
    request = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": USER_AGENT, **headers})
    failure = None
    for attempt in range(2):
        try:
            with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            if error.code in (401, 403):
                raise ValueError("Command Code rejected the saved credentials. Run command-code status.") from error
            raise ValueError(f"Command Code returned HTTP {error.code}.") from error
        except ValueError as error:
            raise ValueError(f"Command Code returned unreadable data: {error}") from error
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            # Cloudflare occasionally drops a connection to this host; one retry covers a blip.
            failure = error
            if attempt == 0:
                time.sleep(1.0)
    raise ValueError(f"Command Code is unreachable: {failure}") from failure


def probe_command_code():
    data = _get_json(f"{_command_code_base()}/alpha/billing/credits", {"Authorization": f"Bearer {_command_code_key()}"})
    limits = data.get("windowLimits") if isinstance(data, dict) else None
    if not isinstance(limits, dict):
        raise ValueError("Command Code reported no window limits.")
    windows = []
    for field, slug, label, minutes in CMD_WINDOWS:
        window = limits.get(field)
        if not isinstance(window, dict):
            continue
        used, cap = _number(window.get("used")), _number(window.get("cap"))
        remaining = None if used is None or not cap else max(0.0, min(100.0, (cap - used) / cap * 100.0))
        windows.append(_window(slug, label, remaining, used=used, cap=cap, window_minutes=minutes,
                               resets_at=window.get("resetAt"), exceeded=window.get("exceeded")))
    if not windows:
        raise ValueError("Command Code reported no usage windows.")
    credits = data.get("credits") if isinstance(data.get("credits"), dict) else {}
    remaining_credits = sum(value for value in (
        _number(credits.get("monthlyCredits")), _number(credits.get("purchasedCredits")), _number(credits.get("freeCredits"))
    ) if value is not None)
    return {"plan": "", "note": f"${remaining_credits:.2f} credits remaining",
            "groups": [{"name": "Plan limits", "windows": windows}]}


# --------------------------------------------------------------------------- Codex


class _LineStream:
    """Drain a blocking pipe on a daemon thread so reads can time out."""

    def __init__(self, stream):
        self.stream = stream
        self.lines: queue.Queue = queue.Queue()
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self):
        try:
            for line in self.stream:
                self.lines.put(line)
        except Exception:
            pass
        finally:
            self.lines.put(None)

    def await_id(self, wanted, timeout):
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError("Codex did not answer the usage read in time.")
            try:
                line = self.lines.get(timeout=remaining)
            except queue.Empty:
                raise ValueError("Codex did not answer the usage read in time.") from None
            if line is None:
                raise ValueError("Codex app-server stopped before answering the usage read.")
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if isinstance(message, dict) and message.get("id") == wanted:
                return message


def _codex_error(message):
    error = message.get("error")
    detail = error.get("message") if isinstance(error, dict) else str(error or "unknown error")
    if re.search(r"\b401\b|unauthorized|token_revoked|invalidated", detail, re.I):
        raise ValueError("Codex login is invalid or expired. Run `codex login` in a terminal.")
    raise ValueError(f"Codex usage read failed: {_redacted(detail, 200)}")


def probe_codex():
    binary = _binary("codex")
    if not binary:
        raise ValueError("The codex CLI is not installed.")
    process = subprocess.Popen(
        [binary, "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, bufsize=1, cwd=str(Path.home()),
    )
    try:
        stream = _LineStream(process.stdout)
        process.stdin.write(json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"clientInfo": {"name": "agent-hub", "title": "Agent Hub", "version": "1.0.0"},
                       "capabilities": {"experimentalApi": True}},
        }) + "\n")
        process.stdin.flush()
        first = stream.await_id(1, CODEX_TIMEOUT)
        if "error" in first:
            _codex_error(first)
        process.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "account/rateLimits/read", "params": None}) + "\n")
        process.stdin.flush()
        second = stream.await_id(2, CODEX_TIMEOUT)
        if "error" in second:
            _codex_error(second)
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()

    limits = (second.get("result") or {}).get("rateLimits")
    if not isinstance(limits, dict):
        raise ValueError("Codex reported no rate limits for this account.")
    windows = []
    for field, slug, label in CODEX_WINDOWS:
        window = limits.get(field)
        if not isinstance(window, dict):
            continue
        used_percent = _number(window.get("usedPercent"))
        remaining = None if used_percent is None else max(0.0, min(100.0, 100.0 - used_percent))
        minutes = _number(window.get("windowDurationMins")) or None
        if minutes == 10080:
            slug, label = "weekly", "Weekly"
        elif minutes == 300:
            slug, label = "5h", "5-hour"
        windows.append(_window(slug, label, remaining, window_minutes=minutes,
                               resets_at=window.get("resetsAt")))
    if not windows:
        raise ValueError("Codex reported no usage windows.")
    plan = limits.get("planType") if isinstance(limits.get("planType"), str) else ""
    note = "" if not limits.get("rateLimitReachedType") else str(limits["rateLimitReachedType"]).replace("_", " ")
    return {"plan": plan, "note": note, "groups": [{"name": plan.capitalize() if plan else "Codex", "windows": windows}]}


# --------------------------------------------------------------------------- Antigravity


def parse_antigravity(text):
    """Turn the `/usage` table into groups. Rows are tab separated: group, label, percent, reset."""
    groups, order = {}, []
    for line in str(text or "").splitlines():
        parts = [part.strip() for part in line.split("\t")]
        if len(parts) < 3:
            continue
        name, label, percent = parts[0], parts[1], parts[2]
        if not name or "limit remaining" not in label.lower():
            continue
        match = AGY_PERCENT.match(percent)
        if not match:
            continue
        lowered = label.lower()
        slug = "weekly" if lowered.startswith("weekly") else "5h" if lowered.startswith("five hour") else None
        if not slug:
            continue
        window = _window(slug, "Weekly" if slug == "weekly" else "5-hour",
                         max(0.0, min(100.0, float(match[1]))), window_minutes=10080 if slug == "weekly" else 300,
                         resets_at=parts[3] if len(parts) > 3 else None)
        if name not in groups:
            groups[name] = {"name": name, "windows": []}
            order.append(name)
        groups[name]["windows"].append(window)
    if not order:
        raise ValueError("Antigravity printed no usage windows.")
    return {"plan": "", "note": "", "groups": [groups[name] for name in order]}


@contextlib.contextmanager
def _isolated_agy_environment():
    """Yield an env dict with an isolated HOME for `agy` that disables MCP servers."""
    base_env = os.environ.copy()
    real_home = Path(base_env.get("HOME") or Path.home())
    real_cli = real_home / ".gemini" / "antigravity-cli"
    if not (real_cli / "antigravity-oauth-token").exists():
        yield None
        return
    with tempfile.TemporaryDirectory(prefix="agent-hub-agy-usage-") as temp_home:
        root = Path(temp_home)
        cli_dir = root / ".gemini" / "antigravity-cli"
        cache_dir = cli_dir / "cache"
        config_dir = root / ".gemini" / "config"
        cache_dir.mkdir(parents=True, exist_ok=True)
        config_dir.mkdir(parents=True, exist_ok=True)
        for name in ("antigravity-oauth-token", "installation_id"):
            src = real_cli / name
            if src.exists():
                os.symlink(src, cli_dir / name)
        for name in ("onboarding.json", "default_project_id.txt"):
            src = real_cli / "cache" / name
            if src.exists():
                os.symlink(src, cache_dir / name)
        (config_dir / "mcp_config.json").write_text('{"mcpServers":{}}\n', encoding="utf-8")
        base_env["HOME"] = temp_home
        yield base_env


def probe_antigravity():
    binary = _binary("agy")
    if not binary:
        raise ValueError("The agy CLI is not installed.")
    workspace = Path(tempfile.gettempdir()) / "agent-hub-usage"
    try:
        workspace.mkdir(mode=0o700, exist_ok=True)
        with _isolated_agy_environment() as env:
            kwargs = {"env": env} if env is not None else {}
            completed = subprocess.run([binary, "-p", "/usage"], capture_output=True, text=True,
                                       timeout=AGY_TIMEOUT, cwd=str(workspace), **kwargs)
    except subprocess.TimeoutExpired as error:
        raise ValueError("Antigravity did not answer /usage in time.") from error
    try:
        return parse_antigravity(completed.stdout)
    except ValueError as error:
        detail = _redacted((completed.stderr or completed.stdout or "").strip(), 200)
        raise ValueError(f"{error}{f' ({detail})' if detail else ''}") from error


# --------------------------------------------------------------------------- Claude


CLAUDE_WINDOW = re.compile(
    r"^(?P<label>[A-Za-z][^:]{0,60}?):\s*(?P<used>\d+(?:\.\d+)?)%\s*used"
    r"(?:\s*[·-]\s*resets\s*(?P<reset>.+?))?\s*$"
)
CLAUDE_RESET = re.compile(
    r"^(?P<month>[A-Za-z]{3,9})\.?\s+(?P<day>\d{1,2}),\s*(?P<clock>\d{1,2}:\d{2}(?:am|pm))\s*\((?P<zone>[^)]+)\)$"
)


def _claude_reset(value):
    """'Oct 12, 4:39pm (Europe/Berlin)' -> ISO-8601 UTC, or None when unreadable."""
    match = CLAUDE_RESET.match(str(value or "").strip())
    if not match:
        return None
    try:
        zone = ZoneInfo(match.group("zone"))
    except Exception:
        zone = dt.timezone.utc
    try:
        stamp = dt.datetime.strptime(
            f"{match.group('month')} {match.group('day')} {match.group('clock')}", "%b %d %I:%M%p"
        )
    except ValueError:
        return None
    now = dt.datetime.now(zone)
    stamp = stamp.replace(year=now.year, tzinfo=zone)
    # The CLI prints no year, so a date already behind us belongs to the next one.
    if stamp < now - dt.timedelta(days=1):
        stamp = stamp.replace(year=now.year + 1)
    return stamp.astimezone(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_claude(text):
    """Turn the `/usage` lines into windows: 'Current session: 1% used · resets ...'."""
    windows, seen = [], set()
    for line in str(text or "").splitlines():
        match = CLAUDE_WINDOW.match(line.strip())
        if not match:
            continue
        label = match.group("label").strip().lower()
        slug = "weekly" if "week" in label else "5h" if "session" in label else None
        if not slug or slug in seen:
            continue
        seen.add(slug)
        used = max(0.0, min(100.0, float(match.group("used"))))
        windows.append(_window(slug, "Weekly" if slug == "weekly" else "5-hour", 100.0 - used,
                               window_minutes=10080 if slug == "weekly" else 300,
                               resets_at=_claude_reset(match.group("reset"))))
    if not windows:
        raise ValueError("Claude printed no usage windows.")
    windows.sort(key=lambda window: 0 if window["key"] == "5h" else 1)
    return {"plan": "", "note": "", "groups": [{"name": "Subscription", "windows": windows}]}


def claude_command(binary):
    return [
        binary,
        "-p", "/usage",
        "--strict-mcp-config",
        "--mcp-config", '{"mcpServers":{}}',
        "--no-session-persistence",
    ]


def probe_claude():
    binary = _binary("claude")
    if not binary:
        raise ValueError("The claude CLI is not installed.")
    workspace = Path(tempfile.gettempdir()) / "agent-hub-usage"
    try:
        workspace.mkdir(mode=0o700, exist_ok=True)
        completed = subprocess.run(claude_command(binary), capture_output=True, text=True,
                                   timeout=CLAUDE_TIMEOUT, cwd=str(workspace))
    except subprocess.TimeoutExpired as error:
        raise ValueError("Claude did not answer /usage in time.") from error
    try:
        return parse_claude(completed.stdout)
    except ValueError as error:
        detail = _redacted((completed.stderr or completed.stdout or "").strip(), 200)
        raise ValueError(f"{error}{f' ({detail})' if detail else ''}") from error


# --------------------------------------------------------------------------- Assembly

PROBES = (("cmd", probe_command_code), ("codex", probe_codex), ("agy", probe_antigravity), ("claude", probe_claude))


def _is_fresh(entry, now=None):
    current = time.time() if now is None else now
    return current - entry["at"] < (CACHE_TTL if entry["ok"] else FAILURE_TTL)


def _run_probe(name, probe):
    try:
        value = {"ok": True, "error": "", "plan": "", "note": "", "groups": [], **probe()}
    except Exception as error:  # one provider must never hide the others
        value = {"ok": False, "error": _redacted(error), "plan": "", "note": "", "groups": []}
    entry = {"at": time.time(), "ok": value["ok"], "value": value}
    with _cache_lock:
        _cache[name] = entry
    return value, entry["at"]


def _run_probes(pending):
    if not pending:
        return {}
    results = {}
    with ThreadPoolExecutor(max_workers=len(pending)) as pool:
        futures = {name: pool.submit(_run_probe, name, probe) for name, probe in pending}
        for name, future in futures.items():
            results[name] = future.result()
    return results


def _background_refresh(pending):
    try:
        with _probe_lock:
            now = time.time()
            with _cache_lock:
                still_stale = [
                    (name, probe) for name, probe in pending
                    if name not in _cache or not _is_fresh(_cache[name], now)
                ]
            if still_stale:
                _run_probes(still_stale)
    finally:
        with _refresh_lock:
            for name, _ in pending:
                _refresh_inflight.discard(name)
            _refresh_threads[:] = [t for t in _refresh_threads if t.is_alive()]


def _trigger_background_refresh(stale):
    with _refresh_lock:
        to_run = [(name, probe) for name, probe in stale if name not in _refresh_inflight]
        if not to_run:
            return None
        for name, _ in to_run:
            _refresh_inflight.add(name)
        thread = threading.Thread(target=_background_refresh, args=(to_run,), daemon=True)
        _refresh_threads.append(thread)
        thread.start()
        return thread


def _wait_for_refresh(timeout=5.0):
    """Wait for any in-flight background refresh threads (intended for tests)."""
    deadline = time.monotonic() + timeout
    while True:
        with _refresh_lock:
            threads = [t for t in _refresh_threads if t.is_alive()]
        if not threads:
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        threads[0].join(timeout=remaining)


def _assemble(values, probes=None):
    agents = []
    for name, _ in (PROBES if probes is None else probes):
        value, at = values[name]
        agents.append({
            "agent": name,
            "label": AGENT_LABELS[name],
            "ok": bool(value.get("ok")),
            "error": value.get("error") or "",
            "plan": value.get("plan") or "",
            "note": value.get("note") or "",
            "fetchedAt": _iso(at),
            "groups": value.get("groups") or [],
        })
    return {"agents": agents, "fetchedAt": _iso(time.time())}


def snapshot(refresh=False):
    """Return every agent's usage windows using stale-while-revalidate unless forced."""
    probes = tuple(PROBES)
    if refresh:
        with _probe_lock:
            values = _run_probes(probes)
        return _assemble(values, probes)

    now = time.time()
    values = {}
    stale = []
    missing = []
    with _cache_lock:
        for name, probe in probes:
            entry = _cache.get(name)
            if entry is None:
                missing.append((name, probe))
            else:
                values[name] = (entry["value"], entry["at"])
                if not _is_fresh(entry, now):
                    stale.append((name, probe))

    if missing:
        with _probe_lock:
            now = time.time()
            still_missing = []
            with _cache_lock:
                for name, probe in missing:
                    entry = _cache.get(name)
                    if entry is None:
                        still_missing.append((name, probe))
                    else:
                        values[name] = (entry["value"], entry["at"])
            if still_missing:
                values.update(_run_probes(still_missing))

    if stale:
        _trigger_background_refresh(stale)

    return _assemble(values, probes)
