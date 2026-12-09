---
title: Repository inspection and precise editing
summary: List and read files inside a registered project, make exact search/replace edits safely, and query the project's CodeGraph index.
updated: 2026-10-31
tools: list_projects, list_files, read_file, write_file, edit_file, get_codegraph_status, get_codegraph
boundaries: project tools only accept ids from list_projects and paths relative to that checkout; they never escape the root through symlinks, never read credential-shaped files, and CodeGraph initialisation writes .codegraph only when explicitly requested with hub:write.
---

# Repository inspection and precise editing

These tools take a `project_id` from `list_projects` and interpret `path` as
project-relative. They are a narrower, safer surface than the host-wide
`read_file`/`write_file`/`run_command` trio: the project checkout is resolved
from the Hub registry, then every path is resolved and checked to stay inside
that root. Absolute paths and `~` paths are rejected.

## Establish the root

```mcp_call
{"tool": "list_projects", "arguments": {}}
```

Use the `id` (for example `agent-hub`), not the display name, for every call
below.

## List a directory

```mcp_call
{"tool": "list_files", "arguments": {"project_id": "agent-hub", "path": "docs/mcp", "depth": 2, "glob": "*.md", "limit": 50}}
```

`depth` bounds descent, `glob` matches the relative path or file name, and
`kind` filters to `file` or `directory`. Results are paged with
`offset`/`limit`; `truncated` says whether more entries exist. Hidden entries
are excluded unless `include_hidden` is true; `.git` is always skipped.
Directory symlinks are never descended. Entries carry `symlink`,
`symlink_target_inside_project` and `sensitive` flags so a caller can avoid
credential-shaped files before opening them.

## Read a bounded window

```mcp_call
{"tool": "read_file", "arguments": {"project_id": "agent-hub", "path": "hub_mcp_repo.py", "offset": 1, "limit": 80}}
```

The result includes the requested line window, `size`, `truncated` and
`sha256` for the whole file. Pass that hash as `expected_sha256` before editing
so a concurrent change is rejected instead of overwritten. Project-scoped reads
refuse binary content and credential-shaped paths (`.env`, private keys,
credential JSON). Use `write_file` for whole-file creation; it is unchanged and
host-relative.

## Edit precisely

```mcp_call
{"tool": "edit_file", "arguments": {"project_id": "agent-hub", "path": "docs/mcp/README.md", "dry_run": true, "edits": [{"old_string": "## Maintenance contract", "new_string": "## Maintenance contract\n"}]}}
```

Each `old_string` must match exactly once unless `replace_all` is true. A
missing or ambiguous match fails with `409` and changes nothing. The tool
writes atomically, preserves the file mode and best-effort ownership, and
returns the applied edits, a unified `diff`, `sha256_before`/`sha256_after`
and `written`. `dry_run: true` performs every check and returns the diff
without touching the file. Error messages and diffs never echo full file
contents, and common token shapes are redacted.

## Query CodeGraph

Check first; status never initializes anything.

```mcp_call
{"tool": "get_codegraph_status", "arguments": {"project_id": "agent-hub"}}
```

It reports the installed CLI path and version, whether `.codegraph` exists,
index counts, last index time, pending changes, whether `.codegraph` is
gitignored, and free disk against the initialization threshold.

Then run a mode the installed CLI supports. `mode` is one of `explore`,
`query`, `files`, `node`, `callers`, `callees`, `impact`, `context`; supply
`query` for exploration/context, `symbol` for relationship modes, and `file`
for node file mode.

```mcp_call
{"tool": "get_codegraph", "arguments": {"project_id": "agent-hub", "mode": "query", "query": "call_tool", "limit": 10}}
```

When the index is absent, the call fails with `409` and a hint. Opt in to
building it:

```mcp_call
{"tool": "get_codegraph", "arguments": {"project_id": "agent-hub", "mode": "explore", "query": "MCP tool registry", "initialize_if_missing": true}}
```

Initialization requires `hub:write`, checks free disk, is serialized per
project so concurrent requests cannot build twice, and writes only
`.codegraph/` inside the checkout. For large repositories it can take a while;
`get_codegraph_status` afterwards confirms `initialized` and the file counts.
The CLI runs as an argv subprocess with the project root as its working
directory, a timeout, and bounded output  -  never through a shell.

## Boundaries

- A registered project is the authorization boundary; unregistered ids and
  checkouts that do not exist are refused.
- Symlinks that resolve outside the root are refused; listing never follows
  directory symlinks.
- Project-scoped reads and edits refuse credential-shaped paths. Host-wide
  `read_file` remains available only for callers with explicit authority.
- `get_codegraph` with `initialize_if_missing` is the only repository tool that
  writes outside the edited file, and only when asked.
