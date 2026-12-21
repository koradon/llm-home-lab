from collections.abc import Sequence
from dataclasses import dataclass


@dataclass(frozen=True)
class ModelRef:
    """A catalog model's id and the aliases a chat may also name it by."""

    id: str
    aliases: tuple[str, ...] = ()

    @property
    def names(self) -> frozenset[str]:
        return frozenset((self.id, *self.aliases))

    def matches(self, name: str) -> bool:
        return name == self.id or name in self.aliases


def position_of(refs: Sequence[ModelRef], name: str) -> int | None:
    """Where in ``refs`` the model a name refers to sits. A model whose id is the name wins over
    one that only has the name as an alias, wherever each sits."""
    for index, ref in enumerate(refs):
        if ref.id == name:
            return index
    for index, ref in enumerate(refs):
        if name in ref.aliases:
            return index
    return None
