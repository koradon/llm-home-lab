# Auth is disabled unless ORCHESTRATOR_AUTH_ENABLED is set. Listens on 127.0.0.1 (the gateway
# default); set ORCHESTRATOR_HOST to accept connections from other hosts. The gateway refuses to
# start with auth disabled on a non-loopback address while LLM_HOME_LAB_NODE_TOKEN is set.
start:
    ORCHESTRATOR_LMS_BINARY_PATH="${ORCHESTRATOR_LMS_BINARY_PATH:-/nonexistent}" ORCHESTRATOR_AUTH_ENABLED="${ORCHESTRATOR_AUTH_ENABLED:-false}" uv run llm-home-lab

# Export ORCHESTRATOR_API_KEY when the gateway has auth enabled.
tui:
    ORCHESTRATOR_BASE_URL="${ORCHESTRATOR_BASE_URL:-http://127.0.0.1:8080}" ORCHESTRATOR_API_KEY="${ORCHESTRATOR_API_KEY:-local-auth-disabled}" uv run llm-home-lab-tui

opencode-install:
    uv run python scripts/install_opencode_provider.py

# List where tests/fixtures/node_client differs from the node client's main branch (exit 1 on drift).
[positional-arguments]
client-contract-check *args:
    uv run python scripts/client_contract.py check "$@"

# Replace tests/fixtures/node_client with the node client's main branch and record its commit.
[positional-arguments]
client-contract-update *args:
    uv run python scripts/client_contract.py update "$@"
