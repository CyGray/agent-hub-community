"""Logging infrastructure for Agent Hub.

Logs all warnings, errors, and operational events to:
1. Systemd Journal / stderr: formatted with levels and timestamps for journalctl.
2. Persistent log file (agent-hub.log): rotating file for full server history.
3. Persistent error file (agent-hub-errors.log): dedicated rotating file capturing
   ONLY warnings, errors, and critical events for focused debugging.
"""
from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import sys
import threading

# Directory & file locations
STATE_DIR = Path.home() / ".local/state/agent-hub"
LOG_DIR = Path(os.environ.get("AGENT_HUB_LOG_DIR", str(STATE_DIR)))
LOG_FILE = Path(os.environ.get("AGENT_HUB_LOG_FILE", str(LOG_DIR / "agent-hub.log")))
ERROR_LOG_FILE = Path(os.environ.get("AGENT_HUB_ERROR_LOG_FILE", str(LOG_DIR / "agent-hub-errors.log")))

MAX_BYTES = 10 * 1024 * 1024  # 10 MB
BACKUP_COUNT = 5

_INITIALIZED = False


# The harness owns the canonical redaction rules. Resolve its redactor once, lazily:
# an earlier version inserted the harness root into sys.path and imported the module on
# every formatted record, which leaked one sys.path entry (and one import lookup) per
# line logged. Redaction must also never fail open, so when the harness cannot be
# imported a local copy of the same rules still scrubs the line.
HARNESS_ROOT = Path(os.environ.get("AGENT_HARNESS_ROOT", str(Path(__file__).resolve().parent / "agent-harness")))
SECRET_KEY_PATTERN = (
    r"access[_-]?token|refresh[_-]?token|api[_-]?key|client[_-]?secret|secret[_-]?key"
    r"|private[_-]?key|aws[_-]?secret[_-]?access[_-]?key|password|passwd|credential|token|secret"
)
_FALLBACK_RULES = (
    (re.compile(r"(?i)(authorization\s*[:=]\s*bearer\s+)[^\s,;\"']+"), r"\1[REDACTED]"),
    (re.compile(rf"(?i)([\"']?(?:{SECRET_KEY_PATTERN})[\"']?\s*[:=]\s*[\"']?)[^\s,;\"']+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}"), "Bearer [REDACTED]"),
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"), "[REDACTED PRIVATE KEY]"),
    (re.compile(r"\b(?:gh[opurs]_[A-Za-z0-9_]+|xox[baprs]-[A-Za-z0-9-]+|sk-[A-Za-z0-9_-]+)\b"), "[REDACTED]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b"), "[REDACTED_JWT]"),
)
_redactor = None
_redactor_lock = threading.Lock()


def _fallback_redact(value: str) -> str:
    for pattern, replacement in _FALLBACK_RULES:
        value = pattern.sub(replacement, value)
    return value


def _resolve_redactor():
    try:
        import harness
        return harness.redact
    except Exception:
        pass
    root = str(HARNESS_ROOT)
    if root not in sys.path:
        sys.path.append(root)
    try:
        import harness
        return harness.redact
    except Exception:
        return _fallback_redact


def redact(value: str) -> str:
    """Redact a line for logging; never returns the input unscrubbed on failure."""
    global _redactor
    if _redactor is None:
        with _redactor_lock:
            if _redactor is None:
                _redactor = _resolve_redactor()
    try:
        return _redactor(value)
    except Exception:
        return _fallback_redact(value)


class RedactingFormatter(logging.Formatter):
    """Formats log records while applying redaction for sensitive secrets."""

    def format(self, record: logging.LogRecord) -> str:
        orig_name = record.name
        if orig_name.startswith("agent-hub."):
            record.name = orig_name[len("agent-hub."):]
        elif orig_name == "agent-hub":
            record.name = "hub"
        try:
            formatted = super().format(record)
        finally:
            record.name = orig_name

        return redact(formatted)


def init_logging(level: int = logging.INFO) -> None:
    """Initialize handlers for journal (stderr) and persistent log files."""
    global _INITIALIZED
    if _INITIALIZED:
        return

    # Ensure log directory exists with private permissions
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(LOG_DIR, 0o700)
        except OSError:
            pass
    except OSError as err:
        sys.stderr.write(f"agent-hub: [WARNING] Could not create {LOG_DIR}: {err}\n")

    root_logger = logging.getLogger("agent-hub")
    root_logger.setLevel(logging.DEBUG)  # Allow handlers to filter individually

    # Clean existing handlers to avoid duplicates
    for handler in list(root_logger.handlers):
        root_logger.removeHandler(handler)
        handler.close()

    # 1. Journal / Stderr handler
    # Tagged with 'agent-hub: ' prefix so journalctl entries are clearly scoped
    journal_formatter = RedactingFormatter(
        "agent-hub: [%(levelname)s] [%(name)s] %(message)s"
    )
    stderr_handler = logging.StreamHandler(sys.stderr)
    stderr_handler.setLevel(level)
    stderr_handler.setFormatter(journal_formatter)
    root_logger.addHandler(stderr_handler)

    # 2. Full persistent log file handler (INFO and above)
    file_formatter = RedactingFormatter(
        "[%(asctime)s] [%(levelname)s] [%(name)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    try:
        file_handler = RotatingFileHandler(
            str(LOG_FILE),
            maxBytes=MAX_BYTES,
            backupCount=BACKUP_COUNT,
            encoding="utf-8",
        )
        file_handler.setLevel(logging.INFO)
        file_handler.setFormatter(file_formatter)
        try:
            os.chmod(LOG_FILE, 0o600)
        except OSError:
            pass
        root_logger.addHandler(file_handler)
    except OSError as err:
        sys.stderr.write(f"agent-hub: [WARNING] Could not open {LOG_FILE}: {err}\n")

    # 3. Dedicated errors/warnings log file handler (WARNING and above only)
    try:
        error_file_handler = RotatingFileHandler(
            str(ERROR_LOG_FILE),
            maxBytes=MAX_BYTES,
            backupCount=BACKUP_COUNT,
            encoding="utf-8",
        )
        error_file_handler.setLevel(logging.WARNING)
        error_file_handler.setFormatter(file_formatter)
        try:
            os.chmod(ERROR_LOG_FILE, 0o600)
        except OSError:
            pass
        root_logger.addHandler(error_file_handler)
    except OSError as err:
        sys.stderr.write(f"agent-hub: [WARNING] Could not open {ERROR_LOG_FILE}: {err}\n")

    _INITIALIZED = True


def get_logger(name: str = "hub") -> logging.Logger:
    """Return a child or root logger for agent-hub."""
    if not _INITIALIZED:
        init_logging()
    if not name or name in ("agent-hub", "hub"):
        return logging.getLogger("agent-hub")
    if name.startswith("agent-hub."):
        return logging.getLogger(name)
    return logging.getLogger(f"agent-hub.{name}")


def get_recent_logs(level: str = "all", limit: int = 100) -> list[str]:
    """Read the last `limit` lines from the persistent log files for debugging."""
    target_file = ERROR_LOG_FILE if level.lower() in ("warn", "warning", "error") else LOG_FILE
    if not target_file.exists():
        return []
    try:
        with open(target_file, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
            return [line.rstrip("\r\n") for line in lines[-limit:]]
    except OSError:
        return []
