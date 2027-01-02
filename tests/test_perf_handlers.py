"""tests/test_perf_handlers.py — the perf screen and the ▶️ button wiring."""

from datetime import datetime, timezone

import pytest

from app.monitoring import handlers, perf_test
from app.monitoring.perf_stats import summarize
from app.monitoring.perf_test import PerfView
from app.monitoring.status import MonitoringConfig
from app.monitoring.types import CheckResult, Report, Section, Status

NOW = datetime(2027, 1, 2, 12, 0, 0, tzinfo=timezone.utc)


def _report():
    check = CheckResult("bot.summary", Status.PASS, "онлайн", measured_at=NOW)
    tech = CheckResult(
        "playback.audio",
        Status.PASS,
        "2 изм., avg 300 мс",
        measured_at=NOW,
        detail="серверная фаза до первого байта",
    )
    return Report(
        generated_at=NOW,
        sections=[
            Section("bot", "🤖 Бот", [check]),
            Section("playback", "🎵 Производительность", [tech]),
        ],
    )


def _configure(monkeypatch, tmp_path):
    calls = []

    async def fake_call(client, token, method, payload):
        calls.append((method, payload))
        return {"message_id": 10}

    monkeypatch.setattr(handlers.bot, "call", fake_call)

    async def factory():
        return _report()

    handlers.configure(
        http_getter=lambda: None,
        bot_token="test-bot-token",
        config=MonitoringConfig(
            data_dir=str(tmp_path / "data"),
            ops_dir=str(tmp_path / "ops"),
            monitor_dir=str(tmp_path / "monitoring"),
            db_path=str(tmp_path / "test.db"),
        ),
        report_factory=factory,
    )
    monkeypatch.setenv("OWNER_TG_IDS", "42")
    return calls


def _callback(data, user_id=42, message_id=9):
    return {
        "callback_query": {
            "id": "cb-1",
            "from": {"id": user_id},
            "data": data,
            "message": {"message_id": message_id, "chat": {"id": user_id}},
        }
    }


def _edits(calls):
    return [payload for method, payload in calls if method == "editMessageText"]


def _answers(calls):
    return [payload for method, payload in calls if method == "answerCallbackQuery"]


def _view(stage="done", status="completed", results=None):
    tracks = results or []
    return PerfView(
        stage=stage,
        status=status,
        run_id="run-1",
        started_at=NOW,
        finished_at=NOW,
        results=tracks,
        progress_total=5,
        summary=summarize(tracks),
    )


async def test_perf_screen_without_history(monkeypatch, tmp_path):
    calls = _configure(monkeypatch, tmp_path)

    async def no_report():
        return None

    async def no_catalog():
        return {"unused_total": 0}

    monkeypatch.setattr(perf_test, "last_report", no_report)
    monkeypatch.setattr(perf_test, "catalog_summary", no_catalog)
    monkeypatch.setattr(perf_test, "active", lambda: False)

    assert await handlers.handle(_callback("st:perf")) is True

    edit = _edits(calls)[-1]
    assert "Проверок ещё не было" in edit["text"]
    buttons = [
        button["callback_data"]
        for row in edit["reply_markup"]["inline_keyboard"]
        for button in row
    ]
    assert "st:perfrun" in buttons


async def test_perf_screen_with_history(monkeypatch, tmp_path):
    calls = _configure(monkeypatch, tmp_path)

    async def report():
        return _view()

    async def no_catalog():
        return {"unused_total": 5}

    monkeypatch.setattr(perf_test, "last_report", report)
    monkeypatch.setattr(perf_test, "catalog_summary", no_catalog)
    monkeypatch.setattr(perf_test, "active", lambda: False)

    assert await handlers.handle(_callback("st:perf")) is True

    edit = _edits(calls)[-1]
    assert "ПРОИЗВОДИТЕЛЬНОСТЬ" in edit["text"]
    assert "st:perftech" in [
        button["callback_data"]
        for row in edit["reply_markup"]["inline_keyboard"]
        for button in row
    ]


async def test_technical_details_are_still_available(monkeypatch, tmp_path):
    calls = _configure(monkeypatch, tmp_path)

    assert await handlers.handle(_callback("st:perftech")) is True

    edit = _edits(calls)[-1]
    assert "первый байт" in edit["text"]
    assert "st:perf" in [
        button["callback_data"]
        for row in edit["reply_markup"]["inline_keyboard"]
        for button in row
    ]


async def test_perf_run_starts_and_edits_the_message(monkeypatch, tmp_path):
    calls = _configure(monkeypatch, tmp_path)

    async def fake_start(notify):
        await notify(_view(stage="start", status="running"))
        return perf_test.STARTED

    monkeypatch.setattr(perf_test, "start", fake_start)

    assert await handlers.handle(_callback("st:perfrun")) is True

    assert _answers(calls)
    edit = _edits(calls)[-1]
    assert "Началось тестирование" in edit["text"]
    assert edit["message_id"] == 9


async def test_second_press_while_running_is_refused(monkeypatch, tmp_path):
    calls = _configure(monkeypatch, tmp_path)

    async def fake_start(notify):
        return perf_test.BUSY

    monkeypatch.setattr(perf_test, "start", fake_start)

    assert await handlers.handle(_callback("st:perfrun")) is True

    answers = _answers(calls)
    assert answers
    assert "уже выполняется" in answers[-1]["text"].lower()
    assert not _edits(calls)


async def test_cooldown_is_explained(monkeypatch, tmp_path):
    calls = _configure(monkeypatch, tmp_path)

    async def fake_start(notify):
        return perf_test.COOLDOWN

    monkeypatch.setattr(perf_test, "start", fake_start)

    assert await handlers.handle(_callback("st:perfrun")) is True
    assert "подождите" in _answers(calls)[-1]["text"].lower()


async def test_empty_catalog_is_explained(monkeypatch, tmp_path):
    calls = _configure(monkeypatch, tmp_path)

    async def fake_start(notify):
        return perf_test.NO_CATALOG

    monkeypatch.setattr(perf_test, "start", fake_start)

    assert await handlers.handle(_callback("st:perfrun")) is True
    assert "каталог" in _edits(calls)[-1]["text"].lower()


async def test_bot_check_blocks_the_run(monkeypatch, tmp_path):
    calls = _configure(monkeypatch, tmp_path)

    async def fake_start(notify):
        return perf_test.BOT_CHECK

    monkeypatch.setattr(perf_test, "start", fake_start)

    assert await handlers.handle(_callback("st:perfrun")) is True
    assert "bot-check" in _edits(calls)[-1]["text"]


async def test_unavailable_environment_is_explained(monkeypatch, tmp_path):
    calls = _configure(monkeypatch, tmp_path)

    async def fake_start(notify):
        return perf_test.UNAVAILABLE

    monkeypatch.setattr(perf_test, "start", fake_start)

    assert await handlers.handle(_callback("st:perfrun")) is True
    assert "недоступна" in _edits(calls)[-1]["text"].lower()


async def test_progress_edits_use_the_same_message(monkeypatch, tmp_path):
    calls = _configure(monkeypatch, tmp_path)

    async def fake_start(notify):
        await notify(_view(stage="start", status="running"))
        await notify(_view(stage="progress", status="running"))
        await notify(_view(stage="done", status="completed"))
        return perf_test.STARTED

    monkeypatch.setattr(perf_test, "start", fake_start)

    assert await handlers.handle(_callback("st:perfrun")) is True

    edits = _edits(calls)
    assert len(edits) == 3
    assert {edit["message_id"] for edit in edits} == {9}
    assert "Проверка выполняется" in edits[1]["text"]
    assert "Проверка завершена" in edits[2]["text"]


async def test_stranger_cannot_run_the_test(monkeypatch, tmp_path):
    calls = _configure(monkeypatch, tmp_path)

    assert await handlers.handle(_callback("st:perfrun", user_id=999)) is False
    assert calls == []
