"""Completion metrics on client-node model rows in the dashboard's Nodes table."""

from datetime import timedelta
from pathlib import Path

from test_dashboard_app import T0, _FakeClient, _node
from textual.widgets import DataTable

from llm_home_lab.observability.metrics import MetricsRegistry
from llm_home_lab.registry.registry import HostRegistry
from llm_home_lab.scheduling.queue import SchedulingQueue
from llm_home_lab.tui.app import DashboardApp

QWEN_ID = "unsloth/Qwen4-35B-A3B-GGUF:UD-Q4_K_M"


def _client_model(
    model_id: str,
    *,
    engine: str,
    state: str,
    aliases: list[str],
    slots: int = 4,
    tasks_per_hour: float = 0.0,
) -> dict[str, object]:
    return {
        "id": model_id,
        "engine": engine,
        "aliases": aliases,
        "state": state,
        "healthy": True,
        "in_flight": 0,
        "max_concurrent_requests": slots,
        "throughput": {
            "window_s": 3600.0,
            "tasks_per_hour": tasks_per_hour,
            "tasks_per_hour_per_slot": tasks_per_hour / slots,
        },
    }


def _row_cells(table: DataTable) -> list[list[str]]:
    return [
        [str(getattr(cell, "plain", cell)) for cell in table.get_row_at(index)]
        for index in range(table.row_count)
    ]


async def test_client_model_row_combines_completion_columns_and_rate_for_chats_sent_by_alias(
    tmp_path: Path,
) -> None:
    # Issue #237: a client node's model row sums reqs, reqs/min, completion-weighted latency and
    # token stats across its catalog id and aliases, and keeps an unloaded alias-only row visible.
    registry = HostRegistry(str(tmp_path / "registry.db"))
    queue = SchedulingQueue()
    metrics = MetricsRegistry()
    metrics.record_host_completion("mini-1", 120.0, 40, 10, T0, model="gemma-4-e4b")
    metrics.record_host_completion("mini-1", 1900.0, 250, 40, T0, model="qwen4-35b-a3b")
    metrics.record_host_completion("mini-1", 900.0, 200, 30, T0, model="gemma-4-26b")
    poll1_metrics = metrics.render_prometheus(T0, registry, queue)
    metrics.record_host_completion("mini-1", 2100.0, 350, 60, T0, model="qwen4-35b-a3b")
    metrics.record_host_completion("mini-1", 3200.0, 900, 110, T0, model="Qwen4-35B-A3B")
    poll2_metrics = metrics.render_prometheus(T0 + timedelta(seconds=30), registry, queue)
    node = {
        **_node("mini-1", in_flight=0, max_concurrent_requests=1),
        "backend_type": "client",
        "discovery": "client",
        "client_state": {"active_engine": "splash", "active_model": QWEN_ID},
        "models": [
            _client_model(
                "gemma-4-e4b",
                engine="llama-cpp",
                state="unloaded",
                aliases=["gemma-4-e4b-it"],
                tasks_per_hour=60.0,
            ),
            _client_model(
                "gemma-4-26b-a4b",
                engine="llama-cpp",
                state="unloaded",
                aliases=["gemma-4-26b"],
                tasks_per_hour=0.0,
            ),
            _client_model(
                QWEN_ID,
                engine="splash",
                state="loaded",
                aliases=["qwen4-35b-a3b", "Qwen4-35B-A3B"],
                slots=1,
                tasks_per_hour=180.0,
            ),
        ],
    }
    clock = iter([T0, T0 + timedelta(seconds=30)])
    client = _FakeClient(nodes={"nodes": [node]}, metrics_text=poll1_metrics)
    app = DashboardApp(client=client, interval_s=100.0, clock=lambda: next(clock))

    async with app.run_test(size=(180, 40)):
        await app.poll()
        client._metrics_text = poll2_metrics
        await app.poll()
        rows = _row_cells(app.query_one("#nodes-table", DataTable))

    summary, qwen_row, gemma_26b_row, gemma_e4b_row = rows
    assert summary[7:12] == ["5", "4.0/min", "1644", "348 (40–900)", "50 (10–110)"]
    assert qwen_row[1] == f"├─ {QWEN_ID} 0/1"
    assert qwen_row[7:12] == ["3", "4.0/min", "2400", "500 (250–900)", "70 (40–110)"]
    assert gemma_26b_row[1] == "├─ gemma-4-26b-a4b (unloaded) 0/4"
    assert gemma_26b_row[7:12] == ["1", "0.0/min", "900", "200 (200–200)", "30 (30–30)"]
    assert gemma_e4b_row[7:12] == ["1", "0.0/min", "120", "40 (40–40)", "10 (10–10)"]
    assert sum(int(child[7]) for child in rows[1:]) == int(summary[7])


async def test_shared_and_id_colliding_aliases_count_completion_metrics_on_one_model_row_only(
    tmp_path: Path,
) -> None:
    # Issue #237: a catalog model id wins over another model's alias, and a shared alias counts on
    # the loaded model, or on the first catalog model that has it when neither is loaded.
    registry = HostRegistry(str(tmp_path / "registry.db"))
    metrics = MetricsRegistry()
    metrics.record_host_completion("mini-2", 200.0, 100, 20, T0, model="gemma-4-e4b")
    metrics.record_host_completion("mini-2", 500.0, 250, 50, T0, model="e4b")
    metrics.record_host_completion("mini-2", 800.0, 550, 80, T0, model="gemma-4-e4b-it")
    metrics.record_host_completion("mini-3", 350.0, 180, 35, T0, model="e4b")
    metrics_text = metrics.render_prometheus(T0, registry, SchedulingQueue())
    mini2 = {
        **_node("mini-2", in_flight=0, max_concurrent_requests=4),
        "backend_type": "client",
        "discovery": "client",
        "client_state": {"active_engine": "llama-cpp", "active_model": "gemma-4-e4b"},
        "models": [
            _client_model(
                "gemma-4-e4b-it-Q8_0",
                engine="llama-cpp",
                state="unloaded",
                aliases=["gemma-4-e4b", "e4b"],
            ),
            _client_model(
                "gemma-4-e4b",
                engine="llama-cpp",
                state="loaded",
                aliases=["gemma-4-e4b-it", "e4b"],
                tasks_per_hour=180.0,
            ),
        ],
    }
    mini3 = {
        **_node("mini-3", in_flight=0, max_concurrent_requests=1),
        "backend_type": "client",
        "discovery": "client",
        "client_state": {"active_engine": "splash", "active_model": QWEN_ID},
        "models": [
            _client_model(
                "gemma-4-e4b-it-Q8_0",
                engine="llama-cpp",
                state="unloaded",
                aliases=["gemma-4-e4b", "e4b"],
            ),
            _client_model(
                "gemma-4-e4b",
                engine="llama-cpp",
                state="unloaded",
                aliases=["gemma-4-e4b-it", "e4b"],
            ),
            _client_model(
                QWEN_ID,
                engine="splash",
                state="loaded",
                aliases=["qwen4-35b-a3b"],
                slots=1,
            ),
        ],
    }
    app = DashboardApp(
        client=_FakeClient(nodes={"nodes": [mini2, mini3]}, metrics_text=metrics_text),
        interval_s=100.0,
    )

    async with app.run_test(size=(180, 40)):
        await app.poll()
        rows = _row_cells(app.query_one("#nodes-table", DataTable))

    mini2_summary, mini2_gemma, mini3_summary, mini3_qwen, mini3_first_catalog_gemma = rows
    assert mini2_summary[7:12] == ["3", "—", "500", "300 (100–550)", "50 (20–80)"]
    assert mini2_gemma[1] == "└─ gemma-4-e4b 0/4"
    assert mini2_gemma[7:12] == ["3", "—", "500", "300 (100–550)", "50 (20–80)"]
    assert mini3_summary[7] == "1"
    assert mini3_qwen[1] == f"├─ {QWEN_ID} 0/1"
    assert mini3_qwen[7] == "0"
    assert mini3_first_catalog_gemma[1] == "└─ gemma-4-e4b-it-Q8_0 (unloaded) 0/4"
    assert mini3_first_catalog_gemma[7:12] == ["1", "—", "350", "180 (180–180)", "35 (35–35)"]


async def test_shared_alias_moving_to_the_newly_loaded_model_is_not_read_as_new_chats(
    tmp_path: Path,
) -> None:
    # Issue #237: reqs/min follows the chats a row counts. A shared alias moves to the model the
    # node just loaded, and the chats it brings along ended before the last poll.
    metrics = MetricsRegistry()
    for _ in range(3):
        metrics.record_host_completion("mini-2", 500.0, 250, 50, T0, model="e4b")
    metrics.record_host_completion("mini-2", 200.0, 100, 20, T0, model="gemma-4-e4b")
    metrics_text = metrics.render_prometheus(
        T0, HostRegistry(str(tmp_path / "registry.db")), SchedulingQueue()
    )

    def nodes(loaded: str) -> dict[str, object]:
        return {
            "nodes": [
                {
                    **_node("mini-2", in_flight=0, max_concurrent_requests=4),
                    "backend_type": "client",
                    "models": [
                        _client_model(
                            model_id,
                            engine="llama-cpp",
                            state="loaded" if model_id == loaded else "unloaded",
                            aliases=["e4b"],
                        )
                        for model_id in ("gemma-4-e4b-it-Q8_0", "gemma-4-e4b")
                    ],
                }
            ]
        }

    clock = iter([T0, T0 + timedelta(seconds=30)])
    client = _FakeClient(nodes=nodes("gemma-4-e4b-it-Q8_0"), metrics_text=metrics_text)
    app = DashboardApp(client=client, interval_s=100.0, clock=lambda: next(clock))

    async with app.run_test(size=(180, 40)):
        await app.poll()
        client._nodes = nodes("gemma-4-e4b")
        await app.poll()
        rows = _row_cells(app.query_one("#nodes-table", DataTable))

    summary, newly_loaded = rows
    assert summary[7:9] == ["4", "0.0/min"]
    assert newly_loaded[1] == "└─ gemma-4-e4b 0/4"
    assert newly_loaded[7:9] == ["4", "0.0/min"]
