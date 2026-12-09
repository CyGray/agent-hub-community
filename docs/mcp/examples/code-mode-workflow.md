---
title: Discover and compose calls in Code Mode
summary: Verify Code Mode capabilities, discover internal tools with inline schemas in one search call, and aggregate projects and conversations via execute_readonly.
updated: 2026-11-23
workflow: code-mode-workflow
tools: get_capabilities, list_projects, list_conversations
---

# Discover and compose calls in Code Mode

In Code Mode, the top-level MCP surface exposes `search`, `execute_readonly`,
and `execute`. Discover relevant internal tools and their exact parameter
schemas in a single `search` call (using `include_schemas=true` or `names=[...]`):

```json
{"tool": "search", "arguments": {"query": "project conversation", "read_only": true, "include_schemas": true}}
```

Or fetch exact schemas for known tool names directly:

```json
{"tool": "search", "arguments": {"names": ["get_capabilities", "list_projects", "list_conversations"]}}
```

Compose internal read-only calls inside a single synchronous Python script via
`execute_readonly` (and use `call_tools_parallel` to fan out independent reads
across up to 6 host workers):

```python
caps, proj_res = call_tools_parallel([
    {"name": "get_capabilities", "params": {}},
    {"name": "list_projects", "params": {}},
])
projects = proj_res.get("projects", [])
conv_results = call_tools_parallel([
    {"name": "list_conversations", "params": {"project_id": p["id"], "limit": 5}}
    for p in projects[:10]
])
summary = [
    {"project": p["id"], "active": len(convs.get("conversations", []))}
    for p, convs in zip(projects[:10], conv_results)
]
{"code_mode": caps.get("features", {}).get("code_mode"), "projects": summary}
```

The underlying registry calls executed by the host bridge match these validated
tool schemas:

```mcp_call
{"tool": "get_capabilities", "arguments": {}}
```

```mcp_call
{"tool": "list_projects", "arguments": {}}
```

```mcp_call
{"tool": "list_conversations", "arguments": {"project_id": "agent-hub", "limit": 5}}
```
