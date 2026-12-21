from llm_home_lab.open_enum import OpenStrEnum


class NodeState(OpenStrEnum):
    """A client node's lifecycle state, as the node reports it in its status.

    The values are those of the node client contract.
    """

    IDLE = "idle"
    DRAINING = "draining"
    SWITCHING = "switching"
    READY = "ready"
    # The engine is stopped on behalf of a vacate holder (POST /v1/node/vacate).
    VACANT = "vacant"
    RELEASING = "releasing"
    ERROR = "error"

    @property
    def is_in_transition(self) -> bool:
        """The node is moving between models: finishing its chats, switching or reverting."""
        return self in _IN_TRANSITION


_IN_TRANSITION = frozenset({NodeState.DRAINING, NodeState.SWITCHING, NodeState.RELEASING})
