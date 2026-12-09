"""Lightweight session naming for Hub-created terminals.

One cheap model answers one question: what short dash-separated name should
this session use? That answer becomes the scx/sag/scc session name, the tmux
session name, and the pane title, so the same name is visible everywhere.

Nothing here may block or fail a conversation. An unavailable model, a
timeout, or an unparseable reply degrades to the caller's slug fallback.
"""
from __future__ import annotations

import contextlib
import os
import re
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import harness
import hub_logger

logger = hub_logger.get_logger('session_namer')

DEFAULT_PROVIDER = 'agy'
DEFAULT_MODELS = (
    'gemini-4-hydrogen-low',
)
DEFAULT_EFFORT = 'low'
SUPPORTED_PROVIDERS = frozenset({'agy', 'cmd'})
NAME_WORDS = 3
NAME_LENGTH = 32
EXCERPT_LENGTH = 600
CHAIN_TIMEOUT = 45
ATTEMPT_TIMEOUT = 25
# A create request that waits for its name is answering a client, so it gets a
# shorter budget than a background pass: a slow namer must not stall the caller.
REQUEST_TIMEOUT = 20
CACHE_LIMIT = 128
CREDIT_AUTH_COOLDOWN = 20 * 60
TIMEOUT_COOLDOWN = 5 * 60
TIMEOUT_THRESHOLD = 2
DISABLED_VALUES = frozenset({'0', 'off', 'false', 'no'})
NAME_PATTERN = re.compile(r'^[a-z0-9]+(?:-[a-z0-9]+){0,%d}$' % (NAME_WORDS - 1))
NAME_TEXT_PATTERN = re.compile(r'^[A-Za-z0-9][A-Za-z0-9 ._-]*$')
NAME_PREFIX_PATTERN = re.compile(r'^(?:session[ _-]?)?name\s*[:\-]\s*', re.IGNORECASE)
MODEL_PATTERN = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:/-]{0,119}')
CREDIT_AUTH_ERROR_PATTERN = re.compile(
    r'insufficient\s+credits?|unauthorized|forbidden|\b401\b|\b402\b|\b403\b|quota|billing|'
    r'payment\s+required|auth(?:entication)?\s+(?:failed|expired|invalid|required)|'
    r'token[_\s]?(?:expired|revoked|invalid)|not\s+logged\s+in|model_not_in_plan',
    re.IGNORECASE,
)
# A lone word like "agent" names nothing; prefer the caller's slug fallback.
GENERIC_NAMES = frozenset({
    'agent', 'app', 'bug', 'chat', 'code', 'coding', 'dev', 'feature', 'fix', 'help',
    'issue', 'project', 'request', 'session', 'stuff', 'task', 'test', 'thing', 'update', 'work',
})
# Prose ("I cannot help with that") is not a name, whatever the model intends.
PROSE_WORDS = frozenset({
    'a', 'an', 'and', 'are', 'at', 'be', 'but', 'by', 'can', 'cannot', 'could', 'for', 'from',
    'here', 'i', 'if', 'in', 'is', 'it', 'its', 'let', 'my', 'no', 'not', 'of', 'ok', 'okay',
    'on', 'or', 'our', 'please', 'should', 'sorry', 'sure', 'that', 'the', 'their', 'there',
    'this', 'to', 'unable', 'was', 'we', 'were', 'will', 'with', 'would', 'yes', 'you', 'your',
})

_CACHE = {}
_CACHE_LOCK = threading.Lock()
_BREAKER_LOCK = threading.Lock()
_PROVIDER_BREAKERS: dict[str, float] = {}
_MODEL_BREAKERS: dict[tuple[str, str], dict] = {}


def enabled():
    return os.environ.get('AGENT_HUB_SESSION_NAMER', '1').strip().lower() not in DISABLED_VALUES


def _infer_provider(model, executable_path=None):
    configured = os.environ.get('AGENT_HUB_SESSION_NAMER_PROVIDER', '').strip().lower()
    if configured in SUPPORTED_PROVIDERS:
        return configured
    if isinstance(model, str) and '/' in model:
        return 'cmd'
    if executable_path:
        base = os.path.basename(str(executable_path)).lower()
        if 'cmd' in base:
            return 'cmd'
    return DEFAULT_PROVIDER


def model_entries():
    """Return the (provider, model, effort) chain from env or defaults."""
    configured = os.environ.get('AGENT_HUB_SESSION_NAMER_MODELS', '').strip()
    if not configured:
        provider = os.environ.get('AGENT_HUB_SESSION_NAMER_PROVIDER', '').strip().lower()
        if provider not in SUPPORTED_PROVIDERS:
            provider = DEFAULT_PROVIDER
        return tuple((provider, model, DEFAULT_EFFORT) for model in DEFAULT_MODELS)
    chain = []
    for entry in configured.split(','):
        entry = entry.strip()
        if not entry:
            continue
        parts = entry.split(':', 2)
        head = parts[0].strip().lower()
        if len(parts) >= 2 and head in SUPPORTED_PROVIDERS:
            provider = head
            model = parts[1].strip()
            effort = parts[2].strip() if len(parts) > 2 else ''
        else:
            model, _, effort = entry.partition(':')
            model = model.strip()
            provider = _infer_provider(model)
        effort = effort.strip() or DEFAULT_EFFORT
        if MODEL_PATTERN.fullmatch(model):
            chain.append((provider, model, effort))
    return tuple(chain)


def models():
    """Return the (model, effort) chain, newest first, from env or the defaults."""
    return tuple((model, effort) for _, model, effort in model_entries())


def executable(provider=DEFAULT_PROVIDER):
    """Resolve the agent CLI the way the harness does.

    The service runs with a systemd PATH that has no nvm bin directory, so the
    harness lookup (PATH first, configured Node bin second) is the only one that
    finds the CLI in production.
    """
    return harness.agent_executable(provider)


@contextlib.contextmanager
def _isolated_agy_environment(base_env):
    """Yield an env dict with an isolated HOME for `agy` that disables MCP servers."""
    env = dict(base_env)
    real_home = Path(env.get('HOME') or Path.home())
    real_cli = real_home / '.gemini' / 'antigravity-cli'
    token_path = real_cli / 'antigravity-oauth-token'
    if not token_path.exists():
        yield env
        return
    with tempfile.TemporaryDirectory(prefix='agent-hub-agy-namer-') as temp_home:
        root = Path(temp_home)
        cli_dir = root / '.gemini' / 'antigravity-cli'
        cache_dir = cli_dir / 'cache'
        config_dir = root / '.gemini' / 'config'
        cache_dir.mkdir(parents=True, exist_ok=True)
        config_dir.mkdir(parents=True, exist_ok=True)
        for name in ('antigravity-oauth-token', 'installation_id'):
            src = real_cli / name
            if src.exists():
                os.symlink(src, cli_dir / name)
        for name in ('onboarding.json', 'default_project_id.txt'):
            src = real_cli / 'cache' / name
            if src.exists():
                os.symlink(src, cache_dir / name)
        (config_dir / 'mcp_config.json').write_text('{"mcpServers":{}}\n', encoding='utf-8')
        env['HOME'] = temp_home
        yield env


def reset_circuit_breaker():
    """Clear all circuit breaker state (intended for tests)."""
    with _BREAKER_LOCK:
        _PROVIDER_BREAKERS.clear()
        _MODEL_BREAKERS.clear()


def circuit_breaker_state():
    """Return a snapshot of active breaker state for diagnostics and tests."""
    now = time.monotonic()
    with _BREAKER_LOCK:
        return {
            'providers': {
                provider: round(until - now, 3)
                for provider, until in _PROVIDER_BREAKERS.items()
                if until > now
            },
            'models': {
                f'{provider}:{model}': {
                    'remaining': round(max(0.0, state['open_until'] - now), 3),
                    'timeouts': state['timeouts'],
                }
                for (provider, model), state in _MODEL_BREAKERS.items()
                if state['open_until'] > now or state['timeouts'] > 0
            },
        }


def _is_circuit_open(provider, model):
    now = time.monotonic()
    with _BREAKER_LOCK:
        provider_until = _PROVIDER_BREAKERS.get(provider, 0.0)
        if provider_until > now:
            return True
        state = _MODEL_BREAKERS.get((provider, model))
        if not state:
            return False
        if state['open_until'] > now:
            return True
        if state['open_until'] > 0.0:
            # Half-open after timeout cooldown: next timeout re-opens immediately.
            state['open_until'] = 0.0
            state['timeouts'] = max(0, TIMEOUT_THRESHOLD - 1)
        return False


def _record_success(provider, model):
    with _BREAKER_LOCK:
        _PROVIDER_BREAKERS.pop(provider, None)
        _MODEL_BREAKERS.pop((provider, model), None)


def _record_timeout(provider, model):
    now = time.monotonic()
    with _BREAKER_LOCK:
        state = _MODEL_BREAKERS.setdefault((provider, model), {'open_until': 0.0, 'timeouts': 0})
        state['timeouts'] += 1
        if state['timeouts'] >= TIMEOUT_THRESHOLD:
            state['open_until'] = now + TIMEOUT_COOLDOWN
            logger.warning(
                "Session namer opened %ss circuit breaker for %s:%s after %s consecutive timeouts",
                TIMEOUT_COOLDOWN, provider, model, state['timeouts'],
            )


def _record_credit_auth_error(provider, model, detail):
    now = time.monotonic()
    until = now + CREDIT_AUTH_COOLDOWN
    with _BREAKER_LOCK:
        _PROVIDER_BREAKERS[provider] = max(_PROVIDER_BREAKERS.get(provider, 0.0), until)
        state = _MODEL_BREAKERS.setdefault((provider, model), {'open_until': 0.0, 'timeouts': 0})
        state['open_until'] = max(state['open_until'], until)
    logger.warning(
        "Session namer opened %ss circuit breaker for provider %s (%s): %s",
        CREDIT_AUTH_COOLDOWN, provider, model, detail,
    )


def excerpt(prompt):
    if not isinstance(prompt, str):
        return ''
    clean = re.sub(r'<PROJECT_RADAR>[\s\S]*?</PROJECT_RADAR>', '', prompt).strip()
    clean = re.sub(r'<task-notification>[\s\S]*?</task-notification>', '', clean).strip()
    clean = re.sub(r'<subagent_notification>[\s\S]*?</subagent_notification>', '', clean).strip()
    collapsed = re.sub(r'\s+', ' ', re.sub(r'[\x00-\x1f\x7f]+', ' ', clean or prompt)).strip()
    return collapsed[:EXCERPT_LENGTH]


def normalize(reply):
    """Extract a lowercase dash-separated name of at most NAME_WORDS words."""
    if not isinstance(reply, str):
        return None
    for line in reversed([line for line in reply.splitlines() if line.strip()]):
        candidate = NAME_PREFIX_PATTERN.sub('', line.strip().strip('`\'"*# \t')).strip()
        if ':' in candidate or '=' in candidate:
            candidate = re.split(r'[:=]', candidate)[-1].strip()
        if not candidate or len(candidate) > 120 or not NAME_TEXT_PATTERN.fullmatch(candidate):
            continue
        words = [word for word in re.split(r'[^A-Za-z0-9]+', candidate) if word]
        if not words or any(word.lower() in PROSE_WORDS for word in words):
            continue
        name = shorten('-'.join(word.lower() for word in words[:NAME_WORDS]))
        if NAME_PATTERN.fullmatch(name) and name not in GENERIC_NAMES:
            return name
    return None


def shorten(name):
    if len(name) <= NAME_LENGTH:
        return name
    trimmed = name[:NAME_LENGTH]
    return (trimmed.rsplit('-', 1)[0] if '-' in trimmed else trimmed).rstrip('-') or trimmed.rstrip('-')


def instruction(prompt):
    task = excerpt(prompt) or 'a new coding session'
    return (
        'Name this coding session after the work it does.\n'
        f'Task: {task}\n\n'
        f'Reply with only the name: at most {NAME_WORDS} lowercase words joined by dashes, like '
        'fix-login-redirect or parse-csv-export. Use two or three concrete words from the '
        'task, never a single generic word such as agent, session, task, or work. '
        'No quotes, no punctuation, nothing else.'
    )


def command(executable_path, model, effort, text, provider=None):
    resolved_provider = provider or _infer_provider(model, executable_path)
    if resolved_provider == 'cmd':
        return [
            executable_path,
            f'--print={text}',
            '--model', model,
            '--effort', effort,
            '--output-format', 'text',
            '--skip-onboarding',
            '--no-session',
            '--no-skills',
            '--max-turns', '1',
            '--permission-mode', 'plan',
        ]
    return [
        executable_path,
        '-p', text,
        '--model', model,
        '--effort', effort,
        '--output-format', 'text',
        '--disable-slash-commands',
    ]


def ask(executable_path, model, effort, text, timeout, provider=None):
    """One non-interactive, session-less model call; returns stdout or None."""
    resolved_provider = provider or _infer_provider(model, executable_path)
    base_env = harness.agent_environment(resolved_provider)
    env_ctx = (
        _isolated_agy_environment(base_env)
        if resolved_provider == 'agy'
        else contextlib.nullcontext(base_env)
    )
    try:
        with env_ctx as env:
            result = subprocess.run(
                command(executable_path, model, effort, text, provider=resolved_provider),
                capture_output=True,
                text=True,
                timeout=timeout,
                cwd=tempfile.gettempdir(),
                env=env,
                check=False,
            )
    except subprocess.TimeoutExpired as error:
        logger.warning("Session namer could not run %s: %s", model, type(error).__name__)
        _record_timeout(resolved_provider, model)
        return None
    except OSError as error:
        logger.warning("Session namer could not run %s: %s", model, type(error).__name__)
        return None
    if result.returncode != 0:
        combined = f"{result.stderr or ''}\n{result.stdout or ''}"
        detail = ' '.join(combined.split())[:120]
        logger.warning("Session namer model %s failed (exit %s): %s", model, result.returncode, detail)
        if CREDIT_AUTH_ERROR_PATTERN.search(combined):
            _record_credit_auth_error(resolved_provider, model, detail)
        return None
    if normalize(result.stdout) is None and CREDIT_AUTH_ERROR_PATTERN.search(result.stdout or ''):
        detail = ' '.join((result.stdout or '').split())[:120]
        _record_credit_auth_error(resolved_provider, model, detail)
        return None
    _record_success(resolved_provider, model)
    return result.stdout


def cached(prompt):
    with _CACHE_LOCK:
        return _CACHE.get(excerpt(prompt))


def remember(prompt, name):
    key = excerpt(prompt)
    with _CACHE_LOCK:
        while len(_CACHE) >= CACHE_LIMIT:
            _CACHE.pop(next(iter(_CACHE)))
        _CACHE[key] = name


def decide(prompt, timeout=None):
    """Return an agent-chosen session name, or None to keep the slug fallback."""
    if not enabled() or not excerpt(prompt):
        return None
    known = cached(prompt)
    if known:
        return known
    entries = model_entries()
    if not entries:
        return None
    text = instruction(prompt)
    deadline = time.monotonic() + (timeout or CHAIN_TIMEOUT)
    found_executable = False
    executables: dict[str, str | None] = {}
    for provider, model, effort in entries:
        if _is_circuit_open(provider, model):
            continue
        if provider not in executables:
            executables[provider] = (
                executable() if provider == DEFAULT_PROVIDER else executable(provider)
            )
        executable_path = executables[provider]
        if not executable_path:
            continue
        found_executable = True
        remaining = deadline - time.monotonic()
        if remaining <= 1:
            break
        reply = ask(executable_path, model, effort, text, min(remaining, ATTEMPT_TIMEOUT), provider=provider)
        name = normalize(reply)
        if name:
            _record_success(provider, model)
            remember(prompt, name)
            logger.info("Session namer chose %s with %s", name, model)
            return name
    if executables and not found_executable:
        logger.warning("Session namer is enabled but no %s CLI is on PATH", entries[0][0])
        return None
    logger.warning("Session namer fell back to the slug for this prompt")
    return None
