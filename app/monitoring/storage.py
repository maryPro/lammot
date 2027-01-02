"""
app/monitoring/storage.py — what lives on /data and how full the disk is.

Audio files are never stored (the relay streams CDN bytes), so this section
reports the database, the yt-dlp cache, cookies, backups and monitoring JSONL
— plus free space on the filesystem that holds /data.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional


@dataclass(frozen=True)
class StorageStats:
    data_dir: str
    exists: bool
    total_bytes: Optional[int] = None
    free_bytes: Optional[int] = None
    used_percent: Optional[float] = None
    cache_bytes: int = 0
    backups_bytes: int = 0
    cookies_bytes: int = 0
    monitoring_bytes: int = 0
    error: Optional[str] = None


def data_dir_path(data_dir: Optional[os.PathLike[str] | str] = None) -> Path:
    if data_dir is not None:
        return Path(data_dir)
    return Path(os.getenv("MONITOR_DATA_DIR", "/data"))


def directory_size(path: os.PathLike[str] | str, *, max_entries: int = 20000) -> int:
    """Sum file sizes below path; unreadable entries are skipped."""
    base = Path(path)
    total = 0
    seen = 0
    if not base.exists():
        return 0
    for root, _dirs, files in os.walk(base, onerror=lambda _error: None):
        for name in files:
            seen += 1
            if seen > max_entries:
                return total
            try:
                total += (Path(root) / name).stat().st_size
            except OSError:
                continue
    return total


def collect(
    data_dir: Optional[os.PathLike[str] | str] = None,
    *,
    statvfs_fn: Optional[Callable[[str], object]] = None,
) -> StorageStats:
    base = data_dir_path(data_dir)
    if not base.is_dir():
        return StorageStats(data_dir=str(base), exists=False, error="каталог /data не найден")

    statvfs = statvfs_fn or os.statvfs
    total_bytes = free_bytes = used_percent = None
    error = None
    try:
        info = statvfs(str(base))
        total_bytes = int(info.f_frsize) * int(info.f_blocks)
        free_bytes = int(info.f_frsize) * int(info.f_bavail)
        if total_bytes > 0:
            used_percent = (total_bytes - free_bytes) / total_bytes * 100.0
    except OSError as exc:
        error = type(exc).__name__

    cookies_bytes = 0
    for name in ("cookies.txt", "cookies-reserve.txt"):
        cookie = base / name
        try:
            if cookie.is_file():
                cookies_bytes += cookie.stat().st_size
        except OSError:
            continue

    return StorageStats(
        data_dir=str(base),
        exists=True,
        total_bytes=total_bytes,
        free_bytes=free_bytes,
        used_percent=used_percent,
        cache_bytes=directory_size(base / "cache"),
        backups_bytes=directory_size(base / "backups"),
        cookies_bytes=cookies_bytes,
        monitoring_bytes=directory_size(base / "monitoring") + directory_size(base / "ops"),
        error=error,
    )
