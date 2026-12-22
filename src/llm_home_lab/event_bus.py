"""The gateway's in-process event bus: a context publishes what happened, and the contexts that
record it subscribe (ADR 0035)."""

from collections import defaultdict
from collections.abc import Callable
from typing import Any, TypeVar

E = TypeVar("E")


class EventBus:
    """Hands each published event to the handlers subscribed to its exact type.

    Delivery is synchronous: every handler has run when ``publish`` returns, in the order the
    handlers subscribed, so what a subscriber records is already there when the publisher's
    next line runs. A handler's exception reaches the publisher, as a direct call would.
    """

    def __init__(self) -> None:
        self._handlers: dict[type, list[Callable[[Any], None]]] = defaultdict(list)

    def subscribe(self, event_type: type[E], handler: Callable[[E], None]) -> None:
        self._handlers[event_type].append(handler)

    def publish(self, event: object) -> None:
        for handler in self._handlers.get(type(event), ()):
            handler(event)
