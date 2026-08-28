#!/usr/bin/env bash
set -euo pipefail

PR_NUMBER="${PR_NUMBER:-0}"
GITHUB_REPOSITORY="${GITHUB_REPOSITORY:-unknown}"

# Wait for a TCP port to accept connections
wait_for_port() {
  local port="$1" timeout="${2:-120}"
  for _ in $(seq 1 "$((timeout / 2))"); do
    (exec 3<>/dev/tcp/127.0.0.1/"$port") 2>/dev/null && return 0
    sleep 2
  done
  return 1
}

# Wait for an HTTP endpoint to respond
wait_for_http() {
  local url="$1" timeout="${2:-120}"
  for _ in $(seq 1 "$((timeout / 2))"); do
    curl -sf "$url" >/dev/null 2>&1 && return 0
    sleep 2
  done
  return 1
}

# --- sandbox server ---
echo "::group::Start sandbox server"
opensandbox-server init-config ~/.sandbox.toml --example docker

# Extract the generated API key using tomllib (robust TOML parsing)
KEY=$(python -c "
import tomllib
with open('$HOME/.sandbox.toml', 'rb') as f:
    print(tomllib.load(f).get('api_key', ''))
" 2>/dev/null || true)
[ -n "$KEY" ] && echo "OPENSANDBOX_API_KEY=$KEY" >> "$GITHUB_ENV"

nohup opensandbox-server > server.log 2>&1 &
wait_for_port 8080 || { echo "::error::Sandbox server failed to start"; cat server.log; exit 1; }
echo "::endgroup::"

# --- MCP ---
echo "::group::Start MCP"
nohup opensandbox-mcp \
  --domain localhost:8080 --protocol http \
  --transport streamable-http > mcp.log 2>&1 &
wait_for_port 8000 || { echo "::error::MCP failed to start"; cat mcp.log; exit 1; }
echo "::endgroup::"

# --- fixer agent ---
echo "::group::Start fixer agent"
nohup python agent/main.py > service.log 2>&1 &
wait_for_http http://localhost:8081/docs || { echo "::error::Fixer agent failed to start"; cat service.log; exit 1; }
echo "::endgroup::"

# --- invoke fix ---
echo "::group::Fix failing tests for PR #${PR_NUMBER}"
PAYLOAD=$(jq -n \
  --arg repo "$GITHUB_REPOSITORY" \
  --argjson pr "$PR_NUMBER" \
  --arg out "$(head -c 20000 pytest-output.txt)" \
  '{repository: $repo, pr_number: $pr, pytest_output: $out}')

curl -sf -X POST localhost:8081/fix \
  -H 'Content-Type: application/json' \
  -d "$PAYLOAD"
echo
echo "::endgroup::"
