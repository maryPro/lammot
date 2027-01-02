#!/usr/bin/env python3
"""
deploy/seed-perf-catalog.py — build the curated catalog for the launch test.

Run this once (and again when the catalog runs low), review the JSON, commit it.
The bot never searches at test time: it picks the oldest unused entry per
category, so the catalog must be prepared in advance.

    python deploy/seed-perf-catalog.py                 # merge into the default file
    python deploy/seed-perf-catalog.py --per-category 8
    python deploy/seed-perf-catalog.py --out /tmp/catalog.json --replace

Durations come from the source metadata (ytmusicapi), never from guesses: a
track whose real length is outside the category range is dropped.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Dict, Iterable, List, Sequence

DEFAULT_OUT = Path(__file__).resolve().parent.parent / "app" / "monitoring" / "perf_catalog.json"

CATEGORY_QUERIES: Dict[str, Sequence[str]] = {
    "en_2_3": (
        "popular english pop songs",
        "classic rock hits",
        "indie pop playlist",
    ),
    "ru_3_4": (
        "русская поп музыка",
        "русский рок хиты",
        "российская эстрада",
    ),
    "zh_4_5": (
        "chinese pop songs",
        "mandarin pop hits",
        "c-pop playlist",
        "chinese songs 2024",
        "mandopop hits",
    ),
    "other_5_6": (
        "latin pop hits",
        "k-pop songs",
        "french pop chansons",
        "japanese rock songs",
        "spanish pop hits",
        "italian pop hits",
        "german pop hits",
    ),
    "long_7_8": (
        "extended mix",
        "long version live",
        "full album track",
    ),
}

# Same ranges as app/monitoring/perf_stats.py.
RANGES: Dict[str, tuple[int, int]] = {
    "en_2_3": (120, 180),
    "ru_3_4": (180, 240),
    "zh_4_5": (240, 300),
    "other_5_6": (300, 360),
    "long_7_8": (420, 480),
}

LANGUAGES = {
    "en_2_3": "en",
    "ru_3_4": "ru",
    "zh_4_5": "zh",
    "other_5_6": "other",
    "long_7_8": "other",
}

COMMENT = (
    "Каталог тестовых композиций для ручной проверки скорости запуска. "
    "Заполнен deploy/seed-perf-catalog.py и проверен владельцем. Формат записи: "
    "video_id (11 символов), title, language, category "
    "(en_2_3 | ru_3_4 | zh_4_5 | other_5_6 | long_7_8), duration_seconds, available (1/0)."
)


def _load(path: Path) -> List[dict]:
    if not path.exists():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"не читается {path}: {exc}", file=sys.stderr)
        return []
    tracks = payload.get("tracks") if isinstance(payload, dict) else None
    return [item for item in tracks or [] if isinstance(item, dict)]


def _search(client, query: str, limit: int = 20) -> Iterable[dict]:
    try:
        results = client.search(query, filter="songs", limit=limit)
    except Exception as exc:  # noqa: BLE001 - a dead query must not stop seeding
        print(f"  поиск «{query}» не удался: {type(exc).__name__}", file=sys.stderr)
        return []
    return results or []


def _duration(item: dict) -> int:
    value = item.get("duration_seconds")
    if isinstance(value, int) and value > 0:
        return value
    return 0


def build(per_category: int, existing: List[dict]) -> List[dict]:
    from ytmusicapi import YTMusic

    client = YTMusic()
    seen = {str(item.get("video_id")) for item in existing}
    picked: List[dict] = []

    for category, queries in CATEGORY_QUERIES.items():
        low, high = RANGES[category]
        taken = 0
        for query in queries:
            if taken >= per_category:
                break
            for item in _search(client, query):
                if taken >= per_category:
                    break
                video_id = str(item.get("videoId") or "")
                if len(video_id) != 11 or video_id in seen:
                    continue
                duration = _duration(item)
                if not low <= duration <= high:
                    continue
                artists = item.get("artists") or []
                artist = artists[0].get("name") if artists and isinstance(artists[0], dict) else ""
                title = str(item.get("title") or "").strip()
                if not title:
                    continue
                seen.add(video_id)
                picked.append(
                    {
                        "video_id": video_id,
                        "title": f"{artist} — {title}" if artist else title,
                        "language": LANGUAGES[category],
                        "category": category,
                        "duration_seconds": duration,
                        "available": 1,
                    }
                )
                taken += 1
        print(f"{category}: добавлено {taken}", file=sys.stderr)
    return picked


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--per-category", type=int, default=6)
    parser.add_argument(
        "--replace",
        action="store_true",
        help="не сливать с существующим файлом, а заменить его",
    )
    args = parser.parse_args()

    existing = [] if args.replace else _load(args.out)
    added = build(max(1, args.per_category), existing)
    tracks = existing + added

    payload = {"_comment": COMMENT, "tracks": tracks}
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(
        f"записано {len(tracks)} треков (+{len(added)}) в {args.out}\n"
        "Проверьте названия и длительности глазами, затем закоммитьте файл.",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
