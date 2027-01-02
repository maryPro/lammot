"""tests/test_perf_test.py — the five-track run orchestrator."""

import asyncio
import time
from datetime import datetime, timezone

import pytest

from app import resolver
from app.monitoring import perf_test
from app.monitoring.perf_client import MeasureResult
from app.monitoring.perf_stats import CATEGORY_ORDER

NOW = datetime(2027, 1, 2, 12, 0, 0, tzinfo=timezone.utc)


def _catalog():
    return [
        {
            "id": index + 1,
            "video_id": f"vid{index}aaaaaaa"[:11],
            "title": f"Track {index}",
            "language": "en",
            "category": category,
            "duration_seconds": 150,
        }
        for index, category in enumerate(CATEGORY_ORDER)
    ]


class Fakes:
    def __init__(self):
        self.views = []
        self.resolved = []
        self.measured = []
        self.warm = set()
        self.bot_check = False
        self.resolve_error = None
        self.measure_result = None
        self.measure_delay = 0.0

    async def notify(self, view):
        self.views.append(view)

    async def resolve(self, video_id, fmt):
        self.resolved.append(video_id)
        if self.resolve_error is not None:
            raise self.resolve_error
        return f"http://cdn.example/{video_id}"

    def sign_url(self, video_id, fmt):
        return f"http://app:8000/audio/{video_id}?t=token"

    def has_cached(self, video_id, fmt):
        return video_id in self.warm

    def state(self):
        return {"status": "bot_check" if self.bot_check else "ok"}

    async def measure(self, audio_url, timeout_ms):
        self.measured.append(audio_url)
        if self.measure_delay:
            await asyncio.sleep(self.measure_delay)
        if self.measure_result is not None:
            return self.measure_result
        received = time.time()
        return MeasureResult(
            ok=True,
            playing_ms=500.0,
            received_at=received,
            playing_at=received + 0.5,
            current_time=0.12,
            events=("loadedmetadata", "canplay", "playing"),
        )


def _configure(monkeypatch, db, fakes, *, tracks=None, **overrides):
    picks = _catalog() if tracks is None else tracks

    async def pick_tracks():
        return [dict(item) for item in picks]

    async def mark_used(ids, used_at):
        return await db.perf_mark_used(ids, used_at)

    async def create_run(run_id, started_at):
        return await db.perf_create_run(run_id, started_at)

    async def add_track(run_id, row):
        return await db.perf_add_run_track(run_id, row)

    async def finish_run(run_id, summary, status, notes, finished_at):
        return await db.perf_finish_run(
            run_id, summary, status=status, notes=notes, finished_at=finished_at
        )

    async def last_run():
        return await db.perf_last_completed_run()

    async def previous_run(run_id):
        return await db.perf_previous_run(run_id)

    settings = dict(
        pick_tracks=pick_tracks,
        mark_used=mark_used,
        create_run=create_run,
        add_track=add_track,
        finish_run=finish_run,
        last_run=last_run,
        previous_run=previous_run,
        resolve=fakes.resolve,
        measure=fakes.measure,
        sign_url=fakes.sign_url,
        has_cached=fakes.has_cached,
        resolver_state=fakes.state,
        track_timeout=2.0,
        run_timeout=10.0,
        cooldown=0.0,
        fmt="opus",
    )
    settings.update(overrides)
    perf_test.configure(**settings)


async def _run(monkeypatch, db, fakes, **kwargs):
    _configure(monkeypatch, db, fakes, **kwargs)
    outcome = await perf_test.start(fakes.notify)
    assert outcome == perf_test.STARTED, outcome
    await perf_test.join()
    return outcome


async def test_start_without_configuration_is_unavailable(monkeypatch):
    perf_test.reset()

    assert await perf_test.start(lambda view: None) == perf_test.UNAVAILABLE


async def test_five_tracks_produce_a_completed_run(monkeypatch, temp_db):
    fakes = Fakes()
    await temp_db.perf_seed_catalog(_catalog())

    await _run(monkeypatch, temp_db, fakes)

    stages = [view.stage for view in fakes.views]
    assert stages[0] == "start"
    assert stages[-1] == "done"
    assert stages.count("progress") == 5

    done = fakes.views[-1]
    assert done.status == "completed"
    assert done.summary.success_count == 5
    assert len(done.results) == 5
    assert done.progress_total == 5

    run = await temp_db.perf_last_completed_run()
    assert run["status"] == "completed"
    assert len(run["tracks"]) == 5
    assert all(track["cache_status"] == "cold" for track in run["tracks"])


async def test_progress_views_carry_running_counters(monkeypatch, temp_db):
    fakes = Fakes()
    await temp_db.perf_seed_catalog(_catalog())

    await _run(monkeypatch, temp_db, fakes)

    progress = [view for view in fakes.views if view.stage == "progress"]
    assert [view.summary.success_count for view in progress] == [1, 2, 3, 4, 5]
    assert [view.summary.fail_count for view in progress] == [0, 0, 0, 0, 0]
    for view in progress:
        assert view.remaining_seconds is not None
        assert 0 <= view.remaining_seconds <= (view.estimated_seconds or 0) + 1


async def test_used_tracks_are_marked(monkeypatch, temp_db):
    fakes = Fakes()
    await temp_db.perf_seed_catalog(_catalog())

    await _run(monkeypatch, temp_db, fakes)

    counts = await temp_db.perf_catalog_counts()
    assert counts["unused_total"] == 0


async def test_warm_track_is_not_counted_as_cold_success(monkeypatch, temp_db):
    fakes = Fakes()
    tracks = _catalog()
    await temp_db.perf_seed_catalog(tracks)
    fakes.warm.add(tracks[0]["video_id"])

    await _run(monkeypatch, temp_db, fakes)

    done = fakes.views[-1]
    assert done.status == "incomplete"
    assert done.summary.success_count == 4
    assert done.summary.cold_status == "mixed"


async def test_bot_check_aborts_the_rest(monkeypatch, temp_db):
    fakes = Fakes()
    fakes.resolve_error = resolver.BotCheckError("bot check")
    await temp_db.perf_seed_catalog(_catalog())

    await _run(monkeypatch, temp_db, fakes)

    done = fakes.views[-1]
    assert done.status == "failed"
    assert done.error == "bot_check"
    assert len(fakes.resolved) == 1
    assert done.summary.success_count == 0


async def test_bot_check_state_blocks_the_start(monkeypatch, temp_db):
    fakes = Fakes()
    fakes.bot_check = True
    await temp_db.perf_seed_catalog(_catalog())
    _configure(monkeypatch, temp_db, fakes)

    assert await perf_test.start(fakes.notify) == perf_test.BOT_CHECK
    assert fakes.views == []


async def test_empty_catalog_reports_no_catalog(monkeypatch, temp_db):
    fakes = Fakes()
    _configure(monkeypatch, temp_db, fakes, tracks=[])

    assert await perf_test.start(fakes.notify) == perf_test.NO_CATALOG


async def test_short_catalog_runs_what_is_available(monkeypatch, temp_db):
    fakes = Fakes()
    await temp_db.perf_seed_catalog(_catalog()[:3])

    await _run(monkeypatch, temp_db, fakes, tracks=_catalog()[:3])

    done = fakes.views[-1]
    assert done.status == "incomplete"
    assert done.progress_total == 3
    assert done.summary.success_count == 3


async def test_second_start_while_running_is_busy(monkeypatch, temp_db):
    fakes = Fakes()
    fakes.measure_delay = 0.2
    await temp_db.perf_seed_catalog(_catalog())
    _configure(monkeypatch, temp_db, fakes)

    assert await perf_test.start(fakes.notify) == perf_test.STARTED
    assert await perf_test.start(fakes.notify) == perf_test.BUSY

    await perf_test.join()


async def test_cooldown_after_a_run(monkeypatch, temp_db):
    fakes = Fakes()
    await temp_db.perf_seed_catalog(_catalog() + _catalog())
    _configure(monkeypatch, temp_db, fakes, cooldown=60.0)

    assert await perf_test.start(fakes.notify) == perf_test.STARTED
    await perf_test.join()
    assert await perf_test.start(fakes.notify) == perf_test.COOLDOWN


async def test_resolve_error_does_not_break_the_run(monkeypatch, temp_db):
    fakes = Fakes()
    fakes.resolve_error = resolver.TransientResolveError("upstream")
    await temp_db.perf_seed_catalog(_catalog())

    await _run(monkeypatch, temp_db, fakes)

    done = fakes.views[-1]
    assert done.status == "failed"
    assert done.summary.fail_count == 5
    assert {result.error for result in done.results} == {"transient"}


async def test_dead_sidecar_aborts_the_run(monkeypatch, temp_db):
    fakes = Fakes()
    fakes.measure_result = MeasureResult(ok=False, error="perf_env_unavailable")
    await temp_db.perf_seed_catalog(_catalog())

    await _run(monkeypatch, temp_db, fakes)

    done = fakes.views[-1]
    assert done.status == "failed"
    assert done.error == "perf_env_unavailable"
    assert len(fakes.resolved) == 1


async def test_measure_failure_is_recorded(monkeypatch, temp_db):
    fakes = Fakes()
    fakes.measure_result = MeasureResult(ok=False, error="media_error")
    await temp_db.perf_seed_catalog(_catalog())

    await _run(monkeypatch, temp_db, fakes)

    done = fakes.views[-1]
    assert done.summary.success_count == 0
    assert done.results[0].error == "media_error"
    assert done.results[0].ok is False


async def test_run_timeout_finishes_with_partial_results(monkeypatch, temp_db):
    fakes = Fakes()
    fakes.measure_delay = 0.5
    await temp_db.perf_seed_catalog(_catalog())

    await _run(monkeypatch, temp_db, fakes, run_timeout=0.6)

    done = fakes.views[-1]
    assert done.stage == "done"
    assert done.status == "failed"
    assert done.error == "run_timeout"
    assert 0 < len(done.results) < 5


async def test_lock_is_released_after_an_exception(monkeypatch, temp_db):
    fakes = Fakes()
    await temp_db.perf_seed_catalog(_catalog())

    async def boom(run_id, row):
        raise RuntimeError("db down")

    _configure(monkeypatch, temp_db, fakes, add_track=boom)

    assert await perf_test.start(fakes.notify) == perf_test.STARTED
    await perf_test.join()

    assert perf_test.active() is False
    assert fakes.views[-1].stage == "done"


async def test_last_report_reads_the_database(monkeypatch, temp_db):
    fakes = Fakes()
    await temp_db.perf_seed_catalog(_catalog())
    await _run(monkeypatch, temp_db, fakes)

    report = await perf_test.last_report()

    assert report is not None
    assert report.status == "completed"
    assert len(report.results) == 5
    assert report.summary.mean_ms is not None


async def test_previous_run_is_used_for_comparison(monkeypatch, temp_db):
    fakes = Fakes()
    await temp_db.perf_seed_catalog(_catalog() + _catalog())

    await _run(monkeypatch, temp_db, fakes)
    first = fakes.views[-1]

    await _run(monkeypatch, temp_db, fakes)
    second = fakes.views[-1]

    assert first.comparison is None
    assert second.comparison is not None
    assert second.comparison.comparable is True


async def test_default_resolve_uses_the_parallel_path(monkeypatch):
    calls = {}

    def fake_get_stream_url(video_id, fmt, **kwargs):
        calls.update({"video_id": video_id, "fmt": fmt, **kwargs})
        kwargs["timings"]["extract_ms"] = 1200.0
        return "https://cdn.example/audio"

    monkeypatch.setattr(resolver, "get_stream_url", fake_get_stream_url)

    outcome = await perf_test._default_resolve("dQw4w9WgXcQ", "opus")

    assert calls["parallel"] is True
    assert calls["force"] is True
    assert calls["dedicated"] is True
    assert isinstance(outcome, perf_test.ResolveOutcome)
    assert outcome.url == "https://cdn.example/audio"
    assert outcome.timings["extract_ms"] == 1200.0


async def test_perf_track_event_written(monkeypatch):
    recorded = []
    monkeypatch.setattr(
        perf_test.monitoring_playback,
        "record_event",
        lambda kind, **fields: recorded.append((kind, fields)),
    )

    async def resolve(_video_id, _fmt):
        return perf_test.ResolveOutcome(
            "https://cdn.example/audio",
            {
                "extract_ms": 1500.0,
                "gate_ms": 4000.0,
                "wait_ms": 10.0,
                "passes": 2,
                "itag": "251",
                "clients": "web,default",
            },
        )

    async def measure(_url, _timeout_ms):
        now = time.time()
        return MeasureResult(
            ok=True,
            playing_ms=500.0,
            received_at=now,
            playing_at=now + 0.5,
            current_time=0.2,
            events=("playing",),
        )

    runtime = perf_test.Runtime(
        resolve=resolve,
        measure=measure,
        sign_url=lambda _video_id, _fmt: "http://app/audio/x?t=token",
        has_cached=lambda _video_id, _fmt: False,
    )
    track = _catalog()[0]

    result = await perf_test._measure_one(runtime, track)

    assert result.ok is True
    assert result.t_extract_ms == pytest.approx(1500.0)
    assert result.t_gate_ms == pytest.approx(4000.0)
    assert result.t_wait_ms == pytest.approx(10.0)
    assert result.passes == 2
    assert result.itag == "251"
    assert recorded
    kind, fields = recorded[-1]
    assert kind == "perf_track"
    assert fields["video_id"] == track["video_id"]
    assert fields["t_extract_ms"] == pytest.approx(1500.0)
    assert fields["passes"] == 2
    assert fields["itag"] == "251"


async def test_recover_aborts_stale_runs(monkeypatch, temp_db):
    await temp_db.perf_create_run("stuck-run", NOW.isoformat())
    perf_test.configure(
        pick_tracks=lambda: None,
        mark_used=lambda *a: None,
        create_run=lambda *a: None,
        add_track=lambda *a: None,
        finish_run=lambda *a, **k: None,
        last_run=lambda: None,
        previous_run=lambda *a: None,
        resolve=lambda *a: None,
        measure=lambda *a: None,
        sign_url=lambda *a: "",
        has_cached=lambda *a: False,
        resolver_state=lambda: {"status": "ok"},
    )

    assert await perf_test.recover() == 1
    run = await temp_db.perf_get_run("stuck-run")
    assert run["status"] == "aborted"
