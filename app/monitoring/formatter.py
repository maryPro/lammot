"""
app/monitoring/formatter.py — HTML rendering, pagination and keyboards.

Telegram rejects messages longer than 4096 characters and parses HTML, so
every value that came from a log, an env var or a filename is escaped here.
Pagination splits on line boundaries and never drops text.
"""

from __future__ import annotations

import html
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.monitoring.host import human_duration
from app.monitoring.types import CheckResult, Report, Status

MESSAGE_LIMIT = 4096
DEFAULT_TZ = "Europe/Berlin"

_MAIN_KEYS = (
    "bot.summary",
    "server.summary",
    "db.summary",
    "music.summary",
    "playback.last",
    "updates.summary",
    "errors.summary",
    "tests.last",
)

_LABELS = {
    "bot.summary": "Бот",
    "server.summary": "Сервер",
    "db.summary": "База",
    "music.summary": "Музыка",
    "playback.last": "Играет",
    "updates.summary": "Обновления",
    "errors.summary": "Ошибки 24ч",
    "tests.last": "Автотесты",
}

_GROUP_LABELS = {
    "bot": "бот",
    "server": "сервер",
    "database": "база",
    "music": "музыка",
    "playback": "скорость",
    "errors": "ошибки",
    "updates": "обновления",
    "tests": "тесты",
}


def _tz(name: Optional[str]) -> ZoneInfo:
    try:
        return ZoneInfo(name or DEFAULT_TZ)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def format_time(value: Optional[datetime], tz: Optional[str] = None) -> str:
    if value is None:
        return "—"
    return value.astimezone(_tz(tz)).strftime("%H:%M:%S %Z")


def format_duration(seconds: Optional[float]) -> str:
    return human_duration(seconds)


def esc(value: Any) -> str:
    return html.escape(str(value), quote=False)


def _status_line(check: CheckResult) -> str:
    emoji = Status(check.status).emoji
    value = f" {esc(check.value)}" if check.value else ""
    detail = f" — {esc(check.detail)}" if check.detail else ""
    return f"{emoji} <b>{esc(check.key)}</b>{value}{detail}"


def render_main(report: Report, tz: Optional[str] = None) -> str:
    status = report.status
    measured = [check.measured_at for check in report.checks]
    if measured:
        oldest = min(measured)
        newest = max(measured)
        if oldest == newest:
            checked = esc(format_time(newest, tz))
        else:
            checked = f"{esc(format_time(oldest, tz))} – {esc(format_time(newest, tz))}"
    else:
        checked = esc(format_time(report.generated_at, tz))
    lines = [
        f"{status.emoji} <b>Lammot</b> — {esc(status.label)}",
        f"Проверено: {checked}",
        "",
    ]
    for key in _MAIN_KEYS:
        check = report.find(key)
        label = _LABELS.get(key, key)
        if check is None:
            lines.append(f"{label}: ⚪ нет данных")
            continue
        emoji = Status(check.status).emoji
        value = esc(check.value or check.detail or Status(check.status).label)
        lines.append(f"{label}: {emoji} {value}")

    groups = [
        f"{_GROUP_LABELS.get(section.key, section.key)} {section.status.emoji}"
        for section in report.sections
        if section.key in _GROUP_LABELS
    ]
    if groups:
        lines.append("")
        lines.append("Группы: " + ", ".join(groups))

    lines.append("")
    lines.append(f"ИТОГ: {status.emoji} {esc(_overall_text(status))}")
    reasons = _reasons(report)
    if reasons:
        lines.append("· " + "; ".join(reasons))
    return "\n".join(lines)


def _overall_text(status: Status) -> str:
    if status is Status.PASS:
        return "ВСЁ В НОРМЕ"
    if status is Status.WARNING:
        return "ЕСТЬ ПРЕДУПРЕЖДЕНИЯ"
    if status is Status.FAIL:
        return "ЕСТЬ ПРОБЛЕМЫ"
    return "НЕДОСТАТОЧНО ДАННЫХ"


def _reasons(report: Report, limit: int = 3) -> List[str]:
    reasons: List[str] = []
    for check in report.checks:
        if Status(check.status) is Status.PASS:
            continue
        piece = check.value or check.detail or check.key
        reasons.append(f"{check.key}: {esc(piece)}")
        if len(reasons) >= limit:
            break
    return reasons


def render_section(title: str, checks: Iterable[CheckResult], tz: Optional[str] = None) -> str:
    items = list(checks)
    lines = [f"<b>{esc(title)}</b>", ""]
    if not items:
        lines.append("⚪ нет данных")
    for check in items:
        lines.append(_status_line(check))
        if check.source:
            lines.append(f"   <i>источник: {esc(check.source)}</i>")
        if check.link:
            lines.append(f'   <a href="{esc(check.link)}">{esc(check.link)}</a>')
        lines.append("")
    if items:
        lines.append(f"Проверено: {esc(format_time(items[0].measured_at, tz))}")
    return "\n".join(lines).strip()


def render_errors(groups: List[Dict[str, Any]], tz: Optional[str] = None) -> str:
    lines = ["<b>📋 Ошибки за последние 24 часа</b>", ""]
    if not groups:
        lines.append("За последние 24 часа ошибок не обнаружено (проверено 24 ч).")
        return "\n".join(lines)
    for group in groups:
        count = int(group.get("count") or 1)
        lines.append(
            f"<b>{esc(group.get('fingerprint'))}</b> · {count}× · {esc(group.get('title'))}"
        )
        lines.append(f"   время: {esc(group.get('last_seen'))}")
        lines.append(f"   источник: {esc(group.get('logger'))}")
        lines.append(f"   что значит: {esc(group.get('explanation'))}")
        lines.append(f"   влияние: {esc(group.get('impact'))}")
        lines.append("")
    return "\n".join(lines).strip()


def error_copy_text(group: Dict[str, Any]) -> str:
    text = "\n".join(
        [
            f"{group.get('fingerprint')} · {group.get('count')}× · {group.get('category')}",
            f"уровень: {group.get('level')}",
            f"время: {group.get('last_seen')}",
            f"название: {group.get('title')}",
            f"техническая причина: {group.get('sample_message')}",
            f"описание: {group.get('explanation')}",
            f"влияние: {group.get('impact')}",
            f"источник: {group.get('logger')}",
        ]
    )
    # copy_text accepts 1–256 characters in the Bot API.
    return text[:256]


def paginate(text: str, limit: int = MESSAGE_LIMIT) -> List[str]:
    if limit <= 0:
        raise ValueError("limit must be positive")
    if len(text) <= limit:
        return [text]
    pages: List[str] = []
    current: List[str] = []
    current_len = 0
    for line in text.splitlines(keepends=True):
        while len(line) > limit:
            if current:
                pages.append("".join(current))
                current, current_len = [], 0
            pages.append(line[:limit])
            line = line[limit:]
        if current_len + len(line) > limit:
            pages.append("".join(current))
            current, current_len = [], 0
        current.append(line)
        current_len += len(line)
    if current:
        pages.append("".join(current))
    return [page for page in pages if page]


def main_keyboard() -> Dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {"text": "🔄 Обновить", "callback_data": "st:refresh"},
                {"text": "🎵 Производительность", "callback_data": "st:perf"},
            ],
            [
                {"text": "🗄 База", "callback_data": "st:db"},
                {"text": "📋 Ошибки", "callback_data": "st:err:0"},
            ],
            [
                {"text": "📦 Обновление", "callback_data": "st:upd"},
                {"text": "🖥 Сервер", "callback_data": "st:srv"},
            ],
        ]
    }


def back_keyboard(extra_rows: Optional[List[List[Dict[str, Any]]]] = None) -> Dict[str, Any]:
    rows: List[List[Dict[str, Any]]] = list(extra_rows or [])
    rows.append([{"text": "⬅️ Назад", "callback_data": "st:refresh"}])
    return {"inline_keyboard": rows}


def errors_keyboard(
    groups: List[Dict[str, Any]], *, page: int = 0, pages: int = 1
) -> Dict[str, Any]:
    rows: List[List[Dict[str, Any]]] = []
    for group in groups:
        rows.append(
            [
                {
                    "text": f"📋 {group.get('fingerprint')}",
                    "copy_text": {"text": error_copy_text(group)},
                }
            ]
        )
    if pages > 1:
        nav: List[Dict[str, Any]] = []
        if page > 0:
            nav.append({"text": "◀️", "callback_data": f"st:err:{page - 1}"})
        nav.append({"text": f"{page + 1}/{pages}", "callback_data": "st:err:0"})
        if page + 1 < pages:
            nav.append({"text": "▶️", "callback_data": f"st:err:{page + 1}"})
        rows.append(nav)
    rows.append([{"text": "⬅️ Назад", "callback_data": "st:refresh"}])
    return {"inline_keyboard": rows}


def _tech_ms(value: Optional[float]) -> str:
    if value is None:
        return "—"
    return f"{_ru_number(float(value), 0)} мс"


def _tech_pass(value: Optional[int]) -> str:
    if value is None:
        return "—"
    return str(value)


def _tech_track_lines(results: Iterable[Any]) -> List[str]:
    lines: List[str] = []
    for result in results:
        title = html.escape(str(getattr(result, "title", "") or "—"))
        itag = getattr(result, "itag", None) or "—"
        lines.append(
            f"{getattr(result, 'position', 0)}. {title} — "
            f"extract {_tech_ms(getattr(result, 't_extract_ms', None))} / "
            f"gate {_tech_ms(getattr(result, 't_gate_ms', None))} / "
            f"handoff {_tech_ms(getattr(result, 't_handoff_ms', None))} / "
            f"playing {_tech_ms(getattr(result, 't_playing_ms', None))} / "
            f"passes {_tech_pass(getattr(result, 'passes', None))} / "
            f"itag {html.escape(str(itag))}"
        )
    return lines


def render_playback(
    report: Report, tz: Optional[str] = None, results: Optional[Iterable[Any]] = None
) -> str:
    """The performance section: server-side timings, not audio in headphones."""
    section = report.section("playback")
    checks = section.checks if section else []
    text = render_section("🎵 Производительность", checks, tz=tz)
    track_lines = _tech_track_lines(results or [])
    if track_lines:
        text += "\n\n<b>Разбивка по трекам</b>\n" + "\n".join(track_lines)
    note = (
        "\n\n<i>Это серверные фазы: резолв ссылки, ответ CDN и первый байт на клиент. "
        "Факт слышимости в наушниках здесь не измеряется.</i>"
    )
    return text + note


def perf_keyboard() -> Dict[str, Any]:
    return {
        "inline_keyboard": [
            [{"text": "▶️ Проверить сейчас", "callback_data": "st:perfrun"}],
            [{"text": "⬅️ Назад", "callback_data": "st:refresh"}],
        ]
    }



# ---------------------------------------------------------------------------
# Performance test: the five-track run
# ---------------------------------------------------------------------------
_ERROR_LABELS = {
    "source_unavailable": "Источник недоступен",
    "bot_check": "YouTube требует проверку (bot-check)",
    "transient": "Временная ошибка источника",
    "resolve_timeout": "Истёк таймаут получения ссылки",
    "track_timeout": "Истёк таймаут трека",
    "resolve_error": "Ошибка получения ссылки",
    "sign_error": "Ошибка подготовки ссылки",
    "media_error": "Ошибка воспроизведения в браузере",
    "playing_timeout": "Браузер не начал воспроизведение",
    "no_playing_time": "Не удалось подтвердить начало воспроизведения",
    "perf_env_unavailable": "Тестовая среда недоступна",
    "timeout": "Истёк таймаут",
    "http_403": "CDN отклонил запрос",
    "http_500": "Ошибка тестовой среды",
    "run_timeout": "Общий таймаут проверки",
    "internal_error": "Внутренняя ошибка проверки",
    "aborted": "Проверка прервана",
}


def error_label(error: Optional[str]) -> str:
    key = str(error or "").strip()
    if not key:
        return "Неизвестная ошибка"
    return _ERROR_LABELS.get(key, key)


def _ru_number(value: Optional[float], digits: int = 1) -> str:
    if value is None:
        return "—"
    return f"{float(value):.{digits}f}".replace(".", ",")


def _seconds(ms: Optional[float]) -> str:
    if ms is None:
        return "—"
    return f"{_ru_number(float(ms) / 1000.0)} сек."


def _category(category: Optional[str]):
    from app.monitoring.perf_stats import category_meta

    return category_meta(str(category or ""))


def _track_line(result) -> List[str]:
    meta = _category(getattr(result, "category", ""))
    title = getattr(result, "title", "") or meta.label
    duration = getattr(result, "duration_seconds", None)
    position = getattr(result, "position", 0)
    lines = [
        f"{position}. {meta.emoji} <b>{esc(title)}</b> · "
        f"Продолжительность: {_duration_label(duration)}",
    ]
    if getattr(result, "ok", False) and getattr(result, "cache_status", "") == "cold":
        lines.append(f"   Запуск: {_seconds(getattr(result, 'total_ms', None))} 🟢 Успешно")
    elif getattr(result, "ok", False):
        lines.append("   🟡 Из кэша — не холодный запуск, в статистику не входит")
    else:
        lines.append(
            f"   🔴 {esc(error_label(getattr(result, 'error', None)))}"
        )
    return lines


def _duration_label(seconds) -> str:
    if seconds is None:
        return "—"
    total = int(round(float(seconds)))
    return f"{total // 60}:{total % 60:02d}"


def _status_header(status: str) -> str:
    if status == "completed":
        return "🟢 Проверка завершена."
    if status == "incomplete":
        return "🟡 Проверка завершена частично."
    if status == "failed":
        return "🔴 Проверка завершилась с ошибками."
    return "🟡 Проверка выполняется."


def _comparison_lines(comparison) -> List[str]:
    if comparison is None:
        return []
    if not getattr(comparison, "comparable", False):
        reason = getattr(comparison, "reason", "") or "разные условия проверок"
        return ["", f"Несопоставимо: {esc(reason)}."]

    lines = [
        "",
        "Сравнение с предыдущей проверкой (по медианам):",
        f"Медиана в прошлой проверке: {_seconds(comparison.previous_median_ms)}",
        f"Медиана сейчас: {_seconds(comparison.current_median_ms)}",
    ]
    if comparison.direction == "faster":
        lines.append(
            f"Результат: запуск стал быстрее на {_ru_number(abs(comparison.delta_percent or 0.0), 0)}%."
        )
    elif comparison.direction == "slower":
        lines.append(
            f"🟡 Результат: запуск стал медленнее на "
            f"{_ru_number(abs(comparison.delta_percent or 0.0), 0)}%."
        )
    else:
        lines.append("Результат: без заметных изменений.")
    return lines


def render_perf_done(view, tz: Optional[str] = None) -> str:
    lines = [
        "<b>🎵 ПРОИЗВОДИТЕЛЬНОСТЬ МУЗЫКИ</b>",
        esc(_status_header(getattr(view, "status", ""))),
        "",
        "<b>Результаты запуска новых композиций</b>",
    ]
    for result in getattr(view, "results", []) or []:
        lines.extend(_track_line(result))

    summary = getattr(view, "summary", None)
    warm = [
        result
        for result in getattr(view, "results", []) or []
        if getattr(result, "cache_status", "") == "warm"
    ]
    if warm:
        lines.append("")
        lines.append(
            f"⚠️ {len(warm)} трек(а) пришёл из кэша: не входит в холодную статистику."
        )

    lines.append("━━━━━━━━━━━━━━")
    if summary is not None and getattr(summary, "success_count", 0):
        lines.append("<b>СРЕДНЕЕ ВРЕМЯ ЗАПУСКА</b>")
        lines.append(f"{_seconds(summary.mean_ms)}")
        lines.append(f"Медиана: {_seconds(summary.median_ms)}")
        lines.append(f"Самый быстрый запуск: {_seconds(summary.min_ms)}")
        lines.append(f"Самый долгий запуск: {_seconds(summary.max_ms)}")
        lines.append(
            f"Успешных запусков: {summary.success_count}/"
            f"{max(summary.attempted_count, summary.success_count)}."
        )
        lines.append(f"Неудачных запусков: {summary.fail_count}.")
    else:
        lines.append("<b>ВРЕМЯ ЗАПУСКА</b>")
        lines.append(
            "Не удалось определить среднее время запуска: все тесты завершились ошибкой."
        )

    finished = getattr(view, "finished_at", None) or getattr(view, "started_at", None)
    lines.append(f"Проверено: {esc(format_time(finished, tz))}")
    lines.extend(_comparison_lines(getattr(view, "comparison", None)))
    return "\n".join(lines)


def render_perf_start(view) -> str:
    total = getattr(view, "progress_total", 0) or 5
    estimate = getattr(view, "estimated_seconds", None)
    estimate_text = (
        f"около {int(estimate)} секунд" if estimate else "около минуты"
    )
    return "\n".join(
        [
            "<b>🎵 ПРОВЕРКА ПРОИЗВОДИТЕЛЬНОСТИ</b>",
            "🟡 Началось тестирование музыкального запуска.",
            f"Будет проверено {total} новых музыкальных композиций.",
            f"Прогресс: 0/{total}.",
            f"Предполагаемое время: {estimate_text}.",
            "Сейчас выполняется подготовка первого трека.",
        ]
    )


def render_perf_progress(view) -> str:
    total = getattr(view, "progress_total", 0) or 5
    done = getattr(view, "progress_done", 0)
    summary = getattr(view, "summary", None)
    lines = [
        "<b>🎵 ТЕСТИРОВАНИЕ</b>",
        "🟡 Проверка выполняется.",
        f"Прогресс: {done}/{total}.",
    ]
    last = getattr(view, "last", None)
    if last is not None:
        meta = _category(getattr(last, "category", ""))
        if getattr(last, "ok", False) and getattr(last, "cache_status", "") == "cold":
            value = _seconds(getattr(last, "total_ms", None))
            lines.append("Последний результат:")
            lines.append(f"{meta.emoji} {esc(meta.label)} композиция — {value}")
        else:
            lines.append("Последний результат:")
            lines.append(
                f"{meta.emoji} {esc(meta.label)} композиция — "
                f"🔴 {esc(error_label(getattr(last, 'error', None)))}"
            )

    if summary is not None:
        lines.append(f"Успешных запусков: {summary.success_count}.")
        lines.append(f"Ошибок: {summary.fail_count}.")

    current = getattr(view, "current_category", None)
    if current:
        lines.append(f"Сейчас проверяется {_category(current).label.lower()} композиция.")
    remaining = getattr(view, "remaining_seconds", None)
    if remaining is not None:
        lines.append(f"Осталось примерно {max(0, int(remaining))} секунд.")
    return "\n".join(lines)


def render_perf_view(view, tz: Optional[str] = None) -> str:
    stage = getattr(view, "stage", "done")
    if stage == "start":
        return render_perf_start(view)
    if stage == "progress":
        return render_perf_progress(view)
    return render_perf_done(view, tz)


def render_perf_main(view, tz: Optional[str] = None, catalog: Optional[dict] = None) -> str:
    if view is None:
        unused = (catalog or {}).get("unused_total")
        lines = [
            "<b>🎵 ПРОИЗВОДИТЕЛЬНОСТЬ МУЗЫКИ</b>",
            "",
            "Проверок ещё не было.",
            "Кнопка ниже запускает 5 новых композиций и измеряет время",
            "от нажатия на трек до начала звука.",
        ]
        if unused is not None:
            lines.append("")
            lines.append(f"<i>Новых композиций в каталоге: {int(unused)}.</i>")
        return "\n".join(lines)
    return render_perf_done(view, tz)


def perf_keyboard(*, running: bool = False, has_run: bool = False) -> Dict[str, Any]:
    rows: List[List[Dict[str, Any]]] = []
    if running:
        rows.append([{"text": "⏳ Проверка выполняется…", "callback_data": "st:perf"}])
    else:
        rows.append([{"text": "▶️ Проверить сейчас", "callback_data": "st:perfrun"}])
    if has_run:
        rows.append([{"text": "🔧 Технические детали", "callback_data": "st:perftech"}])
    rows.append([{"text": "⬅️ Назад", "callback_data": "st:refresh"}])
    return {"inline_keyboard": rows}


def perf_tech_keyboard() -> Dict[str, Any]:
    return {
        "inline_keyboard": [
            [{"text": "⬅️ К разделу «Производительность»", "callback_data": "st:perf"}],
            [{"text": "⬅️ Назад", "callback_data": "st:refresh"}],
        ]
    }
