---
title: Diagnose host and Hub health
summary: Read capacity, service state, agent performance, usage and waiting work before restarting anything.
updated: 2026-11-23
workflow: diagnose-host
tools: get_hub_overview, get_host_health, get_agent_usage, get_agent_performance, list_conversations
---

# Diagnose host and Hub health

```mcp_call
{"tool": "get_hub_overview", "arguments": {}}
```

```mcp_call
{"tool": "get_host_health", "arguments": {}}
```

Check `disks[].used_percent`, `disks[].inodes_used_percent`, `memory`,
`cpu.load_per_core`, and `hub.health.queue_dispatcher_alive`. A degraded queue
or a stopped service is visible here before logs are needed.

```mcp_call
{"tool": "get_agent_usage", "arguments": {"agent": "cmd"}}
```

```mcp_call
{"tool": "get_agent_performance", "arguments": {"days": 7, "source": "hub", "sort": "worst", "limit": 5}}
```

Review `underperformers`, `worst_tasks`, `recent_tasks`, and per-task/per-turn
timings to spot failing, thrashing or slow agents/models (pass `task_id` to
drill into per-turn breakdowns), and `http.routes` for slow Hub endpoints.

```mcp_call
{"tool": "list_conversations", "arguments": {"needs_attention": true, "limit": 20}}
```

Waiting questions and review requests usually explain stalled work better than
a process list. Only after that should `run_command` be used for journal or
process inspection, with a bounded command and a short timeout.
