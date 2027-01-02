"""tests/test_monitoring_playback.py — timing aggregates from perf.jsonl."""

import json
from datetime import datetime, timedelta, timezone

import pytest

from app.monitoring import playback

NOW = datetime(2027, 1, 2, 12, 0, 0, tzinfo=timezone.utc)


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _record(kind, ts, **fields):
    payload = {"ts": _iso(ts), "kind": kind}
    payload.update(fields)
    return payload


def _write(directory, records):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / playback.PERF_FILE
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n")
    return path


def test_aggregate_basic_stats():
    records = [
        _record("audio", NOW, first_chunk_ms=value, ok=True)
        for value in (100, 200, 300, 400, 500)
    ]

    result = playback.aggregate(records, kind="audio", metric="first_chunk_ms")

    assert result.count == 5
    assert result.ok == 5
    assert result.fail == 0
    assert result.samples == 5
    assert result.avg == pytest.approx(300)
    assert result.median == pytest.approx(300)
    assert result.max == pytest.approx(500)
    assert result.p95 is None
    assert result.enough_for_p95 is False


def test_p95_needs_twenty_samples():
    nineteen = [
        _record("audio", NOW, first_chunk_ms=float(value), ok=True)
        for value in range(1, 20)
    ]
    twenty = nineteen + [_record("audio", NOW, first_chunk_ms=20.0, ok=True)]

    assert playback.aggregate(nineteen, kind="audio", metric="first_chunk_ms").p95 is None
    result = playback.aggregate(twenty, kind="audio", metric="first_chunk_ms")
    assert result.enough_for_p95 is True
    assert result.p95 == pytest.approx(19.0)


def test_aggregate_counts_failures_and_timeouts():
    records = [
        _record("audio", NOW, first_chunk_ms=120.0, ok=True),
        _record("audio", NOW, first_chunk_ms=-1.0, ok=False, error="timeout"),
        _record("audio", NOW, ok=False, error="HTTPError"),
    ]

    result = playback.aggregate(records, kind="audio", metric="first_chunk_ms")

    assert result.count == 3
    assert result.ok == 1
    assert result.fail == 2
    assert result.timeout == 1
    assert result.samples == 1


def test_aggregate_ignores_other_kinds_and_bad_metrics():
    records = [
        _record("audio", NOW, first_chunk_ms=100.0, ok=True),
        _record("stream", NOW, resolve_ms=900.0, ok=True),
        _record("audio", NOW, first_chunk_ms="not-a-number", ok=True),
    ]

    result = playback.aggregate(records, kind="audio", metric="first_chunk_ms")

    assert result.count == 2
    assert result.samples == 1


def test_read_events_skips_broken_lines(tmp_path):
    path = tmp_path / playback.PERF_FILE
    path.write_text(
        '{"kind": "audio", "ts": "2027-01-02T11:00:00Z", "first_chunk_ms": 100}\n'
        "not json\n"
        '{"kind": "audio", "ts": "2027-01-02T11:01:00Z", "first_chunk_ms": 200}\n'
    )

    records = playback.read_events(tmp_path, now=NOW)

    assert [r["first_chunk_ms"] for r in records] == [100, 200]


def test_read_events_filters_the_window(tmp_path):
    _write(
        tmp_path,
        [
            _record("audio", NOW - timedelta(days=8), first_chunk_ms=100.0, ok=True),
            _record("audio", NOW - timedelta(minutes=5), first_chunk_ms=200.0, ok=True),
        ],
    )

    records = playback.read_events(tmp_path, now=NOW, days=7)

    assert len(records) == 1
    assert records[0]["first_chunk_ms"] == 200.0


def test_read_events_includes_rotated_backups(tmp_path):
    _write(
        tmp_path,
        [_record("audio", NOW - timedelta(minutes=1), first_chunk_ms=100.0, ok=True)],
    )
    (tmp_path / playback.PERF_FILE).rename(tmp_path / f"{playback.PERF_FILE}.1")
    _write(tmp_path, [_record("audio", NOW, first_chunk_ms=200.0, ok=True)])

    records = playback.read_events(tmp_path, now=NOW)

    assert [r["first_chunk_ms"] for r in records] == [100.0, 200.0]


def test_record_event_writes_and_redacts(tmp_path):
    token = "123456789:" + "C" * 35

    playback.record_event(
        "audio", monitor_dir=tmp_path, first_chunk_ms=120.0, ok=True, note=token
    )

    raw = (tmp_path / playback.PERF_FILE).read_text()
    data = json.loads(raw.strip())
    assert data["kind"] == "audio"
    assert data["first_chunk_ms"] == 120.0
    assert "ts" in data
    assert token not in raw


def test_record_event_never_raises_on_unwritable_dir(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")

    playback.record_event("audio", monitor_dir=blocker, first_chunk_ms=1.0)


def test_record_event_rotates_by_size(tmp_path, monkeypatch):
    monkeypatch.setattr(playback, "MAX_BYTES", 120)
    monkeypatch.setattr(playback, "BACKUPS", 2)

    for index in range(4):
        playback.record_event("audio", monitor_dir=tmp_path, first_chunk_ms=index, ok=True)

    assert (tmp_path / f"{playback.PERF_FILE}.1").exists()
    assert len(playback.read_events(tmp_path, now=NOW)) >= 1


def test_warm_cold_split():
    records = [
        _record("stream", NOW, resolve_ms=20.0, cache="hit", ok=True),
        _record("stream", NOW, resolve_ms=40.0, cache="hit", ok=True),
        _record("stream", NOW, resolve_ms=2000.0, cache="miss", ok=True),
    ]

    split = playback.warm_cold(records)

    assert split["warm"]["count"] == 2
    assert split["warm"]["avg"] == pytest.approx(30.0)
    assert split["cold"]["count"] == 1
    assert split["cold"]["avg"] == pytest.approx(2000.0)


def test_canary_fail_streak_counts_only_trailing_failures():
    records = [
        _record("canary", NOW - timedelta(minutes=30), ok=False),
        _record("canary", NOW - timedelta(minutes=20), ok=True),
        _record("canary", NOW - timedelta(minutes=10), ok=False),
        _record("canary", NOW, ok=False),
    ]

    assert playback.canary_fail_streak(records) == 2


def test_canary_fail_streak_resets_after_success():
    records = [
        _record("canary", NOW - timedelta(minutes=10), ok=False),
        _record("canary", NOW, ok=True),
    ]

    assert playback.canary_fail_streak(records) == 0


def test_summarize_returns_each_kind(tmp_path):
    _write(
        tmp_path,
        [
            _record("stream", NOW, resolve_ms=1200.0, cache="miss", ok=True),
            _record("audio", NOW, first_chunk_ms=250.0, ok=True),
            _record("cdn_warm", NOW, ttfb_ms=80.0, ok=True),
            _record("canary", NOW, duration_ms=3000.0, ok=True),
        ],
    )

    summary = playback.summarize(tmp_path, now=NOW)

    assert set(summary) == {"stream", "audio", "cdn_warm", "canary"}
    assert summary["audio"].count == 1
    assert summary["audio"].metric == "first_chunk_ms"
    assert summary["canary"].count == 1


def test_summarize_without_file_is_empty(tmp_path):
    summary = playback.summarize(tmp_path / "absent", now=NOW)

    assert all(aggregate.count == 0 for aggregate in summary.values())
