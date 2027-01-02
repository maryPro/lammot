"""tests/test_perf_stats.py — statistics and run-to-run comparison for the perf test."""

import pytest

from app.monitoring.perf_stats import (
    CATEGORY_ORDER,
    Comparison,
    RunSummary,
    TrackResult,
    category_meta,
    compare,
    duration_label,
    summarize,
)


def _track(total_ms, *, ok=True, cache="cold", position=1, category="en_2_3"):
    return TrackResult(
        position=position,
        video_id=f"vid{position:08d}",
        title=f"Track {position}",
        language="en",
        category=category,
        duration_seconds=150,
        t_resolve_ms=1000.0,
        t_handoff_ms=50.0,
        t_playing_ms=total_ms - 1050.0,
        total_ms=total_ms,
        ok=ok,
        cache_status=cache,
        error=None if ok else "resolve_timeout",
    )


def _five(values, **kwargs):
    return [_track(value, position=index + 1, **kwargs) for index, value in enumerate(values)]


def test_mean_median_min_max_over_successes():
    summary = summarize(_five([2400, 3100, 4200, 2800, 5300]))

    assert summary.attempted_count == 5
    assert summary.success_count == 5
    assert summary.fail_count == 0
    assert summary.mean_ms == pytest.approx(3560.0)
    assert summary.median_ms == pytest.approx(3100.0)
    assert summary.min_ms == pytest.approx(2400.0)
    assert summary.max_ms == pytest.approx(5300.0)
    assert summary.success_rate == pytest.approx(1.0)


def test_failures_are_excluded_and_not_zero():
    tracks = _five([2400, 3100, 0, 0, 5300])
    tracks[2] = _track(0, ok=False, position=3)
    tracks[3] = _track(0, ok=False, position=4)

    summary = summarize(tracks)

    assert summary.success_count == 3
    assert summary.fail_count == 2
    assert summary.mean_ms == pytest.approx((2400 + 3100 + 5300) / 3)
    assert summary.median_ms == pytest.approx(3100.0)
    assert summary.min_ms == pytest.approx(2400.0)
    assert summary.success_rate == pytest.approx(0.6)


def test_warm_cache_track_is_not_a_cold_success():
    tracks = _five([2400, 3100, 4200, 2800, 5300])
    tracks[0] = _track(900, cache="warm", position=1)

    summary = summarize(tracks)

    assert summary.success_count == 4
    assert summary.cold_status == "mixed"
    assert summary.mean_ms == pytest.approx((3100 + 4200 + 2800 + 5300) / 4)


def test_all_failed_gives_no_average():
    tracks = [_track(0, ok=False, position=index + 1) for index in range(5)]

    summary = summarize(tracks)

    assert summary.success_count == 0
    assert summary.mean_ms is None
    assert summary.median_ms is None
    assert summary.min_ms is None
    assert summary.max_ms is None
    assert summary.success_rate == pytest.approx(0.0)
    assert summary.cold_status == "cold"


def test_empty_run_is_unknown():
    summary = summarize([])

    assert summary.attempted_count == 0
    assert summary.success_count == 0
    assert summary.cold_status == "unknown"
    assert summary.mean_ms is None


def test_comparison_uses_medians_when_both_runs_are_full():
    previous = summarize(_five([4800, 4900, 4800, 4900, 4800]))
    current = summarize(_five([3600, 3600, 3600, 3600, 3600]))

    comparison = compare(current, previous)

    assert isinstance(comparison, Comparison)
    assert comparison.comparable is True
    assert comparison.delta_ms == pytest.approx(-1200.0)
    assert comparison.delta_percent == pytest.approx(-25.0)
    assert comparison.direction == "faster"


def test_slower_run_is_reported_as_slower():
    previous = summarize(_five([3000] * 5))
    current = summarize(_five([4200] * 5))

    comparison = compare(current, previous)

    assert comparison.comparable is True
    assert comparison.direction == "slower"
    assert comparison.delta_ms == pytest.approx(1200.0)


def test_no_comparison_without_a_previous_run():
    assert compare(summarize(_five([3000] * 5)), None) is None


def test_runs_with_fewer_than_five_successes_are_not_comparable():
    previous = summarize(_five([3000] * 5))
    partial = _five([3000, 3100, 0, 0, 0])
    partial[2] = _track(0, ok=False, position=3)
    partial[3] = _track(0, ok=False, position=4)
    partial[4] = _track(0, ok=False, position=5)

    comparison = compare(summarize(partial), previous)

    assert comparison.comparable is False
    assert comparison.delta_ms is None
    assert comparison.delta_percent is None
    assert comparison.reason


def test_small_difference_is_not_a_regression():
    previous = summarize(_five([3000] * 5))
    current = summarize(_five([3020] * 5))

    comparison = compare(current, previous)

    assert comparison.direction == "same"


def test_duration_label():
    assert duration_label(165) == "2:45"
    assert duration_label(455) == "7:35"
    assert duration_label(None) == "—"


def test_categories_have_flags_and_ranges():
    assert len(CATEGORY_ORDER) == 5
    en = category_meta("en_2_3")
    assert en.emoji == "🇬🇧"
    assert (en.min_seconds, en.max_seconds) == (120, 180)
    long = category_meta("long_7_8")
    assert (long.min_seconds, long.max_seconds) == (420, 480)
    assert category_meta("unknown").emoji == "🎵"


def test_summary_from_plain_dict_matches_dataclass():
    summary = RunSummary.from_row(
        {
            "mean_ms": 3560.0,
            "median_ms": 3100.0,
            "min_ms": 2400.0,
            "max_ms": 5300.0,
            "success_count": 5,
            "fail_count": 0,
            "attempted_count": 5,
            "cold_status": "cold",
        }
    )
    assert summary.success_rate == pytest.approx(1.0)


def test_tech_fields_are_not_persisted_in_the_row():
    result = TrackResult(
        position=1,
        video_id="vid0aaaaaaa",
        title="Song",
        language="en",
        category="en_2_3",
        duration_seconds=150,
        t_extract_ms=1200.0,
        t_gate_ms=4000.0,
        t_wait_ms=10.0,
        passes=2,
        itag="251",
        clients="web,default",
        total_ms=2400.0,
        ok=True,
    )

    row = result.as_row()

    assert "t_extract_ms" not in row
    assert "t_gate_ms" not in row
    assert "passes" not in row
    assert "itag" not in row
