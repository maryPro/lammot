"""
app/monitoring/handlers.py — /status and its callback buttons.

The webhook calls ``handle`` inside a background task, so Telegram gets its
200 immediately and a slow check never triggers a retry.  Only OWNER_TG_IDS
(or the legacy OWNER_TG_ID) may use the command or the buttons; everyone else
is ignored silently — the bot never reveals that /status exists.

The caller (app/main.py) configures the runtime once at startup.  Until then
``handle`` returns False, which keeps tests and early updates safe.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, Optional

from app import bot
from app.monitoring import errors as errors_module
from app.monitoring import formatter
from app.monitoring import perf_test
from app.monitoring import permissions
from app.monitoring import status
from app.monitoring.types import Report

logger = logging.getLogger("lammot.monitoring")

_STATUS_RE = re.compile(r"^/status(?:@\w+)?\s*$")
_CALLBACK_PREFIX = "st:"
_REFRESH_THROTTLE_SECONDS = 5.0
_RETRY_AFTER_RE = re.compile(r"retry after (\d+)", re.I)
_MAX_RETRY_SECONDS = 10
_CALLBACKS = {
    "st:refresh",
    "st:perf",
    "st:perfrun",
    "st:perftech",
    "st:db",
    "st:err",
    "st:upd",
    "st:srv",
}


@dataclass
class Runtime:
    http_getter: Callable[[], Any]
    bot_token: str
    config: status.MonitoringConfig
    report_factory: Optional[Callable[[], Awaitable[Report]]] = None


_runtime: Optional[Runtime] = None
_last_refresh: Dict[int, float] = {}


def configure(
    *,
    http_getter: Callable[[], Any],
    bot_token: str,
    config: status.MonitoringConfig,
    report_factory: Optional[Callable[[], Awaitable[Report]]] = None,
) -> Runtime:
    global _runtime
    _runtime = Runtime(
        http_getter=http_getter,
        bot_token=bot_token,
        config=config,
        report_factory=report_factory,
    )
    _last_refresh.clear()
    return _runtime


def reset() -> None:
    global _runtime
    _runtime = None
    _last_refresh.clear()


def _call(method: str, payload: Dict[str, Any]) -> Awaitable[Any]:
    runtime = _runtime
    if runtime is None:
        raise bot.TelegramError(f"{method}: monitoring is not configured")
    return bot.call(runtime.http_getter(), runtime.bot_token, method, payload)


async def _safe_call(method: str, payload: Dict[str, Any]) -> None:
    for attempt in (0, 1):
        try:
            await _call(method, payload)
            return
        except bot.TelegramError as exc:
            retry = _RETRY_AFTER_RE.search(str(exc))
            if attempt == 0 and retry and method in ("editMessageText", "sendMessage"):
                delay = min(int(retry.group(1)), _MAX_RETRY_SECONDS)
                logger.info("monitoring %s throttled, retrying in %s s", method, delay)
                await asyncio.sleep(delay)
                continue
            logger.warning("monitoring %s failed: %s", method, exc)
            return
        except Exception as exc:  # never let a monitoring reply break the webhook task
            logger.warning("monitoring %s failed: %s", method, type(exc).__name__)
            return


async def _build_report() -> Optional[Report]:
    runtime = _runtime
    if runtime is None:
        return None
    try:
        if runtime.report_factory is not None:
            return await runtime.report_factory()
        return await status.build_report(
            client=runtime.http_getter(),
            bot_token=runtime.bot_token,
            config=runtime.config,
        )
    except Exception as exc:
        logger.warning("monitoring report failed: %s", type(exc).__name__)
        return None


def _tz() -> str:
    return _runtime.config.tz if _runtime is not None else formatter.DEFAULT_TZ


def _start_message(update: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    message = update.get("message") or {}
    text = (message.get("text") or "").strip()
    if not _STATUS_RE.match(text):
        return None
    sender = (message.get("from") or {}).get("id")
    chat_id = (message.get("chat") or {}).get("id")
    if chat_id is None or not permissions.is_allowed(sender):
        return None
    return {"chat_id": chat_id, "sender_id": sender}


def _callback(update: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    query = update.get("callback_query") or {}
    data = str(query.get("data") or "")
    if not data.startswith(_CALLBACK_PREFIX):
        return None
    sender = (query.get("from") or {}).get("id")
    message = query.get("message") or {}
    chat_id = (message.get("chat") or {}).get("id")
    if chat_id is None or not permissions.is_allowed(sender):
        return None
    return {
        "id": query.get("id"),
        "data": data,
        "sender_id": sender,
        "chat_id": chat_id,
        "message_id": message.get("message_id"),
    }


async def handle(update: Dict[str, Any]) -> bool:
    """Handle /status and st:* callbacks.  Returns True when the update was ours."""
    if not isinstance(update, dict):
        return False
    if _runtime is None:
        return False

    start = _start_message(update)
    if start is not None:
        await _send_status(start["chat_id"])
        return True

    callback = _callback(update)
    if callback is None:
        return False
    return await _handle_callback(callback)


async def _send_status(chat_id: int) -> None:
    report = await _build_report()
    if report is None:
        await _safe_call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": "⚪ Не удалось собрать отчёт: проверки не выполнены.",
                "disable_web_page_preview": True,
            },
        )
        return
    text = formatter.render_main(report, tz=_tz())
    pages = formatter.paginate(text)
    for index, page in enumerate(pages):
        payload: Dict[str, Any] = {
            "chat_id": chat_id,
            "text": page,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if index == len(pages) - 1:
            payload["reply_markup"] = formatter.main_keyboard()
        await _safe_call("sendMessage", payload)


def _known_callback(data: str) -> bool:
    if data in _CALLBACKS:
        return True
    if data.startswith("st:err:"):
        return True
    return False


async def _handle_callback(callback: Dict[str, Any]) -> bool:
    data = callback["data"]
    if not _known_callback(data):
        return False

    sender_id = callback["sender_id"]
    if data == "st:refresh":
        now = time.monotonic()
        last = _last_refresh.get(sender_id, 0.0)
        if now - last < _REFRESH_THROTTLE_SECONDS:
            await _answer(callback, "Подожди пару секунд")
            return True
        _last_refresh[sender_id] = now

    if data == "st:perfrun":
        await _handle_perf_run(callback)
        return True

    if data == "st:perf":
        await _answer(callback, None)
        await _show_perf(callback)
        return True

    await _answer(callback, None)

    report = await _build_report()
    if report is None:
        await _edit_set(
            callback,
            "⚪ Не удалось собрать отчёт: проверки не выполнены.",
            formatter.back_keyboard(),
        )
        return True

    if data == "st:refresh":
        text = formatter.render_main(report, tz=_tz())
        keyboard = formatter.main_keyboard()
    elif data == "st:perftech":
        try:
            view = await perf_test.last_report()
        except Exception:  # noqa: BLE001 - the section must still render
            view = None
        text = formatter.render_playback(
            report,
            tz=_tz(),
            results=getattr(view, "results", None) if view else None,
        )
        keyboard = formatter.perf_tech_keyboard()
    elif data == "st:db":
        section = report.section("database")
        text = formatter.render_section(
            section.title if section else "🗄 База и хранилище",
            section.checks if section else [],
            tz=_tz(),
        )
        keyboard = formatter.back_keyboard()
    elif data == "st:srv":
        section = report.section("server")
        text = formatter.render_section(
            section.title if section else "🖥 Сервер и ресурсы",
            section.checks if section else [],
            tz=_tz(),
        )
        keyboard = formatter.back_keyboard()
    elif data == "st:upd":
        section = report.section("updates")
        text = formatter.render_section(
            section.title if section else "📦 Обновление",
            section.checks if section else [],
            tz=_tz(),
        )
        keyboard = formatter.back_keyboard()
    elif data.startswith("st:err"):
        entries = await status.collect_errors(_runtime.config)
        groups = errors_module.group_entries(entries)
        page = _page_from(data)
        pages = formatter.paginate(formatter.render_errors(groups, tz=_tz()))
        page = min(max(page, 0), len(pages) - 1)
        text = pages[page]
        keyboard = formatter.errors_keyboard(groups, page=page, pages=len(pages))
        await _edit_set(callback, text, keyboard)
        return True
    else:  # pragma: no cover - _known_callback already filtered
        return False

    await _edit_set(callback, text, keyboard)
    return True


def _perf_notifier(callback: Dict[str, Any]):
    """Bind the run's progress updates to the message that was clicked."""

    async def notify(view: Any) -> None:
        text = formatter.render_perf_view(view, tz=_tz())
        keyboard = formatter.perf_keyboard(
            running=getattr(view, "stage", "") != perf_test.STAGE_DONE,
            has_run=True,
        )
        await _edit_set(callback, text, keyboard)

    return notify


async def _show_perf(callback: Dict[str, Any]) -> None:
    view = await perf_test.last_report()
    catalog = await perf_test.catalog_summary()
    text = formatter.render_perf_main(view, tz=_tz(), catalog=catalog)
    await _edit_set(
        callback,
        text,
        formatter.perf_keyboard(running=perf_test.active(), has_run=view is not None),
    )


async def _handle_perf_run(callback: Dict[str, Any]) -> None:
    outcome = await perf_test.start(_perf_notifier(callback))

    if outcome == perf_test.STARTED:
        await _answer(callback, "Проверка запущена")
        return
    if outcome == perf_test.BUSY:
        await _answer(
            callback,
            "Проверка уже выполняется. Дождитесь завершения текущего теста",
        )
        return
    if outcome == perf_test.COOLDOWN:
        await _answer(callback, "Слишком часто: подождите минуту")
        return

    await _answer(callback, None)
    if outcome == perf_test.BOT_CHECK:
        text = (
            "🔴 Источник временно недоступен: YouTube требует проверку (bot-check).\n"
            "Проверка не запущена."
        )
    elif outcome == perf_test.NO_CATALOG:
        text = (
            "⚪ Каталог пуст: новых композиций для проверки нет.\n"
            "Заполните каталог (deploy/seed-perf-catalog.py) и перезапустите контейнер."
        )
    else:
        text = "⚪ Тестовая среда недоступна: perf-browser не запущен или не настроен."
    await _edit_set(callback, text, formatter.perf_keyboard(has_run=True))


def _page_from(data: str) -> int:
    try:
        return int(data.rsplit(":", 1)[1])
    except (IndexError, ValueError):
        return 0


async def _answer(callback: Dict[str, Any], text: Optional[str]) -> None:
    payload: Dict[str, Any] = {"callback_query_id": callback.get("id")}
    if text:
        payload["text"] = text
        payload["show_alert"] = False
    await _safe_call("answerCallbackQuery", payload)


async def _edit_set(callback: Dict[str, Any], text: str, keyboard: Dict[str, Any]) -> None:
    payload = {
        "chat_id": callback["chat_id"],
        "message_id": callback["message_id"],
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
        "reply_markup": keyboard,
    }
    await _safe_call("editMessageText", payload)
