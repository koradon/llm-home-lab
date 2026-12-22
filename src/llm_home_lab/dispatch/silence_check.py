"""Notice in seconds that a client node lost a chat that has produced no output (ADR 0014).

The read limit alone waits up to 1800 s for a node that restarted and forgot the chat. While a
chat has shown the caller nothing, the gateway therefore asks the node every few seconds
whether it still holds that chat, using the ``/v1/node/status`` reply the health poll already
reads. A node that keeps reporting the chat is never cut off: a long prompt read still waits
for the read limit.
"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from llm_home_lab.backends.base import BackendDeliveryUncertainError
from llm_home_lab.backends.client import ClientStatusSnapshot, NodeAuthenticationError

# Named for the module it came from: the gateway's log setup sends the "llm_home_lab.api" logger
# tree to its own handler, so these lines keep where they go and their level.
logger = logging.getLogger("llm_home_lab.api.silence_check")

CHECK_INTERVAL_S = 5.0
# A status read that outlasts this is a miss, so a dead node costs 5 s per read, not a full
# health timeout.
READ_TIMEOUT_S = 5.0
MISSES_TO_LOSE = 3


class NodeChatBook:
    """The chats this gateway has sent to each node, with the time each was sent.

    Another gateway's chats and a lease holder's direct chats also raise a node's
    ``lab_in_flight``, but only this book says how many chats are ours. It never counts a chat
    twice: ``enter`` returns the one function that removes it.
    """

    def __init__(self, clock: Callable[[], float]) -> None:
        self._clock = clock
        self._sent: dict[str, dict[int, float]] = defaultdict(dict)
        self._next = 0

    def enter(self, node_id: str) -> Callable[[], None]:
        self._next += 1
        key = self._next
        self._sent[node_id][key] = self._clock()

        def leave() -> None:
            self._sent[node_id].pop(key, None)

        return leave

    def sent_by(self, node_id: str, cutoff: float) -> int:
        """Chats sent to the node at or before ``cutoff``: the ones its status must show."""
        return sum(1 for sent_at in self._sent[node_id].values() if sent_at <= cutoff)


class StatusReadSkipped(Exception):
    """The node cannot be asked right now: removed, replaced, disabled or without an address.

    No read was made, so it says nothing about the chat: it is neither a miss nor a reset.
    """


@dataclass
class SilenceCheck:
    """How one chat is checked: the node's status reader and the time sources.

    ``read_status`` returns ``None`` for an unreachable node or an unusable reply, raises
    ``NodeAuthenticationError`` for a refusal of the gateway's credentials and
    ``StatusReadSkipped`` when the node cannot be asked.
    """

    node_id: str
    book: NodeChatBook
    read_status: Callable[[], Awaitable[ClientStatusSnapshot | None]]
    clock: Callable[[], float]
    sleep: Callable[[float], Awaitable[None]]
    interval_s: float = CHECK_INTERVAL_S
    read_timeout_s: float = READ_TIMEOUT_S
    misses_to_lose: int = MISSES_TO_LOSE


async def _is_miss(check: SilenceCheck) -> bool | None:
    """True when the node does not show our chats, False when it does, ``None`` to ignore."""
    # A chat sent less than one interval ago may not be in a status the node composed before it
    # arrived, so only chats at least one interval old must show up.
    expected = check.book.sent_by(check.node_id, check.clock() - check.interval_s)
    read = asyncio.ensure_future(check.read_status())
    timeout = asyncio.ensure_future(check.sleep(check.read_timeout_s))
    try:
        await asyncio.wait({read, timeout}, return_when=asyncio.FIRST_COMPLETED)
        if not read.done():
            return True
        try:
            status = read.result()
        except NodeAuthenticationError:
            # The node answered and refused the credentials: that says nothing about the chat.
            return None
        except StatusReadSkipped:
            return None
        except Exception:
            logger.exception("silence check of node=%s could not read its status", check.node_id)
            return True
    finally:
        for task in (read, timeout):
            task.cancel()
        await asyncio.gather(read, timeout, return_exceptions=True)
    if status is None:
        return True
    return status.lab_in_flight < expected


async def watch_for_lost_chat(
    work: Awaitable[Any], check: SilenceCheck, output_seen: asyncio.Event | None = None
) -> Any:
    """Await ``work`` and cancel it when the node stops showing the chat.

    Misses must follow one another: a read that shows the chat starts the count over, and an
    authentication refusal neither adds to it nor clears it. Raises
    ``BackendDeliveryUncertainError`` after ``misses_to_lose`` misses, the same error a lost
    reply raises, so the gateway's second send takes over unchanged. If this coroutine is
    cancelled (the caller left), ``work`` is cancelled and awaited before the cancellation
    continues. ``output_seen`` is set by ``work`` at the first visible output; from then on a
    lost chat is no longer sent again (ADR 0029), so the check stops and only awaits ``work``.
    """
    task = asyncio.ensure_future(work)
    misses = 0
    try:
        while True:
            tick = asyncio.ensure_future(check.sleep(check.interval_s))
            try:
                await asyncio.wait({task, tick}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                tick.cancel()
                await asyncio.gather(tick, return_exceptions=True)
            if task.done():
                return task.result()
            if output_seen is not None and output_seen.is_set():
                return await task
            verdict_task = asyncio.ensure_future(_is_miss(check))
            try:
                await asyncio.wait({task, verdict_task}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                verdict_task.cancel()
                await asyncio.gather(verdict_task, return_exceptions=True)
            if task.done():
                return task.result()
            if output_seen is not None and output_seen.is_set():
                return await task
            verdict = verdict_task.result()
            if verdict is None:
                continue
            misses = misses + 1 if verdict else 0
            if misses >= check.misses_to_lose:
                logger.warning(
                    "node=%s no longer shows this chat after %d status reads in a row",
                    check.node_id,
                    misses,
                )
                raise BackendDeliveryUncertainError(
                    f"{check.node_id} stopped reporting the chat: {misses} status reads in a "
                    "row did not show it"
                )
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
