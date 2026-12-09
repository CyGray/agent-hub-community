---
title: Fix a bug directly in a coding workspace
summary: Select a project, create a workspace from the current remote base, inspect and edit a file, run tests, review the diff and commit explicit paths.
updated: 2026-11-01
workflow: direct-coding-session
tools: create_coding_workspace, get_coding_workspace, workspace_list_files, workspace_read_file, workspace_edit_file, workspace_create_file, run_workspace_command, workspace_codegraph_status, workspace_codegraph, workspace_git_status, workspace_git_diff, workspace_git_log, workspace_git_commit, workspace_run_check, workspace_check_result, workspace_browser_smoke, workspace_release_snapshot
---

# Fix a bug directly in a coding workspace

Start from a project id returned by `list_projects`. Reuse a request id so a
retry returns the same worktree instead of creating a second one.

```mcp_call
{"tool": "create_coding_workspace", "arguments": {"project_id": "agent-hub", "request_id": "direct-fix-2026-10-31"}}
```

Confirm the branch, base and head before editing.

```mcp_call
{"tool": "get_coding_workspace", "arguments": {"workspace_id": "ws-0123456789abcdef"}}
```

List the directory, then read the file you intend to change. Keep the returned
`sha256` for the edit.

```mcp_call
{"tool": "workspace_list_files", "arguments": {"workspace_id": "ws-0123456789abcdef", "path": "src", "depth": 2, "limit": 100}}
```

```mcp_call
{"tool": "workspace_read_file", "arguments": {"workspace_id": "ws-0123456789abcdef", "path": "src/app.py", "limit": 200}}
```

Apply a unique search/replace and pass the hash so a stale read fails closed.

```mcp_call
{"tool": "workspace_edit_file", "arguments": {"workspace_id": "ws-0123456789abcdef", "path": "src/app.py", "expected_sha256": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef", "edits": [{"old_string": "return None", "new_string": "return value"}]}}
```

To add a new module without overwriting an existing file, create it through
the owned worktree rather than host-wide file tools.

```mcp_call
{"tool": "workspace_create_file", "arguments": {"workspace_id": "ws-0123456789abcdef", "path": "src/new_module.py", "content": "# New module\n"}}
```

The worktree may not have the project's CodeGraph index. Check this
workspace's index before querying it. If missing, initialize explicitly after
ensuring `.codegraph/` is Git-ignored.

```mcp_call
{"tool": "workspace_codegraph_status", "arguments": {"workspace_id": "ws-0123456789abcdef"}}
```

```mcp_call
{"tool": "workspace_codegraph", "arguments": {"workspace_id": "ws-0123456789abcdef", "mode": "query", "query": "app", "limit": 10}}
```

Run the narrow test while the working directory is pinned to the workspace.

```mcp_call
{"tool": "run_workspace_command", "arguments": {"workspace_id": "ws-0123456789abcdef", "command": "python3 -m pytest tests/test_app.py -q", "timeout_seconds": 300}}
```

For structured verification (instead of raw shell output), run a targeted
test, then retrieve its receipt using the returned check id.

```mcp_call
{"tool":"workspace_run_check","arguments":{"workspace_id":"ws-0123456789abcdef","kind":"unittest","target":"test_app","timeout_seconds":120}}
```

```mcp_call
{"tool":"workspace_check_result","arguments":{"workspace_id":"ws-0123456789abcdef","check_id":"check-0123456789abcdef"}}
```

If a trusted local preview is already running on port 3000, run an isolated
headless browser check. It cannot visit arbitrary hosts or use browser secrets.

```mcp_call
{"tool":"workspace_browser_smoke","arguments":{"workspace_id":"ws-0123456789abcdef","port":3000,"path":"/","screenshot":false}}
```

Before any manual deployment, compare source, release manifest and running
services. This does not perform a deployment or restart.

```mcp_call
{"tool":"workspace_release_snapshot","arguments":{"workspace_id":"ws-0123456789abcdef"}}
```

Review the change before committing.

```mcp_call
{"tool": "workspace_git_status", "arguments": {"workspace_id": "ws-0123456789abcdef", "files_limit": 50}}
```

```mcp_call
{"tool": "workspace_git_diff", "arguments": {"workspace_id": "ws-0123456789abcdef", "path": "src/app.py"}}
```

```mcp_call
{"tool": "workspace_git_log", "arguments": {"workspace_id": "ws-0123456789abcdef", "limit": 5}}
```

Commit only the files you edited, with the head you just observed.

```mcp_call
{"tool": "workspace_git_commit", "arguments": {"workspace_id": "ws-0123456789abcdef", "message": "fix: return the computed value", "files": ["src/app.py"], "expected_head": "0123456789abcdef0123456789abcdef01234567"}}
```

Pushing, opening a PR or reviewing the change at production scale belongs to a
dispatched Hub conversation, not this workflow.
