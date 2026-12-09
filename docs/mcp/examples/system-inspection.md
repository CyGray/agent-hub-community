---
title: Inspect the running system end to end
summary: Read-only pass from connector capabilities to host health, projects, worktrees, agents and one agent's output.
updated: 2026-10-31
workflow: system-inspection
tools: get_capabilities, get_host_health, get_hub_overview, list_projects, get_project_overview, list_worktrees, get_agent_tree, list_conversations, get_agent_output
---

# Inspect the running system end to end

This is the read-only inspection order that answers most "what is happening
right now?" questions. It changes nothing: no writes, no restarts, no shell.

Start with the deployed surface. `docs_valid` false or a stale `updated` date
means the guide you are reading may not match the gateway.

```mcp_call
{"tool": "get_capabilities", "arguments": {}}
```

Next, separate host pressure from Hub readiness. Look at
`disks[].used_percent`, `memory`, `cpu.load_per_core`, `services.units`, and
`hub.health.queue_dispatcher_alive`. A 503-ready Hub with a live process points
at the database or dispatcher, not the process table.

```mcp_call
{"tool": "get_host_health", "arguments": {}}
```

Get the fleet view, including error counts and per-project activity.

```mcp_call
{"tool": "get_hub_overview", "arguments": {"include_attention": true}}
```

Resolve the project id before asking for project detail.

```mcp_call
{"tool": "list_projects", "arguments": {}}
```

Project detail adds active conversations, sibling agents, claims and recent
completions. Do not ask for every project when one is enough.

```mcp_call
{"tool": "get_project_overview", "arguments": {"project_id": "agent-hub", "limit": 5}}
```

Worktrees show what agents have checked out. Dirty state is read per worktree,
so keep the limit bounded on a busy host.

```mcp_call
{"tool": "list_worktrees", "arguments": {"include_finished": false, "check_dirty": true, "limit": 10}}
```

The agent tree shows parent/child spawn structure without finished nodes by
default. Raise `max_depth` only when you need the whole subtree.

```mcp_call
{"tool": "get_agent_tree", "arguments": {"include_finished": false, "max_depth": 3, "limit": 50}}
```

Narrow to work that is waiting on a person or review.

```mcp_call
{"tool": "list_conversations", "arguments": {"project_id": "agent-hub", "needs_attention": true, "limit": 10}}
```

Finally, read one finished agent's result, including branch, commit and error,
with a small number of trailing messages. Do not fetch transcripts you do not
need.

```mcp_call
{"tool": "get_agent_output", "arguments": {"conversation_id": "task-20261031-165643-f68dc5c5", "messages": 3}}
```

If this pass leaves a question about logs or a stuck queue, use the narrowest
bounded `run_command` for `journalctl` and a short timeout, and record what you
observed instead of guessing.
