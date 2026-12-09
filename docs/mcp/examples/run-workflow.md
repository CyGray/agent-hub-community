---
title: Run and approve a durable workflow
summary: Start a bounded workflow, wait, read results, approve a gated step and cancel safely.
updated: 2026-10-31
workflow: run-workflow
tools: start_workflow, get_workflow_status, get_workflow_result, list_workflows, wait_for_workflow, wait_for_agents, cancel_workflow, approve_workflow_step
---

# Run and approve a durable workflow

Start with read-only steps and reuse an idempotency key so a retry is safe.

```mcp_call
{"tool": "start_workflow", "arguments": {"project_id": "agent-hub", "name": "release review", "idempotency_key": "release-review-2026-10-31", "steps": [{"key": "scan", "prompt": "Read the repository and list risky changes. Do not change files."}, {"key": "tests", "prompt": "Run the test suite and report failures.", "access": "read-only", "depends_on": ["scan"]}]}}
```

Wait a bounded time, then poll again with the returned hint.

```mcp_call
{"tool": "wait_for_workflow", "arguments": {"workflow_id": "wf-20261031-164500-ab12cd34", "timeout_seconds": 15}}
```

Read deterministic status and bounded results.

```mcp_call
{"tool": "get_workflow_status", "arguments": {"workflow_id": "wf-20261031-164500-ab12cd34"}}
```

```mcp_call
{"tool": "get_workflow_result", "arguments": {"workflow_id": "wf-20261031-164500-ab12cd34"}}
```

List your workflows and wait on their agents.

```mcp_call
{"tool": "list_workflows", "arguments": {"status": "awaiting_approval", "limit": 10}}
```

```mcp_call
{"tool": "wait_for_agents", "arguments": {"conversation_ids": ["task-20261031-164500-abcdef12"], "mode": "any", "timeout_seconds": 20}}
```

Approve exactly the gated step you intend to run.

```mcp_call
{"tool": "approve_workflow_step", "arguments": {"workflow_id": "wf-20261031-164500-ab12cd34", "step_key": "fix", "decision": "approve", "note": "read-only tests may run"}}
```

Cancel if the work is no longer wanted; it does not delete history.

```mcp_call
{"tool": "cancel_workflow", "arguments": {"workflow_id": "wf-20261031-164500-ab12cd34"}}
```
