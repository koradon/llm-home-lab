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


def counted_names(
    refs: Sequence[ModelRef], loaded_index: int | None = None
) -> list[tuple[str, ...]]:
    """For each catalog model, the names whose chats count on its row.

    The gateway counts a chat under the name the caller used, which may be an alias. No alias is
    on two rows, so the rows never count such a chat twice: a name that is a model's id is that
    model's, and an alias several models share is the loaded model's, where the node runs the
    chat, or else the first model's that has it.
    """
    ids = {ref.id for ref in refs}
    loaded = refs[loaded_index] if loaded_index is not None else None
    rows: list[tuple[str, ...]] = []
    for index, ref in enumerate(refs):
        names = [ref.id]
        for alias in dict.fromkeys(ref.aliases):
            if alias in ids:
                continue
            if loaded is not None and alias in loaded.aliases:
                owner = loaded_index
            else:
                owner = next(i for i, other in enumerate(refs) if alias in other.aliases)
            if owner == index:
                names.append(alias)
        rows.append(tuple(names))
    return rows
