---
title: Orchestration
summary: Spawn agents with the right runtime, model, effort and permission mode, then follow the real parent/child tree and read bounded results.
updated: 2026-10-31
tools: start_conversation, get_agent_tree, get_agent_output, send_message, answer_question, stop_conversation
boundaries: every spawned agent costs real tokens; choose the cheapest runtime that can do the job and never spawn a paid frontier model without explicit approval.
---

# Orchestration

## Spawning

`start_conversation` needs a `project_id` and `prompt`.

- Omit `name` for a headless Hub task.
- Set `name` (or `"auto"`) for a named terminal session that a person can
  attach to.
- Choose `agent` explicitly: `codex`, `cmd` (Command Code), `claude` or `agy`.
- Set `model` and `reasoning_effort` when cost matters. `service_tier` applies
  to Codex.
- `read_only: true` keeps the child from writing. Use it for reviews and
  investigations.
- `permission_mode` follows Hub modes such as `default`, `read-only`,
  `workspace-write` or `yolo`. Prefer the least privilege that works.

Reuse `request_id` when retrying a create so a duplicate is not spawned.

## Following children

`get_agent_tree` builds the actual tree from Hub spawn metadata, including
children spawned by other agents. Finished and archived subagents are hidden by
default because the dashboard hides them too; set `include_finished: true` for
an explicit audit. Pass `root_task_id` to inspect one subtree.

## Reading results

`get_agent_output` returns only stored data: completion summary, latest
checkpoint, error, exit code, branch, commit, PR and review state. Set
`messages: 3` to include the last few messages. A missing field means the Hub
has no such data  -  do not infer it.

## Steering

- `send_message` adds a follow-up turn to a running or idle conversation.
- `answer_question` resolves a hosted question; the child then continues.
- `stop_conversation` stops headless tasks only.

## Cost discipline

Spawn at most the number of children you will actually read. Check
`get_agent_usage` before choosing a premium runtime, and prefer one well-scoped
child over a fan-out.
