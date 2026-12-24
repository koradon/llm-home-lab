import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
JUST = shutil.which("just")
pytestmark = pytest.mark.skipif(JUST is None, reason="just is needed to exercise recipes")
MODELS = [
    "llm-home-lab/EuroLLM-22B-Instruct-2512",
    "llm-home-lab/Hy-MT2-30B-A3B",
    "llm-home-lab/gemma-4-26B-A4B-it",
    "llm-home-lab/gemma-4-e4b",
    "llm-home-lab/qwen4-35b-a3b",
]
# The shape a generated client key has: 43 URL-safe characters.
TUI_KEY = "q3Zr8vT1yLw5Xc0Nn7Kd2Hf9Jb4Ms6Pg_uAeRiYtWoE"
RELOAD = "For a running OpenCode service, run `opencode reload`, then `opencode models`."


@pytest.fixture
def recipe_environment(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    config_dir = tmp_path / "config" / "opencode"
    uv = bin_dir / "uv"
    uv.write_text(
        f"""#!/bin/sh
[ "$*" = "run python scripts/install_opencode_provider.py" ] && exec "{sys.executable}" "$3"
printf '%s\n' "$*" "$ORCHESTRATOR_LMS_BINARY_PATH" "$ORCHESTRATOR_AUTH_ENABLED" \
    "$ORCHESTRATOR_BASE_URL" "$ORCHESTRATOR_API_KEY"
"""
    )
    uv.chmod(0o700)
    return config_dir, {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "HOME": str(tmp_path / "home"),
        "XDG_CONFIG_HOME": str(config_dir.parent),
    }


def run_recipe(recipe, env):
    return subprocess.run(
        [JUST, recipe],
        cwd=ROOT,
        env=env,
        stdin=subprocess.DEVNULL,
        text=True,
        capture_output=True,
        timeout=30,
    )


def test_fresh_install_registers_gateway_models(recipe_environment):
    config, env = recipe_environment

    result = run_recipe("opencode-install", env)

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [f"Installed in {config / 'opencode.json'}.", RELOAD]
    provider = json.loads((config / "opencode.json").read_bytes())["providers"]["llm-home-lab"]
    assert provider["package"] == "@opencode/ai/providers/openai-compatible"
    assert provider["settings"]["baseURL"] == "http://127.0.0.1:8080/v1"
    assert sorted(f"llm-home-lab/{model}" for model in provider["models"]) == sorted(MODELS)
    assert sorted(file.name for file in config.iterdir()) == ["opencode.json"]


def test_installs_in_jsonc_without_reformatting(recipe_environment):
    config, env = recipe_environment
    config.mkdir(parents=True)
    path = config / "opencode.jsonc"
    prefix = b'\xef\xbb\xbf{\r\n  /* keep { "provider" } */\r\n'
    rest = (
        b'  "provider": {"lmstudio":{"options":{"baseURL":"http://localhost:1234/v1"}}},\r\n'
        b"  // Keep the LM Studio block.\r\n"
        b'  "model": "lmstudio/default",\r\n}\r\n'
    )
    source = prefix + rest
    path.write_bytes(source)
    (config / "opencode.json").write_text('{"username":"existing"}\n')

    result = run_recipe("opencode-install", env)

    assert result.returncode == 0, result.stderr
    merged = path.read_bytes()
    assert merged.startswith(b'\xef\xbb\xbf{\r\n  "providers":')
    assert merged.endswith(prefix[6:] + rest)
    assert (config / "opencode.json").read_text() == '{"username":"existing"}\n'
    (backup,) = config.glob("opencode.jsonc.*Z.bak")
    assert backup.read_bytes() == source


def test_installs_into_existing_native_provider_map(recipe_environment):
    config, env = recipe_environment
    config.mkdir(parents=True)
    path = config / "opencode.json"
    initial = b'{"username":"https://example.test/},]", "providers" : {"existing":{"models":{}}}}\n'
    path.write_bytes(initial)
    path.chmod(0o640)

    result = run_recipe("opencode-install", env)

    assert result.returncode == 0, result.stderr
    merged = path.read_bytes()
    before, after = initial.split(b'"providers" : {')
    assert merged.startswith(before + b'"providers" : {')
    assert merged.endswith(after)
    data = json.loads(merged)
    assert data["username"] == "https://example.test/},]"
    assert set(data["providers"]) == {"existing", "llm-home-lab"}
    (backup,) = config.glob("opencode.json.*Z.bak")
    assert backup.read_bytes() == initial
    assert backup.stat().st_mode & 0o777 == 0o600
    assert path.stat().st_mode & 0o777 == 0o640


def test_repeat_install_leaves_config_and_backup_unchanged(recipe_environment):
    config, env = recipe_environment
    config.mkdir(parents=True)
    path = config / "opencode.json"
    path.write_text("{}")
    run_recipe("opencode-install", env).check_returncode()
    before = {item.name: (item.read_bytes(), item.stat().st_mtime_ns) for item in config.iterdir()}

    result = run_recipe("opencode-install", env)

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [f"Already installed in {path}.", RELOAD]
    assert before == {
        item.name: (item.read_bytes(), item.stat().st_mtime_ns) for item in config.iterdir()
    }


@pytest.mark.parametrize(
    ("recipe", "overrides", "expected"),
    [
        (
            "start",
            # The recipe runs in this checkout, which can hold a developer's own keys file.
            {"ORCHESTRATOR_API_KEYS_FILE": "/nonexistent"},
            ["run llm-home-lab", "/nonexistent", "false", "", ""],
        ),
        (
            "start",
            {"ORCHESTRATOR_AUTH_ENABLED": "true", "ORCHESTRATOR_LMS_BINARY_PATH": "/elsewhere"},
            ["run llm-home-lab", "/elsewhere", "true", "", ""],
        ),
        (
            "tui",
            {},
            ["run llm-home-lab-tui", "", "", "http://127.0.0.1:8080", "local-auth-disabled"],
        ),
        (
            "tui",
            {"ORCHESTRATOR_BASE_URL": "http://custom.test", "ORCHESTRATOR_API_KEY": "test-key"},
            ["run llm-home-lab-tui", "", "", "http://custom.test", "test-key"],
        ),
    ],
)
def test_launch_recipe(recipe_environment, recipe, overrides, expected):
    _, env = recipe_environment

    result = run_recipe(recipe, {**env, **overrides})

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == expected


def add_tui_key(env, text):
    path = Path(env["HOME"]) / ".config/llm-home-lab/tui.key"
    path.parent.mkdir(parents=True)
    path.write_bytes(text.encode())
    path.chmod(0o600)
    return path


# The maintainer asked for `just tui` to pick up its key file on its own, as `just start` does,
# with an exported key still winning. The rules are in
# docs/specs/20260717-security-and-governance-baseline.md.
@pytest.mark.parametrize(
    ("text", "overrides", "key"),
    [
        pytest.param(f"{TUI_KEY}\n", {}, TUI_KEY, id="file"),
        pytest.param(f" {TUI_KEY}\r\n", {}, TUI_KEY, id="file-with-stray-whitespace"),
        pytest.param(f"{TUI_KEY}\n", {"ORCHESTRATOR_API_KEY": ""}, TUI_KEY, id="empty-export"),
        pytest.param(
            f"{TUI_KEY}\n", {"ORCHESTRATOR_API_KEY": "exported"}, "exported", id="export-wins"
        ),
        pytest.param("\n", {"ORCHESTRATOR_API_KEY": "exported"}, "exported", id="file-not-read"),
    ],
)
def test_tui_finds_its_key(recipe_environment, text, overrides, key):
    _, env = recipe_environment
    add_tui_key(env, text)

    result = run_recipe("tui", {**env, **overrides})

    assert result.returncode == 0, result.stderr
    # The stand-in prints the dashboard's arguments first and the key it was given last.
    assert result.stdout.splitlines() == [
        "run llm-home-lab-tui",
        "",
        "",
        "http://127.0.0.1:8080",
        key,
    ]
    assert TUI_KEY not in result.stderr


def test_tui_stops_when_the_key_file_holds_no_key(recipe_environment):
    _, env = recipe_environment
    path = add_tui_key(env, "\n")

    result = run_recipe("tui", env)

    assert result.returncode == 1
    assert result.stdout == ""
    assert f"{path} holds no key; dashboard not started" in result.stderr


def test_tui_stops_when_the_key_file_cannot_be_read(recipe_environment):
    _, env = recipe_environment
    path = add_tui_key(env, f"{TUI_KEY}\n")
    path.chmod(0)
    if os.access(path, os.R_OK):
        pytest.skip("this user reads files of any mode")

    result = run_recipe("tui", env)

    assert result.returncode != 0
    assert result.stdout == ""
    assert str(path) in result.stderr
