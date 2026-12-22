"""A lease as the lease routes answer with it."""

from datetime import datetime

from llm_home_lab.leases.models import LeaseSettings, NodeLease


def lease_body(
    lease: NodeLease,
    now: datetime,
    settings: LeaseSettings,
    *,
    include_token: bool,
    ready: bool = True,
    state: str | None = None,
    transition: dict[str, object] | None = None,
) -> dict[str, object]:
    remaining = min(lease.expires_at, lease.hard_expires_at) - now
    body = lease.public_dict(
        include_token=include_token,
        expiring_soon=remaining <= settings.expiring_soon,
    )
    body["ready"] = ready
    if state is not None:
        body["state"] = state
    if transition is not None:
        body["transition"] = transition
    return body
