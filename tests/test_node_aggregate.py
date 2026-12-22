"""A node keeps its chats within its slot count, and the fleet keeps nodes in memory and saves
their registrations through a node repository (ADR 0035)."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from llm_home_lab.fleet.changes import wait_for_change
from llm_home_lab.fleet.fleet import Fleet
from llm_home_lab.registry.models import (
    HostCapabilities,
    HostCapacity,
    HostNotRegisteredError,
    ModelLimits,
    Node,
    NoFreeSlotError,
    NoSlotHeldError,
)

AT = datetime(2026, 12, 22, 9, 0, tzinfo=UTC)


def _capabilities(**limits: ModelLimits) -> HostCapabilities:
    return HostCapabilities(
        backend_type="plain",
        context_window=8192,
        base_url="http://node-a.example:8080",
        model_limits=limits or None,
    )


def _node(slots: int, **limits: ModelLimits) -> Node:
    return Node(
        host_id="node-a",
        capabilities=_capabilities(**limits),
        capacity=HostCapacity(max_concurrent_requests=slots),
        in_flight=0,
        last_seen=AT,
    )


class _MemoryRepository:
    """Registrations kept in a dict, with every write recorded in order."""

    def __init__(self, *saved: Node) -> None:
        self.saved = {node.host_id: node for node in saved}
        self.writes: list[tuple[str, str]] = []
        self.flushes = 0

    def load_hosts(self) -> list[Node]:
        return list(self.saved.values())

    def upsert(
        self,
        host_id: str,
        capabilities: HostCapabilities,
        capacity: HostCapacity,
        last_seen: datetime,
    ) -> None:
        self.writes.append(("upsert", host_id))

    def update_last_seen(self, host_id: str, last_seen: datetime) -> None:
        self.writes.append(("last_seen", host_id))

    def delete(self, host_id: str) -> None:
        self.writes.append(("delete", host_id))

    async def flush(self) -> None:
        self.flushes += 1


def test_a_node_reserves_slots_up_to_its_slot_count_and_refuses_one_more() -> None:
    node = _node(slots=2)
    node.reserve_slot()
    node.reserve_slot()

    with pytest.raises(NoFreeSlotError, match="'node-a' has no free slot"):
        node.reserve_slot()

    assert node.in_flight == 2
    assert not node.has_free_slot()


def test_a_model_with_fewer_slots_than_the_node_is_held_to_its_own_count() -> None:
    node = _node(slots=4, heavy=ModelLimits(max_concurrent_requests=1))
    node.reserve_slot("heavy")

    with pytest.raises(NoFreeSlotError, match="for model 'heavy'"):
        node.reserve_slot("heavy")

    assert (node.in_flight, node.in_flight_by_model) == (1, {"heavy": 1})
    assert node.has_free_slot()


def test_a_model_with_more_slots_than_the_node_may_use_them_all() -> None:
    node = _node(slots=1, fast=ModelLimits(max_concurrent_requests=2))
    node.reserve_slot("fast")

    node.reserve_slot("fast")

    assert (node.in_flight, node.in_flight_by_model) == (2, {"fast": 2})
    assert not node.has_free_slot("fast")


def test_a_freed_slot_can_be_reserved_again() -> None:
    node = _node(slots=1)
    node.reserve_slot("model")
    node.release_slot("model")

    node.reserve_slot("model")

    assert (node.in_flight, node.in_flight_by_model) == (1, {"model": 1})


def test_giving_back_the_last_slot_of_a_model_forgets_the_model() -> None:
    node = _node(slots=2)
    node.reserve_slot("model")

    node.release_slot("model")

    assert (node.in_flight, node.in_flight_by_model) == (0, {})


def test_a_node_refuses_to_give_back_a_slot_it_does_not_hold() -> None:
    node = _node(slots=1)

    with pytest.raises(NoSlotHeldError, match="'node-a' holds no slot to give back"):
        node.release_slot()

    assert node.in_flight == 0


def test_a_node_refuses_to_give_back_a_model_slot_taken_for_another_model() -> None:
    node = _node(slots=2)
    node.reserve_slot("first")

    with pytest.raises(NoSlotHeldError, match="for model 'second'"):
        node.release_slot("second")

    assert (node.in_flight, node.in_flight_by_model) == (1, {"first": 1})


def test_the_fleet_starts_from_the_saved_nodes() -> None:
    repository = _MemoryRepository(_node(slots=1))

    fleet = Fleet(repository)

    assert [node.host_id for node in fleet.hosts()] == ["node-a"]
    assert fleet.in_flight("node-a") == 0


def test_the_fleet_saves_registrations_and_removals_but_not_slots() -> None:
    repository = _MemoryRepository()
    fleet = Fleet(repository)
    fleet.register("node-a", _capabilities(), HostCapacity(max_concurrent_requests=2), AT)

    fleet.acquire_slot_for_model("node-a", "model")
    fleet.release_owned_slot("node-a", fleet.get("node-a").registration_id, "model")
    fleet.deregister("node-a")

    assert repository.writes == [("upsert", "node-a"), ("delete", "node-a")]
    with pytest.raises(HostNotRegisteredError):
        fleet.get("node-a")


def test_the_fleet_saves_a_heartbeat_only_once_the_saved_one_is_a_minute_old() -> None:
    repository = _MemoryRepository()
    fleet = Fleet(repository)
    fleet.register("node-a", _capabilities(), HostCapacity(max_concurrent_requests=1), AT)

    fleet.heartbeat("node-a", AT + timedelta(seconds=59))
    fleet.heartbeat("node-a", AT + timedelta(seconds=60))

    assert repository.writes == [("upsert", "node-a"), ("last_seen", "node-a")]
    assert fleet.get("node-a").last_seen == AT + timedelta(seconds=60)


def test_registering_again_keeps_the_chats_the_node_runs() -> None:
    fleet = Fleet(_MemoryRepository())
    fleet.register("node-a", _capabilities(), HostCapacity(max_concurrent_requests=2), AT)
    fleet.acquire_slot_for_model("node-a", "model")
    registration = fleet.get("node-a").registration_id

    fleet.register("node-a", _capabilities(), HostCapacity(max_concurrent_requests=1), AT)

    node = fleet.get("node-a")
    assert (node.in_flight, node.in_flight_by_model) == (1, {"model": 1})
    assert node.registration_id is registration
    assert not node.has_free_slot("model")


def test_the_fleet_refuses_a_slot_past_the_model_count_and_keeps_its_counts() -> None:
    fleet = Fleet(_MemoryRepository())
    fleet.register("node-a", _capabilities(), HostCapacity(max_concurrent_requests=1), AT)
    fleet.acquire_slot_for_model("node-a", "model")

    with pytest.raises(NoFreeSlotError):
        fleet.acquire_slot_for_model("node-a", "model")

    node = fleet.get("node-a")
    assert (node.in_flight, node.in_flight_by_model) == (1, {"model": 1})


def test_the_fleet_refuses_a_slot_on_a_node_it_does_not_know() -> None:
    fleet = Fleet(_MemoryRepository())

    with pytest.raises(KeyError):
        fleet.acquire_slot_for_model("node-a", "model")


def test_a_slot_of_a_replaced_registration_is_not_given_back() -> None:
    fleet = Fleet(_MemoryRepository())
    fleet.register("node-a", _capabilities(), HostCapacity(max_concurrent_requests=1), AT)
    fleet.acquire_slot_for_model("node-a", "model")

    fleet.release_owned_slot("node-a", object(), "model")

    assert fleet.in_flight("node-a") == 1


async def test_the_fleet_flushes_its_repository() -> None:
    repository = _MemoryRepository()
    fleet = Fleet(repository)

    await fleet.flush()

    assert repository.flushes == 1


@pytest.mark.parametrize(
    "change",
    [
        lambda fleet: fleet.release_owned_slot(
            "node-a", fleet.get("node-a").registration_id, "model"
        ),
        lambda fleet: fleet.register(
            "node-b", _capabilities(), HostCapacity(max_concurrent_requests=1), AT
        ),
        lambda fleet: fleet.deregister("node-a"),
    ],
    ids=["slot freed", "node registered", "node removed"],
)
async def test_the_fleet_wakes_a_waiter_when_a_slot_or_a_node_changes(change) -> None:
    fleet = Fleet(_MemoryRepository())
    fleet.register("node-a", _capabilities(), HostCapacity(max_concurrent_requests=1), AT)
    fleet.acquire_slot_for_model("node-a", "model")
    waiter = asyncio.create_task(wait_for_change([fleet.changes], timeout=30.0))
    await asyncio.sleep(0)

    change(fleet)

    # The waiter would sleep for 30 seconds if the change did not wake it.
    await asyncio.wait_for(waiter, timeout=1.0)
