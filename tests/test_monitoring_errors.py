"""tests/test_monitoring_errors.py — log capture, classification and grouping."""

import logging
import sys

from app.monitoring import errors


def _record(message, level=logging.WARNING, logger_name="app.resolver"):
    return logging.LogRecord(logger_name, level, __file__, 1, message, None, None)


def test_fingerprint_is_stable_and_normalizes_ids():
    first = errors.build_entry(_record("Resolver: bot check video_id=abc123def45"))
    second = errors.build_entry(_record("Resolver: bot check video_id=zzz999zzz99"))
    assert first["fingerprint"] == second["fingerprint"]
    assert first["fingerprint"].startswith("E-")
    assert len(first["fingerprint"]) == 10


def test_fingerprint_differs_for_different_messages():
    first = errors.build_entry(_record("bot check"))
    second = errors.build_entry(_record("database is locked"))
    assert first["fingerprint"] != second["fingerprint"]


def test_classification_bot_check():
    entry = errors.build_entry(_record("Sign in to confirm you're not a bot"))
    assert entry["category"] == "youtube_bot_check"
    assert entry["explanation"]
    assert entry["impact"]


def test_classification_cdn_blocked():
    entry = errors.build_entry(_record("Audio: CDN answered 403 for video_id=abc"))
    assert entry["category"] == "cdn_blocked"


def test_classification_of_exception_record():
    entry = errors.build_entry(
        _record("Search failed", level=logging.ERROR, logger_name="lammot.api")
    )
    assert entry["level"] == "ERROR"
    assert entry["category"]


def test_handler_appends_jsonl(tmp_path):
    handler = errors.JsonlHandler(tmp_path / "errors.jsonl")
    logger = logging.getLogger("lammot.test.errors")
    logger.addHandler(handler)
    logger.setLevel(logging.WARNING)
    try:
        logger.warning("Sign in to confirm you're not a bot")
    finally:
        logger.removeHandler(handler)
    entries = errors.read_entries(tmp_path, hours=24)
    assert len(entries) == 1
    assert entries[0]["category"] == "youtube_bot_check"


def test_handler_never_writes_bot_token(tmp_path):
    handler = errors.JsonlHandler(tmp_path / "errors.jsonl")
    logger = logging.getLogger("lammot.test.token")
    logger.addHandler(handler)
    logger.setLevel(logging.WARNING)
    token = "123456789:" + "A" * 35
    try:
        logger.warning("call failed for %s", token)
    finally:
        logger.removeHandler(handler)
    raw = (tmp_path / "errors.jsonl").read_text()
    assert token not in raw
    assert "A" * 35 not in raw


def test_grouping_counts_identical_errors():
    entries = [
        errors.build_entry(_record("bot check video_id=aaaa")),
        errors.build_entry(_record("bot check video_id=bbbb")),
        errors.build_entry(_record("bot check video_id=cccc")),
        errors.build_entry(_record("CDN answered 502")),
    ]
    groups = errors.group_entries(entries)
    assert len(groups) == 2
    assert sorted(group["count"] for group in groups) == [1, 3]
    assert all(group["fingerprint"].startswith("E-") for group in groups)


def test_grouping_limits_groups():
    entries = [
        errors.build_entry(_record(f"failure kind {chr(97 + i)}")) for i in range(15)
    ]
    assert len(errors.group_entries(entries, limit=10)) == 10


def test_entry_keeps_redacted_traceback():
    token = "123456789:" + "A" * 35
    try:
        raise ValueError(f"boom {token}")
    except ValueError:
        record = logging.LogRecord(
            "app.resolver", logging.ERROR, __file__, 1, "resolve failed", None, sys.exc_info()
        )
    entry = errors.build_entry(record)
    assert "ValueError" in entry["traceback"]
    assert token not in entry["traceback"]


def test_summarize_counts_levels():
    entries = [
        errors.build_entry(_record("boom", level=logging.ERROR)),
        errors.build_entry(_record("hmm", level=logging.WARNING)),
        errors.build_entry(_record("again", level=logging.WARNING)),
    ]
    summary = errors.summarize(entries)
    assert summary["errors"] == 1
    assert summary["warnings"] == 2


def test_read_entries_respects_window(tmp_path):
    handler = errors.JsonlHandler(tmp_path / "errors.jsonl")
    handler.emit(_record("old warning"))
    # Rewrite the timestamp to look 48 h old.
    path = tmp_path / "errors.jsonl"
    lines = path.read_text().splitlines()
    import json

    record = json.loads(lines[0])
    record["ts"] = "2000-01-01T00:00:00+00:00"
    path.write_text(json.dumps(record) + "\n")
    assert errors.read_entries(tmp_path, hours=24) == []
    # Without a window the entry is still readable.
    assert len(errors.read_entries(tmp_path, hours=None)) == 1


def test_can_read_missing_directory(tmp_path):
    ok, reason = errors.can_read(tmp_path / "absent")
    assert ok is True
    assert "не создан" in reason


def test_can_read_unreadable_directory(tmp_path, monkeypatch):
    (tmp_path / "errors.jsonl").write_text("")
    monkeypatch.setattr(errors.os, "access", lambda path, mode: False)
    ok, reason = errors.can_read(tmp_path)
    assert ok is False
    assert "недоступен" in reason
