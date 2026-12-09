"""Agent performance tracking, turn rollups, transcript telemetry, and scorecards.

Persists derived telemetry in its own SQLite database
(~/.local/state/agent-hub/metrics.sqlite3) and a rotating redacted JSONL
audit log (~/.local/state/agent-hub/performance-log.jsonl) so performance
writes never contend with the harness SQLite lock. Reads the harness database in
short read-only batches, incrementally scans native agent transcripts by byte
offset outside any harness lock, and updates only changed tasks.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import re
import sqlite3
import sys
import threading
import time
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from typing import Any

_HARNESS_ROOT = os.environ.get("AGENT_HARNESS_ROOT", str(Path(__file__).resolve().parent / "agent-harness"))
if _HARNESS_ROOT and _HARNESS_ROOT not in sys.path:
    sys.path.insert(0, _HARNESS_ROOT)

import harness
import hub_logger

logger = hub_logger.get_logger("performance")

SCHEMA_VERSION = "2"
STATE_DIR = Path.home() / ".local/state/agent-hub"
DEFAULT_DB_PATH = STATE_DIR / "metrics.sqlite3"
DEFAULT_LOG_PATH = STATE_DIR / "performance-log.jsonl"

SYNC_MIN_INTERVAL = 15.0
BACKGROUND_SYNC_INTERVAL = max(5.0, min(float(os.environ.get("AGENT_HUB_PERF_SYNC_INTERVAL", "60")), 300.0))
DEFAULT_TRANSCRIPT_SCAN_BUDGET_S = 4.0
LOG_MAX_BYTES = 10 * 1024 * 1024  # 10 MB per rotated JSONL file
LOG_BACKUPS = 2

MAX_TURN_DURATION_MS = 6 * 60 * 60 * 1000       # 6h cap per individual turn
MAX_WALL_DURATION_MS = 30 * 24 * 60 * 60 * 1000 # 30d cap for multi-day sessions
MAX_TTFA_MS = 30 * 60 * 1000                    # 30m cap
MAX_QUEUE_WAIT_MS = 60 * 60 * 1000              # 1h cap
USER_ECHO_DEDUP_MS = 30_000                     # pair input + native user echo within 30s

MAX_INITIAL_PROMPT_CHARS = 2000
MAX_TURN_PROMPT_CHARS = 1000
MAX_ASSISTANT_SUMMARY_CHARS = 400
MAX_ERROR_CHARS = 300
MAX_TRANSCRIPT_SAMPLES = 400
MAX_SEEN_IDS = 250

AGENT_LABELS = {
    "agy": "Antigravity",
    "claude": "Claude",
    "codex": "Codex",
    "cmd": "Command Code",
}

ACTIVE_STATUSES = {"running", "queued", "waiting", "dispatching"}
ERROR_TEXT_RE = re.compile(
    r"\b(?:AGY_ERROR|traceback|fatal:|panic:|unhandled exception|rate[_ -]?limit|429|timed out)\b"
    r"|Process exited with code (?!0\b)\d+"
    r"|^\s*error:\s+",
    re.IGNORECASE,
)
USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
PROJECT_RADAR_RE = re.compile(r"<PROJECT_RADAR>.*?</PROJECT_RADAR>", re.DOTALL)
SYSTEM_REMINDER_RE = re.compile(r"<system-reminder>.*?</system-reminder>", re.DOTALL)
BOOTSTRAP_PREFIXES = ("SAGENT bootstrap:", "SCX bootstrap:", "SAGENT_READY", "SCX_READY")

_sync_lock = threading.Lock()
_log_lock = threading.Lock()
_last_sync_monotonic = 0.0
_initialized_paths: set[str] = set()
_init_lock = threading.Lock()
_bg_lock = threading.Lock()
_bg_thread: threading.Thread | None = None
_bg_stop = threading.Event()
_bg_last_result: dict[str, Any] | None = None
_bg_last_error: str | None = None


def db_path() -> Path:
    override = os.environ.get("AGENT_HUB_METRICS_DB", "").strip()
    return Path(override) if override else DEFAULT_DB_PATH


def log_path() -> Path:
    override = os.environ.get("AGENT_HUB_PERFORMANCE_LOG", "").strip()
    return Path(override) if override else DEFAULT_LOG_PATH


def _utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _format_iso(value: dt.datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_ts(value: Any) -> dt.datetime | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        # Heuristic: > 1e12 is milliseconds since epoch, else seconds
        try:
            sec = float(value) / 1000.0 if value > 1e12 else float(value)
            if sec > 0:
                return dt.datetime.fromtimestamp(sec, tz=dt.timezone.utc)
        except (ValueError, OSError, OverflowError):
            return None
        return None
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def _diff_ms(start: dt.datetime | None, end: dt.datetime | None, cap_ms: int | None = None) -> int | None:
    if start is None or end is None:
        return None
    delta = int(round((end - start).total_seconds() * 1000.0))
    if delta < 0:
        return None
    if cap_ms is not None and delta > cap_ms:
        return None
    return delta


def _percentile(values: list[int | float], pct: float) -> int | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return int(round(ordered[0]))
    rank = (pct / 100.0) * (len(ordered) - 1)
    lo = math.floor(rank)
    hi = math.ceil(rank)
    if lo == hi:
        return int(round(ordered[lo]))
    weight = rank - lo
    return int(round(ordered[lo] + (ordered[hi] - ordered[lo]) * weight))


def _avg(values: list[int | float]) -> int | None:
    if not values:
        return None
    return int(round(sum(values) / len(values)))


def _rate(num: int, den: int) -> float | None:
    if den <= 0:
        return None
    return round(num / den, 4)


def _normalize_agent_filter(value: Any) -> str:
    raw = str(value or "").strip().lower()
    if not raw:
        return ""
    mapping = {
        "antigravity": "agy",
        "commandcode": "cmd",
        "command-code": "cmd",
        "cmdc": "cmd",
    }
    return mapping.get(raw, raw)


def _int_or_zero(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)) and value > 0:
        return int(value)
    return 0


def _float_or_none(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and not math.isnan(value) and value >= 0:
        return float(value)
    return None


def _json_loads(raw: Any, default: Any) -> Any:
    if not isinstance(raw, str) or not raw:
        return default
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, type(default)) else default
    except (ValueError, TypeError):
        return default


def normalize_model_id(agent: str, raw: Any) -> str | None:
    """Normalize model display strings like 'Gemini 4 Neon (XHigh)' into canonical IDs."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if any(ch in text for ch in (" ", "(", ")")):
        slug = text.lower().replace("(", " ").replace(")", " ").replace("_", "-")
        slug = re.sub(r"[^a-z0-9./:-]+", "-", slug)
        slug = re.sub(r"-{2,}", "-", slug).strip("-")
        return slug or text.lower()
    if agent in {"agy", "claude"}:
        return text.lower()
    return text


def _resolve_canonical_model(agent: str, requested: str | None, reported: str | None) -> str | None:
    req = normalize_model_id(agent, requested)
    rep = normalize_model_id(agent, reported)
    if req and "orchestrator" in req:
        return req
    return rep or req


def _clean_prompt_text(raw: Any, max_chars: int) -> tuple[str | None, int]:
    """Redact and strip wrapper tags (<USER_REQUEST>, <PROJECT_RADAR>) from prompts."""
    if not isinstance(raw, str) or not raw.strip():
        return None, 0
    redacted = harness.redact(raw).strip()
    match = USER_REQUEST_RE.search(redacted)
    cleaned = match.group(1).strip() if match else redacted
    cleaned = PROJECT_RADAR_RE.sub("", cleaned)
    cleaned = SYSTEM_REMINDER_RE.sub("", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    if not cleaned:
        cleaned = re.sub(r"\s+", " ", redacted).strip()
    if not cleaned:
        return None, 0
    total_len = len(cleaned)
    if total_len > max_chars:
        return cleaned[:max_chars] + "…", total_len
    return cleaned, total_len


def _clean_summary_text(raw: Any, max_chars: int = MAX_ASSISTANT_SUMMARY_CHARS) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    cleaned = " ".join(harness.redact(raw).split())
    if not cleaned:
        return None
    if len(cleaned) > max_chars:
        return cleaned[:max_chars] + "…"
    return cleaned


def _classify_source_kind(task: dict[str, Any]) -> str:
    if task.get("parent_task_id") or _int_or_zero(task.get("spawn_depth")) > 0:
        return "subagent"
    tid = str(task.get("id") or "")
    if tid.startswith(("scc-", "sclaude-", "scx-", "sagy-")) or (
        not task.get("started_at") and not task.get("finished_at")
    ):
        return "imported"
    return "hub"


def _add_missing_columns(conn: sqlite3.Connection, table: str, specs: list[tuple[str, str]]) -> None:
    existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    for name, col_def in specs:
        if name not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {col_def}")


def _ensure_schema(conn: sqlite3.Connection, path: Path) -> None:
    key = str(path.resolve())
    if key in _initialized_paths:
        return
    with _init_lock:
        if key in _initialized_paths:
            return
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT
            );
            CREATE TABLE IF NOT EXISTS task_metrics (
                task_id TEXT PRIMARY KEY,
                project_id TEXT,
                project_name TEXT,
                branch TEXT,
                permission_mode TEXT,
                source_kind TEXT NOT NULL DEFAULT 'hub',
                parent_task_id TEXT,
                spawn_role TEXT,
                spawn_kind TEXT,
                spawn_depth INTEGER NOT NULL DEFAULT 0,
                spawn_origin TEXT,
                agent TEXT NOT NULL,
                model TEXT,
                requested_model TEXT,
                reported_model TEXT,
                models_used_json TEXT NOT NULL DEFAULT '{}',
                reasoning_effort TEXT,
                service_tier TEXT,
                title TEXT,
                initial_prompt TEXT,
                initial_prompt_chars INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL,
                exit_code INTEGER,
                read_only INTEGER NOT NULL DEFAULT 1,
                commit_sha TEXT,
                pr_url TEXT,
                created_at TEXT,
                started_at TEXT,
                finished_at TEXT,
                last_activity_at TEXT,
                startup_ms INTEGER,
                duration_ms INTEGER,
                wall_duration_ms INTEGER,
                active_duration_ms INTEGER,
                first_turn_ms INTEGER,
                thinking_duration_ms INTEGER,
                turn_count INTEGER NOT NULL DEFAULT 0,
                assistant_turns INTEGER NOT NULL DEFAULT 0,
                llm_calls INTEGER NOT NULL DEFAULT 0,
                tool_calls INTEGER NOT NULL DEFAULT 0,
                tool_errors INTEGER NOT NULL DEFAULT 0,
                tool_categories_json TEXT NOT NULL DEFAULT '{}',
                tools_json TEXT NOT NULL DEFAULT '{}',
                thrash_turns INTEGER NOT NULL DEFAULT 0,
                question_count INTEGER NOT NULL DEFAULT 0,
                avg_turn_ms INTEGER,
                p50_turn_ms INTEGER,
                p95_turn_ms INTEGER,
                max_turn_ms INTEGER,
                avg_ttfa_ms INTEGER,
                p50_ttfa_ms INTEGER,
                p95_ttfa_ms INTEGER,
                avg_queue_wait_ms INTEGER,
                max_queue_wait_ms INTEGER,
                delivery_total INTEGER NOT NULL DEFAULT 0,
                delivery_failed INTEGER NOT NULL DEFAULT 0,
                delivery_uncertain INTEGER NOT NULL DEFAULT 0,
                has_error INTEGER NOT NULL DEFAULT 0,
                has_import_error INTEGER NOT NULL DEFAULT 0,
                blocked INTEGER NOT NULL DEFAULT 0,
                shipped INTEGER NOT NULL DEFAULT 0,
                error_text TEXT,
                input_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0,
                cache_read_tokens INTEGER NOT NULL DEFAULT 0,
                cache_write_tokens INTEGER NOT NULL DEFAULT 0,
                reasoning_tokens INTEGER NOT NULL DEFAULT 0,
                cost_usd REAL,
                source_max_event_id INTEGER NOT NULL DEFAULT 0,
                source_signature TEXT NOT NULL DEFAULT '',
                logged_signature TEXT NOT NULL DEFAULT '',
                synced_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_task_metrics_agent_created
                ON task_metrics(agent, created_at);
            CREATE INDEX IF NOT EXISTS idx_task_metrics_created
                ON task_metrics(created_at);
            CREATE INDEX IF NOT EXISTS idx_task_metrics_project
                ON task_metrics(project_id, created_at);

            CREATE TABLE IF NOT EXISTS turn_metrics (
                task_id TEXT NOT NULL,
                turn_index INTEGER NOT NULL,
                agent TEXT NOT NULL,
                model TEXT,
                models_used_json TEXT NOT NULL DEFAULT '{}',
                reasoning_effort TEXT,
                project_id TEXT,
                started_at TEXT NOT NULL,
                first_activity_at TEXT,
                ended_at TEXT,
                ttfa_ms INTEGER,
                duration_ms INTEGER,
                thinking_ms INTEGER,
                prompt_text TEXT,
                prompt_chars INTEGER NOT NULL DEFAULT 0,
                assistant_summary TEXT,
                llm_calls INTEGER NOT NULL DEFAULT 0,
                tool_calls INTEGER NOT NULL DEFAULT 0,
                tool_errors INTEGER NOT NULL DEFAULT 0,
                thrash INTEGER NOT NULL DEFAULT 0,
                had_question INTEGER NOT NULL DEFAULT 0,
                completed INTEGER NOT NULL DEFAULT 0,
                outcome TEXT NOT NULL DEFAULT 'unknown',
                error_text TEXT,
                categories_json TEXT NOT NULL DEFAULT '{}',
                tools_json TEXT NOT NULL DEFAULT '{}',
                input_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0,
                cache_read_tokens INTEGER NOT NULL DEFAULT 0,
                cache_write_tokens INTEGER NOT NULL DEFAULT 0,
                reasoning_tokens INTEGER NOT NULL DEFAULT 0,
                cost_usd REAL,
                PRIMARY KEY (task_id, turn_index)
            );
            CREATE INDEX IF NOT EXISTS idx_turn_metrics_agent_started
                ON turn_metrics(agent, started_at);
            CREATE INDEX IF NOT EXISTS idx_turn_metrics_started
                ON turn_metrics(started_at);

            CREATE TABLE IF NOT EXISTS token_usage (
                task_id TEXT PRIMARY KEY,
                agent TEXT NOT NULL,
                reported_model TEXT,
                models_used_json TEXT NOT NULL DEFAULT '{}',
                reasoning_effort TEXT,
                service_tier TEXT,
                llm_calls INTEGER NOT NULL DEFAULT 0,
                input_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0,
                cache_read_tokens INTEGER NOT NULL DEFAULT 0,
                cache_write_tokens INTEGER NOT NULL DEFAULT 0,
                reasoning_tokens INTEGER NOT NULL DEFAULT 0,
                thinking_duration_ms INTEGER NOT NULL DEFAULT 0,
                cost_usd REAL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS transcript_telemetry (
                task_id TEXT PRIMARY KEY,
                agent TEXT NOT NULL,
                native_path TEXT NOT NULL,
                file_size INTEGER NOT NULL DEFAULT 0,
                file_mtime_ns INTEGER NOT NULL DEFAULT 0,
                file_offset INTEGER NOT NULL DEFAULT 0,
                reported_model TEXT,
                models_used_json TEXT NOT NULL DEFAULT '{}',
                reasoning_effort TEXT,
                service_tier TEXT,
                llm_calls INTEGER NOT NULL DEFAULT 0,
                input_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0,
                cache_read_tokens INTEGER NOT NULL DEFAULT 0,
                cache_write_tokens INTEGER NOT NULL DEFAULT 0,
                reasoning_tokens INTEGER NOT NULL DEFAULT 0,
                thinking_duration_ms INTEGER NOT NULL DEFAULT 0,
                cost_usd REAL,
                samples_json TEXT NOT NULL DEFAULT '[]',
                seen_ids_json TEXT NOT NULL DEFAULT '{}',
                updated_at TEXT NOT NULL
            );
            """
        )

        # Idempotent schema v1 -> v2 column upgrades for pre-existing DBs
        _add_missing_columns(
            conn,
            "task_metrics",
            [
                ("project_name", "TEXT"),
                ("branch", "TEXT"),
                ("permission_mode", "TEXT"),
                ("source_kind", "TEXT NOT NULL DEFAULT 'hub'"),
                ("parent_task_id", "TEXT"),
                ("spawn_role", "TEXT"),
                ("spawn_kind", "TEXT"),
                ("spawn_depth", "INTEGER NOT NULL DEFAULT 0"),
                ("spawn_origin", "TEXT"),
                ("requested_model", "TEXT"),
                ("reported_model", "TEXT"),
                ("models_used_json", "TEXT NOT NULL DEFAULT '{}'"),
                ("reasoning_effort", "TEXT"),
                ("service_tier", "TEXT"),
                ("initial_prompt", "TEXT"),
                ("initial_prompt_chars", "INTEGER NOT NULL DEFAULT 0"),
                ("commit_sha", "TEXT"),
                ("pr_url", "TEXT"),
                ("startup_ms", "INTEGER"),
                ("wall_duration_ms", "INTEGER"),
                ("active_duration_ms", "INTEGER"),
                ("first_turn_ms", "INTEGER"),
                ("thinking_duration_ms", "INTEGER"),
                ("llm_calls", "INTEGER NOT NULL DEFAULT 0"),
                ("tools_json", "TEXT NOT NULL DEFAULT '{}'"),
                ("cache_write_tokens", "INTEGER NOT NULL DEFAULT 0"),
                ("reasoning_tokens", "INTEGER NOT NULL DEFAULT 0"),
                ("cost_usd", "REAL"),
                ("logged_signature", "TEXT NOT NULL DEFAULT ''"),
            ],
        )
        _add_missing_columns(
            conn,
            "turn_metrics",
            [
                ("models_used_json", "TEXT NOT NULL DEFAULT '{}'"),
                ("reasoning_effort", "TEXT"),
                ("thinking_ms", "INTEGER"),
                ("prompt_text", "TEXT"),
                ("prompt_chars", "INTEGER NOT NULL DEFAULT 0"),
                ("assistant_summary", "TEXT"),
                ("llm_calls", "INTEGER NOT NULL DEFAULT 0"),
                ("tools_json", "TEXT NOT NULL DEFAULT '{}'"),
                ("outcome", "TEXT NOT NULL DEFAULT 'unknown'"),
                ("error_text", "TEXT"),
                ("input_tokens", "INTEGER NOT NULL DEFAULT 0"),
                ("output_tokens", "INTEGER NOT NULL DEFAULT 0"),
                ("cache_read_tokens", "INTEGER NOT NULL DEFAULT 0"),
                ("cache_write_tokens", "INTEGER NOT NULL DEFAULT 0"),
                ("reasoning_tokens", "INTEGER NOT NULL DEFAULT 0"),
                ("cost_usd", "REAL"),
            ],
        )
        _add_missing_columns(
            conn,
            "token_usage",
            [
                ("models_used_json", "TEXT NOT NULL DEFAULT '{}'"),
                ("reasoning_effort", "TEXT"),
                ("service_tier", "TEXT"),
                ("llm_calls", "INTEGER NOT NULL DEFAULT 0"),
                ("cache_write_tokens", "INTEGER NOT NULL DEFAULT 0"),
                ("reasoning_tokens", "INTEGER NOT NULL DEFAULT 0"),
                ("thinking_duration_ms", "INTEGER NOT NULL DEFAULT 0"),
                ("cost_usd", "REAL"),
            ],
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_task_metrics_source_created ON task_metrics(source_kind, created_at)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_task_metrics_model_created ON task_metrics(model, created_at)"
        )
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', ?)",
            (SCHEMA_VERSION,),
        )
        _initialized_paths.add(key)


@contextmanager
def metrics_db():
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    conn = sqlite3.connect(str(path), timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    try:
        _ensure_schema(conn, path)
        try:
            if path.exists():
                os.chmod(path, 0o600)
        except OSError:
            pass
        with conn:
            yield conn
    finally:
        conn.close()


def reset_cache() -> None:
    """Reset in-process sync throttle and init cache (primarily for tests)."""
    global _last_sync_monotonic, _bg_last_result, _bg_last_error
    with _sync_lock:
        _last_sync_monotonic = 0.0
    with _init_lock:
        _initialized_paths.clear()
    with _bg_lock:
        _bg_last_result = None
        _bg_last_error = None


def start_background_sync(interval: float | None = None) -> threading.Thread:
    """Start the background metrics sync daemon thread (idempotent)."""
    global _bg_thread
    eff_interval = max(0.05, float(interval)) if interval is not None else BACKGROUND_SYNC_INTERVAL
    with _bg_lock:
        if _bg_thread is not None and _bg_thread.is_alive():
            return _bg_thread
        _bg_stop.clear()

        def _worker() -> None:
            global _bg_last_result, _bg_last_error
            while not _bg_stop.is_set():
                try:
                    res = sync(force=False)
                    with _bg_lock:
                        _bg_last_result = res
                        _bg_last_error = None
                except Exception as error:
                    safe_err = harness.redact(str(error))
                    with _bg_lock:
                        _bg_last_error = safe_err
                    logger.warning("Background performance.sync failed: %s", safe_err)
                finally:
                    getattr(harness, "close_db_pool", lambda: None)()
                if _bg_stop.wait(eff_interval):
                    break

        thread = threading.Thread(target=_worker, name="agent-hub-perf-sync", daemon=True)
        _bg_thread = thread
        thread.start()
        return thread


def stop_background_sync(timeout: float = 5.0) -> None:
    """Signal the background metrics sync daemon thread to exit and wait cleanly."""
    global _bg_thread
    with _bg_lock:
        thread = _bg_thread
        _bg_stop.set()
    if thread is not None and thread.is_alive():
        thread.join(timeout=max(0.1, float(timeout)))
    with _bg_lock:
        if _bg_thread is thread and (thread is None or not thread.is_alive()):
            _bg_thread = None


def background_sync_status() -> dict[str, Any]:
    """Return status metadata for the background performance sync thread."""
    with _bg_lock:
        running = bool(_bg_thread is not None and _bg_thread.is_alive())
        last_result = dict(_bg_last_result) if _bg_last_result is not None else None
        last_error = _bg_last_error
    return {
        "running": running,
        "interval_secs": BACKGROUND_SYNC_INTERVAL,
        "last_result": last_result,
        "last_error": last_error,
    }


# ---------------------------------------------------------------------------
# Multi-agent transcript telemetry extraction & incremental byte-offset scan
# ---------------------------------------------------------------------------


def extract_record_telemetry(agent: str, record: dict[str, Any]) -> dict[str, Any] | None:
    """Extract rich token, cost, model, effort, timing and dedup metadata from a native JSONL line.

    Returns ``None`` when the record carries no telemetry info.
    """
    if not isinstance(record, dict):
        return None

    if agent == "agy":
        inp = _int_or_zero(record.get("input_tokens"))
        out = _int_or_zero(record.get("output_tokens"))
        cache_read = _int_or_zero(record.get("cache_read_tokens"))
        cache_write = _int_or_zero(record.get("cache_write_tokens"))
        reasoning = _int_or_zero(record.get("reasoning_tokens"))
        model = record.get("model") if isinstance(record.get("model"), str) else None
        model_clean = model.strip() if model and model.strip() else None
        step_idx = record.get("step_index")
        is_planner = record.get("type") == "PLANNER_RESPONSE"
        if inp or out or cache_read or cache_write or reasoning or model_clean:
            return {
                "input_tokens": inp,
                "output_tokens": out,
                "cache_read_tokens": cache_read,
                "cache_write_tokens": cache_write,
                "reasoning_tokens": reasoning,
                "thinking_ms": _int_or_zero(record.get("thinking_duration_ms")),
                "cost_usd": _float_or_none(record.get("cost_usd")),
                "model": model_clean,
                "effort": None,
                "service_tier": None,
                "dedup_key": f"step:{step_idx}" if step_idx is not None else None,
                "cumulative": False,
                "is_llm_call": bool(inp or out or cache_read or is_planner),
                "timestamp": record.get("created_at") if isinstance(record.get("created_at"), str) else None,
                "source_kind": "agy",
            }
        return None

    if agent == "claude":
        rec_type = record.get("type")
        if rec_type == "attachment" and isinstance(record.get("attachment"), dict):
            att = record["attachment"]
            if att.get("type") == "model" and isinstance(att.get("identity"), dict):
                mid = att["identity"].get("modelId")
                if isinstance(mid, str) and mid.strip():
                    return {
                        "input_tokens": 0,
                        "output_tokens": 0,
                        "cache_read_tokens": 0,
                        "cache_write_tokens": 0,
                        "reasoning_tokens": 0,
                        "thinking_ms": 0,
                        "cost_usd": None,
                        "model": mid.strip(),
                        "effort": None,
                        "service_tier": None,
                        "dedup_key": None,
                        "cumulative": False,
                        "is_llm_call": False,
                        "timestamp": record.get("timestamp") if isinstance(record.get("timestamp"), str) else None,
                        "source_kind": "claude_attachment",
                    }
            return None

        if record.get("isSidechain"):
            return None
        msg = record.get("message") if isinstance(record.get("message"), dict) else {}
        usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else record.get("usage")
        model = msg.get("model") if isinstance(msg.get("model"), str) else (
            record.get("requestedModel") if isinstance(record.get("requestedModel"), str) else record.get("model")
        )
        model_clean = model.strip() if isinstance(model, str) and model.strip() else None
        effort = record.get("effort").strip() if isinstance(record.get("effort"), str) and record.get("effort").strip() else None
        thinking_ms = _int_or_zero(record.get("thinkingDurationMs"))
        if isinstance(usage, dict):
            cache_write = _int_or_zero(usage.get("cache_creation_input_tokens"))
            inp = _int_or_zero(usage.get("input_tokens")) + cache_write
            out = _int_or_zero(usage.get("output_tokens"))
            cache_read = _int_or_zero(usage.get("cache_read_input_tokens"))
            out_details = usage.get("output_tokens_details") if isinstance(usage.get("output_tokens_details"), dict) else {}
            reasoning = _int_or_zero(out_details.get("thinking_tokens") or out_details.get("reasoning_tokens"))
            tier = usage.get("service_tier") or usage.get("speed")
            service_tier = tier.strip() if isinstance(tier, str) and tier.strip() else None
            dedup_key = msg.get("id") or record.get("requestId")
            cost_usd = _float_or_none(record.get("costUSD") if "costUSD" in record else usage.get("cost_usd"))
            if inp or out or cache_read or cache_write or reasoning or thinking_ms or model_clean:
                return {
                    "input_tokens": inp,
                    "output_tokens": out,
                    "cache_read_tokens": cache_read,
                    "cache_write_tokens": cache_write,
                    "reasoning_tokens": reasoning,
                    "thinking_ms": thinking_ms,
                    "cost_usd": cost_usd,
                    "model": model_clean,
                    "effort": effort,
                    "service_tier": service_tier,
                    "dedup_key": str(dedup_key) if dedup_key else None,
                    "cumulative": False,
                    "is_llm_call": bool(inp or out or cache_read or cache_write),
                    "timestamp": record.get("timestamp") if isinstance(record.get("timestamp"), str) else None,
                    "source_kind": "claude_assistant",
                }
        return None

    if agent == "codex":
        rec_type = record.get("type")
        payload = record.get("payload") if isinstance(record.get("payload"), dict) else None
        ts = record.get("timestamp") if isinstance(record.get("timestamp"), str) else None

        if rec_type == "turn_context" and payload is not None:
            model = payload.get("model") if isinstance(payload.get("model"), str) else None
            effort = payload.get("effort") if isinstance(payload.get("effort"), str) else None
            model_clean = model.strip() if model and model.strip() else None
            effort_clean = effort.strip() if effort and effort.strip() else None
            if model_clean or effort_clean:
                return {
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cache_read_tokens": 0,
                    "cache_write_tokens": 0,
                    "reasoning_tokens": 0,
                    "thinking_ms": 0,
                    "cost_usd": None,
                    "model": model_clean,
                    "effort": effort_clean,
                    "service_tier": None,
                    "dedup_key": None,
                    "cumulative": False,
                    "is_llm_call": False,
                    "timestamp": ts,
                    "source_kind": "codex_context",
                }
            return None

        if rec_type == "token_usage_record" and payload is not None:
            usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else None
            if isinstance(usage, dict):
                inp = _int_or_zero(usage.get("input_tokens"))
                out = _int_or_zero(usage.get("output_tokens"))
                cache_read = _int_or_zero(usage.get("cached_input_tokens"))
                cache_write = _int_or_zero(usage.get("cache_write_input_tokens"))
                reasoning = _int_or_zero(usage.get("reasoning_output_tokens"))
                rid = payload.get("response_id")
                if inp or out or cache_read or cache_write or reasoning:
                    return {
                        "input_tokens": inp,
                        "output_tokens": out,
                        "cache_read_tokens": cache_read,
                        "cache_write_tokens": cache_write,
                        "reasoning_tokens": reasoning,
                        "thinking_ms": 0,
                        "cost_usd": None,
                        "model": payload.get("model").strip() if isinstance(payload.get("model"), str) and payload.get("model").strip() else None,
                        "effort": None,
                        "service_tier": None,
                        "dedup_key": f"resp:{rid}" if rid else None,
                        "cumulative": False,
                        "is_llm_call": True,
                        "timestamp": ts,
                        "source_kind": "codex_usage_record",
                    }
            return None

        if rec_type == "event_msg" and payload is not None and payload.get("type") == "token_count":
            info = payload.get("info")
            if isinstance(info, dict):
                total = info.get("total_token_usage")
                if isinstance(total, dict):
                    inp = _int_or_zero(total.get("input_tokens"))
                    out = _int_or_zero(total.get("output_tokens"))
                    cache_read = _int_or_zero(total.get("cached_input_tokens"))
                    cache_write = _int_or_zero(total.get("cache_write_input_tokens"))
                    reasoning = _int_or_zero(total.get("reasoning_output_tokens"))
                    if inp or out or cache_read or cache_write or reasoning:
                        return {
                            "input_tokens": inp,
                            "output_tokens": out,
                            "cache_read_tokens": cache_read,
                            "cache_write_tokens": cache_write,
                            "reasoning_tokens": reasoning,
                            "thinking_ms": 0,
                            "cost_usd": None,
                            "model": None,
                            "effort": None,
                            "service_tier": None,
                            "dedup_key": None,
                            "cumulative": True,
                            "is_llm_call": False,
                            "timestamp": ts,
                            "source_kind": "codex_token_count",
                        }
                last = info.get("last_token_usage")
                if isinstance(last, dict):
                    inp = _int_or_zero(last.get("input_tokens"))
                    out = _int_or_zero(last.get("output_tokens"))
                    cache_read = _int_or_zero(last.get("cached_input_tokens"))
                    cache_write = _int_or_zero(last.get("cache_write_input_tokens"))
                    reasoning = _int_or_zero(last.get("reasoning_output_tokens"))
                    if inp or out or cache_read or cache_write or reasoning:
                        return {
                            "input_tokens": inp,
                            "output_tokens": out,
                            "cache_read_tokens": cache_read,
                            "cache_write_tokens": cache_write,
                            "reasoning_tokens": reasoning,
                            "thinking_ms": 0,
                            "cost_usd": None,
                            "model": None,
                            "effort": None,
                            "service_tier": None,
                            "dedup_key": None,
                            "cumulative": False,
                            "is_llm_call": True,
                            "timestamp": ts,
                            "source_kind": "codex_last_token",
                        }
        return None

    if agent == "cmd":
        msg = record.get("message") if isinstance(record.get("message"), dict) else record
        usage = record.get("usage") if isinstance(record.get("usage"), dict) else msg.get("usage")
        model = record.get("model") if isinstance(record.get("model"), str) else msg.get("model")
        model_clean = model.strip() if isinstance(model, str) and model.strip() else None
        effort_val = record.get("effort") if isinstance(record.get("effort"), str) else msg.get("effort")
        effort = effort_val.strip() if isinstance(effort_val, str) and effort_val.strip() else None
        if isinstance(usage, dict):
            inp = _int_or_zero(usage.get("inputTokens") if "inputTokens" in usage else (usage.get("input_tokens") or usage.get("prompt_tokens")))
            out = _int_or_zero(usage.get("outputTokens") if "outputTokens" in usage else (usage.get("output_tokens") or usage.get("completion_tokens")))
            cache_read = _int_or_zero(
                usage.get("cacheReadTokens")
                if "cacheReadTokens" in usage
                else (usage.get("cache_read_input_tokens") or usage.get("cached_tokens"))
            )
            cache_write = _int_or_zero(
                usage.get("cacheWriteTokens") if "cacheWriteTokens" in usage else usage.get("cache_write_input_tokens")
            )
            reasoning = _int_or_zero(usage.get("reasoningTokens") if "reasoningTokens" in usage else usage.get("reasoning_tokens"))
            cost_usd = _float_or_none(usage.get("costUsd") if "costUsd" in usage else usage.get("cost_usd"))
            meta = msg.get("meta") if isinstance(msg.get("meta"), dict) else {}
            dedup_key = meta.get("messageId") or record.get("id")
            ts = record.get("timestamp") if isinstance(record.get("timestamp"), str) else None
            if inp or out or cache_read or cache_write or reasoning or cost_usd is not None or model_clean:
                return {
                    "input_tokens": inp,
                    "output_tokens": out,
                    "cache_read_tokens": cache_read,
                    "cache_write_tokens": cache_write,
                    "reasoning_tokens": reasoning,
                    "thinking_ms": 0,
                    "cost_usd": cost_usd,
                    "model": model_clean,
                    "effort": effort,
                    "service_tier": None,
                    "dedup_key": str(dedup_key) if dedup_key else None,
                    "cumulative": False,
                    "is_llm_call": bool(inp or out or cache_read or cost_usd is not None),
                    "timestamp": ts,
                    "source_kind": "cmd",
                }
        elif model_clean or effort:
            return {
                "input_tokens": 0,
                "output_tokens": 0,
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
                "reasoning_tokens": 0,
                "thinking_ms": 0,
                "cost_usd": None,
                "model": model_clean,
                "effort": effort,
                "service_tier": None,
                "dedup_key": None,
                "cumulative": False,
                "is_llm_call": False,
                "timestamp": record.get("timestamp") if isinstance(record.get("timestamp"), str) else None,
                "source_kind": "cmd",
            }
        return None

    return None


def extract_record_usage(agent: str, record: dict[str, Any]) -> dict[str, Any] | None:
    """Backwards-compatible 5-key usage projection for a single native JSONL line."""
    tel = extract_record_telemetry(agent, record)
    if not tel:
        return None
    if not (tel["input_tokens"] or tel["output_tokens"] or tel["cache_read_tokens"] or tel["model"]):
        return None
    return {
        "input_tokens": tel["input_tokens"],
        "output_tokens": tel["output_tokens"],
        "cache_read_tokens": tel["cache_read_tokens"],
        "model": tel["model"],
        "cumulative": tel["cumulative"],
    }


def record_transcript_usage(
    task_id: str,
    agent: str,
    *,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
    reasoning_tokens: int = 0,
    thinking_duration_ms: int = 0,
    cost_usd: float | None = None,
    model: str | None = None,
    reasoning_effort: str | None = None,
    service_tier: str | None = None,
    llm_calls: int = 0,
    models_used: dict[str, int] | None = None,
    cumulative: bool = False,
) -> None:
    """Persist token counts collected during incremental native transcript sync."""
    if not task_id or not agent:
        return
    if not (
        input_tokens
        or output_tokens
        or cache_read_tokens
        or cache_write_tokens
        or reasoning_tokens
        or thinking_duration_ms
        or cost_usd is not None
        or model
        or reasoning_effort
        or llm_calls
    ):
        return
    now = _utc_now()
    models_json = json.dumps(models_used or {}, sort_keys=True)
    try:
        with metrics_db() as db:
            existing = db.execute("SELECT models_used_json FROM token_usage WHERE task_id=?", (task_id,)).fetchone()
            merged_models: Counter[str] = Counter()
            if existing:
                prev_models = _json_loads(existing["models_used_json"], {})
                for k, v in prev_models.items():
                    merged_models[str(k)] += _int_or_zero(v)
            if models_used:
                for k, v in models_used.items():
                    merged_models[str(k)] += _int_or_zero(v)
            models_json = json.dumps(dict(merged_models), sort_keys=True)

            if cumulative:
                db.execute(
                    """
                    INSERT INTO token_usage(
                        task_id, agent, reported_model, models_used_json, reasoning_effort, service_tier,
                        llm_calls, input_tokens, output_tokens, cache_read_tokens,
                        cache_write_tokens, reasoning_tokens, thinking_duration_ms, cost_usd, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(task_id) DO UPDATE SET
                        reported_model = COALESCE(excluded.reported_model, token_usage.reported_model),
                        models_used_json = excluded.models_used_json,
                        reasoning_effort = COALESCE(excluded.reasoning_effort, token_usage.reasoning_effort),
                        service_tier = COALESCE(excluded.service_tier, token_usage.service_tier),
                        llm_calls = MAX(token_usage.llm_calls, excluded.llm_calls),
                        input_tokens = MAX(token_usage.input_tokens, excluded.input_tokens),
                        output_tokens = MAX(token_usage.output_tokens, excluded.output_tokens),
                        cache_read_tokens = MAX(token_usage.cache_read_tokens, excluded.cache_read_tokens),
                        cache_write_tokens = MAX(token_usage.cache_write_tokens, excluded.cache_write_tokens),
                        reasoning_tokens = MAX(token_usage.reasoning_tokens, excluded.reasoning_tokens),
                        thinking_duration_ms = MAX(token_usage.thinking_duration_ms, excluded.thinking_duration_ms),
                        cost_usd = COALESCE(MAX(COALESCE(token_usage.cost_usd, 0.0), COALESCE(excluded.cost_usd, 0.0)), token_usage.cost_usd, excluded.cost_usd),
                        updated_at = excluded.updated_at
                    """,
                    (
                        task_id, agent, model, models_json, reasoning_effort, service_tier,
                        llm_calls, input_tokens, output_tokens, cache_read_tokens,
                        cache_write_tokens, reasoning_tokens, thinking_duration_ms, cost_usd, now,
                    ),
                )
            else:
                db.execute(
                    """
                    INSERT INTO token_usage(
                        task_id, agent, reported_model, models_used_json, reasoning_effort, service_tier,
                        llm_calls, input_tokens, output_tokens, cache_read_tokens,
                        cache_write_tokens, reasoning_tokens, thinking_duration_ms, cost_usd, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(task_id) DO UPDATE SET
                        reported_model = COALESCE(excluded.reported_model, token_usage.reported_model),
                        models_used_json = excluded.models_used_json,
                        reasoning_effort = COALESCE(excluded.reasoning_effort, token_usage.reasoning_effort),
                        service_tier = COALESCE(excluded.service_tier, token_usage.service_tier),
                        llm_calls = token_usage.llm_calls + excluded.llm_calls,
                        input_tokens = token_usage.input_tokens + excluded.input_tokens,
                        output_tokens = token_usage.output_tokens + excluded.output_tokens,
                        cache_read_tokens = token_usage.cache_read_tokens + excluded.cache_read_tokens,
                        cache_write_tokens = token_usage.cache_write_tokens + excluded.cache_write_tokens,
                        reasoning_tokens = token_usage.reasoning_tokens + excluded.reasoning_tokens,
                        thinking_duration_ms = token_usage.thinking_duration_ms + excluded.thinking_duration_ms,
                        cost_usd = CASE
                            WHEN token_usage.cost_usd IS NULL AND excluded.cost_usd IS NULL THEN NULL
                            ELSE COALESCE(token_usage.cost_usd, 0.0) + COALESCE(excluded.cost_usd, 0.0)
                        END,
                        updated_at = excluded.updated_at
                    """,
                    (
                        task_id, agent, model, models_json, reasoning_effort, service_tier,
                        llm_calls, input_tokens, output_tokens, cache_read_tokens,
                        cache_write_tokens, reasoning_tokens, thinking_duration_ms, cost_usd, now,
                    ),
                )
    except Exception as error:
        logger.debug("Ignoring token usage write failure for %s: %s", task_id, error)


def _line_might_have_telemetry(agent: str, raw_line: bytes) -> bool:
    if agent == "agy":
        return b'"PLANNER_RESPONSE"' in raw_line or b'"input_tokens"' in raw_line
    if agent == "claude":
        return b'"usage"' in raw_line or b'"modelId"' in raw_line or b'"thinkingDurationMs"' in raw_line
    if agent == "codex":
        return b'"turn_context"' in raw_line or b'"token_count"' in raw_line or b'"token_usage_record"' in raw_line
    if agent == "cmd":
        return b'"usage"' in raw_line or b'"inputTokens"' in raw_line or b'"costUsd"' in raw_line or b'"model"' in raw_line
    return False


def _compact_samples(samples: list[list[Any]], limit: int = MAX_TRANSCRIPT_SAMPLES) -> list[list[Any]]:
    if len(samples) <= limit:
        return samples
    # Merge adjacent samples in pairs with matching (model, effort) first, else preserve evenly
    merged: list[list[Any]] = []
    for item in samples:
        if (
            merged
            and len(merged) + (len(samples) - len(merged)) > limit
            and merged[-1][1] == item[1]
            and merged[-1][2] == item[2]
        ):
            prev = merged[-1]
            for idx in range(3, 9):
                prev[idx] += item[idx]
            if prev[9] is not None or item[9] is not None:
                prev[9] = round((prev[9] or 0.0) + (item[9] or 0.0), 8)
            prev[10] += item[10]
        else:
            merged.append(list(item))
    if len(merged) <= limit:
        return merged
    # Coalesce pairs uniformly down to <= limit while preserving totals
    while len(merged) > limit:
        next_merged: list[list[Any]] = []
        for i in range(0, len(merged), 2):
            if i + 1 >= len(merged):
                next_merged.append(merged[i])
                break
            a, b = merged[i], merged[i + 1]
            c = list(a)
            for idx in range(3, 9):
                c[idx] += b[idx]
            if c[9] is not None or b[9] is not None:
                c[9] = round((c[9] or 0.0) + (b[9] or 0.0), 8)
            c[10] += b[10]
            next_merged.append(c)
        merged = next_merged
    return merged


def _scan_transcript_file(
    task_id: str,
    agent: str,
    native_path: str,
    prev_state: dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, bool]:
    """Incrementally scan a native transcript JSONL file by byte offset.

    Returns ``(updated_row_dict, changed)``. Never raises on malformed lines or missing files.
    """
    if not native_path:
        return None, False
    path = Path(native_path)
    try:
        st = path.stat()
    except OSError:
        return None, False
    if not path.is_file():
        return None, False

    size = int(st.st_size)
    mtime_ns = int(st.st_mtime_ns)

    if (
        prev_state
        and prev_state.get("native_path") == native_path
        and int(prev_state.get("file_size") or 0) == size
        and int(prev_state.get("file_mtime_ns") or 0) == mtime_ns
    ):
        return prev_state, False

    reset = (
        not prev_state
        or prev_state.get("native_path") != native_path
        or size < int(prev_state.get("file_offset") or 0)
    )

    if reset:
        offset = 0
        reported_model: str | None = None
        models_used: Counter[str] = Counter()
        reasoning_effort: str | None = None
        service_tier: str | None = None
        llm_calls = 0
        inp_total = 0
        out_total = 0
        cr_total = 0
        cw_total = 0
        reas_total = 0
        think_ms_total = 0
        cost_total: float | None = None
        samples: list[list[Any]] = []
        seen_ids: dict[str, list[Any]] = {}
        cum_stats = {"in": 0, "out": 0, "cr": 0, "cw": 0, "r": 0}
        has_usage_records = False
    else:
        assert prev_state is not None
        offset = int(prev_state.get("file_offset") or 0)
        reported_model = prev_state.get("reported_model")
        models_used = Counter(
            {str(k): _int_or_zero(v) for k, v in _json_loads(prev_state.get("models_used_json"), {}).items()}
        )
        reasoning_effort = prev_state.get("reasoning_effort")
        service_tier = prev_state.get("service_tier")
        llm_calls = _int_or_zero(prev_state.get("llm_calls"))
        inp_total = _int_or_zero(prev_state.get("input_tokens"))
        out_total = _int_or_zero(prev_state.get("output_tokens"))
        cr_total = _int_or_zero(prev_state.get("cache_read_tokens"))
        cw_total = _int_or_zero(prev_state.get("cache_write_tokens"))
        reas_total = _int_or_zero(prev_state.get("reasoning_tokens"))
        think_ms_total = _int_or_zero(prev_state.get("thinking_duration_ms"))
        cost_total = _float_or_none(prev_state.get("cost_usd"))
        samples = _json_loads(prev_state.get("samples_json"), [])
        raw_seen = _json_loads(prev_state.get("seen_ids_json"), {})
        seen_ids = {str(k): list(v) for k, v in raw_seen.items() if isinstance(v, list) and len(v) >= 7}
        meta_snap = raw_seen.get("__codex_cum__")
        if isinstance(meta_snap, list) and len(meta_snap) >= 6:
            cum_stats = {
                "in": _int_or_zero(meta_snap[0]),
                "out": _int_or_zero(meta_snap[1]),
                "cr": _int_or_zero(meta_snap[2]),
                "cw": _int_or_zero(meta_snap[3]),
                "r": _int_or_zero(meta_snap[4]),
            }
            has_usage_records = bool(meta_snap[5])
        else:
            cum_stats = {"in": 0, "out": 0, "cr": 0, "cw": 0, "r": 0}
            has_usage_records = llm_calls > 0 and agent == "codex"

    current_model = reported_model
    current_effort = reasoning_effort
    new_offset = offset

    try:
        with path.open("rb") as fh:
            if offset > 0:
                fh.seek(offset)
            while True:
                line = fh.readline()
                if not line:
                    break
                if not line.endswith(b"\n") and size > fh.tell():
                    break
                if not line.endswith(b"\n"):
                    # Wait for complete JSONL line if writer is mid-line
                    break
                new_offset = fh.tell()
                if not _line_might_have_telemetry(agent, line):
                    continue
                try:
                    record = json.loads(line.decode("utf-8", errors="replace"))
                except (ValueError, TypeError):
                    continue
                tel = extract_record_telemetry(agent, record)
                if not tel:
                    continue

                if tel.get("model"):
                    norm = normalize_model_id(agent, tel["model"])
                    if norm:
                        current_model = norm
                        reported_model = norm
                if tel.get("effort"):
                    current_effort = tel["effort"]
                    reasoning_effort = tel["effort"]
                if tel.get("service_tier"):
                    service_tier = tel["service_tier"]

                if tel["cumulative"]:
                    cum_stats["in"] = max(cum_stats["in"], tel["input_tokens"])
                    cum_stats["out"] = max(cum_stats["out"], tel["output_tokens"])
                    cum_stats["cr"] = max(cum_stats["cr"], tel["cache_read_tokens"])
                    cum_stats["cw"] = max(cum_stats["cw"], tel["cache_write_tokens"])
                    cum_stats["r"] = max(cum_stats["r"], tel["reasoning_tokens"])
                    continue

                if tel.get("source_kind") == "codex_usage_record":
                    has_usage_records = True

                # Deduplicate repeated streaming records sharing the same message/response ID
                d_inp = tel["input_tokens"]
                d_out = tel["output_tokens"]
                d_cr = tel["cache_read_tokens"]
                d_cw = tel["cache_write_tokens"]
                d_r = tel["reasoning_tokens"]
                d_think = tel["thinking_ms"]
                d_cost = tel["cost_usd"]
                d_calls = 1 if tel["is_llm_call"] else 0

                dedup_key = tel.get("dedup_key")
                if dedup_key:
                    prev_vals = seen_ids.get(dedup_key)
                    if prev_vals is not None:
                        d_inp = max(0, d_inp - _int_or_zero(prev_vals[0]))
                        d_out = max(0, d_out - _int_or_zero(prev_vals[1]))
                        d_cr = max(0, d_cr - _int_or_zero(prev_vals[2]))
                        d_cw = max(0, d_cw - _int_or_zero(prev_vals[3]))
                        d_r = max(0, d_r - _int_or_zero(prev_vals[4]))
                        d_think = max(0, d_think - _int_or_zero(prev_vals[5]))
                        prev_cost = _float_or_none(prev_vals[6])
                        if d_cost is not None and prev_cost is not None:
                            d_cost = max(0.0, d_cost - prev_cost)
                        d_calls = 0
                        seen_ids[dedup_key] = [
                            max(_int_or_zero(prev_vals[0]), tel["input_tokens"]),
                            max(_int_or_zero(prev_vals[1]), tel["output_tokens"]),
                            max(_int_or_zero(prev_vals[2]), tel["cache_read_tokens"]),
                            max(_int_or_zero(prev_vals[3]), tel["cache_write_tokens"]),
                            max(_int_or_zero(prev_vals[4]), tel["reasoning_tokens"]),
                            max(_int_or_zero(prev_vals[5]), tel["thinking_ms"]),
                            max(prev_cost, tel["cost_usd"]) if (prev_cost is not None and tel["cost_usd"] is not None) else (tel["cost_usd"] if tel["cost_usd"] is not None else prev_cost),
                        ]
                    else:
                        seen_ids[dedup_key] = [
                            tel["input_tokens"],
                            tel["output_tokens"],
                            tel["cache_read_tokens"],
                            tel["cache_write_tokens"],
                            tel["reasoning_tokens"],
                            tel["thinking_ms"],
                            tel["cost_usd"],
                        ]
                        if len(seen_ids) > MAX_SEEN_IDS:
                            # Evict oldest non-special key
                            for old_key in list(seen_ids.keys()):
                                if not old_key.startswith("__"):
                                    seen_ids.pop(old_key, None)
                                    if len(seen_ids) <= MAX_SEEN_IDS:
                                        break

                if not (d_inp or d_out or d_cr or d_cw or d_r or d_think or d_calls or (d_cost is not None and d_cost > 0)):
                    continue

                inp_total += d_inp
                out_total += d_out
                cr_total += d_cr
                cw_total += d_cw
                reas_total += d_r
                think_ms_total += d_think
                llm_calls += d_calls
                if d_cost is not None:
                    cost_total = round((cost_total or 0.0) + d_cost, 8)

                sample_model = normalize_model_id(agent, tel.get("model")) or current_model
                if sample_model and d_calls:
                    models_used[sample_model] += d_calls

                samples.append([
                    tel.get("timestamp") or "",
                    sample_model or "",
                    current_effort or "",
                    d_inp,
                    d_out,
                    d_cr,
                    d_cw,
                    d_r,
                    d_think,
                    round(d_cost, 8) if d_cost is not None else None,
                    d_calls,
                ])
    except OSError as error:
        logger.debug("Skipping transcript %s: %s", native_path, error)
        return prev_state, False

    # Codex fallback: if a rollout has token_count cumulative snapshots but no token_usage_record
    final_inp = inp_total
    final_out = out_total
    final_cr = cr_total
    final_cw = cw_total
    final_r = reas_total
    if agent == "codex" and not has_usage_records and any(cum_stats.values()):
        final_inp = cum_stats["in"]
        final_out = cum_stats["out"]
        final_cr = cum_stats["cr"]
        final_cw = cum_stats["cw"]
        final_r = cum_stats["r"]

    if agent == "codex":
        seen_ids["__codex_cum__"] = [
            cum_stats["in"],
            cum_stats["out"],
            cum_stats["cr"],
            cum_stats["cw"],
            cum_stats["r"],
            int(has_usage_records),
            None,
        ]

    samples = _compact_samples(samples)
    dominant_model = max(models_used.items(), key=lambda kv: kv[1])[0] if models_used else reported_model
    now_iso = _utc_now()
    row = {
        "task_id": task_id,
        "agent": agent,
        "native_path": native_path,
        "file_size": size,
        "file_mtime_ns": mtime_ns,
        "file_offset": new_offset,
        "reported_model": dominant_model,
        "models_used_json": json.dumps(dict(models_used), sort_keys=True),
        "reasoning_effort": reasoning_effort,
        "service_tier": service_tier,
        "llm_calls": llm_calls,
        "input_tokens": final_inp,
        "output_tokens": final_out,
        "cache_read_tokens": final_cr,
        "cache_write_tokens": final_cw,
        "reasoning_tokens": final_r,
        "thinking_duration_ms": think_ms_total,
        "cost_usd": round(cost_total, 6) if cost_total is not None else None,
        "samples_json": json.dumps(samples, separators=(",", ":")),
        "seen_ids_json": json.dumps(seen_ids, separators=(",", ":")),
        "updated_at": now_iso,
    }
    return row, True


def _sync_transcripts(
    tasks: list[dict[str, Any]],
    transcript_map: dict[str, dict[str, Any]],
    *,
    force_rescan: bool = False,
    max_scan_seconds: float | None = DEFAULT_TRANSCRIPT_SCAN_BUDGET_S,
) -> dict[str, dict[str, Any]]:
    """Scan new/changed transcript files outside harness.db() and persist updates."""
    ordered = sorted(
        tasks,
        key=lambda t: (
            t.get("last_activity_at")
            or t.get("finished_at")
            or t.get("started_at")
            or t.get("created_at")
            or ""
        ),
        reverse=True,
    )
    deadline = (time.monotonic() + max_scan_seconds) if max_scan_seconds is not None else None
    updates: list[dict[str, Any]] = []

    for task in ordered:
        native_path = (task.get("native_path") or "").strip()
        if not native_path:
            continue
        if deadline is not None and time.monotonic() > deadline:
            break
        tid = task["id"]
        agent = str(task.get("agent") or "").lower()
        prev = None if force_rescan else transcript_map.get(tid)
        row, changed = _scan_transcript_file(tid, agent, native_path, prev)
        if row and changed:
            updates.append(row)
            transcript_map[tid] = row

    if updates:
        with metrics_db() as mdb:
            mdb.executemany(
                """
                INSERT OR REPLACE INTO transcript_telemetry(
                    task_id, agent, native_path, file_size, file_mtime_ns, file_offset,
                    reported_model, models_used_json, reasoning_effort, service_tier,
                    llm_calls, input_tokens, output_tokens, cache_read_tokens,
                    cache_write_tokens, reasoning_tokens, thinking_duration_ms, cost_usd,
                    samples_json, seen_ids_json, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                [
                    (
                        u["task_id"], u["agent"], u["native_path"], u["file_size"], u["file_mtime_ns"], u["file_offset"],
                        u["reported_model"], u["models_used_json"], u["reasoning_effort"], u["service_tier"],
                        u["llm_calls"], u["input_tokens"], u["output_tokens"], u["cache_read_tokens"],
                        u["cache_write_tokens"], u["reasoning_tokens"], u["thinking_duration_ms"], u["cost_usd"],
                        u["samples_json"], u["seen_ids_json"], u["updated_at"],
                    )
                    for u in updates
                ],
            )
    return transcript_map


# ---------------------------------------------------------------------------
# Event -> Turn segmentation & task metric computation
# ---------------------------------------------------------------------------


def _classify_event(row: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Return (kind, detail) for a harness `events` row (projected or raw)."""
    stream = row.get("stream") or ""

    if stream == "input":
        raw_text = row.get("short_text") if "short_text" in row else (row.get("text") or "")
        prompt_text, prompt_chars = _clean_prompt_text(raw_text, MAX_TURN_PROMPT_CHARS)
        raw_len = _int_or_zero(row.get("text_len"))
        if raw_len > prompt_chars and prompt_text:
            prompt_chars = raw_len
        return "user", {"text": prompt_text, "chars": prompt_chars}

    if stream == "system":
        text = row.get("short_text") if "short_text" in row else (row.get("text") or "")
        if ERROR_TEXT_RE.search(text):
            return "error", {"source": "system", "error_text": _clean_summary_text(text, 240)}
        if "Process exited with code 0" in text:
            return "system_ok", {}
        return "system", {}

    if stream == "native":
        if "n_role" in row:
            role = row.get("n_role")
            if role == "user":
                raw_text = row.get("n_text") or ""
                prompt_text, prompt_chars = _clean_prompt_text(raw_text, MAX_TURN_PROMPT_CHARS)
                raw_len = _int_or_zero(row.get("n_text_len"))
                if raw_len > prompt_chars and prompt_text:
                    prompt_chars = raw_len
                return "user", {"text": prompt_text, "chars": prompt_chars}
            if role == "assistant":
                return "assistant", {"text": _clean_summary_text(row.get("n_text"), MAX_ASSISTANT_SUMMARY_CHARS)}
            if role == "activity":
                category = str(row.get("n_cat") or row.get("n_cls") or "Command")
                tool = str(row.get("n_tool") or row.get("n_ftool") or "tool")
                status = str(row.get("n_status") or "").lower()
                is_error = bool(status in {"error", "failed"} or row.get("n_err"))
                is_question = category == "Question" or tool in {"ask_question", "prompt_user", "question"}
                err_txt = _clean_summary_text(row.get("n_err_text"), 240) if is_error else None
                return "tool", {
                    "category": category,
                    "tool": tool,
                    "error": is_error,
                    "error_text": err_txt,
                    "question": is_question,
                }
            return "other", {}

        text = row.get("text") or ""
        try:
            payload = json.loads(text)
        except (ValueError, TypeError):
            return "other", {}
        if not isinstance(payload, dict):
            return "other", {}
        role = payload.get("role")
        if role == "user":
            prompt_text, prompt_chars = _clean_prompt_text(payload.get("text"), MAX_TURN_PROMPT_CHARS)
            return "user", {"text": prompt_text, "chars": prompt_chars}
        if role == "assistant":
            return "assistant", {"text": _clean_summary_text(payload.get("text"), MAX_ASSISTANT_SUMMARY_CHARS)}
        if role == "activity":
            act = payload.get("activity") if isinstance(payload.get("activity"), dict) else {}
            category = str(act.get("category") or act.get("classification") or "Command")
            tool = str(act.get("tool") or act.get("full_tool") or "tool")
            status = str(act.get("status") or "").lower()
            raw_err = act.get("error") or payload.get("error")
            is_error = bool(status in {"error", "failed"} or raw_err)
            is_question = category == "Question" or tool in {"ask_question", "prompt_user", "question"}
            err_txt = _clean_summary_text(str(raw_err), 240) if (is_error and raw_err) else None
            return "tool", {
                "category": category,
                "tool": tool,
                "error": is_error,
                "error_text": err_txt,
                "question": is_question,
            }
        return "other", {}

    if stream == "agent":
        text = row.get("short_text") if "short_text" in row else (row.get("text") or "")
        if ERROR_TEXT_RE.search(text):
            return "error", {"source": "agent", "error_text": _clean_summary_text(text, 240)}
        stripped = text.strip()
        if stripped.startswith("{") and ('"status":"ERROR"' in stripped or '"status": "ERROR"' in stripped or '"is_error":true' in stripped or '"is_error": true' in stripped):
            return "error", {"source": "agent", "error_text": _clean_summary_text(stripped, 240)}
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                obj = json.loads(stripped)
            except (ValueError, TypeError):
                obj = None
            if isinstance(obj, dict):
                res = obj.get("result")
                if isinstance(res, dict) and (res.get("status") == "ERROR" or res.get("error")):
                    return "error", {"source": "agent", "error_text": _clean_summary_text(str(res.get("error") or stripped), 240)}
                if obj.get("is_error") or obj.get("error"):
                    return "error", {"source": "agent", "error_text": _clean_summary_text(str(obj.get("error") or stripped), 240)}
        return "agent_output", {}

    return "other", {}


def _finalize_turn(
    turn: dict[str, Any],
    task: dict[str, Any],
    next_turn_start: dt.datetime | None,
    is_last_turn: bool,
    default_model: str | None,
    default_effort: str | None,
) -> dict[str, Any]:
    start_dt = turn["start_dt"]
    first_dt = turn["first_activity_dt"]
    end_dt = turn["end_dt"]

    # If tools/work occurred after an intermediate assistant note, extend end_dt to the last work timestamp.
    if end_dt is not None and turn["last_work_dt"] is not None and turn["last_work_dt"] > end_dt:
        end_dt = turn["last_work_dt"]
    if end_dt is None and turn["last_event_dt"] is not None:
        end_dt = turn["last_event_dt"]
    if end_dt is None and next_turn_start is None:
        finished_dt = _parse_ts(task.get("finished_at"))
        if finished_dt is not None and start_dt is not None and finished_dt >= start_dt:
            end_dt = finished_dt

    ttfa_ms = _diff_ms(start_dt, first_dt, cap_ms=MAX_TTFA_MS)
    duration_ms = _diff_ms(start_dt, end_dt, cap_ms=MAX_TURN_DURATION_MS)
    thrash = int(
        turn["tool_calls"] >= 20
        or turn["max_consecutive_same"] >= 4
        or turn["tool_errors"] >= 3
    )
    status = str(task.get("status") or "").lower()
    completed = int(
        turn["has_assistant"]
        or (next_turn_start is None and status == "finished" and (task.get("exit_code") in (None, 0)))
    )

    if turn["had_question"]:
        outcome = "question"
    elif is_last_turn and status == "failed":
        outcome = "error"
    elif is_last_turn and status == "stopped":
        outcome = "interrupted"
    elif is_last_turn and status in ACTIVE_STATUSES and not completed:
        outcome = "pending"
    elif completed:
        outcome = "completed"
    elif turn["tool_errors"] > 0:
        outcome = "error"
    else:
        outcome = "no_response"

    models_used = dict(turn["models_used"])
    turn_model = default_model
    if models_used:
        turn_model = max(models_used.items(), key=lambda item: item[1])[0]

    return {
        "turn_index": turn["turn_index"],
        "model": turn_model,
        "models_used": models_used,
        "reasoning_effort": turn["effort"] or default_effort,
        "started_at": turn["started_at"],
        "first_activity_at": turn["first_activity_at"],
        "ended_at": _format_iso(end_dt),
        "end_dt": end_dt,
        "ttfa_ms": ttfa_ms,
        "duration_ms": duration_ms,
        "thinking_ms": turn["thinking_ms"] if turn["thinking_ms"] > 0 else None,
        "prompt_text": turn["prompt_text"],
        "prompt_chars": turn["prompt_chars"],
        "assistant_summary": turn["assistant_summary"],
        "llm_calls": turn["llm_calls"],
        "tool_calls": turn["tool_calls"],
        "tool_errors": turn["tool_errors"],
        "thrash": thrash,
        "had_question": int(turn["had_question"]),
        "completed": completed,
        "outcome": outcome,
        "error_text": turn["error_text"],
        "categories": dict(turn["categories"]),
        "tools": dict(turn["tools"].most_common(20)),
        "input_tokens": turn["input_tokens"],
        "output_tokens": turn["output_tokens"],
        "cache_read_tokens": turn["cache_read_tokens"],
        "cache_write_tokens": turn["cache_write_tokens"],
        "reasoning_tokens": turn["reasoning_tokens"],
        "cost_usd": round(turn["cost_usd"], 6) if turn["cost_usd"] is not None else None,
    }


def _attribute_samples_to_turns(
    turns_raw: list[dict[str, Any]],
    samples: list[list[Any]],
    agent: str,
) -> None:
    if not turns_raw or not samples:
        return
    turn_starts = [t["start_dt"] for t in turns_raw]

    for sample in samples:
        if not isinstance(sample, list) or len(sample) < 11:
            continue
        ts_dt = _parse_ts(sample[0])
        target_idx = 0
        if ts_dt is not None:
            for idx, st in enumerate(turn_starts):
                if st is not None and ts_dt >= (st - dt.timedelta(seconds=2)):
                    target_idx = idx
        t = turns_raw[target_idx]
        s_model = normalize_model_id(agent, sample[1]) if sample[1] else None
        s_effort = str(sample[2]).strip() if sample[2] else None
        s_calls = _int_or_zero(sample[10])
        if s_model and s_calls:
            t["models_used"][s_model] += s_calls
        if s_effort:
            t["effort"] = s_effort
        t["input_tokens"] += _int_or_zero(sample[3])
        t["output_tokens"] += _int_or_zero(sample[4])
        t["cache_read_tokens"] += _int_or_zero(sample[5])
        t["cache_write_tokens"] += _int_or_zero(sample[6])
        t["reasoning_tokens"] += _int_or_zero(sample[7])
        t["thinking_ms"] += _int_or_zero(sample[8])
        s_cost = _float_or_none(sample[9])
        if s_cost is not None:
            t["cost_usd"] = (t["cost_usd"] or 0.0) + s_cost
        t["llm_calls"] += s_calls


def compute_task_metrics(
    task: dict[str, Any],
    events: list[dict[str, Any]],
    deliveries: list[dict[str, Any]],
    token_row: dict[str, Any] | None = None,
    transcript_row: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Compute one `task_metrics` row and its `turn_metrics` rows from raw DB rows."""
    agent = str(task.get("agent") or "unknown").lower()
    turns_raw: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None

    def start_turn(
        ts_str: str,
        ts_dt: dt.datetime | None,
        prompt_text: str | None = None,
        prompt_chars: int = 0,
    ) -> dict[str, Any]:
        nonlocal current
        turn = {
            "turn_index": len(turns_raw),
            "started_at": ts_str,
            "start_dt": ts_dt,
            "first_activity_at": None,
            "first_activity_dt": None,
            "end_dt": None,
            "last_event_dt": None,
            "last_work_dt": None,
            "prompt_text": prompt_text,
            "prompt_chars": prompt_chars,
            "assistant_summary": None,
            "error_text": None,
            "tool_calls": 0,
            "tool_errors": 0,
            "had_question": False,
            "has_assistant": False,
            "categories": Counter(),
            "tools": Counter(),
            "last_sig": None,
            "consecutive_same": 0,
            "max_consecutive_same": 0,
            "had_any_activity": False,
            "models_used": Counter(),
            "effort": None,
            "llm_calls": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
            "reasoning_tokens": 0,
            "thinking_ms": 0,
            "cost_usd": None,
        }
        turns_raw.append(turn)
        current = turn
        return turn

    initial_clean, initial_chars = _clean_prompt_text(task.get("prompt"), MAX_INITIAL_PROMPT_CHARS)

    for ev in events:
        kind, detail = _classify_event(ev)
        ts_str = ev.get("created_at") or task.get("started_at") or task.get("created_at") or _utc_now()
        ts_dt = _parse_ts(ts_str)

        if kind == "user":
            u_text = detail.get("text")
            u_chars = _int_or_zero(detail.get("chars"))
            # Avoid double-counting paired `input` + `native` user echoes at turn start.
            if (
                current is not None
                and not current["had_any_activity"]
                and current["start_dt"] is not None
                and ts_dt is not None
                and abs((ts_dt - current["start_dt"]).total_seconds() * 1000.0) <= USER_ECHO_DEDUP_MS
            ):
                if u_text and (not current["prompt_text"] or u_chars > current["prompt_chars"]):
                    current["prompt_text"] = u_text
                    current["prompt_chars"] = u_chars
                continue
            start_turn(ts_str, ts_dt, u_text, u_chars)
            continue

        if current is None:
            init_ts = task.get("started_at") or task.get("created_at") or ts_str
            turn_prompt, turn_chars = _clean_prompt_text(task.get("prompt"), MAX_TURN_PROMPT_CHARS)
            start_turn(init_ts, _parse_ts(init_ts), turn_prompt, turn_chars)

        assert current is not None
        if ts_dt is not None:
            current["last_event_dt"] = ts_dt

        if kind in {"tool", "assistant", "agent_output"}:
            current["had_any_activity"] = True
            if ts_dt is not None:
                current["last_work_dt"] = ts_dt
            if current["first_activity_dt"] is None and ts_dt is not None:
                current["first_activity_dt"] = ts_dt
                current["first_activity_at"] = ts_str

        if kind == "tool":
            cat = detail["category"]
            tool = detail["tool"]
            current["tool_calls"] += 1
            current["categories"][cat] += 1
            current["tools"][tool] += 1
            sig = (cat, tool)
            if sig == current["last_sig"]:
                current["consecutive_same"] += 1
            else:
                current["last_sig"] = sig
                current["consecutive_same"] = 1
            if current["consecutive_same"] > current["max_consecutive_same"]:
                current["max_consecutive_same"] = current["consecutive_same"]
            if detail.get("error"):
                current["tool_errors"] += 1
                if not current["error_text"] and detail.get("error_text"):
                    current["error_text"] = detail["error_text"]
            if detail.get("question"):
                current["had_question"] = True
        elif kind == "assistant":
            current["has_assistant"] = True
            current["end_dt"] = ts_dt
            if detail.get("text"):
                current["assistant_summary"] = detail["text"]
        elif kind == "error":
            current["had_any_activity"] = True
            current["tool_errors"] += 1
            if not current["error_text"] and detail.get("error_text"):
                current["error_text"] = detail["error_text"]
            if current["first_activity_dt"] is None and ts_dt is not None:
                current["first_activity_dt"] = ts_dt
                current["first_activity_at"] = ts_str

    # Even a task with zero events represents 1 attempted turn if it ran/finished/failed.
    if not turns_raw and (task.get("started_at") or task.get("status") in {"finished", "failed", "stopped"}):
        init_ts = task.get("started_at") or task.get("created_at") or _utc_now()
        turn_prompt, turn_chars = _clean_prompt_text(task.get("prompt"), MAX_TURN_PROMPT_CHARS)
        start_turn(init_ts, _parse_ts(init_ts), turn_prompt, turn_chars)

    # Backfill turn 0 prompt if first user event lacked text, or initial_prompt if tasks.prompt was blank
    if turns_raw and not turns_raw[0]["prompt_text"] and initial_clean:
        turns_raw[0]["prompt_text"] = initial_clean[:MAX_TURN_PROMPT_CHARS] + (
            "…" if len(initial_clean) > MAX_TURN_PROMPT_CHARS else ""
        )
        turns_raw[0]["prompt_chars"] = initial_chars
    elif turns_raw and not initial_clean and turns_raw[0]["prompt_text"]:
        initial_clean = turns_raw[0]["prompt_text"]
        initial_chars = turns_raw[0]["prompt_chars"]

    # Resolve model, effort, tier, tokens, cost from task settings + transcript_telemetry + token_usage
    turn_settings = _json_loads(task.get("last_turn_settings"), {})
    requested_model_raw = (task.get("model") or "").strip() or (
        str(turn_settings.get("model")).strip() if isinstance(turn_settings.get("model"), str) else ""
    )
    requested_model = normalize_model_id(agent, requested_model_raw)

    reported_raw = None
    tr_models = _json_loads((transcript_row or {}).get("models_used_json"), {})
    if tr_models:
        reported_raw = max(tr_models.items(), key=lambda kv: _int_or_zero(kv[1]))[0]
    elif transcript_row and transcript_row.get("reported_model"):
        reported_raw = str(transcript_row["reported_model"]).strip()
    elif token_row:
        tok_models = _json_loads(token_row.get("models_used_json"), {})
        if tok_models:
            reported_raw = max(tok_models.items(), key=lambda kv: _int_or_zero(kv[1]))[0]
        elif token_row.get("reported_model"):
            reported_raw = str(token_row["reported_model"]).strip()
    reported_model = normalize_model_id(agent, reported_raw)

    effective_model = _resolve_canonical_model(agent, requested_model, reported_model)

    reasoning_effort = (
        (str(task.get("reasoning_effort") or "").strip() or None)
        or (str(turn_settings.get("reasoning_effort") or "").strip() or None)
        or (str((transcript_row or {}).get("reasoning_effort") or "").strip() or None)
        or (str((token_row or {}).get("reasoning_effort") or "").strip() or None)
    )
    service_tier = (
        (str(task.get("service_tier") or "").strip() or None)
        or (str((transcript_row or {}).get("service_tier") or "").strip() or None)
        or (str((token_row or {}).get("service_tier") or "").strip() or None)
    )

    samples: list[list[Any]] = []
    if transcript_row:
        samples = _json_loads(transcript_row.get("samples_json"), [])
        _attribute_samples_to_turns(turns_raw, samples, agent)

    turns: list[dict[str, Any]] = []
    for idx, raw in enumerate(turns_raw):
        next_start = turns_raw[idx + 1]["start_dt"] if idx + 1 < len(turns_raw) else None
        turns.append(
            _finalize_turn(
                raw,
                task,
                next_start,
                is_last_turn=(idx == len(turns_raw) - 1),
                default_model=effective_model,
                default_effort=reasoning_effort,
            )
        )

    turn_durations = [t["duration_ms"] for t in turns if t["duration_ms"] is not None]
    ttfas = [t["ttfa_ms"] for t in turns if t["ttfa_ms"] is not None]
    all_categories: Counter[str] = Counter()
    all_tools: Counter[str] = Counter()
    for t in turns:
        all_categories.update(t["categories"])
        all_tools.update(t["tools"])

    # Delivery timing & reliability from conversation_requests + conversation_queue
    queue_waits: list[int] = []
    delivery_total = 0
    delivery_failed = 0
    delivery_uncertain = 0
    for d in deliveries:
        delivery_total += 1
        dstatus = str(d.get("status") or "").lower()
        if dstatus == "failed":
            delivery_failed += 1
        elif dstatus == "uncertain":
            delivery_uncertain += 1
        wait_ms = _diff_ms(_parse_ts(d.get("created_at")), _parse_ts(d.get("delivered_at")), cap_ms=MAX_QUEUE_WAIT_MS)
        if wait_ms is not None:
            queue_waits.append(wait_ms)

    # Task duration math:
    # - active_duration_ms = sum of all turn durations (accurate across follow-up turns)
    # - wall_duration_ms = span from earliest start (started_at / turn 0 start) to latest end
    #   (max of finished_at and last turn end, or last_activity_at fallback), guaranteed >= active_duration_ms.
    created_dt = _parse_ts(task.get("created_at"))
    started_dt = _parse_ts(task.get("started_at"))
    finished_dt = _parse_ts(task.get("finished_at"))
    last_act_dt = _parse_ts(task.get("last_activity_at"))

    first_turn_start = turns_raw[0]["start_dt"] if turns_raw else None
    last_turn_end = turns[-1]["end_dt"] if turns else None

    start_candidates = [d for d in (started_dt, first_turn_start) if d is not None]
    start_ref = min(start_candidates) if start_candidates else created_dt

    end_candidates = [d for d in (finished_dt, last_turn_end) if d is not None]
    end_ref = max(end_candidates) if end_candidates else last_act_dt

    active_duration_ms = sum(turn_durations) if turn_durations else None
    first_turn_ms = turns[0]["duration_ms"] if turns else None
    wall_duration_ms = _diff_ms(start_ref, end_ref, cap_ms=MAX_WALL_DURATION_MS)
    if wall_duration_ms is not None and active_duration_ms is not None and wall_duration_ms < active_duration_ms:
        wall_duration_ms = active_duration_ms
    task_duration_ms = wall_duration_ms if wall_duration_ms is not None else active_duration_ms
    startup_ms = _diff_ms(created_dt, started_dt or first_turn_start, cap_ms=MAX_QUEUE_WAIT_MS)

    read_only = int(bool(task.get("read_only", 1)))
    commit_sha = (task.get("commit_sha") or "").strip()
    base_sha = (task.get("base_commit_sha") or "").strip()
    pr_url = (task.get("pr_url") or "").strip()
    shipped = int(not read_only and (bool(pr_url) or (bool(commit_sha) and commit_sha != base_sha)))

    error_text = (task.get("error") or "").strip()
    import_error = (task.get("import_error") or "").strip()
    blocked = int(str(task.get("native_activity") or "") == "blocked")
    title = (task.get("title") or "").strip()
    if not title:
        prompt_flat = " ".join(str(initial_clean or task.get("prompt") or "").split())
        title = prompt_flat[:140] + ("…" if len(prompt_flat) > 140 else "")

    question_count = sum(1 for t in turns if t["had_question"])
    if task.get("pending_prompt") and question_count == 0:
        question_count = 1

    # Prefer deduplicated transcript_telemetry totals; fallback to live token_usage
    use_src = transcript_row if (transcript_row and (
        _int_or_zero(transcript_row.get("input_tokens"))
        or _int_or_zero(transcript_row.get("output_tokens"))
        or _int_or_zero(transcript_row.get("cache_read_tokens"))
        or _int_or_zero(transcript_row.get("llm_calls"))
    )) else token_row

    input_tokens = _int_or_zero((use_src or {}).get("input_tokens"))
    output_tokens = _int_or_zero((use_src or {}).get("output_tokens"))
    cache_read_tokens = _int_or_zero((use_src or {}).get("cache_read_tokens"))
    cache_write_tokens = _int_or_zero((use_src or {}).get("cache_write_tokens"))
    reasoning_tokens = _int_or_zero((use_src or {}).get("reasoning_tokens"))
    thinking_duration_ms = _int_or_zero((use_src or {}).get("thinking_duration_ms"))
    llm_calls = _int_or_zero((use_src or {}).get("llm_calls"))
    cost_usd = _float_or_none((use_src or {}).get("cost_usd"))
    models_used = _json_loads((use_src or {}).get("models_used_json"), {})
    if not models_used and effective_model and llm_calls:
        models_used = {effective_model: llm_calls}

    source_kind = _classify_source_kind(task)
    branch = (task.get("branch") or "").strip() or None
    permission_mode = (task.get("permission_mode") or "").strip() or None
    project_name = (task.get("project_name") or "").strip() or None

    # Strip internal datetime helper from finalized turns
    clean_turns = [{k: v for k, v in t.items() if k != "end_dt"} for t in turns]

    task_row = {
        "task_id": task["id"],
        "project_id": task.get("project_id") or "",
        "project_name": project_name,
        "branch": branch,
        "permission_mode": permission_mode,
        "source_kind": source_kind,
        "parent_task_id": task.get("parent_task_id") or None,
        "spawn_role": task.get("spawn_role") or None,
        "spawn_kind": task.get("spawn_kind") or None,
        "spawn_depth": _int_or_zero(task.get("spawn_depth")),
        "spawn_origin": task.get("spawn_origin") or None,
        "agent": agent,
        "model": effective_model,
        "requested_model": requested_model,
        "reported_model": reported_model,
        "models_used_json": json.dumps(models_used, sort_keys=True),
        "reasoning_effort": reasoning_effort,
        "service_tier": service_tier,
        "title": title,
        "initial_prompt": initial_clean,
        "initial_prompt_chars": initial_chars,
        "status": str(task.get("status") or "unknown").lower(),
        "exit_code": task.get("exit_code"),
        "read_only": read_only,
        "commit_sha": commit_sha or None,
        "pr_url": pr_url or None,
        "created_at": task.get("created_at"),
        "started_at": task.get("started_at"),
        "finished_at": task.get("finished_at"),
        "last_activity_at": task.get("last_activity_at"),
        "startup_ms": startup_ms,
        "duration_ms": task_duration_ms,
        "wall_duration_ms": wall_duration_ms,
        "active_duration_ms": active_duration_ms,
        "first_turn_ms": first_turn_ms,
        "thinking_duration_ms": thinking_duration_ms if thinking_duration_ms > 0 else None,
        "turn_count": len(clean_turns),
        "assistant_turns": sum(1 for t in clean_turns if t["completed"]),
        "llm_calls": llm_calls,
        "tool_calls": sum(t["tool_calls"] for t in clean_turns),
        "tool_errors": sum(t["tool_errors"] for t in clean_turns),
        "tool_categories_json": json.dumps(dict(all_categories), sort_keys=True),
        "tools_json": json.dumps(dict(all_tools.most_common(25)), sort_keys=True),
        "thrash_turns": sum(t["thrash"] for t in clean_turns),
        "question_count": question_count,
        "avg_turn_ms": _avg(turn_durations),
        "p50_turn_ms": _percentile(turn_durations, 50),
        "p95_turn_ms": _percentile(turn_durations, 95),
        "max_turn_ms": max(turn_durations) if turn_durations else None,
        "avg_ttfa_ms": _avg(ttfas),
        "p50_ttfa_ms": _percentile(ttfas, 50),
        "p95_ttfa_ms": _percentile(ttfas, 95),
        "avg_queue_wait_ms": _avg(queue_waits),
        "max_queue_wait_ms": max(queue_waits) if queue_waits else None,
        "delivery_total": delivery_total,
        "delivery_failed": delivery_failed,
        "delivery_uncertain": delivery_uncertain,
        "has_error": int(bool(error_text) or task.get("status") == "failed"),
        "has_import_error": int(bool(import_error)),
        "blocked": blocked,
        "shipped": shipped,
        "error_text": harness.redact(error_text)[:MAX_ERROR_CHARS] if error_text else None,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_tokens": cache_read_tokens,
        "cache_write_tokens": cache_write_tokens,
        "reasoning_tokens": reasoning_tokens,
        "cost_usd": round(cost_usd, 6) if cost_usd is not None else None,
    }
    return task_row, clean_turns


def _task_signature(
    row: dict[str, Any],
    max_event_id: int,
    delivery_count: int,
    token_updated_at: str,
    transcript_updated_at: str = "",
) -> str:
    return "|".join(
        str(part or "")
        for part in (
            SCHEMA_VERSION,
            row.get("status"),
            row.get("exit_code"),
            row.get("model"),
            row.get("reasoning_effort"),
            row.get("service_tier"),
            row.get("branch"),
            row.get("permission_mode"),
            row.get("finished_at"),
            row.get("last_activity_at"),
            row.get("commit_sha"),
            row.get("pr_url"),
            row.get("error"),
            row.get("import_error"),
            row.get("native_activity"),
            row.get("pending_prompt"),
            row.get("spawn_role"),
            row.get("spawn_depth"),
            max_event_id,
            delivery_count,
            token_updated_at,
            transcript_updated_at,
        )
    )


def _log_signature(task_row: dict[str, Any]) -> str:
    return "|".join(
        str(part or "")
        for part in (
            task_row.get("status"),
            task_row.get("model"),
            task_row.get("turn_count"),
            task_row.get("finished_at"),
            task_row.get("active_duration_ms"),
            task_row.get("input_tokens"),
            task_row.get("output_tokens"),
            task_row.get("cache_read_tokens"),
            task_row.get("tool_calls"),
        )
    )


def _rotate_log_if_needed(target: Path) -> None:
    try:
        if not target.exists() or target.stat().st_size < LOG_MAX_BYTES:
            return
        for idx in range(LOG_BACKUPS, 0, -1):
            src = target.with_name(f"{target.name}.{idx}" if idx > 0 else target.name)
            dst = target.with_name(f"{target.name}.{idx + 1}")
            if idx == LOG_BACKUPS and dst.exists():
                dst.unlink()
            if idx < LOG_BACKUPS and src.exists():
                src.replace(dst)
        target.replace(target.with_name(f"{target.name}.1"))
    except OSError:
        pass


def _append_performance_logs(entries: list[dict[str, Any]]) -> None:
    if not entries:
        return
    target = log_path()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(target.parent, 0o700)
        except OSError:
            pass
        lines = "".join(json.dumps(item, ensure_ascii=False, separators=(",", ":")) + "\n" for item in entries)
        with _log_lock:
            _rotate_log_if_needed(target)
            with target.open("a", encoding="utf-8") as fh:
                fh.write(lines)
            try:
                os.chmod(target, 0o600)
            except OSError:
                pass
    except OSError as error:
        logger.debug("Ignoring performance JSONL write error: %s", error)


def _table_exists(db: sqlite3.Connection, name: str) -> bool:
    row = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (name,),
    ).fetchone()
    return row is not None


def _table_columns(db: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in db.execute(f"PRAGMA table_info({table})")}


def sync(
    force: bool = False,
    rebuild: bool = False,
    *,
    max_scan_seconds: float | None = DEFAULT_TRANSCRIPT_SCAN_BUDGET_S,
    emit_log: bool = True,
) -> dict[str, Any]:
    """Incrementally sync changed tasks/events/transcripts from the harness DB into metrics.sqlite3."""
    global _last_sync_monotonic
    now_mono = time.monotonic()
    if not force and not rebuild and (now_mono - _last_sync_monotonic) < SYNC_MIN_INTERVAL:
        return {"synced": 0, "skipped": True}

    with _sync_lock:
        now_mono = time.monotonic()
        if not force and not rebuild and (now_mono - _last_sync_monotonic) < SYNC_MIN_INTERVAL:
            return {"synced": 0, "skipped": True}

        t0 = time.monotonic()
        # 1. Read existing watermarks, token usage & transcript telemetry from metrics.sqlite3
        with metrics_db() as mdb:
            existing_rows = {
                r["task_id"]: (r["source_signature"], r["logged_signature"] or "")
                for r in mdb.execute("SELECT task_id, source_signature, logged_signature FROM task_metrics")
            }
            token_map = {
                r["task_id"]: dict(r)
                for r in mdb.execute("SELECT * FROM token_usage")
            }
            transcript_map = {
                r["task_id"]: dict(r)
                for r in mdb.execute("SELECT * FROM transcript_telemetry")
            }

        # 2. Read task catalog + event/delivery counts from harness DB (short read-only read)
        with harness.db() as hdb:
            task_cols = _table_columns(hdb, "tasks")
            has_projects = _table_exists(hdb, "projects")
            has_meta = _table_exists(hdb, "conversation_meta")
            meta_cols = _table_columns(hdb, "conversation_meta") if has_meta else set()
            has_reqs = _table_exists(hdb, "conversation_requests")
            has_queue = _table_exists(hdb, "conversation_queue")

            select_parts = [
                "t.id", "t.project_id", "t.agent", "t.model", "t.prompt",
                "t.created_at", "t.started_at", "t.finished_at", "t.status",
                "t.exit_code", "t.read_only", "t.base_commit_sha", "t.commit_sha",
                "t.pr_url", "t.error", "t.archived_at",
            ]
            for opt in ("branch", "permission_mode", "reasoning_effort", "service_tier"):
                if opt in task_cols:
                    select_parts.append(f"t.{opt}")
            if has_projects:
                select_parts.append("p.name AS project_name")
            if has_meta:
                for mcol in (
                    "title", "last_activity_at", "import_error", "native_activity",
                    "pending_prompt", "native_path", "last_turn_settings",
                    "parent_task_id", "spawn_role", "spawn_kind", "spawn_depth", "spawn_origin",
                ):
                    if mcol in meta_cols:
                        select_parts.append(f"m.{mcol}")

            joins = []
            if has_projects:
                joins.append("LEFT JOIN projects p ON p.id = t.project_id")
            if has_meta:
                joins.append("LEFT JOIN conversation_meta m ON m.task_id = t.id")
            sql = f"SELECT {', '.join(select_parts)} FROM tasks t {' '.join(joins)}"
            tasks = [dict(r) for r in hdb.execute(sql)]

            max_events = {
                r["task_id"]: int(r["max_id"] or 0)
                for r in hdb.execute("SELECT task_id, MAX(id) AS max_id FROM events GROUP BY task_id")
            }

            delivery_counts: Counter[str] = Counter()
            if has_reqs:
                for r in hdb.execute("SELECT task_id, COUNT(*) AS c FROM conversation_requests WHERE task_id IS NOT NULL GROUP BY task_id"):
                    delivery_counts[r["task_id"]] += int(r["c"])
            if has_queue:
                for r in hdb.execute("SELECT task_id, COUNT(*) AS c FROM conversation_queue GROUP BY task_id"):
                    delivery_counts[r["task_id"]] += int(r["c"])

        # 3. Incrementally scan native transcript files outside harness.db()
        transcript_budget = None if rebuild else max_scan_seconds
        transcript_map = _sync_transcripts(
            tasks,
            transcript_map,
            force_rescan=rebuild,
            max_scan_seconds=transcript_budget,
        )

        changed: list[tuple[dict[str, Any], int, str, str]] = []
        current_ids: set[str] = set()
        for task in tasks:
            tid = task["id"]
            current_ids.add(tid)
            max_ev = max_events.get(tid, 0)
            tok_ts = (token_map.get(tid) or {}).get("updated_at") or ""
            tr_ts = (transcript_map.get(tid) or {}).get("updated_at") or ""
            sig = _task_signature(task, max_ev, delivery_counts.get(tid, 0), tok_ts, tr_ts)
            prev_sig, prev_log_sig = existing_rows.get(tid, ("", ""))
            if rebuild or prev_sig != sig:
                changed.append((task, max_ev, sig, prev_log_sig))

        removed_ids = [tid for tid in existing_rows if tid not in current_ids]
        changed.sort(
            key=lambda item: (
                item[0].get("last_activity_at")
                or item[0].get("finished_at")
                or item[0].get("started_at")
                or item[0].get("created_at")
                or ""
            ),
            reverse=True,
        )

        # 4. Fetch projected events & deliveries in small batches so huge blobs stay out of Python RAM
        now_iso = _utc_now()
        if removed_ids:
            with metrics_db() as mdb:
                for tid in removed_ids:
                    mdb.execute("DELETE FROM turn_metrics WHERE task_id=?", (tid,))
                    mdb.execute("DELETE FROM task_metrics WHERE task_id=?", (tid,))
                    mdb.execute("DELETE FROM transcript_telemetry WHERE task_id=?", (tid,))

        if changed:
            for i in range(0, len(changed), 40):
                batch = changed[i : i + 40]
                batch_ids = [task["id"] for task, _, _, _ in batch]
                placeholders = ",".join("?" for _ in batch_ids)
                events_by_task: dict[str, list[dict[str, Any]]] = {}
                deliveries_by_task: dict[str, list[dict[str, Any]]] = {}

                with harness.db() as hdb:
                    for r in hdb.execute(
                        f"""
                        SELECT id, task_id, created_at, stream,
                               CASE WHEN stream = 'native' AND json_valid(text) THEN json_extract(text, '$.role') ELSE NULL END AS n_role,
                               CASE WHEN stream = 'native' AND json_valid(text) THEN json_extract(text, '$.activity.category') ELSE NULL END AS n_cat,
                               CASE WHEN stream = 'native' AND json_valid(text) THEN json_extract(text, '$.activity.classification') ELSE NULL END AS n_cls,
                               CASE WHEN stream = 'native' AND json_valid(text) THEN json_extract(text, '$.activity.tool') ELSE NULL END AS n_tool,
                               CASE WHEN stream = 'native' AND json_valid(text) THEN json_extract(text, '$.activity.full_tool') ELSE NULL END AS n_ftool,
                               CASE WHEN stream = 'native' AND json_valid(text) THEN json_extract(text, '$.activity.status') ELSE NULL END AS n_status,
                               CASE WHEN stream = 'native' AND json_valid(text) THEN (json_extract(text, '$.activity.error') IS NOT NULL OR json_extract(text, '$.error') IS NOT NULL) ELSE 0 END AS n_err,
                               CASE
                                   WHEN stream = 'native' AND json_valid(text) AND json_extract(text, '$.role') = 'user'
                                       THEN substr(json_extract(text, '$.text'), 1, 1500)
                                   WHEN stream = 'native' AND json_valid(text) AND json_extract(text, '$.role') = 'assistant'
                                       THEN substr(json_extract(text, '$.text'), 1, 600)
                                   ELSE NULL
                               END AS n_text,
                               CASE
                                   WHEN stream = 'native' AND json_valid(text) AND json_extract(text, '$.role') = 'user'
                                       THEN length(json_extract(text, '$.text'))
                                   ELSE 0
                               END AS n_text_len,
                               CASE
                                   WHEN stream = 'native' AND json_valid(text) AND (json_extract(text, '$.activity.error') IS NOT NULL OR json_extract(text, '$.error') IS NOT NULL)
                                       THEN substr(COALESCE(json_extract(text, '$.activity.error'), json_extract(text, '$.error')), 1, 256)
                                   ELSE NULL
                               END AS n_err_text,
                               CASE
                                   WHEN stream = 'input' THEN substr(text, 1, 1500)
                                   WHEN stream IN ('system', 'agent') THEN substr(text, 1, 256)
                                   ELSE ''
                               END AS short_text,
                               CASE WHEN stream = 'input' THEN length(text) ELSE 0 END AS text_len
                        FROM events
                        WHERE task_id IN ({placeholders})
                        ORDER BY task_id, id
                        """,
                        batch_ids,
                    ):
                        events_by_task.setdefault(r["task_id"], []).append(dict(r))
                    if has_reqs:
                        for r in hdb.execute(
                            f"SELECT task_id, status, created_at, delivered_at FROM conversation_requests WHERE task_id IN ({placeholders})",
                            batch_ids,
                        ):
                            deliveries_by_task.setdefault(r["task_id"], []).append(dict(r))
                    if has_queue:
                        for r in hdb.execute(
                            f"SELECT task_id, status, created_at, delivered_at FROM conversation_queue WHERE task_id IN ({placeholders})",
                            batch_ids,
                        ):
                            deliveries_by_task.setdefault(r["task_id"], []).append(dict(r))

                log_entries: list[dict[str, Any]] = []
                with metrics_db() as mdb:
                    for task, max_ev, sig, prev_log_sig in batch:
                        tid = task["id"]
                        task_row, turns = compute_task_metrics(
                            task,
                            events_by_task.get(tid, []),
                            deliveries_by_task.get(tid, []),
                            token_map.get(tid),
                            transcript_map.get(tid),
                        )
                        cur_log_sig = _log_signature(task_row)
                        task_row["source_max_event_id"] = max_ev
                        task_row["source_signature"] = sig
                        task_row["logged_signature"] = cur_log_sig
                        task_row["synced_at"] = now_iso

                        cols = list(task_row.keys())
                        col_placeholders = ",".join("?" for _ in cols)
                        mdb.execute(
                            f"INSERT OR REPLACE INTO task_metrics({','.join(cols)}) VALUES ({col_placeholders})",
                            [task_row[c] for c in cols],
                        )
                        mdb.execute("DELETE FROM turn_metrics WHERE task_id=?", (tid,))
                        if turns:
                            mdb.executemany(
                                """
                                INSERT INTO turn_metrics(
                                    task_id, turn_index, agent, model, models_used_json,
                                    reasoning_effort, project_id, started_at, first_activity_at, ended_at,
                                    ttfa_ms, duration_ms, thinking_ms, prompt_text, prompt_chars,
                                    assistant_summary, llm_calls, tool_calls, tool_errors, thrash,
                                    had_question, completed, outcome, error_text, categories_json,
                                    tools_json, input_tokens, output_tokens, cache_read_tokens,
                                    cache_write_tokens, reasoning_tokens, cost_usd
                                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                                """,
                                [
                                    (
                                        tid,
                                        t["turn_index"],
                                        task_row["agent"],
                                        t["model"],
                                        json.dumps(t["models_used"], sort_keys=True),
                                        t["reasoning_effort"],
                                        task_row["project_id"],
                                        t["started_at"],
                                        t["first_activity_at"],
                                        t["ended_at"],
                                        t["ttfa_ms"],
                                        t["duration_ms"],
                                        t["thinking_ms"],
                                        t["prompt_text"],
                                        t["prompt_chars"],
                                        t["assistant_summary"],
                                        t["llm_calls"],
                                        t["tool_calls"],
                                        t["tool_errors"],
                                        t["thrash"],
                                        t["had_question"],
                                        t["completed"],
                                        t["outcome"],
                                        t["error_text"],
                                        json.dumps(t["categories"], sort_keys=True),
                                        json.dumps(t["tools"], sort_keys=True),
                                        t["input_tokens"],
                                        t["output_tokens"],
                                        t["cache_read_tokens"],
                                        t["cache_write_tokens"],
                                        t["reasoning_tokens"],
                                        t["cost_usd"],
                                    )
                                    for t in turns
                                ],
                            )

                        if emit_log and not rebuild and cur_log_sig != prev_log_sig:
                            log_entries.append(
                                {
                                    "logged_at": now_iso,
                                    **_format_task_record(task_row, turns, compact_log=True),
                                }
                            )
                    mdb.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('last_sync_at', ?)", (now_iso,))
                if log_entries:
                    _append_performance_logs(log_entries)

        _last_sync_monotonic = time.monotonic()
        elapsed_ms = int(round((_last_sync_monotonic - t0) * 1000.0))
        return {"synced": len(changed), "removed": len(removed_ids), "skipped": False, "elapsed_ms": elapsed_ms}


# ---------------------------------------------------------------------------
# Formatting, scorecard aggregation & underperformer detection
# ---------------------------------------------------------------------------


def _format_turn_record(row: dict[str, Any]) -> dict[str, Any]:
    cats = row["categories"] if "categories" in row else _json_loads(row.get("categories_json"), {})
    tools = row["tools"] if "tools" in row else _json_loads(row.get("tools_json"), {})
    models_used = row["models_used"] if "models_used" in row else _json_loads(row.get("models_used_json"), {})
    inp = _int_or_zero(row.get("input_tokens"))
    out = _int_or_zero(row.get("output_tokens"))
    cr = _int_or_zero(row.get("cache_read_tokens"))
    cw = _int_or_zero(row.get("cache_write_tokens"))
    reas = _int_or_zero(row.get("reasoning_tokens"))
    return {
        "turn_index": int(row["turn_index"]),
        "model": row.get("model"),
        "models_used": models_used,
        "reasoning_effort": row.get("reasoning_effort"),
        "started_at": row.get("started_at"),
        "first_activity_at": row.get("first_activity_at"),
        "ended_at": row.get("ended_at"),
        "ttfa_ms": row.get("ttfa_ms"),
        "duration_ms": row.get("duration_ms"),
        "thinking_ms": row.get("thinking_ms"),
        "prompt_text": row.get("prompt_text"),
        "prompt_chars": _int_or_zero(row.get("prompt_chars")),
        "assistant_summary": row.get("assistant_summary"),
        "llm_calls": _int_or_zero(row.get("llm_calls")),
        "tool_calls": _int_or_zero(row.get("tool_calls")),
        "tool_errors": _int_or_zero(row.get("tool_errors")),
        "thrash": bool(row.get("thrash")),
        "had_question": bool(row.get("had_question")),
        "completed": bool(row.get("completed")),
        "outcome": row.get("outcome") or "unknown",
        "error_text": row.get("error_text"),
        "categories": cats,
        "tools": tools,
        "tokens": {
            "input": inp,
            "output": out,
            "cache_read": cr,
            "cache_write": cw,
            "reasoning": reas,
            "total": inp + out + cr,
        },
        "cost_usd": _float_or_none(row.get("cost_usd")),
    }


def _format_task_record(
    row: dict[str, Any],
    turns: list[dict[str, Any]] | None = None,
    *,
    compact_log: bool = False,
) -> dict[str, Any]:
    cats = _json_loads(row.get("tool_categories_json"), {})
    tools = _json_loads(row.get("tools_json"), {})
    models_used = _json_loads(row.get("models_used_json"), {})
    inp = _int_or_zero(row.get("input_tokens"))
    out = _int_or_zero(row.get("output_tokens"))
    cr = _int_or_zero(row.get("cache_read_tokens"))
    cw = _int_or_zero(row.get("cache_write_tokens"))
    reas = _int_or_zero(row.get("reasoning_tokens"))
    agent = row.get("agent") or "unknown"
    prompt_val = row.get("initial_prompt")
    if compact_log and isinstance(prompt_val, str) and len(prompt_val) > 500:
        prompt_val = prompt_val[:500] + "…"

    record: dict[str, Any] = {
        "task_id": row["task_id"],
        "agent": agent,
        "agent_label": AGENT_LABELS.get(agent, agent),
        "model": row.get("model"),
        "requested_model": row.get("requested_model"),
        "reported_model": row.get("reported_model"),
        "models_used": models_used,
        "reasoning_effort": row.get("reasoning_effort"),
        "service_tier": row.get("service_tier"),
        "project_id": row.get("project_id") or "",
        "project_name": row.get("project_name"),
        "branch": row.get("branch"),
        "permission_mode": row.get("permission_mode"),
        "source_kind": row.get("source_kind") or "hub",
        "parent_task_id": row.get("parent_task_id"),
        "spawn_role": row.get("spawn_role"),
        "spawn_kind": row.get("spawn_kind"),
        "spawn_depth": _int_or_zero(row.get("spawn_depth")),
        "title": row.get("title"),
        "initial_prompt": prompt_val,
        "initial_prompt_chars": _int_or_zero(row.get("initial_prompt_chars")),
        "status": row.get("status"),
        "exit_code": row.get("exit_code"),
        "read_only": bool(row.get("read_only")),
        "shipped": bool(row.get("shipped")),
        "commit_sha": row.get("commit_sha"),
        "pr_url": row.get("pr_url"),
        "created_at": row.get("created_at"),
        "started_at": row.get("started_at"),
        "finished_at": row.get("finished_at"),
        "last_activity_at": row.get("last_activity_at"),
        "startup_ms": row.get("startup_ms"),
        "duration_ms": row.get("duration_ms"),
        "wall_duration_ms": row.get("wall_duration_ms"),
        "active_duration_ms": row.get("active_duration_ms"),
        "first_turn_ms": row.get("first_turn_ms"),
        "thinking_duration_ms": row.get("thinking_duration_ms"),
        "turn_count": _int_or_zero(row.get("turn_count")),
        "assistant_turns": _int_or_zero(row.get("assistant_turns")),
        "llm_calls": _int_or_zero(row.get("llm_calls")),
        "avg_turn_ms": row.get("avg_turn_ms"),
        "p50_turn_ms": row.get("p50_turn_ms"),
        "p95_turn_ms": row.get("p95_turn_ms"),
        "max_turn_ms": row.get("max_turn_ms"),
        "avg_ttfa_ms": row.get("avg_ttfa_ms"),
        "p50_ttfa_ms": row.get("p50_ttfa_ms"),
        "p95_ttfa_ms": row.get("p95_ttfa_ms"),
        "avg_queue_wait_ms": row.get("avg_queue_wait_ms"),
        "max_queue_wait_ms": row.get("max_queue_wait_ms"),
        "delivery": {
            "total": _int_or_zero(row.get("delivery_total")),
            "failed": _int_or_zero(row.get("delivery_failed")),
            "uncertain": _int_or_zero(row.get("delivery_uncertain")),
        },
        "tool_calls": _int_or_zero(row.get("tool_calls")),
        "tool_errors": _int_or_zero(row.get("tool_errors")),
        "thrash_turns": _int_or_zero(row.get("thrash_turns")),
        "question_count": _int_or_zero(row.get("question_count")),
        "tool_categories": cats,
        "tools": tools,
        "tokens": {
            "input": inp,
            "output": out,
            "cache_read": cr,
            "cache_write": cw,
            "reasoning": reas,
            "total": inp + out + cr,
        },
        "cost_usd": _float_or_none(row.get("cost_usd")),
        "error": row.get("error_text"),
    }
    if turns is not None:
        formatted_turns = [_format_turn_record(t) for t in turns]
        if compact_log:
            for t in formatted_turns:
                if isinstance(t.get("prompt_text"), str) and len(t["prompt_text"]) > 240:
                    t["prompt_text"] = t["prompt_text"][:240] + "…"
                if isinstance(t.get("assistant_summary"), str) and len(t["assistant_summary"]) > 200:
                    t["assistant_summary"] = t["assistant_summary"][:200] + "…"
        record["turns"] = formatted_turns
    return record


def _aggregate_group(
    key_fields: dict[str, Any],
    task_rows: list[dict[str, Any]],
    turn_rows: list[dict[str, Any]],
    cohort_medians: dict[str, int | None],
) -> dict[str, Any]:
    total_tasks = len(task_rows)
    finished = sum(1 for r in task_rows if r["status"] in {"finished", "archived"})
    failed = sum(1 for r in task_rows if r["status"] == "failed")
    stopped = sum(1 for r in task_rows if r["status"] == "stopped")
    active = sum(1 for r in task_rows if r["status"] in ACTIVE_STATUSES)
    terminal = finished + failed + stopped

    with_exit = [r for r in task_rows if r["exit_code"] is not None]
    nonzero_exit = sum(1 for r in with_exit if int(r["exit_code"]) != 0)
    import_errors = sum(1 for r in task_rows if r["has_import_error"])
    blocked = sum(1 for r in task_rows if r["blocked"])

    task_durs = [int(r["duration_ms"]) for r in task_rows if r["duration_ms"] is not None]
    active_durs = [int(r["active_duration_ms"]) for r in task_rows if r.get("active_duration_ms") is not None]
    startup_durs = [int(r["startup_ms"]) for r in task_rows if r.get("startup_ms") is not None]
    source_counts = Counter(str(r.get("source_kind") or "hub") for r in task_rows)

    write_tasks = [r for r in task_rows if not r["read_only"] and r["status"] in {"finished", "archived", "failed"}]
    shipped_tasks = sum(1 for r in write_tasks if r["shipped"])

    total_turns = len(turn_rows)
    completed_turns = sum(1 for t in turn_rows if t["completed"])
    turn_durs = [int(t["duration_ms"]) for t in turn_rows if t["duration_ms"] is not None]
    ttfas = [int(t["ttfa_ms"]) for t in turn_rows if t["ttfa_ms"] is not None]
    thrash_turns = sum(1 for t in turn_rows if t["thrash"])
    question_turns = sum(1 for t in turn_rows if t["had_question"])
    total_tools = sum(int(t["tool_calls"]) for t in turn_rows)
    total_tool_errors = sum(int(t["tool_errors"]) for t in turn_rows)

    categories: Counter[str] = Counter()
    top_tools: Counter[str] = Counter()
    for t in turn_rows:
        for k, v in _json_loads(t.get("categories_json"), {}).items():
            categories[str(k)] += _int_or_zero(v)
        for k, v in _json_loads(t.get("tools_json"), {}).items():
            top_tools[str(k)] += _int_or_zero(v)

    delivery_total = sum(int(r["delivery_total"]) for r in task_rows)
    delivery_failed = sum(int(r["delivery_failed"]) for r in task_rows)
    delivery_uncertain = sum(int(r["delivery_uncertain"]) for r in task_rows)
    delivery_ok = max(0, delivery_total - delivery_failed - delivery_uncertain)
    queue_waits = [int(r["avg_queue_wait_ms"]) for r in task_rows if r["avg_queue_wait_ms"] is not None]

    tasks_with_tokens = [
        r for r in task_rows
        if (r["input_tokens"] or r["output_tokens"] or r["cache_read_tokens"] or r.get("cache_write_tokens"))
    ]
    tok_in = sum(int(r["input_tokens"]) for r in tasks_with_tokens)
    tok_out = sum(int(r["output_tokens"]) for r in tasks_with_tokens)
    tok_cache = sum(int(r["cache_read_tokens"]) for r in tasks_with_tokens)
    tok_cw = sum(_int_or_zero(r.get("cache_write_tokens")) for r in tasks_with_tokens)
    tok_reas = sum(_int_or_zero(r.get("reasoning_tokens")) for r in tasks_with_tokens)
    llm_calls = sum(_int_or_zero(r.get("llm_calls")) for r in task_rows)
    cost_vals = [float(r["cost_usd"]) for r in task_rows if r.get("cost_usd") is not None]
    total_cost = round(sum(cost_vals), 6) if cost_vals else None

    failure_rate = _rate(failed, terminal)
    completion_rate = _rate(finished, terminal)
    nonzero_exit_rate = _rate(nonzero_exit, len(with_exit))
    import_error_rate = _rate(import_errors, total_tasks)
    thrash_rate = _rate(thrash_turns, total_turns)
    tool_error_rate = _rate(total_tool_errors, max(total_tools, total_turns))
    question_rate = _rate(question_turns, total_turns)
    delivery_reliability = _rate(delivery_ok, delivery_total)
    ship_rate = _rate(shipped_tasks, len(write_tasks))

    dur_p50 = _percentile(turn_durs, 50)
    dur_p95 = _percentile(turn_durs, 95)
    ttfa_p50 = _percentile(ttfas, 50)
    ttfa_p95 = _percentile(ttfas, 95)

    # Transparent 0-100 health score & explainable weakness flags
    score = 100.0
    flags: list[str] = []
    reasons: list[str] = []

    if failure_rate is not None:
        score -= min(40.0, failure_rate * 150.0)
        if terminal >= 3 and failure_rate >= 0.15:
            flags.append("high_failure_rate")
            reasons.append(f"{round(failure_rate * 100, 1)}% task failure rate ({failed}/{terminal})")
    if nonzero_exit_rate is not None and len(with_exit) >= 3 and nonzero_exit_rate >= 0.20:
        score -= min(15.0, nonzero_exit_rate * 40.0)
        flags.append("high_nonzero_exit_rate")
        reasons.append(f"{round(nonzero_exit_rate * 100, 1)}% non-zero exit codes ({nonzero_exit}/{len(with_exit)})")

    if delivery_reliability is not None:
        bad_delivery_rate = 1.0 - delivery_reliability
        score -= min(20.0, bad_delivery_rate * 100.0)
        if delivery_total >= 5 and bad_delivery_rate >= 0.10:
            flags.append("delivery_issues")
            reasons.append(
                f"{round(bad_delivery_rate * 100, 1)}% failed/uncertain deliveries "
                f"({delivery_failed} failed, {delivery_uncertain} uncertain of {delivery_total})"
            )

    if thrash_rate is not None:
        score -= min(20.0, thrash_rate * 80.0)
        if total_turns >= 5 and thrash_rate >= 0.20:
            flags.append("high_thrash")
            reasons.append(f"{round(thrash_rate * 100, 1)}% high-thrash turns ({thrash_turns}/{total_turns})")

    if tool_error_rate is not None:
        score -= min(15.0, tool_error_rate * 60.0)
        if total_tools >= 10 and tool_error_rate >= 0.15:
            flags.append("high_tool_errors")
            reasons.append(f"{round(tool_error_rate * 100, 1)}% tool/error rate ({total_tool_errors} errors)")

    if import_error_rate is not None and total_tasks >= 3 and import_error_rate >= 0.10:
        score -= min(10.0, import_error_rate * 40.0)
        flags.append("high_import_errors")
        reasons.append(f"{round(import_error_rate * 100, 1)}% transcript import errors ({import_errors}/{total_tasks})")

    cohort_ttfa = cohort_medians.get("ttfa_p50_ms")
    if ttfa_p50 is not None and len(ttfas) >= 3:
        if ttfa_p50 >= 25_000 or (cohort_ttfa and cohort_ttfa > 0 and ttfa_p50 >= max(10_000, int(cohort_ttfa * 1.8))):
            score -= 10.0
            flags.append("slow_ttfa")
            reasons.append(f"Slow time-to-first-activity: p50 {round(ttfa_p50 / 1000.0, 1)}s (p95 {round((ttfa_p95 or ttfa_p50) / 1000.0, 1)}s)")

    cohort_dur = cohort_medians.get("duration_p50_ms")
    if dur_p50 is not None and len(turn_durs) >= 3:
        if dur_p50 >= 300_000 or (cohort_dur and cohort_dur > 0 and dur_p50 >= max(60_000, int(cohort_dur * 1.8))):
            score -= 10.0
            flags.append("slow_turns")
            reasons.append(f"Slow turns: p50 {round(dur_p50 / 1000.0, 1)}s (p95 {round((dur_p95 or dur_p50) / 1000.0, 1)}s)")

    if ship_rate is not None and len(write_tasks) >= 5 and ship_rate < 0.25:
        score -= 8.0
        flags.append("low_ship_rate")
        reasons.append(f"Low commit/PR ship rate on write tasks: {round(ship_rate * 100, 1)}% ({shipped_tasks}/{len(write_tasks)})")

    health_score = max(0, min(100, int(round(score))))

    return {
        **key_fields,
        "score": health_score,
        "flags": flags,
        "reasons": reasons,
        "tasks": {
            "total": total_tasks,
            "finished": finished,
            "failed": failed,
            "stopped": stopped,
            "active": active,
            "blocked": blocked,
            "completion_rate": completion_rate,
            "failure_rate": failure_rate,
            "nonzero_exit_rate": nonzero_exit_rate,
            "import_error_rate": import_error_rate,
            "duration_avg_ms": _avg(task_durs),
            "duration_p50_ms": _percentile(task_durs, 50),
            "duration_p95_ms": _percentile(task_durs, 95),
            "duration_max_ms": max(task_durs) if task_durs else None,
            "active_duration_avg_ms": _avg(active_durs),
            "active_duration_p50_ms": _percentile(active_durs, 50),
            "active_duration_p95_ms": _percentile(active_durs, 95),
            "active_duration_total_ms": sum(active_durs) if active_durs else 0,
            "startup_p50_ms": _percentile(startup_durs, 50),
            "source_counts": dict(source_counts),
        },
        "turns": {
            "total": total_turns,
            "completed": completed_turns,
            "avg_per_task": round(total_turns / total_tasks, 2) if total_tasks else 0.0,
            "duration_avg_ms": _avg(turn_durs),
            "duration_p50_ms": dur_p50,
            "duration_p95_ms": dur_p95,
            "ttfa_p50_ms": ttfa_p50,
            "ttfa_p95_ms": ttfa_p95,
        },
        "tools": {
            "total": total_tools,
            "avg_per_turn": round(total_tools / total_turns, 2) if total_turns else 0.0,
            "errors": total_tool_errors,
            "error_rate": tool_error_rate,
            "thrash_turns": thrash_turns,
            "thrash_rate": thrash_rate,
            "question_turns": question_turns,
            "question_rate": question_rate,
            "categories": dict(categories.most_common(10)),
            "top_tools": dict(top_tools.most_common(15)),
        },
        "delivery": {
            "total": delivery_total,
            "delivered": delivery_ok,
            "failed": delivery_failed,
            "uncertain": delivery_uncertain,
            "reliability_rate": delivery_reliability,
            "queue_wait_p50_ms": _percentile(queue_waits, 50),
            "queue_wait_p95_ms": _percentile(queue_waits, 95),
        },
        "shipping": {
            "write_tasks": len(write_tasks),
            "shipped_tasks": shipped_tasks,
            "ship_rate": ship_rate,
        },
        "tokens": {
            "tasks_with_usage": len(tasks_with_tokens),
            "llm_calls": llm_calls,
            "input": tok_in,
            "output": tok_out,
            "cache_read": tok_cache,
            "cache_write": tok_cw,
            "reasoning": tok_reas,
            "total": tok_in + tok_out + tok_cache,
            "cache_hit_rate": _rate(tok_cache, tok_in + tok_cache),
            "cost_usd": total_cost,
        },
    }


def _task_severity(r: dict[str, Any]) -> tuple[float, list[str]]:
    reasons: list[str] = []
    severity = 0.0
    if r["status"] == "failed":
        severity += 100.0
        reasons.append("task failed")
    if r["exit_code"] not in (None, 0):
        severity += 40.0
        reasons.append(f"exit code {r['exit_code']}")
    if r["delivery_failed"]:
        severity += 30.0 * r["delivery_failed"]
        reasons.append(f"{r['delivery_failed']} failed delivery")
    if r["delivery_uncertain"]:
        severity += 15.0 * r["delivery_uncertain"]
        reasons.append(f"{r['delivery_uncertain']} uncertain delivery")
    if r["thrash_turns"]:
        severity += 25.0 * r["thrash_turns"]
        reasons.append(f"{r['thrash_turns']} thrash turn(s)")
    if r["tool_errors"] >= 2:
        severity += 10.0 * r["tool_errors"]
        reasons.append(f"{r['tool_errors']} tool/agent errors")
    if r["has_import_error"]:
        severity += 20.0
        reasons.append("transcript import error")
    if r["max_turn_ms"] and int(r["max_turn_ms"]) >= 300_000:
        severity += min(40.0, int(r["max_turn_ms"]) / 30_000.0)
        reasons.append(f"slowest turn {round(int(r['max_turn_ms']) / 1000.0, 1)}s")
    return severity, reasons


def _worst_tasks(
    task_rows: list[dict[str, Any]],
    limit: int,
    *,
    turns_by_task: dict[str, list[dict[str, Any]]] | None = None,
    include_turns: bool = False,
) -> list[dict[str, Any]]:
    scored: list[tuple[float, dict[str, Any]]] = []
    for r in task_rows:
        severity, reasons = _task_severity(r)
        if severity <= 0:
            continue
        turns_arg = turns_by_task.get(r["task_id"], []) if include_turns and turns_by_task is not None else None
        entry = _format_task_record(r, turns_arg)
        entry["reasons"] = reasons
        entry["severity"] = round(severity, 1)
        scored.append((severity, entry))
    scored.sort(key=lambda item: (-item[0], item[1].get("created_at") or ""), reverse=False)
    return [item[1] for item in scored[:limit]]


def _build_where_sql(
    *,
    days: int | None = 7,
    agent: str | None = None,
    model: str | None = None,
    project_id: str | None = None,
    source: str | None = None,
    status: str | None = None,
    q: str | None = None,
) -> tuple[str, list[Any], int | None, dict[str, str | None]]:
    agent_filter = _normalize_agent_filter(agent)
    raw_model = str(model or "").strip()
    model_filter = (
        "unspecified" if raw_model.lower() == "unspecified" else (normalize_model_id(agent_filter, raw_model) or raw_model)
    ) if raw_model else ""
    project_filter = str(project_id or "").strip()
    source_filter = str(source or "").strip().lower()
    if source_filter == "all":
        source_filter = ""
    status_filter = str(status or "").strip().lower()
    q_filter = str(q or "").strip()

    cutoff_iso: str | None = None
    window_days: int | None = None
    if days is not None and days > 0:
        window_days = min(int(days), 365)
        cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=window_days)
        cutoff_iso = cutoff.replace(microsecond=0).isoformat().replace("+00:00", "Z")

    where_clauses: list[str] = []
    params: list[Any] = []
    if cutoff_iso:
        where_clauses.append("COALESCE(last_activity_at, finished_at, started_at, created_at) >= ?")
        params.append(cutoff_iso)
    if agent_filter:
        where_clauses.append("agent = ?")
        params.append(agent_filter)
    if model_filter:
        where_clauses.append("COALESCE(model, 'unspecified') = ?")
        params.append(model_filter)
    if project_filter:
        where_clauses.append("project_id = ?")
        params.append(project_filter)
    if source_filter:
        where_clauses.append("source_kind = ?")
        params.append(source_filter)
    if status_filter:
        where_clauses.append("status = ?")
        params.append(status_filter)
    if q_filter:
        like = f"%{q_filter}%"
        where_clauses.append("(task_id LIKE ? OR title LIKE ? OR initial_prompt LIKE ? OR model LIKE ?)")
        params.extend([like, like, like, like])

    where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""
    filters = {
        "agent": agent_filter or None,
        "model": model_filter or None,
        "project_id": project_filter or None,
        "source": source_filter or None,
        "status": status_filter or None,
    }
    return where_sql, params, window_days, filters


def _load_turns_by_task(mdb: sqlite3.Connection, task_ids: list[str]) -> dict[str, list[dict[str, Any]]]:
    turns_by_task: dict[str, list[dict[str, Any]]] = {}
    for i in range(0, len(task_ids), 200):
        chunk = task_ids[i : i + 200]
        placeholders = ",".join("?" for _ in chunk)
        for r in mdb.execute(
            f"SELECT * FROM turn_metrics WHERE task_id IN ({placeholders}) ORDER BY task_id, turn_index",
            chunk,
        ):
            turns_by_task.setdefault(r["task_id"], []).append(dict(r))
    return turns_by_task


def _sort_task_rows(rows: list[dict[str, Any]], sort: str) -> list[dict[str, Any]]:
    mode = str(sort or "recent").strip().lower()
    if mode == "slowest":
        return sorted(rows, key=lambda r: (-(r.get("duration_ms") or -1), -(r.get("active_duration_ms") or -1), r.get("created_at") or ""))
    if mode == "turns":
        return sorted(rows, key=lambda r: (-_int_or_zero(r.get("turn_count")), -(r.get("duration_ms") or -1)))
    if mode == "tokens":
        return sorted(
            rows,
            key=lambda r: (
                -(_int_or_zero(r.get("input_tokens")) + _int_or_zero(r.get("output_tokens")) + _int_or_zero(r.get("cache_read_tokens"))),
                -(r.get("duration_ms") or -1),
            ),
        )
    if mode == "worst":
        return sorted(rows, key=lambda r: (-_task_severity(r)[0], r.get("created_at") or ""))
    return sorted(
        rows,
        key=lambda r: (
            r.get("last_activity_at") or r.get("finished_at") or r.get("started_at") or r.get("created_at") or ""
        ),
        reverse=True,
    )


def snapshot(
    *,
    days: int | None = 7,
    agent: str | None = None,
    model: str | None = None,
    project_id: str | None = None,
    source: str | None = None,
    status: str | None = None,
    sort: str = "recent",
    include_turns: bool = False,
    refresh: bool = False,
    force_sync: bool = False,
    rebuild: bool = False,
    limit: int = 10,
) -> dict[str, Any]:
    """Return agent & model performance scorecards, underperformers, worst tasks, and recent tasks."""
    if force_sync or refresh or rebuild:
        sync_info = sync(force=True, rebuild=rebuild)
    else:
        bg = background_sync_status()
        sync_info = {
            "synced": 0,
            "skipped": True,
            "background": True,
            "background_running": bg["running"],
        }
        if bg["last_result"] is not None:
            sync_info["last_background"] = bg["last_result"]
        if bg["last_error"] is not None:
            sync_info["last_background_error"] = bg["last_error"]
    bounded_limit = max(1, min(int(limit or 10), 50))
    where_sql, params, window_days, filters = _build_where_sql(
        days=days, agent=agent, model=model, project_id=project_id, source=source, status=status
    )

    with metrics_db() as mdb:
        task_rows = [
            dict(r)
            for r in mdb.execute(
                f"SELECT * FROM task_metrics {where_sql} ORDER BY created_at DESC",
                params,
            )
        ]
        task_ids = [r["task_id"] for r in task_rows]
        turns_by_task = _load_turns_by_task(mdb, task_ids)
        meta_sync = mdb.execute("SELECT value FROM meta WHERE key='last_sync_at'").fetchone()
        last_sync_at = meta_sync["value"] if meta_sync else None

    turn_rows = [t for tid in task_ids for t in turns_by_task.get(tid, [])]

    all_ttfas = [int(t["ttfa_ms"]) for t in turn_rows if t["ttfa_ms"] is not None]
    all_durs = [int(t["duration_ms"]) for t in turn_rows if t["duration_ms"] is not None]
    cohort_medians = {
        "ttfa_p50_ms": _percentile(all_ttfas, 50),
        "duration_p50_ms": _percentile(all_durs, 50),
    }

    overall = _aggregate_group({}, task_rows, turn_rows, cohort_medians)

    # Group by agent
    by_agent: dict[str, list[dict[str, Any]]] = {}
    for r in task_rows:
        by_agent.setdefault(r["agent"], []).append(r)

    agent_cards: list[dict[str, Any]] = []
    for ag, rows in sorted(by_agent.items()):
        ag_turns = [t for r in rows for t in turns_by_task.get(r["task_id"], [])]
        agent_cards.append(
            _aggregate_group(
                {"agent": ag, "label": AGENT_LABELS.get(ag, ag)},
                rows,
                ag_turns,
                cohort_medians,
            )
        )
    agent_cards.sort(key=lambda c: (c["score"], -c["tasks"]["total"]))

    # Group by (agent, model)
    by_model: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for r in task_rows:
        by_model.setdefault((r["agent"], r["model"] or "unspecified"), []).append(r)

    model_cards: list[dict[str, Any]] = []
    for (ag, mod), rows in sorted(by_model.items()):
        mod_turns = [t for r in rows for t in turns_by_task.get(r["task_id"], [])]
        model_cards.append(
            _aggregate_group(
                {"agent": ag, "label": AGENT_LABELS.get(ag, ag), "model": mod},
                rows,
                mod_turns,
                cohort_medians,
            )
        )
    model_cards.sort(key=lambda c: (c["score"], -c["tasks"]["total"]))

    # Ranked list of underperforming agents & models
    underperformers: list[dict[str, Any]] = []
    for card in agent_cards:
        if card["flags"] or card["score"] < 85:
            underperformers.append(
                {
                    "scope": "agent",
                    "agent": card["agent"],
                    "label": card["label"],
                    "model": None,
                    "score": card["score"],
                    "tasks": card["tasks"]["total"],
                    "failure_rate": card["tasks"]["failure_rate"],
                    "thrash_rate": card["tools"]["thrash_rate"],
                    "duration_p50_ms": card["turns"]["duration_p50_ms"],
                    "task_duration_p50_ms": card["tasks"]["duration_p50_ms"],
                    "ttfa_p50_ms": card["turns"]["ttfa_p50_ms"],
                    "flags": card["flags"],
                    "reasons": card["reasons"],
                }
            )
    for card in model_cards:
        if card["tasks"]["total"] >= 3 and (card["flags"] or card["score"] < 85):
            underperformers.append(
                {
                    "scope": "model",
                    "agent": card["agent"],
                    "label": card["label"],
                    "model": card["model"],
                    "score": card["score"],
                    "tasks": card["tasks"]["total"],
                    "failure_rate": card["tasks"]["failure_rate"],
                    "thrash_rate": card["tools"]["thrash_rate"],
                    "duration_p50_ms": card["turns"]["duration_p50_ms"],
                    "task_duration_p50_ms": card["tasks"]["duration_p50_ms"],
                    "ttfa_p50_ms": card["turns"]["ttfa_p50_ms"],
                    "flags": card["flags"],
                    "reasons": card["reasons"],
                }
            )
    underperformers.sort(key=lambda u: (u["score"], -len(u["flags"]), -u["tasks"]))

    sorted_recent = _sort_task_rows(task_rows, sort)[:bounded_limit]
    recent_tasks = [
        _format_task_record(r, turns_by_task.get(r["task_id"], []) if include_turns else None)
        for r in sorted_recent
    ]

    return {
        "window_days": window_days,
        "filters": filters,
        "generated_at": _utc_now(),
        "last_sync_at": last_sync_at,
        "log_path": str(log_path()),
        "sync": sync_info,
        "summary": {
            "score": overall["score"],
            "tasks": overall["tasks"],
            "turns": overall["turns"],
            "tools": overall["tools"],
            "shipping": overall["shipping"],
            "tokens": overall["tokens"],
        },
        "queue_health": overall["delivery"],
        "underperformers": underperformers[:20],
        "agents": agent_cards,
        "models": model_cards[:30],
        "worst_tasks": _worst_tasks(
            task_rows, bounded_limit, turns_by_task=turns_by_task, include_turns=include_turns
        ),
        "recent_tasks": recent_tasks,
    }


def list_tasks(
    *,
    days: int | None = 7,
    agent: str | None = None,
    model: str | None = None,
    project_id: str | None = None,
    source: str | None = None,
    status: str | None = None,
    q: str | None = None,
    sort: str = "recent",
    limit: int = 25,
    offset: int = 0,
    include_turns: bool = False,
    refresh: bool = False,
) -> dict[str, Any]:
    """Query individual task performance rows with optional per-turn breakdowns."""
    if refresh:
        sync(force=True)
    bounded_limit = max(1, min(int(limit or 25), 100))
    bounded_offset = max(0, int(offset or 0))
    where_sql, params, window_days, filters = _build_where_sql(
        days=days, agent=agent, model=model, project_id=project_id, source=source, status=status, q=q
    )

    with metrics_db() as mdb:
        task_rows = [
            dict(r)
            for r in mdb.execute(f"SELECT * FROM task_metrics {where_sql}", params)
        ]
        sorted_rows = _sort_task_rows(task_rows, sort)
        total = len(sorted_rows)
        page_rows = sorted_rows[bounded_offset : bounded_offset + bounded_limit]
        turns_by_task = (
            _load_turns_by_task(mdb, [r["task_id"] for r in page_rows]) if include_turns and page_rows else {}
        )

    return {
        "window_days": window_days,
        "filters": filters,
        "sort": sort,
        "total": total,
        "limit": bounded_limit,
        "offset": bounded_offset,
        "tasks": [
            _format_task_record(r, turns_by_task.get(r["task_id"], []) if include_turns else None)
            for r in page_rows
        ],
    }


def task_detail(task_id: str, *, refresh: bool = False) -> dict[str, Any] | None:
    """Return full telemetry and every turn for a single task ID."""
    if not task_id:
        return None
    if refresh:
        sync(force=True)
    with metrics_db() as mdb:
        row = mdb.execute("SELECT * FROM task_metrics WHERE task_id=?", (task_id,)).fetchone()
        if row is None:
            return None
        turns = [
            dict(r)
            for r in mdb.execute(
                "SELECT * FROM turn_metrics WHERE task_id=? ORDER BY turn_index", (task_id,)
            )
        ]
    return _format_task_record(dict(row), turns)


# ---------------------------------------------------------------------------
# CLI inspector & backfill entrypoint
# ---------------------------------------------------------------------------


def _fmt_ms(ms: int | float | None) -> str:
    if ms is None:
        return "-"
    sec = float(ms) / 1000.0
    if sec < 60:
        return f"{sec:.1f}s"
    if sec < 3600:
        return f"{sec / 60:.1f}m"
    return f"{sec / 3600:.2f}h"


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Agent Hub performance telemetry CLI & backfill")
    parser.add_argument("--days", default="7", help="Lookback days (1-365 or 'all')")
    parser.add_argument("--agent", default=None, help="Filter by agent (agy, claude, codex, cmd)")
    parser.add_argument("--model", default=None, help="Filter by model identifier")
    parser.add_argument("--project", default=None, help="Filter by project_id")
    parser.add_argument("--source", default=None, help="Filter by source_kind (all, hub, imported, subagent)")
    parser.add_argument("--status", default=None, help="Filter by task status")
    parser.add_argument("--sort", default="recent", help="Sort recent tasks (recent, slowest, turns, tokens, worst)")
    parser.add_argument("--tasks", type=int, default=10, help="Number of recent/worst tasks to display")
    parser.add_argument("--task", default=None, help="Inspect one task_id with per-turn breakdown")
    parser.add_argument("--turns", action="store_true", help="Include per-turn rows in task output")
    parser.add_argument("--rebuild", action="store_true", help="Rebuild all metrics and rescan all native transcripts")
    parser.add_argument("--json", action="store_true", help="Print raw JSON output")
    args = parser.parse_args(argv)

    raw_days = str(args.days).strip().lower()
    days = None if raw_days in {"all", "0", "none"} else int(raw_days)

    if args.rebuild:
        res = sync(force=True, rebuild=True, max_scan_seconds=None)
        if not args.json:
            print(f"Rebuild complete: synced={res['synced']} removed={res['removed']} elapsed={res['elapsed_ms']}ms")

    if args.task:
        detail = task_detail(args.task, refresh=not args.rebuild)
        if detail is None:
            print(f"Task not found: {args.task}", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(detail, indent=2))
            return 0
        print(
            f"{detail['task_id']} [{detail['agent']}/{detail['model'] or 'unspecified'}] "
            f"status={detail['status']} source={detail['source_kind']} "
            f"wall={_fmt_ms(detail['wall_duration_ms'])} active={_fmt_ms(detail['active_duration_ms'])} "
            f"turns={detail['turn_count']} llm_calls={detail['llm_calls']} "
            f"tok={detail['tokens']['input']}in/{detail['tokens']['output']}out/{detail['tokens']['cache_read']}cr"
        )
        if detail.get("initial_prompt"):
            print(f"Prompt: {detail['initial_prompt'][:220]}")
        for t in detail.get("turns", []):
            print(
                f"  Turn {t['turn_index']}: model={t['model']} dur={_fmt_ms(t['duration_ms'])} "
                f"ttfa={_fmt_ms(t['ttfa_ms'])} tools={t['tool_calls']} err={t['tool_errors']} "
                f"outcome={t['outcome']} tok={t['tokens']['input']}in/{t['tokens']['output']}out"
            )
        return 0

    snap = snapshot(
        days=days,
        agent=args.agent,
        model=args.model,
        project_id=args.project,
        source=args.source,
        status=args.status,
        sort=args.sort,
        include_turns=args.turns,
        refresh=not args.rebuild,
        limit=args.tasks,
    )
    if args.json:
        print(json.dumps(snap, indent=2))
        return 0

    s = snap["summary"]
    t = s["tasks"]
    tu = s["turns"]
    tok = s["tokens"]
    window_label = f"{snap['window_days']}d" if snap["window_days"] else "all"
    print(
        f"Window: {window_label} | Score: {s['score']}/100 | "
        f"Tasks: {t['total']} (fin={t['finished']} fail={t['failed']} stop={t['stopped']} act={t['active']}) | "
        f"Task dur p50={_fmt_ms(t['duration_p50_ms'])} p95={_fmt_ms(t['duration_p95_ms'])} | "
        f"Turns: {tu['total']} ({tu['avg_per_task']}/task, turn p50={_fmt_ms(tu['duration_p50_ms'])}, ttfa p50={_fmt_ms(tu['ttfa_p50_ms'])})"
    )
    print(
        f"Tokens ({tok['tasks_with_usage']}/{t['total']} tasks, {tok['llm_calls']} LLM calls): "
        f"in={tok['input']:,} out={tok['output']:,} cache_read={tok['cache_read']:,} "
        f"cache_write={tok['cache_write']:,} reasoning={tok['reasoning']:,}"
        + (f" cost=${tok['cost_usd']:.4f}" if tok["cost_usd"] is not None else "")
    )
    print("\nAgents:")
    for a in snap["agents"]:
        print(
            f"  {a['agent']:<7} score={a['score']:>3} tasks={a['tasks']['total']:>3} "
            f"fail={a['tasks']['failed']:>2} task_p50={_fmt_ms(a['tasks']['duration_p50_ms']):>6} "
            f"turn_p50={_fmt_ms(a['turns']['duration_p50_ms']):>6} ttfa_p50={_fmt_ms(a['turns']['ttfa_p50_ms']):>6} "
            f"thrash={(a['tools']['thrash_rate'] or 0)*100:4.1f}% tok_tasks={a['tokens']['tasks_with_usage']:>3} flags={a['flags']}"
        )
    print("\nTop Models:")
    for m in snap["models"][:15]:
        print(
            f"  {m['agent']}/{m['model']:<32} score={m['score']:>3} tasks={m['tasks']['total']:>3} "
            f"turns={m['turns']['total']:>4} task_p50={_fmt_ms(m['tasks']['duration_p50_ms']):>6} "
            f"turn_p50={_fmt_ms(m['turns']['duration_p50_ms']):>6} tok_tasks={m['tokens']['tasks_with_usage']:>3}"
        )
    if snap["recent_tasks"]:
        print(f"\nRecent/Sorted Tasks ({args.sort}):")
        for r in snap["recent_tasks"]:
            print(
                f"  {r['task_id']} [{r['agent']}/{r['model'] or '?'}] {r['status']} "
                f"src={r['source_kind']} wall={_fmt_ms(r['wall_duration_ms'])} "
                f"turns={r['turn_count']} tools={r['tool_calls']} "
                f"tok={r['tokens']['input']}in/{r['tokens']['output']}out"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
