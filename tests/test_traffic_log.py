from datetime import UTC, datetime, timedelta

from llm_home_lab.observability.activity_log import declared_label
from llm_home_lab.observability.traffic_log import TrafficLog

T0 = datetime(2026, 1, 1, tzinfo=UTC)


def _send(log, send_id, *, node="n1", at=T0, origin="production", model="m", client="facts"):
    log.chat_sent(
        send_id, at=at, node=node, model=model, client=client, origin=origin, task=f"task {send_id}"
    )


def test_a_chat_takes_the_lowest_slot_free_on_its_node():
    log = TrafficLog()
    _send(log, "a")
    _send(log, "b")
    _send(log, "elsewhere", node="n2")
    log.send_ended("a", at=T0)

    _send(log, "c", at=T0 + timedelta(seconds=1))

    assert {(e.task, e.node, e.slot) for e in log.active()} == {
        ("task b", "n1", 2),
        ("task elsewhere", "n2", 1),
        ("task c", "n1", 1),
    }


def test_ending_an_unknown_or_ended_send_changes_nothing():
    log = TrafficLog()
    _send(log, "a")
    log.send_ended("a", at=T0)

    log.send_ended("a", at=T0 + timedelta(seconds=5))
    log.send_ended("never sent", at=T0)

    assert [entry.ended_at for entry in log.ended(since=T0)] == [T0]


def test_summary_groups_by_sender_and_model_and_forgets_old_chats():
    log = TrafficLog()
    _send(log, "old")
    log.send_ended("old", at=T0)
    now = T0 + timedelta(minutes=11)
    _send(log, "a", at=now - timedelta(seconds=30), origin="dev:x")
    _send(log, "b", at=now - timedelta(seconds=10), origin="dev:x")
    _send(log, "c", at=now - timedelta(seconds=9), origin=None)
    log.send_ended("c", at=now)

    summary = log.summary(at=now)

    assert summary == [
        {
            "client": "facts",
            "origin": "dev:x",
            "model": "m",
            "in_flight": 2,
            "ended": 0,
            "oldest_s": 30.0,
        },
        {
            "client": "facts",
            "origin": None,
            "model": "m",
            "in_flight": 0,
            "ended": 1,
            "oldest_s": None,
        },
    ]


def test_declared_label_is_bounded_and_printable():
    assert declared_label(None) is None
    assert declared_label(" \t ") is None
    assert declared_label(" dev:a\x1b[31mb ") == "dev:a[31mb"
    assert len(declared_label("x" * 500)) == 128
