---
title: Direct coding workspaces
summary: Create a disposable Git worktree for a registered project, then inspect, edit, run tests, diff and commit from ChatGPT or Claude without spawning another agent.
updated: 2026-11-01
tools: create_coding_workspace, list_coding_workspaces, get_coding_workspace, run_workspace_command, workspace_git_status, workspace_git_diff, workspace_git_log, workspace_git_branch, workspace_git_commit, workspace_git_fetch, workspace_list_files, workspace_read_file, workspace_edit_file, workspace_search_files, workspace_codegraph_status, workspace_codegraph, workspace_create_file, workspace_run_check, workspace_check_result, workspace_browser_smoke, workspace_release_snapshot
boundaries: every tool requires an explicit workspace_id owned by the connected account; paths are workspace-relative and confined after symlink resolution. Creation, fetch, commit, edits and shell commands need hub:write. The workspace shell is not a sandbox and runs as the gateway user with full host access. No tool deletes a workspace, resets, cleans, force-pushes or pushes to a remote.
---

# Direct coding workspaces

A coding workspace is a real Git worktree under the Hub's managed worktree
storage (`~/agent-worktrees/<project>/coding-<id>` by default). It lets the MCP
client act as the coding agent for small changes: read, edit, test and commit
without dispatching an LLM turn.

## When to use it

Use worktrees when the task is concrete and bounded: a typo, a small function,
a failing test, a config change, a one-file fix. Dispatch a Hub conversation
(`start_conversation`) when the change is exploratory, long-running, needs an
independent review, or must run with a specific model and permission mode.

## Lifecycle

1. `list_projects`  -  choose a registered project.
2. `create_coding_workspace`  -  base comes from the **fetched remote default
   branch**, not the local HEAD, unless `base_ref` pins a commit or branch.
3. `workspace_list_files`, `workspace_read_file`, `workspace_search_files`  -
   inspect. Reads return the file `sha256`.
4. `workspace_edit_file`  -  unique search/replace with `expected_sha256`.
5. `run_workspace_command`  -  tests and builds, cwd pinned to the workspace.
6. `workspace_git_status`, `workspace_git_diff`, `workspace_git_log`,
   `workspace_git_branch`  -  verify.
7. `workspace_git_commit`  -  explicit paths only, optional `expected_head`.

## Safely creating source files

`workspace_create_file` creates a new UTF-8 file in the owned worktree,
including nested relative directories, without overwriting anything. It
refuses credential-shaped files, Git metadata, parent escapes and oversized
content. The `dry_run` option previews bytes and sha256 without writing,
and successful operations are included in the workspace audit. Existing files
must be modified with `workspace_edit_file`, not overwritten.

## Workspace-specific CodeGraph

Use `workspace_codegraph_status` with `workspace_id` to inspect the owned
worktree's *own* index and HEAD. The canonical project's index may describe a
different commit. `workspace_codegraph` supports the same modes as
`get_codegraph`, but runs against the worktree root and its own `.codegraph/`
directory. When missing, the index is not created unless the user explicitly
requests `initialize_if_missing=true`, requiring `hub:write` and the configured
free-disk threshold.

Index creation writes `.codegraph/` inside the workspace. Ensure the directory
is Git-ignored before committing. A commit SHA identifies the checkout HEAD,
but uncommitted edits can invalidate graph facts: check `pending_changes` and
reindex when appropriate. Running CodeGraph is not a shell sandbox.

## Solo-developer verification and browser smoke checks

Use `workspace_run_check` to run a preset, argv-only check without manually
composing a shell command. Available kinds: `unittest` (optional dotted test
module), `pytest` (optional workspace-confined path), `go_test` (optional
relative package), `cargo_test`, and `npm_script` (required name: test, lint,
typecheck, build or check). The process group has a strict timeout, bounded
output, a CPU/file-size limit and a minimal secret-free inherited environment.
It still runs project scripts as the gateway user: **it is not an OS sandbox**.
Never use it for untrusted dependencies or scripts with host side effects.

Each check saves a compact redacted receipt outside the worktree, with a
`check_id`, source HEAD, exit status, elapsed time, best-effort test counts and
truncated output metadata. `workspace_check_result` fetches the receipt later
and reports if HEAD changed. A bounded receipt quota prevents silent disk
growth; no worktree or result cleanup is automatic.

`workspace_browser_smoke` launches an existing Playwright Chromium for an
**unauthenticated loopback preview**, specified by port and URL path. It
captures HTTP status, document title, page/console errors, failed requests
and optionally a private PNG screenshot. Browser outcomes are saved as
receipts available through `workspace_check_result`. Cross-origin resource
requests are blocked; redirects and arbitrary URLs aren't accepted. The browser does not
start the app or install dependencies. Browsers/scripts may still have local
host permissions; use a throwaway preview and no production accounts.
When Playwright or Chromium is unavailable, it reports that capability error.

`workspace_release_snapshot` is read-only: it compares workspace and
canonical checkout commits, an optional release manifest, Agent Hub Go
runtime readiness and MCP gateway health, and user-service states. It does
**not** deploy, restart, mutate a database or roll back. The Go runtime
commit may deliberately differ from the source checkout commit.

## Safety and limits

- Every call names a `workspace_id`; there is no "default checkout" fallback,
  so an omitted argument can never edit the production checkout.
- Workspaces are owner-scoped. Another account gets `404 Unknown workspace`.
- The number of active workspaces is bounded per principal and host-wide.
  `request_id` makes creation idempotent; reusing it with different parameters
  is a `409`.
- Paths must be relative. Absolute paths, `~`, `..` escapes and symlinks that
  resolve outside the workspace are refused.
- `.env`, key files and credential-shaped content are not readable, editable or
  committable by these tools.
- `workspace_git_commit` never amends, never pushes and leaves unrelated staged
  changes staged. `workspace_git_fetch` never prunes, fetches tags or forces.
- Nothing deletes a workspace. A missing directory is reported as `missing`
  and reconciled on read; removal is a deliberate human action.
- Shell commands are audited (redacted) and bounded, but they are **not** a
  sandbox: they run as the gateway user with the same host access as
  `run_command`.

## Restart and concurrency

Metadata lives in `~/.local/state/agent-hub/coding-workspaces.sqlite3` (WAL),
so a gateway restart recovers workspaces. Creation holds a cross-process lock
and SQLite uniqueness backs the per-principal quota; commits take the same
style of lock so two clients cannot race one branch.

## Integration

The module follows the same contract as `hub_mcp_workflow`: the gateway builds
one `WorkspaceService` per process and merges
`hub_mcp_workspace.TOOL_DEFINITIONS` into the single registry, so `tools/list`,
`help_tools`, `get_tool_reference` and `get_capabilities` all derive from the
same definitions. `run_workspace_command` is only published when the gateway's
shell surface is enabled; the other twenty tools remain available with file
access disabled.

Once the repository tools accept `workspace_id`, route their calls through
`WorkspaceService._record` / `_resolve` instead of a project root so both
surfaces share confinement.
