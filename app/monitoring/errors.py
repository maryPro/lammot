"""
app/monitoring/errors.py — turn WARNING+ log records into /status material.

A logging handler appends one JSON line per record; the /status error section
groups those lines by (logger, category, normalized text) and gives each group
a stable ``E-xxxxxxxx`` id so the owner can copy one error instead of a wall
of text.  The handler never raises: a monitoring bug must not break logging.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from app.monitoring import events

ERRORS_FILE = "errors.jsonl"
MAX_BYTES = 5 * 1024 * 1024
BACKUPS = 3

_VIDEO_ID_RE = re.compile(r"(video_id=)[A-Za-z0-9_-]+")
_NUMBER_RE = re.compile(r"\d+")
_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)

_CATEGORIES: Dict[str, tuple[str, str, str]] = {
    "youtube_bot_check": (
        "YouTube требует подтвердить, что сервер не бот",
        "cookies протухли или YouTube ужесточил проверку",
        "новые треки не воспроизводятся, пока cookies не обновлены",
    ),
    "cdn_blocked": (
        "CDN отклонил ссылку на аудио",
        "ссылка устарела или у сервера нет PO-токена / валидной сессии",
        "трек может не заиграть; обычно лечится повторным резолвом",
    ),
    "format_unavailable": (
        "yt-dlp не нашёл доступный аудиоформат",
        "YouTube не отдал ожидаемые itag для этих клиентов",
        "конкретный трек не запускается",
    ),
    "resolver_transient": (
        "Временная ошибка получения ссылки",
        "запрос к YouTube не завершился, сеть или heartbeat",
        "трек может не запуститься с первого раза, повтор обычно проходит",
    ),
    "resolver_error": (
        "Ошибка резолвера",
        "непредвиденный сбой при получении ссылки на аудио",
        "воспроизведение может быть недоступно",
    ),
    "database": (
        "Ошибка базы данных",
        "SQLite занята, повреждена или недоступна",
        "история, избранное и плейлисты могут не сохраняться",
    ),
    "telegram": (
        "Ошибка Bot API",
        "Telegram отклонил запрос или сеть недоступна",
        "сообщения бота и алерты могут не доходить",
    ),
    "webhook": (
        "Проблема с вебхуком",
        "Telegram не смог доставить обновление или вебхук не установлен",
        "бот может не отвечать на команды",
    ),
    "timeout": (
        "Превышено время ожидания",
        "внешний сервис не ответил вовремя",
        "запрос завершился ошибкой, операция не выполнена",
    ),
    "other": (
        "Прочая ошибка",
        "подробности в технической строке",
        "требует ручного разбора",
    ),
}


def normalize(message: str) -> str:
    """Collapse ids and numbers so identical problems group together."""
    text = _UUID_RE.sub("<uuid>", message)
    text = _VIDEO_ID_RE.sub(r"\1*", text)
    text = _NUMBER_RE.sub("N", text)
    return re.sub(r"\s+", " ", text).strip().lower()


def classify(logger_name: str, message: str) -> tuple[str, str, str]:
    """Return (category, title, explanation) for a log record."""
    text = f"{logger_name} {message}".lower()
    if "sign in to confirm" in text or "not a bot" in text or "bot_check" in text:
        category = "youtube_bot_check"
    elif "cdn answered 40" in text or "cdn_warm status=40" in text or "cdn_blocked" in text:
        category = "cdn_blocked"
    elif "format is not available" in text or "formatunavailable" in text:
        category = "format_unavailable"
    elif "transient" in text:
        category = "resolver_transient"
    elif "database is locked" in text or "sqlite" in text or "database" in logger_name.lower():
        category = "database"
    elif "telegram" in text or "bot api" in text or "sendmessage" in text:
        category = "telegram"
    elif "webhook" in text:
        category = "webhook"
    elif "timeout" in text or "timed out" in text:
        category = "timeout"
    elif "resolver" in logger_name.lower() or "resolve" in text:
        category = "resolver_error"
    else:
        category = "other"
    title, explanation, _impact = _CATEGORIES[category]
    return category, title, explanation


def impact_for(category: str) -> str:
    return _CATEGORIES.get(category, _CATEGORIES["other"])[2]


def fingerprint(logger_name: str, category: str, message: str) -> str:
    seed = f"{logger_name}|{category}|{normalize(message)}"
    return "E-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:8]


def build_entry(record: logging.LogRecord) -> Dict[str, Any]:
    message = events.redact_text(record.getMessage())
    category, title, explanation = classify(record.name, message)
    created = datetime.fromtimestamp(record.created, tz=timezone.utc)
    stack = None
    if record.exc_info:
        try:
            stack = events.redact_text(
                "".join(traceback.format_exception(*record.exc_info))
            )[:4000]
        except Exception:
            stack = None
    return {
        "ts": created.isoformat(),
        "level": record.levelname,
        "logger": record.name,
        "category": category,
        "title": title,
        "explanation": explanation,
        "impact": impact_for(category),
        "message": message,
        "traceback": stack,
        "fingerprint": fingerprint(record.name, category, message),
    }


class JsonlHandler(logging.Handler):
    """Append WARNING+ records to errors.jsonl without ever raising."""

    def __init__(self, path: Optional[os.PathLike[str] | str] = None, level: int = logging.WARNING):
        super().__init__(level=level)
        self.path = Path(path) if path is not None else None

    def _target(self) -> Path:
        if self.path is not None:
            return self.path
        return Path(os.getenv("MONITOR_DIR", "/data/monitoring")) / ERRORS_FILE

    def emit(self, record: logging.LogRecord) -> None:
        try:
            events.append_jsonl(
                self._target(), build_entry(record), max_bytes=MAX_BYTES, backups=BACKUPS
            )
        except Exception:  # a monitoring bug must never break logging
            pass


def install_handler(monitor_dir: Optional[os.PathLike[str] | str] = None) -> JsonlHandler:
    """Attach one JsonlHandler to the root logger (idempotent)."""
    target = Path(monitor_dir) / ERRORS_FILE if monitor_dir is not None else None
    root = logging.getLogger()
    for handler in root.handlers:
        if isinstance(handler, JsonlHandler):
            if target is None or handler._target() == target:
                return handler
    handler = JsonlHandler(target, level=logging.WARNING)
    root.addHandler(handler)
    return handler


def errors_path(monitor_dir: Optional[os.PathLike[str] | str] = None) -> Path:
    if monitor_dir is None:
        monitor_dir = os.getenv("MONITOR_DIR", "/data/monitoring")
    return Path(monitor_dir) / ERRORS_FILE


def can_read(monitor_dir: Optional[os.PathLike[str] | str] = None) -> tuple[bool, str]:
    """Whether /status may claim a clean error window (and why not)."""
    base = errors_path(monitor_dir)
    directory = base.parent
    if not directory.exists():
        return True, "журнал errors.jsonl ещё не создан"
    if not os.access(directory, os.R_OK | os.X_OK):
        return False, "каталог monitoring недоступен для чтения"
    if base.exists() and not os.access(base, os.R_OK):
        return False, "errors.jsonl недоступен для чтения"
    return True, ""


def _entry_ts(entry: Dict[str, Any]) -> Optional[datetime]:
    raw = entry.get("ts")
    if not isinstance(raw, str):
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def read_entries(
    monitor_dir: Optional[os.PathLike[str] | str] = None,
    *,
    hours: Optional[float] = 24,
    now: Optional[datetime] = None,
) -> List[Dict[str, Any]]:
    base = errors_path(monitor_dir)
    paths = [base] + [
        base.with_name(f"{base.name}.{index}") for index in range(1, BACKUPS + 1)
    ]
    cutoff = None
    if hours is not None:
        reference = now or datetime.now(timezone.utc)
        cutoff = reference - timedelta(hours=hours)
    entries: List[Dict[str, Any]] = []
    for path in paths:
        for entry in events.read_jsonl_tail(path):
            if cutoff is not None:
                ts = _entry_ts(entry)
                if ts is None or ts < cutoff:
                    continue
            if entry.get("fingerprint") and entry.get("message"):
                entries.append(entry)
    entries.sort(key=lambda item: item.get("ts") or "")
    return entries


def group_entries(
    entries: Iterable[Dict[str, Any]], limit: int = 10
) -> List[Dict[str, Any]]:
    groups: Dict[str, Dict[str, Any]] = {}
    for entry in entries:
        key = str(entry.get("fingerprint") or "")
        if not key:
            continue
        group = groups.get(key)
        if group is None:
            group = {
                "fingerprint": key,
                "category": entry.get("category") or "other",
                "title": entry.get("title") or "",
                "explanation": entry.get("explanation") or "",
                "impact": entry.get("impact") or "",
                "logger": entry.get("logger") or "",
                "level": entry.get("level") or "WARNING",
                "count": 0,
                "first_seen": entry.get("ts"),
                "last_seen": entry.get("ts"),
                "sample_message": entry.get("message") or "",
                "traceback": entry.get("traceback"),
            }
            groups[key] = group
        group["count"] += 1
        ts = entry.get("ts")
        if ts:
            if not group["first_seen"] or ts < group["first_seen"]:
                group["first_seen"] = ts
            if not group["last_seen"] or ts > group["last_seen"]:
                group["last_seen"] = ts
                group["sample_message"] = entry.get("message") or group["sample_message"]
    ordered = sorted(
        groups.values(), key=lambda item: item.get("last_seen") or "", reverse=True
    )
    return ordered[: max(0, limit)]


def summarize(entries: Iterable[Dict[str, Any]], *, hours: float = 24) -> Dict[str, Any]:
    items = list(entries)
    errors = sum(1 for entry in items if entry.get("level") in ("ERROR", "CRITICAL"))
    warnings = sum(1 for entry in items if entry.get("level") == "WARNING")
    return {
        "errors": errors,
        "warnings": warnings,
        "groups": group_entries(items),
        "period_hours": hours,
    }
