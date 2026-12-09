"""Model discovery and static fallback catalogs for supported Hub coding agents."""
from __future__ import annotations

import concurrent.futures
import json
import re
import subprocess
import time
from typing import Any


def format_cmd_model_label(model_id: str, desc: str) -> str:
    """Derive a friendly, clean UI label for a Command Code model identifier."""
    short = model_id.split('/')[-1]
    if short.startswith('claude-'):
        parts = short.split('-')
        family = parts[1].capitalize() if len(parts) > 1 else ''
        v1 = parts[2] if len(parts) > 2 else ''
        v2 = parts[3] if len(parts) > 3 else ''
        version = f'{v1}.{v2}' if v2 else v1
        name = f'Claude {family} {version}'
    elif short.startswith('gpt-'):
        parts = short.split('-')
        ver = parts[1].upper()
        suffix = ' '.join(p.capitalize() for p in parts[2:]) if len(parts) > 2 else ''
        name = f'GPT-{ver}' + (f'-{suffix}' if suffix else '')
    elif model_id.startswith('google/'):
        name = short.replace('-', ' ').title()
    elif model_id.startswith('deepseek/'):
        name = short.replace('deepseek-', 'DeepSeek ').replace('-', ' ').title()
    elif model_id.startswith('xai/'):
        name = 'xAI ' + short.replace('-', ' ').title()
    elif model_id.startswith('meta/'):
        name = 'Meta ' + short.replace('-', ' ').title()
    else:
        name = short.replace('-', ' ').title()
    if '(recommended)' in desc.lower() and '(Recommended)' not in name:
        name += ' (Recommended)'
    return name


def model_options(conv: Any) -> dict[str, list[dict[str, Any]]]:
    """Return cached or freshly probed model options keyed by agent name."""
    if conv.LOCK.held_by_current_thread():
        return conv.without_global_lock(lambda: model_options(conv))
    if conv._models is not None and time.monotonic() - conv._models_stamp < conv.MODEL_CACHE_TTL:
        return conv._models
    with conv._models_lock:
        if conv._models is not None and time.monotonic() - conv._models_stamp < conv.MODEL_CACHE_TTL:
            return conv._models
        result: dict[str, list[dict[str, Any]]] = {'codex': [], 'agy': [], 'cmd': [], 'claude': []}
        try:
            payload = json.loads(conv.MODEL_CACHE_PATH.read_text())
            result['codex'] = [
                {
                    'id': model['slug'],
                    'label': model.get('display_name') or model['slug'],
                    'reasoning_efforts': [
                        level['effort']
                        for level in model.get('supported_reasoning_levels', [])
                        if isinstance(level, dict) and isinstance(level.get('effort'), str)
                    ],
                }
                for model in payload.get('models', [])
                if model.get('visibility') == 'list'
                and isinstance(model.get('slug'), str)
                and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,119}', model['slug'])
            ]
        except (OSError, ValueError, AttributeError, TypeError):
            pass

        def fetch_agy() -> list[dict[str, Any]]:
            models: list[dict[str, Any]] = []
            try:
                agy_bin = conv.harness.agent_executable('agy') or 'agy'
                process = conv.subprocess.run([agy_bin, 'models'], capture_output=True, text=True, timeout=10)
                if process.returncode == 0:
                    for line in process.stdout.splitlines():
                        match = re.fullmatch(r'([A-Za-z0-9][A-Za-z0-9._:-]{0,119})\t(.+)', line.strip())
                        if match:
                            models.append({'id': match.group(1), 'label': match.group(2)})
            except (OSError, subprocess.TimeoutExpired):
                pass
            return models

        def fetch_cmd() -> list[dict[str, Any]]:
            models: list[dict[str, Any]] = []
            try:
                cmd_bin = conv.harness.agent_executable('cmd')
                if cmd_bin:
                    process = conv.subprocess.run([cmd_bin, '--list-models'], capture_output=True, text=True, timeout=10)
                    if process.returncode == 0:
                        for line in process.stdout.splitlines():
                            line = line.strip()
                            if not line or line.startswith((
                                'Available models', 'Pass the full', 'cmd --model',
                                'Docs:', 'Decision models', 'typesafe/',
                            )):
                                continue
                            if line in ('Open Source', 'Anthropic', 'OpenAI', 'Google', 'Sakana', 'Meta', 'xAI'):
                                continue
                            match = re.match(r'^([A-Za-z0-9_./:-]{1,119})\s+(.+)$', line)
                            if match:
                                mid = match.group(1)
                                desc = match.group(2).strip()
                                models.append({'id': mid, 'label': conv._format_cmd_model_label(mid, desc)})
            except (OSError, subprocess.TimeoutExpired):
                pass
            return models

        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
                f_agy = executor.submit(fetch_agy)
                f_cmd = executor.submit(fetch_cmd)
                result['agy'] = f_agy.result()
                result['cmd'] = f_cmd.result()
        except Exception:
            pass

        for agent, fallback in conv.MODEL_FALLBACKS.items():
            if not result[agent]:
                result[agent] = [{'id': model_id, 'label': label} for model_id, label in fallback]
        for model in result['claude']:
            model['reasoning_efforts'] = ['low', 'medium', 'high', 'xhigh', 'max']
        try:
            cached = max(conv.CMD_MODEL_CACHE_DIR.glob('catalog-*.json'), key=lambda path: path.stat().st_mtime)
            entries = json.loads(cached.read_text())['body']['data']
            efforts = {item['id']: item.get('reasoningEfforts') or [] for item in entries}
            for model in result['cmd']:
                model['reasoning_efforts'] = efforts.get(model['id'], [])
        except (OSError, ValueError, KeyError, TypeError):
            pass
        variants: dict[str, dict[str, str]] = {}
        for model in result['agy']:
            match = re.fullmatch(r'(.+)-(low|medium|high)', model['id'])
            if match:
                variants.setdefault(match[1], {})[match[2]] = model['id']
        for model in result['agy']:
            match = re.fullmatch(r'(.+)-(low|medium|high)', model['id'])
            if match and len(variants[match[1]]) > 1:
                model['family'] = match[1]
                model['effort_models'] = variants[match[1]]
                model['reasoning_efforts'] = [level for level in ('low', 'medium', 'high') if level in variants[match[1]]]
        conv._models, conv._models_stamp = result, time.monotonic()
        return result
