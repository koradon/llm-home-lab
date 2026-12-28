from enum import StrEnum


class ClientRole(StrEnum):
    CHAT = "chat"
    OPERATOR = "operator"


# Exact (method, path) pairs, not prefixes: a route added later stays operator-only until it is
# listed here, and a trailing slash or extra segment never widens what a chat key reaches.
# Paths are as the auth middleware sees them, after a `/lease/{token}` prefix is stripped.
CHAT_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        ("POST", "/v1/chat/completions"),
        ("GET", "/v1/capacity"),
        ("GET", "/v1/nodes"),
        ("GET", "/v1/alerts"),
        ("GET", "/v1/activity"),
        ("GET", "/v1/traffic"),
        ("POST", "/v1/node-leases"),
        ("POST", "/v1/node-leases/heartbeat"),
        ("DELETE", "/v1/node-leases"),
        ("GET", "/v1/lease/runtime"),
        ("POST", "/v1/lease/input-tokens"),
    }
)


def role_allows(role: ClientRole, method: str, path: str) -> bool:
    if role is ClientRole.OPERATOR:
        return True
    return (method, path) in CHAT_ROUTES


def parse_role(value: object, client_id: str) -> ClientRole | None:
    if value is None:
        return None
    try:
        return ClientRole(str(value))
    except ValueError:
        # Failing the load, rather than ignoring the field, keeps a misspelt role from leaving
        # the client with the unrestricted access of an entry that has no role at all.
        allowed = ", ".join(repr(role.value) for role in ClientRole)
        raise ValueError(
            f"client {client_id!r} has unknown role {value!r}; expected one of {allowed}"
        ) from None
