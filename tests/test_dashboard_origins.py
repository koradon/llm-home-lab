"""The dashboard's origin colours, slot timeline and Traffic panel."""

from datetime import timedelta

import pytest
from test_dashboard_app import T0, _FakeClient, _node
from textual.widgets import DataTable, Label

from llm_home_lab.tui.app import DashboardApp
from llm_home_lab.tui.client import DiagnosticsClientError
from llm_home_lab.tui.load_chart import (
    BARS,
    GREEN,
    LoadChart,
    bar_level,
    stack_levels,
    stacked_cell,
)
from llm_home_lab.tui.origins import OriginColours, origin_counts
from llm_home_lab.tui.slot_timeline import SlotTimeline, TimelineChat, render_timeline

DEV = "dev:my-branch"


def _chat(slot, task, *, origin=DEV, started=30, ended=None, node="host-a"):
    return {
        "node": node,
        "slot": slot,
        "model": "gemma",
        "client": "facts-service",
        "origin": origin,
        "task": task,
        "started_at": (T0 - timedelta(seconds=started)).isoformat(),
        "ended_at": None if ended is None else (T0 - timedelta(seconds=ended)).isoformat(),
    }


def _busy_client():
    node = {
        **_node("host-a", in_flight=4, max_concurrent_requests=4),
        "in_flight_by_origin": [
            {"client": "f", "origin": "production", "model": "gemma", "in_flight": 2},
            {"client": "f", "origin": DEV, "model": "gemma", "in_flight": 2},
        ],
    }
    client = _FakeClient(nodes={"nodes": [node]})
    client.traffic = {
        "at": T0.isoformat(),
        "window_s": 600,
        "summary": [
            {
                "client": "facts-service",
                "origin": DEV,
                "model": "gemma",
                "in_flight": 2,
                "ended": 7,
                "oldest_s": 75.2,
            }
        ],
        "active": [_chat(2, "translate_fact #2"), _chat(1, "curate_place #1", started=60)],
        "ended": [],
    }
    return client


def _colours(text):
    return {
        colour.name
        for span in text.spans
        if not isinstance(span.style, str)
        for colour in (span.style.color, span.style.bgcolor)
        if colour is not None
    }


@pytest.mark.parametrize("ratio", [0.0, 0.1, 0.5, 0.875, 1.0, 1.5])
def test_a_stacked_bar_is_as_tall_as_the_plain_one(ratio):
    ends = stack_levels(ratio, (("a", 3), ("b", 2), ("c", 2)), 4)

    assert ends[-1][1] == bar_level(ratio, 4)


def test_a_cell_shared_by_two_origins_shows_both_colours():
    char, style = stacked_cell([("a", 4), ("b", 8)], 0, {"a": "red", "b": "blue"}.__getitem__)

    assert char == BARS[4]
    assert (style.color.name, style.bgcolor.name) == ("red", "blue")


def test_chats_no_sender_explains_count_as_the_gateways_own():
    host = {
        "in_flight": 3,
        "in_flight_by_origin": [{"origin": None, "model": "m", "in_flight": 2}],
    }

    counts = origin_counts(host)

    assert dict(counts) == {"undeclared": 2, "gateway": 1}
    assert origin_counts({"in_flight": 3}) == ()


def test_origins_keep_their_colour_while_shown_and_overflow_into_other():
    colours = OriginColours()
    colours.show(["dev:a", "dev:b"])
    kept = colours.colour("dev:b")

    colours.show(["dev:b", *(f"dev:{n}" for n in range(20))])

    assert colours.colour("dev:b") == kept
    assert "other 2" in colours.legend((("dev:18", 1), ("dev:19", 1))).plain


def test_timeline_places_chats_by_slot_and_time():
    chats = [
        TimelineChat(1, "first", "a", T0 - timedelta(seconds=120), T0 - timedelta(seconds=60)),
        TimelineChat(1, "second", "a", T0 - timedelta(seconds=60), None),
        TimelineChat(2, "third", "b", T0 - timedelta(seconds=30), None),
    ]

    text = render_timeline(chats, at=T0, slots=3, width=48, colour_of=lambda _origin: "red")

    lines = text.plain.splitlines()
    assert lines[0] == "slot 1  " + " first".ljust(19) + " " + " second".ljust(20)
    assert lines[1] == "slot 2  " + " " * 30 + " third".ljust(10)
    assert lines[2] == "slot 3  " + " " * 40
    assert all(len(line) == 48 for line in lines)


@pytest.mark.parametrize("width", [0, 8, 9, 12])
def test_timeline_survives_a_very_narrow_terminal(width):
    chats = [
        TimelineChat(1, "x", "a", T0 - timedelta(seconds=s), T0 - timedelta(seconds=s - 1))
        for s in range(100, 1, -3)
    ]

    text = render_timeline(chats, at=T0, slots=1, width=width, colour_of=lambda _origin: "red")

    assert len(text.plain.splitlines()[0] if text.plain else "") == (width if width > 8 else 0)


async def test_charts_are_coloured_by_origin_until_c_is_pressed():
    app = DashboardApp(client=_busy_client(), interval_s=100.0)

    async with app.run_test(size=(120, 50)) as pilot:
        await app.poll()
        await pilot.pause()
        chart = app.query_one("#load-host-a", LoadChart)
        by_origin = _colours(chart.render())
        legend = str(app.query_one("#label-host-a", Label).render())
        await pilot.press("c")
        await pilot.pause()

        assert by_origin == {"color(34)", app._origin_colours.colour(DEV)}
        assert "production 2" in legend and f"{DEV} 2" in legend
        assert _colours(chart.render()) == {GREEN.color.name}
        assert DEV not in str(app.query_one("#label-host-a", Label).render())


async def test_t_swaps_the_selected_nodes_chart_for_its_slot_timeline_and_back():
    app = DashboardApp(client=_busy_client(), interval_s=100.0)

    async with app.run_test(size=(120, 50)) as pilot:
        await app.poll()
        await pilot.press("t")
        await pilot.pause()

        timeline = app.query_one("#timeline-host-a", SlotTimeline)
        assert timeline.display and not app.query_one("#load-host-a").display
        lines = timeline.render().plain.splitlines()
        assert "curate_place #1" in lines[0] and "translate_fact #2" in lines[1]
        assert timeline.size.height == 5
        traffic = app.query_one("#traffic-table", DataTable)
        assert [str(traffic.get_row_at(i)[0]).strip() for i in range(traffic.row_count)] == [
            "facts-service",
            "slot 1 · curate_place #1",
            "slot 2 · translate_fact #2",
        ]

        await pilot.press("t")
        await pilot.pause()

        assert not timeline.display and app.query_one("#load-host-a").display
        assert traffic.row_count == 1


async def test_traffic_panel_lists_senders():
    app = DashboardApp(client=_busy_client(), interval_s=100.0)

    async with app.run_test(size=(120, 50)):
        await app.poll()

        table = app.query_one("#traffic-table", DataTable)
        assert [str(cell) for cell in table.get_row_at(0)] == [
            "facts-service",
            DEV,
            "gemma",
            "2",
            "7",
            "1m 15s",
        ]


async def test_a_gateway_without_traffic_keeps_the_rest_of_the_dashboard():
    class OldGateway(_FakeClient):
        async def list_traffic(self):
            raise DiagnosticsClientError("server_error", "status 404")

    app = DashboardApp(client=OldGateway(nodes={"nodes": [_node("host-a", in_flight=2)]}))

    async with app.run_test(size=(120, 50)) as pilot:
        await app.poll()
        await pilot.press("t")
        await pilot.pause()

        assert str(app.query_one("#banner").render()) == ""
        assert app.query_one("#nodes-table", DataTable).row_count == 1
        assert not app.query_one("#traffic-table").display
        assert app.query_one("#load-host-a").display
