#!/usr/bin/env bash
set -euo pipefail
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
state="${AGENT_HUB_LOCAL_STATE:-$root/.state}"
mkdir -p "$state" "$state/logs" "$state/worktrees"
chmod 700 "$state" "$state/logs" "$state/worktrees"
export AGENT_HARNESS_ROOT="$root/agent-harness"
export AGENT_HARNESS_STATE_DIR="$state"
export AGENT_HARNESS_LOG_DIR="$state/logs"
export AGENT_HARNESS_DB="$state/tasks.sqlite3"
export AGENT_HUB_TASKS_DB="$AGENT_HARNESS_DB"
export AGENT_HUB_METRICS_DB="$state/metrics.sqlite3"
export AGENT_HUB_WORKSPACES_DB="$state/coding-workspaces.sqlite3"
export AGENT_HUB_WORKTREE_ROOT="$state/worktrees"
export AGENT_HUB_LIFECYCLE_STATE="$state/lifecycle"
export AGENT_HUB_LOG_DIR="$state/logs"
export AGENT_HUB_PUSH_STATE_DIR="$state/push"
export AGENT_HUB_PROJECTS_CONFIG="${AGENT_HUB_PROJECTS_CONFIG:-$state/projects.json}"
export AGENT_HUB_HOST=127.0.0.1
export AGENT_HUB_PORT="${AGENT_HUB_PORT:-8787}"
export AGENT_HUB_ALLOWED_HOSTS=127.0.0.1,localhost,::1
export AGENT_HUB_ALLOWED_ORIGINS="http://127.0.0.1:$AGENT_HUB_PORT,http://localhost:$AGENT_HUB_PORT"
export AGENT_HUB_MCP_SERVER="$root/hub_ask_mcp.py"
export PATH="$root/bin:$PATH"
export PYTHONPATH="$root/agent-harness:$root"
python="${AGENT_HUB_PYTHON:-$root/.venv/bin/python}"
if [[ ! -x "$python" ]]; then
  printf '%s\n' 'Create .venv and install requirements.txt, or set AGENT_HUB_PYTHON.' >&2
  exit 1
fi
cd "$root"
if [[ "${1:-}" == "harness" ]]; then
  shift
  exec "$python" "$root/agent-harness/harness.py" "$@"
elif [[ "${1:-}" == "go" ]]; then
  if [[ ! -x "$root/build/agent-hub" ]]; then
    printf '%s\n' 'Build the Go binary with: (cd backend && go build -o ../build/agent-hub ./cmd/agent-hub)' >&2
    exit 1
  fi
  exec "$root/build/agent-hub" -root "$root" -python "$python" -host 127.0.0.1 -port "$AGENT_HUB_PORT"
else
  exec "$python" "$root/server.py"
fi
