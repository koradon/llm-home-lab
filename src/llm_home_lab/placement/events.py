"""What Model Placement publishes about the models it places."""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class ModelSwitched:
    """An automatic switch has a client node ready on its target model, which answered a
    plain chat."""

    node_id: str
    engine: str
    model: str
