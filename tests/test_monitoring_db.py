"""tests/test_monitoring_db.py — database size, counts and integrity checks."""

import os
from pathlib import Path

from app.monitoring import database_stats


async def test_counts_on_temp_db(temp_db):
    stats = await database_stats.collect()
    assert stats.exists is True
    assert stats.ok is True
    assert stats.counts["users"] == 0

    await temp_db.get_or_create_user(1, "A", "a")
    stats = await database_stats.collect()
    assert stats.counts["users"] == 1


async def test_corrupt_database_is_fail(temp_db):
    path = Path(os.environ["DATABASE_PATH"])
    for suffix in ("-wal", "-shm"):
        Path(str(path) + suffix).unlink(missing_ok=True)
    path.write_bytes(b"this is definitely not sqlite" * 100)

    stats = await database_stats.collect()

    assert stats.ok is False
    assert stats.error
    assert stats.quick_check in (None, "", "failed")


async def test_missing_database_is_not_created(tmp_path, monkeypatch):
    path = tmp_path / "absent.db"
    monkeypatch.setenv("DATABASE_PATH", str(path))

    stats = await database_stats.collect()

    assert stats.exists is False
    assert stats.ok is False
    assert path.exists() is False


async def test_ping(temp_db):
    assert await database_stats.ping() is True
    path = Path(os.environ["DATABASE_PATH"])
    for suffix in ("-wal", "-shm"):
        Path(str(path) + suffix).unlink(missing_ok=True)
    path.write_bytes(b"broken" * 100)
    assert await database_stats.ping() is False


async def test_collect_without_quick_check_and_separate_integrity(temp_db):
    stats = await database_stats.collect(quick=False)
    assert stats.ok is True
    assert stats.quick_check is None
    assert stats.measured_at is not None

    ok, text, error = await database_stats.quick_check()
    assert ok is True
    assert error is None
    assert text
