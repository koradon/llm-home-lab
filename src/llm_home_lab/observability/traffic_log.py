"""Which chats run on which node now, and which ended lately: who sent them and for what."""

from collections import Counter, deque
from dataclasses import dataclass
from datetime import datetime, timedelta

TRAFFIC_WINDOW = timedelta(minutes=10)
# Bounds the memory a burst of very short chats can take; the oldest ended chats go first.
MAX_ENDED_CHATS = 10_000


@dataclass(frozen=True, slots=True)
class TrafficEntry:
    """One send of a chat to a node."""

    node: str
    # A number for display, the lowest one free on the node when the chat was sent. It is not
    # the backend's own slot number.
    slot: int
    model: str
    client: str
    # What the sender declared, or None. Display only: nothing checks it.
    origin: str | None
    task: str | None
    started_at: datetime
    ended_at: datetime | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "node": self.node,
            "slot": self.slot,
            "model": self.model,
            "client": self.client,
            "origin": self.origin,
            "task": self.task,
            "started_at": self.started_at.isoformat(),
            "ended_at": None if self.ended_at is None else self.ended_at.isoformat(),
        }


class TrafficLog:
    def __init__(self, *, max_ended: int = MAX_ENDED_CHATS) -> None:
        self._active: dict[str, TrafficEntry] = {}
        self._ended: deque[TrafficEntry] = deque(maxlen=max_ended)

    def chat_sent(
        self,
        send_id: str,
        *,
        at: datetime,
        node: str,
        model: str,
        client: str,
        origin: str | None,
        task: str | None,
    ) -> None:
        taken = {entry.slot for entry in self._active.values() if entry.node == node}
        slot = next(number for number in range(1, len(taken) + 2) if number not in taken)
        self._active[send_id] = TrafficEntry(
            node=node,
            slot=slot,
            model=model,
            client=client,
            origin=origin,
            task=task,
            started_at=at,
        )

    def send_ended(self, send_id: str, *, at: datetime) -> None:
        entry = self._active.pop(send_id, None)
        if entry is None:
            return
        self._ended.append(
            TrafficEntry(
                node=entry.node,
                slot=entry.slot,
                model=entry.model,
                client=entry.client,
                origin=entry.origin,
                task=entry.task,
                started_at=entry.started_at,
                ended_at=at,
            )
        )
        self._forget_before(at - TRAFFIC_WINDOW)

    def _forget_before(self, cutoff: datetime) -> None:
        while self._ended and (self._ended[0].ended_at or cutoff) < cutoff:
            self._ended.popleft()

    def active(self) -> list[TrafficEntry]:
        """The chats running now, oldest first."""
        return sorted(self._active.values(), key=lambda entry: entry.started_at)

    def ended(self, *, since: datetime) -> list[TrafficEntry]:
        return [entry for entry in self._ended if entry.ended_at and entry.ended_at >= since]

    def in_flight_by_origin(self, node: str) -> list[dict[str, object]]:
        counts = Counter(
            (entry.client, entry.origin, entry.model)
            for entry in self._active.values()
            if entry.node == node
        )
        return [
            {"client": client, "origin": origin, "model": model, "in_flight": count}
            for (client, origin, model), count in counts.items()
        ]

    def summary(self, *, at: datetime) -> list[dict[str, object]]:
        """One row per client, origin and model seen in the window, the busiest first."""
        running: dict[tuple[str, str | None, str], list[TrafficEntry]] = {}
        for entry in self._active.values():
            running.setdefault((entry.client, entry.origin, entry.model), []).append(entry)
        ended = Counter(
            (entry.client, entry.origin, entry.model)
            for entry in self.ended(since=at - TRAFFIC_WINDOW)
        )
        rows: list[dict[str, object]] = []
        for key in sorted(
            running.keys() | ended.keys(),
            key=lambda key: (-len(running.get(key, ())), -ended[key], key[0], key[1] or "", key[2]),
        ):
            client, origin, model = key
            chats = running.get(key, [])
            oldest = min((entry.started_at for entry in chats), default=None)
            rows.append(
                {
                    "client": client,
                    "origin": origin,
                    "model": model,
                    "in_flight": len(chats),
                    "ended": ended[key],
                    "oldest_s": (
                        None if oldest is None else round((at - oldest).total_seconds(), 1)
                    ),
                }
            )
        return rows
