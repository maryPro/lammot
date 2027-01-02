"""tests/test_monitoring_watchdog.py — host watchdog decisions (no network)."""

import json
from datetime import datetime, timedelta, timezone

from app.monitoring import watchdog

NOW = datetime(2027, 1, 2, 12, 0, 0, tzinfo=timezone.utc)


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _sample(ts, health="healthy"):
    return {
        "ts": _iso(ts),
        "container": {"health_status": health, "running": True},
    }


def _write_ops(directory, samples):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "ops-20270102.jsonl"
    path.write_text("\n".join(json.dumps(sample) for sample in samples) + "\n")
    return path


def test_read_health_flags_from_ops_file(tmp_path):
    _write_ops(
        tmp_path,
        [
            _sample(NOW - timedelta(minutes=2), health="healthy"),
            _sample(NOW - timedelta(minutes=1), health="unhealthy"),
            _sample(NOW, health="starting"),
        ],
    )

    flags = watchdog.read_health_flags(tmp_path)

    assert flags == [True, False, False]


def test_missing_ops_file_returns_empty(tmp_path):
    assert watchdog.read_health_flags(tmp_path / "absent") == []


def test_three_unhealthy_samples_trigger_alert():
    action, state = watchdog.decide(
        [False, False, False], state={}, now_ts=NOW.timestamp()
    )

    assert action == "alert"
    assert state["alerted"] is True


def test_two_unhealthy_samples_do_not_alert():
    action, _state = watchdog.decide(
        [True, False, False], state={}, now_ts=NOW.timestamp()
    )

    assert action is None


def test_alert_is_not_repeated_within_cooldown():
    state = {"alerted": True, "last_sent": NOW.timestamp()}

    action, _state = watchdog.decide(
        [False, False, False],
        state=state,
        now_ts=(NOW + timedelta(minutes=10)).timestamp(),
        cooldown=3600,
    )

    assert action is None


def test_reminder_after_cooldown():
    state = {"alerted": True, "last_sent": NOW.timestamp()}

    action, _state = watchdog.decide(
        [False, False, False],
        state=state,
        now_ts=(NOW + timedelta(seconds=3601)).timestamp(),
        cooldown=3600,
    )

    assert action == "alert"


def test_recovery_after_healthy_sample():
    state = {"alerted": True, "last_sent": NOW.timestamp()}

    action, new_state = watchdog.decide(
        [False, False, True], state=state, now_ts=(NOW + timedelta(minutes=1)).timestamp()
    )

    assert action == "recovery"
    assert new_state["alerted"] is False


def test_no_recovery_without_a_previous_alert():
    action, _state = watchdog.decide(
        [True, True, True], state={}, now_ts=NOW.timestamp()
    )

    assert action is None


def test_state_round_trip(tmp_path):
    path = tmp_path / "watchdog.json"
    watchdog.save_state(path, {"alerted": True, "last_sent": 123.0})

    assert watchdog.load_state(path) == {"alerted": True, "last_sent": 123.0}


def test_corrupt_state_is_empty(tmp_path):
    path = tmp_path / "watchdog.json"
    path.write_text("{broken")

    assert watchdog.load_state(path) == {}
