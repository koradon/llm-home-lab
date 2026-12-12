from datetime import UTC, datetime, timedelta

from llm_home_lab.tui.load_history import LoadSample, update_load_history

T0 = datetime(2026, 1, 1, tzinfo=UTC)


def test_first_observation_starts_a_single_point_history():
    history = update_load_history(history={}, current_ratios={"host-a": 0.5}, now=T0)

    assert history == {"host-a": [LoadSample(at=T0, ratio=0.5)]}


def test_next_observation_appends_to_existing_history():
    history = {"host-a": [LoadSample(at=T0, ratio=0.5)]}
    history = update_load_history(history, {"host-a": 0.8}, now=T0 + timedelta(seconds=2))

    assert history == {
        "host-a": [
            LoadSample(at=T0, ratio=0.5),
            LoadSample(at=T0 + timedelta(seconds=2), ratio=0.8),
        ]
    }


def test_missing_and_late_series_share_the_poll_axis():
    history = {
        "host-a": [LoadSample(at=T0, ratio=0.5)],
        "host-b": [LoadSample(at=T0, ratio=0.1)],
    }
    history = update_load_history(
        history,
        {"host-a": 0.6, "host-c": 0.9},
        now=T0 + timedelta(seconds=2),
    )

    assert history == {
        "host-a": [
            LoadSample(at=T0, ratio=0.5),
            LoadSample(at=T0 + timedelta(seconds=2), ratio=0.6),
        ],
        "host-b": [
            LoadSample(at=T0, ratio=0.1),
            LoadSample(at=T0 + timedelta(seconds=2), ratio=None),
        ],
        "host-c": [
            LoadSample(at=None, ratio=None),
            LoadSample(at=T0 + timedelta(seconds=2), ratio=0.9),
        ],
    }


def test_samples_keep_the_poll_time_they_were_observed_at():
    history: dict[str, list[LoadSample]] = {}
    for step, ratio in enumerate((0.5, 0.25, 0.0)):
        history = update_load_history(
            history,
            {"host-a": ratio},
            now=T0 + timedelta(seconds=2 * step),
        )

    assert [sample.at for sample in history["host-a"]] == [
        T0,
        T0 + timedelta(seconds=2),
        T0 + timedelta(seconds=4),
    ]
    assert [sample.ratio for sample in history["host-a"]] == [0.5, 0.25, 0.0]


def test_history_is_truncated_to_max_points():
    history = {
        "host-a": [
            LoadSample(at=T0, ratio=0.1),
            LoadSample(at=T0, ratio=0.2),
            LoadSample(at=T0, ratio=0.3),
        ]
    }
    history = update_load_history(
        history, {"host-a": 0.4}, now=T0 + timedelta(seconds=6), max_points=3
    )

    assert history == {
        "host-a": [
            LoadSample(at=T0, ratio=0.2),
            LoadSample(at=T0, ratio=0.3),
            LoadSample(at=T0 + timedelta(seconds=6), ratio=0.4),
        ]
    }


def test_retired_node_and_model_series_expire_after_their_last_observation():
    history = {
        "host-a": [LoadSample(at=T0, ratio=0.0)],
        "host-a\x00model": [LoadSample(at=T0, ratio=0.5)],
        "host-b": [LoadSample(at=T0, ratio=0.2)],
    }

    history = update_load_history(
        history, {"host-b": 0.3}, now=T0 + timedelta(seconds=2), max_points=2
    )
    assert history == {
        "host-a": [
            LoadSample(at=T0, ratio=0.0),
            LoadSample(at=T0 + timedelta(seconds=2), ratio=None),
        ],
        "host-a\x00model": [
            LoadSample(at=T0, ratio=0.5),
            LoadSample(at=T0 + timedelta(seconds=2), ratio=None),
        ],
        "host-b": [
            LoadSample(at=T0, ratio=0.2),
            LoadSample(at=T0 + timedelta(seconds=2), ratio=0.3),
        ],
    }

    history = update_load_history(
        history, {"host-b": 0.4}, now=T0 + timedelta(seconds=4), max_points=2
    )
    assert history == {
        "host-b": [
            LoadSample(at=T0 + timedelta(seconds=2), ratio=0.3),
            LoadSample(at=T0 + timedelta(seconds=4), ratio=0.4),
        ]
    }

    history = update_load_history(
        history,
        {"host-b": 0.5, "host-a\x00model": 0.0},
        now=T0 + timedelta(seconds=6),
        max_points=2,
    )
    assert history == {
        "host-b": [
            LoadSample(at=T0 + timedelta(seconds=4), ratio=0.4),
            LoadSample(at=T0 + timedelta(seconds=6), ratio=0.5),
        ],
        "host-a\x00model": [
            LoadSample(at=None, ratio=None),
            LoadSample(at=T0 + timedelta(seconds=6), ratio=0.0),
        ],
    }


def test_a_series_is_kept_until_its_last_observation_ages_out_of_the_window():
    # The captain's lifetime rule: a series (and therefore a model's chart) lives on for up to
    # the history cap after the model's last activity, instead of the poll it goes idle.
    history = update_load_history({}, {"host-a\x00model": 0.5}, now=T0, max_points=2)
    assert history == {"host-a\x00model": [LoadSample(at=T0, ratio=0.5)]}

    # One idle poll: the observation still fits inside the 2-sample window, so the series stays.
    history = update_load_history(history, {}, now=T0 + timedelta(seconds=2), max_points=2)
    assert history == {
        "host-a\x00model": [
            LoadSample(at=T0, ratio=0.5),
            LoadSample(at=T0 + timedelta(seconds=2), ratio=None),
        ]
    }

    # The next idle poll ages the observation out: the series expires, taking its chart with it.
    history = update_load_history(history, {}, now=T0 + timedelta(seconds=4), max_points=2)
    assert history == {}


def test_a_brief_spike_survives_a_long_observability_session():
    history: dict[str, list[LoadSample]] = {}
    for step, ratio in enumerate([0.0, 0.5, 1.0, 0.75, 0.25]):
        history = update_load_history(
            history, {"host-a": ratio}, now=T0 + timedelta(seconds=2 * step), max_points=1000
        )
    for step in range(900):
        history = update_load_history(
            history, {"host-a": 0.0}, now=T0 + timedelta(seconds=2 * (step + 5)), max_points=1000
        )

    assert max(sample.ratio for sample in history["host-a"]) == 1.0


def test_history_never_grows_past_max_points_however_long_the_session_runs():
    history: dict[str, list[LoadSample]] = {}
    for _ in range(5000):
        history = update_load_history(history, {"host-a": 0.0}, max_points=1000)

    assert len(history["host-a"]) == 1000
