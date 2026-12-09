"""Compact, evidence-based activity summaries; tool calls mapped to common classifications."""

import json
import re
import shlex
from pathlib import PurePosixPath


def compact(value, limit=100):
    text = re.sub(r'\s+', ' ', str(value or '')).strip()
    text = re.sub(r'\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b', '[id]', text, flags=re.I)
    text = re.sub(r'/(?:home|Users)/[^/\s]+/', '~/', text)
    return text if len(text) <= limit else text[:limit - 1].rstrip() + '…'


def _object(value):
    if isinstance(value, dict):
        return value
    try:
        decoded = json.loads(value)
        return decoded if isinstance(decoded, dict) else {}
    except (ValueError, TypeError):
        return {}


def _text(value):
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def _path(value):
    value = str(value or '')
    value = re.sub(r'^/(?:home|Users)/[^/]+/(?:projects/[^/]+/)?', '', value)
    return compact(value, 72)


SEARCH_COMMANDS = {'rg', 'fd', 'zg', 'grep', 'egrep', 'fgrep', 'glob', 'find', 'locate', 'which', 'whereis', 'ack', 'ag', 'zgrep'}
READ_COMMANDS = {'cat', 'head', 'tail', 'less', 'more', 'bat', 'ls', 'tree', 'file', 'stat'}
EDIT_COMMANDS = {'sed', 'awk', 'touch', 'mkdir', 'rm', 'rmdir', 'cp', 'mv', 'chmod', 'chown', 'truncate', 'tee'}

SEARCH_TOOLS = {
    'rg', 'fd', 'zg', 'grep', 'egrep', 'fgrep', 'glob', 'find', 'find_by_name',
    'grep_search', 'search_files', 'file_search', 'search_code', 'code_search',
    'search_web', 'web_search', 'google_search', 'codegraph', 'codegraph_explore',
    'zvec_grep', 'search_language_items'
}
BROWSER_TOOLS = {'read_browser_page', 'browse', 'browser_action', 'click', 'navigate_browser', 'playwright'}
READ_TOOLS = {
    'view_file', 'read_file', 'read_directory', 'list_dir', 'read_url_content',
    'read_resource', 'list_resources', 'fetch_web_page',
    'read_table', 'get_learning_snapshot', 'get_active_session', 'get_listening_drill',
    'get_today_plan', 'get_due_items', 'get_item_progress', 'get_recent_sessions',
    'get_skill_breakdown', 'get_milestone_progress', 'get_conference_context'
}
EDIT_TOOLS = {
    'replace_file_content', 'multi_replace_file_content', 'write_to_file',
    'write_file', 'edit_file', 'sed_file', 'notebook_edit', 'patch', 'apply_patch',
    'delete_file', 'record_evidence', 'record_evidence_batch', 'upsert_language_items',
    'complete_daily_activity', 'save_learning_note', 'record_review_results',
    'record_conversation_assessment', 'record_boss_battle'
}
AGENT_TOOLS = {'invoke_subagent', 'define_subagent', 'manage_subagents', 'send_message', 'subagent'}
QUESTION_TOOLS = {'ask_question', 'question', 'prompt_user'}
SCHEDULE_TOOLS = {'schedule', 'timer', 'cron'}
IMAGE_TOOLS = {'generate_image', 'create_image'}

SHELL_OPERATORS = {'|', '||', '&&', ';', '&', '|&', '>', '>>', '<', '<<', '2>', '2>>', '&>', '&>>'}


def _leading_executables(words):
    """First word of every pipeline/list segment, ignoring shell operators."""
    leads, at_start = [], True
    for word in words:
        if word in SHELL_OPERATORS:
            at_start = True
            continue
        if at_start:
            at_start = False
            leads.append(PurePosixPath(word).name.lower())
    return leads


def _classify_command(command):
    try:
        words = shlex.split(command)
    except ValueError:
        words = []
    exe = PurePosixPath(words[0]).name.lower() if words else ''
    if not exe:
        m = re.match(r'^\s*([a-zA-Z0-9_.-]+)', command)
        exe = m.group(1).lower() if m else ''

    sensitive = re.search(r'\b(rm|sudo|chmod|chown|kill|truncate|curl|wget)\b|\bgit\s+(reset|clean|push)\b|\b(DROP|DELETE|GRANT|REVOKE)\b', command, re.I)
    compound = bool(re.search(r'[;|&<>\n`]|\$\(', command))
    paths = [p for p in words[1:] if not p.startswith('-')] if len(words) > 1 else []

    # Git command
    if exe == 'git' or (re.search(r'\bgit(\.exe)?\s+', command)) or command.strip() == 'git':
        return 'Git', 'git', compact(command), paths

    # Sensitive/compound handling
    if compound and sensitive:
        tool_call = sensitive.group(1) or exe
        summary = compact(command)
        if sensitive.start() > 60:
            summary = compact(sensitive.group() + ' · ' + command)
        cat = 'Edit' if tool_call in {'rm', 'chmod', 'chown', 'truncate'} else 'Git' if 'git' in tool_call else 'Command'
        return cat, tool_call, summary, paths

    # Search commands stay Search through pipes, redirects, quoted regex and `cd &&` chains.
    leads = _leading_executables(words) or ([exe] if exe else [])
    search = next((lead for lead in leads if lead in SEARCH_COMMANDS or 'codegraph' in lead or 'zvec' in lead), '')
    if search:
        return 'Search', search, compact(command), paths

    if compound:
        return 'Command', exe or 'command', compact(command), paths

    # Read
    if exe in READ_COMMANDS:
        if not sensitive and not compound and exe in {'cat', 'head', 'tail', 'read_file'}:
            p_list = words[1:]
            if exe in {'head', 'tail'}:
                p_list = words[3:] if len(words) > 2 and words[1] in {'-n', '-c'} else words[1:]
            p_list = [p for p in p_list if not p.startswith('-')]
            if p_list:
                summary = ('read ' + _path(p_list[0]) if len(p_list) == 1 else f'read {len(p_list)} files')
                return 'Read', exe, summary, p_list
        return 'Read', exe or 'read', compact(command), paths

    # Edit
    if exe in EDIT_COMMANDS:
        return 'Edit', exe or 'edit', compact(command), paths

    # Test
    if re.search(r'\b(pytest|unittest|vitest|jest)\b|\b(?:npm|pnpm|yarn|bun)\s+(?:run\s+)?test\b|\bcargo\s+test\b|\bgo\s+test\b', command):
        return 'Test', exe if exe not in {'run_command', 'shell_command', 'command_execution', 'bash', 'sh'} else 'test', compact(command), paths

    # Build
    if re.search(r'\b(?:npm|pnpm|yarn|bun)\s+(?:run\s+)?build\b|\bcargo\s+build\b|\bmake\b|\bcmake\b|\bninja\b|\btsc\b', command):
        return 'Build', exe if exe not in {'run_command', 'shell_command', 'command_execution', 'bash', 'sh'} else 'build', compact(command), paths

    summary = compact(command)
    if sensitive and sensitive.start() > 60:
        summary = compact(sensitive.group() + ' · ' + command)
    return 'Command', exe or 'command', summary, paths


def _classify_tool(name, args, command=None, patch=None, kind=None):
    if command:
        return _classify_command(str(command))
    lower = name.lower()
    paths = []

    if patch:
        paths = re.findall(r'^\*\*\* (?:Add|Update|Delete) File: (.+)$', str(patch), re.M)
        deleted = re.findall(r'^\*\*\* Delete File: (.+)$', str(patch), re.M)
        summary = ('deleted ' + _path(deleted[0]) if len(paths) == len(deleted) == 1 else
                   f'edited {len(paths)} files' if len(paths) != 1 else 'edited ' + _path(paths[0]))
        if not paths:
            summary = 'patch details available'
        if deleted and not (len(paths) == len(deleted) == 1):
            summary += f' · {len(deleted)} deleted'
        return 'Edit', 'patch', summary, paths

    if kind == 'file_change':
        changes = args.get('changes') or []
        changes = changes if isinstance(changes, list) else []
        paths = [c.get('path', '') for c in changes if isinstance(c, dict)]
        deleted = [c for c in changes if isinstance(c, dict) and c.get('kind') in {'delete', 'deleted'}]
        summary = ('edited ' + _path(paths[0])) if len(paths) == 1 else f'edited {len(paths)} files'
        if not paths:
            summary = 'changes reported'
        if deleted:
            summary = ('deleted ' + _path(paths[0])) if len(paths) == len(deleted) == 1 else summary + f' · {len(deleted)} deleted'
        return 'Edit', 'file_change', summary, paths

    if lower.startswith('git') or '_git' in lower or 'git' in lower:
        return 'Git', name, compact(name), []

    # Check browser tools first before read tools
    if lower in BROWSER_TOOLS or 'browser' in lower or 'playwright' in lower:
        return 'Browser', name, compact(name), []

    # Check web searches or codegraph
    if 'codegraph' in lower:
        q = args.get('query') or args.get('symbol') or ''
        summary = f'searched {compact(q)}' if q else 'codegraph search'
        return 'Search', name, summary, []

    if kind == 'web_search' or 'web' in lower or 'search_query' in args:
        queries = args.get('search_query') or []
        query = args.get('query') or (queries[0].get('q') if queries and isinstance(queries[0], dict) else '')
        summary = f'searched {compact(query)}' if query else name
        return 'Search', name, summary, []

    if lower in SEARCH_TOOLS or 'search' in lower or 'grep' in lower or 'find' in lower:
        query = args.get('query') or args.get('pattern') or args.get('symbol') or ''
        summary = f'searched {compact(query)}' if query else name
        return 'Search', name, summary, []

    if lower in READ_TOOLS or re.search(r'(read|list|view|inspect).*file|file.*(read|view|inspect)|^list_dir$|inspect.*workspace', lower) or re.search(r'^read_|_read$|\bread\b', lower):
        path = args.get('file_path') or args.get('path') or args.get('filename') or args.get('AbsolutePath')
        paths = [str(path)] if path else []
        summary = ('read ' + _path(path)) if path else re.sub(r'[_./]+', ' ', name).strip()
        return 'Read', name, summary, paths

    if lower in EDIT_TOOLS or re.search(r'(edit|write|delete|remove).*file|file.*(edit|write|delete|remove)', lower):
        path = args.get('file_path') or args.get('path') or args.get('filename') or args.get('TargetFile')
        verb = 'deleted' if re.search(r'delete|remove', lower) else 'edited'
        paths = [str(path)] if path else []
        summary = (verb + ' ' + _path(path)) if path else re.sub(r'[_./]+', ' ', name).strip()
        return 'Edit', name, summary, paths

    if 'test' in lower:
        return 'Test', name, re.sub(r'[_./]+', ' ', name).strip(), []

    if 'build' in lower or 'compile' in lower:
        return 'Build', name, re.sub(r'[_./]+', ' ', name).strip(), []

    if lower in AGENT_TOOLS or 'subagent' in lower:
        return 'Agent', name, re.sub(r'[_./]+', ' ', name).strip(), []

    if lower in QUESTION_TOOLS or 'question' in lower:
        raw_q = args.get('questions') or args.get('question')
        q_text = ''
        if isinstance(raw_q, str):
            try:
                parsed_q = json.loads(raw_q)
                if isinstance(parsed_q, list) and parsed_q:
                    q_text = parsed_q[0].get('question', '') if isinstance(parsed_q[0], dict) else str(parsed_q[0])
                elif isinstance(parsed_q, dict):
                    q_text = parsed_q.get('question', '')
                else:
                    q_text = raw_q
            except (ValueError, TypeError):
                q_text = raw_q
        elif isinstance(raw_q, list) and raw_q:
            q_text = raw_q[0].get('question', '') if isinstance(raw_q[0], dict) else str(raw_q[0])
        elif isinstance(raw_q, dict):
            q_text = raw_q.get('question', '')
        summary = compact(q_text or 'Question waiting for answer', 120)
        return 'Question', name, summary, []

    if lower in SCHEDULE_TOOLS or 'schedule' in lower or 'timer' in lower:
        return 'Schedule', name, compact(name), []

    if lower in IMAGE_TOOLS or 'image' in lower:
        return 'Image', name, compact(name), []

    if 'mcp' in lower or kind == 'mcp_tool_call':
        return 'MCP', name, compact(name), []

    if lower in {'run_command', 'shell_command', 'command_execution', 'exec_command'}:
        return 'Command', name, compact(name), []

    return 'Tool', name or 'tool', compact(name or 'details available'), []


AGY_TOOL_ALIASES = {
    'view_file': 'view_file',
    'write_to_file': 'write_to_file',
    'replace_file_content': 'replace_file_content',
    'multi_replace_file_content': 'multi_replace_file_content',
    'sed_file': 'edit_file',
    'notebook_edit': 'edit_file',
    'list_dir': 'read_directory',
    'find_by_name': 'search_files',
    'grep_search': 'search_files',
}
AGY_PATH_KEYS = ('AbsolutePath', 'TargetFile', 'DirectoryPath', 'FilePath', 'path')


def _agy_record(record):
    """Antigravity stream-json tool steps reuse the shared tool vocabulary."""
    if not isinstance(record, dict) or record.get('event') != 'step_update':
        return None
    step = record.get('step_update')
    if not isinstance(step, dict) or step.get('step_type') != 'tool':
        return None
    info = step.get('tool_info') if isinstance(step.get('tool_info'), dict) else {}
    parameters = info.get('parameters') if isinstance(info.get('parameters'), dict) else {}
    args = {}
    for key, value in parameters.items():
        if isinstance(value, str) and len(value) > 1 and value.startswith('"') and value.endswith('"'):
            try:
                value = json.loads(value)
            except ValueError:
                pass
        args[key] = value
    raw_name = str(info.get('name') or step.get('tool_name') or 'tool')
    path = next((args[key] for key in AGY_PATH_KEYS if isinstance(args.get(key), str)), None)
    if path and 'path' not in args:
        args['path'] = path
    common = {
        'type': 'custom_tool_call',
        'name': AGY_TOOL_ALIASES.get(raw_name, raw_name),
        'tool_name': raw_name,
        'command': args.get('CommandLine') or args.get('command') or args.get('cmd'),
        'path': path,
        'query': args.get('Query') or args.get('Pattern') or args.get('query'),
        'arguments': args,
        'call_id': 'agy-' + str(step.get('step_index')),
    }
    state = str(step.get('state') or '').upper()
    if state == 'ACTIVE':
        return {'type': 'response_item', 'payload': common}
    item = dict(common, aggregated_output=info.get('output', ''))
    duration = step.get('duration_seconds')
    if isinstance(duration, (int, float)) and duration >= 0:
        item['duration_ms'] = round(duration * 1000)
    if state != 'DONE':
        item['status'] = (state or 'unknown').lower()
    return {'type': 'item.completed', 'item': item}


CMD_TOOL_ALIASES = {
    'read_directory': 'read_directory',
    'grep': 'grep',
}
CMD_PATH_KEYS = ('path', 'file_path', 'absolute_path')
CMD_TOOL_EVENTS = {'tool_queued', 'tool_completed', 'tool_denied'}

CLAUDE_TOOL_ALIASES = {
    'read': 'read_file',
    'edit': 'edit_file',
    'multiedit': 'edit_file',
    'write': 'write_file',
    'notebookedit': 'notebook_edit',
    'task': 'invoke_subagent',
}


def claude_tool(name):
    """Claude Code's capitalized tool names mapped onto the shared vocabulary."""
    return CLAUDE_TOOL_ALIASES.get(str(name or '').strip().lower(), name)


def _cmd_record(record):
    """Command Code stream envelopes (`{"type":"event","event":{...}}`) become tool records."""
    if not isinstance(record, dict) or record.get('type') != 'event':
        return None
    event = record.get('event')
    if not isinstance(event, dict) or event.get('type') not in CMD_TOOL_EVENTS:
        return None
    args = event.get('input') if isinstance(event.get('input'), dict) else {}
    name = str(event.get('toolName') or 'tool')
    path = next((args[key] for key in CMD_PATH_KEYS if isinstance(args.get(key), str)), None)
    if not path and isinstance(args.get('paths'), list):
        path = next((item for item in args['paths'] if isinstance(item, str)), None)
    if path and 'path' not in args:
        args['path'] = path
    common = {
        'type': 'custom_tool_call',
        'name': CMD_TOOL_ALIASES.get(name, name),
        'tool_name': name,
        'command': args.get('command') or args.get('cmd'),
        'path': path,
        'query': args.get('pattern') or args.get('query'),
        'arguments': args,
        'call_id': str(event.get('toolCallId') or ''),
    }
    if event['type'] == 'tool_queued':
        return {'type': 'response_item', 'payload': common}
    if event['type'] != 'tool_denied':
        return None
    return {'type': 'item.completed', 'item': dict(common, error='denied')}


def normalize(record, call=None):
    """Return an activity message or None. `call` is the matched native call event."""
    if not isinstance(record, dict):
        return None
    source = record
    if record.get('event') == 'step_update' or record.get('type') == 'event':
        converted = _agy_record(record) if record.get('event') == 'step_update' else _cmd_record(record)
        if converted is None:
            return None
        record = converted
    payload = record.get('payload') if record.get('type') == 'response_item' else record.get('item', record)
    if not isinstance(payload, dict):
        return None
    kind = payload.get('type', '')
    supported = {'function_call', 'custom_tool_call', 'function_call_output', 'custom_tool_call_output',
                 'command_execution', 'file_change', 'mcp_tool_call', 'web_search', 'tool_call'}
    if kind not in supported:
        return None
    is_result = kind.endswith('_output') or record.get('type') == 'item.completed'
    original = (call.get('payload') or call.get('item') or call) if isinstance(call, dict) else payload
    name = str(original.get('tool_name') or original.get('name') or original.get('tool') or original.get('type') or '')
    args_value = original.get('arguments', original.get('input', {}))
    args = _object(args_value)
    output = payload.get('output', payload.get('aggregated_output', payload.get('result', '')))
    output_text = _text(output)
    command = original.get('command') or args.get('cmd') or args.get('command') or args.get('CommandLine')
    patch = args.get('patch') or (args_value if isinstance(args_value, str) and '*** Begin Patch' in args_value else '')

    # Native exec wrappers contain code, not an operation. Extract only an explicit
    # quoted argument; never execute or evaluate agent-supplied JavaScript.
    if not command and isinstance(args_value, str):
        nested = re.search(r'tools\.([\w_]+)\s*\(', args_value)
        if nested and len(re.findall(r'tools\.[\w_]+\s*\(', args_value)) == 1:
            name = nested[1]
            for key, quoted in re.findall(r'\b(cmd|command|query|projectPath)\s*:\s*("(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\')', args_value):
                try:
                    args[key] = json.loads(quoted) if quoted.startswith('"') else quoted[1:-1]
                except ValueError:
                    pass
            command = args.get('cmd') or args.get('command')

    classification, tool_name, summary, paths = _classify_tool(name, args, command=command, patch=patch, kind=kind)

    # Specific MCP formatting
    if classification == 'MCP' and not command:
        parts = name.split('__')
        provider = str(original.get('server') or (parts[1] if len(parts) > 2 else ''))
        operation = parts[-1].removeprefix(provider + '_') if provider else name
        operation = re.sub(r'[_./]+', ' ', operation).strip()
        query = str(args.get('query') or args.get('sql') or '')
        sensitive = re.search(r'\b(DROP|DELETE|TRUNCATE|GRANT|REVOKE|ALTER)\b[^;]*', query, re.I)
        if sensitive:
            operation += ' · ' + compact(sensitive.group(), 60)
        summary = ' · '.join(filter(None, [compact(provider).capitalize(), compact(operation)]))

    exit_code = payload.get('exit_code', _object(output).get('exit_code'))
    if exit_code is None:
        match = re.search(r'(?:Process exited with code|exit(?:ed with)? code|exit_code["\s:]*)\s*:?\s*(-?\d+)', output_text, re.I)
        exit_code = int(match[1]) if match else None
    failed = bool(payload.get('error') or payload.get('isError') or _object(output).get('isError') or
                  payload.get('status') in {'failed', 'error', 'cancelled'} or exit_code not in (None, 0, '0'))
    outcomes = []

    if classification == 'Test':
        counts = re.findall(r'\b(\d+)\s+(passed|failed|skipped)\b', output_text, re.I)
        if counts:
            outcomes = list(dict.fromkeys(f'{n} {status.lower()}' for n, status in counts))
            failed = failed or any(status.lower() == 'failed' and int(n) > 0 for n, status in counts)
            summary = ' · '.join(outcomes)
            outcomes = []

    if command and re.search(r'\bgit\s+diff\b', str(command)):
        stat = re.search(r'(\d+) files? changed(?:, (\d+) insertions?\(\+\))?(?:, (\d+) deletions?\(-\))?', output_text)
        if stat:
            classification, summary = 'Git', f'{stat[1]} files · +{stat[2] or 0} −{stat[3] or 0}'
        elif re.search(r'^\d+\s+\d+\s+.+$', output_text, re.M):
            stats = re.findall(r'^(\d+)\s+(\d+)\s+(.+)$', output_text, re.M)
            classification, summary = 'Git', f'{len(stats)} files · +{sum(int(x[0]) for x in stats)} −{sum(int(x[1]) for x in stats)}'

    duration = payload.get('duration_ms')
    seconds = f'{duration / 1000:g}s' if isinstance(duration, (int, float)) and duration >= 0 else ''
    if classification == 'Build' and is_result and not failed and (exit_code in (0, '0') or payload.get('status') == 'completed'):
        summary = 'completed' + (' in ' + seconds if seconds else '')
        seconds = ''

    if failed:
        outcomes.append(f'exit {exit_code}' if exit_code not in (None, 0, '0') else 'failed')
    if seconds:
        outcomes.append(seconds)

    if summary in {'function call', 'custom tool call', 'tool call', 'functions exec', 'exec', 'function_call', 'custom_tool_call'}:
        summary = ''
    if kind.endswith('_output') and not call:
        summary = ''
    summary = summary or ('result received' if is_result else 'details available')
    title = ' · '.join(filter(None, [classification, compact(summary)] + outcomes))

    # Full input without output
    full_tool = str(original.get('tool_name') or original.get('name') or original.get('tool') or original.get('type') or tool_name)
    tool_input = args_value if (isinstance(args_value, dict) and args_value) or (isinstance(args_value, str) and args_value.strip()) else args
    if not tool_input and command:
        tool_input = {'command': command}
    elif not tool_input and patch:
        tool_input = {'patch': patch}

    return {
        'role': 'activity',
        'text': title,
        'activity': {
            'category': classification,
            'classification': classification,
            'tool': tool_name,
            'full_tool': full_tool,
            'input': tool_input,
            'summary': compact(summary),
            'outcome': ' · '.join(outcomes),
            'failed': failed,
            'group': '',
            'paths': paths,
            'phase': 'result' if is_result else 'call',
            'call_id': payload.get('call_id') or original.get('call_id') or payload.get('id'),
        },
        'raw': source if not call else {'call': call, 'result': record}
    }
