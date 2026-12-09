# Security

Agent Hub is a developer control plane, not a general-purpose multi-tenant SaaS. The local server is intended to be operated by a trusted developer on loopback.

## Trust boundary

The harness invokes separately installed coding agents and developer utilities. Depending on the selected permissions, those tools can read files, run commands, create worktrees and modify source code. The operating-system account and the agent's native sandbox are important security boundaries. Git worktrees provide workspace separation, not a security sandbox.

Run the application as an unprivileged, dedicated account. Do not use a root account, reuse production credentials, or point a community installation at an existing private Hub database. The default startup script uses separate ignored state, logs and worktrees. The optional OAuth and MCP components require explicit operator configuration and independent review before remote exposure.

Never commit runtime databases, logs, configuration containing credentials, native conversation histories, authentication files, uploads or recovery bundles. Redaction handles common credential patterns but is not a guarantee that all secrets will be removed.

## Reporting

For a suspected vulnerability, contact the maintainer privately through the contact page at https://www.kyleuy.com/contact. Include a minimal reproduction using synthetic data. Avoid publishing credentials, private logs or exploit details in a public issue.

The initial community release is not a completed security audit and should not be exposed to untrusted users.
