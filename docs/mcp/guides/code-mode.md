---
title: Server-side Code Mode
summary: Discover Agent Hub tools and schemas with search, run safe inspection scripts with execute_readonly, and compose state-changing workflows with execute in the Monty sandbox.
updated: 2026-11-23
tools: help_tools, get_tool_reference, get_capabilities, list_projects, list_conversations
boundaries: search and execute_readonly are host-enforced read-only (hub:read, readOnlyHint=true, destructiveHint=false). execute runs synchronous Python inside the Monty sandbox with write/shell tools gated by hub:write on the host; filesystem, network, subprocess, and os.environ remain blocked inside the sandbox.
---

# Server-side Code Mode

When Code Mode is enabled (the default), `tools/list` exposes three
progressive-discovery meta-tools instead of the full internal catalog:

| Meta-tool | Scope | Annotations | Role |
| --- | --- | --- | --- |
| `search` | `hub:read` | `readOnlyHint: true`, `destructiveHint: false`, `idempotentHint: true`, `openWorldHint: false` | Search and filter enabled internal tools, or pass `names=[...]` / `include_schemas=true` to fetch exact JSON input schemas in one step. |
| `execute_readonly` | `hub:read` | `readOnlyHint: true`, `destructiveHint: false`, `idempotentHint: true`, `openWorldHint: false` | Run a synchronous read-only Python script in the `pydantic-monty` sandbox. Host rejects any mutating tool or `initialize_if_missing=true` before invoking handlers. |
| `execute` | `hub:read`, `hub:write` | `readOnlyHint: false`, `destructiveHint: true`, `idempotentHint: false`, `openWorldHint: true` | Run a synchronous Python script in the `pydantic-monty` sandbox with access to enabled read and write/shell tools. |

## Writing scripts for `execute_readonly` and `execute`

- Call internal tools synchronously: `projects = call_tool("list_projects", {})`.
  Do **not** use `async`/`await` or a top-level `return`.
- Fan out independent reads concurrently with `call_tools_parallel`:
  `results = call_tools_parallel([{"name": "list_projects", "params": {}}, {"name": "get_host_health", "params": {}}])`.
  It runs on a bounded host worker pool (max 6 workers), enforces identical
  scopes, read-only isolation, call caps, and wall-clock limits, and returns
  results in the exact input order.
- Every execution returns a `tool_calls` audit log (`seq`, `name`, `mutating`,
  `status`, `ok`, `duration_ms`) plus `tool_call_count`  -  both on success and
  inside timeout/error payloads so callers know which mutations already
  committed before retrying.
- Leave your compact JSON-serializable summary as the final expression of the
  script. `print()` output is also captured in `stdout`.
- Filter, join, and aggregate large payloads inside the sandbox so only concise
  results return to the model context.
- Pure-Python stdlib helpers such as `json`, `re`, `math`, `datetime`,
  `collections`, `itertools`, and `functools` are available. `os.environ`,
  filesystem access (`open`), `socket`, `urllib`, `subprocess`, and `time.sleep`
  are blocked.
- Always prefer `execute_readonly` when no mutation is needed. Calling any
  write tool (or `get_codegraph`/`workspace_codegraph` with
  `initialize_if_missing: true`) inside `execute_readonly` is rejected on the
  host with an error pointing to `execute`.
- Internal help tools (`help_tools`, `get_tool_reference`, `get_capabilities`,
  `get_guide`, `get_examples`) remain callable via `call_tool` inside
  `execute_readonly` and `execute`.

## Host-enforced limits and scopes

- OAuth bearer tokens and secrets stay strictly on the host. The host bridge
  binds the caller's verified identity (`uid`, `email`, `scopes`) per request,
  and `execute_readonly` strips `hub:write` from the identity passed to
  internal handlers.
- Calling `execute` with a `hub:read`-only token fails at the MCP gateway with
  HTTP 403 `insufficient_scope` before any sandbox runs.
- Disabled gateway tools (for example, `run_command` when `shell_access` is
  disabled) are omitted from `search` and rejected by `call_tool` and
  `call_tools_parallel`.
- Default limits: 10s per-turn Python CPU time, 35s total wall-clock budget
  (safely under Cloudflare/MCP client timeouts), 50 MB memory, recursion depth
  200, 50 downstream tool calls per execution, and max 6 parallel workers.
- Set `"code_mode": false` in `~/.config/agent-hub/mcp.json` to restore the
  legacy direct tool list.
