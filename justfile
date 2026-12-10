start:
    ORCHESTRATOR_LMS_BINARY_PATH=/nonexistent ORCHESTRATOR_AUTH_ENABLED="${ORCHESTRATOR_AUTH_ENABLED:-false}" uv run llm-home-lab

tui:
    ORCHESTRATOR_LMS_BINARY_PATH=/nonexistent ORCHESTRATOR_BASE_URL="${ORCHESTRATOR_BASE_URL:-http://127.0.0.1:8080}" ORCHESTRATOR_API_KEY="${ORCHESTRATOR_API_KEY:-local-auth-disabled}" uv run llm-home-lab-tui

opencode-install:
    python3 scripts/install_opencode_provider.py
