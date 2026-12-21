from llm_home_lab.open_enum import OpenStrEnum


class RouterModelStatus(OpenStrEnum):
    """A router model's status on its llama-server node, as the router's model list reports it."""

    LOADED = "loaded"
    LOADING = "loading"
    SLEEPING = "sleeping"
    UNLOADED = "unloaded"
    FAILED = "failed"

    @property
    def is_servable(self) -> bool:
        """The model can take a chat now: it is loaded, or asleep and woken by the chat."""
        return self in _SERVABLE


_SERVABLE = frozenset({RouterModelStatus.LOADED, RouterModelStatus.SLEEPING})
