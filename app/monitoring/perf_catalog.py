"""
app/monitoring/perf_catalog.py — validation of the curated test catalog.

The catalog is a JSON file that ships inside the image (``perf_catalog.json``)
or is mounted through ``PERF_CATALOG_PATH``.  It is written once by
``deploy/seed-perf-catalog.py`` and reviewed by the owner; the running bot only
reads it.

Nothing here talks to YouTube: a bad entry is dropped with a human-readable
reason instead of being silently used, because a wrong duration would make the
category claim in the report false.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from app.monitoring.perf_stats import CATEGORIES, category_meta

VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
DEFAULT_SEED_NAME = "perf_catalog.json"


def seed_path() -> Path:
    override = os.getenv("PERF_CATALOG_PATH", "").strip()
    if override:
        return Path(override)
    return Path(__file__).with_name(DEFAULT_SEED_NAME)


def _clean_text(value: Any) -> str:
    return " ".join(str(value or "").split())


def _parse_entry(raw: Any) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    if not isinstance(raw, Mapping):
        return None, "запись каталога не объект"

    video_id = _clean_text(raw.get("video_id"))
    if not VIDEO_ID_RE.match(video_id):
        return None, f"некорректный video_id: {video_id or '—'}"

    category = _clean_text(raw.get("category"))
    if category not in CATEGORIES:
        return None, f"{video_id}: неизвестная категория {category or '—'}"
    meta = category_meta(category)

    try:
        duration = int(raw.get("duration_seconds"))
    except (TypeError, ValueError):
        return None, f"{video_id}: длительность не число"
    if not meta.accepts(duration):
        return None, (
            f"{video_id}: длительность {duration} сек. не подходит для "
            f"{category} ({meta.min_seconds}–{meta.max_seconds})"
        )

    title = _clean_text(raw.get("title")) or video_id
    language = _clean_text(raw.get("language")) or meta.language
    available = 1 if raw.get("available", 1) in (1, True, "1", "true", "True") else 0

    return (
        {
            "video_id": video_id,
            "title": title,
            "language": language,
            "category": category,
            "duration_seconds": duration,
            "available": available,
        },
        None,
    )


def parse_catalog(payload: Any) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Return (valid entries, problems); a problem never raises."""
    if not isinstance(payload, Mapping):
        return [], ["каталог должен быть объектом с ключом tracks"]
    tracks = payload.get("tracks")
    if not isinstance(tracks, Sequence) or isinstance(tracks, (str, bytes)):
        return [], ["в каталоге нет списка tracks"]

    entries: List[Dict[str, Any]] = []
    problems: List[str] = []
    seen: set[str] = set()

    for raw in tracks:
        entry, problem = _parse_entry(raw)
        if entry is None:
            problems.append(problem or "некорректная запись")
            continue
        video_id = entry["video_id"]
        if video_id in seen:
            problems.append(f"{video_id}: дубликат в каталоге")
            continue
        seen.add(video_id)
        entries.append(entry)

    return entries, problems


def load_seed(path: Optional[Path] = None) -> Tuple[List[Dict[str, Any]], List[str]]:
    target = Path(path) if path is not None else seed_path()
    if not target.exists():
        return [], [f"файл каталога не найден: {target}"]
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [], [f"каталог не читается: {type(exc).__name__}"]
    return parse_catalog(payload)
