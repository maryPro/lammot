"""tests/test_monitoring_host.py — /proc, cgroup and ops.jsonl parsing."""

from datetime import datetime, timedelta, timezone

import pytest

from app.monitoring import host

NOW = datetime(2027, 1, 2, 12, 0, 0, tzinfo=timezone.utc)


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def test_read_proc_parses_counters(tmp_path):
    proc = tmp_path / "proc"
    proc.mkdir()
    (proc / "stat").write_text("cpu  10 0 5 80 5 0 0 0 0 0\ncpu0 1 2 3 4\n")
    (proc / "meminfo").write_text(
        "MemTotal:  2000000 kB\nMemFree: 100000 kB\nMemAvailable:  500000 kB\n"
    )
    (proc / "uptime").write_text("12345.67 999.0\n")
    (proc / "loadavg").write_text("0.50 0.40 0.30 1/100 1234\n")

    snapshot = host.read_proc(proc)

    assert snapshot.cpu_total_ticks == 100
    assert snapshot.cpu_idle_ticks == 85
    assert snapshot.mem_total_bytes == 2000000 * 1024
    assert snapshot.mem_available_bytes == 500000 * 1024
    assert snapshot.uptime_seconds == pytest.approx(12345.67)
    assert snapshot.load1 == pytest.approx(0.5)


def test_cpu_percent_between_samples():
    first = host.ProcSnapshot(100, 50, None, 0, 0, 0.0)
    second = host.ProcSnapshot(200, 100, None, 0, 0, 0.0)
    assert host.cpu_percent(first, second) == pytest.approx(50.0)
    assert host.cpu_percent(second, second) is None


def test_read_cgroup_memory(tmp_path):
    root = tmp_path / "cgroup"
    root.mkdir()
    (root / "memory.current").write_text("734003200\n")
    (root / "memory.max").write_text("1468006400\n")
    (root / "cpu.stat").write_text("usage_usec 123\n")
    current, limit = host.read_cgroup(root)
    assert current == 734003200
    assert limit == 1468006400


def test_read_cgroup_missing_returns_none(tmp_path):
    assert host.read_cgroup(tmp_path / "absent") is None


def _sample(
    ts,
    *,
    restarts=0,
    started=None,
    health="healthy",
    cpu=12.0,
    cold_check_at=None,
):
    started = started or NOW - timedelta(days=3, hours=4)
    health_log = []
    if cold_check_at is not None:
        health_log.append(
            {
                "Start": _iso(cold_check_at),
                "End": _iso(cold_check_at + timedelta(seconds=1)),
                "ExitCode": 0,
            }
        )
    return {
        "ts": _iso(ts),
        "host": {
            "cpu_percent": cpu,
            "mem_total_bytes": 1900000000,
            "mem_available_bytes": 1100000000,
            "disk_total_bytes": 10000000000,
            "disk_free_bytes": 9300000000,
            "uptime_seconds": 100000.0,
        },
        "container": {
            "id": "abc",
            "status": "running",
            "restart_count": restarts,
            "started_at": _iso(started),
            "health_status": health,
            "health_log": health_log,
        },
    }


def _write_ops(directory, samples):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "ops-20270102.jsonl"
    path.write_text("\n".join(__import__("json").dumps(s) for s in samples) + "\n")
    return path


def test_read_ops_samples_filters_window(tmp_path):
    old = _sample(NOW - timedelta(hours=30))
    fresh = _sample(NOW - timedelta(minutes=5))
    _write_ops(tmp_path, [old, fresh])
    samples = host.read_ops_samples(tmp_path, hours=24, now=NOW)
    assert len(samples) == 1
    assert host.sample_age_seconds(samples[-1], now=NOW) == pytest.approx(300, abs=1)


def test_missing_ops_directory_is_empty(tmp_path):
    assert host.read_ops_samples(tmp_path / "absent", hours=24, now=NOW) == []


def test_restarts_24h_uses_growth():
    samples = [_sample(NOW - timedelta(hours=23 - i), restarts=i) for i in range(4)]
    assert host.restarts_24h(samples) == 3
    assert host.restarts_24h([]) is None


def test_container_uptime():
    sample = _sample(NOW, started=NOW - timedelta(days=1))
    assert host.container_uptime_seconds(sample, now=NOW) == pytest.approx(86400, abs=1)


def test_cold_start_uses_first_successful_health_check():
    started = NOW - timedelta(minutes=30)
    sample = _sample(
        NOW,
        started=started,
        cold_check_at=started + timedelta(seconds=40),
    )
    assert host.cold_start_seconds(sample) == pytest.approx(40)
    assert host.cold_start_seconds({"container": {"started_at": _iso(started)}}) is None


def test_downtime_counts_gaps_and_unhealthy_samples():
    samples = [
        _sample(NOW - timedelta(seconds=240)),
        _sample(NOW - timedelta(seconds=180)),
        _sample(NOW - timedelta(seconds=60), health="unhealthy"),
    ]
    seconds, missing, unhealthy = host.downtime_seconds(samples, now=NOW, interval=60)
    # One 120 s gap (240 -> 180 is fine, 180 -> 60 is a 120 s gap) plus one
    # unhealthy sample worth one interval.
    assert missing == 1
    assert unhealthy == 1
    assert seconds == pytest.approx(180)


def test_human_duration():
    assert host.human_duration(0) == "0 мин"
    assert host.human_duration(90 * 60) == "1 ч 30 мин"
    assert host.human_duration(3 * 86400 + 4 * 3600) == "3 д 4 ч"


def test_downtime_counts_missing_container_as_down():
    samples = [
        _sample(NOW - timedelta(seconds=120)),
        {"ts": _iso(NOW - timedelta(seconds=60)), "host": {}, "container": None},
    ]
    seconds, missing, unhealthy = host.downtime_seconds(samples, now=NOW, interval=60)
    assert unhealthy == 1
    assert missing == 0
    assert seconds == pytest.approx(60)


def test_downtime_counts_stopped_container_as_down():
    sample = _sample(NOW - timedelta(seconds=60))
    sample["container"]["running"] = False
    seconds, missing, unhealthy = host.downtime_seconds(
        [_sample(NOW - timedelta(seconds=120)), sample], now=NOW, interval=60
    )
    assert unhealthy == 1
    assert seconds == pytest.approx(60)
