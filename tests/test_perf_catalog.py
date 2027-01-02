"""tests/test_perf_catalog.py — seed validation and the catalog/run tables."""

import json
from datetime import datetime, timezone

import pytest

from app.monitoring import perf_catalog
from app.monitoring.perf_stats import CATEGORY_ORDER

NOW = datetime(2027, 1, 2, 12, 0, 0, tzinfo=timezone.utc)


def _entry(video_id, category="en_2_3", duration=150, **extra):
    payload = {
        "video_id": video_id,
        "title": f"Song {video_id}",
        "language": "en",
        "category": category,
        "duration_seconds": duration,
    }
    payload.update(extra)
    return payload


def _five_entries():
    return [
        _entry("aaaaaaaaaaa", "en_2_3", 150),
        _entry("bbbbbbbbbbb", "ru_3_4", 200),
        _entry("ccccccccccc", "zh_4_5", 260),
        _entry("ddddddddddd", "other_5_6", 320),
        _entry("eeeeeeeeeee", "long_7_8", 450),
    ]


# ------------------------------------------------------------------ parsing
def test_parse_catalog_keeps_valid_entries():
    entries, problems = perf_catalog.parse_catalog({"tracks": _five_entries()})

    assert len(entries) == 5
    assert problems == []
    assert entries[0]["video_id"] == "aaaaaaaaaaa"


def test_parse_catalog_drops_bad_video_id():
    payload = {"tracks": [_entry("short"), _entry("aaaaaaaaaaa")]}

    entries, problems = perf_catalog.parse_catalog(payload)

    assert [item["video_id"] for item in entries] == ["aaaaaaaaaaa"]
    assert any("short" in problem for problem in problems)


def test_parse_catalog_drops_duration_outside_category():
    payload = {"tracks": [_entry("aaaaaaaaaaa", "en_2_3", 400), _entry("bbbbbbbbbbb", "ru_3_4", 200)]}

    entries, problems = perf_catalog.parse_catalog(payload)

    assert [item["video_id"] for item in entries] == ["bbbbbbbbbbb"]
    assert any("длительн" in problem.lower() for problem in problems)


def test_parse_catalog_drops_unknown_category():
    payload = {"tracks": [_entry("aaaaaaaaaaa", "klingon")]}

    entries, problems = perf_catalog.parse_catalog(payload)

    assert entries == []
    assert problems


def test_parse_catalog_drops_duplicate_video_id():
    payload = {"tracks": [_entry("aaaaaaaaaaa"), _entry("aaaaaaaaaaa", "ru_3_4", 200)]}

    entries, problems = perf_catalog.parse_catalog(payload)

    assert len(entries) == 1
    assert problems


def test_load_seed_reads_json_file(tmp_path):
    path = tmp_path / "catalog.json"
    path.write_text(json.dumps({"tracks": _five_entries()}), encoding="utf-8")

    entries, problems = perf_catalog.load_seed(path)

    assert len(entries) == 5
    assert problems == []


def test_load_seed_missing_file_is_not_fatal(tmp_path):
    entries, problems = perf_catalog.load_seed(tmp_path / "missing.json")

    assert entries == []
    assert problems


def test_seed_path_env_override(monkeypatch, tmp_path):
    target = tmp_path / "custom.json"
    monkeypatch.setenv("PERF_CATALOG_PATH", str(target))

    assert perf_catalog.seed_path() == target


# --------------------------------------------------------------- database
async def test_seed_is_idempotent(temp_db):
    assert await temp_db.perf_seed_catalog(_five_entries()) == 5
    assert await temp_db.perf_seed_catalog(_five_entries()) == 0

    counts = await temp_db.perf_catalog_counts()
    assert counts["unused_total"] == 5
    for category in CATEGORY_ORDER:
        assert counts["unused"][category] == 1


async def test_pick_returns_one_track_per_category(temp_db):
    await temp_db.perf_seed_catalog(_five_entries())

    picked = await temp_db.perf_pick_tracks()

    assert [item["category"] for item in picked] == list(CATEGORY_ORDER)
    assert all(item["used_at"] is None for item in picked)


async def test_pick_prefers_oldest_unused_track(temp_db):
    await temp_db.perf_seed_catalog(
        [_entry("aaaaaaaaaaa", "en_2_3", 150), _entry("zzzzzzzzzzz", "en_2_3", 160)]
    )

    first = await temp_db.perf_pick_tracks()
    assert first[0]["video_id"] == "aaaaaaaaaaa"

    await temp_db.perf_mark_used(["aaaaaaaaaaa"], NOW.isoformat())
    second = await temp_db.perf_pick_tracks()
    assert second[0]["video_id"] == "zzzzzzzzzzz"


async def test_exhausted_catalog_returns_fewer_tracks(temp_db):
    await temp_db.perf_seed_catalog(_five_entries()[:2])
    await temp_db.perf_mark_used(["aaaaaaaaaaa", "bbbbbbbbbbb"], NOW.isoformat())

    assert await temp_db.perf_pick_tracks() == []


async def test_unavailable_track_is_not_picked(temp_db):
    entries = _five_entries()
    entries[0]["available"] = 0
    await temp_db.perf_seed_catalog(entries)

    picked = await temp_db.perf_pick_tracks()

    assert "en_2_3" not in [item["category"] for item in picked]
    assert len(picked) == 4


async def test_run_lifecycle_persists_tracks(temp_db):
    await temp_db.perf_create_run("run-1", NOW.isoformat())
    await temp_db.perf_add_run_track(
        "run-1",
        {
            "position": 1,
            "video_id": "aaaaaaaaaaa",
            "title": "Song",
            "language": "en",
            "category": "en_2_3",
            "duration_seconds": 150,
            "t_resolve_ms": 1000.0,
            "t_handoff_ms": 10.0,
            "t_playing_ms": 500.0,
            "total_ms": 1500.0,
            "ok": 1,
            "cache_status": "cold",
            "error": None,
        },
    )
    await temp_db.perf_finish_run(
        "run-1",
        {
            "mean_ms": 1500.0,
            "median_ms": 1500.0,
            "min_ms": 1500.0,
            "max_ms": 1500.0,
            "success_count": 1,
            "fail_count": 0,
            "attempted_count": 1,
            "cold_status": "cold",
        },
        status="incomplete",
        notes="",
        finished_at=NOW.isoformat(),
    )

    run = await temp_db.perf_get_run("run-1")

    assert run["status"] == "incomplete"
    assert run["tracks"][0]["video_id"] == "aaaaaaaaaaa"
    assert run["tracks"][0]["total_ms"] == pytest.approx(1500.0)


async def test_last_completed_run_skips_running_and_aborted(temp_db):
    await temp_db.perf_create_run("run-running", NOW.isoformat())
    await temp_db.perf_create_run("run-done", NOW.isoformat())
    await temp_db.perf_finish_run(
        "run-done",
        {"success_count": 5, "fail_count": 0, "attempted_count": 5, "cold_status": "cold"},
        status="completed",
        notes="",
        finished_at=NOW.isoformat(),
    )

    last = await temp_db.perf_last_completed_run()

    assert last["id"] == "run-done"
    assert await temp_db.perf_previous_run("run-done") is None


async def test_previous_run_returns_the_one_before(temp_db):
    for index, run_id in enumerate(("run-1", "run-2")):
        await temp_db.perf_create_run(run_id, NOW.isoformat())
        await temp_db.perf_finish_run(
            run_id,
            {"success_count": 5, "fail_count": 0, "attempted_count": 5, "cold_status": "cold"},
            status="completed",
            notes="",
            finished_at=f"2027-01-0{index + 1}T12:00:00+00:00",
        )

    previous = await temp_db.perf_previous_run("run-2")

    assert previous["id"] == "run-1"


async def test_stale_running_runs_are_aborted(temp_db):
    await temp_db.perf_create_run("run-stuck", NOW.isoformat())

    aborted = await temp_db.perf_abort_stale_runs()

    assert aborted == 1
    run = await temp_db.perf_get_run("run-stuck")
    assert run["status"] == "aborted"
    assert run["finished_at"] is not None
    assert await temp_db.perf_last_completed_run() is None
