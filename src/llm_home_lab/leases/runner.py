"""Reserve a node, run a command against the orchestrator, and always release it."""

import argparse
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Protocol

import httpx

from llm_home_lab.client_api_key import ClientKeyError, client_api_key
from llm_home_lab.leases.models import LEASE_HEADER_NAME

CLIENT_ID = "llm-home-lab-run"

# The wrapped command's exit code is returned unchanged when it runs to completion.
# These three are used only for the wrapper itself.
EXIT_REFUSED = 2
EXIT_UNREACHABLE = 3
EXIT_LOST = 4

EXIT_INTERRUPTED = 130
WAIT_RETRY_S = 5.0

HEARTBEAT_INTERVAL_S = 60.0
DEFAULT_SWITCH_TIMEOUT_S = 1200.0
DEFAULT_SWITCH_POLL_S = 2.0
_JOIN_TIMEOUT_S = 2.0

# The gateway may wait for the node's status lock and then spend one node request limit
# (10 s by default) on each send, read and route retry of a lost-reply recovery. A wrapper
# timeout equal to that limit gives up before the recovery ends and leaves a lease nobody owns.
# Connecting is not part of that wait: a gateway that does not accept the connection within
# CONNECT_TIMEOUT_S is unreachable.
RESERVE_TIMEOUT_S = 120.0
HEARTBEAT_TIMEOUT_S = 60.0
RELEASE_TIMEOUT_S = 180.0
CONNECT_TIMEOUT_S = 10.0


def orchestrator_origin(base_url: str) -> str:
    """Origin the wrapper calls. A base that already ends in ``/v1`` is accepted."""
    root = base_url.strip().rstrip("/")
    if root.endswith("/v1"):
        return root[: -len("/v1")]
    return root


def leased_client_base(base_url: str, token: str) -> str:
    """Base URL an unmodified client uses. It ends in ``/v1`` and carries the token."""
    return f"{orchestrator_origin(base_url)}/lease/{token}/v1"


class ReservationRefused(Exception):
    """The orchestrator refused the reservation. Exit 2.

    ``waitable`` is the gateway's own verdict that the refusal can clear by itself; a refusal
    without a ``reason`` (an older gateway, or a failure the gateway does not classify) never is.
    """

    def __init__(self, message: str, *, reason: str | None = None, waitable: bool = False) -> None:
        super().__init__(message)
        self.reason = reason
        self.waitable = waitable


class OrchestratorUnreachable(Exception):
    """The orchestrator could not be contacted. Exit 3."""


class _InterruptedBetweenAttempts(Exception):
    """Ctrl-C landed while waiting to retry, so no reservation request was in flight."""


class LeaseLost(Exception):
    """The lease ended while the command was still running. Exit 4."""


class LeaseApi(Protocol):
    def reserve(
        self,
        *,
        holder: str,
        host_id: str | None,
        model: str | None,
        ceiling_s: int | None,
        allow_empty_routing: bool = False,
        vacate: bool = False,
    ) -> Mapping[str, object]: ...

    def heartbeat(self, token: str) -> Mapping[str, object] | None: ...

    def release(self, token: str) -> Mapping[str, object] | None: ...


class OrchestratorLeaseApi:
    def __init__(
        self,
        base_url: str,
        api_key: str | None,
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        headers = {}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        self._timeouts = {
            operation: httpx.Timeout(limit_s, connect=CONNECT_TIMEOUT_S)
            for operation, limit_s in (
                ("reserve", RESERVE_TIMEOUT_S),
                ("heartbeat", HEARTBEAT_TIMEOUT_S),
                ("release", RELEASE_TIMEOUT_S),
            )
        }
        self._client = httpx.Client(
            base_url=orchestrator_origin(base_url),
            headers=headers,
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    def reserve(
        self,
        *,
        holder: str,
        host_id: str | None,
        model: str | None,
        ceiling_s: int | None,
        allow_empty_routing: bool = False,
        vacate: bool = False,
    ) -> Mapping[str, object]:
        body: dict[str, object] = {"holder": holder}
        if host_id is not None:
            body["host_id"] = host_id
        if model is not None:
            body["model"] = model
        if ceiling_s is not None:
            body["ceiling_s"] = ceiling_s
        if allow_empty_routing:
            body["allow_empty_routing"] = True
        if vacate:
            body["vacate"] = True
        response = self._request("POST", "/v1/node-leases", "reserve", json_body=body)
        if response.status_code in (400, 404, 409):
            reason, waitable = _refusal_verdict(response)
            raise ReservationRefused(_error_message(response), reason=reason, waitable=waitable)
        if response.status_code >= 400:
            raise OrchestratorUnreachable(_error_message(response))
        payload = response.json()
        if not isinstance(payload, dict):
            raise OrchestratorUnreachable("lease response was not an object")
        return payload

    def heartbeat(self, token: str) -> Mapping[str, object]:
        response = self._request(
            "POST",
            "/v1/node-leases/heartbeat",
            "heartbeat",
            headers={LEASE_HEADER_NAME: token},
        )
        if response.status_code == 409:
            raise LeaseLost(_error_message(response))
        if response.status_code == 403:
            raise LeaseLost(_error_message(response))
        if response.status_code >= 400:
            raise OrchestratorUnreachable(_error_message(response))
        try:
            payload = response.json()
        except ValueError:
            return {}
        return payload if isinstance(payload, dict) else {}

    def release(self, token: str) -> Mapping[str, object] | None:
        """Release the lease; return the node release the gateway reports, if it reports one."""
        response = self._request(
            "DELETE",
            "/v1/node-leases",
            "release",
            headers={LEASE_HEADER_NAME: token},
        )
        if response.status_code == 404:
            return None
        if response.status_code >= 400:
            raise OrchestratorUnreachable(_error_message(response))
        try:
            payload = response.json()
        except ValueError:
            return None
        node_release = payload.get("node_release") if isinstance(payload, dict) else None
        return node_release if isinstance(node_release, dict) else None

    def _request(
        self,
        method: str,
        path: str,
        operation: str,
        *,
        json_body: dict[str, object] | None = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        try:
            return self._client.request(
                method,
                path,
                json=json_body,
                headers=headers,
                timeout=self._timeouts[operation],
            )
        except httpx.TransportError as exc:
            raise OrchestratorUnreachable(str(exc) or type(exc).__name__) from exc


def child_environment(base_url: str, lease: Mapping[str, object]) -> dict[str, str]:
    token = str(lease["token"])
    host_id = str(lease["host_id"])
    client_base = leased_client_base(base_url, token)
    env = os.environ.copy()
    env["ORCHESTRATOR_BASE_URL"] = client_base
    env["OPENAI_BASE_URL"] = client_base
    env["LLM_HOME_LAB_NODE_LEASE"] = token
    env["LLM_HOME_LAB_LEASE_HEADER"] = LEASE_HEADER_NAME
    env["LLM_HOME_LAB_NODE_ID"] = host_id
    return env


def _wait_until_ready(
    api: LeaseApi,
    token: str,
    host_id: str,
    initial: Mapping[str, object],
    *,
    switch_timeout_s: float,
    switch_poll_s: float,
    log: Callable[[str], None],
    vacate: bool = False,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> int | None:
    """Wait until an async client-backed lease switch, or engine stop, becomes ready.

    Returns ``None`` once ready, or an exit code (``EXIT_REFUSED`` / ``EXIT_LOST``) if the switch
    failed, timed out, or the lease ended while waiting.
    """
    change = f"{host_id} to stop its engine" if vacate else f"{host_id} switch"
    current: Mapping[str, object] = initial
    deadline = monotonic() + switch_timeout_s
    last_reported: tuple[object, object] | None = None

    while current.get("ready") is False:
        state = current.get("state")
        transition = current.get("transition")
        stage = transition.get("stage") if isinstance(transition, Mapping) else None
        if state == "error":
            failed = "could not stop its engine" if vacate else "switch failed"
            log(f"llm-home-lab-run: node {host_id} {failed} (state=error)")
            return EXIT_REFUSED
        marker = (state, stage)
        if marker != last_reported:
            detail = f"state={state}" + (f" stage={stage}" if stage is not None else "")
            log(f"llm-home-lab-run: waiting for {change} ({detail})")
            last_reported = marker
        remaining = deadline - monotonic()
        if remaining <= 0:
            log(f"llm-home-lab-run: timed out after {switch_timeout_s:g}s waiting for {change}")
            return EXIT_REFUSED
        sleep(min(switch_poll_s, remaining))
        try:
            polled = api.heartbeat(token)
        except LeaseLost as exc:
            log(f"llm-home-lab-run: lease ended while waiting for {change}: {exc}")
            return EXIT_LOST
        except OrchestratorUnreachable as exc:
            log(f"llm-home-lab-run: switch poll failed: {exc}")
            continue
        if polled is not None:
            current = polled
    return None


def _roster_without_times(roster: str) -> tuple[str, ...]:
    """Roster lines up to ``until``, so a holder renewing its lease is not a change.

    The first entry is the ``nodes:`` heading."""
    return tuple(line.removeprefix("- ").split(" until ", 1)[0] for line in roster.splitlines())


def _reserve_waiting(
    api: LeaseApi,
    *,
    holder: str,
    host_id: str | None,
    model: str | None,
    ceiling_s: int | None,
    allow_empty_routing: bool,
    vacate: bool,
    wait_s: float,
    log: Callable[[str], None],
    sleep: Callable[[float], None],
    monotonic: Callable[[], float],
) -> Mapping[str, object]:
    """Reserve, retrying refusals the gateway marks waitable until ``wait_s`` runs out."""
    deadline = monotonic() + wait_s
    last_seen: tuple[str | None, tuple[str, ...]] | None = None
    while True:
        try:
            return api.reserve(
                holder=holder,
                host_id=host_id,
                model=model,
                ceiling_s=ceiling_s,
                allow_empty_routing=allow_empty_routing,
                vacate=vacate,
            )
        except ReservationRefused as exc:
            if wait_s <= 0 or not exc.waitable:
                raise
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise ReservationRefused(
                    f"gave up after waiting {wait_s:g}s: {exc}",
                    reason=exc.reason,
                    waitable=True,
                ) from exc
            first, _, roster = str(exc).partition("\n")
            seen = (exc.reason, _roster_without_times(roster))
            if seen != last_seen:
                nodes = ", ".join(_roster_without_times(roster)[1:])
                log(
                    f"llm-home-lab-run: waiting ({exc.reason}): {first}"
                    + (f" [{nodes}]" if nodes else "")
                )
                last_seen = seen
            try:
                sleep(min(WAIT_RETRY_S, remaining))
            except KeyboardInterrupt:
                raise _InterruptedBetweenAttempts from None


def run_leased(
    command: Sequence[str],
    api: LeaseApi,
    *,
    base_url: str,
    holder: str,
    host_id: str | None,
    model: str | None,
    ceiling_s: int | None,
    allow_empty_routing: bool = False,
    vacate: bool = False,
    wait_s: float = 0.0,
    heartbeat_interval_s: float = HEARTBEAT_INTERVAL_S,
    switch_timeout_s: float = DEFAULT_SWITCH_TIMEOUT_S,
    switch_poll_s: float = DEFAULT_SWITCH_POLL_S,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    popen: Callable[..., subprocess.Popen[bytes]] = subprocess.Popen,
    stderr: Callable[[str], None] | None = None,
) -> int:
    """Reserve, wait for ready if switching, run ``command``, heartbeat, and release."""
    log = stderr or (lambda line: print(line, file=sys.stderr))
    if not command:
        log("llm-home-lab-run: error: missing command (pass it after --)")
        return EXIT_REFUSED

    try:
        lease = _reserve_waiting(
            api,
            holder=holder,
            host_id=host_id,
            model=model,
            ceiling_s=ceiling_s,
            allow_empty_routing=allow_empty_routing,
            vacate=vacate,
            wait_s=wait_s,
            log=log,
            sleep=sleep,
            monotonic=monotonic,
        )
    except _InterruptedBetweenAttempts:
        log("llm-home-lab-run: interrupted while waiting; nothing reserved")
        return EXIT_INTERRUPTED
    except KeyboardInterrupt:
        log(
            "llm-home-lab-run: interrupted while reserving; if the gateway granted the lease "
            "it frees the node when the lease expires"
        )
        return EXIT_INTERRUPTED
    except ReservationRefused as exc:
        log(f"llm-home-lab-run: refused: {exc}")
        return EXIT_REFUSED
    except OrchestratorUnreachable as exc:
        log(f"llm-home-lab-run: unreachable: {exc}")
        return EXIT_UNREACHABLE

    token = str(lease["token"])
    leased_host = str(lease["host_id"])
    log(
        "llm-home-lab-run: reserved "
        f"{leased_host} holder={lease['holder']} until {lease['expires_at']} "
        f"ceiling {lease['hard_expires_at']}"
    )
    if lease.get("ready") is False:
        try:
            wait_error = _wait_until_ready(
                api,
                token,
                leased_host,
                lease,
                switch_timeout_s=switch_timeout_s,
                switch_poll_s=switch_poll_s,
                log=log,
                vacate=vacate,
            )
        except KeyboardInterrupt:
            _release(api, token, leased_host, log)
            return EXIT_INTERRUPTED
        if wait_error is not None:
            if wait_error != EXIT_LOST:
                _release(api, token, leased_host, log)
            return wait_error
    env = child_environment(base_url, lease)
    try:
        proc = popen(list(command), env=env)
    except OSError as exc:
        log(f"llm-home-lab-run: error: {exc}")
        _release(api, token, leased_host, log)
        return 127

    lost = False
    stop = threading.Event()

    def beat() -> None:
        nonlocal lost
        while not stop.wait(heartbeat_interval_s):
            try:
                api.heartbeat(token)
            except LeaseLost as exc:
                lost = True
                log(f"llm-home-lab-run: lease ended: {exc}")
                proc.terminate()
                return
            except OrchestratorUnreachable as exc:
                log(f"llm-home-lab-run: heartbeat failed: {exc}")

    beater = threading.Thread(target=beat, name="llm-home-lab-lease-heartbeat", daemon=True)
    beater.start()
    try:
        code = _wait_for(proc)
    finally:
        stop.set()
        beater.join(timeout=_JOIN_TIMEOUT_S)
        _release(api, token, leased_host, log)
    if lost:
        return EXIT_LOST
    return 128 - code if code < 0 else code


def _release(api: LeaseApi, token: str, host_id: str, log: Callable[[str], None]) -> None:
    try:
        node_release = api.release(token)
    except OrchestratorUnreachable as exc:
        log(f"llm-home-lab-run: release failed: {exc}")
        return
    outcome = node_release.get("outcome") if node_release else None
    if outcome in ("skipped", "failed"):
        # The lease is gone, but the node may still be reserved for this holder.
        detail = node_release.get("detail") if node_release else None
        suffix = f": {detail}" if isinstance(detail, str) and detail else ""
        log(f"llm-home-lab-run: lease released, node release {outcome} on {host_id}{suffix}")
        return
    log(f"llm-home-lab-run: released {host_id}")


def _wait_for(proc: subprocess.Popen[bytes]) -> int:
    try:
        return proc.wait()
    except KeyboardInterrupt:
        proc.send_signal(signal.SIGINT)
        try:
            return proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            return proc.wait()


def _refusal_verdict(response: httpx.Response) -> tuple[str | None, bool]:
    try:
        body = response.json()
    except ValueError:
        return None, False
    error = body.get("error") if isinstance(body, dict) else None
    if not isinstance(error, dict):
        return None, False
    reason = error.get("reason")
    if not isinstance(reason, str):
        return None, False
    return reason, error.get("waitable") is True


def _error_message(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return response.text or f"HTTP {response.status_code}"
    if isinstance(body, dict):
        error = body.get("error")
        message = error.get("message") if isinstance(error, dict) else None
        if isinstance(message, str):
            return message
    return response.text or f"HTTP {response.status_code}"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="llm-home-lab-run",
        description=(
            "Reserve one orchestrator node, run a command with lease environment "
            "variables set, heartbeat the lease, and release it when the command ends."
        ),
    )
    parser.add_argument(
        "--base-url",
        default=os.environ.get("ORCHESTRATOR_BASE_URL", "http://localhost:8080"),
        help=(
            "orchestrator origin, or a base that already ends in /v1 "
            "(default: ORCHESTRATOR_BASE_URL or http://localhost:8080)"
        ),
    )
    parser.add_argument(
        "--api-key",
        default=None,
        help=(
            "orchestrator API key (default: ORCHESTRATOR_API_KEY, else "
            f"~/.config/llm-home-lab/{CLIENT_ID}.key); the wrapped command sends its own"
        ),
    )
    parser.add_argument(
        "--holder",
        default=os.environ.get("LLM_HOME_LAB_HOLDER") or f"pid-{os.getpid()}",
        help="holder id recorded on the lease (default: LLM_HOME_LAB_HOLDER or pid-<pid>)",
    )
    parser.add_argument("--node", default=None, help="reserve this host_id instead of picking one")
    parser.add_argument("--model", default=None, help="reserve a node that serves this model")
    parser.add_argument(
        "--ceiling-seconds",
        type=int,
        default=None,
        help="total hold ceiling for this reservation, up to the server maximum",
    )
    parser.add_argument(
        "--wait",
        type=float,
        default=0.0,
        metavar="SECONDS",
        help=(
            "when the node is held or switching, retry every "
            f"{WAIT_RETRY_S:g}s for up to this long (default: 0, fail at once)"
        ),
    )
    parser.add_argument(
        "--allow-empty-routing",
        action="store_true",
        help=(
            "node updates only, needs --node: let this lease take the last serving node. "
            "Agents testing against a real model never pass it"
        ),
    )
    parser.add_argument(
        "--vacate",
        action="store_true",
        help=(
            "needs --node: stop that node's engine for the whole command, for a benchmark "
            "that runs its own server on the machine; the node starts its default model again "
            "when the lease ends"
        ),
    )
    parser.add_argument(
        "--heartbeat-seconds",
        type=float,
        default=HEARTBEAT_INTERVAL_S,
        help=f"how often to renew the lease (default: {HEARTBEAT_INTERVAL_S:g})",
    )
    parser.add_argument(
        "--switch-timeout-s",
        type=float,
        default=DEFAULT_SWITCH_TIMEOUT_S,
        help=(
            "maximum seconds to wait for a client-backed node switch, or engine stop, to finish "
            f"(default: {DEFAULT_SWITCH_TIMEOUT_S:g})"
        ),
    )
    parser.add_argument(
        "--switch-poll-seconds",
        type=float,
        default=DEFAULT_SWITCH_POLL_S,
        help=f"poll interval while waiting for a node switch (default: {DEFAULT_SWITCH_POLL_S:g})",
    )
    parser.add_argument(
        "command",
        nargs=argparse.REMAINDER,
        help="command to run; put -- before it when it has its own flags",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.allow_empty_routing and args.node is None:
        parser.error("--allow-empty-routing needs --node")
    if args.vacate and args.node is None:
        parser.error("--vacate needs --node")
    if args.vacate and args.model is not None:
        parser.error("--vacate stops the node's engine, so it takes no --model")
    if args.vacate and args.allow_empty_routing:
        parser.error("--vacate cannot be combined with --allow-empty-routing")
    command = list(args.command)
    if command and command[0] == "--":
        command = command[1:]
    api_key = args.api_key
    if not api_key:
        try:
            api_key = client_api_key(CLIENT_ID, os.environ)
        except ClientKeyError as error:
            parser.error(str(error))
    api = OrchestratorLeaseApi(args.base_url, api_key)
    try:
        return run_leased(
            command,
            api,
            base_url=args.base_url,
            holder=args.holder,
            host_id=args.node,
            model=args.model,
            ceiling_s=args.ceiling_seconds,
            allow_empty_routing=args.allow_empty_routing,
            vacate=args.vacate,
            wait_s=args.wait,
            heartbeat_interval_s=args.heartbeat_seconds,
            switch_timeout_s=args.switch_timeout_s,
            switch_poll_s=args.switch_poll_seconds,
        )
    finally:
        api.close()


if __name__ == "__main__":
    raise SystemExit(main())
