---
title: Spawn and monitor an agent
summary: Create a scoped child, follow its real tree position, answer its question and read its result.
updated: 2026-10-31
workflow: spawn-and-monitor
tools: list_projects, start_conversation, get_agent_tree, get_agent_output, get_conversation, answer_question, send_message
---

# Spawn and monitor an agent

Resolve the project, spawn the cheapest capable runtime read-only, then read
the tree and result instead of the whole transcript.

```mcp_call
{"tool": "list_projects", "arguments": {}}
```

```mcp_call
{"tool": "start_conversation", "arguments": {"project_id": "agent-hub", "prompt": "List the MCP tool definitions in hub_mcp_tools.py and report any without a handler in Tools.", "agent": "cmd", "model": "deepseek/deepseek-v4.1-flash", "read_only": true, "request_id": "orchestrate-01"}}
```

```mcp_call
{"tool": "get_agent_tree", "arguments": {"root_task_id": "task-20261031-153906-23019fba"}}
```

```mcp_call
{"tool": "get_conversation", "arguments": {"conversation_id": "task-20261031-153906-23019fba"}}
```

If the child is waiting on a hosted question:

```mcp_call
{"tool": "answer_question", "arguments": {"conversation_id": "task-20261031-153906-23019fba", "prompt_id": "prompt-from-get_conversation", "choice": 0}}
```

Steer it without starting a new conversation:

```mcp_call
{"tool": "send_message", "arguments": {"conversation_id": "task-20261031-153906-23019fba", "prompt": "Also check that every new tool has a test.", "request_id": "orchestrate-02"}}
```

Finally read the bounded result:

```mcp_call
{"tool": "get_agent_output", "arguments": {"conversation_id": "task-20261031-153906-23019fba", "messages": 1}}
```

`get_agent_output` never invents a result: if there is no completion summary,
checkpoint or error, those fields are absent.
