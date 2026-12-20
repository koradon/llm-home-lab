import json
import os
import stat
from datetime import UTC, datetime, timedelta

import pytest

from llm_home_lab.security.key_store import ApiKeyStore
from llm_home_lab.security.models import ApiKey, ClientConfig
from llm_home_lab.security.roles import ClientRole
from llm_home_lab.security.rotate_keys import (
    ClientNotFoundError,
    load_clients,
    main,
    rotate_client_key,
    save_clients,
)

T0 = datetime(2026, 1, 1, tzinfo=UTC)
# Issue #171: rotation stores the new key as its SHA-256 digest. These are the digests of
# "sk-new" and "sk-old".
SK_NEW_SHA256 = "8da9a7efee51ce8615fe40f891bb33ed0da172afab224ae4c3f434dedbdfcfe3"
SK_OLD_SHA256 = "d3e64608f5182a4408eef248830800d9f4b82167cb91b4b193ac488aa1235fc9"


def _client(client_id="chat-client", keys=None) -> ClientConfig:
    return ClientConfig(
        client_id=client_id,
        allowed_path_prefixes=["/v1/chat/completions"],
        keys=keys or [ApiKey(key="sk-old", expires_at=None)],
    )


def test_rotate_appends_the_new_key_as_a_non_expiring_sha256_entry():
    clients = [_client(keys=[ApiKey(key="sk-old", expires_at=None)])]

    updated = rotate_client_key(clients, "chat-client", "sk-new", T0, timedelta(hours=24))

    rotated = next(c for c in updated if c.client_id == "chat-client")
    assert rotated.keys[-1] == ApiKey(key=None, expires_at=None, key_sha256=SK_NEW_SHA256)


def test_rotate_stamps_the_old_non_expiring_key_with_the_grace_period():
    clients = [_client(keys=[ApiKey(key="sk-old", expires_at=None)])]

    updated = rotate_client_key(clients, "chat-client", "sk-new", T0, timedelta(hours=24))

    rotated = next(c for c in updated if c.client_id == "chat-client")
    old_key = next(k for k in rotated.keys if k.key == "sk-old")
    assert old_key.expires_at == T0 + timedelta(hours=24)


def test_rotate_stamps_an_old_sha256_entry_with_the_grace_period_and_keeps_it_a_digest():
    clients = [_client(keys=[ApiKey(key=None, expires_at=None, key_sha256=SK_OLD_SHA256)])]

    updated = rotate_client_key(clients, "chat-client", "sk-new", T0, timedelta(hours=24))

    rotated = next(c for c in updated if c.client_id == "chat-client")
    assert rotated.keys[0] == ApiKey(
        key=None, expires_at=T0 + timedelta(hours=24), key_sha256=SK_OLD_SHA256
    )


def test_rotate_leaves_an_already_expiring_key_untouched():
    already_expiring = T0 + timedelta(hours=1)
    clients = [_client(keys=[ApiKey(key="sk-old", expires_at=already_expiring)])]

    updated = rotate_client_key(clients, "chat-client", "sk-new", T0, timedelta(hours=24))

    rotated = next(c for c in updated if c.client_id == "chat-client")
    old_key = next(k for k in rotated.keys if k.key == "sk-old")
    assert old_key.expires_at == already_expiring


def test_rotate_does_not_touch_other_clients():
    other = _client("node-operator", keys=[ApiKey(key="sk-node", expires_at=None)])
    clients = [_client("chat-client"), other]

    updated = rotate_client_key(clients, "chat-client", "sk-new", T0, timedelta(hours=24))

    untouched = next(c for c in updated if c.client_id == "node-operator")
    assert untouched.keys == [ApiKey(key="sk-node", expires_at=None)]


def test_rotate_raises_for_an_unknown_client_id():
    clients = [_client("chat-client")]

    with pytest.raises(ClientNotFoundError):
        rotate_client_key(clients, "does-not-exist", "sk-new", T0, timedelta(hours=24))


def test_save_and_load_clients_round_trip_through_a_file(tmp_path):
    keys_file = tmp_path / "api_keys.json"
    clients = [
        _client(
            "chat-client",
            keys=[
                ApiKey(key="sk-abc", expires_at=None),
                ApiKey(key=None, expires_at=None, key_sha256=SK_NEW_SHA256),
            ],
        )
    ]

    save_clients(str(keys_file), clients)
    loaded = load_clients(str(keys_file))

    assert loaded == clients
    assert json.loads(keys_file.read_text())["clients"][0]["client_id"] == "chat-client"


def test_main_prints_the_new_key_and_updates_the_file(tmp_path, capsys):
    keys_file = tmp_path / "api_keys.json"
    save_clients(
        str(keys_file), [_client("chat-client", keys=[ApiKey(key="sk-old", expires_at=None)])]
    )

    exit_code = main(["chat-client", "--keys-file", str(keys_file)])

    assert exit_code == 0
    printed_key = capsys.readouterr().out.strip()
    assert printed_key
    identity = ApiKeyStore.from_file(str(keys_file)).authenticate(printed_key, at=T0)
    assert identity is not None and identity.client_id == "chat-client"
    assert printed_key not in keys_file.read_text()


def test_main_exits_non_zero_for_an_unknown_client(tmp_path, capsys):
    keys_file = tmp_path / "api_keys.json"
    save_clients(str(keys_file), [_client("chat-client")])

    exit_code = main(["does-not-exist", "--keys-file", str(keys_file)])

    assert exit_code == 1
    assert "does-not-exist" in capsys.readouterr().err


def test_main_keeps_the_client_role_in_the_rotated_file(tmp_path, capsys):
    # Issue #163: rotating a key must not drop the role and widen what the client reaches.
    keys_file = tmp_path / "api_keys.json"
    chat_client = ClientConfig(
        client_id="opencode-agent",
        allowed_path_prefixes=["/v1/"],
        keys=[ApiKey(key="sk-old", expires_at=None)],
        role=ClientRole.CHAT,
    )
    save_clients(str(keys_file), [chat_client])

    exit_code = main(["opencode-agent", "--keys-file", str(keys_file)])

    assert exit_code == 0
    assert json.loads(keys_file.read_text())["clients"][0]["role"] == "chat"


def test_main_replaces_the_key_file_with_one_readable_by_its_owner_only(tmp_path, capsys):
    # Issue #171: rotation moves a new 0600 file over the old one instead of rewriting the old
    # one in place, even when the old file was readable by others, and the temporary file it
    # was written through does not stay behind.
    keys_file = tmp_path / "api_keys.json"
    save_clients(str(keys_file), [_client("chat-client")])
    os.chmod(keys_file, 0o644)
    old_file = os.stat(keys_file)

    exit_code = main(["chat-client", "--keys-file", str(keys_file)])

    assert exit_code == 0
    assert not os.path.samestat(old_file, os.stat(keys_file))
    assert stat.S_IMODE(os.stat(keys_file).st_mode) == 0o600
    assert os.listdir(tmp_path) == ["api_keys.json"]


def test_main_rotates_through_a_symlinked_key_file_and_keeps_the_link(tmp_path, capsys):
    # Issue #171: writing through os.replace must not turn a symlinked key file into a plain one.
    target_dir = tmp_path / "secrets"
    target_dir.mkdir()
    target = target_dir / "api_keys.json"
    save_clients(str(target), [_client("chat-client")])
    link = tmp_path / "api_keys.json"
    link.symlink_to(target)

    exit_code = main(["chat-client", "--keys-file", str(link)])

    assert exit_code == 0
    assert link.is_symlink()
    assert len(load_clients(str(target))[0].keys) == 2
