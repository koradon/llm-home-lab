# Listens on 0.0.0.0 (the gateway default) with auth disabled unless ORCHESTRATOR_AUTH_ENABLED
# is set, so LAN hosts can connect. Use only on a trusted home network.
start:
    ORCHESTRATOR_LMS_BINARY_PATH="${ORCHESTRATOR_LMS_BINARY_PATH:-/nonexistent}" ORCHESTRATOR_AUTH_ENABLED="${ORCHESTRATOR_AUTH_ENABLED:-false}" uv run llm-home-lab

# Export ORCHESTRATOR_API_KEY when the gateway has auth enabled.
tui:
    ORCHESTRATOR_BASE_URL="${ORCHESTRATOR_BASE_URL:-http://127.0.0.1:8080}" ORCHESTRATOR_API_KEY="${ORCHESTRATOR_API_KEY:-local-auth-disabled}" uv run llm-home-lab-tui

opencode-install:
    uv run python scripts/install_opencode_provider.py
