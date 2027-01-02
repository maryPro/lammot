"""tests/test_monitoring_handlers.py — /status, callbacks and owner-only access."""

from datetime import datetime, timezone

from app.monitoring import handlers, perf_test
from app.monitoring.status import MonitoringConfig
from app.monitoring.types import CheckResult, Report, Section, Status

NOW = datetime(2027, 1, 2, 12, 0, 0, tzinfo=timezone.utc)


def _report():
    check = CheckResult("bot.summary", Status.PASS, "онлайн", measured_at=NOW)
    return Report(generated_at=NOW, sections=[Section("bot", "🤖 Бот", [check])])


def _configure(monkeypatch, tmp_path):
    calls = []

    async def fake_call(client, token, method, payload):
        calls.append((method, payload))
        return {"message_id": 10}

    monkeypatch.setattr(handlers.bot, "call", fake_call)
    perf_test.reset()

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
    return calls


def _message(text, user_id=42, message_id=5):
    return {
        "message": {
            "message_id": message_id,
            "chat": {"id": user_id},
            "from": {"id": user_id},
            "text": text,
        }
    }


def _callback(data, user_id=42, message_id=9):
    return {
        "callback_query": {
            "id": "cb-1",
            "from": {"id": user_id},
            "data": data,
            "message": {"message_id": message_id, "chat": {"id": user_id}},
        }
    }


async def test_stranger_gets_no_reply(monkeypatch, tmp_path):
    calls = _configure(monkeypatch, tmp_path)
    monkeypatch.setenv("OWNER_TG_IDS", "42")

    handled = await handlers.handle(_message("/status", user_id=999))

    assert handled is False
    assert calls == []


async def test_owner_gets_html_report(monkeypatch, tmp_path):
    calls = _configure(monkeypatch, tmp_path)
    monkeypatch.setenv("OWNER_TG_IDS", "42")

    handled = await handlers.handle(_message("/status"))

    assert handled is True
    method, payload = calls[0]
    assert method == "sendMessage"
    assert payload["chat_id"] == 42
    assert payload["parse_mode"] == "HTML"
    assert payload["text"]
    assert payload["reply_markup"]["inline_keyboard"]


async def test_status_with_bot_suffix_is_recognized(monkeypatch, tmp_path):
    calls = _configure(monkeypatch, tmp_path)
    monkeypatch.setenv("OWNER_TG_IDS", "42")

    assert await handlers.handle(_message("/status@lammot_bot")) is True
    assert calls


async def test_unrelated_message_is_ignored(monkeypatch, tmp_path):
    calls = _configure(monkeypatch, tmp_path)
    monkeypatch.setenv("OWNER_TG_IDS", "42")

    assert await handlers.handle(_message("/start")) is False
    assert calls == []


async def test_callback_refresh_answers_and_edits(monkeypatch, tmp_path):
    calls = _configure(monkeypatch, tmp_path)
    monkeypatch.setenv("OWNER_TG_IDS", "42")

    handled = await handlers.handle(_callback("st:refresh"))

    assert handled is True
    methods = [method for method, _ in calls]
    assert "answerCallbackQuery" in methods
    assert "editMessageText" in methods
    edit = next(payload for method, payload in calls if method == "editMessageText")
    assert edit["message_id"] == 9
    assert edit["parse_mode"] == "HTML"


async def test_callback_from_stranger_is_ignored(monkeypatch, tmp_path):
    calls = _configure(monkeypatch, tmp_path)
    monkeypatch.setenv("OWNER_TG_IDS", "42")

    assert await handlers.handle(_callback("st:refresh", user_id=999)) is False
    assert calls == []


async def test_refresh_is_throttled(monkeypatch, tmp_path):
    calls = _configure(monkeypatch, tmp_path)
    monkeypatch.setenv("OWNER_TG_IDS", "42")

    await handlers.handle(_callback("st:refresh"))
    calls.clear()
    await handlers.handle(_callback("st:refresh"))

    methods = [method for method, _ in calls]
    assert "answerCallbackQuery" in methods
    assert "editMessageText" not in methods


async def test_unknown_callback_is_ignored(monkeypatch, tmp_path):
    calls = _configure(monkeypatch, tmp_path)
    monkeypatch.setenv("OWNER_TG_IDS", "42")

    assert await handlers.handle(_callback("st:unknown")) is False
    assert calls == []


async def test_section_callbacks_edit_the_message(monkeypatch, tmp_path):
    calls = _configure(monkeypatch, tmp_path)
    monkeypatch.setenv("OWNER_TG_IDS", "42")

    for data in ("st:db", "st:srv", "st:upd", "st:err:0", "st:perf"):
        calls.clear()
        assert await handlers.handle(_callback(data)) is True, data
        assert "editMessageText" in [method for method, _ in calls], data


async def test_edit_retries_after_429(monkeypatch, tmp_path):
    calls = _configure(monkeypatch, tmp_path)
    monkeypatch.setenv("OWNER_TG_IDS", "42")
    attempts = {"edit": 0}

    async def flaky(client, token, method, payload):
        calls.append((method, payload))
        if method == "editMessageText":
            attempts["edit"] += 1
            if attempts["edit"] == 1:
                raise handlers.bot.TelegramError(
                    "editMessageText: Too Many Requests: retry after 0"
                )
        return {}

    monkeypatch.setattr(handlers.bot, "call", flaky)

    assert await handlers.handle(_callback("st:refresh")) is True
    assert attempts["edit"] == 2


async def test_telegram_error_does_not_escape(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    monkeypatch.setenv("OWNER_TG_IDS", "42")

    async def boom(client, token, method, payload):
        raise handlers.bot.TelegramError(f"{method}: HTTPError")

    monkeypatch.setattr(handlers.bot, "call", boom)

    assert await handlers.handle(_message("/status")) is True


# ------------------------------------------------------- phase 2: performance
def _perf_report():
    playback_checks = [
        CheckResult("playback.last", Status.PASS, "последний первый байт 5 мин назад (250 мс)", measured_at=NOW),
        CheckResult("playback.audio", Status.PASS, "2 изм., avg 300 мс", measured_at=NOW),
    ]
    return Report(
        generated_at=NOW,
        sections=[
            Section("bot", "🤖 Бот", [CheckResult("bot.summary", Status.PASS, "онлайн", measured_at=NOW)]),
            Section("playback", "🎵 Производительность", playback_checks),
        ],
    )


async def test_perf_callback_renders_the_new_screen(monkeypatch, tmp_path):
    calls = _configure(monkeypatch, tmp_path)
    monkeypatch.setenv("OWNER_TG_IDS", "42")

    assert await handlers.handle(_callback("st:perf")) is True
    edit = next(payload for method, payload in calls if method == "editMessageText")
    assert "ПРОИЗВОДИТЕЛЬНОСТЬ" in edit["text"]
    assert "Проверок ещё не было" in edit["text"]
    assert "появится после Phase 2" not in edit["text"]


async def test_perf_technical_details_are_behind_a_button(monkeypatch, tmp_path):
    calls = _configure(monkeypatch, tmp_path)
    monkeypatch.setenv("OWNER_TG_IDS", "42")

    async def factory():
        return _perf_report()

    handlers._runtime.report_factory = factory

    assert await handlers.handle(_callback("st:perftech")) is True
    edit = next(payload for method, payload in calls if method == "editMessageText")
    assert "первый байт" in edit["text"]


async def test_perf_run_without_environment_is_explained(monkeypatch, tmp_path):
    calls = _configure(monkeypatch, tmp_path)
    monkeypatch.setenv("OWNER_TG_IDS", "42")

    assert await handlers.handle(_callback("st:perfrun")) is True
    answers = [payload for method, payload in calls if method == "answerCallbackQuery"]
    assert answers
    edit = next(payload for method, payload in calls if method == "editMessageText")
    assert "недоступна" in edit["text"].lower()
