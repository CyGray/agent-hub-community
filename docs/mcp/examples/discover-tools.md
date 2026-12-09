---
title: Discover tools and workflows
summary: Use the live help surface before calling anything unfamiliar.
updated: 2026-10-31
workflow: discover-tools
tools: help_tools, get_tool_reference, get_guide, get_examples, get_capabilities
---

# Discover tools and workflows

The help tools read the same registry that `tools/list` uses, so they cannot go
stale relative to the deployed gateway.

```mcp_call
{"tool": "help_tools", "arguments": {"query": "worktree", "read_only": true, "limit": 10}}
```

```mcp_call
{"tool": "get_tool_reference", "arguments": {"name": "get_worktree_diff"}}
```

```mcp_call
{"tool": "get_guide", "arguments": {"name": "orchestration"}}
```

```mcp_call
{"tool": "get_examples", "arguments": {"name": "spawn-and-monitor"}}
```

```mcp_call
{"tool": "get_capabilities", "arguments": {}}
```

`get_capabilities` also reports documentation validation: if a guide references
a removed tool or a stale argument, the error appears there and in the test
suite.
