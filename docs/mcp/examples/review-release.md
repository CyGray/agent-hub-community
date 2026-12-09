---
title: Review a finished release
summary: Read a result and its diff, confirm the canonical checkout, then acknowledge or send it back.
updated: 2026-10-31
workflow: review-release
tools: get_agent_output, list_worktrees, get_worktree_diff, get_project_git_status, mark_reviewed
---

# Review a finished release

```mcp_call
{"tool": "get_agent_output", "arguments": {"conversation_id": "task-20261031-153906-23019fba", "messages": 2}}
```

```mcp_call
{"tool": "list_worktrees", "arguments": {"include_finished": true, "check_dirty": true, "limit": 10}}
```

```mcp_call
{"tool": "get_worktree_diff", "arguments": {"conversation_id": "task-20261031-153906-23019fba", "path": "hub_mcp_help.py", "staged": false}}
```

```mcp_call
{"tool": "get_project_git_status", "arguments": {"project_id": "agent-hub"}}
```

If the work is acceptable, acknowledge the exact completion:

```mcp_call
{"tool": "mark_reviewed", "arguments": {"conversation_id": "task-20261031-153906-23019fba", "completion_stamp": "stamp-from-get_agent_output"}}
```

Otherwise send a change request with `send_message`. Merging, resetting and
deploying stay with a human unless explicitly authorized.
