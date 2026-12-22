from collections import deque
from collections.abc import Callable, Collection
from datetime import datetime

from llm_home_lab.fleet.changes import ChangeSignal
from llm_home_lab.fleet.fleet import Fleet
from llm_home_lab.scheduling.models import QueueEntry

DEFAULT_MAX_QUEUE_DEPTH = 256


class QueueFullError(Exception):
    """The queue already holds its maximum number of waiting requests."""

    def __init__(self, max_depth: int) -> None:
        super().__init__(f"the request queue is full ({max_depth} requests waiting); retry later")
        self.max_depth = max_depth


def _has_free_capacity(
    registry: Fleet,
    available_host_ids: Collection[str] | None = None,
    model: str | None = None,
) -> bool:
    return any(
        host.has_free_slot(model)
        and (available_host_ids is None or host.host_id in available_host_ids)
        for host in registry.hosts()
    )


class SchedulingQueue:
    def __init__(self, max_depth: int = DEFAULT_MAX_QUEUE_DEPTH) -> None:
        if max_depth < 1:
            raise ValueError("max_depth must be at least 1")
        self._max_depth = max_depth
        self._eligibility: dict[str, Callable[[], Collection[str]]] = {}
        self._entry_models: dict[str, str] = {}
        self._tiers: dict[int, dict[str, deque[QueueEntry]]] = {}
        self._rotations: dict[int, deque[str]] = {}
        # Wakes the waiting requests whenever one leaves the queue, which may put another at
        # the head of its turn.
        self.changes = ChangeSignal()

    def enqueue(
        self,
        request_id: str,
        session_id: str,
        priority: int,
        at: datetime,
        eligible_host_ids: Callable[[], Collection[str]] | None = None,
        model: str | None = None,
    ) -> None:
        if self.depth() >= self._max_depth:
            raise QueueFullError(self._max_depth)
        if eligible_host_ids is not None:
            self._eligibility[request_id] = eligible_host_ids
        if model is not None:
            self._entry_models[request_id] = model
        tier = self._tiers.setdefault(priority, {})
        if session_id not in tier:
            tier[session_id] = deque()
            self._rotations.setdefault(priority, deque()).append(session_id)
        tier[session_id].append(
            QueueEntry(
                request_id=request_id,
                session_id=session_id,
                priority=priority,
                at=at,
            )
        )

    def depth(self) -> int:
        return sum(
            len(session_queue) for tier in self._tiers.values() for session_queue in tier.values()
        )

    def has_waiters_for(self, models: Collection[str]) -> bool:
        return any(model in models for model in self._entry_models.values())

    def waiting_for(self, models: Collection[str]) -> list[QueueEntry]:
        wanted = set(models)
        if not wanted:
            return []
        matched: list[QueueEntry] = []
        for tier in self._tiers.values():
            for session_queue in tier.values():
                for entry in session_queue:
                    if self._entry_models.get(entry.request_id) in wanted:
                        matched.append(entry)
        return matched

    def cancel(self, request_id: str, session_id: str, priority: int) -> None:
        self._eligibility.pop(request_id, None)
        self._entry_models.pop(request_id, None)
        tier = self._tiers.get(priority)
        if tier is None or session_id not in tier:
            return

        session_queue = tier[session_id]
        remaining = deque(entry for entry in session_queue if entry.request_id != request_id)
        if len(remaining) == len(session_queue):
            return

        self.changes.notify()
        if remaining:
            tier[session_id] = remaining
            return

        del tier[session_id]
        rotation = self._rotations.get(priority)
        if rotation is not None and session_id in rotation:
            rotation.remove(session_id)

    def dispatch(
        self,
        registry: Fleet,
        at: datetime,
        available_host_ids: Collection[str] | None = None,
        request_id: str | None = None,
        model: str | None = None,
    ) -> str | None:
        if not _has_free_capacity(registry, available_host_ids, model=model):
            return None

        for priority in sorted(self._tiers):
            rotation = self._rotations[priority]
            if not rotation:
                continue

            tier = self._tiers[priority]
            for session_id in list(rotation):
                session_queue = tier[session_id]
                entry = session_queue[0]
                eligibility = self._eligibility.get(entry.request_id)
                allowed = eligibility() if eligibility is not None else available_host_ids
                entry_model = self._entry_models.get(entry.request_id, model)
                if not _has_free_capacity(registry, allowed, model=entry_model):
                    continue
                if request_id is not None and entry.request_id != request_id:
                    return None
                session_queue.popleft()
                self._eligibility.pop(entry.request_id, None)
                self._entry_models.pop(entry.request_id, None)
                rotation.remove(session_id)
                if session_queue:
                    rotation.append(session_id)
                else:
                    del tier[session_id]
                self.changes.notify()
                return entry.request_id

        return None
