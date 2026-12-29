from datetime import datetime, timedelta

# Long enough to look back at a run that just finished, short enough that models nobody uses do
# not fill the dashboard for the rest of the session.
IDLE_AFTER = timedelta(minutes=15)


class ModelActivity:
    """When each node's models last did something, as seen by this dashboard session.

    A model is active when it has chats in flight, when its completion count grows and when its
    state changes. The first sighting counts too: the dashboard cannot know what happened before
    it started, so every model gets one full idle period before it is cleared away.
    """

    def __init__(self, idle_after: timedelta = IDLE_AFTER) -> None:
        self._idle_after = idle_after
        self._last_active_at: dict[tuple[str, str], datetime] = {}
        self._states: dict[tuple[str, str], str | None] = {}

    def observe(
        self, host_id: str, model_id: str, *, state: str | None, has_traffic: bool, at: datetime
    ) -> None:
        key = (host_id, model_id)
        if has_traffic or key not in self._last_active_at or self._states[key] != state:
            self._last_active_at[key] = at
        self._states[key] = state

    def is_idle(self, host_id: str, model_id: str, at: datetime) -> bool:
        last_active_at = self._last_active_at.get((host_id, model_id))
        return last_active_at is not None and at - last_active_at >= self._idle_after

    def keep_hosts(self, host_ids: set[str]) -> None:
        """Forget the models of nodes that are no longer registered."""
        for key in [key for key in self._last_active_at if key[0] not in host_ids]:
            del self._last_active_at[key]
            del self._states[key]
