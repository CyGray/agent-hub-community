---
title: Audit a project
summary: Read project context, claims and worktree state before touching a repository.
updated: 2026-10-31
workflow: audit-project
tools: list_projects, get_project_overview, get_project_git_status, list_worktrees, get_worktree_diff
---

# Audit a project

```mcp_call
{"tool": "list_projects", "arguments": {}}
```

```mcp_call
{"tool": "get_project_overview", "arguments": {"project_id": "agent-hub"}}
```

Read `active_siblings` and `claims` from the response. If another agent claims
the file you intend to edit, coordinate rather than overwrite.

```mcp_call
{"tool": "get_project_git_status", "arguments": {"project_id": "agent-hub"}}
```

```mcp_call
{"tool": "list_worktrees", "arguments": {"include_finished": true, "limit": 10}}
```

```mcp_call
{"tool": "get_worktree_diff", "arguments": {"conversation_id": "task-20261031-153906-23019fba"}}
```

Then read one file's diff when you need detail:

```mcp_call
{"tool": "get_worktree_diff", "arguments": {"conversation_id": "task-20261031-153906-23019fba", "path": "hub_mcp_tools.py", "staged": false}}
```

Worktree entries marked `stale_candidate` are informational. The connector
never cleans, prunes or deletes a worktree.
