import json
import subprocess
import threading
from collections.abc import Mapping

import httpx
import pytest

from llm_home_lab.leases.models import LEASE_HEADER_NAME
from llm_home_lab.leases.runner import (
    EXIT_LOST,
    EXIT_REFUSED,
    EXIT_UNREACHABLE,
    LeaseLost,
    OrchestratorLeaseApi,
    OrchestratorUnreachable,
    ReservationRefused,
    run_leased,
)


class _FakeApi:
    def __init__(self, *, refuse: str | None = None, unreachable: bool = False) -> None:
        self.refuse = refuse
        self.reserve_calls = 0
        self.unreachable = unreachable
        self.released = False
        self.heartbeats = 0
        self.reserve_kwargs: dict[str, object] | None = None
        self._lost_after = 0

    def reserve(self, **kwargs: object) -> Mapping[str, object]:
        self.reserve_kwargs = kwargs
        self.reserve_calls += 1
        if self.unreachable:
            raise OrchestratorUnreachable("connection refused")
        if self.refuse is not None:
            raise ReservationRefused(self.refuse)
        return {
            "host_id": "host-a",
            "holder": kwargs["holder"],
            "token": "lease-token",
            "expires_at": "2026-10-25T10:03:00+00:00",
            "hard_expires_at": "2026-10-25T13:00:00+00:00",
        }

    def heartbeat(self, token: str) -> None:
        assert token == "lease-token"
        self.heartbeats += 1
        if self.heartbeats >= 1:
            raise LeaseLost("ceiling")

    def release(self, token: str) -> None:
        assert token == "lease-token"
        self.released = True


class _Proc:
    def __init__(self, code: int = 0, *, interrupt: bool = False, block: bool = False) -> None:
        self.code = code
        self.interrupt = interrupt
        self.block = block
        self.env: Mapping[str, str] | None = None
        self.signals: list[int] = []
        self.terminated = False
        self._done = threading.Event()
        self._waits = 0

    def wait(self, timeout: float | None = None) -> int:
        self._waits += 1
        if self.interrupt and self._waits == 1:
            raise KeyboardInterrupt
        if self.block and not self.terminated:
            assert self._done.wait(2)
        return self.code

    def terminate(self) -> None:
        self.terminated = True
        self.code = -15
        self._done.set()

    def send_signal(self, sig: int) -> None:
        self.signals.append(sig)
        self.code = -sig

    def kill(self) -> None:
        self.code = -9
        self._done.set()


def _popen_factory(proc: _Proc):
    def popen(command, env=None):
        proc.env = env
        proc.command = command
        return proc

    return popen


def test_the_wrapper_exports_the_lease_and_returns_the_command_exit_code():
    api = _FakeApi()
    api.heartbeat = lambda token: None  # type: ignore[method-assign]
    proc = _Proc(code=7)
    lines: list[str] = []

    code = run_leased(
        ["python", "-c", "pass"],
        api,
        base_url="http://orch:8080/",
        holder="ada",
        host_id="host-a",
        model=None,
        ceiling_s=None,
        heartbeat_interval_s=60,
        popen=_popen_factory(proc),
        stderr=lines.append,
    )

    assert code == 7
    assert api.released
    assert proc.env is not None
    assert proc.env["ORCHESTRATOR_BASE_URL"] == "http://orch:8080/lease/lease-token/v1"
    assert proc.env["OPENAI_BASE_URL"] == "http://orch:8080/lease/lease-token/v1"
    assert proc.env["LLM_HOME_LAB_NODE_LEASE"] == "lease-token"
    assert proc.env["LLM_HOME_LAB_LEASE_HEADER"] == LEASE_HEADER_NAME
    assert proc.env["LLM_HOME_LAB_NODE_ID"] == "host-a"
    assert any(line.startswith("llm-home-lab-run: reserved host-a holder=ada") for line in lines)
    assert "llm-home-lab-run: released host-a" in lines


def test_a_refused_reservation_does_not_start_the_command():
    api = _FakeApi(refuse="no node is free\nnodes:\n- host-a status=online holder=bea until later")
    started = False

    def popen(command, env=None):
        nonlocal started
        started = True
        return _Proc()

    lines: list[str] = []
    code = run_leased(
        ["true"],
        api,
        base_url="http://orch",
        holder="ada",
        host_id=None,
        model="gemma",
        ceiling_s=600,
        popen=popen,
        stderr=lines.append,
    )

    assert code == EXIT_REFUSED
    assert not started
    assert not api.released
    assert any("refused:" in line and "holder=bea" in line for line in lines)
    assert api.reserve_kwargs == {
        "holder": "ada",
        "host_id": None,
        "model": "gemma",
        "ceiling_s": 600,
        "allow_empty_routing": False,
        "vacate": False,
    }


def test_an_unreachable_orchestrator_exits_without_starting_the_command():
    api = _FakeApi(unreachable=True)
    code = run_leased(
        ["true"],
        api,
        base_url="http://orch",
        holder="ada",
        host_id=None,
        model=None,
        ceiling_s=None,
        popen=lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("started")),
        stderr=lambda line: None,
    )
    assert code == EXIT_UNREACHABLE


def test_a_lost_lease_stops_the_command_and_still_releases():
    api = _FakeApi()
    proc = _Proc(block=True)
    lines: list[str] = []
    code = run_leased(
        ["sleep"],
        api,
        base_url="http://orch",
        holder="ada",
        host_id=None,
        model=None,
        ceiling_s=None,
        heartbeat_interval_s=0.01,
        popen=_popen_factory(proc),
        stderr=lines.append,
    )
    assert code == EXIT_LOST
    assert proc.terminated
    assert api.released
    assert any("lease ended:" in line for line in lines)


def test_interrupt_releases_the_lease_and_returns_the_child_code():
    api = _FakeApi()
    api.heartbeat = lambda token: None  # type: ignore[method-assign]
    proc = _Proc(interrupt=True)
    code = run_leased(
        ["sleep"],
        api,
        base_url="http://orch",
        holder="ada",
        host_id=None,
        model=None,
        ceiling_s=None,
        heartbeat_interval_s=60,
        popen=_popen_factory(proc),
        stderr=lambda line: None,
    )
    assert code == 130
    assert api.released
    assert proc.signals


def test_a_failing_command_still_releases():
    api = _FakeApi()
    api.heartbeat = lambda token: None  # type: ignore[method-assign]
    code = run_leased(
        ["false"],
        api,
        base_url="http://orch",
        holder="ada",
        host_id=None,
        model=None,
        ceiling_s=None,
        popen=_popen_factory(_Proc(code=1)),
        stderr=lambda line: None,
    )
    assert code == 1
    assert api.released


def test_the_http_client_sends_the_lease_header_and_surfaces_refusal():
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["header"] = request.headers.get(LEASE_HEADER_NAME)
        if request.method == "POST" and request.url.path == "/v1/node-leases":
            return httpx.Response(
                409,
                json={
                    "error": {
                        "message": "no node is free\nnodes:\n- host-a holder=cy",
                        "code": "lease_refused",
                    }
                },
            )
        return httpx.Response(200, json={})

    api = OrchestratorLeaseApi(
        "http://orchestrator/v1", "test-key", transport=httpx.MockTransport(handler)
    )
    try:
        api.reserve(holder="ada", host_id="host-a", model=None, ceiling_s=None)
        raise AssertionError("expected refusal")
    except ReservationRefused as exc:
        assert "holder=cy" in str(exc)
    assert seen["path"] == "/v1/node-leases"
    api.close()

    def lost(request: httpx.Request) -> httpx.Response:
        assert request.headers[LEASE_HEADER_NAME] == "tok"
        return httpx.Response(
            409, json={"error": {"message": "lease has ended", "code": "lease_ended"}}
        )

    api = OrchestratorLeaseApi("http://orchestrator", None, transport=httpx.MockTransport(lost))
    try:
        api.heartbeat("tok")
        raise AssertionError("expected lease lost")
    except LeaseLost as exc:
        assert "ended" in str(exc)
    api.close()


def test_a_connection_error_is_unreachable():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    api = OrchestratorLeaseApi("http://orchestrator", None, transport=httpx.MockTransport(handler))
    try:
        api.reserve(holder="ada", host_id=None, model=None, ceiling_s=None)
        raise AssertionError("expected unreachable")
    except OrchestratorUnreachable as exc:
        assert "refused" in str(exc)
    api.close()


@pytest.mark.parametrize("status", [-2, -15, -9, 0, 7])
def test_child_wait_status_is_converted_to_shell_status(status):
    api = _FakeApi()
    proc = _Proc(code=status)
    code = run_leased(
        ["command"],
        api,
        base_url="http://orch",
        holder="ada",
        host_id=None,
        model=None,
        ceiling_s=None,
        popen=_popen_factory(proc),
        stderr=lambda line: None,
    )
    assert code == (128 + abs(status) if status < 0 else status)
    assert api.released


def test_interrupt_timeout_kills_child_and_normalizes_kill_status():
    class SlowInterruptProc(_Proc):
        def wait(self, timeout=None):
            if timeout is not None:
                raise subprocess.TimeoutExpired("command", timeout)
            return super().wait(timeout)

    api = _FakeApi()
    proc = SlowInterruptProc(interrupt=True)
    code = run_leased(
        ["command"],
        api,
        base_url="http://orch",
        holder="ada",
        host_id=None,
        model=None,
        ceiling_s=None,
        popen=_popen_factory(proc),
        stderr=lambda line: None,
    )
    assert proc.code == -9
    assert code == 137
    assert api.released


class _ScriptedApi(_FakeApi):
    """Refuses with each scripted refusal in turn, then grants."""

    def __init__(self, refusals: list[ReservationRefused]) -> None:
        super().__init__()
        self.refusals = list(refusals)

    def reserve(self, **kwargs: object) -> Mapping[str, object]:
        if self.refusals:
            self.reserve_calls += 1
            raise self.refusals.pop(0)
        return super().reserve(**kwargs)


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    def monotonic(self) -> float:
        return self.now


def _held(roster: str = "nodes:\n- host-a status=online holder=ada") -> ReservationRefused:
    return ReservationRefused(
        f"host-a is already reserved by ada\n{roster}", reason="held", waitable=True
    )


def _run(api, clock: _Clock, lines: list[str], *, wait_s: float, **extra):
    return run_leased(
        ["true"],
        api,
        base_url="http://orch",
        holder="ada",
        host_id="host-a",
        model=None,
        ceiling_s=None,
        wait_s=wait_s,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
        popen=_popen_factory(_Proc()),
        heartbeat_interval_s=3600,
        stderr=lines.append,
        **extra,
    )


def test_wait_retries_a_held_node_every_5_seconds_and_prints_once_per_change():
    def roster(status: str, until: str) -> str:
        return f"nodes:\n- host-a status={status} holder=ada until {until} ceiling later"

    api = _ScriptedApi(
        [
            _held(roster("online", "10:03")),
            _held(roster("online", "10:04")),
            _held(roster("offline", "10:05")),
        ]
    )
    clock = _Clock()
    lines: list[str] = []

    code = _run(api, clock, lines, wait_s=60)

    assert code == 0
    assert clock.sleeps == [5.0, 5.0, 5.0]
    waiting = [line for line in lines if "waiting (held)" in line]
    assert len(lines) == len(waiting) + 1 + 1  # two changes, then "reserved" and "released"
    assert len(waiting) == 2
    assert "host-a status=offline holder=ada" in waiting[1]


def test_wait_gives_up_at_the_deadline_with_the_last_refusal():
    api = _ScriptedApi([_held() for _ in range(10)])
    clock = _Clock()
    lines: list[str] = []

    code = _run(api, clock, lines, wait_s=12)

    assert code == EXIT_REFUSED
    assert clock.sleeps == [5.0, 5.0, 2.0]
    assert any(
        "refused: gave up after waiting 12s" in line and "reserved by ada" in line for line in lines
    )


def test_wait_never_retries_a_refusal_that_is_not_waitable_or_has_no_reason():
    for refusal in (
        ReservationRefused("below the minimum", reason="routing_minimum", waitable=False),
        ReservationRefused("older gateway refusal"),
    ):
        api = _ScriptedApi([refusal, _held()])
        clock = _Clock()

        code = _run(api, clock, [], wait_s=60)

        assert code == EXIT_REFUSED
        assert api.reserve_calls == 1
        assert clock.sleeps == []


def test_without_wait_a_waitable_refusal_exits_at_once():
    api = _ScriptedApi([_held()])
    clock = _Clock()

    lines: list[str] = []

    code = _run(api, clock, lines, wait_s=0)

    assert code == EXIT_REFUSED
    assert clock.sleeps == []
    assert not any("gave up" in line for line in lines)


def test_interrupt_while_waiting_stops_with_nothing_reserved():
    api = _ScriptedApi([_held()])
    clock = _Clock()
    lines: list[str] = []

    def interrupted(seconds: float) -> None:
        raise KeyboardInterrupt

    clock.sleep = interrupted  # type: ignore[method-assign]
    code = _run(api, clock, lines, wait_s=60)

    assert code == 130
    assert not api.released
    assert any("nothing reserved" in line for line in lines)


def test_allow_empty_routing_reaches_the_reservation_call():
    api = _FakeApi()

    _run(api, _Clock(), [], wait_s=0, allow_empty_routing=True)

    assert api.reserve_kwargs is not None
    assert api.reserve_kwargs["allow_empty_routing"] is True


def test_the_http_client_reads_reason_and_waitable_and_sends_the_flag():
    bodies: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        error: dict[str, object] = {"message": "m", "code": "lease_refused"}
        if len(bodies) == 1:
            error.update(reason="held", waitable=True)
        return httpx.Response(409, json={"error": error})

    api = OrchestratorLeaseApi("http://orchestrator", None, transport=httpx.MockTransport(handler))
    verdicts = []
    for flag in (True, False):
        try:
            api.reserve(
                holder="ada", host_id="host-a", model=None, ceiling_s=None, allow_empty_routing=flag
            )
        except ReservationRefused as exc:
            verdicts.append((exc.reason, exc.waitable))
    api.close()

    assert verdicts == [("held", True), (None, False)]
    assert bodies[0]["allow_empty_routing"] is True
    assert "allow_empty_routing" not in bodies[1]


class _InterruptingApi(_FakeApi):
    def reserve(self, **kwargs: object) -> Mapping[str, object]:
        raise KeyboardInterrupt


def test_interrupt_during_the_reservation_request_does_not_claim_nothing_was_reserved():
    lines: list[str] = []

    code = _run(_InterruptingApi(), _Clock(), lines, wait_s=60)

    assert code == 130
    assert any("lease expires" in line for line in lines)
    assert not any("nothing reserved" in line for line in lines)


def test_interrupt_while_a_node_switch_is_pending_releases_the_lease():
    class _Switching(_FakeApi):
        def reserve(self, **kwargs: object) -> Mapping[str, object]:
            return {**super().reserve(**kwargs), "ready": False, "state": "switching"}

        def heartbeat(self, token: str) -> None:
            raise KeyboardInterrupt

    api = _Switching()
    clock = _Clock()

    code = _run(api, clock, [], wait_s=0)

    assert code == 130
    assert api.released
