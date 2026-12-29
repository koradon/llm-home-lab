import argparse
import asyncio
import logging
import os
import re
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal, Protocol, cast

from rich.text import Text
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widget import Widget
from textual.widgets import (
    Button,
    Checkbox,
    DataTable,
    Footer,
    Header,
    Input,
    Label,
    Select,
    Static,
)

from llm_home_lab.client_api_key import ClientKeyError, client_api_key
from llm_home_lab.diagnostics.metrics_parser import ParsedMetrics, parse_metrics_text
from llm_home_lab.placement.model_ref import ModelRef, counted_names
from llm_home_lab.placement.router_model import RouterModelStatus
from llm_home_lab.tui.client import DiagnosticsClientError, OrchestratorDiagnosticsClient
from llm_home_lab.tui.load_chart import LoadChart, bar_style
from llm_home_lab.tui.load_history import LoadSample, update_load_history
from llm_home_lab.tui.model_activity import ModelActivity
from llm_home_lab.tui.origins import (
    OriginColours,
    OriginCounts,
    origin_counts,
    origin_label,
    origin_text,
)
from llm_home_lab.tui.rates import compute_token_rates
from llm_home_lab.tui.slot_timeline import SlotTimeline, timeline_chat
from llm_home_lab.tui.traffic_table import TrafficTable

logger = logging.getLogger(__name__)

CLIENT_ID = "tui"

# Mirrors BACKEND_FACTORIES' keys (src/llm_home_lab/main.py) — extend when a new backend
# factory is registered there.
_KNOWN_BACKEND_TYPES = ["lmstudio", "llamaserver", "client"]

# Each backend's own standard default port, offered as a base_url suggestion — never enforced.
_DEFAULT_BASE_URLS = {
    "lmstudio": "http://localhost:1234",
    "llamaserver": "http://localhost:8080",
    "client": "http://localhost:8081",
}

_BANNER_MESSAGES = {
    "unauthorized": "not authorized — check API key",
    "connection": "cannot reach orchestrator, retrying",
    "timeout": "orchestrator slow to respond, retrying",
    "server_error": "orchestrator error, retrying",
}
_ERROR_KIND_PRIORITY = ("unauthorized", "connection", "timeout", "server_error")


def _format_avg_metric(avg: float | None) -> str:
    return "—" if avg is None else f"{avg:.0f}"


def _format_avg_min_max(avg: float | None, minimum: int | None, maximum: int | None) -> str:
    if avg is None or minimum is None or maximum is None:
        return "—"
    return f"{avg:.0f} ({minimum}–{maximum})"


def _pick_error(errors: list[DiagnosticsClientError]) -> DiagnosticsClientError:
    for kind in _ERROR_KIND_PRIORITY:
        for error in errors:
            if error.kind == kind:
                return error
    return errors[0]


def _sparkline_widget_id(host_id: str, prefix: str, used_ids: set[str]) -> str:
    sanitized = re.sub(r"[^a-zA-Z0-9_-]", "_", host_id)
    if not sanitized or not (sanitized[0].isalpha() or sanitized[0] == "_"):
        sanitized = f"h_{sanitized}"
    candidate = f"{prefix}-{sanitized}"
    # Two distinct host_ids can sanitize to the same string (e.g. "node.1" and "node_1" both
    # become "node_1") — disambiguate rather than mount a duplicate widget id, which Textual
    # rejects and, per its Timer._tick, would take down the whole dashboard.
    suffix = 2
    while candidate in used_ids:
        candidate = f"{prefix}-{sanitized}-{suffix}"
        suffix += 1
    used_ids.add(candidate)
    return candidate


_NODE_STATUS_STYLES = {"online": "bold green", "offline": "bold red", "unknown": "bold yellow"}
# Explicit hex, not named magenta: the Textual theme maps "magenta" onto the same
# red it uses for offline, which would hide a reserved node that has gone offline.
_RESERVED_STYLE = "bold #c000ff"
_EXPIRING_STYLE = "bold #ff8800"


def _styled_load_counter(status: object, in_flight: object, max_concurrent: object) -> Text:
    # Dim when the node is not reachable, bold yellow while busy, plain when idle.
    if status != "online":
        style = "dim"
    else:
        style = "bold yellow" if in_flight else ""
    return Text(f"{in_flight}/{max_concurrent}", style=style)


def _lease_markup(lease: object) -> Text | None:
    if not isinstance(lease, dict):
        return None
    holder = lease.get("holder")
    until = lease.get("hard_expires_at") or lease.get("expires_at")
    if not isinstance(holder, str) or not isinstance(until, str):
        return None
    word = "expiring" if lease.get("expiring_soon") else "reserved"
    style = _EXPIRING_STYLE if lease.get("expiring_soon") else _RESERVED_STYLE
    return Text.assemble((word, style), f" {holder} until {until}")


def _styled_node_status(
    status: object,
    in_flight: object,
    max_concurrent: object,
    lease: object = None,
) -> Text:
    counter = _styled_load_counter(status, in_flight, max_concurrent)
    reservation = _lease_markup(lease)
    if reservation is None:
        style = _NODE_STATUS_STYLES.get(str(status), "")
        return Text.assemble((str(status), style), " ", counter)
    # A reserved node that is not online keeps its health colour beside the lease colour,
    # so an offline reservation does not look like a healthy one.
    if status == "online":
        return Text.assemble(reservation, " ", counter)
    style = _NODE_STATUS_STYLES.get(str(status), "")
    return Text.assemble((str(status), style), " ", reservation, " ", counter)


def _effective_max_concurrent(host: dict[str, object]) -> object:
    effective = host.get("effective_max_concurrent_requests")
    if effective is not None:
        return effective
    return host["max_concurrent_requests"]


def _int_value(value: object, default: int = 0) -> int:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return default


def _model_slots_for_host(
    host: dict[str, object], model_id: str, entry: dict[str, object] | None = None
) -> int:
    if entry is not None:
        entry_slots = entry.get("max_concurrent_requests")
        if isinstance(entry_slots, int) and not isinstance(entry_slots, bool):
            return entry_slots
    limit_slots = _model_slot_limit(host.get("model_limits"), model_id)
    if limit_slots is not None:
        return limit_slots
    return _int_value(host.get("max_concurrent_requests"), 0)


@dataclass(frozen=True)
class _ModelRow:
    model_id: str
    state: RouterModelStatus | None
    healthy: bool
    in_flight: int
    max_concurrent: int
    recent_failures: int
    throughput: dict[str, object] | None
    counted_names: tuple[str, ...]
    engine: str = ""


def _entry_model_ref(entry: dict[str, object]) -> ModelRef:
    raw_aliases = entry.get("aliases")
    aliases = (
        tuple(alias for alias in raw_aliases if isinstance(alias, str) and alias)
        if isinstance(raw_aliases, list)
        else ()
    )
    return ModelRef(str(entry["id"]), aliases)


def _recorded(series: dict[tuple[str, str], int], host_id: str, names: Sequence[str]) -> list[int]:
    """The values /metrics holds for a node under any of a model's names."""
    return [series[(host_id, name)] for name in names if (host_id, name) in series]


def _combined_avg(
    averages: dict[tuple[str, str], float],
    completions: dict[tuple[str, str], int],
    host_id: str,
    names: Sequence[str],
) -> float | None:
    """The average over every chat sent under any of the names, not over the names."""
    weights = {
        (host_id, name): completions.get((host_id, name), 0)
        for name in names
        if (host_id, name) in averages
    }
    chats = sum(weights.values())
    if chats == 0:
        return None
    return sum(averages[key] * weight for key, weight in weights.items()) / chats


def _format_combined_tokens(
    averages: dict[tuple[str, str], float],
    minimums: dict[tuple[str, str], int],
    maximums: dict[tuple[str, str], int],
    completions: dict[tuple[str, str], int],
    host_id: str,
    names: Sequence[str],
) -> str:
    return _format_avg_min_max(
        _combined_avg(averages, completions, host_id, names),
        min(_recorded(minimums, host_id, names), default=None),
        max(_recorded(maximums, host_id, names), default=None),
    )


def _model_state(entry: dict[str, object]) -> RouterModelStatus:
    return RouterModelStatus(str(entry.get("state") or "unknown"))


def _node_effective_slots(host: dict[str, object]) -> object:
    models = host.get("models")
    if isinstance(models, list):
        entries = [entry for entry in models if isinstance(entry, dict) and entry.get("id")]
        loaded_healthy = [
            entry
            for entry in entries
            if _model_state(entry) == RouterModelStatus.LOADED
            and entry.get("healthy", True) is not False
        ]
        return sum(_model_slots_for_host(host, str(entry["id"]), entry) for entry in loaded_healthy)
    return _effective_max_concurrent(host)


def _backend_label(host: dict[str, object]) -> str:
    """The node's backend type, with the engine a client node is running now."""
    backend_type = str(host["backend_type"])
    client_state = host.get("client_state")
    engine = client_state.get("active_engine") if isinstance(client_state, dict) else None
    return f"{backend_type} · {engine}" if engine else backend_type


def _node_model_rows(
    host: dict[str, object], parsed: ParsedMetrics | None = None
) -> list[_ModelRow]:
    host_id = cast(str, host["host_id"])
    raw_in_flight = host.get("in_flight_by_model")
    in_flight_by_model = raw_in_flight if isinstance(raw_in_flight, dict) else {}
    raw_throughput = host.get("model_throughput")
    model_throughput = raw_throughput if isinstance(raw_throughput, dict) else {}

    models = host.get("models")
    entries = (
        [entry for entry in models if isinstance(entry, dict) and entry.get("id")]
        if isinstance(models, list)
        else []
    )
    if isinstance(models, list):

        def _sort_key(entry: dict[str, object]) -> tuple[int, str]:
            state = _model_state(entry)
            healthy = entry.get("healthy", True)
            rank = (
                3
                if healthy is False
                and not (state.is_servable or state == RouterModelStatus.LOADING)
                else _MODEL_STATE_ORDER.get(state, 4)
            )
            return (rank, str(entry["id"]))

        # Before the display sort: an alias with no loaded owner belongs to the first model in
        # catalog order, as in GET /v1/nodes.
        loaded_index = next(
            (
                index
                for index, entry in enumerate(entries)
                if _model_state(entry) == RouterModelStatus.LOADED
            ),
            None,
        )
        indexed_entries = list(
            zip(
                entries,
                counted_names([_entry_model_ref(entry) for entry in entries], loaded_index),
                strict=True,
            )
        )

        visible: list[_ModelRow] = []
        for entry, names in sorted(indexed_entries, key=lambda pair: _sort_key(pair[0])):
            model_id = str(entry["id"])
            state = _model_state(entry)
            healthy = entry.get("healthy", True) is not False
            in_flight = (
                _int_value(entry.get("in_flight"))
                if "in_flight" in entry
                else _int_value(in_flight_by_model.get(model_id))
            )
            recent_failures = _int_value(entry.get("recent_failures"))
            throughput_raw = entry.get("throughput")
            if not isinstance(throughput_raw, dict):
                fallback_tp = model_throughput.get(model_id)
                throughput_raw = fallback_tp if isinstance(fallback_tp, dict) else None
            reqs = (
                sum(_recorded(parsed.host_model_completions_total, host_id, names))
                if parsed is not None
                else 0
            )
            tph = throughput_raw.get("tasks_per_hour") if isinstance(throughput_raw, dict) else None
            has_tph = isinstance(tph, int | float) and tph > 0
            if state == RouterModelStatus.UNLOADED and not (
                in_flight or recent_failures or reqs or has_tph
            ):
                continue
            visible.append(
                _ModelRow(
                    model_id=model_id,
                    state=state,
                    healthy=healthy,
                    in_flight=in_flight,
                    max_concurrent=_model_slots_for_host(host, model_id, entry),
                    recent_failures=recent_failures,
                    throughput=throughput_raw,
                    counted_names=names,
                    engine=str(entry.get("engine") or ""),
                )
            )

        return visible

    model_limits = host.get("model_limits")
    if (
        isinstance(model_limits, dict)
        and len(model_limits) >= 2
        and host.get("swap_mode") != "router"
    ):
        model_ids = dict.fromkeys(model_limits)
        model_ids.update(dict.fromkeys(in_flight_by_model))
        model_ids.update(dict.fromkeys(model_throughput))
        if parsed is not None:
            model_ids.update(
                dict.fromkeys(
                    model_id
                    for metric_host, model_id in parsed.host_model_completions_total
                    if metric_host == host_id
                )
            )
        limit_rows: list[_ModelRow] = []
        for model_id in model_ids:
            if not isinstance(model_id, str) or not model_id:
                continue
            slots = _model_slots_for_host(host, model_id)
            fallback_tp = model_throughput.get(model_id)
            limit_rows.append(
                _ModelRow(
                    model_id=model_id,
                    state=None,
                    healthy=True,
                    in_flight=_int_value(in_flight_by_model.get(model_id)),
                    max_concurrent=slots,
                    recent_failures=0,
                    throughput=fallback_tp if isinstance(fallback_tp, dict) else None,
                    counted_names=(model_id,),
                )
            )
        return limit_rows
    return []


def _chart_model_rows(host: dict[str, object], parsed: ParsedMetrics) -> list[_ModelRow]:
    rows = _node_model_rows(host, parsed)

    def active(row: _ModelRow) -> bool:
        traffic = row.throughput.get("tasks_per_hour") if row.throughput else None
        return (
            row.state in (None, RouterModelStatus.LOADED)
            or row.in_flight > 0
            or (isinstance(traffic, int | float) and traffic > 0)
        )

    return [row for row in rows if active(row)]


def _default_loaded_models(host: dict[str, object]) -> set[str]:
    """The models a node loads by default when no lease pins another model onto it.

    Router nodes mark them with the ``autoload`` flag on ``model_limits``, mirroring the
    gateway's own autoload predicate (it applies only to unrestricted router nodes); client
    nodes advertise their policy default through ``client_state.default_model``.
    """
    if host.get("swap_mode") == "router":
        if host.get("allowed_models") is not None or host.get("memory_budget_gb") is not None:
            return set()
        limits = host.get("model_limits")
        if not isinstance(limits, dict):
            return set()
        return {
            model
            for model, entry in limits.items()
            if isinstance(entry, dict) and entry.get("autoload") is True
        }
    client_state = host.get("client_state")
    if isinstance(client_state, dict):
        default_model = client_state.get("default_model")
        if isinstance(default_model, str) and default_model:
            return {default_model}
    return set()


def _model_chart_rows(
    host: dict[str, object], parsed: ParsedMetrics, window_model_ids: set[str]
) -> list[_ModelRow]:
    """The model rows whose sub-chart stays mounted under this node's chart.

    A model's chart is shown when the model was used inside the displayed window — its history
    series holds at least one observation — or when it is the node's default model and the node
    has no lease, so a default-loaded model stays visible after its lease is released. The
    sub-charts only mount once two or more distinct models appear in the window; a node whose
    model never changed keeps its single node chart alone.
    """
    if len(window_model_ids) < 2:
        return []
    visible = set(window_model_ids)
    if host.get("lease") is None:
        visible |= _default_loaded_models(host)
    rows = [row for row in _node_model_rows(host, parsed) if row.model_id in visible]
    mounted = {row.model_id for row in rows}
    for model_id in sorted(visible - mounted):
        # A default-loaded model the node has never reported still gets its chart; it fills in
        # as soon as the node loads the model and reports it.
        rows.append(
            _ModelRow(
                model_id=model_id,
                state=None,
                healthy=True,
                in_flight=0,
                max_concurrent=_model_slots_for_host(host, model_id),
                recent_failures=0,
                throughput=None,
                counted_names=(model_id,),
            )
        )
    return rows


def _traffic_entries(traffic: dict[str, object] | None) -> list[dict[str, object]]:
    """The chats running now and those ended lately, or none without a traffic report."""
    if traffic is None:
        return []
    return [
        *cast("list[dict[str, object]]", traffic["ended"]),
        *cast("list[dict[str, object]]", traffic["active"]),
    ]


def _load_label(host: dict[str, object]) -> Text:
    in_flight = host["in_flight"]
    max_concurrent = _node_effective_slots(host)
    if isinstance(in_flight, int) and isinstance(max_concurrent, int) and max_concurrent > 0:
        ratio = in_flight / max_concurrent
        percent = Text(f"{round(ratio * 100)}%", style=bar_style(ratio))
    else:
        percent = Text("n/a")
    return Text.assemble(
        str(host["host_id"]),
        " · ",
        _styled_load_counter(host["status"], in_flight, max_concurrent),
        " · ",
        percent,
    )


def _model_load_label(row: _ModelRow, host_status: object, *, is_last: bool) -> Text:
    prefix = Text("  └─ " if is_last else "  ├─ ", style="dim")
    name_style = "bold green" if row.state == RouterModelStatus.LOADED and row.healthy else ""
    counter_status = (
        "online"
        if host_status == "online" and row.healthy and row.state in (None, RouterModelStatus.LOADED)
        else "offline"
    )
    if row.max_concurrent > 0:
        ratio = row.in_flight / row.max_concurrent
        percent = Text(f"{round(ratio * 100)}%", style=bar_style(ratio))
    else:
        percent = Text("n/a")
    return Text.assemble(
        prefix,
        Text(row.model_id, style=name_style),
        " · ",
        _styled_load_counter(counter_status, row.in_flight, row.max_concurrent),
        " · ",
        percent,
    )


def _styled_failure_count(recent_failures: object) -> Text:
    count = recent_failures if isinstance(recent_failures, int) else 0
    if count == 0:
        return Text("0", style="dim")
    return Text(str(count), style="bold red")


def _styled_node_failures(node_failures: object, model_rows: list[_ModelRow]) -> Text:
    node_count = node_failures if isinstance(node_failures, int) else 0
    model_sum = sum(row.recent_failures for row in model_rows)
    total = node_count + model_sum
    if total == 0:
        return Text("0", style="dim")
    if model_rows and node_count > 0:
        return Text.assemble((str(total), "bold red"), " ", (f"({node_count} node)", "dim"))
    return Text(str(total), style="bold red")


def _styled_model_row_status(row: _ModelRow, *, is_last: bool, host_status: object) -> Text:
    prefix = Text("└─ " if is_last else "├─ ", style="dim")
    if row.state is None:
        name = Text(row.model_id)
    elif row.state == RouterModelStatus.FAILED or not row.healthy:
        label = "failed" if row.state == RouterModelStatus.FAILED else f"{row.state}/unhealthy"
        name = Text(f"{row.model_id} ({label})", style="bold red")
    elif row.state == RouterModelStatus.LOADED:
        name = Text(row.model_id, style="bold green")
    elif row.state == RouterModelStatus.LOADING:
        name = Text(f"{row.model_id} (loading)", style="bold yellow")
    elif row.state == RouterModelStatus.SLEEPING:
        name = Text(f"{row.model_id} (sleeping)", style="cyan")
    else:
        name = Text(f"{row.model_id} ({row.state})", style="dim")

    counter_status = (
        "online"
        if host_status == "online" and row.healthy and row.state in (None, RouterModelStatus.LOADED)
        else "offline"
    )
    counter = _styled_load_counter(counter_status, row.in_flight, row.max_concurrent)
    return Text.assemble(prefix, name, " ", counter)


def _format_tasks_per_hour(throughput: object, key: str) -> str:
    value = throughput.get(key) if isinstance(throughput, dict) else None
    if not isinstance(value, int | float):
        return "n/a"
    return f"{value:.1f}"


_MODEL_STATE_ORDER: dict[str, int] = {
    RouterModelStatus.LOADED: 0,
    RouterModelStatus.LOADING: 1,
    RouterModelStatus.SLEEPING: 2,
    RouterModelStatus.FAILED: 3,
    "unknown": 4,
    RouterModelStatus.UNLOADED: 5,
}


def _model_slot_limit(model_limits: object, model_id: str) -> int | None:
    if not isinstance(model_limits, dict):
        return None
    entry = model_limits.get(model_id)
    if not isinstance(entry, dict):
        return None
    slots = entry.get("max_concurrent_requests")
    if isinstance(slots, int) and not isinstance(slots, bool):
        return slots
    return None


# Session-only sort columns, cycled with "s"; None in the cycle is the persisted manual order.
_SORT_COLUMNS = ("node", "status", "reqs/min", "avg latency", "tokens")


def _sort_missing_last(
    items: list[tuple[str, object]], descending: bool
) -> list[tuple[str, object]]:
    present = [item for item in items if item[1] is not None]
    missing = [item for item in items if item[1] is None]
    present.sort(key=lambda item: cast("str | float", item[1]), reverse=descending)
    return present + missing


class DiagnosticsClient(Protocol):
    async def list_nodes(self) -> dict[str, object]: ...
    async def fetch_metrics_text(self) -> str: ...

    async def list_traffic(self) -> dict[str, object]: ...
    async def register_node(self, fields: dict[str, object]) -> None: ...
    async def update_node(self, host_id: str, fields: dict[str, object]) -> None: ...
    async def deregister_node(self, host_id: str) -> None: ...


class NodeFormScreen(ModalScreen[dict[str, object] | None]):
    """Collects a node's capabilities, either registering a new node or editing an existing one."""

    BINDINGS = [("escape", "cancel", "Cancel")]
    CSS = """
    NodeFormScreen {
        align: center middle;
    }
    #edit-dialog {
        width: 96;
        max-width: 96%;
        height: auto;
        max-height: 96%;
        border: round $accent;
        padding: 0 1;
        background: $panel;
    }
    #form-body {
        height: auto;
    }
    #edit-error {
        height: auto;
        color: $error;
    }
    #form-actions {
        height: auto;
        margin-top: 1;
    }
    #form-actions Button {
        margin-right: 1;
    }
    #edit-dialog Label {
        height: 1;
    }
    #edit-dialog Input {
        border: none;
        height: 1;
        padding: 0 1;
    }
    .field-row {
        height: auto;
    }
    .field-col {
        width: 1fr;
        height: auto;
        margin-right: 1;
    }
    .field-col-wide {
        width: 2fr;
        height: auto;
        margin-right: 1;
    }
    .section-header {
        height: 1;
        margin-top: 1;
    }
    #models-heading {
        color: #45c8ff;
        text-style: bold;
    }
    .section-header Label {
        width: 1fr;
    }
    .mapping-rows {
        height: auto;
    }
    .mapping-row {
        height: 1;
    }
    .mapping-row Input {
        width: 1fr;
        margin-right: 1;
    }
    .limit-row .limit-model {
        width: 2fr;
    }
    .limit-row .limit-max-concurrent,
    .limit-row .limit-context-window {
        width: 1fr;
    }
    .model-allowed {
        width: 5;
        height: 1;
        color: $accent;
    }
    .model-aliases {
        width: 2fr;
    }
    .mapping-remove {
        min-width: 3;
        width: 3;
    }
    """

    def __init__(
        self, mode: Literal["register", "edit"], host_id: str, node: dict[str, object]
    ) -> None:
        super().__init__()
        self._mode = mode
        self._host_id = host_id
        self._node = node
        self._limit_row_seq = 0
        # Tracks the last value this screen auto-filled for base_url, so a backend_type change
        # only overwrites it if the operator hasn't typed a real value of their own yet.
        self._suggested_base_url: str | None = None

    def compose(self) -> ComposeResult:
        node = self._node
        backend_type = cast(str, node.get("backend_type") or _KNOWN_BACKEND_TYPES[0])
        backend_type_options = list(_KNOWN_BACKEND_TYPES)
        if backend_type not in backend_type_options:
            backend_type_options.append(backend_type)

        base_url = str(node.get("base_url", ""))
        if not base_url:
            base_url = _DEFAULT_BASE_URLS.get(backend_type, "")
            self._suggested_base_url = base_url or None

        with Vertical(id="edit-dialog"):
            title = "Register new node" if self._mode == "register" else f"Edit {self._host_id}"
            yield Label(title)
            with VerticalScroll(id="form-body"):
                with Horizontal(classes="field-row"):
                    if self._mode == "register":
                        with Vertical(classes="field-col"):
                            yield Label("host_id")
                            yield Input(value="", id="host_id")
                    with Vertical(classes="field-col"):
                        yield Label("backend_type")
                        yield Select(
                            [(name, name) for name in backend_type_options],
                            value=backend_type,
                            allow_blank=False,
                            compact=True,
                            id="backend_type",
                        )
                    with Vertical(classes="field-col-wide"):
                        yield Label("base_url")
                        yield Input(value=base_url, id="base_url")
                yield Checkbox(
                    "Restrict routing to checked models",
                    value=node.get("allowed_models") is not None,
                    id="restrict-routing",
                    compact=True,
                )
                with Horizontal(classes="section-header"):
                    yield Label(
                        "Models: name | slots | context | aliases | allowed", id="models-heading"
                    )
                    yield Button("+ Add model", id="add-model", compact=True)
                yield Vertical(id="model-limits-rows", classes="mapping-rows")
            yield Static("", id="edit-error")
            with Horizontal(id="form-actions"):
                yield Button(
                    "Register" if self._mode == "register" else "Save",
                    id="save",
                    variant="primary",
                    compact=True,
                )
                yield Button("Cancel", id="cancel", compact=True)

    async def on_mount(self) -> None:
        self._sync_form_body_max_height()
        allowed_models = cast("list[str] | None", self._node.get("allowed_models"))
        model_limits = (
            cast("dict[str, dict[str, object]] | None", self._node.get("model_limits")) or {}
        )
        model_aliases = cast("dict[str, list[str]] | None", self._node.get("model_aliases")) or {}
        for name in dict.fromkeys([*(allowed_models or []), *model_limits, *model_aliases]):
            entry = model_limits.get(name) or {}
            slots = entry.get("max_concurrent_requests")
            ctx = entry.get("context_window")
            await self._add_limit_row(
                name,
                "" if slots is None else str(slots),
                "" if ctx is None else str(ctx),
                ", ".join(model_aliases.get(name, [])),
                allowed_models is None or name in allowed_models,
            )

    def on_resize(self) -> None:
        self._sync_form_body_max_height()

    def _sync_form_body_max_height(self) -> None:
        # Reserve rows for the dialog border, title, inline error line, and action buttons so
        # the body uses all remaining terminal height and only scrolls when it genuinely overflows.
        self.query_one("#form-body", VerticalScroll).styles.max_height = max(
            3, self.size.height - 8
        )

    async def _add_limit_row(
        self,
        name: str = "",
        max_concurrent: str = "",
        context_window: str = "",
        aliases: str = "",
        allowed: bool = True,
    ) -> None:
        self._limit_row_seq += 1
        await self.query_one("#model-limits-rows", Vertical).mount(
            Horizontal(
                Input(value=name, placeholder="model name", classes="limit-model"),
                Input(
                    value=max_concurrent,
                    placeholder="max slots",
                    classes="limit-max-concurrent",
                ),
                Input(
                    value=context_window,
                    placeholder="context window",
                    classes="limit-context-window",
                ),
                Input(value=aliases, placeholder="aliases", classes="model-aliases"),
                Checkbox("", value=allowed, classes="model-allowed", compact=True),
                Button("✕", classes="mapping-remove", compact=True),
                id=f"limit-row-{self._limit_row_seq}",
                classes="mapping-row limit-row",
            )
        )

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id != "backend_type":
            return

        base_url_input = self.query_one("#base_url", Input)
        # Only overwrite an auto-suggested value, never one the operator actually typed.
        if base_url_input.value.strip() and base_url_input.value != self._suggested_base_url:
            return

        backend_type = cast(str, event.value)
        suggestion = _DEFAULT_BASE_URLS.get(backend_type, "")
        base_url_input.value = suggestion
        self._suggested_base_url = suggestion or None

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "cancel":
            self.dismiss(None)
            return
        if event.button.id == "add-model":
            await self._add_limit_row()
            return
        if event.button.has_class("mapping-remove"):
            row = event.button.parent
            assert isinstance(row, Widget)
            await row.remove()
            return

        fields, error = self._collect_fields()
        if error is not None:
            self.query_one("#edit-error", Static).update(Text(error, style="bold red"))
            return
        self.dismiss(fields)

    def action_cancel(self) -> None:
        self.dismiss(None)

    def _collect_fields(self) -> tuple[dict[str, object], str | None]:
        base_url = self.query_one("#base_url", Input).value.strip()
        if not base_url:
            return {}, "base_url must not be empty"

        fields: dict[str, object] = {
            "backend_type": self.query_one("#backend_type", Select).value,
            "base_url": base_url,
        }

        if self._mode == "register":
            host_id = self.query_one("#host_id", Input).value.strip()
            if not host_id:
                return {}, "host_id must not be empty"
            fields["host_id"] = host_id

        model_limits, limits_error = self._collect_model_limits()
        if limits_error is not None:
            return {}, limits_error
        allowed: list[str] = []
        aliases: dict[str, list[str]] = {}
        for row in self.query_one("#model-limits-rows", Vertical).query(".limit-row"):
            name = row.query_one(".limit-model", Input).value.strip()
            raw_aliases = row.query_one(".model-aliases", Input).value.strip()
            if not name:
                if raw_aliases:
                    return {}, "model row is missing a model name"
                continue
            if row.query_one(".model-allowed", Checkbox).value:
                allowed.append(name)
            values = [alias.strip() for alias in raw_aliases.split(",") if alias.strip()]
            if values:
                aliases[name] = values
        restricted = self.query_one("#restrict-routing", Checkbox).value
        if restricted and not allowed:
            return {}, "Check at least one model or turn restriction off"
        fields["allowed_models"] = allowed if restricted else None
        fields["model_limits"] = model_limits or None
        fields["model_aliases"] = aliases or None
        if self._mode == "register":
            # Required node fallbacks: largest explicit override, or conservative defaults.
            fields["max_concurrent_requests"] = max(
                (
                    entry["max_concurrent_requests"]
                    for entry in model_limits.values()
                    if "max_concurrent_requests" in entry
                ),
                default=1,
            )
            fields["context_window"] = max(
                (
                    entry["context_window"]
                    for entry in model_limits.values()
                    if "context_window" in entry
                ),
                default=4096,
            )

        return fields, None

    def _collect_model_limits(self) -> tuple[dict[str, dict[str, int | bool]], str | None]:
        result: dict[str, dict[str, int | bool]] = {}
        existing = cast("dict[str, dict[str, object]] | None", self._node.get("model_limits")) or {}
        seen: set[str] = set()
        for row in self.query_one("#model-limits-rows", Vertical).query(".limit-row"):
            name = row.query_one(".limit-model", Input).value.strip()
            raw_slots = row.query_one(".limit-max-concurrent", Input).value.strip()
            raw_ctx = row.query_one(".limit-context-window", Input).value.strip()
            if not name:
                if raw_slots or raw_ctx:
                    return {}, "model_limits row is missing a model name"
                continue
            if name in seen:
                return {}, f'duplicate model name "{name}"'
            seen.add(name)
            autoload = existing.get(name, {}).get("autoload") is True
            if not raw_slots and not raw_ctx and not autoload:
                continue

            entry: dict[str, int | bool] = {}
            if autoload:
                entry["autoload"] = True
            if raw_slots:
                try:
                    slots = int(raw_slots)
                except ValueError:
                    return (
                        {},
                        f'"{name}" max_concurrent_requests must be a positive whole number',
                    )
                if slots <= 0:
                    return (
                        {},
                        f'"{name}" max_concurrent_requests must be a positive whole number',
                    )
                entry["max_concurrent_requests"] = slots
            if raw_ctx:
                try:
                    ctx = int(raw_ctx)
                except ValueError:
                    return (
                        {},
                        f'"{name}" context_window must be a positive whole number',
                    )
                if ctx <= 0:
                    return (
                        {},
                        f'"{name}" context_window must be a positive whole number',
                    )
                entry["context_window"] = ctx
            result[name] = entry
        return result, None


class RemoveNodeConfirmScreen(ModalScreen[bool]):
    """Confirms deregistration before it's sent, since it takes effect immediately."""

    BINDINGS = [("escape", "cancel", "Cancel")]
    CSS = """
    RemoveNodeConfirmScreen {
        align: center middle;
    }
    #confirm-dialog {
        width: 60;
        height: auto;
        border: round $error;
        padding: 1 2;
        background: $panel;
    }
    """

    def __init__(self, host_id: str) -> None:
        super().__init__()
        self._host_id = host_id

    def compose(self) -> ComposeResult:
        with Vertical(id="confirm-dialog"):
            yield Label(f"Remove {self._host_id}?")
            yield Static(
                "This deregisters the node from the orchestrator immediately. In-flight "
                "requests are not affected; new requests will no longer be routed here."
            )
            with Horizontal():
                yield Button("Remove", id="confirm", variant="error")
                yield Button("Cancel", id="cancel")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "confirm")

    def action_cancel(self) -> None:
        self.dismiss(False)


class DashboardApp(App[None]):
    TITLE = "llm-home-lab — Operator Dashboard"
    BINDINGS = [
        ("q", "quit", "Quit"),
        ("t", "toggle_timeline", "Slot timeline"),
        ("e", "edit_node", "Edit node"),
        ("n", "new_node", "New node"),
        ("x", "remove_node", "Remove node"),
        ("s", "cycle_sort", "Sort column"),
        ("r", "toggle_sort_direction", "Sort direction"),
        ("o", "clear_sort", "Manual order"),
        ("u", "move_node_up", "Move up"),
        ("d", "move_node_down", "Move down"),
        ("m", "toggle_model_charts", "Model charts"),
    ]
    CSS = """
    DataTable, #load-sparklines {
        border: round $accent;
        margin: 0 1;
        height: auto;
    }
    #banner {
        height: auto;
        padding: 0 1;
    }
    #nodes-toolbar {
        height: auto;
        margin: 0 1;
    }
    #nodes-toolbar Button {
        margin-right: 1;
    }
    LoadChart {
        height: 4;
        margin: 0 1;
    }
    .model-load-chart {
        height: 2;
    }
    .node-load-group, .model-load-group {
        height: auto;
    }
    """

    def __init__(
        self,
        client: DiagnosticsClient,
        interval_s: float = 2.0,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        super().__init__()
        self._client = client
        self._interval_s = interval_s
        self._clock = clock or (lambda: datetime.now(UTC))
        self._load_history: dict[str, list[LoadSample]] = {}
        self._model_load_history: dict[str, list[LoadSample]] = {}
        self._sparkline_ids: dict[str, str] = {}
        self._label_ids: dict[str, str] = {}
        self._node_group_ids: dict[str, str] = {}
        self._model_group_ids: dict[tuple[str, str], str] = {}
        self._model_sparkline_ids: dict[tuple[str, str], str] = {}
        self._model_label_ids: dict[tuple[str, str], str] = {}
        self._show_model_charts = True
        self._model_activity = ModelActivity()
        self._origin_colours = OriginColours()
        # The node whose charts give way to its slot timeline.
        self._timeline_host_id: str | None = None
        self._timeline_ids: dict[str, str] = {}
        self._poll_in_progress = False
        self._node_row_order: list[str] = []
        self._row_to_host_id: list[str] = []
        self._row_to_model_id: list[str | None] = []
        self._host_summary_row_index: dict[str, int] = {}
        self._sort_column: str | None = None
        self._sort_descending = False
        self._nodes_by_id: dict[str, dict[str, object]] = {}
        self._last_completions_total: dict[str, int] = {}
        self._last_model_completions_total: dict[tuple[str, str], int] = {}
        self._last_completions_total_at: datetime | None = None

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static("", id="banner")
        with Horizontal(id="nodes-toolbar"):
            yield Button("+ New Node", id="new-node-button")
            yield Button("✕ Remove Node", id="remove-node-button", variant="error")
        yield DataTable(id="nodes-table", zebra_stripes=True)
        yield TrafficTable(id="traffic-table")
        yield Vertical(id="load-sparklines")
        yield Footer()

    def on_mount(self) -> None:
        nodes_table = self.query_one("#nodes-table", DataTable)
        nodes_table.add_columns(
            "host_id",
            "status",
            "errors",
            "tasks/h",
            "tasks/h/slot",
            "backend_type",
            "last_seen",
            "reqs",
            "reqs/min",
            "avg_lat_ms",
            "prompt_tok",
            "compl_tok",
        )
        nodes_table.border_title = "Nodes"

        self.query_one("#load-sparklines", Vertical).border_title = "Node Load"

        self.set_interval(self._interval_s, self.poll)

    async def poll(self) -> None:
        # A slow or overlapping tick must never re-enter rendering: two concurrent passes
        # racing to mount the same not-yet-tracked node's sparkline group raises NoMatches,
        # and an unhandled exception here takes down the whole app (Textual's Timer._tick
        # always exits the app on a callback exception).
        if self._poll_in_progress:
            return
        self._poll_in_progress = True
        try:
            # Host status comes from the orchestrator's background health poller
            # (ORCHESTRATOR_HEALTH_POLL_INTERVAL_S); with it disabled, hosts stay "unknown"
            # until something else calls /health/ready.
            nodes, metrics_text, traffic = await asyncio.gather(
                self._client.list_nodes(),
                self._client.fetch_metrics_text(),
                self._client.list_traffic(),
                return_exceptions=True,
            )
            errors = [
                result
                for result in (nodes, metrics_text)
                if isinstance(result, DiagnosticsClientError)
            ]
            if errors:
                self._show_banner(_BANNER_MESSAGES.get(_pick_error(errors).kind, errors[0].kind))
                return

            self._show_banner("")
            now = self._clock()
            nodes_dict = cast("dict[str, object]", nodes)
            metrics_text_str = cast(str, metrics_text)
            # A gateway too old to report traffic, or one failed read, costs only these views.
            traffic_dict = traffic if isinstance(traffic, dict) else None
            self._render_nodes(nodes_dict, metrics_text_str, now)
            await self._render_load_sparklines(
                nodes_dict, parse_metrics_text(metrics_text_str), now, traffic_dict
            )
            self.query_one("#traffic-table", TrafficTable).show_traffic(
                traffic_dict, self._timeline_host_id, self._origin_colours
            )
        except Exception:
            logger.exception("dashboard render failed for this poll cycle")
            self._show_banner("dashboard render error, retrying")
        finally:
            self._poll_in_progress = False

    def _show_banner(self, message: str) -> None:
        text = Text(message, style="bold red") if message else Text("")
        self.query_one("#banner", Static).update(text)

    def _selected_host_id(self) -> str | None:
        table = self.query_one("#nodes-table", DataTable)
        if table.row_count and 0 <= table.cursor_row < len(self._row_to_host_id):
            return self._row_to_host_id[table.cursor_row]
        return None

    def _render_nodes(self, nodes: dict[str, object], metrics_text: str, now: datetime) -> None:
        table = self.query_one("#nodes-table", DataTable)
        selected_host_id = self._selected_host_id()
        selected_model_id = (
            self._row_to_model_id[table.cursor_row]
            if selected_host_id is not None and table.cursor_row < len(self._row_to_model_id)
            else None
        )
        selected_row = None
        table.clear()
        self._node_row_order = []
        self._row_to_host_id = []
        self._row_to_model_id = []
        self._host_summary_row_index = {}
        self._nodes_by_id = {}
        parsed = parse_metrics_text(metrics_text)
        completions_rate_per_s = compute_token_rates(
            previous=self._last_completions_total,
            previous_at=self._last_completions_total_at,
            current=parsed.host_completions_total,
            now=now,
        )
        previous_model_completions = self._last_model_completions_total
        previous_at = self._last_completions_total_at
        self._last_completions_total = dict(parsed.host_completions_total)
        self._last_model_completions_total = dict(parsed.host_model_completions_total)
        self._last_completions_total_at = now

        hosts = cast("list[dict[str, object]]", nodes.get("nodes", []))
        self._model_activity.keep_hosts({cast(str, host["host_id"]) for host in hosts})
        for host in self._display_order(hosts, parsed, completions_rate_per_s):
            host_id = cast(str, host["host_id"])
            health = cast("dict[str, object]", host.get("health") or {})
            rate_per_s = completions_rate_per_s.get(host_id)
            all_model_rows = _node_model_rows(host, parsed)
            for row in all_model_rows:
                completions, previous_completions = (
                    sum(_recorded(series, host_id, row.counted_names))
                    for series in (parsed.host_model_completions_total, previous_model_completions)
                )
                self._model_activity.observe(
                    host_id,
                    row.model_id,
                    state=row.state,
                    has_traffic=row.in_flight > 0 or completions > previous_completions,
                    at=now,
                )
            # A loaded model still holds the node's memory and a failing one needs attention, so
            # only unloaded models leave the table when they go idle.
            model_rows = [
                row
                for row in all_model_rows
                if row.state != RouterModelStatus.UNLOADED
                or row.recent_failures
                or not self._model_activity.is_idle(host_id, row.model_id, now)
            ]
            self._host_summary_row_index[host_id] = len(self._row_to_host_id)
            slots = _node_effective_slots(host)
            throughput = host.get("throughput")
            tasks = throughput.get("tasks_per_hour") if isinstance(throughput, dict) else None
            per_slot = (
                tasks / slots
                if isinstance(tasks, int | float) and isinstance(slots, int) and slots > 0
                else None
            )
            table.add_row(
                host_id,
                _styled_node_status(
                    host["status"],
                    host["in_flight"],
                    slots,
                    host.get("lease"),
                ),
                _styled_node_failures(health.get("recent_failures"), all_model_rows),
                _format_tasks_per_hour(host.get("throughput"), "tasks_per_hour"),
                _format_tasks_per_hour({"value": per_slot}, "value"),
                _backend_label(host),
                host["last_seen"],
                str(parsed.host_completions_total.get(host_id, 0)),
                "—" if rate_per_s is None else f"{rate_per_s * 60:.1f}/min",
                _format_avg_metric(parsed.host_latency_ms_avg.get(host_id)),
                _format_avg_min_max(
                    parsed.host_prompt_tokens_avg.get(host_id),
                    parsed.host_prompt_tokens_min.get(host_id),
                    parsed.host_prompt_tokens_max.get(host_id),
                ),
                _format_avg_min_max(
                    parsed.host_completion_tokens_avg.get(host_id),
                    parsed.host_completion_tokens_min.get(host_id),
                    parsed.host_completion_tokens_max.get(host_id),
                ),
            )
            self._node_row_order.append(host_id)
            self._row_to_host_id.append(host_id)
            self._row_to_model_id.append(None)
            self._nodes_by_id[host_id] = host

            for idx, mrow in enumerate(model_rows):
                names = mrow.counted_names
                model_completions = parsed.host_model_completions_total
                reqs = sum(_recorded(model_completions, host_id, names))
                # Both polls are summed over the names the row has now, so a shared alias that
                # moved here with a model switch does not read as a burst of chats.
                previous_reqs = _recorded(previous_model_completions, host_id, names)
                m_rate = compute_token_rates(
                    previous={mrow.model_id: sum(previous_reqs)} if previous_reqs else {},
                    previous_at=previous_at,
                    current={mrow.model_id: reqs},
                    now=now,
                )[mrow.model_id]
                table.add_row(
                    "",
                    _styled_model_row_status(
                        mrow,
                        is_last=idx == len(model_rows) - 1,
                        host_status=host["status"],
                    ),
                    _styled_failure_count(mrow.recent_failures),
                    _format_tasks_per_hour(mrow.throughput, "tasks_per_hour"),
                    _format_tasks_per_hour(mrow.throughput, "tasks_per_hour_per_slot"),
                    mrow.engine,
                    "",
                    str(reqs),
                    "—" if m_rate is None else f"{m_rate * 60:.1f}/min",
                    _format_avg_metric(
                        _combined_avg(
                            parsed.host_model_latency_ms_avg, model_completions, host_id, names
                        )
                    ),
                    _format_combined_tokens(
                        parsed.host_model_prompt_tokens_avg,
                        parsed.host_model_prompt_tokens_min,
                        parsed.host_model_prompt_tokens_max,
                        model_completions,
                        host_id,
                        names,
                    ),
                    _format_combined_tokens(
                        parsed.host_model_completion_tokens_avg,
                        parsed.host_model_completion_tokens_min,
                        parsed.host_model_completion_tokens_max,
                        model_completions,
                        host_id,
                        names,
                    ),
                )
                if (host_id, mrow.model_id) == (selected_host_id, selected_model_id):
                    selected_row = len(self._row_to_host_id)
                self._row_to_host_id.append(host_id)
                self._row_to_model_id.append(mrow.model_id)

        if selected_host_id in self._host_summary_row_index:
            table.move_cursor(
                row=selected_row
                if selected_row is not None
                else self._host_summary_row_index[selected_host_id]
            )
        self._update_nodes_title()

    def _display_order(
        self,
        hosts: list[dict[str, object]],
        parsed: ParsedMetrics,
        rates_per_s: dict[str, float | None],
    ) -> list[dict[str, object]]:
        # /v1/nodes already returns the persisted manual order; a column sort is a session-only
        # view layered on top of it.
        if self._sort_column is None:
            return hosts

        by_id = {cast(str, host["host_id"]): host for host in hosts}
        column = self._sort_column
        keyed: list[tuple[str, object]] = []
        for host_id, host in by_id.items():
            value: object
            if column == "node":
                value = host_id.lower()
            elif column == "status":
                value = str(host["status"])
            elif column == "reqs/min":
                value = rates_per_s.get(host_id)
            elif column == "avg latency":
                value = parsed.host_latency_ms_avg.get(host_id)
            else:
                prompt = parsed.host_prompt_tokens_avg.get(host_id)
                completion = parsed.host_completion_tokens_avg.get(host_id)
                value = (
                    None
                    if prompt is None and completion is None
                    else (prompt or 0) + (completion or 0)
                )
            keyed.append((host_id, value))
        return [by_id[host_id] for host_id, _ in _sort_missing_last(keyed, self._sort_descending)]

    def _update_nodes_title(self) -> None:
        title = "Nodes"
        if self._sort_column is not None:
            arrow = "↓" if self._sort_descending else "↑"
            title = f"Nodes — sorted by {self._sort_column} {arrow}"
        self.query_one("#nodes-table", DataTable).border_title = title

    async def _rerender(self) -> None:
        # Re-fetch rather than re-render cached data so rates and the sparklines stay consistent.
        await self.poll()

    async def action_cycle_sort(self) -> None:
        if self._sort_column is None:
            self._sort_column = _SORT_COLUMNS[0]
        else:
            index = _SORT_COLUMNS.index(self._sort_column) + 1
            self._sort_column = _SORT_COLUMNS[index] if index < len(_SORT_COLUMNS) else None
        await self._rerender()

    async def action_toggle_sort_direction(self) -> None:
        self._sort_descending = not self._sort_descending
        await self._rerender()

    async def action_clear_sort(self) -> None:
        self._sort_column = None
        self._sort_descending = False
        await self._rerender()

    async def action_move_node_up(self) -> None:
        await self._move_selected_node(-1)

    async def action_move_node_down(self) -> None:
        await self._move_selected_node(1)

    async def action_toggle_model_charts(self) -> None:
        self._show_model_charts = not self._show_model_charts
        await self._rerender()

    async def action_toggle_timeline(self) -> None:
        """Show the selected node's slot timeline, or its charts when it shows already."""
        selected = self._selected_host_id()
        self._timeline_host_id = None if selected == self._timeline_host_id else selected
        await self._rerender()

    async def _move_selected_node(self, step: int) -> None:
        table = self.query_one("#nodes-table", DataTable)
        # Moving only means something in the manual order; a column sort is a throwaway view.
        if self._sort_column is not None or table.row_count == 0:
            return
        selected_host_id = self._selected_host_id()
        if selected_host_id is None or selected_host_id not in self._node_row_order:
            return
        index = self._node_row_order.index(selected_host_id)
        target = index + step
        if not 0 <= target < len(self._node_row_order):
            return

        order = list(self._node_row_order)
        order[index], order[target] = order[target], order[index]
        try:
            # Write the whole order, not just the swapped pair, so unpositioned nodes get
            # explicit positions and the persisted order matches what the operator sees.
            for position, host_id in enumerate(order):
                if self._nodes_by_id[host_id].get("position") != position:
                    await self._client.update_node(host_id, {"position": position})
        except DiagnosticsClientError as exc:
            self._show_banner(_BANNER_MESSAGES.get(exc.kind, exc.kind))
            return
        await self.poll()
        if selected_host_id in self._host_summary_row_index:
            table.move_cursor(row=self._host_summary_row_index[selected_host_id])

    def action_edit_node(self) -> None:
        host_id = self._selected_host_id()
        if host_id is None:
            return
        node = self._nodes_by_id[host_id]

        async def handle_result(fields: dict[str, object] | None) -> None:
            if fields is None:
                return
            try:
                await self._client.update_node(host_id, fields)
            except DiagnosticsClientError as exc:
                self._show_banner(_BANNER_MESSAGES.get(exc.kind, exc.kind))
                return
            await self.poll()

        self.push_screen(NodeFormScreen(mode="edit", host_id=host_id, node=node), handle_result)

    def action_new_node(self) -> None:
        async def handle_result(fields: dict[str, object] | None) -> None:
            if fields is None:
                return
            try:
                await self._client.register_node(fields)
            except DiagnosticsClientError as exc:
                self._show_banner(_BANNER_MESSAGES.get(exc.kind, exc.kind))
                return
            await self.poll()

        self.push_screen(NodeFormScreen(mode="register", host_id="", node={}), handle_result)

    def action_remove_node(self) -> None:
        host_id = self._selected_host_id()
        if host_id is None:
            return

        async def handle_result(confirmed: bool | None) -> None:
            if not confirmed:
                return
            try:
                await self._client.deregister_node(host_id)
            except DiagnosticsClientError as exc:
                self._show_banner(_BANNER_MESSAGES.get(exc.kind, exc.kind))
                return
            await self.poll()

        self.push_screen(RemoveNodeConfirmScreen(host_id), handle_result)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "new-node-button":
            self.action_new_node()
        elif event.button.id == "remove-node-button":
            self.action_remove_node()

    def _window_model_ids(self, host_id: str, now: datetime) -> set[str]:
        """The non-idle models with at least one observation inside the retained window.

        The history keeps a series for up to DEFAULT_MAX_POINTS samples after its last
        observation. A loaded model is observed on every poll even with no chats, so idle models
        are left out here; their series stay and are drawn again when traffic returns.
        """
        prefix = f"{host_id}\x00"
        return {
            key[len(prefix) :]
            for key, samples in self._model_load_history.items()
            if key.startswith(prefix)
            and any(sample.ratio is not None for sample in samples)
            and not self._model_activity.is_idle(host_id, key[len(prefix) :], now)
        }

    def _draw_chart(self, chart: LoadChart, samples: list[LoadSample]) -> None:
        chart.data = cast("list[float]", [sample.ratio for sample in samples])

    async def _render_load_sparklines(
        self,
        nodes: dict[str, object],
        parsed: ParsedMetrics,
        now: datetime,
        traffic: dict[str, object] | None,
    ) -> None:
        ratios: dict[str, float] = {}
        origins: dict[str, OriginCounts] = {}
        model_ratios: dict[str, float] = {}
        hosts: dict[str, dict[str, object]] = {}
        for host in cast("list[dict[str, object]]", nodes.get("nodes", [])):
            host_id = cast(str, host["host_id"])
            hosts[host_id] = host
            max_concurrent = cast(int, _node_effective_slots(host)) or 1
            ratios[host_id] = cast(int, host["in_flight"]) / max_concurrent
            origins[host_id] = origin_counts(host)

            if self._show_model_charts:
                for row in _chart_model_rows(host, parsed):
                    m_key = f"{host_id}\x00{row.model_id}"
                    m_max = row.max_concurrent or 1
                    model_ratios[m_key] = row.in_flight / m_max

        history = update_load_history(
            {**self._load_history, **self._model_load_history},
            {**ratios, **model_ratios},
            now=now,
        )
        self._load_history = {key: points for key, points in history.items() if "\x00" not in key}
        self._model_load_history = {key: points for key, points in history.items() if "\x00" in key}

        chats = _traffic_entries(traffic)
        self._origin_colours.show(
            sorted(
                {label for counts in origins.values() for label, _ in counts}
                | {origin_label(chat.get("origin")) for chat in chats}
            )
        )
        if self._timeline_host_id not in ratios or traffic is None:
            self._timeline_host_id = None

        # Visibility is decided after the history update so a model that first appears this poll
        # already counts towards the window its own sub-charts are gated on.
        chart_rows_by_host: dict[str, list[_ModelRow]] = {}
        for host_id in ratios:
            if self._show_model_charts and host_id != self._timeline_host_id:
                chart_rows_by_host[host_id] = _model_chart_rows(
                    hosts[host_id], parsed, self._window_model_ids(host_id, now)
                )
            else:
                chart_rows_by_host[host_id] = []

        container = self.query_one("#load-sparklines", Vertical)
        for stale_host_id in [hid for hid in self._node_group_ids if hid not in ratios]:
            stale_group_id = self._node_group_ids.pop(stale_host_id)
            self._sparkline_ids.pop(stale_host_id, None)
            self._label_ids.pop(stale_host_id, None)
            self._timeline_ids.pop(stale_host_id, None)
            for key in [k for k in self._model_group_ids if k[0] == stale_host_id]:
                self._model_group_ids.pop(key, None)
                self._model_sparkline_ids.pop(key, None)
                self._model_label_ids.pop(key, None)
            await self.query_one(f"#{stale_group_id}").remove()

        mounted_model_keys = {
            (host_id, row.model_id) for host_id, rows in chart_rows_by_host.items() for row in rows
        }
        for stale_key in [k for k in self._model_group_ids if k not in mounted_model_keys]:
            stale_model_group_id = self._model_group_ids.pop(stale_key)
            self._model_sparkline_ids.pop(stale_key, None)
            self._model_label_ids.pop(stale_key, None)
            await self.query_one(f"#{stale_model_group_id}").remove()

        used_ids = (
            set(self._node_group_ids.values())
            | set(self._sparkline_ids.values())
            | set(self._label_ids.values())
            | set(self._timeline_ids.values())
            | set(self._model_group_ids.values())
            | set(self._model_sparkline_ids.values())
            | set(self._model_label_ids.values())
        )
        for host_id in ratios:
            if host_id not in self._node_group_ids:
                load_id = _sparkline_widget_id(host_id, "load", used_ids)
                group_id = _sparkline_widget_id(host_id, "group", used_ids)
                label_id = _sparkline_widget_id(host_id, "label", used_ids)
                timeline_id = _sparkline_widget_id(host_id, "timeline", used_ids)
                self._label_ids[host_id] = label_id
                self._timeline_ids[host_id] = timeline_id
                self._sparkline_ids[host_id] = load_id
                self._node_group_ids[host_id] = group_id
                await container.mount(
                    Vertical(
                        Label(_load_label(hosts[host_id]), id=label_id),
                        LoadChart(id=load_id),
                        SlotTimeline(id=timeline_id),
                        id=group_id,
                        classes="node-load-group",
                    )
                )
            label = _load_label(hosts[host_id])
            shows_timeline = host_id == self._timeline_host_id
            # Only the timeline is coloured by origin; the charts' colours always mean load.
            if shows_timeline:
                label.append_text(self._origin_colours.legend(origins[host_id]))
            else:
                label.append_text(origin_text(origins[host_id]))
            self.query_one(f"#{self._label_ids[host_id]}", Label).update(label)
            chart = self.query_one(f"#{self._sparkline_ids[host_id]}", LoadChart)
            chart.display = not shows_timeline
            self._draw_chart(chart, self._load_history[host_id])
            timeline = self.query_one(f"#{self._timeline_ids[host_id]}", SlotTimeline)
            timeline.display = shows_timeline
            if shows_timeline and traffic is not None:
                timeline.show(
                    [
                        timeline_chat(chat, origin_label(chat.get("origin")))
                        for chat in chats
                        if chat.get("node") == host_id
                    ],
                    at=datetime.fromisoformat(str(traffic["at"])),
                    slots=_int_value(_node_effective_slots(hosts[host_id])),
                    colour_of=self._origin_colours.colour,
                )

            group_widget = self.query_one(f"#{self._node_group_ids[host_id]}", Vertical)
            chart_rows = chart_rows_by_host[host_id]
            for idx, row in enumerate(chart_rows):
                m_tuple = (host_id, row.model_id)
                is_last = idx == len(chart_rows) - 1
                m_label = _model_load_label(row, hosts[host_id]["status"], is_last=is_last)
                if m_tuple not in self._model_group_ids:
                    composite = f"{host_id}_{row.model_id}"
                    m_group_id = _sparkline_widget_id(composite, "mgroup", used_ids)
                    m_label_id = _sparkline_widget_id(composite, "mlabel", used_ids)
                    m_load_id = _sparkline_widget_id(composite, "mload", used_ids)
                    self._model_group_ids[m_tuple] = m_group_id
                    self._model_label_ids[m_tuple] = m_label_id
                    self._model_sparkline_ids[m_tuple] = m_load_id
                    await group_widget.mount(
                        Vertical(
                            Label(m_label, id=m_label_id, classes="model-load-label"),
                            LoadChart(id=m_load_id, classes="model-load-chart"),
                            id=m_group_id,
                            classes="model-load-group",
                        )
                    )
                self.query_one(f"#{self._model_label_ids[m_tuple]}", Label).update(m_label)
                # A default-loaded model the node has never reported has no series yet; its
                # chart stays empty until the node loads the model and samples start.
                samples = self._model_load_history.get(f"{host_id}\x00{row.model_id}", [])
                self._draw_chart(
                    self.query_one(f"#{self._model_sparkline_ids[m_tuple]}", LoadChart), samples
                )

            # New sub-charts mount at the end and rows re-sort as models change state, so the
            # groups are put back in row order for the ├─/└─ branches to connect.
            wanted_groups = [self._model_group_ids[(host_id, row.model_id)] for row in chart_rows]
            model_groups = list(group_widget.query_children(".model-load-group"))
            if [group.id for group in model_groups] != wanted_groups:
                for m_group_id in wanted_groups:
                    group_widget.move_child(
                        group_widget.query_one(f"#{m_group_id}"),
                        after=len(group_widget.children) - 1,
                    )

        # Keep the groups in the same order as the Nodes table rows.
        displayed = [hid for hid in self._node_row_order if hid in self._node_group_ids]
        mounted = [child.id for child in container.children]
        wanted = [self._node_group_ids[hid] for hid in displayed]
        if mounted != wanted:
            for index, group_id in enumerate(wanted):
                container.move_child(self.query_one(f"#{group_id}"), before=index)


def run(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="TUI operator dashboard")
    parser.add_argument(
        "--base-url", default=os.environ.get("ORCHESTRATOR_BASE_URL", "http://localhost:8080")
    )
    parser.add_argument(
        "--api-key",
        help="readable in the process list; prefer ORCHESTRATOR_API_KEY "
        f"or ~/.config/llm-home-lab/{CLIENT_ID}.key",
    )
    parser.add_argument("--interval", type=float, default=2.0)
    args = parser.parse_args(argv)

    try:
        api_key = args.api_key or client_api_key(CLIENT_ID, os.environ)
    except ClientKeyError as error:
        print(f"error: {error}", file=sys.stderr)
        raise SystemExit(1) from None
    if not api_key:
        print(
            "error: an API key is required (--api-key, ORCHESTRATOR_API_KEY or "
            f"~/.config/llm-home-lab/{CLIENT_ID}.key)",
            file=sys.stderr,
        )
        raise SystemExit(1)

    client = OrchestratorDiagnosticsClient(base_url=args.base_url, api_key=api_key)
    app = DashboardApp(client=client, interval_s=args.interval)
    app.run()


if __name__ == "__main__":
    run()
