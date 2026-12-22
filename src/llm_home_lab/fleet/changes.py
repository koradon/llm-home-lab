"""A signal that wakes the coroutines waiting for the next change of some state."""

import asyncio
from collections.abc import Iterable


def _wake(waiter: asyncio.Future[None]) -> None:
    if not waiter.done():
        waiter.set_result(None)


class ChangeSignal:
    """Wakes everyone waiting at the time of a change; nobody waiting means nothing is kept.

    A waiter therefore reads the state it waits on after it wakes, never before: a change
    between its read and its wait would otherwise go unseen.
    """

    def __init__(self) -> None:
        self._waiters: set[asyncio.Future[None]] = set()

    def notify(self) -> None:
        waiters, self._waiters = self._waiters, set()
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        for waiter in waiters:
            loop = waiter.get_loop()
            if loop is running:
                _wake(waiter)
            elif not loop.is_closed():
                # A test may change the fleet from its own thread while the app's loop waits;
                # a future may only be completed on the thread of its loop.
                loop.call_soon_threadsafe(_wake, waiter)


async def wait_for_change(signals: Iterable[ChangeSignal], timeout: float) -> None:
    """Return at the next change any of ``signals`` reports, or after ``timeout`` seconds."""
    waiter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    watched = list(signals)
    for signal in watched:
        signal._waiters.add(waiter)
    try:
        await asyncio.wait([waiter], timeout=timeout)
    finally:
        for signal in watched:
            signal._waiters.discard(waiter)
        waiter.cancel()
