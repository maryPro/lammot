"""tests/test_perf_formatter.py — the three Telegram states of the perf test."""

from datetime import datetime, timezone

from app.monitoring import formatter
from app.monitoring.perf_stats import Comparison, RunSummary, TrackResult, summarize
from app.monitoring.perf_test import PerfView

NOW = datetime(2027, 1, 2, 12, 0, 0, tzinfo=timezone.utc)

CATEGORIES = ["en_2_3", "ru_3_4", "zh_4_5", "other_5_6", "long_7_8"]


def _tracks(values=(2400, 3100, 4200, 2800, 5300)):
    return [
        TrackResult(
            position=index + 1,
            video_id=f"vid{index}aaaaaaa"[:11],
            title=f"Song {index + 1}",
            language="en",
            category=CATEGORIES[index],
            duration_seconds=150 + index,
            t_resolve_ms=1000.0,
            t_handoff_ms=20.0,
            t_playing_ms=value - 1020.0,
            total_ms=value,
            ok=True,
            cache_status="cold",
        )
        for index, value in enumerate(values)
    ]


def _done_view(**overrides):
    tracks = overrides.pop("results", None) or _tracks()
    summary = overrides.pop("summary", None) or summarize(tracks)
    view = PerfView(
        stage="done",
        status="completed",
        run_id="run-1",
        started_at=NOW,
        finished_at=NOW,
        results=tracks,
        progress_total=len(tracks),
        summary=summary,
        comparison=overrides.pop("comparison", None),
        error=overrides.pop("error", None),
    )
    for key, value in overrides.items():
        setattr(view, key, value)
    return view


def test_start_state_mentions_progress_and_estimate():
    view = PerfView(
        stage="start",
        run_id="run-1",
        started_at=NOW,
        progress_total=5,
        estimated_seconds=60,
    )

    text = formatter.render_perf_view(view)

    assert "Началось тестирование" in text
    assert "0/5" in text
    assert "60" in text
    assert "подготовка первого трека" in text


def test_progress_state_shows_last_result_and_remaining():
    tracks = _tracks()[:3]
    view = PerfView(
        stage="progress",
        run_id="run-1",
        started_at=NOW,
        results=tracks,
        progress_total=5,
        current_category="other_5_6",
        remaining_seconds=20,
        summary=summarize(tracks),
    )

    text = formatter.render_perf_view(view)

    assert "Прогресс: 3/5" in text
    assert "Китайская" in text
    assert "4,2" in text
    assert "Успешных запусков: 3" in text
    assert "Ошибок: 0" in text
    assert "другая композиция" in text
    assert "20" in text


def test_done_state_lists_all_tracks_and_statistics():
    view = _done_view()

    text = formatter.render_perf_view(view)

    for flag in ("🇬🇧", "🇷🇺", "🇨🇳", "🌍", "🎵"):
        assert flag in text
    assert "Проверка завершена" in text
    assert "СРЕДНЕЕ ВРЕМЯ ЗАПУСКА" in text
    assert "3,6" in text
    assert "Медиана: 3,1" in text
    assert "Самый быстрый запуск: 2,4" in text
    assert "Самый долгий запуск: 5,3" in text
    assert "Успешных запусков: 5/5" in text
    assert "Неудачных запусков: 0" in text
    assert "Проверено:" in text


def test_all_failed_shows_no_average():
    tracks = [
        TrackResult(
            position=index + 1,
            video_id=f"vid{index}aaaaaaa"[:11],
            title=f"Song {index + 1}",
            language="en",
            category=category,
            duration_seconds=150,
            ok=False,
            error="source_unavailable",
        )
        for index, category in enumerate(CATEGORIES)
    ]
    view = _done_view(results=tracks, status="failed")

    text = formatter.render_perf_view(view)

    assert "Не удалось определить среднее время запуска" in text
    assert "СРЕДНЕЕ ВРЕМЯ ЗАПУСКА" not in text
    assert "Источник недоступен" in text


def test_incomplete_run_is_warning_not_success():
    tracks = _tracks()[:3]
    view = _done_view(results=tracks, status="incomplete", summary=summarize(tracks))

    text = formatter.render_perf_view(view)

    assert "частично" in text
    assert "🟡" in text


def test_warm_track_is_labelled_as_cache():
    tracks = _tracks()
    tracks[0] = TrackResult(
        position=1,
        video_id=tracks[0].video_id,
        title=tracks[0].title,
        language="en",
        category="en_2_3",
        duration_seconds=150,
        total_ms=900.0,
        ok=True,
        cache_status="warm",
    )
    view = _done_view(results=tracks, status="incomplete", summary=summarize(tracks))

    text = formatter.render_perf_view(view)

    assert "кэш" in text.lower()
    assert "не входит" in text.lower()


def test_comparison_line_when_comparable():
    comparison = Comparison(
        comparable=True,
        previous_median_ms=4800.0,
        current_median_ms=3600.0,
        delta_ms=-1200.0,
        delta_percent=-25.0,
        direction="faster",
    )
    view = _done_view(comparison=comparison)

    text = formatter.render_perf_view(view)

    assert "4,8" in text
    assert "быстрее на 25%" in text


def test_slower_comparison_is_a_warning():
    comparison = Comparison(
        comparable=True,
        previous_median_ms=3000.0,
        current_median_ms=4200.0,
        delta_ms=1200.0,
        delta_percent=40.0,
        direction="slower",
    )

    text = formatter.render_perf_view(_done_view(comparison=comparison))

    assert "медленнее на 40%" in text
    assert "🟡" in text


def test_incomparable_runs_say_so():
    comparison = Comparison(comparable=False, reason="в одной из проверок меньше 5 успешных запусков")

    text = formatter.render_perf_view(_done_view(comparison=comparison))

    assert "Несопоставимо" in text


def test_no_comparison_without_previous_run():
    text = formatter.render_perf_view(_done_view(comparison=None))

    assert "Предыдущая проверка" not in text


def test_titles_are_html_escaped():
    tracks = _tracks()
    tracks[0] = TrackResult(
        position=1,
        video_id=tracks[0].video_id,
        title="<script>alert(1)</script>",
        language="en",
        category="en_2_3",
        duration_seconds=150,
        total_ms=2400.0,
        ok=True,
        cache_status="cold",
    )
    view = _done_view(results=tracks, summary=summarize(tracks))

    text = formatter.render_perf_view(view)

    assert "<script>" not in text
    assert "&lt;script&gt;" in text


def test_message_fits_the_telegram_limit():
    view = _done_view()

    assert len(formatter.render_perf_view(view)) <= formatter.MESSAGE_LIMIT


def test_main_screen_without_history():
    text = formatter.render_perf_main(None, catalog={"unused_total": 0})

    assert "Проверок ещё не было" in text
    assert "Проверить сейчас" not in text  # the button lives in the keyboard


def test_main_screen_with_history():
    text = formatter.render_perf_main(_done_view())

    assert "ПРОИЗВОДИТЕЛЬНОСТЬ" in text
    assert "3,6" in text


def test_unknown_error_has_a_russian_label():
    tracks = _tracks()
    tracks[0] = TrackResult(
        position=1,
        video_id=tracks[0].video_id,
        title="Song",
        language="en",
        category="en_2_3",
        duration_seconds=150,
        ok=False,
        error="bot_check",
    )
    view = _done_view(results=tracks, status="incomplete", summary=summarize(tracks))

    text = formatter.render_perf_view(view)

    assert "bot-check" in text


def test_tech_details_show_breakdown():
    from app.monitoring.types import CheckResult, Report, Section, Status

    tracks = _tracks()
    tracks[0] = TrackResult(
        position=1,
        video_id=tracks[0].video_id,
        title=tracks[0].title,
        language="en",
        category="en_2_3",
        duration_seconds=150,
        t_resolve_ms=5710.0,
        t_extract_ms=1200.0,
        t_gate_ms=4000.0,
        t_handoff_ms=10.0,
        t_playing_ms=500.0,
        total_ms=5710.0,
        ok=True,
        cache_status="cold",
        passes=2,
        itag="251",
    )
    report = Report(
        generated_at=NOW,
        sections=[
            Section(
                "playback",
                "🎵 Производительность",
                [CheckResult("playback.last", Status.PASS, "последний первый байт 250 мс", measured_at=NOW)],
            )
        ],
    )

    text = formatter.render_playback(report, results=tracks)

    assert "Разбивка по трекам" in text
    assert "extract 1200 мс" in text
    assert "gate 4000 мс" in text
    assert "handoff 10 мс" in text
    assert "playing 500 мс" in text
    assert "passes 2" in text
    assert "itag 251" in text


def test_keyboards_have_the_expected_buttons():
    idle = formatter.perf_keyboard(running=False, has_run=True)
    data = [button["callback_data"] for row in idle["inline_keyboard"] for button in row]
    assert "st:perfrun" in data
    assert "st:perftech" in data
    assert "st:refresh" in data

    running = formatter.perf_keyboard(running=True, has_run=True)
    data = [button["callback_data"] for row in running["inline_keyboard"] for button in row]
    assert "st:perfrun" not in data

    tech = formatter.perf_tech_keyboard()
    data = [button["callback_data"] for row in tech["inline_keyboard"] for button in row]
    assert "st:perf" in data
