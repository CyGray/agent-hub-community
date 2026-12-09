# Agent Hub MCP guides

Live documentation served by `get_guide` and `get_examples` from the MCP
gateway (`hub_mcp_help.py`). The gateway reads these files at request time, so
what an agent reads matches what is in the repository.

- `guides/`  -  topical prose: overview, conversations, orchestration, project
  audit, diagnostics, release review.
- `examples/`  -  validated workflows. Protocol blocks use a `mcp_call` fence:

  ````markdown
  ```mcp_call
  {"tool": "get_capabilities", "arguments": {}}
  ```
  ````

## Maintenance contract

On **every** MCP tool addition or change:

1. Update the relevant guide and at least one example.
2. Reference the new tool in that guide's `tools:` front matter (every tool in
   the registry must be mentioned by a guide or example, or validation fails).
3. Update the example's `tools:` list and `mcp_call` arguments to match the new
   schema; an example whose `tools:` list differs from its calls fails.
4. Set `updated:` to today's date.
5. Run `python3 -m unittest test_hub_mcp_help test_hub_mcp_tools test_hub_mcp_http -v`.

Front matter fields: guides need `title`, `summary`, `updated`, `tools`,
`boundaries`; examples need `title`, `summary`, `updated`, `workflow`, `tools`.

`python3 -m unittest test_mcp_docs -v` checks the same front matter, slug and
`mcp_call` rules offline, and validates the deployed catalog against the live
registry when `/home/operator/services/agent-hub` is present. It skips that last
check on hosts without a deployment.

## Deployment metadata

The deployed revision, component status, capability surface and documentation
references are published to the Hub's shared project memory by
`tools/deploy_metadata.py`. It runs automatically after every `agent-hub.service`
start (`ExecStartPost` plus a 10-minute timer, both via
`tools/deploy_memory_reconciler.py`), is idempotent, health-gated, audited and
never stores secrets. See [docs/deployment-metadata.md](../deployment-metadata.md);
run `python3 -m unittest test_deploy_metadata test_deploy_memory_reconciler test_mcp_docs -v`.

## MCP Events

The `events` capability and the `events/list`, `events/subscribe` and
`events/unsubscribe` JSON-RPC methods are documented in `guides/events.md` and
`examples/subscribe-events.md`. They are not tools, so they do not appear in the
tool registry, but they are part of the same versioned surface: update those two
documents whenever the event catalog, filters or delivery behavior changes, and
run `python3 -m unittest test_hub_mcp_events test_hub_mcp_http -v`.
