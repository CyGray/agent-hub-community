---
title: Inspect, edit and navigate a project repository
summary: Resolve a project, list and read files, preview a precise edit, then check and query CodeGraph.
updated: 2026-10-31
workflow: repository-inspection
tools: list_files, read_file, edit_file, get_codegraph_status, get_codegraph
---

# Inspect, edit and navigate a project repository

This workflow stays inside one registered project. Every path is
project-relative. See `get_guide` name `repository` for the full contract.

List the directory you are about to touch. Bound both depth and result count.

```mcp_call
{"tool": "list_files", "arguments": {"project_id": "agent-hub", "path": "", "depth": 1, "kind": "file", "glob": "hub_mcp_*.py", "limit": 50}}
```

Read the exact window you need. Keep the returned `sha256`; it becomes the
edit precondition.

```mcp_call
{"tool": "read_file", "arguments": {"project_id": "agent-hub", "path": "hub_mcp_repo.py", "offset": 1, "limit": 60}}
```

Preview an exact search/replace. `dry_run` validates uniqueness and returns the
diff without writing; drop it only after the diff is what you intend.

```mcp_call
{"tool": "edit_file", "arguments": {"project_id": "agent-hub", "path": "hub_mcp_repo.py", "dry_run": true, "edits": [{"old_string": "SKIP_DIRECTORIES = {\".git\"}", "new_string": "SKIP_DIRECTORIES = {\".git\", \".codegraph\"}"}]}}
```

Check the CodeGraph index before querying. Status is read-only and reports
whether `.codegraph` exists and is usable.

```mcp_call
{"tool": "get_codegraph_status", "arguments": {"project_id": "agent-hub"}}
```

Query symbols or explore an area. If the index is missing, the call returns
`409`; retry with `initialize_if_missing` only when building the index is
intended.

```mcp_call
{"tool": "get_codegraph", "arguments": {"project_id": "agent-hub", "mode": "query", "query": "Repository.edit_file", "limit": 5}}
```

If status reports `initialized: false` and building it is the goal, opt in
explicitly (requires `hub:write`):

```mcp_call
{"tool": "get_codegraph", "arguments": {"project_id": "agent-hub", "mode": "explore", "query": "MCP tool registry", "initialize_if_missing": true}}
```
