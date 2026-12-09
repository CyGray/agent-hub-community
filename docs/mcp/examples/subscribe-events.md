---
title: React to an agent completion event
summary: Confirm the gateway surface, subscribe in ChatGPT Work, then read the completed agent output.
updated: 2026-10-31
workflow: subscribe-events
tools: get_capabilities, get_agent_output, list_conversations
---

# React to an agent completion event

Event methods are JSON-RPC methods, not tools, so they are not called through
`mcp_call`. Start by confirming the gateway advertises `events` and that its
documentation is valid.

```mcp_call
{"tool": "get_capabilities", "arguments": {}}
```

Ask ChatGPT (in a Work chat or a dot) to watch for `agent.completed` for a
project. ChatGPT calls `events/subscribe` with an HTTPS callback URL and a
`whsec_` secret; the gateway verifies the callback and returns the subscription
id and `refreshBefore`.

When a matching event arrives, the payload names the `conversation_id`. Read its
result with the normal tool surface.

```mcp_call
{"tool": "get_agent_output", "arguments": {"conversation_id": "task-20261031-120000-abcdef12", "messages": 3}}
```

If you only know the project, list recent conversations to find the id.

```mcp_call
{"tool": "list_conversations", "arguments": {"project_id": "agent-hub", "limit": 10}}
```

Stop monitoring from the same ChatGPT surface, which calls
`events/unsubscribe` with the original name, arguments and callback URL.
