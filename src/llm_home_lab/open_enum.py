from enum import StrEnum
from typing import Self


class OpenStrEnum(StrEnum):
    """A string enum that also accepts text outside its members and keeps that text.

    Nodes report their states as text. A value this gateway does not know yet still passes
    through to its API unchanged: it becomes an instance that equals its text, belongs to no
    member and answers every predicate with False.
    """

    @classmethod
    def _missing_(cls, value: object) -> Self | None:
        if not isinstance(value, str):
            return None
        # Not added to the member table, so text from a node cannot grow it. Two lookups of the
        # same unknown text give equal but distinct objects: compare with ==, never with `is`.
        unknown = str.__new__(cls, value)
        unknown._name_ = value
        unknown._value_ = value
        return unknown
