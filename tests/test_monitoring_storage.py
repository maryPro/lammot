"""tests/test_monitoring_storage.py — directory sizes and /data disk usage."""

from types import SimpleNamespace

from app.monitoring import storage


def test_directory_size(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "f").write_bytes(b"x" * 10)
    (tmp_path / "g").write_bytes(b"y" * 5)
    assert storage.directory_size(tmp_path) == 15
    assert storage.directory_size(tmp_path / "absent") == 0


def test_collect_reports_sizes_and_percent(tmp_path):
    data = tmp_path / "data"
    (data / "cache").mkdir(parents=True)
    (data / "cache" / "player").write_bytes(b"y" * 100)
    (data / "backups").mkdir()
    (data / "cookies.txt").write_bytes(b"c" * 5)

    def statvfs(_path):
        return SimpleNamespace(f_frsize=1000, f_blocks=1000, f_bavail=300, f_bfree=300)

    result = storage.collect(data, statvfs_fn=statvfs)

    assert result.exists is True
    assert result.total_bytes == 1_000_000
    assert result.used_percent == 70.0
    assert result.cache_bytes == 100
    assert result.backups_bytes == 0
    assert result.cookies_bytes == 5


def test_missing_data_dir_is_unknown(tmp_path):
    def statvfs(_path):
        raise AssertionError("statvfs must not run for a missing directory")

    result = storage.collect(tmp_path / "absent", statvfs_fn=statvfs)
    assert result.exists is False
    assert result.used_percent is None
