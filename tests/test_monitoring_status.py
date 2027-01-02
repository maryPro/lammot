"""tests/test_monitoring_status.py — aggregation, timeouts, caching and rendering."""

import asyncio
from datetime import datetime, timezone

import httpx
import pytest

from app.monitoring import formatter, status
from app.monitoring.types import CheckResult, Report, Section, Status, overall_status

NOW = datetime(2027, 1, 2, 12, 34, 5, tzinfo=timezone.utc)


def test_overall_precedence():
    assert overall_status([Status.PASS, Status.PASS]) is Status.PASS
    assert overall_status([Status.PASS, Status.UNKNOWN]) is Status.WARNING
    assert overall_status([Status.PASS, Status.WARNING]) is Status.WARNING
    assert overall_status([Status.WARNING, Status.FAIL]) is Status.FAIL
    assert overall_status([]) is Status.UNKNOWN
    assert overall_status([Status.UNKNOWN]) is Status.UNKNOWN


async def test_timeout_becomes_unknown():
    async def slow():
        await asyncio.sleep(0.2)
        return CheckResult("x", Status.PASS)

    result = await status.run_check("x", slow, timeout=0.01, source="test")

    assert result.status is Status.UNKNOWN
    assert "таймаут" in result.detail


async def test_exception_becomes_unknown():
    async def boom():
        raise RuntimeError("secret detail")

    result = await status.run_check("x", boom, timeout=1, source="test")

    assert result.status is Status.UNKNOWN
    assert "RuntimeError" in result.detail


async def test_ttl_cache_keeps_measured_at():
    cache = status.TTLCache()
    calls = []

    async def factory():
        calls.append(1)
        return CheckResult("k", Status.PASS, measured_at=NOW)

    first = await cache.get_or_compute("k", 60, factory)
    second = await cache.get_or_compute("k", 60, factory)

    assert len(calls) == 1
    assert first is second
    assert second.measured_at == NOW


async def test_ttl_cache_expires():
    cache = status.TTLCache()
    calls = []

    async def factory():
        calls.append(1)
        return CheckResult("k", Status.PASS, measured_at=NOW)

    await cache.get_or_compute("k", 0.01, factory)
    await asyncio.sleep(0.02)
    await cache.get_or_compute("k", 0.01, factory)
    assert len(calls) == 2


def _summary(key, value, status_value=Status.PASS):
    return CheckResult(key, status_value, value, source="test", measured_at=NOW)


def _report(**overrides):
    values = {
        "bot.summary": "онлайн, uptime 3 д 4 ч, рестартов 24ч: 0",
        "server.summary": "CPU 12%, RAM 780/1900 МБ, диск 7%",
        "db.summary": "78 КБ, 2 польз., 2 плейлиста, 14 треков",
        "music.summary": "canary 14 мин назад, yt-dlp 2026.12.12, bgutil 🟢",
        "playback.last": "раздел появится после Phase 2",
        "updates.summary": "b9e7e51, деплой 01.01 14:47",
        "errors.summary": "0 ERROR · 3 WARNING",
        "tests.last": "не запускались",
    }
    values.update(overrides)
    checks = {key: _summary(key, value) for key, value in values.items()}
    sections = [
        Section("bot", "🤖 Бот", [checks["bot.summary"]]),
        Section("server", "🖥 Сервер и ресурсы", [checks["server.summary"]]),
        Section("database", "🗄 База и хранилище", [checks["db.summary"]]),
        Section("music", "🎵 Музыка", [checks["music.summary"]]),
        Section("playback", "⏱ Играет", [checks["playback.last"]]),
        Section("updates", "📦 Обновление", [checks["updates.summary"]]),
        Section("errors", "📋 Ошибки", [checks["errors.summary"]]),
        Section("tests", "🧪 Автотесты", [checks["tests.last"]]),
    ]
    return Report(generated_at=NOW, sections=sections)


def test_render_main_has_status_and_measured_time():
    text = formatter.render_main(_report(), tz="UTC")

    assert "Lammot" in text
    assert "Проверено:" in text
    assert "ИТОГ" in text
    assert "онлайн, uptime" in text
    assert "12:34:05" in text


def test_render_main_escapes_html():
    text = formatter.render_main(
        _report(**{"bot.summary": "<script>alert('x')</script>&"}), tz="Europe/Berlin"
    )

    assert "<script>" not in text
    assert "&lt;script&gt;" in text


def test_render_main_shows_warning_in_overall():
    report = _report()
    report.sections[1].checks.append(
        CheckResult("host.cpu", Status.WARNING, "CPU 91%", source="test", measured_at=NOW)
    )
    text = formatter.render_main(report, tz="Europe/Berlin")
    assert "ЕСТЬ ПРЕДУПРЕЖДЕНИЯ" in text


def test_paginate_keeps_all_lines():
    text = "\n".join(f"line {i} " + "x" * 100 for i in range(100))
    pages = formatter.paginate(text, limit=1000)

    assert len(pages) > 1
    assert all(len(page) <= 1000 for page in pages)
    assert "line 0" in pages[0]
    assert "line 99" in pages[-1]


def test_paginate_splits_single_long_line():
    pages = formatter.paginate("x" * 2500, limit=1000)
    assert all(len(page) <= 1000 for page in pages)
    assert "".join(pages) == "x" * 2500


def test_main_keyboard_callbacks_fit():
    keyboard = formatter.main_keyboard()
    buttons = [b for row in keyboard["inline_keyboard"] for b in row]
    assert buttons
    for button in buttons:
        assert len(button["callback_data"].encode()) <= 64


def _group(**overrides):
    group = {
        "fingerprint": "E-1234abcd",
        "count": 2,
        "category": "cdn_blocked",
        "title": "CDN отклонил ссылку",
        "explanation": "ссылка устарела или нет PO-токена",
        "impact": "трек может не заиграть",
        "source": "lammot.api",
        "logger": "lammot.api",
        "last_seen": "2027-01-02T10:00:00+00:00",
        "first_seen": "2027-01-02T09:00:00+00:00",
        "sample_message": "Audio: CDN answered 403",
    }
    group.update(overrides)
    return group


def test_render_errors_and_copy_button():
    groups = [_group()]
    text = formatter.render_errors(groups, tz="Europe/Berlin")
    assert "E-1234abcd" in text
    assert "CDN отклонил ссылку" in text

    keyboard = formatter.errors_keyboard(groups, page=0, pages=1)
    copies = [b for row in keyboard["inline_keyboard"] for b in row if "copy_text" in b]
    assert copies
    assert copies[0]["copy_text"]["text"].startswith("E-1234abcd")


def test_render_empty_errors():
    text = formatter.render_errors([], tz="Europe/Berlin")
    assert "ошибок не обнаружено" in text.lower()


async def test_build_report_without_data_is_honest(tmp_path, temp_db, monkeypatch):
    config = status.MonitoringConfig(
        data_dir=str(tmp_path / "data"),
        ops_dir=str(tmp_path / "ops"),
        monitor_dir=str(tmp_path / "monitoring"),
        db_path=str(tmp_path / "test.db"),
        tz="Europe/Berlin",
    )
    report = await status.build_report(client=None, bot_token="", config=config, now=NOW)

    assert isinstance(report, Report)
    assert report.generated_at == NOW
    assert report.find("host.cpu").status is Status.UNKNOWN
    assert report.status in (Status.WARNING, Status.UNKNOWN)


def test_format_duration():
    assert formatter.format_duration(90 * 60) == "1 ч 30 мин"
    assert formatter.format_duration(45) == "0 мин"


async def test_build_report_uses_client_and_caches_probes(
    tmp_path, temp_db, monkeypatch
):
    from app.monitoring import health as health_module

    monkeypatch.setenv("BGUTIL_BASE_URL", "http://bgutil.test:4416")
    health_module.reset_cache()
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if request.url.path == "/healthz":
            return httpx.Response(200, json={"ok": True})
        if request.url.path.endswith("/getMe"):
            return httpx.Response(
                200, json={"ok": True, "result": {"username": "lammot_bot"}}
            )
        return httpx.Response(200, text="ok")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    config = status.MonitoringConfig(
        data_dir=str(tmp_path / "data"),
        ops_dir=str(tmp_path / "ops"),
        monitor_dir=str(tmp_path / "monitoring"),
        db_path=str(tmp_path / "test.db"),
    )
    cache = status.TTLCache()
    try:
        first = await status.build_report(
            client=client, bot_token="test", config=config, now=NOW, cache=cache
        )
        second = await status.build_report(
            client=client, bot_token="test", config=config, now=NOW, cache=cache
        )
    finally:
        await client.aclose()

    assert first.find("bot.healthz").status is Status.PASS
    assert first.find("bot.identity").value == "@lammot_bot"
    assert second.find("bot.healthz").measured_at == NOW
    assert calls.count("/healthz") == 1
    assert calls.count("/ping") == 1


async def test_host_checks_keep_sample_time(tmp_path, temp_db):
    import json
    from datetime import timedelta

    sample_ts = NOW - timedelta(minutes=5)
    ops = tmp_path / "ops"
    ops.mkdir()
    sample = {
        "ts": sample_ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "host": {
            "cpu_percent": 12.0,
            "mem_total_bytes": 1000,
            "mem_available_bytes": 500,
            "disk_total_bytes": 1000,
            "disk_free_bytes": 900,
            "uptime_seconds": 100.0,
        },
        "container": {
            "id": "abc",
            "status": "running",
            "running": True,
            "restart_count": 0,
            "started_at": (NOW - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "health_status": "healthy",
            "health_log": [],
        },
    }
    (ops / "ops-20270102.jsonl").write_text(json.dumps(sample) + "\n")
    config = status.MonitoringConfig(
        data_dir=str(tmp_path / "data"),
        ops_dir=str(ops),
        monitor_dir=str(tmp_path / "monitoring"),
        db_path=str(tmp_path / "test.db"),
    )

    report = await status.build_report(
        client=None, config=config, now=NOW, cache=status.TTLCache()
    )

    assert report.find("host.cpu").measured_at == sample_ts
    assert report.find("server.summary").measured_at == sample_ts


async def test_collect_errors_is_cached(tmp_path, monkeypatch):
    calls = []

    def fake_read(monitor_dir, *, hours=24, now=None):
        calls.append(monitor_dir)
        return []

    monkeypatch.setattr(status.errors_module, "read_entries", fake_read)
    config = status.MonitoringConfig(monitor_dir=str(tmp_path / "monitoring"))
    cache = status.TTLCache()

    await status.collect_errors(config, NOW, cache)
    await status.collect_errors(config, NOW, cache)

    assert calls == [config.monitor_dir]


# ------------------------------------------------------------ phase 2: playback
def _write_perf(directory, records):
    import json

    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "perf.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n")
    return path


def _perf(kind, ts, **fields):
    payload = {"ts": ts.strftime("%Y-%m-%dT%H:%M:%SZ"), "kind": kind}
    payload.update(fields)
    return payload


async def test_build_report_reads_playback_history(tmp_path, temp_db):
    from datetime import timedelta

    _write_perf(
        tmp_path / "monitoring",
        [
            _perf("audio", NOW - timedelta(minutes=5), first_chunk_ms=250.0, ok=True),
            _perf("audio", NOW - timedelta(minutes=4), first_chunk_ms=350.0, ok=True),
            _perf("stream", NOW - timedelta(minutes=4), resolve_ms=20.0, cache="hit", ok=True),
            _perf("stream", NOW - timedelta(minutes=3), resolve_ms=2000.0, cache="miss", ok=True),
            _perf("canary", NOW - timedelta(minutes=10), duration_ms=3000.0, ok=True),
        ],
    )
    config = status.MonitoringConfig(
        data_dir=str(tmp_path / "data"),
        ops_dir=str(tmp_path / "ops"),
        monitor_dir=str(tmp_path / "monitoring"),
        db_path=str(tmp_path / "test.db"),
    )

    report = await status.build_report(
        client=None, config=config, now=NOW, cache=status.TTLCache()
    )

    last = report.find("playback.last")
    assert last.status is Status.PASS
    assert "первый байт" in last.value
    assert report.find("playback.audio").status is Status.PASS
    assert "2 изм." in report.find("playback.audio").value
    assert report.find("playback.resolve").status is Status.PASS
    assert "warm" in report.find("playback.resolve").value
    assert report.section("playback") is not None


async def test_playback_failure_is_warning(tmp_path, temp_db):
    from datetime import timedelta

    _write_perf(
        tmp_path / "monitoring",
        [
            _perf("audio", NOW - timedelta(minutes=5), first_chunk_ms=250.0, ok=True),
            _perf("audio", NOW - timedelta(minutes=1), ok=False, error="timeout"),
        ],
    )
    config = status.MonitoringConfig(
        data_dir=str(tmp_path / "data"),
        ops_dir=str(tmp_path / "ops"),
        monitor_dir=str(tmp_path / "monitoring"),
        db_path=str(tmp_path / "test.db"),
    )

    report = await status.build_report(
        client=None, config=config, now=NOW, cache=status.TTLCache()
    )

    assert report.find("playback.audio").status is Status.WARNING
    assert report.find("playback.last").status is Status.WARNING


async def test_playback_without_history_is_unknown(tmp_path, temp_db):
    config = status.MonitoringConfig(
        data_dir=str(tmp_path / "data"),
        ops_dir=str(tmp_path / "ops"),
        monitor_dir=str(tmp_path / "monitoring"),
        db_path=str(tmp_path / "test.db"),
    )

    report = await status.build_report(
        client=None, config=config, now=NOW, cache=status.TTLCache()
    )

    assert report.find("playback.last").status is Status.UNKNOWN
    assert report.find("playback.audio").status is Status.UNKNOWN


async def test_canary_fail_streak_fails_the_playback_check(tmp_path, temp_db):
    from datetime import timedelta

    _write_perf(
        tmp_path / "monitoring",
        [
            _perf("canary", NOW - timedelta(minutes=30), duration_ms=1000.0, ok=False),
            _perf("canary", NOW - timedelta(minutes=20), duration_ms=1000.0, ok=False),
            _perf("canary", NOW - timedelta(minutes=10), duration_ms=1000.0, ok=False),
        ],
    )
    config = status.MonitoringConfig(
        data_dir=str(tmp_path / "data"),
        ops_dir=str(tmp_path / "ops"),
        monitor_dir=str(tmp_path / "monitoring"),
        db_path=str(tmp_path / "test.db"),
        canary_fail_streak=3,
    )

    report = await status.build_report(
        client=None, config=config, now=NOW, cache=status.TTLCache()
    )

    assert report.find("playback.canary").status is Status.FAIL


async def test_db_size_check_uses_the_threshold(tmp_path, temp_db):
    config = status.MonitoringConfig(
        data_dir=str(tmp_path / "data"),
        ops_dir=str(tmp_path / "ops"),
        monitor_dir=str(tmp_path / "monitoring"),
        db_path=str(tmp_path / "test.db"),
        db_max_mb=0.000001,
    )

    report = await status.build_report(
        client=None, config=config, now=NOW, cache=status.TTLCache()
    )

    assert report.find("db.size") is not None
    assert report.find("db.size").status is Status.WARNING


async def test_bot_restarts_check_is_reported(tmp_path, temp_db):
    import json
    from datetime import timedelta

    ops = tmp_path / "ops"
    ops.mkdir()

    def sample(ts, restarts):
        return {
            "ts": ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "host": {},
            "container": {
                "id": "abc",
                "status": "running",
                "running": True,
                "restart_count": restarts,
                "started_at": (NOW - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "health_status": "healthy",
                "health_log": [],
            },
        }

    (ops / "ops-20270102.jsonl").write_text(
        json.dumps(sample(NOW - timedelta(hours=2), 0)) + "\n"
        + json.dumps(sample(NOW, 2)) + "\n"
    )
    config = status.MonitoringConfig(
        data_dir=str(tmp_path / "data"),
        ops_dir=str(ops),
        monitor_dir=str(tmp_path / "monitoring"),
        db_path=str(tmp_path / "test.db"),
    )

    report = await status.build_report(
        client=None, config=config, now=NOW, cache=status.TTLCache()
    )

    restarts = report.find("bot.restarts")
    assert restarts is not None
    assert restarts.status is Status.WARNING
    assert restarts.value == "2"
