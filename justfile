# Start the gateway, with the API keys and the node token when their files exist.
start:
    #!/usr/bin/env bash
    set -euo pipefail
    token_file="$HOME/.config/llm-home-lab/node.token"
    keys_file="${ORCHESTRATOR_API_KEYS_FILE:-./config/api_keys.json}"
    # An empty LLM_HOME_LAB_NODE_TOKEN counts as set, which is how to start without the file's token.
    if [[ -z "${LLM_HOME_LAB_NODE_TOKEN+set}" && -e "$token_file" ]]; then
        # Read by the shell itself, so the token is in no process's arguments.
        LLM_HOME_LAB_NODE_TOKEN="$(<"$token_file")"
        if [[ -z "$LLM_HOME_LAB_NODE_TOKEN" ]]; then
            echo "$token_file holds no token; gateway not started" >&2
            exit 1
        fi
        export LLM_HOME_LAB_NODE_TOKEN
        echo "Node token: $token_file" >&2
    fi
    if [[ -z "${ORCHESTRATOR_AUTH_ENABLED:-}" ]]; then
        export ORCHESTRATOR_AUTH_ENABLED=false
        if [[ -e "$keys_file" ]]; then
            ORCHESTRATOR_AUTH_ENABLED=true
            echo "Auth on, API keys: $keys_file" >&2
            # Nodes announce themselves over the LAN. Only this branch opens the gateway to it,
            # so a gateway with auth off never leaves loopback by default.
            if [[ -n "${LLM_HOME_LAB_NODE_TOKEN:-}" ]]; then
                export ORCHESTRATOR_HOST="${ORCHESTRATOR_HOST:-0.0.0.0}"
                echo "Listening on $ORCHESTRATOR_HOST" >&2
            fi
        fi
    fi
    export ORCHESTRATOR_LMS_BINARY_PATH="${ORCHESTRATOR_LMS_BINARY_PATH:-/nonexistent}"
    exec uv run llm-home-lab

# Open the dashboard, with the API key from ~/.config/llm-home-lab/tui.key when that file exists.
tui:
    #!/usr/bin/env bash
    set -euo pipefail
    key_file="$HOME/.config/llm-home-lab/tui.key"
    if [[ -z "${ORCHESTRATOR_API_KEY:-}" && -e "$key_file" ]]; then
        # The key reaches tr on standard input, so it is in no process's arguments. A stray carriage
        # return left in it would make the HTTP client quote the whole header in its error.
        ORCHESTRATOR_API_KEY="$(tr -d '[:space:]' < "$key_file")"
        if [[ -z "$ORCHESTRATOR_API_KEY" ]]; then
            echo "$key_file holds no key; dashboard not started" >&2
            exit 1
        fi
        echo "API key: $key_file" >&2
    fi
    # The dashboard refuses to start without a key; a gateway with auth off accepts any.
    export ORCHESTRATOR_API_KEY="${ORCHESTRATOR_API_KEY:-local-auth-disabled}"
    export ORCHESTRATOR_BASE_URL="${ORCHESTRATOR_BASE_URL:-http://127.0.0.1:8080}"
    exec uv run llm-home-lab-tui

opencode-install:
    uv run python scripts/install_opencode_provider.py

# Write the node token to ~/.config/llm-home-lab/node.token, unless one is there.
node-token:
    #!/usr/bin/env bash
    set -euo pipefail
    umask 077
    file="$HOME/.config/llm-home-lab/node.token"
    client_file="$HOME/.config/llm-home-lab-client/node.token"
    if [[ -e "$file" ]]; then
        echo "$file is already there; left as it is" >&2
        exit 1
    fi
    # The gateway and every node share one token: a node client's token on this machine is taken
    # as it is, because a second random one would not match it.
    if [[ -e "$client_file" ]]; then
        token="$(<"$client_file")"
        if [[ -z "$token" ]]; then
            echo "$client_file holds no token; nothing written" >&2
            exit 1
        fi
        origin=" with the node client's token from $client_file"
    else
        token="$(openssl rand -hex 32)"
        origin=""
    fi
    mkdir -p "${file%/*}"
    # The token is ready before the file is opened, so a failure above leaves no empty file to
    # block a rerun. noclobber keeps a file that appeared since the check.
    set -o noclobber
    printf '%s\n' "$token" > "$file"
    echo "Wrote $file$origin"

# List where tests/fixtures/node_client differs from the node client's main branch (exit 1 on drift).
[positional-arguments]
client-contract-check *args:
    uv run python scripts/client_contract.py check "$@"

# Replace tests/fixtures/node_client with the node client's main branch and record its commit.
[positional-arguments]
client-contract-update *args:
    uv run python scripts/client_contract.py update "$@"
