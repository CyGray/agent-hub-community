---
title: Conversations
summary: Read state and messages, then reply, answer questions, rename, archive or stop  -  with the exact preconditions.
updated: 2026-10-31
tools: list_projects, list_conversations, get_conversation, get_messages, search_conversations, send_message, answer_question, archive_conversation, unarchive_conversation, rename_conversation, mark_reviewed, stop_conversation
boundaries: archive and stop interrupt running work; restore never restarts a terminal; stop rejects live terminal sessions.
---

# Conversations

## Reading

- `list_projects` returns the registered projects and their ids. Always start
  here instead of guessing a project id.
- `list_conversations` returns compact state, newest first. Filter with
  `project_id`, `archived`, `needs_attention` or a text `query`, and page with
  `limit`. Set `needs_attention` to find threads waiting on a person.
- `get_conversation` returns one thread's status, activity, pending question,
  queue depth, completion stamp and archive state.
- `get_messages` pages message bodies. Use `before`/`after` cursors from the
  previous response rather than re-reading from the top.
- `search_conversations` matches message bodies and checkpoint summaries and
  returns hits, not full threads.

## Writing

- `send_message` queues a follow-up. Reuse the same `request_id` when retrying:
  only create and follow-up are idempotent.
- `answer_question` resolves a waiting single-select prompt. Take `prompt_id`
  from `get_conversation` and pass the zero-based `choice` index.
- `rename_conversation` changes only the title (1-120 characters).
- `mark_reviewed` acknowledges a finished result. It requires the exact
  `completion_stamp` from `get_conversation`, which prevents stale reviews.
- `archive_conversation` archives a thread; named terminals are paused and
  queued turns fail. The thread stays readable.
- `unarchive_conversation` restores it but does not restart its terminal.
- `stop_conversation` stops a running headless task. Live terminal sessions
  reject it; stop those from the Hub UI.

## Reading a result

Use `get_agent_output` (see the orchestration guide) instead of scrolling a
transcript when you only need the completion summary, checkpoint or error.
