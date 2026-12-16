"""One automatic switch of a client node, as a process with explicit steps (ADR 0022)."""

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Protocol

from llm_home_lab.backends.base import BackendError, BackendResponseError, ChatBackend
from llm_home_lab.backends.client import ClientStatusSnapshot
from llm_home_lab.chat.models import ChatCompletionRequest, Message
from llm_home_lab.fleet.client_nodes import AutomaticSwitch, ClientNodeState
from llm_home_lab.fleet.node_control import NodeReleaseOutcome
from llm_home_lab.fleet.node_state import NodeState
from llm_home_lab.fleet.ports import ModelSwitcher
from llm_home_lab.placement.events import ModelSwitched
from llm_home_lab.placement.switch_rules import SwitchRefusal
from llm_home_lab.registry.models import HostInfo

if TYPE_CHECKING:
    from llm_home_lab.placement.model_placement import ModelPlacement

# Switch failures are logged beside the other node health warnings.
logger = logging.getLogger("llm_home_lab.health")


class SwitchingBackend(ChatBackend, ModelSwitcher, Protocol):
    """A node's chat backend that can also switch its model, as a switch needs both."""


class ClientSwitchProcess:
    """Moves one client node onto ``operation.entry`` for the gateway, then gives it back.

    The steps run in order, inside the node's drain plus load budget:

    1. claim: read the node again and, when the switch rules still allow it, ask the node to
       switch under the gateway's holder;
    2. wait until the node is ready on the target model;
    3. check that the model answers a plain chat, once per catalog revision;

    then, with no time limit, 4. hold the node while its model is used, renewing the holder.

    Whatever ends the process (the hold ending, a step giving up, a failure or a cancel), the
    compensation gives the node back: it releases the gateway's holder when the gateway may
    hold the node, and clears the node's switch, unless a newer switch has taken them over.
    """

    def __init__(
        self,
        placement: "ModelPlacement",
        host: HostInfo,
        state: ClientNodeState,
        backend: SwitchingBackend,
        operation: AutomaticSwitch,
        drain_s: int,
        load_s: int,
        *,
        reuse_holder: bool,
    ) -> None:
        self._placement = placement
        self._host = host
        self._state = state
        self._backend = backend
        self._operation = operation
        self._drain_s = drain_s
        self._load_s = load_s
        self._reuse_holder = reuse_holder
        self._holder = placement.client_nodes.automatic_holder
        self._poll_s = min(1.0, max(0.05, placement.settings.poll_interval_s))
        # A takeover starts with the holder already held.
        self._claimed = reuse_holder
        # From the switch request until its outcome is known the node may hold the
        # reservation, so a cancellation (gateway shutdown) must still settle it when the
        # node is given back.
        self._claim_unsettled = False
        # A lost switch reply left the node unread, so the give-back reads it again.
        self._needs_refresh = False
        self._ttl_s = 1
        # The switch rule the node failed when the claim step read it again, if it did.
        self.refusal: SwitchRefusal | None = None

    async def run(self) -> None:
        try:
            async with asyncio.timeout(self._drain_s + self._load_s):
                if not await self._claim():
                    return
                status = await self._wait_until_ready()
                if status is None:
                    return
                renew_at = time.monotonic() + self._ttl_s / 2
                if not await self._answers_plain_chat(status):
                    return
                self._operation.last_used = time.monotonic()
                self._operation.ready = True
                entry = self._operation.entry
                self._placement.events.publish(
                    ModelSwitched(node_id=self._host.host_id, engine=entry.engine, model=entry.id)
                )
            await self._hold(renew_at)
        except (BackendError, TimeoutError) as exc:
            logger.warning("automatic model switch on %s failed: %s", self._host.host_id, exc)
        finally:
            await self._give_back()

    def _is_same_client(self) -> bool:
        return self._placement.reader.is_same_client(self._host, self._state)

    def _on_target(self, status: ClientStatusSnapshot) -> bool:
        entry = self._operation.entry
        return (status.active_engine, status.active_model) == (entry.engine, entry.id)

    async def _claim(self) -> bool:
        """Read the node again and send the switch request; ``False`` when the switch no longer
        applies: a new registration, a target the node no longer offers, a node already on the
        target, or a switch rule the node now fails. Also ``False`` when the reply was lost and
        the status read shows the node did not take the switch, or cannot be read."""
        placement = self._placement
        host, state, entry = self._host, self._state, self._operation.entry
        async with state.status_lock:
            await placement.reader.read(host, state)
            if not self._is_same_client():
                return False
            current = placement.registry.get(host.host_id)
            target = placement.client_nodes.auto_target(current, entry.id)
            if target is None or target[0].engine != entry.engine:
                return False
            if state.status is not None and self._on_target(state.status):
                return False
            self.refusal = placement.switch_refusal(
                current, state, entry, reuse_holder=self._reuse_holder
            )
            if self.refusal is not None:
                return False
            assert state.capabilities is not None
            self._ttl_s = max(1, state.capabilities.policy.default_holder_ttl_s)
            state.changed_at = time.monotonic()
            self._claim_unsettled = True
            try:
                outcome = await placement.node_control.switch(
                    host.host_id,
                    state,
                    engine=entry.engine,
                    model=entry.id,
                    holder=self._holder,
                    ttl_s=self._ttl_s,
                    drain_timeout_s=self._drain_s,
                    warmup_timeout_s=self._load_s,
                )
            except BackendError:
                self._claim_unsettled = False  # A definite failure: the node did not act.
                raise
            self._claim_unsettled = False
            if outcome.verdict == "unknown":
                self._needs_refresh = True
                logger.warning(
                    "automatic switch reply lost on %s and status unreadable; "
                    "the holder TTL is the last recovery",
                    host.host_id,
                )
                return False
            if outcome.verdict == "not_taken":
                # A holder that is ours without the target model (a chained switch) is
                # released; any other holder is not ours to release.
                assert outcome.status is not None
                self._claimed = outcome.status.holder == self._holder
                logger.warning(
                    "automatic switch reply lost on %s; the node did not take it",
                    host.host_id,
                )
                return False
            self._claimed = True
        return True

    async def _wait_until_ready(self) -> ClientStatusSnapshot | None:
        """Follow the node until it is ready on the target model; ``None`` once the node stops
        being this switch's: a new registration, another holder, or an error state."""
        while self._is_same_client():
            await self._placement.reader.sync(self._placement.registry.get(self._host.host_id))
            status = self._state.status
            if status is not None:
                if status.holder != self._holder or status.state == NodeState.ERROR:
                    return None
                if status.ready and self._on_target(status):
                    return status
            await asyncio.sleep(self._poll_s)
        return None

    async def _answers_plain_chat(self, status: ClientStatusSnapshot) -> bool:
        """Whether the model answers a one-token plain chat, as last found for this catalog
        revision. A validation refusal (400 or 422) is remembered as ``False`` and raised."""
        entry = self._operation.entry
        check_key = (status.catalog_revision, entry.engine, entry.id)
        if check_key not in self._state.plain_chat:
            try:
                async with asyncio.timeout(self._ttl_s / 2):
                    await self._backend.complete(
                        ChatCompletionRequest(
                            model=entry.id,
                            messages=[Message(role="user", content="Hello")],
                            max_tokens=1,
                        )
                    )
            except BackendResponseError as exc:
                if exc.status_code in (400, 422):
                    self._state.plain_chat[check_key] = False
                raise
            self._state.plain_chat[check_key] = True
        return self._state.plain_chat[check_key]

    async def _hold(self, renew_at: float) -> None:
        """Keep the node on the model until the switch may end or the gateway loses the holder,
        renewing the holder every half of its time to live."""
        placement = self._placement
        host, state, entry = self._host, self._state, self._operation.entry
        while self._is_same_client():
            now = time.monotonic()
            status = state.status
            if status is not None and status.holder != self._holder:
                break
            if placement.switch_may_end(host, state, self._operation, now):
                break
            if now >= renew_at and status is not None and status.ready:
                async with state.status_lock:
                    status = state.status
                    if (
                        status is None
                        or not status.ready
                        or status.holder != self._holder
                        or not self._on_target(status)
                    ):
                        break
                    renewal = await placement.node_control.switch(
                        host.host_id,
                        state,
                        engine=entry.engine,
                        model=entry.id,
                        holder=self._holder,
                        ttl_s=self._ttl_s,
                        expires_before=status.holder_expires_at,
                    )
                    if renewal.status is not None and renewal.status.holder != self._holder:
                        self._claimed = False
                        logger.warning(
                            "automatic renewal reply lost on %s; the holder is no longer ours",
                            host.host_id,
                        )
                        break
                    if renewal.verdict != "taken":
                        # Not shown to have landed: leave the renewal due, so the next pass
                        # sends a new one after reading again.
                        logger.warning(
                            "automatic renewal reply lost on %s; renewal %s",
                            host.host_id,
                            "not confirmed" if renewal.verdict == "unknown" else "not taken",
                        )
                        await asyncio.sleep(min(self._poll_s, self._ttl_s / 4))
                        continue
                renew_at = time.monotonic() + self._ttl_s / 2
            await asyncio.sleep(min(self._poll_s, self._ttl_s / 4))
            if self._is_same_client():
                await placement.reader.sync(placement.registry.get(host.host_id))

    async def _give_back(self) -> None:
        """The compensation: release the gateway's holder and clear the node's switch."""
        placement = self._placement
        host, state = self._host, self._state
        self._operation.ready = False
        if state.automatic is not self._operation:  # A newer switch owns the holder now.
            return
        try:
            async with state.status_lock:
                if self._claim_unsettled:
                    seen = await placement.node_control.read_status(host.host_id)
                    if seen is None:
                        logger.warning(
                            "automatic switch on %s ended with the node unread; "
                            "the holder TTL is the last recovery",
                            host.host_id,
                        )
                    else:
                        state.record_status(seen)
                        self._claimed = self._claimed or seen.holder == self._holder
                if self._claimed:
                    if placement.reader.is_enabled(host.host_id):
                        released = await placement.node_control.release_holder(
                            host.host_id, state, self._holder, force=False
                        )
                    else:
                        released = NodeReleaseOutcome("skipped", "node is disabled")
                    if released.outcome != "released":
                        logger.warning(
                            "automatic holder release on %s %s: %s",
                            host.host_id,
                            released.outcome,
                            released.detail,
                        )
                if (
                    self._claimed or self._claim_unsettled or self._needs_refresh
                ) and self._is_same_client():
                    await placement.reader.read(placement.registry.get(host.host_id), state)
        finally:
            state.automatic = None
