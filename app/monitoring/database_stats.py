"""
app/monitoring/database_stats.py — read-only SQLite facts for /status.

Uses a short-lived aiosqlite connection so the check never changes the WAL
state of the working database and never creates a missing file.  ``quick_check``
reads the whole file, so callers must run this behind the monitor's timeout and
TTL cache.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Optional

import aiosqlite

DEFAULT_DATABASE_PATH = "./lammot.db"

TABLES = (
    "users",
    "favorites",
    "playlists",
    "playlist_tracks",
    "search_history",
    "play_history",
    "track_trims",
)


@dataclass(frozen=True)
class DatabaseStats:
    path: str
    exists: bool
    file_bytes: Optional[int] = None
    wal_bytes: Optional[int] = None
    counts: Dict[str, int] = field(default_factory=dict)
    quick_check: Optional[str] = None
    ok: bool = False
    error: Optional[str] = None
    measured_at: Optional[datetime] = None


def database_path(path: Optional[str] = None) -> Path:
    return Path(path or os.getenv("DATABASE_PATH", DEFAULT_DATABASE_PATH))


async def collect(path: Optional[str] = None, *, quick: bool = True) -> DatabaseStats:
    target = database_path(path)
    measured_at = datetime.now(timezone.utc)
    if not target.exists():
        return DatabaseStats(
            path=str(target),
            exists=False,
            ok=False,
            error="файл базы не найден",
            measured_at=measured_at,
        )
    try:
        file_bytes = target.stat().st_size
        wal = target.with_name(target.name + "-wal")
        wal_bytes = wal.stat().st_size if wal.exists() else 0
    except OSError as exc:
        return DatabaseStats(
            path=str(target),
            exists=True,
            ok=False,
            error=type(exc).__name__,
            measured_at=measured_at,
        )

    quick_check: Optional[str] = None
    try:
        async with aiosqlite.connect(str(target)) as conn:
            if quick:
                async with conn.execute("PRAGMA quick_check") as cursor:
                    rows = await cursor.fetchall()
                quick_check = "; ".join(str(row[0]) for row in rows) if rows else ""
            counts: Dict[str, int] = {}
            for table in TABLES:
                try:
                    async with conn.execute(f"SELECT COUNT(*) FROM {table}") as cursor:
                        row = await cursor.fetchone()
                    counts[table] = int(row[0]) if row else 0
                except Exception:
                    counts[table] = -1
    except Exception as exc:
        return DatabaseStats(
            path=str(target),
            exists=True,
            file_bytes=file_bytes,
            wal_bytes=wal_bytes,
            quick_check=quick_check,
            ok=False,
            error=type(exc).__name__,
            measured_at=measured_at,
        )

    ok = all(isinstance(value, int) and value >= 0 for value in counts.values())
    if quick:
        ok = ok and quick_check.strip().lower() == "ok"
    return DatabaseStats(
        path=str(target),
        exists=True,
        file_bytes=file_bytes,
        wal_bytes=wal_bytes,
        counts=counts,
        quick_check=quick_check,
        ok=ok,
        error=None if ok else quick_check,
        measured_at=measured_at,
    )


async def quick_check(path: Optional[str] = None) -> tuple[bool, Optional[str], Optional[str]]:
    """Bounded integrity check: (ok, text, error). Never creates the file."""
    target = database_path(path)
    if not target.exists():
        return False, None, "файл базы не найден"
    try:
        async with aiosqlite.connect(str(target)) as conn:
            async with conn.execute("PRAGMA quick_check(1)") as cursor:
                rows = await cursor.fetchall()
    except Exception as exc:
        return False, None, type(exc).__name__
    text = "; ".join(str(row[0]) for row in rows) if rows else ""
    return text.strip().lower() == "ok", text, None


async def ping(path: Optional[str] = None) -> bool:
    target = database_path(path)
    if not target.exists():
        return False
    try:
        async with aiosqlite.connect(str(target)) as conn:
            # SELECT 1 never touches the file header, so it succeeds even for a
            # corrupt database. schema_version reads the header and fails.
            async with conn.execute("PRAGMA schema_version") as cursor:
                row = await cursor.fetchone()
            return bool(row)
    except Exception:
        return False
