---
title: Durable workflows and bounded waits
summary: Start bounded multi-agent workflows, follow their status, approve risky steps and wait without claiming to wake an idle chat.
updated: 2026-10-31
tools: start_workflow, get_workflow_status, get_workflow_result, list_workflows, wait_for_workflow, wait_for_agents, cancel_workflow, approve_workflow_step
boundaries: read tools are safe to poll; start_workflow, cancel_workflow and approve_workflow_step change real work and need hub:write. Waits are bounded long polls, not push notifications.
---

# Durable workflows

A workflow is an ordered, dependency-aware set of steps. Each step becomes an
ordinary Hub conversation through the existing launcher, so worktrees,
permissions, history and notifications stay on the normal path. State lives in
the workflow module's own SQLite database and survives a gateway restart.

Limits: at most 8 steps, 3 concurrent agents, 2 levels of nesting and 2 attempts
per read-only step. Mutating steps never retry automatically.

## Tools

- `start_workflow` (`hub:write`)  -  create a workflow and begin placement.
  Idempotent on `idempotency_key`; reusing a key with different content is an
  error. `agent` defaults to `cmd` and `model` to the configured low-cost model.
- `get_workflow_status` (`hub:read`)  -  deterministic status, step states and
  pending approvals.
- `get_workflow_result` (`hub:read`)  -  bounded, redacted step results.
- `list_workflows` (`hub:read`)  -  owner-scoped list, newest first.
- `wait_for_workflow` / `wait_for_agents` (`hub:read`)  -  bounded long polls,
  maximum 20 seconds, returning a `next_poll_after_seconds` hint.
- `cancel_workflow` (`hub:write`)  -  cancel pending steps and ask running
  headless agents to stop. Worktrees and Hub history are not deleted.
- `approve_workflow_step` (`hub:write`)  -  approve or reject a gated step.

## Approvals

Mutating steps require approval by default, and prompts that mention deploys,
production, releases, deletions, secrets, `systemctl`, `terraform apply`,
`git push` or migrations always require approval. Approval moves the step to
pending; rejection cancels it and skips dependents.

## What it does not do

- It never appends one step's output to another step's prompt or acts on it.
- It cannot wake an idle Claude.ai or ChatGPT conversation. A durable workflow
  keeps running, and you return to call `get_workflow_status` or
  `get_workflow_result`. Waits are hints, not push.
- MCP Events can notify a supported ChatGPT Work chat or dot when a workflow
  completes, fails or needs approval; events are never delivered in normal Chat.

## Events

Subscribing to `workflow.completed`, `workflow.failed` or
`workflow.needs_approval` requires a `workflow_id` filter. Workflow events are
read from the module's durable outbox, so a restart does not lose them.
