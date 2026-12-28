"""Who a node's chats come from, as labels and as one colour per origin on every panel."""

from collections import Counter
from collections.abc import Iterable, Mapping

from rich.style import Style
from rich.text import Text

PRODUCTION = "production"
UNDECLARED = "undeclared"
# Chats in flight that no sender's chat explains: the gateway's own model checks.
GATEWAY = "gateway"
OTHER = "other"

# xterm-256 palette indices, like the load colours, so Terminal.app shows the same colours.
_FIXED = {
    PRODUCTION: "color(34)",
    UNDECLARED: "color(245)",
    GATEWAY: "color(240)",
    OTHER: "color(252)",
}
_PALETTE = (
    "color(141)",
    "color(39)",
    "color(214)",
    "color(205)",
    "color(44)",
    "color(228)",
    "color(167)",
    "color(110)",
)
_MAX_LABEL = 28

OriginCounts = tuple[tuple[str, int], ...]


def origin_label(origin: object) -> str:
    return origin if isinstance(origin, str) and origin else UNDECLARED


def shorten(label: str, width: int = _MAX_LABEL) -> str:
    return label if len(label) <= width else label[: width - 1] + "…"


def origin_counts(host: Mapping[str, object], model: str | None = None) -> OriginCounts:
    """The node's chats in flight per origin, for one model when it is named.

    Empty from a gateway that does not report origins.
    """
    rows = host.get("in_flight_by_origin")
    if not isinstance(rows, list):
        return ()
    counts: Counter[str] = Counter()
    for row in rows:
        if model is None or row.get("model") == model:
            counts[origin_label(row.get("origin"))] += int(row.get("in_flight") or 0)
    if model is None:
        total = host.get("in_flight")
    else:
        by_model = host.get("in_flight_by_model")
        total = by_model.get(model) if isinstance(by_model, dict) else None
    if isinstance(total, int) and total > sum(counts.values()):
        counts[GATEWAY] = total - sum(counts.values())
    return tuple(sorted(counts.items(), key=lambda item: (item[0] != PRODUCTION, item[0])))


class OriginColours:
    """Gives each origin on screen its own colour and keeps it while the origin stays there."""

    def __init__(self) -> None:
        self._assigned: dict[str, str] = {}

    def show(self, labels: Iterable[str]) -> None:
        """Name every origin on screen now; the others give their colours back."""
        wanted = [label for label in dict.fromkeys(labels) if label not in _FIXED]
        self._assigned = {
            label: colour for label, colour in self._assigned.items() if label in wanted
        }
        free = [colour for colour in _PALETTE if colour not in self._assigned.values()]
        for label in wanted:
            if label not in self._assigned and free:
                self._assigned[label] = free.pop(0)

    def colour(self, label: str) -> str:
        return _FIXED.get(label) or self._assigned.get(label) or _FIXED[OTHER]

    def style(self, label: str) -> Style:
        return Style(color=self.colour(label))

    def legend(self, counts: OriginCounts) -> Text:
        """``■ production 2  ■ dev:branch 4``; origins without a colour of their own are one."""
        grouped: Counter[str] = Counter()
        for label, count in counts:
            has_colour = label in _FIXED or label in self._assigned
            grouped[label if has_colour else OTHER] += count
        text = Text()
        for label, count in grouped.items():
            text.append("  ■ ", self.style(label))
            text.append(f"{shorten(label)} {count}")
        return text
