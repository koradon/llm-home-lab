"""The Traffic panel: who sends chats to the fleet now and in the last minutes."""

from datetime import datetime
from typing import cast

from rich.text import Text
from textual.widgets import DataTable

from llm_home_lab.tui.origins import OriginColours, origin_label, shorten


def _age(seconds: object) -> str:
    if not isinstance(seconds, int | float):
        return "—"
    minutes, rest = divmod(round(max(seconds, 0)), 60)
    return f"{minutes}m {rest:02d}s" if minutes else f"{rest}s"


class TrafficTable(DataTable[object]):
    """Not focusable: the keys that act on a selected row belong to the Nodes table."""

    can_focus = False

    def on_mount(self) -> None:
        self.cursor_type = "none"
        self.border_title = "Traffic"
        self.add_columns("client", "origin", "model", "in flight", "done 10m", "oldest")
        self.display = False

    def show_traffic(
        self,
        traffic: dict[str, object] | None,
        detail_host_id: str | None,
        colours: OriginColours,
    ) -> None:
        """Show one row per sender, and each chat running on ``detail_host_id`` below them."""
        self.clear()
        rows = cast("list[dict[str, object]]", traffic["summary"]) if traffic else []
        # An idle fleet, or a gateway that reports no traffic, has nothing to show here.
        self.display = bool(rows)
        if traffic is None:
            return
        for row in rows:
            in_flight = row["in_flight"]
            label = origin_label(row.get("origin"))
            self.add_row(
                Text(str(row["client"])),
                Text(shorten(label, 48), style=colours.style(label)),
                Text(str(row["model"])),
                Text(str(in_flight), style="bold yellow" if in_flight else ""),
                str(row["ended"]),
                _age(row.get("oldest_s")),
            )
        at = datetime.fromisoformat(str(traffic["at"]))
        chats = [
            chat
            for chat in cast("list[dict[str, object]]", traffic["active"])
            if chat["node"] == detail_host_id
        ]
        for chat in sorted(chats, key=lambda chat: cast(int, chat["slot"])):
            label = origin_label(chat.get("origin"))
            running = at - datetime.fromisoformat(str(chat["started_at"]))
            self.add_row(
                Text(f"  slot {chat['slot']} · {chat.get('task') or chat['client']}"),
                Text(shorten(label, 48), style=colours.style(label)),
                Text(str(chat["model"])),
                "",
                "",
                _age(running.total_seconds()),
            )
