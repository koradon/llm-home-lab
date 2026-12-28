from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

# The sparkline compresses whatever history it's given down to the terminal's column count, so
# points beyond the widest realistic terminal can never be displayed even after a resize — no
# reason to keep them and grow memory forever. 1000 comfortably covers that (no real terminal
# gets that wide) while still spanning a long observability session at the default 2s poll
# interval, instead of a window measured in minutes.
DEFAULT_MAX_POINTS = 1000


@dataclass(frozen=True)
class LoadSample:
    """One poll's observation of a load series: when it was taken and the ratio (None = missing).

    Every series shares one poll axis, so a sample's position is its poll index and ``at``
    carries the wall-clock time its poll ran. Keeping the time with the ratio is what lets the
    dashboard tell "this model was active at that time" from "this model was absent", and it
    keeps a model's span drawable after the model stops being the node's active model.
    """

    at: datetime | None
    ratio: float | None
    # The series' chats in flight per origin at that poll, for the charts coloured by origin.
    origins: tuple[tuple[str, int], ...] = ()


def update_load_history(
    history: dict[str, list[LoadSample]],
    current_ratios: dict[str, float],
    now: datetime | None = None,
    max_points: int = DEFAULT_MAX_POINTS,
    current_origins: Mapping[str, tuple[tuple[str, int], ...]] | None = None,
) -> dict[str, list[LoadSample]]:
    updated: dict[str, list[LoadSample]] = {}
    length = max((len(points) for points in history.values()), default=0)
    for key in history.keys() | current_ratios.keys():
        points = history.get(key)
        if points is None:
            # A series that appears mid-session is padded back to the shared poll axis so its
            # samples line up with every other series' columns.
            points = [LoadSample(None, None)] * length
        origins = (current_origins or {}).get(key, ())
        points = [*points, LoadSample(now, current_ratios.get(key), origins)][-max_points:]
        # A series lives on for up to max_points samples after its last observation, so an idle
        # model keeps its span (and its chart) until its activity ages out of the window.
        if any(sample.ratio is not None for sample in points):
            updated[key] = points
    return updated
