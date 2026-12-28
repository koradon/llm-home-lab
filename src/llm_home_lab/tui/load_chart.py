from collections.abc import Callable, Sequence

from rich.style import Style
from rich.text import Text
from textual.widgets import Sparkline

BARS = " ▁▂▃▄▅▆▇█"
LEVELS_PER_ROW = len(BARS) - 1

GREEN_AT = 0.70
ORANGE_AT = 0.30

# xterm-256 palette indices so Terminal.app renders the same colours as truecolor terminals.
GREEN = Style(color="color(34)")
ORANGE = Style(color="color(208)")
RED = Style(color="color(196)")
BASELINE = Style(color="color(240)")


def bar_level(ratio: float, height: int) -> int:
    """Filled eighth-block levels (0..8*height) for a load ratio on the fixed 0..1 scale."""
    return round(min(max(ratio, 0.0), 1.0) * LEVELS_PER_ROW * height)


def bar_style(ratio: float) -> Style:
    if ratio >= GREEN_AT:
        return GREEN
    if ratio >= ORANGE_AT:
        return ORANGE
    return RED


def stack_levels(
    ratio: float, counts: Sequence[tuple[str, int]], height: int
) -> list[tuple[str, int]]:
    """Each origin's part of one bar, bottom up, as the level its part ends at.

    The parts share the bar's own height, so a bar is as tall as it is without origins.
    """
    top = bar_level(ratio, height)
    total = sum(count for _, count in counts)
    ends: list[tuple[str, int]] = []
    seen = 0
    for origin, count in counts:
        seen += count
        ends.append((origin, round(top * seen / total)))
    return ends


def stacked_cell(
    ends: Sequence[tuple[str, int]], row: int, colour_of: Callable[[str], str]
) -> tuple[str, Style]:
    """The character and style of one bar's cell in ``row``, counted from the bottom.

    A cell shows at most two colours. When a cell holds two parts and an empty top, or three
    parts, the largest part colours what the others would need a third colour for.
    """
    floor = row * LEVELS_PER_ROW
    parts: list[tuple[str, int]] = []
    start = 0
    for origin, end in ends:
        size = min(end, floor + LEVELS_PER_ROW) - max(start, floor)
        if size > 0:
            parts.append((origin, size))
        start = end
    filled = sum(size for _, size in parts)
    if not parts:
        return " ", Style()
    if len(parts) == 2 and filled == LEVELS_PER_ROW:
        (lower, size), (upper, _) = parts
        return BARS[size], Style(color=colour_of(lower), bgcolor=colour_of(upper))
    largest = max(parts, key=lambda part: part[1])[0]
    return BARS[filled], Style(color=colour_of(largest))


class LoadChart(Sparkline):
    """A load chart drawn on a fixed 0..1 scale, one column per poll sample.

    Textual's Sparkline scales to the min and max of its own data, so a node that stays at
    100% (or 0%) load has no range and collapses to a flat line at the bottom. Load ratios
    are absolute, so here 1.0 is always full height and equal loads always look equal. Each
    bar is coloured as a whole by its own value; an empty bar keeps a dim one-cell baseline
    so an idle or offline node still shows a chart.
    """

    # The chats per origin behind each sample of ``data``; None colours bars by load instead.
    _origins: Sequence[tuple[tuple[str, int], ...]] | None = None
    _colour_of: Callable[[str], str] | None = None

    def colour_by_origin(
        self,
        origins: Sequence[tuple[tuple[str, int], ...]] | None,
        colour_of: Callable[[str], str] | None = None,
    ) -> None:
        self._origins, self._colour_of = origins, colour_of
        self.refresh()

    def render(self) -> Text:
        width, height = self.size.width, self.size.height
        samples = list(self.data or [])[-width:] if width > 0 else []
        if not samples or height <= 0:
            return Text()

        levels = [bar_level(ratio, height) if ratio is not None else None for ratio in samples]
        styles = [bar_style(ratio) if ratio is not None else None for ratio in samples]

        stacks: list[list[tuple[str, int]]] = [[] for _ in samples]
        colour_of = self._colour_of
        # Origins for other samples than these would colour the wrong bars.
        aligned = self._origins is not None and len(self._origins) == len(self.data or [])
        if self._origins is not None and aligned and colour_of is not None:
            stacks = [
                stack_levels(ratio, counts, height) if ratio is not None and counts else []
                for ratio, counts in zip(samples, self._origins[-len(samples) :], strict=True)
            ]

        text = Text(no_wrap=True)
        for row in reversed(range(height)):
            for level, style, stack in zip(levels, styles, stacks, strict=True):
                if level is None:
                    text.append(" ")
                    continue
                filled = min(max(level - row * LEVELS_PER_ROW, 0), LEVELS_PER_ROW)
                if row == 0 and level == 0:
                    text.append("▁", BASELINE)
                elif stack and colour_of is not None:
                    text.append(*stacked_cell(stack, row, colour_of))
                else:
                    text.append(BARS[filled], style)
            if row:
                text.append("\n")
        return text
