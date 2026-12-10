import json
import os
import shutil
import subprocess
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


@pytest.fixture
def recipe_environment(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    config_dir = tmp_path / "config" / "opencode"
    cli = bin_dir / "opencode"
    cli.write_text(
        """#!/bin/sh
case "$*" in
    "service status") printf '%s\n' "${TEST_SERVICE:-http://127.0.0.1:12345}" ;;
    "service get password") printf '%s\n' "fake-password" ;;
    "models --server http://127.0.0.1:12345")
        [ "$OPENCODE_PASSWORD" = fake-password ] || exit 1
        [ "${TEST_MODELS_FAIL:-0}" = 0 ] || exit 1
        printf '%s\n' "unrelated/default" "$@MODELS@"
        ;;
    *) exit 2 ;;
esac
""".replace('"$@MODELS@"', " ".join(f'"{model}"' for model in MODELS))
    )
    cli.chmod(0o700)
    uv = bin_dir / "uv"
    uv.write_text(
        """#!/bin/sh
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


def test_fresh_install_lists_only_gateway_models(recipe_environment):
    config, env = recipe_environment

    result = run_recipe("opencode-install", env)

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [f"Installed in {config / 'opencode.json'}.", *MODELS]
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

    result = run_recipe("opencode-install", {**env, "ORCHESTRATOR_BASE_URL": "http://other.test"})

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [f"Already installed in {path}.", *MODELS]
    assert before == {
        item.name: (item.read_bytes(), item.stat().st_mtime_ns) for item in config.iterdir()
    }


@pytest.mark.parametrize("address", ["https://gateway.test:9090/", "https://gateway.test:9090/v1"])
def test_accepts_custom_gateway_address(recipe_environment, address):
    config, env = recipe_environment

    result = run_recipe("opencode-install", {**env, "ORCHESTRATOR_BASE_URL": address})

    assert result.returncode == 0, result.stderr
    provider = json.loads((config / "opencode.json").read_bytes())["providers"]["llm-home-lab"]
    assert provider["settings"]["baseURL"] == "https://gateway.test:9090/v1"


@pytest.mark.parametrize(
    ("status", "failure", "message"),
    [
        ("stopped", "0", "Model listing unavailable. The OpenCode service is stopped."),
        (
            "http://127.0.0.1:12345",
            "1",
            "Model listing unavailable from the running OpenCode service.",
        ),
    ],
)
def test_listing_failure_keeps_successful_install(recipe_environment, status, failure, message):
    config, env = recipe_environment

    result = run_recipe(
        "opencode-install", {**env, "TEST_SERVICE": status, "TEST_MODELS_FAIL": failure}
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [f"Installed in {config / 'opencode.json'}.", message]
    assert (config / "opencode.json").exists()


@pytest.mark.parametrize(
    ("recipe", "overrides", "expected"),
    [
        ("start", {}, ["run llm-home-lab", "/nonexistent", "false", "", ""]),
        (
            "start",
            {"ORCHESTRATOR_AUTH_ENABLED": "true"},
            ["run llm-home-lab", "/nonexistent", "true", "", ""],
        ),
        (
            "tui",
            {},
            [
                "run llm-home-lab-tui",
                "/nonexistent",
                "",
                "http://127.0.0.1:8080",
                "local-auth-disabled",
            ],
        ),
        (
            "tui",
            {"ORCHESTRATOR_BASE_URL": "http://custom.test", "ORCHESTRATOR_API_KEY": "test-key"},
            ["run llm-home-lab-tui", "/nonexistent", "", "http://custom.test", "test-key"],
        ),
    ],
)
def test_launch_recipe(recipe_environment, recipe, overrides, expected):
    _, env = recipe_environment

    result = run_recipe(recipe, {**env, **overrides, "ORCHESTRATOR_LMS_BINARY_PATH": "/elsewhere"})

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == expected
