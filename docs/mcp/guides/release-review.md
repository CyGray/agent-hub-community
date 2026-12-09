---
title: Release review
summary: Review an agent's finished work from its result, branch and diff, then acknowledge it or send it back.
updated: 2026-10-31
tools: get_agent_output, list_worktrees, get_worktree_diff, get_project_git_status, mark_reviewed, write_file
boundaries: reviewing is read-only until mark_reviewed or write_file; never merge, reset or delete a worktree from the connector.
---

# Release review

## 1. Read the result

`get_agent_output` with the conversation id returns `agent_done_summary`,
`checkpoint` (text, timestamp, source), `error`, `exit_code`, `branch`,
`commit_sha`, `pr_url` and `review_required`. Add `messages: 2` when the
completion summary is thin. If a field is absent, the Hub has no value for it.

## 2. Read the change set

- `get_project_git_status` checks the canonical checkout for unrelated local
  changes before you judge the agent's branch.
- `list_worktrees` finds the agent's worktree and confirms whether it is dirty.
- `get_worktree_diff` lists changed files; pass `path` for one file's diff and
  `staged: true` for the index.

## 3. Decide

- Approve and acknowledge with `mark_reviewed`, passing the
  `completion_stamp` from `get_agent_output`. The stamp makes the
  acknowledgement specific to this completion.
- Request changes with `send_message`; the agent keeps its worktree and branch.
- Do not run `git reset --hard`, worktree deletion or branch cleanup from here.
  Those are human actions with unproven safety.

## 4. Record only when asked

`write_file` can update release notes or a changelog in a checkout. It is a
write tool with no dry run: confirm the path and content first.

## Review checklist

1. Completion summary and checkpoint agree.
2. Tests were run and their outcome is stated, not implied.
3. The dirty file list matches what the agent claims it changed.
4. The canonical checkout is not accidentally part of the change set.
5. Deploy remains a human step unless explicitly authorized.
