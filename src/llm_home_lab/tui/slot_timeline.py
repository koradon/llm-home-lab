"""One node's chats over the last minutes: a row per slot, a block per chat."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

from rich.style import Style
from rich.text import Text
from textual.geometry import Size
from textual.widgets import Static

TIMELINE_WINDOW_S = 120
_GUTTER = 8


@dataclass(frozen=True)
class TimelineChat:
    slot: int
    label: str
    origin: str
    started_at: datetime
    # None while the chat runs.
    ended_at: datetime | None


def timeline_chat(entry: Mapping[str, object], origin: str) -> TimelineChat:
    ended = entry.get("ended_at")
    return TimelineChat(
        slot=int(str(entry["slot"])),
        label=str(entry.get("task") or entry.get("client") or ""),
        origin=origin,
        started_at=datetime.fromisoformat(str(entry["started_at"])),
        ended_at=datetime.fromisoformat(ended) if isinstance(ended, str) else None,
    )


def render_timeline(
    chats: Sequence[TimelineChat],
    *,
    at: datetime,
    slots: int,
    width: int,
    colour_of: Callable[[str], str],
) -> Text:
    columns = width - _GUTTER
    if columns <= 0:
        return Text()
    text = Text(no_wrap=True, overflow="crop")

    def column(moment: datetime) -> int:
        age = (at - moment).total_seconds()
        return round(columns * (1 - min(max(age / TIMELINE_WINDOW_S, 0.0), 1.0)))

    for slot in range(1, slots + 1):
        text.append(f"slot {slot}".ljust(_GUTTER), "dim")
        cursor = 0
        for chat in sorted(
            (chat for chat in chats if chat.slot == slot), key=lambda chat: chat.started_at
        ):
            start = max(column(chat.started_at), cursor)
            end = columns if chat.ended_at is None else column(chat.ended_at)
            # Even a chat too short for a column of its own is drawn, when there is room.
            end = min(max(end, start + 1), columns)
            if end <= start:
                continue
            text.append(" " * (start - cursor))
            # An ended chat leaves its last column empty, which parts it from the next one.
            filled = end - start - (1 if chat.ended_at is not None and end - start > 1 else 0)
            label = f" {chat.label}"
            shown = label if len(label) <= filled else label[: max(filled - 1, 0)] + "…"
            text.append(
                shown.ljust(filled), Style(color="color(16)", bgcolor=colour_of(chat.origin))
            )
            text.append(" " * (end - start - filled))
            cursor = end
        text.append(" " * (columns - cursor))
        text.append("\n")
    left = f"-{TIMELINE_WINDOW_S // 60} min"
    text.append(" " * _GUTTER + left + "now".rjust(max(columns - len(left), 0)), "dim")
    return text


class SlotTimeline(Static):
    def __init__(self, *, id: str) -> None:
        super().__init__(id=id)
        self._chats: Sequence[TimelineChat] = ()
        self._at: datetime | None = None
        self._slots = 0
        self._colour_of: Callable[[str], str] = lambda _origin: "color(245)"

    def show(
        self,
        chats: Sequence[TimelineChat],
        *,
        at: datetime,
        slots: int,
        colour_of: Callable[[str], str],
    ) -> None:
        self._chats, self._at, self._colour_of = chats, at, colour_of
        self._slots = max([slots, *(chat.slot for chat in chats)])
        self.refresh(layout=True)

    def get_content_height(self, container: Size, viewport: Size, width: int) -> int:
        return self._slots + 1

    def render(self) -> Text:
        if self._at is None:
            return Text()
        return render_timeline(
            self._chats,
            at=self._at,
            slots=self._slots,
            width=self.size.width,
            colour_of=self._colour_of,
        )
