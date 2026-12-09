---
title: Release readiness
summary: Decide whether a finished task is safe to hand to a human for deployment, using result, worktree, canonical checkout, host health and gateway revision.
updated: 2026-10-31
workflow: release-readiness
tools: get_project_git_status, list_worktrees, get_worktree_diff, get_agent_output, get_host_health, get_capabilities, mark_reviewed
---

# Release readiness

This example produces evidence a human can use. It does **not** deploy, merge
or clean anything. All calls are read-only until the final acknowledgement.

## 1. Read the declared result

```mcp_call
{"tool": "get_agent_output", "arguments": {"conversation_id": "task-20261031-165650-aaea2e8f", "messages": 2}}
```

Check `agent_done_at`/`agent_done_summary`, `checkpoint`, `error`, `exit_code`,
`branch`, `commit_sha`, `pr_url`, `review_required` and `completion_stamp`.
Absent fields mean the Hub has no value; do not invent one. A checkpoint is
agent-reported, not a test receipt.

## 2. Inspect the change set and its baseline

```mcp_call
{"tool": "list_worktrees", "arguments": {"include_finished": true, "check_dirty": true, "limit": 10}}
```

```mcp_call
{"tool": "get_worktree_diff", "arguments": {"conversation_id": "task-20261031-165650-aaea2e8f", "path": "docs/mcp/guides/hub-agent-lifecycle.md", "staged": false}}
```

Confirm the owner task, branch, dirty flag and changed-file count. The branch
is `agent/<agent>/task-<last 8 of task id>`. Omit `path` to list all changed
files, then request individual diffs to verify claims. These tools never delete
or reset a worktree.

## 3. Check the canonical checkout for unrelated work

```mcp_call
{"tool": "get_project_git_status", "arguments": {"project_id": "agent-hub"}}
```

The deployed checkout can contain uncommitted work from other agents. A dirty
canonical checkout is a reason to stop and coordinate, not to reset it. Record
the branch, HEAD and ahead/behind divergence next to the task's `base_commit_sha`
and `commit_sha`.

## 4. Confirm the host can take the release

```mcp_call
{"tool": "get_host_health", "arguments": {}}
```

Reject readiness when any of these is true:

- disk `used_percent` above the agreed budget, or inode use near 100;
- `queue_dispatcher_alive` false, `queue_failed` growing, or `ready` false;
- `agent-hub`, `agent-hub-mcp` or `agent-hub-mcp-tunnel` not active.

Health is read-only and bounded. It does not prove the Cloudflare path works;
only a public discovery check does.

## 5. Pin the gateway surface

```mcp_call
{"tool": "get_capabilities", "arguments": {}}
```

Record `catalog.tools`, `catalog.revision`, `documentation.valid` and
`documentation.coverage`. A guide or example that fails validation, or a
revision that differs from the one you reviewed, means the gateway build and
the docs are out of sync. Restarting the gateway to pick up a registry change
is an operator action.

## 6. Hand off or acknowledge

Summarize for the human: task id, declared summary, branch, `base_commit_sha`,
`commit_sha`, changed files, host blockers, gateway revision, and open issues.
Merging, restarting services, deploying and cleanup remain human steps.

If the work itself is accepted and the completion is still current, acknowledge
exactly that completion:

```mcp_call
{"tool": "mark_reviewed", "arguments": {"conversation_id": "task-20261031-165650-aaea2e8f", "completion_stamp": "stamp-from-get_agent_output"}}
```

A newer assistant answer or a pending question invalidates the stamp and this
call will be rejected; refresh with `get_agent_output` instead of forcing it.

## Decision checklist

1. The agent declared done; the summary and checkpoint agree.
2. Tests were actually run and their outcome is stated, not implied.
3. The changed-file list matches the claim.
4. The canonical checkout is clean or the difference is explained.
5. Host capacity and services pass without an incident already open.
6. Documentation validates against the running catalog revision.
7. Deployment authorization exists outside the connector.
