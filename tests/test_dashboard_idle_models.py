"""Models without activity leave the dashboard after a while and return with traffic."""

from datetime import datetime, timedelta

from test_dashboard_app import T0, _FakeClient, _node
from textual.widgets import DataTable

from llm_home_lab.tui.app import DashboardApp
from llm_home_lab.tui.load_chart import LoadChart
from llm_home_lab.tui.model_activity import IDLE_AFTER

ALMOST_IDLE = IDLE_AFTER - timedelta(seconds=1)


class _Clock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> datetime:
        return self.now


def _router(*models: dict[str, object]) -> dict[str, object]:
    return {**_node("mini-1"), "swap_mode": "router", "models": list(models)}


def _model(model_id: str, state: str, **fields: object) -> dict[str, object]:
    return {"id": model_id, "state": state, "healthy": True, "in_flight": 0, **fields}


def _completions(**counts: int) -> str:
    return "".join(
        f'llm_home_lab_host_model_completions_total{{host_id="mini-1",model="{model}"}} {count}\n'
        for model, count in counts.items()
    )


def _model_names(app: DashboardApp) -> list[str]:
    table = app.query_one("#nodes-table", DataTable)
    return [table.get_row_at(i)[1].plain.split()[1] for i in range(1, table.row_count)]


def _charted_models(app: DashboardApp) -> set[str]:
    return {model_id for _, model_id in app._model_sparkline_ids}


def _dashboard(client: _FakeClient) -> tuple[DashboardApp, _Clock]:
    clock = _Clock()
    return DashboardApp(client=client, interval_s=1000.0, clock=clock), clock


async def test_idle_models_lose_their_charts_and_unloaded_ones_their_rows():
    node = _router(_model("gemma", "loaded"), _model("qwen", "loaded", in_flight=1))
    client = _FakeClient(nodes={"nodes": [node]}, metrics_text=_completions(gemma=3, qwen=7))
    app, clock = _dashboard(client)

    async with app.run_test(size=(160, 40)):
        await app.poll()
        node["models"][1].update(state="unloaded", in_flight=0)
        await app.poll()
        clock.now = T0 + ALMOST_IDLE
        await app.poll()

        assert _model_names(app) == ["gemma", "qwen"]
        assert _charted_models(app) == {"gemma", "qwen"}

        clock.now = T0 + IDLE_AFTER
        await app.poll()

        assert _model_names(app) == ["gemma"]
        assert _charted_models(app) == set()
        assert len(app.query(LoadChart)) == 1


async def test_a_new_completion_brings_an_idle_model_back():
    node = _router(_model("gemma", "loaded", in_flight=1), _model("qwen", "unloaded"))
    client = _FakeClient(nodes={"nodes": [node]}, metrics_text=_completions(gemma=3, qwen=7))
    app, clock = _dashboard(client)

    async with app.run_test(size=(160, 40)):
        await app.poll()
        clock.now = T0 + IDLE_AFTER
        await app.poll()
        assert _model_names(app) == ["gemma"]

        # The chat started and finished between two polls, so only the counter shows it.
        client._metrics_text = _completions(gemma=3, qwen=8)
        await app.poll()

        assert _model_names(app) == ["gemma", "qwen"]


async def test_chats_and_state_changes_restart_the_idle_period():
    node = _router(_model("busy", "loaded", in_flight=1), _model("switched", "loaded"))
    client = _FakeClient(nodes={"nodes": [node]}, metrics_text=_completions(busy=1, switched=1))
    app, clock = _dashboard(client)

    async with app.run_test(size=(160, 40)):
        await app.poll()
        clock.now = T0 + ALMOST_IDLE
        node["models"][1]["state"] = "unloaded"
        await app.poll()
        clock.now = T0 + IDLE_AFTER
        await app.poll()

        assert _model_names(app) == ["busy", "switched"]
        assert _charted_models(app) == {"busy", "switched"}


async def test_an_idle_unloaded_model_with_recent_failures_keeps_its_row():
    node = _router(_model("gemma", "loaded"), _model("qwen", "unloaded", recent_failures=2))
    app, clock = _dashboard(_FakeClient(nodes={"nodes": [node]}))

    async with app.run_test(size=(160, 40)):
        await app.poll()
        clock.now = T0 + IDLE_AFTER
        await app.poll()

        assert _model_names(app) == ["gemma", "qwen"]


async def test_model_charts_follow_the_row_order_when_models_change_state():
    node = _router(_model("alpha", "loaded", in_flight=1), _model("beta", "loaded", in_flight=1))
    client = _FakeClient(nodes={"nodes": [node]}, metrics_text=_completions(alpha=1, beta=1))
    app, _ = _dashboard(client)

    async with app.run_test(size=(160, 40)) as pilot:
        await app.poll()
        node["models"][0].update(state="unloaded", in_flight=0)
        node["models"].append(_model("gamma", "loaded", in_flight=1))
        await app.poll()
        await pilot.pause()

        labels = sorted(app.query(".model-load-label"), key=lambda label: label.region.y)
        assert [str(label.render()).split(" · ")[0].strip() for label in labels] == [
            "├─ beta",
            "├─ gamma",
            "└─ alpha",
        ]
