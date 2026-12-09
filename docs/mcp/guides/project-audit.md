---
title: Project audit
summary: Inspect a project's checkout, active siblings, claims, memories and worktrees without changing anything.
updated: 2026-10-31
tools: list_projects, get_project_overview, get_project_git_status, get_hub_overview, list_worktrees, get_worktree_diff
boundaries: audit tools are read-only; worktree listing never deletes or cleans anything.
---

# Project audit

## Project context

`get_project_overview` with a `project_id` returns metadata and the canonical
checkout path, active and working conversation counts, recent threads, active
sibling agents (id, agent, branch, worktree, intent), current file claims, the
latest memories and recent completions. Omit `project_id` for a bounded
summary of every project without radar detail.

Use it before editing to see who else is working in the repository and which
files are claimed. Claims are advisory, but two agents writing the same file
usually means one should wait.

## Checkout state

`get_project_git_status` reports the canonical checkout's branch, HEAD commit
and subject, upstream, ahead/behind counts and staged, modified, untracked and
deleted file counts. It reads only; it never fetches unless the checkout
already has an upstream reference.

## Worktrees

`list_worktrees` shows agent worktrees by owner task with branch, status, dirty
flag, changed-file count, existence and age. `stale_candidate` marks finished
tasks whose worktree has been idle for more than a week  -  candidates for a
human decision, not automatic cleanup.

`get_worktree_diff` returns a worktree's changed-file list, or one file's diff
when you pass a repository-relative `path`.

## Fleet context

`get_hub_overview` gives task counts, active agents, errors and per-project
activity across the whole Hub. Pass `include_attention: true` when you also
need waiting-question and review counts; that path reads the full conversation
listing and is markedly slower under load.

## Audit order

1. `list_projects` to resolve ids.
2. `get_project_overview` for siblings and claims.
3. `get_project_git_status` for the canonical checkout.
4. `list_worktrees` / `get_worktree_diff` for agent branches.
5. `get_hub_overview` when you need the wider picture.
