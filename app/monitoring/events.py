"""
app/monitoring/events.py — append-only JSONL history under /data/monitoring.

Two rules matter here:

* Writes are O_APPEND and one line per call, so a crash never corrupts earlier
  records and two writers never interleave a line.
* Everything passes through ``redact_text`` before it is written.  Log lines
  can carry a bot token in a URL, Telegram initData in an Authorization
  header, the webhook secret header or a cookies file; none of that may end up
  in a file the /status command reads back.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

DEFAULT_MAX_BYTES = 2 * 1024 * 1024
DEFAULT_BACKUPS = 3

# Bot API token: <bot id>:<35 url-safe chars>
_BOT_TOKEN_RE = re.compile(r"\d{8,10}:[A-Za-z0-9_-]{35}")
# Authorization: tma <initData> — everything up to whitespace
_TMA_RE = re.compile(r"(tma\s+)\S+")
# X-Telegram-Bot-Api-Secret-Token: <secret>
_SECRET_HEADER_RE = re.compile(
    r"(?i)(x-telegram-bot-api-secret-token\s*[:=]\s*)[^\s,;\"]+"
)
_AUTHORIZATION_RE = re.compile(
    r"(?i)(authorization\s*[:=]\s*)(?:bearer\s+)?(?!tma\b)[^\s,;\"]+"
)
# YouTube session cookies by name
_SESSION_RE = re.compile(
    r"(?i)\b(SID|HSID|SSID|APISID|SAPISID|__Secure-[A-Za-z0-9_-]+|NID)=([^;\s&]+)"
)
# Telegram user ids are personal data; reports show only counters.
_USER_ID_RE = re.compile(
    r"(?i)\b(telegram_user_id|user_id|user|chat_id)=(\d{3,})"
)


def redact_text(text: str) -> str:
    """Strip credentials from a line before it is stored or rendered."""
    if not text:
        return text
    cleaned = _TMA_RE.sub(r"\1<redacted-initdata>", text)
    cleaned = _SECRET_HEADER_RE.sub(r"\1<redacted>", cleaned)
    cleaned = _AUTHORIZATION_RE.sub(r"\1<redacted>", cleaned)
    cleaned = _BOT_TOKEN_RE.sub("<redacted-bot-token>", cleaned)
    cleaned = _SESSION_RE.sub(r"\1=<redacted>", cleaned)
    cleaned = _USER_ID_RE.sub(r"\1=<redacted-user>", cleaned)
    lines = []
    for line in cleaned.splitlines():
        # A Netscape cookies line has 7 tab-separated fields.
        lines.append("<redacted cookie line>" if line.count("\t") >= 6 else line)
    return "\n".join(lines)


def redact(value: Any) -> Any:
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {key: redact(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(item) for item in value]
    return value


def _rotate(path: Path, backups: int) -> None:
    for index in range(backups, 1, -1):
        source = path.with_name(f"{path.name}.{index - 1}")
        target = path.with_name(f"{path.name}.{index}")
        if source.exists():
            os.replace(source, target)
    if path.exists():
        os.replace(path, path.with_name(f"{path.name}.1"))


def append_jsonl(
    path: os.PathLike[str] | str,
    record: Dict[str, Any],
    *,
    max_bytes: int = DEFAULT_MAX_BYTES,
    backups: int = DEFAULT_BACKUPS,
) -> None:
    """Append one JSON object as a line, rotating by size first if needed."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False, default=str) + "\n"
    data = line.encode("utf-8")
    size = target.stat().st_size if target.exists() else 0
    if size and size + len(data) > max_bytes:
        _rotate(target, backups)
    fd = os.open(target, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o644)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)


def read_jsonl(path: os.PathLike[str] | str) -> List[Dict[str, Any]]:
    target = Path(path)
    if not target.exists():
        return []
    records: List[Dict[str, Any]] = []
    try:
        with target.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                if isinstance(item, dict):
                    records.append(item)
    except OSError:
        return []
    return records


def tail_jsonl(path: os.PathLike[str] | str, count: int) -> List[Dict[str, Any]]:
    records = read_jsonl(path)
    if count <= 0:
        return []
    return records[-count:]


def read_jsonl_tail(
    path: os.PathLike[str] | str, *, max_bytes: int = 2 * 1024 * 1024
) -> List[Dict[str, Any]]:
    """Parse the newest max_bytes of a JSONL file without reading all of it."""
    target = Path(path)
    try:
        size = target.stat().st_size
    except OSError:
        return []
    try:
        with target.open("rb") as handle:
            if size > max_bytes:
                handle.seek(size - max_bytes)
                handle.readline()  # drop the partial first line
            raw = handle.read()
    except OSError:
        return []
    records: List[Dict[str, Any]] = []
    for line in raw.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            records.append(item)
    return records


def record(
    kind: str,
    *,
    path: Optional[os.PathLike[str] | str] = None,
    **fields: Any,
) -> None:
    """
    Store one monitoring event.  Phase 2 calls this next to the existing
    timing logs; nothing here parses log files.
    """
    monitor_dir = os.getenv("MONITOR_DIR", "/data/monitoring")
    target = Path(path) if path is not None else Path(monitor_dir) / f"{kind}.jsonl"
    payload: Dict[str, Any] = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "kind": kind,
    }
    payload.update(redact(fields))
    append_jsonl(target, payload)


def iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def iter_records(paths: Iterable[os.PathLike[str] | str]) -> List[Dict[str, Any]]:
    records: List[Dict[str, Any]] = []
    for path in paths:
        records.extend(read_jsonl(path))
    return records
