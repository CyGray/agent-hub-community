# Agent Hub

**A local-first control plane for AI coding agents.**

Agent Hub brings coding conversations, project workspaces, agent orchestration, and operational visibility together in a single self-hosted application. It is designed for developers who run multiple AI-assisted coding sessions and need a durable, inspectable way to coordinate work across repositories.

The Community edition includes the web dashboard, execution harness, conversation manager, native terminal runners, Go backend, MCP components, and Windows desktop client source. It is a sanitized, independent source release of Agent Hub.

## Preview

![Agent Hub project dashboard](docs/images/dashboard.png)

*Local dashboard captured from the public edition with synthetic example projects and an empty conversation history.*

## Capabilities

| Area | Included capabilities |
| :--- | :--- |
| Conversations | Project-grouped threads, queued follow-up turns, searchable history, session controls, and review states. |
| Execution harness | Durable task records, agent adapters, process supervision, project registration, and native session ownership. |
| Multi-agent orchestration | Parent and child agent relationships, bounded delegation, task status, and completion reporting. |
| Git workspaces | Dedicated writing worktrees, branch selection, lifecycle admission checks, and repository inspection. |
| Real-time interface | Browser dashboard, server-sent events, terminal views, and mobile-friendly navigation. |
| Observability | Task and turn metrics, logs, error reporting, and credential-shape redaction. |
| Integrations | Model Context Protocol (MCP), tool discovery, scoped execution, optional OAuth components, and provider adapters. |
| Desktop | Native Windows companion source written in Rust. |

The harness supports adapter paths for Codex, Claude Code, Command Code, and Antigravity. Install and authenticate the agent CLI you intend to use separately. Agent Hub does not bundle proprietary agent binaries, subscriptions, model credentials, or provider accounts. Native history and terminal compatibility vary by adapter and installed CLI version.

## Architecture

```text
Browser dashboard / desktop client
             |
       Loopback HTTP
             |
    Python server or Go edge
             |
   Conversation and task services
             |
       Execution harness
       /       |       \
 Agent CLIs   SQLite   Git worktrees
             |
    Optional MCP integrations
```

The Python service is the verified local startup path. The Go edge can serve static assets, proxy to the Python domain worker, and provide native streaming, state, metrics, and MCP components. The bundled Windows companion and optional remote gateway are separate entry points.

| Directory | Responsibility |
| :--- | :--- |
| `agent-harness/` | Execution harness, task database, worktree lifecycle and admission gates. |
| `bin/` | Native session runner scripts. |
| `backend/` | Go edge, conversation coordinator, read models, metrics, terminal streaming and MCP server. |
| `desktop/` | Native Windows desktop client and dependency patch. |
| `docs/mcp/` | MCP usage, integration guides and examples. |
| `scripts/` | Local startup and isolated smoke testing. |
| Root Python and web files | Dashboard, conversation domain, API handlers, uploads, logs and browser assets. |

## Quick start

### Prerequisites

- Linux with Python 3.12 or newer, Git, Bash and tmux.
- An unprivileged account dedicated to the Hub and its agent sessions is strongly recommended.
- A supported, separately installed agent CLI if you want to execute coding tasks.
- Go 1.26 or newer for the optional Go backend.

Clone and install the Python dependencies:

```sh
git clone https://github.com/CyGray/agent-hub-community.git
cd agent-hub-community
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
```

Register a local Git repository:

```sh
./scripts/start-local.sh harness register-project --id demo --path /absolute/path/to/repository
```

Start the application:

```sh
./scripts/start-local.sh
```

Open [http://127.0.0.1:8787](http://127.0.0.1:8787). The startup script binds to loopback, uses a repository-local ignored state directory by default, and passes explicit database, log and worktree paths to the harness.

To use a different state directory or port:

```sh
AGENT_HUB_LOCAL_STATE="$HOME/.local/state/agent-hub-community" AGENT_HUB_PORT=8788 ./scripts/start-local.sh
```

### Optional Go backend

```sh
mkdir -p build
(cd backend && go build -o ../build/agent-hub ./cmd/agent-hub)
./scripts/start-local.sh go
```

Do not run the Python and Go entry points against the same state concurrently. The Go path starts its own Python worker. The optional remote OAuth gateway requires independent configuration and is not part of the default local setup.

## Validation

Run the isolated smoke test, which creates a disposable home directory, Git repository and SQLite state without launching a real agent:

```sh
.venv/bin/python scripts/smoke-local.py
```

Run the focused Python regression suite:

```sh
PYTHONPATH="$PWD/agent-harness:$PWD" .venv/bin/python -m unittest \
  test_harness_failure test_branch_selector test_scx test_hub_logger
```

Run the Go test suite separately:

```sh
(cd backend && go test ./...)
```

The repository also contains broader Python, Go and browser test source. Some inherited integration fixtures require additional setup or adaptation.

## Release status

This is an initial community source preview, not a certified production distribution. The local Python dashboard and harness startup, project registration, core API responses, and 25 focused regression tests were verified using disposable state. The community CI passed both Python and Go jobs, including the Go build and selected backend tests. The full Go test suite has not been independently verified. Live provider integration, remote OAuth deployment, Windows builds, and full browser end-to-end coverage remain unverified for this edition.

No production deployment settings, private project registration, session history, database contents, credentials, or client-specific automation are included. Privileged host deployment and maintenance schedules must be configured independently.

## Security

Agent Hub runs developer tools and can execute agents with filesystem access. Treat access to the Hub as access to the account running it.

- Keep the local service on loopback. Do not expose it directly to the public internet.
- Use a dedicated account and separate state, project directories and provider credentials.
- Prefer restricted agent permissions. Do not enable unrestricted execution for untrusted prompts or users.
- Review generated changes before merging and retain backups of important repositories.
- Do not enable remote access or the MCP gateway without independently configuring and reviewing authentication, authorization and transport security.

See [SECURITY.md](SECURITY.md) for boundaries and reporting guidance.

## License

Agent Hub's first-party source is available under the [PolyForm Noncommercial License 1.0.0](LICENSE). You may use, study, fork, modify and share the software for permitted noncommercial purposes, subject to the license terms. Commercial use is not granted. The license contains patent-related defensive provisions; it does not impose a blanket prohibition on filing patents.

This is source-available software, not an OSI-approved open-source license. Bundled third-party components retain their own licenses; see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

Created by [Kyle Uy](https://www.kyleuy.com).
