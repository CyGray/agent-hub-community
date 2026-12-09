#!/usr/bin/env python3
"""PreToolUse hook: block the native question tool in the Hub.

Antigravity (agy) and Claude Code have no mod system, so their native question
tools cannot be shadowed. This hook denies it and hands the model a redirect to
the Hub's own tool (``hub_ask_user_question``, served by ``hub_ask_mcp.py``) -
the same two halves ``mods/agent-hub-ask.ts`` gives Command Code. The two agents
send different payloads and expect different outputs, so both contracts are
spoken here:

- agy: input ``{"toolCall": {"name": ...}}``, output ``{"decision": "deny"}``.
- Claude Code: input ``{"hook_event_name": ..., "tool_name": ...}``, output
  ``{"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny"}}``.

Only the native question tool is matched; every other tool is allowed.

It only acts in a Hub-run session. The agent inherits the Hub-set
``AGENT_HUB_URL`` into the hook process; a raw ``sag``/``sclaude`` session has
none, so the hook allows the native tool and leaves it untouched.
"""

from __future__ import annotations

import json
import os
import sys


def redirect_reason(native_tool):
    return (
        f'In the Agent Hub, ask with the hub_ask_user_question tool, not the '
        f'native {native_tool}: the Hub renders the question in the conversation '
        'and returns the user\'s real answer. Never select an option on the '
        'user\'s behalf. If hub_ask_user_question is unavailable, ask the '
        'question as plain text and stop.'
    )


def main():
    try:
        payload = json.load(sys.stdin)
    except (json.JSONDecodeError, ValueError):
        payload = {}
    if payload.get('hook_event_name') is not None:
        tool = str(payload.get('tool_name') or '')
        if not os.environ.get('AGENT_HUB_URL') or tool != 'AskUserQuestion':
            print(json.dumps({}))
            return 0
        print(json.dumps({'hookSpecificOutput': {
            'hookEventName': 'PreToolUse',
            'permissionDecision': 'deny',
            'permissionDecisionReason': redirect_reason('AskUserQuestion'),
        }}))
        return 0
    tool = str((payload.get('toolCall') or {}).get('name') or '')
    if not os.environ.get('AGENT_HUB_URL') or tool != 'ask_question':
        print(json.dumps({'decision': 'allow'}))
        return 0
    print(json.dumps({'decision': 'deny', 'reason': redirect_reason('ask_question')}))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
