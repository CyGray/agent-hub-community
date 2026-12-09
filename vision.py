"""Vision parsing for Hub image attachments.

One cheap vision-capable model answers one question: what is in this image?
The answer rides into the conversation ahead of the user's own message, which
is what lets an attachment reach every agent - codex has a native image flag,
cmd and agy do not, and a description plus the stored path works the same for
all three.

Nothing here may block or fail a conversation. An unavailable model, a
timeout, or an unreadable file degrades to described=False, and the caller
still passes the stored path through to the agent.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import harness
import hub_logger

logger = hub_logger.get_logger('vision')

# The model answers one narrow question about one image, so the cheapest
# vision-capable member of the catalog is the right one. The chain is ordered by
# cost and tried in turn, exactly like session_namer.models(); effort is per
# model because not every model accepts the same levels (the V4 Flash vision
# experiment takes only high and max).
DEFAULT_MODELS = (
    ('deepseek/deepseek-v4.1-flash', 'low'),
    ('deepseek/deepseek-v4-flash-vision-exp', 'high'),
)
DEFAULT_EFFORT = 'low'
CHAIN_TIMEOUT = 90
ATTEMPT_TIMEOUT = 60
DESCRIPTION_LIMIT = 6000
DISABLED_VALUES = frozenset({'0', 'off', 'false', 'no'})
MODEL_PATTERN = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:/-]{0,119}')


def enabled() -> bool:
    return os.environ.get('AGENT_HUB_VISION', '1').strip().lower() not in DISABLED_VALUES


def models() -> tuple[tuple[str, str], ...]:
    """Return the (model, effort) chain from env or the defaults."""
    configured = os.environ.get('AGENT_HUB_VISION_MODELS', '').strip()
    if not configured:
        return tuple(DEFAULT_MODELS)
    chain = []
    for entry in configured.split(','):
        entry = entry.strip()
        if not entry:
            continue
        model, _, effort = entry.partition(':')
        model, effort = model.strip(), effort.strip() or DEFAULT_EFFORT
        if MODEL_PATTERN.fullmatch(model):
            chain.append((model, effort))
    return tuple(chain)


def executable() -> str | None:
    """Resolve the Command Code CLI the way the harness does.

    The service runs with a systemd PATH that has no nvm bin directory, so the
    harness lookup (PATH first, configured Node bin second) is the only one
    that finds the CLI in production.
    """
    return harness.agent_executable('cmd')


def instruction(path: str) -> str:
    return (
        'Read the image at ' + path + ' with read_file and describe it for a coding agent '
        'that cannot see it.\n\n'
        'Cover, in this order, and skip whatever is not present:\n'
        '1. What kind of image it is - screenshot, photo, diagram, chart, mockup, error dialog.\n'
        '2. Every piece of text you can read, verbatim: errors, code, stack traces, labels, '
        'numbers, button names.\n'
        '3. For a UI screenshot: which screen it shows, the layout, and the state it is in.\n'
        '4. Anything else materially relevant to acting on the image.\n\n'
        'Be specific and compact, and never speculate about anything you cannot actually see. '
        'Reply with the description only.'
    )


def command(executable_path: str, model: str, effort: str, text: str) -> list[str]:
    return [
        executable_path,
        f'--print={text}',
        '--model', model,
        '--effort', effort,
        '--output-format', 'text',
        '--skip-onboarding',
        '--no-session',
        '--no-skills',
        '--max-turns', '4',
        # Plan mode keeps read_file (how the image is attached at all) while
        # withholding every write tool: describing a picture never needs one.
        '--permission-mode', 'plan',
    ]


def ask(executable_path: str, model: str, effort: str, text: str, timeout: float, cwd: str) -> str | None:
    """One non-interactive, session-less model call; returns stdout or None."""
    try:
        result = subprocess.run(
            command(executable_path, model, effort, text),
            capture_output=True,
            text=True,
            timeout=timeout,
            # read_file only reaches inside the workspace, and the workspace is
            # the working directory, so the image's own directory is the one
            # place that always works.
            cwd=cwd,
            # The CLI is a `#!/usr/bin/env node` script; the harness environment
            # puts the configured Node bin back on PATH.
            env=harness.agent_environment('cmd'),
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        logger.warning("Vision model %s could not run: %s", model, type(error).__name__)
        return None
    if result.returncode != 0:
        detail = ' '.join((result.stderr or '').split())[:120]
        logger.warning("Vision model %s failed (exit %s): %s", model, result.returncode, detail)
        return None
    return result.stdout


def normalize(reply: str | None) -> str | None:
    """Trim a model reply down to a bounded, readable description."""
    if not isinstance(reply, str):
        return None
    text = reply.strip()
    if not text:
        return None
    # The CLI may precede the answer with progress chatter; keep it if it looks
    # like prose, since a description is free-form. Only collapse blank runs.
    text = re.sub(r'\n{3,}', '\n\n', text).strip()
    if len(text) > DESCRIPTION_LIMIT:
        text = text[:DESCRIPTION_LIMIT].rstrip() + '…'
    return text or None


def describe_image(image_path, timeout: float | None = None) -> dict:
    """Describe one image file; never raises.

    Returns {'text', 'model', 'described', 'error'}. A caller that gets
    described=False still has the stored path to hand to the agent.
    """
    result = {'text': '', 'model': None, 'described': False, 'error': ''}
    path = str(image_path)
    if not os.path.isfile(path):
        result['error'] = 'The image file is not readable'
        return result
    if not enabled():
        result['error'] = 'Image analysis is disabled'
        return result
    executable_path = executable()
    if not executable_path:
        logger.warning("Vision is enabled but no Command Code CLI is on PATH")
        result['error'] = 'The vision model is unavailable'
        return result

    # The sub-agent runs in a scratch directory holding only this image. Pointed
    # at the project instead, it explores the repository - which is both slower
    # and, under a turn cap, can end with no answer at all. The file is copied
    # rather than symlinked because read_file refuses a link that leaves the
    # workspace.
    try:
        with tempfile.TemporaryDirectory(prefix='agent-hub-vision-') as workspace:
            scratch = Path(workspace) / Path(path).name
            shutil.copyfile(path, scratch)
            text = instruction(scratch.name)
            deadline = time.monotonic() + (timeout or CHAIN_TIMEOUT)
            for model, effort in models():
                remaining = deadline - time.monotonic()
                if remaining <= 1:
                    break
                reply = ask(executable_path, model, effort, text, min(remaining, ATTEMPT_TIMEOUT), workspace)
                description = normalize(reply)
                if description:
                    result.update(text=description, model=model, described=True, error='')
                    logger.info("Vision described %s with %s", os.path.basename(path), model)
                    return result
    except OSError as error:
        logger.warning("Vision could not stage %s: %s", os.path.basename(path), type(error).__name__)
        result['error'] = 'The image could not be read'
        return result
    logger.warning("Vision fell back to the path only for %s", os.path.basename(path))
    result['error'] = 'The vision model did not return a description'
    return result
