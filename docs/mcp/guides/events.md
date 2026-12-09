---
title: MCP Events for ChatGPT Work and dots
summary: Subscribe to agent and workflow lifecycle events over signed webhooks, and what partial support means.
updated: 2026-10-31
tools: get_capabilities, get_agent_output, list_conversations
boundaries: events/list is read-only; events/subscribe and events/unsubscribe need hub:write and a verified HTTPS callback. Events fire only in ChatGPT Work and dots, never in normal Chat.
---

# MCP Events

The gateway advertises the `events` capability on `initialize`. Three JSON-RPC
methods run on the same authenticated `/mcp` endpoint as the tools:

| Method | Scope | Behavior |
| --- | --- | --- |
| `events/list` | `hub:read` | Returns the event catalog with `delivery`, `inputSchema` and `payloadSchema`. |
| `events/subscribe` | `hub:write` | Verifies the HTTPS callback, stores a durable subscription and returns `id` plus `refreshBefore`. |
| `events/unsubscribe` | `hub:write` | Stops delivery for the matching subscription. It is idempotent. |

## Catalog

- `agent.completed`  -  a task or spawned agent finished successfully.
- `agent.failed`  -  a task failed, disappeared or was stopped.
- `agent.needs_input`  -  an agent is blocked on a question.
- `workflow.completed`, `workflow.failed`, `workflow.needs_approval`  -  durable
  workflow transitions, read from the workflow module's outbox. They require a
  `workflow_id` filter.

Filters are `project_id`, `conversation_id` (agent events) and `workflow_id`
(workflow events). An unknown filter is rejected, and a filter that references a
missing project or conversation is rejected with `unknown_target`.

## Subscriptions

`events/subscribe` accepts:

```json
{
  "name": "agent.completed",
  "arguments": {"project_id": "agent-hub"},
  "delivery": {"mode": "webhook", "url": "https://receiver.example.com/mcp-events/cb", "secret": "whsec_<base64>"},
  "ttlMs": 86400000
}
```

- The secret must start with `whsec_` and decode to 24–64 bytes.
- The subscription id is deterministic from the principal, callback URL, event
  name and canonical arguments, so repeated calls refresh the same record.
- `ttlMs` is capped at 30 days. `refreshBefore` is the granted expiry; call
  `events/subscribe` again before it passes to refresh.
- Replace the secret by supplying a new one on refresh.

## Callback verification and delivery

Before the subscription activates, the gateway POSTs a signed
`{"type": "verification", "challenge": ...}` request. The receiver must return
`2xx` with the same `challenge`. Failures return JSON-RPC `-32015`
(`CallbackEndpointError`) with a `data.reason` such as `challenge_failed`.

Deliveries use Standard Webhooks:

- `webhook-id` equals the body `eventId` and stays stable across retries.
- `webhook-timestamp` is refreshed for every attempt.
- `webhook-signature` covers `id.timestamp.body`.
- `X-MCP-Subscription-Id` identifies the subscription.

Each request carries exactly one event, at most 256 KiB, with a JSON body of
`eventId`, `name`, `timestamp`, `data` and `cursor` (always `null`). Retries use
exponential backoff; `410` and `413` stop delivery immediately. Payloads never
contain raw agent prompts; delivered summaries are redacted and truncated.

## SSRF and authorization

Callback URLs must be HTTPS on port 443 with no credentials or fragment.
Every request resolves the host, requires all resolved addresses to be public,
connects to the verified address, and still validates the original hostname
through TLS. Redirects are never followed. Access is rechecked for each
delivery; revoked accounts and vanished projects stop delivery.

## Where it works

MCP Events is available in ChatGPT Work chats (web), Work chats in the desktop
app with Cloud selected, and dots. It is not available in normal Chat. A user
must subscribe from a supported ChatGPT surface; the gateway cannot wake a
normal Chat conversation.

## Tools that pair with events

- `get_agent_output`  -  read the completion summary, branch, commit and error for
  the conversation named in an event.
- `list_conversations`  -  resolve ids, titles and project names.
- `get_capabilities`  -  confirm the deployed surface and documentation health.
