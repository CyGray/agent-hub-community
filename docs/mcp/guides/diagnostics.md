---
title: Diagnostics
summary: Host and Hub health, agent performance scorecards, usage windows, and how to inspect logs and files without guessing.
updated: 2026-11-23
tools: get_host_health, get_agent_usage, get_agent_performance, get_hub_overview, run_command, read_file, search_files
boundaries: host health and agent performance are read-only and secret-free; run_command is unrestricted shell as the gateway user and is the highest-risk tool in the catalog.
---

# Diagnostics

## Host health

`get_host_health` returns CPU count and load (1/5/15 minute), memory and swap,
disk and inode usage for `/` and the home filesystem, the state of
`agent-hub`, `agent-hub-mcp` and `agent-hub-mcp-tunnel` services, and the Hub
health and readiness payload (queue depth, failed queue items, database size,
release commit). It uses `/proc`, `statvfs` and `systemctl --user is-active`;
no shell is taken from the caller and no secrets are read.

Interpretation:

- `load_per_core` above ~1 sustained means CPU saturation.
- `inodes_used_percent` near 100 with free bytes means inode exhaustion.
- `used_percent` above ~90 on the home filesystem is a capacity incident.
- `queue_dispatcher_alive: false` or `ready: false` means the Hub is degraded.

## Hub detail

`get_hub_overview` is fast by default. Only ask for
`include_attention: true` when waiting-question or review counts matter, since
that reads the full conversation listing (about 20 seconds under load).

## Usage

`get_agent_usage` returns each runtime's plan, credits note, used and remaining
percent, reset time and exceeded flag. Filter with `agent` to one runtime.
Check it before spawning expensive work.

## Agent performance

`get_agent_performance` returns per-agent and per-model scorecards derived from
the isolated telemetry store (`~/.local/state/agent-hub/metrics.sqlite3` and
the rotating JSONL log `~/.local/state/agent-hub/performance-log.jsonl`).
It tracks completion/failure/exit/import-error rates, per-task durations
(`duration_p50_ms`, `duration_p95_ms`, `active_duration_*`, `startup_p50_ms`),
p50/p95 turn duration and time-to-first-activity, initial and per-turn prompts,
canonical and reported models (`models_used`, `reasoning_effort`,
`service_tier`), tool-call counts, thrash and error rates, delivery
reliability, commit/PR ship rate, deduplicated token/cost breakdowns, ranked
`underperformers` with reasons, `worst_tasks`, `recent_tasks`, and Go edge HTTP
route p50/p95 latencies.

Pass `days` (default `7`, `0` for all time) and optional `agent`, `model`,
`project_id`, `source` (`all`, `hub`, `imported`, `subagent`), `status`,
`sort` (`recent`, `slowest`, `turns`, `tokens`, `worst`), or `include_turns:
true`. Pass `task_id` to drill into a single task with its complete per-turn
timeline (model, prompt, assistant summary, timings, tools, tokens, and cost).

## Deeper inspection

- `read_file` reads a bounded line window of a text file.
- `search_files` runs ripgrep over contents or file names.
- `run_command` runs `/bin/bash -lc` on the host. It reports exit code, stdout,
  stderr and duration, keeps the last 60 KB of each stream and kills the
  command after `timeout_seconds` (default 120, max 900).

Logs live under the Agent Hub deployment; use `journalctl --user -u
agent-hub-mcp.service` through `run_command` for gateway logs, and prefer
bounded commands (`tail`, `--since`) so a 120-second call stays small.

## Safety

`run_command` is remote code execution as the gateway user. Do not use it for
anything a structured tool already covers, do not run destructive commands
without explicit human confirmation, and never paste secrets from output into
a conversation.
