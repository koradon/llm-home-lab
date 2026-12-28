"""Who a node's chats come from: labels, and origin colours for Traffic and the timeline."""

from collections import Counter
from collections.abc import Iterable, Mapping

from rich.style import Style
from rich.text import Text

PRODUCTION = "production"
UNDECLARED = "undeclared"
# Chats in flight that no sender's chat explains: the gateway's own model checks.
GATEWAY = "gateway"
OTHER = "other"

# xterm-256 palette indices, so Terminal.app shows the same colours. None is close to the load
# charts' green, orange and red, which always mean how busy a node is.
_FIXED = {
    PRODUCTION: "color(39)",
    UNDECLARED: "color(245)",
    GATEWAY: "color(240)",
    OTHER: "color(252)",
}
_PALETTE = (
    "color(141)",
    "color(205)",
    "color(44)",
    "color(228)",
    "color(110)",
)
_MAX_LABEL = 28

OriginCounts = tuple[tuple[str, int], ...]


def origin_label(origin: object) -> str:
    return origin if isinstance(origin, str) and origin else UNDECLARED


def shorten(label: str, width: int = _MAX_LABEL) -> str:
    return label if len(label) <= width else label[: width - 1] + "…"


def origin_counts(host: Mapping[str, object]) -> OriginCounts:
    """The node's chats in flight per origin.

    Empty from a gateway that does not report origins.
    """
    rows = host.get("in_flight_by_origin")
    if not isinstance(rows, list):
        return ()
    counts: Counter[str] = Counter()
    for row in rows:
        counts[origin_label(row.get("origin"))] += int(row.get("in_flight") or 0)
    total = host.get("in_flight")
    if isinstance(total, int) and total > sum(counts.values()):
        counts[GATEWAY] = total - sum(counts.values())
    return tuple(sorted(counts.items(), key=lambda item: (item[0] != PRODUCTION, item[0])))


def origin_text(counts: OriginCounts) -> Text:
    """``production 2, dev:branch 4`` without colours, for a load chart's label."""
    shown = ", ".join(f"{shorten(label)} {count}" for label, count in counts)
    return Text(f" · {shown}" if shown else "")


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
