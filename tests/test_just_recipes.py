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
    "llm-home-lab/qwen4-35b-a3b-loop-t3",
]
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


def test_fresh_install_gives_looped_qwen4_its_own_limits_and_thinking_variant(recipe_environment):
    """Intent: the client limits in docs/specs/20261210-opencode-gateway-provider.md."""
    config, env = recipe_environment

    run_recipe("opencode-install", env).check_returncode()

    provider = json.loads((config / "opencode.json").read_bytes())["providers"]["llm-home-lab"]
    model = provider["models"]["qwen4-35b-a3b-loop-t3"]
    # 10240 is 8192 answer tokens plus the 2048 thinking tokens the node's launch profile allows.
    assert model["limit"] == {"context": 855232, "output": 10240}
    assert model["compatibility"]["reasoningField"] == "reasoning_content"
    assert model["variants"] == [{"id": "think", "body": {"reasoning_effort": "high"}}]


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


# The maintainer asked for `just tui` to pick up its key file on its own, as `just start` does,
# with an exported key still winning. The dashboard reads the file (test_client_api_key.py); the
# recipe must not hide it behind the placeholder key.
@pytest.mark.parametrize(
    ("overrides", "key", "names_file"),
    [
        pytest.param({}, "", True, id="file"),
        pytest.param({"ORCHESTRATOR_API_KEY": "exported"}, "exported", False, id="export-wins"),
    ],
)
def test_tui_leaves_an_existing_key_file_to_the_dashboard(
    recipe_environment, overrides, key, names_file
):
    _, env = recipe_environment
    path = Path(env["HOME"]) / ".config/llm-home-lab/tui.key"
    path.parent.mkdir(parents=True)
    path.write_text("from-file\n")

    result = run_recipe("tui", {**env, **overrides})

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "run llm-home-lab-tui",
        "",
        "",
        "http://127.0.0.1:8080",
        key,
    ]
    assert (f"API key: {path}" in result.stderr) is names_file
    assert "from-file" not in result.stderr
