import json
import logging
import os
from datetime import UTC, datetime, timedelta

import pytest

from llm_home_lab.security.key_store import ApiKeyStore, Authorization
from llm_home_lab.security.models import ApiKey, ClientConfig

T0 = datetime(2026, 1, 1, tzinfo=UTC)


def _client(
    client_id: str = "chat-client",
    keys: list[ApiKey] | None = None,
    allowed_path_prefixes: list[str] | None = None,
) -> ClientConfig:
    return ClientConfig(
        client_id=client_id,
        allowed_path_prefixes=allowed_path_prefixes or ["/v1/chat/completions"],
        keys=keys or [ApiKey(key="sk-abc", expires_at=None)],
    )


def test_authenticate_resolves_a_valid_token_to_its_client_identity():
    store = ApiKeyStore([_client("chat-client", keys=[ApiKey(key="sk-abc", expires_at=None)])])

    identity = store.authenticate("sk-abc", at=T0)

    assert identity is not None
    assert identity.client_id == "chat-client"


def test_authenticate_returns_none_for_an_unrecognized_token():
    store = ApiKeyStore([_client("chat-client", keys=[ApiKey(key="sk-abc", expires_at=None)])])

    identity = store.authenticate("sk-does-not-exist", at=T0)

    assert identity is None


def test_authenticate_returns_none_for_an_expired_token():
    store = ApiKeyStore(
        [
            _client(
                "chat-client",
                keys=[ApiKey(key="sk-old", expires_at=T0 - timedelta(seconds=1))],
            )
        ]
    )

    identity = store.authenticate("sk-old", at=T0)

    assert identity is None


def test_authenticate_accepts_a_key_whose_expiry_is_still_in_the_future():
    store = ApiKeyStore(
        [
            _client(
                "chat-client",
                keys=[ApiKey(key="sk-fresh", expires_at=T0 + timedelta(seconds=1))],
            )
        ]
    )

    identity = store.authenticate("sk-fresh", at=T0)

    assert identity is not None


def test_authorize_allows_a_path_that_matches_an_allowed_prefix():
    store = ApiKeyStore([_client(allowed_path_prefixes=["/v1/chat/completions"])])
    identity = store.authenticate("sk-abc", at=T0)

    assert store.authorize(identity, "POST", "/v1/chat/completions") is Authorization.ALLOWED


def test_authorize_refuses_a_path_that_matches_no_allowed_prefix():
    store = ApiKeyStore([_client(allowed_path_prefixes=["/v1/chat/completions"])])
    identity = store.authenticate("sk-abc", at=T0)

    assert store.authorize(identity, "GET", "/v1/nodes") is Authorization.PATH_NOT_ALLOWED


def test_two_valid_keys_for_the_same_client_both_authenticate_during_a_rotation_window():
    store = ApiKeyStore(
        [
            _client(
                "chat-client",
                keys=[
                    ApiKey(key="sk-old", expires_at=T0 + timedelta(hours=24)),
                    ApiKey(key="sk-new", expires_at=None),
                ],
            )
        ]
    )

    old_identity = store.authenticate("sk-old", at=T0)
    new_identity = store.authenticate("sk-new", at=T0)

    assert old_identity is not None and old_identity.client_id == "chat-client"
    assert new_identity is not None and new_identity.client_id == "chat-client"


def test_from_file_loads_clients_and_keys_from_json(tmp_path):
    keys_file = tmp_path / "api_keys.json"
    keys_file.write_text(
        json.dumps(
            {
                "clients": [
                    {
                        "client_id": "chat-client",
                        "allowed_path_prefixes": ["/v1/chat/completions"],
                        "keys": [{"key": "sk-abc", "expires_at": None}],
                    }
                ]
            }
        )
    )

    store = ApiKeyStore.from_file(str(keys_file))

    identity = store.authenticate("sk-abc", at=T0)
    assert identity is not None
    assert identity.client_id == "chat-client"


def test_from_file_parses_an_expires_at_timestamp(tmp_path):
    keys_file = tmp_path / "api_keys.json"
    keys_file.write_text(
        json.dumps(
            {
                "clients": [
                    {
                        "client_id": "chat-client",
                        "allowed_path_prefixes": ["/v1/chat/completions"],
                        "keys": [
                            {
                                "key": "sk-old",
                                "expires_at": (T0 - timedelta(seconds=1)).isoformat(),
                            }
                        ],
                    }
                ]
            }
        )
    )

    store = ApiKeyStore.from_file(str(keys_file))

    assert store.authenticate("sk-old", at=T0) is None


def _keys_file_with(tmp_path, client: dict[str, object], mode: int = 0o600):
    keys_file = tmp_path / "api_keys.json"
    keys_file.write_text(json.dumps({"clients": [client]}))
    os.chmod(keys_file, mode)
    return str(keys_file)


# Issue #163: a key file entry may name a role; an entry without one keeps prefix-only meaning.
def test_from_file_applies_a_chat_role_on_top_of_the_path_prefixes(tmp_path):
    keys_file = _keys_file_with(
        tmp_path,
        {
            "client_id": "opencode-agent",
            "role": "chat",
            "allowed_path_prefixes": ["/v1/"],
            "keys": [{"key": "sk-agent", "expires_at": None}],
        },
    )
    store = ApiKeyStore.from_file(keys_file)
    identity = store.authenticate("sk-agent", at=T0)

    register = store.authorize(identity, "POST", "/v1/nodes/register")
    chat = store.authorize(identity, "POST", "/v1/chat/completions")

    assert register is Authorization.ROLE_NOT_ALLOWED
    assert chat is Authorization.ALLOWED


def test_from_file_keeps_prefix_only_authorization_for_an_entry_without_a_role(tmp_path):
    keys_file = _keys_file_with(
        tmp_path,
        {
            "client_id": "opencode-agent",
            "allowed_path_prefixes": ["/v1/"],
            "keys": [{"key": "sk-agent", "expires_at": None}],
        },
    )
    store = ApiKeyStore.from_file(keys_file)
    identity = store.authenticate("sk-agent", at=T0)

    authorization = store.authorize(identity, "POST", "/v1/nodes/register")

    assert authorization is Authorization.ALLOWED


def test_from_file_refuses_an_unknown_role_instead_of_ignoring_it(tmp_path):
    keys_file = _keys_file_with(
        tmp_path,
        {
            "client_id": "opencode-agent",
            "role": "chats",
            "allowed_path_prefixes": ["/v1/"],
            "keys": [{"key": "sk-agent", "expires_at": None}],
        },
    )

    with pytest.raises(ValueError, match="opencode-agent.*'chats'"):
        ApiKeyStore.from_file(keys_file)


# Issue #171: a key file entry may hold the SHA-256 digest of a key instead of the key itself.
# SK_AGENT_SHA256 is the SHA-256 digest of "sk-agent".
SK_AGENT_SHA256 = "0fd65265be1c298f8f0654d255a872d16466c7fc25a5ec90720e8ff2d0dc747d"
KEY_STORE_LOGGER = "llm_home_lab.security.key_store"


def _digest_client(key_entry: dict[str, object]) -> dict[str, object]:
    return {
        "client_id": "opencode-agent",
        "role": "chat",
        "allowed_path_prefixes": ["/v1/"],
        "keys": [key_entry],
    }


def test_from_file_authenticates_a_key_against_its_sha256_entry_without_a_warning(tmp_path, caplog):
    keys_file = _keys_file_with(
        tmp_path, _digest_client({"key_sha256": SK_AGENT_SHA256, "expires_at": None})
    )
    with caplog.at_level(logging.WARNING, logger=KEY_STORE_LOGGER):
        store = ApiKeyStore.from_file(keys_file)

    identity = store.authenticate("sk-agent", at=T0)

    assert identity is not None and identity.client_id == "opencode-agent"
    assert caplog.records == []


def test_from_file_refuses_the_digest_itself_and_other_keys_for_a_sha256_entry(tmp_path):
    keys_file = _keys_file_with(
        tmp_path, _digest_client({"key_sha256": SK_AGENT_SHA256, "expires_at": None})
    )
    store = ApiKeyStore.from_file(keys_file)

    digest_as_key = store.authenticate(SK_AGENT_SHA256, at=T0)
    other_key = store.authenticate("sk-agent-2", at=T0)

    assert digest_as_key is None
    assert other_key is None


def test_from_file_accepts_a_plain_key_and_warns_naming_its_client_but_not_the_key(
    tmp_path, caplog
):
    keys_file = _keys_file_with(
        tmp_path, _digest_client({"key": "sk-plain-secret", "expires_at": None})
    )

    with caplog.at_level(logging.WARNING, logger=KEY_STORE_LOGGER):
        store = ApiKeyStore.from_file(keys_file)

    assert store.authenticate("sk-plain-secret", at=T0) is not None
    assert [record.levelno for record in caplog.records] == [logging.WARNING]
    assert "'opencode-agent'" in caplog.text
    assert "sk-plain-secret" not in caplog.text


@pytest.mark.parametrize("mode", [0o640, 0o604], ids=["group-readable", "others-readable"])
def test_from_file_warns_when_the_key_file_is_readable_by_group_or_others(tmp_path, caplog, mode):
    keys_file = _keys_file_with(
        tmp_path, _digest_client({"key_sha256": SK_AGENT_SHA256, "expires_at": None}), mode=mode
    )

    with caplog.at_level(logging.WARNING, logger=KEY_STORE_LOGGER):
        ApiKeyStore.from_file(keys_file)

    assert [record.levelno for record in caplog.records] == [logging.WARNING]
    assert keys_file in caplog.text
    assert f"{mode:04o}" in caplog.text


@pytest.mark.parametrize(
    "key_entry",
    [
        {"key_sha256": "sk-agent", "expires_at": None},
        {"key_sha256": SK_AGENT_SHA256[:-2], "expires_at": None},
        {"key_sha256": 10**63, "expires_at": None},
        {"key": "sk-agent", "key_sha256": SK_AGENT_SHA256, "expires_at": None},
        {"key": None, "key_sha256": SK_AGENT_SHA256, "expires_at": None},
    ],
    ids=[
        "plain-key-in-key_sha256",
        "truncated-digest",
        "unquoted-number-in-key_sha256",
        "both-key-and-key_sha256",
        "null-key-beside-key_sha256",
    ],
)
def test_from_file_refuses_an_entry_that_is_not_one_key_or_one_sha256_digest(tmp_path, key_entry):
    keys_file = _keys_file_with(tmp_path, _digest_client(key_entry))

    with pytest.raises(ValueError, match="opencode-agent") as error:
        ApiKeyStore.from_file(keys_file)

    quoted = [value for value in key_entry.values() if value is not None]
    assert all(str(value) not in str(error.value) for value in quoted)
